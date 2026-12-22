"""FastMCP server for brand-aware image generation."""

from __future__ import annotations

import asyncio
import hmac
import io
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Annotated, Any, Literal

import anyio
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from mcp.types import Icon, ToolAnnotations
from PIL import Image as PILImage
from pydantic import BeforeValidator, Field
from starlette.requests import Request as _SReq
from starlette.responses import JSONResponse as _SResp

from mcp_bildsprache import GIT_COMMIT
from mcp_bildsprache import __version__ as _version
from mcp_bildsprache import jobs as _jobs
from mcp_bildsprache import ledger as _ledger
from mcp_bildsprache.attribution import (
    build_attribution,
    estimate_cost_eur,
    format_legacy_cost_estimate,
    get_contract_state,
    validate_shared_contract,
)
from mcp_bildsprache.auth import (
    BearerTokenVerifier,
    build_cf_access_verifier,
    create_auth,
)
from mcp_bildsprache.brands import CANONICAL_BRANDS, normalize_brand
from mcp_bildsprache.config import settings
from mcp_bildsprache.guest import TAG as GUEST
from mcp_bildsprache.guest import (
    GuestMiddleware,
    caller_brand,
    check_cap,
    current_caller,
    guest_image_ref,
    is_guest,
    may_see,
    render_in_turn,
)
from mcp_bildsprache.identity import (
    get_loaded_packs,
    get_pack_for_context,
    load_identity_packs,
    people_hint,
    resolve_identity_for_call,
    set_loaded_packs,
    spread_across_slots,
)
from mcp_bildsprache.models import (
    EditImageResult,
    EditRegion,
    GenerateDiagramResult,
    GenerateImageResult,
    GeneratePromptResult,
    GenerationStatsResult,
    GetImageResult,
    ModelsResult,
    RecentGenerationsResult,
    VisualPresetsResult,
)
from mcp_bildsprache.pipeline import process_image
from mcp_bildsprache.presets import (
    CASEY_COMPOSITION_CLAUSE,
    CASEY_REGISTER_OVERLAYS,
    PLATFORM_SIZES,
    PRESET_BUNDLES,
    PRESETS,
    get_dimensions,
    get_preset,
    route_model,
)
from mcp_bildsprache.providers.bfl import (
    FLUX3_MODEL,
    FLUX31_MODEL,
    Region,
    compose_edit_prompt,
    cost_model_31,
    cost_model_for,
    edit_flux3,
    edit_flux31,
    flux31_tier,
    resolution_for,
    takes_flux31,
)
from mcp_bildsprache.providers.gemini import GEMINI_MAX_CHARACTER_REFS, generate_gemini
from mcp_bildsprache.providers.openai import GIF_MODELS, generate_openai
from mcp_bildsprache.providers.openai import IMAGE_MODELS as OPENAI_MODELS
from mcp_bildsprache.providers.openai import check_options as check_openai_options
from mcp_bildsprache.storage import (
    StorageError,
    resolve_stored_image,
    store_image,
    store_raw_image,
)
from mcp_bildsprache.types import (
    IdentityPack,
    ProviderResult,
    ProviderTemporarilyDisabled,
)
from mcp_bildsprache.usage import UsageMiddleware

logger = logging.getLogger(__name__)

_ELICIT_TIMEOUT_S = 5

# Hints the stale Cloudflare portal catalog may still send. They were never
# rendered; map them to gpt-image-2 so an old catalog never turns into a
# validation error.
_RETIRED_MODEL_HINTS = frozenset({"gpt-image-1.5", "gpt-image-1-mini"})


def _drop_retired_hint(v: Any) -> Any:
    if v in _RETIRED_MODEL_HINTS:
        logger.warning("model hint %r is retired; rendering with gpt-image-2", v)
        return "gpt-image-2"
    return v


_ModelLiteral = Literal[
    # Active providers (May 2026 brand collapse).
    "gemini", "openai", "gpt-image-2",
    "gpt-image-2.5-flare", "gpt-image-2.5-sunburst",
    "gpt-image-2.6-flare", "gpt-image-2.6-sunburst",
    # Disabled but accepted at the API boundary so the dispatcher can
    # raise ProviderTemporarilyDisabled with a clear migration message.
    # Removing them from the Literal would surface as a cryptic Pydantic
    # ValidationError instead. (flux-kontext-pro dropped — model lineup
    # refresh, CDI-1264; any other flux-* hint still maps to the FLUX
    # disabled-message via the "flux" prefix in route_model.)
    "flux", "flux-2-max", "flux-2-pro", "flux-pro-1.1",
    "recraft",
]
Model = Annotated[_ModelLiteral, BeforeValidator(_drop_retired_hint)]
Register = Literal["personal", "professional"]
Quality = Literal["low", "medium", "high", "xhigh", "max", "auto"]
# COS-21: GIF and SVG only when a caller asks (they cost more); 2.6 models only.
Output = Literal["raster", "gif", "svg"]
# Model-written SVG served on the image domain: no scripts, nothing external.
SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; img-src data:; sandbox"
BrandContext = Literal[
    # Active brands (May 2026 brand collapse).
    "casey", "yorizon",
    # Legacy variants — kept for backward-compat; either resolved to
    # 'casey' by normalize_brand or surfaced with a migration message.
    "casey-berlin", "cdit-works", "storykeep", "nah",
    "@casey", "@casey.berlin", "@cdit", "@cdit-works",
    "@storykeep", "@nah", "@yorizon",
]
Platform = Literal[
    "linkedin-post",
    "linkedin-article",
    "linkedin-carousel",
    "instagram-feed",
    "instagram-story",
    "blog-hero",
    "og-image",
    "proposal-cover",
    "icon",
    "email-header",
]
# "<register>/<platform>" shortcuts (CDI-1917); enumerated so the schema lists them.
PresetBundle = Literal[tuple(PRESET_BUNDLES)]  # type: ignore[valid-type]

PROVIDERS = {
    "gemini": generate_gemini,
    "openai": generate_openai,
}


# Module-level cache: reference image bytes are read from disk once per
# process and then reused for every call that resolves to the same file.
# Keyed by absolute Path; populated lazily on first need.
_REFERENCE_BYTES_CACHE: dict[Path, bytes] = {}


# anyio stream-state errors: a streamable-HTTP session closed under a running
# call (CDI-1253). Only used to classify ledger outcomes now; the tools no
# longer write progress/log notifications (fastmcp 4, SEP-2577).
try:  # anyio is a hard transitive dep of fastmcp/mcp; import defensively anyway.
    import anyio as _anyio

    _CLOSED_STREAM_ERRORS: tuple[type[BaseException], ...] = (
        _anyio.ClosedResourceError,
        _anyio.BrokenResourceError,
    )
except Exception:  # pragma: no cover — anyio always present in practice
    _CLOSED_STREAM_ERRORS = ()


def _classify_generation_error(exc: BaseException) -> tuple[str, str]:
    """Map a generation-path exception to (ledger_outcome, error_category).

    Used so the outcome ledger (CDI-1264) records a *truthful* outcome on the
    failure path: provider 4xx/5xx → ``provider_error``; a render exceeding its
    window (TimeoutError / asyncio cancellation timeout) → ``timeout``; a
    closed/broken streamable-HTTP stream → ``teardown_closed_stream``; anything
    else → ``other``. ``error_category`` is the concrete exception class name
    for finer post-hoc slicing.
    """
    category = type(exc).__name__
    if _CLOSED_STREAM_ERRORS and isinstance(exc, _CLOSED_STREAM_ERRORS):
        return "teardown_closed_stream", category
    if isinstance(exc, TimeoutError):  # builtin (== asyncio.TimeoutError on 3.11+)
        return "timeout", category
    name_lower = category.lower()
    if "timeout" in name_lower:
        return "timeout", category
    # httpx.HTTPStatusError and most provider SDK errors carry a 4xx/5xx; treat
    # any provider-call exception that isn't a timeout as a provider error.
    if "httpstatus" in name_lower or "http" in name_lower or "apierror" in name_lower:
        return "provider_error", category
    # Default: a provider call raised something we don't specifically know —
    # still most likely a provider failure, but tag it 'other' to stay honest.
    return "other", category


def _record_generation_attempt(
    *,
    request_id: str,
    outcome: str,
    model: str | None,
    provider: str | None,
    brand: str | None,
    width: int | None,
    height: int | None,
    latency_ms: int | None,
    error_category: str | None = None,
    error_message: str | None = None,
    hosted_url: str | None = None,
    cost_estimate_eur: float | None = None,
    delivery: str | None = None,
    model_reason: str | None = None,
    output: str = "raster",
) -> None:
    """Write exactly one ledger line for a generation attempt. Best-effort.

    Thin wrapper over :func:`mcp_bildsprache.ledger.build_record` +
    ``append_record`` so the tool bodies stay thin and a ledger write can never
    raise into the generation path (CDI-1264 acceptance: ledger failures never
    break generation). The caller comes from the job record, and the job's
    reserved cost is released only once its row is written.
    """
    registry = _jobs.get_registry()
    job = registry.get(request_id)
    extra: dict[str, Any] = {"caller": job.caller if job else _ledger.OWNER}
    if job and job.caller != _ledger.OWNER:
        # No usage in the answer: 0 would never fill the cap. Reserved too, in case the write below fails.
        cost_estimate_eur = job.reserved_eur = cost_estimate_eur or job.reserved_eur
    if model_reason:
        extra["model_reason"] = model_reason
    if output != "raster":
        extra["output"] = output
    try:
        record = _ledger.build_record(
            request_id=request_id,
            outcome=outcome,  # type: ignore[arg-type]
            model=model,
            provider=provider,
            brand=brand,
            width=width,
            height=height,
            requested_size=(f"{width}x{height}" if width and height else None),
            latency_ms=latency_ms,
            error_category=error_category,
            error_message=error_message,
            hosted_url=hosted_url,
            cost_estimate_eur=cost_estimate_eur,
            delivery=delivery,  # type: ignore[arg-type]
            extra=extra,
        )
        if _ledger.append_record(record):
            registry.release(request_id)
    except Exception:  # pragma: no cover — ledger must never break generation
        logger.debug("ledger record build/append failed", exc_info=True)


async def _confirm_cost(
    ctx: Context | None,
    *,
    what: str,
    estimated_cost_eur: float | None,
    provider: str,
) -> bool:
    """Defensively elicit a yes/no cost confirmation before a paid call.

    Returns ``True`` to PROCEED with generation, ``False`` to ABORT (the user
    explicitly declined or cancelled).

    Defensive-elicit contract (rule 4): elicitation is an *optional* client
    capability. fastmcp raises when the client/portal has no elicitation
    handler, so any failure here — unsupported, transport error, or no answer
    within ``_ELICIT_TIMEOUT_S`` — is
    treated as "proceed" so paid generation NEVER breaks for clients that
    can't prompt. The ``destructiveHint`` annotation already warns those
    clients that cost is incurred. Only an explicit decline/cancel from a
    client that *does* support elicitation aborts the call.
    """
    if ctx is None:
        # Direct (unit-test / programmatic) calls have no client to prompt.
        return True

    cost_str = (
        f"~€{estimated_cost_eur:.4f}" if estimated_cost_eur is not None else "an unknown amount"
    )
    message = (
        f"{what} via {provider} will call a paid image-generation API and "
        f"incur approximately {cost_str}. Proceed?"
    )
    try:
        # Bounded: the Cloudflare portal forwards no server->client requests, so
        # an unbounded elicit there never resolves and the call dies at -32001.
        with anyio.fail_after(_ELICIT_TIMEOUT_S):
            result = await ctx.elicit(message, response_type=bool)
    except Exception:
        # Client doesn't support elicitation, errored, or never answered.
        # Proceed — the destructiveHint annotation already surfaced the cost.
        logger.debug("cost-confirmation elicitation unavailable; proceeding", exc_info=True)
        return True

    action = getattr(result, "action", None)
    if action == "accept":
        # response_type=bool → result.data is the user's yes/no. A literal
        # "no" (False) is an explicit decline even though the action is
        # "accept". Treat None/missing as accept (proceed).
        data = getattr(result, "data", None)
        return data is not False
    if action in ("decline", "cancel"):
        return False
    # Unknown action shape — fail open (proceed) rather than block on a paid
    # tool the user asked to run.
    return True


# --- Async dispatch+poll (CDI-1266) -------------------------------------
#
# The render bodies for generate_image / generate_diagram are extracted into
# the module-level coroutines below so they can run DETACHED from the request
# scope (see jobs.spawn_detached). This is the core of CDI-1266: the render
# must keep running after the dispatching tool returns its job handle, because
# the Cloudflare-managed MCP portal severs the request at ~60s but the render
# takes 50-80s.
#
# These helpers take NO Context — a detached task must not write progress/log
# notifications to a stream that may already be torn down. They own their own
# ledger write (success AND failure) so the CDI-1264 ledger still fires on the
# async path, and they update the in-process job registry on completion so a
# poll (get_image_result) or the inline-wait can pick up the result.


def _render_clock() -> Callable[[], int]:
    """A fresh dispatch→outcome latency clock (ms)."""
    t0 = time.monotonic()
    return lambda: int((time.monotonic() - t0) * 1000)


def _model_used(provider: str, hint: str | None) -> str | None:
    """The model that will actually render, for the cost estimate and ledger.

    OpenAI renders a hint from ``OPENAI_MODELS`` as given; anything else
    (``openai``, a retired hint, none) means ``settings.openai_image_model``.
    """
    if provider == "openai":
        return hint if hint in OPENAI_MODELS else (settings.openai_image_model or "gpt-image-2")
    return hint if hint and hint != provider else None


def _pick_raster_model(
    provider: str, hint: str | None, *, identity_scene: bool, why: str = ""
) -> tuple[str | None, str]:
    """generate_image's model and a short why.

    Explicit model > OPENAI_IMAGE_MODEL > the default split from Casey's
    2026-11-05 bake-off: identity scenes (PERSON refs attached) get
    gpt-image-2.6-sunburst (rated 5 of 5 in both identity scenes); everything
    else, dog-only refs included, gets gpt-image-2.5-sunburst (won the still
    life at a third of the 2.6 price). ``why`` names the path that
    decided the person refs.
    """
    why = f" ({why})" if why else ""
    if provider != "openai" or hint in OPENAI_MODELS:
        return _model_used(provider, hint), "explicit model"
    if settings.openai_image_model:
        return settings.openai_image_model, "OPENAI_IMAGE_MODEL set"
    if identity_scene:
        return "gpt-image-2.6-sunburst", f"identity scene{why}: 2.6 sunburst keeps a person's likeness"
    return "gpt-image-2.5-sunburst", f"no person refs{why}: 2.5 sunburst default"


def _with_sync_wait_doc(fn):
    # The inline budget the docstring promises must be the configured one.
    fn.__doc__ = fn.__doc__.replace("{sync_wait}", str(settings.sync_wait_seconds))
    return fn


async def _render_image_job(
    *,
    job_id: str,
    selected_provider: str,
    specific_model: str | None,
    enhanced_prompt: str,
    prompt: str,
    w: int,
    h: int,
    has_refs: bool,
    refs_bytes: list[bytes],
    raw: bool,
    context: str | None,
    platform: str | None,
    used_identity_pack: bool,
    resolved_slot_names: list[str],
    include_dogs: bool | None,
    est_cost: float | None,
    openai_options: dict[str, Any] | None = None,
    model_reason: str | None = None,
    output: str = "raster",
    openai_api_key: str | None = None,
) -> dict[str, Any]:
    """Run the raster render+store pipeline and return the result dict.

    ``output`` gif or svg (COS-21) skips the WebP pipeline: the file is stored
    as OpenAI returned it, a GIF at its real frame size. ``openai_api_key`` stays
    out of ``openai_options``, which end up in the public sidecar.

    Detached-task contract (CDI-1266): no Context, no progress notifications.
    Writes exactly one CDI-1264 ledger line (success OR failure) and updates the
    job registry. Re-raises on terminal failure AFTER recording it, so the
    inline-waiter (if any) sees the same exception the synchronous path raised.
    """
    registry = _jobs.get_registry()
    latency_ms = _render_clock()

    async def _call_provider(provider_key: str, model_id: str | None = None) -> ProviderResult:
        provider_fn = PROVIDERS[provider_key]
        kwargs: dict = {}
        if has_refs:
            kwargs["reference_images"] = refs_bytes
        if provider_key == "openai":
            if model_id and model_id.startswith("gpt-image"):
                kwargs["model"] = model_id
            kwargs.update(openai_options or {})
            if openai_api_key:
                kwargs["api_key"] = openai_api_key
        return await provider_fn(enhanced_prompt, w, h, **kwargs)

    fallback_used = False
    original_model = None

    try:
        provider_result = await _call_provider(selected_provider, specific_model)
    except Exception as e:
        logger.warning("Provider %s failed: %s", selected_provider, e)
        outcome, category = _classify_generation_error(e)
        _record_generation_attempt(
            request_id=job_id,
            outcome=outcome,
            model=specific_model or selected_provider,
            provider=selected_provider,
            brand=context,
            width=w,
            height=h,
            latency_ms=latency_ms(),
            error_category=category,
            error_message=str(e),
            cost_estimate_eur=est_cost,
            model_reason=model_reason,
            output=output,
        )
        registry.mark_error(job_id, error=str(e), error_category=category)
        raise

    if used_identity_pack:
        logger.info(
            "identity_resolved brand=%s slots=%s provider=%s has_include_dogs_override=%s",
            context,
            resolved_slot_names,
            provider_result.model,
            include_dogs is not None,
        )

    if output == "gif":
        w, h = _image_size(provider_result.image_data)  # the frame size OpenAI rendered
    params: dict[str, Any] = {"platform": platform, "dimensions": f"{w}x{h}"}
    if output != "raster":
        params.update({k: v for k, v in (openai_options or {}).items() if v is not None})
    if output == "svg":
        params["svg_model"] = settings.openai_svg_model
    attribution = build_attribution(
        provider_result=provider_result,
        prompt_anchor=prompt,
        effective_prompt=enhanced_prompt,
        brand_context=context,
        params=params,
    )

    result: dict = {
        "model": provider_result.model,
        "model_reason": model_reason,
        "cost_estimate": format_legacy_cost_estimate(attribution),
        "brand_context": context,
        "platform": platform,
        "dimensions": f"{w}x{h}",
        "ai_attribution": attribution,
    }
    if output != "raster":
        result["output"] = output
    if fallback_used:
        result["fallback_used"] = True
        result["intended_provider"] = original_model
        result["fallback_reason"] = "provider_error"

    try:
        if output == "raster":
            processed_bytes = await asyncio.to_thread(
                process_image,
                provider_result=provider_result,
                target_width=w,
                target_height=h,
                prompt=enhanced_prompt,
                brand_context=context,
            )
        else:
            processed_bytes = provider_result.image_data  # GIF/SVG stored as returned
        hosted_url = await asyncio.to_thread(
            store_image,
            image_data=processed_bytes,
            prompt=enhanced_prompt,
            width=w,
            height=h,
            model=provider_result.model,
            cost_estimate=provider_result.cost_estimate,
            brand_context=context,
            fallback_used=fallback_used,
            original_model=original_model,
            attribution=attribution,
            ext="webp" if output == "raster" else output,
        )
    except Exception as e:
        outcome, category = _classify_generation_error(e)
        _record_generation_attempt(
            request_id=job_id,
            outcome=outcome,
            model=provider_result.model,
            provider=attribution.get("provider"),
            brand=context,
            width=w,
            height=h,
            latency_ms=latency_ms(),
            error_category=category,
            error_message=str(e),
            cost_estimate_eur=(attribution.get("cost", {}) or {}).get("amount_eur"),
            model_reason=model_reason,
            output=output,
        )
        registry.mark_error(job_id, error=str(e), error_category=category)
        raise
    result["hosted_url"] = hosted_url

    if raw and output == "raster":
        try:
            raw_url = await asyncio.to_thread(
                store_raw_image,
                image_data=provider_result.image_data,
                mime_type=provider_result.mime_type,
                processed_file_path=result["hosted_url"],
            )
            result["raw_url"] = raw_url
            result["raw_mime_type"] = provider_result.mime_type
        except StorageError as e:
            logger.warning("Failed to store raw image: %s", e)

    result["response_mode"] = "url"

    cost_block = attribution.get("cost", {})
    logger.info(
        "event=image_generated "
        "provider=%s model=%s brand_context=%s amount_eur=%.6f "
        "tier=%s schema_version=%s fallback=%s",
        attribution.get("provider"),
        provider_result.model,
        context or "none",
        float(cost_block.get("amount_eur") or 0.0),
        cost_block.get("tier", "standard"),
        attribution.get("schema_version"),
        fallback_used,
    )

    # CDI-1264 success ledger line. On the async path `delivery` is always
    # "delivered": the background render has no stream to tear down, and the
    # caller recovers the URL by polling get_image_result / list_recent_generations.
    _record_generation_attempt(
        request_id=job_id,
        outcome="success",
        model=provider_result.model,
        provider=attribution.get("provider"),
        brand=context,
        width=w,
        height=h,
        latency_ms=latency_ms(),
        hosted_url=hosted_url,
        cost_estimate_eur=(cost_block or {}).get("amount_eur"),
        delivery="delivered",
        model_reason=model_reason,
        output=output,
    )
    registry.mark_done(job_id, result)
    return result


async def _render_diagram_job(
    *,
    job_id: str,
    selected_provider: str,
    specific_model: str | None,
    enhanced_prompt: str,
    prompt: str | None,
    format: str,
    register: str,
    w: int,
    h: int,
    est_cost: float | None,
) -> dict[str, Any]:
    """Run the diagram render+store pipeline and return the result dict.

    Detached-task sibling of :func:`_render_image_job`; diagrams always carry the
    casey brand context. Same ledger + registry contract.
    """
    registry = _jobs.get_registry()
    latency_ms = _render_clock()

    async def _call_provider(provider_key: str, model_id: str | None = None) -> ProviderResult:
        provider_fn = PROVIDERS[provider_key]
        kwargs: dict = {}
        if provider_key == "openai":
            if model_id and model_id.startswith("gpt-image"):
                kwargs["model"] = model_id
            return await provider_fn(enhanced_prompt, w, h, **kwargs)
        if provider_key == "gemini":
            if model_id is None or model_id in ("gemini", "nano-banana-pro"):
                kwargs["model"] = "gemini-3-pro-image-preview"
            elif model_id.startswith("gemini-"):
                kwargs["model"] = model_id
            return await provider_fn(enhanced_prompt, w, h, **kwargs)
        return await provider_fn(enhanced_prompt, w, h, **kwargs)

    fallback_used = False
    original_provider = None

    try:
        provider_result = await _call_provider(selected_provider, specific_model)
    except Exception as e:
        logger.warning("Diagram provider %s failed: %s", selected_provider, e)
        outcome, category = _classify_generation_error(e)
        _record_generation_attempt(
            request_id=job_id,
            outcome=outcome,
            model=specific_model or selected_provider,
            provider=selected_provider,
            brand="casey",
            width=w,
            height=h,
            latency_ms=latency_ms(),
            error_category=category,
            error_message=str(e),
            cost_estimate_eur=est_cost,
        )
        registry.mark_error(job_id, error=str(e), error_category=category)
        raise

    attribution = build_attribution(
        provider_result=provider_result,
        prompt_anchor=(prompt or "(mermaid input)"),
        effective_prompt=enhanced_prompt,
        brand_context="casey",
        params={
            "platform": "diagram",
            "format": format,
            "register": register,
            "dimensions": f"{w}x{h}",
        },
    )

    result: dict = {
        "model": provider_result.model,
        "cost_estimate": format_legacy_cost_estimate(attribution),
        "brand_context": "casey",
        "register": register,
        "format": format,
        "dimensions": f"{w}x{h}",
        "ai_attribution": attribution,
    }
    if fallback_used:
        result["fallback_used"] = True
        result["intended_provider"] = original_provider
        result["fallback_reason"] = "provider_error"

    try:
        processed_bytes = await asyncio.to_thread(
            process_image,
            provider_result=provider_result,
            target_width=w,
            target_height=h,
            prompt=enhanced_prompt,
            brand_context="casey",
        )
        hosted_url = await asyncio.to_thread(
            store_image,
            image_data=processed_bytes,
            prompt=enhanced_prompt,
            width=w,
            height=h,
            model=provider_result.model,
            cost_estimate=provider_result.cost_estimate,
            brand_context="casey",
            fallback_used=fallback_used,
            original_model=original_provider,
            attribution=attribution,
        )
    except Exception as e:
        outcome, category = _classify_generation_error(e)
        _record_generation_attempt(
            request_id=job_id,
            outcome=outcome,
            model=provider_result.model,
            provider=attribution.get("provider"),
            brand="casey",
            width=w,
            height=h,
            latency_ms=latency_ms(),
            error_category=category,
            error_message=str(e),
            cost_estimate_eur=(attribution.get("cost", {}) or {}).get("amount_eur"),
        )
        registry.mark_error(job_id, error=str(e), error_category=category)
        raise
    result["hosted_url"] = hosted_url
    result["response_mode"] = "url"

    cost_block = attribution.get("cost", {})
    logger.info(
        "event=diagram_generated "
        "provider=%s model=%s format=%s register=%s amount_eur=%.6f "
        "tier=%s schema_version=%s fallback=%s",
        attribution.get("provider"),
        provider_result.model,
        format,
        register,
        float(cost_block.get("amount_eur") or 0.0),
        cost_block.get("tier", "standard"),
        attribution.get("schema_version"),
        fallback_used,
    )

    _record_generation_attempt(
        request_id=job_id,
        outcome="success",
        model=provider_result.model,
        provider=attribution.get("provider"),
        brand="casey",
        width=w,
        height=h,
        latency_ms=latency_ms(),
        hosted_url=hosted_url,
        cost_estimate_eur=(cost_block or {}).get("amount_eur"),
        delivery="delivered",
    )
    registry.mark_done(job_id, result)
    return result


async def _render_edit_job(
    *,
    job_id: str,
    edit_prompt: str,
    instruction: str,
    source: str | bytes,
    source_url: str,
    link_source: bool,
    w: int | None,
    h: int | None,
    context: str | None,
    params: dict[str, Any],
    est_cost: float | None,
    regions31: list[Region] | None = None,
) -> dict[str, Any]:
    """Run a FLUX edit, store it, and return the result dict.

    Detached-task sibling of :func:`_render_image_job`: same ledger + registry
    contract. ``w``/``h`` are None only for an external source with no
    ``dimensions``; then the edit keeps the provider's output size.
    ``regions31`` set means a FLUX 3.1 region edit; otherwise FLUX 3.
    ``link_source`` False keeps ``source_url`` out of the attribution, which
    becomes the public sidecar.
    """
    registry = _jobs.get_registry()
    latency_ms = _render_clock()

    def _fail(e: Exception, model: str, cost: float | None) -> None:
        outcome, category = _classify_generation_error(e)
        _record_generation_attempt(
            request_id=job_id,
            outcome=outcome,
            model=model,
            provider="bfl",
            brand=context,
            width=w,
            height=h,
            latency_ms=latency_ms(),
            error_category=category,
            error_message=str(e),
            cost_estimate_eur=cost,
        )
        registry.mark_error(job_id, error=str(e), error_category=category)

    try:
        if regions31 and isinstance(source, bytes):
            provider_result = await edit_flux31(edit_prompt, source, regions31)
        else:
            provider_result = await edit_flux3(edit_prompt, source, width=w, height=h)
    except Exception as e:
        logger.warning("FLUX edit failed: %s", e)
        _fail(e, FLUX31_MODEL if regions31 else FLUX3_MODEL, est_cost)
        raise

    out_w, out_h = w, h
    if out_w is None or out_h is None:
        out_w, out_h = await asyncio.to_thread(_image_size, provider_result.image_data)

    attribution = build_attribution(
        provider_result=provider_result,
        prompt_anchor=instruction,
        effective_prompt=edit_prompt,
        brand_context=context,
        sources=[{"type": "reference_image", "href": source_url, "title": "edited image"}] if link_source else [],
        params={**params, "dimensions": f"{out_w}x{out_h}"},
    )
    cost_eur = (attribution.get("cost", {}) or {}).get("amount_eur")

    try:
        processed_bytes = await asyncio.to_thread(
            process_image,
            provider_result=provider_result,
            target_width=out_w,
            target_height=out_h,
            prompt=edit_prompt,
            brand_context=context,
        )
        hosted_url = await asyncio.to_thread(
            store_image,
            image_data=processed_bytes,
            prompt=f"edit {instruction}",
            width=out_w,
            height=out_h,
            model=provider_result.model,
            cost_estimate=provider_result.cost_estimate,
            brand_context=context,
            attribution=attribution,
        )
    except Exception as e:
        _fail(e, provider_result.model, cost_eur)
        raise

    result: dict[str, Any] = {
        "hosted_url": hosted_url,
        "source_image": source_url,
        "model": provider_result.model,
        "cost_estimate": format_legacy_cost_estimate(attribution),
        "brand_context": context,
        "dimensions": f"{out_w}x{out_h}",
        "response_mode": "url",
        "ai_attribution": attribution,
    }
    logger.info(
        "event=image_edited provider=bfl model=%s brand_context=%s amount_eur=%.6f",
        provider_result.model,
        context or "none",
        float(cost_eur or 0.0),
    )
    _record_generation_attempt(
        request_id=job_id,
        outcome="success",
        model=provider_result.model,
        provider="bfl",
        brand=context,
        width=out_w,
        height=out_h,
        latency_ms=latency_ms(),
        hosted_url=hosted_url,
        cost_estimate_eur=cost_eur,
        delivery="delivered",
    )
    registry.mark_done(job_id, result)
    return result


# Resizing holds the whole image in memory (8192 x 8192 is about 200 MB), and WebP stops at 16383.
GUEST_MAX_EDGE_PX = 8192


def _check_guest_edge(w: int, h: int) -> None:
    if is_guest() and max(w, h) > GUEST_MAX_EDGE_PX:
        raise ToolError(f"INVALID_DIMENSIONS: {w}x{h} is too large, the longest edge is {GUEST_MAX_EDGE_PX} px at most.")


def _image_size(data: bytes) -> tuple[int, int]:
    with PILImage.open(io.BytesIO(data)) as img:
        return img.size


async def _dispatch_and_maybe_wait(
    *,
    job_id: str,
    coro_factory: Callable[[], Any],
    model: str | None,
    brand: str | None,
    dimensions: str,
    sync_wait_seconds: float,
    est_cost: float | None,
) -> dict[str, Any]:
    """Dispatch a render coroutine DETACHED, then optionally inline-wait for it.

    This is the hybrid dispatch core (CDI-1266). It:

    0. For the guest key: refuses when the monthly cap is reached, and queues the
       render behind the guest's running one. Nothing awaits between this check
       and the registration, so two calls can't both pass on the same balance.
    1. Registers the job (status=pending) keyed by ``job_id`` (== ledger request_id).
    2. Spawns ``coro_factory()`` detached from the request scope (jobs.spawn_detached)
       so the render survives this request's teardown.
    3. If ``sync_wait_seconds > 0``, inline-waits up to that budget for the render
       to finish. ``asyncio.wait`` with a timeout does NOT cancel the task on
       timeout — the render keeps going on the detached task regardless.

    Returns:
        * the full result dict if the render finished within the wait budget
          (fast path → backward-compatible synchronous response), or
        * ``{job_id, status: "pending", poll_with: {tool: "get_image_result",
          wait_seconds}}`` if it didn't finish in time (slow path → caller
          long-polls; ``wait_seconds`` is the get_image_result ceiling).

    Raises:
        Whatever the render coroutine raised, IF it failed within the inline-wait
        window, re-raised as ``ToolError`` with the same message (the original
        exception is chained as ``__cause__``). A failure that happens
        AFTER the wait window times out is NOT raised here (the caller already got
        a job handle); it's recorded on the job/ledger and surfaced via
        get_image_result.
    """
    registry = _jobs.get_registry()
    caller = current_caller()
    if caller != _ledger.OWNER:
        if est_cost is None:
            raise ToolError("COST_UNKNOWN: this render has no price, so it can't count against the monthly cap.")
        check_cap(caller, registry.reserved_eur(caller))
        coro_factory = partial(render_in_turn, job_id, caller, coro_factory)
    registry.create(
        job_id, model=model, brand=brand, dimensions=dimensions,
        caller=caller, reserved_eur=est_cost or 0.0,
    )

    task = _jobs.spawn_detached(coro_factory, name=f"render:{job_id}")

    def _job_handle() -> dict[str, Any]:
        return {
            "job_id": job_id,
            "status": "pending",
            "poll_with": {
                "tool": "get_image_result",
                "wait_seconds": int(settings.poll_wait_max_seconds),
            },
            "model": model,
            "brand_context": brand,
            "dimensions": dimensions,
        }

    if sync_wait_seconds <= 0:
        return _job_handle()

    # Inline-wait WITHOUT cancelling the task on timeout. asyncio.wait never
    # cancels its awaited futures, and even if THIS request is cancelled, the
    # detached task is owned by the module registry, not by this coroutine's
    # scope — so the render keeps running regardless of the wait outcome.
    done, _pending = await asyncio.wait({task}, timeout=sync_wait_seconds)

    if task in done:
        # Finished within budget. Surface success inline, or re-raise the same
        # exception the synchronous path would have raised (preserving type).
        exc = task.exception()
        if exc is not None:
            if isinstance(exc, ToolError):
                raise exc
            raise ToolError(str(exc)) from exc
        return task.result()

    # Did not finish in time → return a job handle. The render continues on the
    # detached task; the caller polls get_image_result(job_id).
    return _job_handle()


def _read_reference_bytes(path: Path) -> bytes:
    """Read ``path`` once per process; subsequent reads return the cached bytes."""
    cached = _REFERENCE_BYTES_CACHE.get(path)
    if cached is not None:
        return cached
    data = path.read_bytes()
    _REFERENCE_BYTES_CACHE[path] = data
    return data


def _resolved_slot_names(pack: IdentityPack, paths: list[Path]) -> list[str]:
    """Return the slot names that contributed any of the given paths,
    preserving manifest declaration order.
    """
    path_set = set(paths)
    names: list[str] = []
    for slot in pack.slots:
        if any(p in path_set for p in slot.files):
            names.append(slot.name)
    return names


def _load_identity_at_startup() -> None:
    """Populate the identity-pack cache from `settings.identity_dir`.

    Called once at module import so that tool calls see a populated cache
    without needing to `await` a setup step. Failures are non-fatal: the
    loader logs warnings and returns an empty mapping, and this server
    simply proceeds without identity packs (text-only prompts).
    """
    if not settings.identity_enabled:
        return
    try:
        packs = load_identity_packs(settings.identity_dir)
    except Exception as exc:  # pragma: no cover — defensive
        logger.warning("identity_load_failed error=%s", exc)
        packs = {}
    set_loaded_packs(packs)


_load_identity_at_startup()


def _build_auth():
    """Build auth provider if running in HTTP mode.

    Reads MCP_BILDSPRACHE_API_KEY only (the stack's MCP_API_KEY is ignored).
    In HTTP mode, a missing/empty key causes the
    server to refuse to start rather than silently run unauthenticated.
    """
    if settings.transport != "http":
        return None

    api_key = settings.mcp_bildsprache_api_key.get_secret_value()
    if not api_key:
        raise SystemExit(
            "MCP_BILDSPRACHE_API_KEY is required in HTTP mode. "
            "Refusing to start an unauthenticated server."
        )

    guest_key = settings.mcp_guest_api_key.get_secret_value()
    bearer = BearerTokenVerifier(api_key, guest_key, settings.guest_org)
    cf_verifier = build_cf_access_verifier(
        settings.cf_access_team_domain, settings.cf_access_aud
    )

    keycloak_secret = settings.keycloak_client_secret.get_secret_value()
    if keycloak_secret:
        if not settings.keycloak_issuer:
            raise SystemExit(
                "KEYCLOAK_ISSUER is required when KEYCLOAK_CLIENT_SECRET is set. "
                "Refusing to start without the OIDC issuer."
            )
        return create_auth(
            api_key=api_key,
            keycloak_issuer=settings.keycloak_issuer,
            keycloak_audience=settings.keycloak_audience,
            keycloak_client_id=settings.keycloak_client_id,
            keycloak_client_secret=keycloak_secret,
            base_url=settings.base_url,
            cf_verifier=cf_verifier,
            guest_key=guest_key,
            guest_org=settings.guest_org,
        )

    if cf_verifier:
        from fastmcp.server.auth import MultiAuth

        return MultiAuth(verifiers=[bearer, cf_verifier])
    return bearer


SERVER_INSTRUCTIONS = """\
Bildsprache turns a text prompt into a brand-aware, hosted image or diagram.
It injects a locked brand visual preset, calls a paid image-generation API,
post-processes (resize/crop -> WebP -> EXIF provenance), and stores the
result, returning a public `hosted_url` plus an `ai_attribution` block with
real EUR cost math and provenance flags.

Choosing a tool:
- `generate_image` — the full raster pipeline. One call resolves identity +
  brand preset + provider routing + sizing + storage + cost attribution.
  Use for social/blog/OG/proposal imagery. Default provider: OpenAI
  (2.6-sunburst with Casey in the scene, else 2.5-sunburst); pick `gpt-image-2.5-flare` (fast) or `gpt-image-2.5-sunburst`
  (premium, editing), or their 2.6 versions, via `model`. WRITES an artifact and incurs paid-API cost.
- `generate_diagram` — flow / sequence / state diagrams from free-text or a
  Mermaid source (flowchart/graph, sequenceDiagram, stateDiagram only).
  Default provider: Gemini Nano Banana Pro (`gemini-3-pro-image-preview` —
  top editing/control + 4K brand graphics, best in-image text). WRITES an
  artifact and incurs paid-API cost.
- `edit_image` — change one thing in an existing image (a hosted_url, its
  storage path, or any https URL) and keep the rest, via FLUX 3. Optional
  bounding-box `regions` for precise control. Stores the edit as a NEW image;
  the original is untouched. Incurs paid-API cost.
- `generate_prompt` — engineer the brand-injected prompt WITHOUT calling a
  provider or spending money. Use to preview or for manual generation.
- `list_models` — active vs. disabled providers, their costs, and which
  identity packs are loaded.
- `get_visual_presets` — brand visual DNA (palette, register overlays,
  platform sizes). For voice/writing rules use klartext's generate_text_context (or its klartext://brands/{brand} resource).

Brand semantics (May 2026 brand collapse): active brands are `casey` (one
voice, two registers — `personal` warmer/kitchen-table, `professional`
crisper/schematic) and `yorizon` (fully isolated, no casey palette tokens).
Legacy keys (casey-berlin, cdit-works, @cdit, storykeep, nah, ...) normalise
to `casey`.

Routing split: raster -> OpenAI gpt-image-2 by default (Gemini is the cross-provider
fallback target but is NOT auto-selected for raster); diagram -> Gemini Nano
Banana Pro (OpenAI available via model_hint='openai').

No-fallback policy: per an explicit user directive, raster generation has NO
silent provider fallback — if OpenAI fails the error propagates rather than
quietly handing off to Gemini. FLUX and Recraft are not dispatched by
generate_image / generate_diagram; hinting at them returns a
PROVIDER_TEMPORARILY_DISABLED error naming the active replacement. FLUX 3 is
used by edit_image only.

Reference data (presets, palette, platform sizes, model capabilities) is also
available as cacheable resources under the `bildsprache://` URI scheme.
"""

mcp = FastMCP(
    "mcp-bildsprache",
    instructions=SERVER_INSTRUCTIONS,
    auth=_build_auth(),
    icons=[
        Icon(
            src="data:image/png;base64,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",
            mime_type="image/png",
            sizes=["96x96"],
        ),
    ],
)
mcp.add_middleware(UsageMiddleware("bildsprache"))


class _DropRetiredArgs(Middleware):
    """Drop `generate_image(draft=...)`, which the provider ignored anyway.

    The Cloudflare portal catalog doesn't auto-refresh, so it may keep sending
    the removed arg; without this the call fails with unexpected_keyword_argument.
    """

    async def on_call_tool(self, context, call_next):
        msg = context.message
        if msg.name == "generate_image" and msg.arguments and "draft" in msg.arguments:
            msg.arguments.pop("draft")
            logger.warning("generate_image: retired arg 'draft' ignored")
        return await call_next(context)


mcp.add_middleware(_DropRetiredArgs())
mcp.add_middleware(GuestMiddleware())


# --- Health endpoint -----------------------------------------------------
_start_time = datetime.now(UTC)


# Fail-fast: load the ai_attribution schema + provider cost table at import
# time so a broken contract prevents the server from serving, rather than
# silently emitting degraded attribution per-call.
try:
    validate_shared_contract()
except RuntimeError as _contract_err:  # pragma: no cover — start-time fatal
    logger.critical("shared contract broken: %s", _contract_err)
    raise SystemExit(1) from _contract_err


@mcp.custom_route("/health", methods=["GET"])
async def _health_check(request: _SReq) -> _SResp:
    contract = get_contract_state()
    status = "healthy" if contract["healthy"] else "degraded"
    return _SResp({
        "status": status,
        "service": "mcp-bildsprache",
        "version": _version,
        "git_commit": GIT_COMMIT,
        "upstream_reachable": True,
        "uptime_seconds": int((datetime.now(UTC) - _start_time).total_seconds()),
        "attribution": {
            "schema_version": contract["schema_version"],
            "cost_table_version": contract["cost_table_version"],
            "providers_available": contract["providers_available"],
        },
    })


@mcp.custom_route("/healthz", methods=["GET"])
async def _health_check_z(request: _SReq) -> _SResp:
    return await _health_check(request)


@mcp.tool(
    tags={GUEST},
    annotations=ToolAnnotations(
        title="Generate Brand Image",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
@_with_sync_wait_doc
async def generate_image(
    prompt: str,
    context: BrandContext | None = None,
    register: Register | None = None,
    presets: PresetBundle | None = None,
    model: Model | None = None,
    platform: Platform | None = None,
    dimensions: str | None = None,
    mood: str | None = None,
    raw: bool = False,
    reference_images: list[bytes] | None = None,
    include_dogs: bool | None = None,
    include_people: bool | None = None,
    background: bool = False,
    quality: Quality | None = None,
    transparent: bool = False,
    output: Output = "raster",
    frame_count: Annotated[int | None, Field(ge=2, le=16)] = None,
    frame_duration_ms: Annotated[int | None, Field(ge=20)] = None,
    ctx: Context | None = None,
) -> GenerateImageResult:
    """[image] Generate a brand-aware image.

    Response shape is a UNION (CDI-1266 async dispatch+poll):

    * **Result** (fast path) — when the render finishes within the safe inline
      budget (``SYNC_WAIT_SECONDS``, currently {sync_wait}s, under the ~60s
      Cloudflare-portal timeout), you get the hosted image inline exactly as
      before: ``{hosted_url, model, cost_estimate, dimensions, ai_attribution,
      response_mode: "url", ...}``.
    * **Job handle** (slow path) — when the render does NOT finish in time (most
      gpt-image-2 / Nano-Banana-Pro renders take 50-80s), you get
      ``{job_id, status: "pending", poll_with: {tool: "get_image_result",
      wait_seconds}, model, brand_context, dimensions}`` immediately. The render
      KEEPS RUNNING server-side; call ``get_image_result(job_id=...,
      wait_seconds=poll_with.wait_seconds)`` and repeat while ``status`` is
      ``pending`` to retrieve the ``hosted_url`` once it completes. This avoids the portal severing a slow synchronous response
      with ``-32001`` even though the image was produced.

    Always inspect ``status`` / the presence of ``job_id``: if you got a job
    handle, poll ``get_image_result`` rather than treating the absence of
    ``hosted_url`` as a failure.

    Default model (no ``model``, no ``OPENAI_IMAGE_MODEL``): identity scenes
    (identity-pack PERSON refs or caller ``reference_images``) render on
    gpt-image-2.6-sunburst; everything else, dog-only scenes included, on the cheaper
    gpt-image-2.5-sunburst. The result's ``model_reason`` says which rule applied
    and why the person refs were (not) attached. Gemini Nano Banana is also active. FLUX and Recraft are
    temporarily disabled at the dispatcher; hinting at them raises
    ``PROVIDER_TEMPORARILY_DISABLED``.

    Args:
        prompt: Description of the image to generate.
        context: Brand context. Active brands: ``casey``, ``yorizon``.
                 Legacy variants (``casey-berlin``, ``cdit-works``,
                 ``@cdit``, ...) are normalised to ``casey``. If omitted,
                 no brand preset is injected.
        register: For ``context='casey'`` only. ``personal`` (recognition,
                  manifesto-adjacent) or ``professional`` (verification,
                  workshop voice). Defaults to ``professional`` for casey
                  when omitted.
        presets: Shortcut ``"<register>/<platform>"`` (e.g.
                ``"professional/linkedin-post"``): sets ``context='casey'``,
                ``register`` and ``platform`` in one value, so no
                ``get_visual_presets`` call is needed first. Explicit
                ``context`` / ``register`` / ``platform`` win over the bundle.
        model: Force a provider/model (always wins). OpenAI: ``gpt-image-2``,
                ``gpt-image-2.5-flare`` (fast everyday), ``gpt-image-2.5-sunburst``
                (premium, editing precision), ``gpt-image-2.6-flare`` /
                ``gpt-image-2.6-sunburst`` (newest, same controls); ``openai`` = the server default split.
                ``gemini`` for Nano Banana. Disabled hints (``flux``,
                ``recraft``, ``flux-*``) raise PROVIDER_TEMPORARILY_DISABLED.
        platform: Target platform (linkedin-post, blog-hero, etc.) for auto-sizing.
        dimensions: Explicit dimensions as 'WxH' (e.g., '1200x1200'). Overrides platform sizing.
        mood: Emotional register for the image (e.g., 'contemplative', 'energetic').
        raw: If true, also store and return the unprocessed provider image (original format, no resize/WebP) as a separate URL.
        reference_images: Optional list of reference-image bytes. When provided,
            skips the identity pack resolver and forwards the caller's refs
            directly to the provider.
        include_dogs: Override the dog-slot heuristic for ``casey``:
            None = use manifest rules (default), True = force-include dog
            slots (manifest slots tagged ``dog``), False = suppress them. Ignored when no
            identity pack is loaded for the resolved context.
        include_people: Override whether Casey's person refs attach for
            ``casey``: True = force them (gpt-image-2.6-sunburst), False = suppress them
            (gpt-image-2.5-sunburst). None (default) reads the prompt: "no people", "nobody",
            "still life", "empty room", "without people", "keine Personen",
            "ohne Menschen" → no refs; a person word (Casey, man, person,
            portrait, he/him/his, people) → refs; neither → manifest rules.
        background: If true, return the ``{job_id, status: "pending"}`` handle
                IMMEDIATELY without the inline wait (equivalent to
                ``sync_wait_seconds=0``). Use when you'd rather poll than hold the
                connection open. Default false (hybrid: inline-wait then fall back
                to a job handle).
        quality: OpenAI only. ``low`` / ``medium`` / ``high`` / ``auto``, plus
                ``xhigh`` / ``max`` on the 2.5 and 2.6 models. Default ``medium``.
        transparent: OpenAI 2.5 and 2.6 models only: render on a transparent
                background (kept as WebP alpha).
        output: ``raster`` (default, a WebP). ``gif`` (animated) or ``svg``
                (vector) ONLY when the user asks for that format: both cost more
                and are never the right default. GPT Image 2.6 only: no
                ``model`` means gpt-image-2.6-flare, ``gpt-image-2.6-sunburst``
                is the alternative, any other model is an error. No reference
                images (identity packs are not attached). The file is stored as
                returned (``.gif`` / ``.svg``), not resized; ``raw`` has no
                effect. GIF: frames are 512 px on the long edge, about 4x the
                cost of a small still (~€0.06 for 9 frames), 10-30 s. SVG: an
                image model draws a reference, a text model writes the SVG;
                about €0.25 and about 2 minutes, so expect a job handle and
                poll ``get_image_result``.
        frame_count: ``output='gif'`` only: 2-16 frames (API default 9).
        frame_duration_ms: ``output='gif'`` only: delay per frame, at least
                20 ms (API default 200).
    """
    context = caller_brand(context)
    if presets:
        bundle_register, bundle_platform = PRESET_BUNDLES[presets]
        context = context or "casey"
        register = register or bundle_register
        platform = platform or bundle_platform

    if output != "gif" and (frame_count is not None or frame_duration_ms is not None):
        raise ToolError("frame_count and frame_duration_ms apply to output='gif' only")
    if output != "raster":
        if model is not None and model not in GIF_MODELS:
            raise ToolError(
                f"output='{output}' needs gpt-image-2.6-flare or gpt-image-2.6-sunburst "
                f"(omit model for flare), not '{model}'"
            )
        if reference_images:
            raise ToolError(f"output='{output}' takes no reference_images")

    # ------------------------------------------------------------------
    # Identity resolution (before routing, so has_references is accurate)
    # ------------------------------------------------------------------
    # GIF/SVG run on /images/generations, which takes no refs: skip the pack.
    # The guest never gets one: identity photos are private.
    guest = is_guest()
    pack: IdentityPack | None = get_pack_for_context(context) if output == "raster" and not guest else None
    resolved_paths: list[Path] = []
    resolved_slots: list[str] = []
    used_identity_pack = False
    person_why = "no identity pack"

    if reference_images:
        # Caller-supplied refs bypass the resolver entirely (per spec).
        refs_bytes: list[bytes] = list(reference_images)
        person_why = "caller reference_images"
    elif pack is not None:
        resolved_paths = resolve_identity_for_call(
            pack, prompt, include_dogs=include_dogs, include_people=include_people
        )
        refs_bytes = [_read_reference_bytes(p) for p in resolved_paths]
        used_identity_pack = bool(refs_bytes)
        resolved_slots = _resolved_slot_names(pack, resolved_paths)
        person_why = (
            f"include_people={include_people}"
            if include_people is not None
            else people_hint(prompt)[1]
        )
    else:
        refs_bytes = []

    has_refs = bool(refs_bytes)
    # Only PERSON refs make an identity scene; dogs alone don't draw a second Casey.
    person_scene = bool(reference_images) or any(
        not s.is_dog for s in (pack.slots if pack else ()) if s.name in resolved_slots
    )

    # Determine provider. Per the May 2026 brand collapse, FLUX/Recraft
    # hints raise ProviderTemporarilyDisabled; surface as a ToolError.
    try:
        selected_provider = route_model(
            context=context,
            platform=platform,
            model_hint=model,
            has_references=has_refs,
            intent="raster",
        )
    except ProviderTemporarilyDisabled as e:
        raise ToolError(f"PROVIDER_TEMPORARILY_DISABLED: {e.message}") from e
    if selected_provider == "gemini" and used_identity_pack:
        # Gemini rejects calls over its per-call character-image cap (400).
        resolved_paths = spread_across_slots(pack, resolved_paths, GEMINI_MAX_CHARACTER_REFS)
        refs_bytes = [_read_reference_bytes(p) for p in resolved_paths]
    if output == "raster":
        specific_model, model_reason = _pick_raster_model(
            selected_provider, model, identity_scene=person_scene, why=person_why
        )
    else:
        specific_model = model or GIF_MODELS[0]
        model_reason = f"{output} on request: " + ("explicit model" if model else "gpt-image-2.6-flare default")
    if output == "raster":
        # Visible count, so a silent drop of the identity refs shows (COS-470).
        model_reason += f"; {len(refs_bytes)} reference photos in"
    if quality is not None or transparent:
        if selected_provider != "openai":
            raise ToolError("quality and transparent apply to OpenAI models only")
        try:
            check_openai_options(
                specific_model,
                quality or "medium",
                "transparent" if transparent else "opaque",
                "webp" if output == "raster" else output,
            )
        except ValueError as e:
            raise ToolError(str(e)) from e
    openai_options: dict[str, Any] = {}
    if quality:
        openai_options["quality"] = quality
    if transparent:
        openai_options["background"] = "transparent"
    if output != "raster":
        openai_options.update(
            output_format=output, frame_count=frame_count, frame_duration_ms=frame_duration_ms
        )

    # Determine dimensions
    if dimensions:
        try:
            parts = dimensions.lower().replace(" ", "").split("x")
            w, h = int(parts[0]), int(parts[1])
        except (ValueError, IndexError):
            raise ToolError(f"Invalid dimensions '{dimensions}'. Use 'WxH' format, e.g. '1200x630'.") from None
        _check_guest_edge(w, h)
    elif platform:
        w, h = get_dimensions(platform)
    else:
        w, h = 1200, 1200

    # Build enhanced prompt with brand preset (+ composition clause when
    # an identity pack resolved to a non-empty list for the casey brand).
    parts = []
    if context:
        parts.append(get_preset(context, register=register, prompt=prompt))
        # Casey composition clause fires when an identity pack contributed
        # person refs and the resolved canonical brand is 'casey' (covers all
        # legacy aliases via normalize_brand).
        from mcp_bildsprache.brands import normalize_brand as _normalize_brand
        if person_scene and used_identity_pack and _normalize_brand(context) == "casey":
            parts.append(CASEY_COMPOSITION_CLAUSE)
    parts.append(prompt)
    if mood:
        parts.append(f"Mood/emotional register: {mood}")
    enhanced_prompt = "\n".join(parts)

    # Cost-confirmation gate (defensive elicit). Surface the estimated EUR
    # cost — the same compute_cost math the post-call ai_attribution uses —
    # before spending money. No-op for clients without elicitation support.
    est_cost = estimate_cost_eur(
        provider=selected_provider,
        model=specific_model,
        width=w,
        height=h,
        output=output,
        frame_count=frame_count,
        svg_model=settings.openai_svg_model,
    )
    what = {"gif": "Generating this GIF", "svg": "Generating this SVG (about 2 minutes)"}
    if not await _confirm_cost(
        ctx, what=what.get(output, "Generating this image"), estimated_cost_eur=est_cost,
        provider=selected_provider,
    ):
        return GenerateImageResult(**{
            "cancelled": True,
            "response_mode": "cancelled",
            "brand_context": context,
            "platform": platform,
            "dimensions": f"{w}x{h}",
            "model": specific_model or selected_provider,
            "model_reason": model_reason,
            "estimated_cost_eur": est_cost,
        })

    # --- Async dispatch+poll (CDI-1266) ---------------------------------
    # The render runs DETACHED from this request scope so it survives the
    # ~60s Cloudflare-portal teardown (gpt-image-2 / Nano-Banana-Pro take
    # 50-80s). `job_id` IS the CDI-1264 ledger request_id, so a result that
    # falls out of the in-process registry (restart / other worker) is still
    # recoverable from the durable ledger by the same id.
    job_id = _ledger.new_request_id()
    guest_openai_key = settings.guest_openai_api_key.get_secret_value() if guest else None


    sync_wait = 0 if background else max(0, int(settings.sync_wait_seconds))


    def _coro_factory():
        return _render_image_job(
            job_id=job_id,
            selected_provider=selected_provider,
            specific_model=specific_model,
            enhanced_prompt=enhanced_prompt,
            prompt=prompt,
            w=w,
            h=h,
            has_refs=has_refs,
            refs_bytes=refs_bytes,
            raw=raw,
            context=context,
            platform=platform,
            used_identity_pack=used_identity_pack,
            resolved_slot_names=resolved_slots,
            include_dogs=include_dogs,
            est_cost=est_cost,
            openai_options=openai_options,
            model_reason=model_reason,
            output=output,
            openai_api_key=guest_openai_key,
        )

    # On a fast failure _dispatch_and_maybe_wait re-raises the render's exact
    # exception (matching the old synchronous no-fallback / storage-error
    # contract). A success returns the inline result; a slow render returns a
    # {status: "pending"} job handle.
    dispatched = await _dispatch_and_maybe_wait(
        job_id=job_id,
        coro_factory=_coro_factory,
        model=specific_model or selected_provider,
        brand=context,
        dimensions=f"{w}x{h}",
        sync_wait_seconds=sync_wait,
        est_cost=est_cost,
    )
    dispatched.setdefault("model_reason", model_reason)

    return GenerateImageResult(**dispatched)


DiagramFormatLiteral = Literal["flow", "sequence", "state"]
DiagramModelHint = Literal["openai", "gemini", "gpt-image-2", "nano-banana-pro"]


@mcp.tool(
    annotations=ToolAnnotations(
        title="Generate Brand Diagram",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def generate_diagram(
    format: DiagramFormatLiteral,
    prompt: str | None = None,
    mermaid: str | None = None,
    register: Register = "professional",
    model_hint: DiagramModelHint | None = None,
    dimensions: str | None = None,
    background: bool = False,
    ctx: Context | None = None,
) -> GenerateDiagramResult:
    """[image] Generate a brand-aware diagram (flow / sequence / state).

    Default routing is Gemini Nano Banana Pro — best in-image text legibility,
    pre-render "thinking" composition, native 4K output. OpenAI gpt-image-2
    is available via ``model_hint='openai'`` (sibling-series consistency,
    reference-image support). FLUX/Recraft hints raise
    PROVIDER_TEMPORARILY_DISABLED.

    Response shape is the same UNION as ``generate_image`` (CDI-1266): a fast
    render returns the hosted diagram inline; a slow one (Nano Banana Pro 4K can
    exceed the ~60s portal budget) returns ``{job_id, status: "pending",
    poll_with: {tool: "get_image_result", wait_seconds}}`` while the render
    continues server-side. Long-poll ``get_image_result(job_id, wait_seconds)``
    for the eventual ``hosted_url``. Pass
    ``background=True`` to skip the inline wait and get the job handle immediately.

    Exactly one of ``prompt`` or ``mermaid`` must be provided.

    Args:
        format: Diagram type — ``flow`` (flowchart), ``sequence`` (UML
                sequence diagram), or ``state`` (UML state diagram).
                v1 supports these three; other Mermaid types
                (classDiagram, erDiagram, gantt, pie, etc.) are rejected.
        prompt: Free-text description of the diagram. Use this when you
                want the model to compose structure from a natural-language
                spec.
        mermaid: Mermaid source. Parsed into a structured render brief —
                 deterministic structure, brand-locked rendering. Mermaid
                 source must start with ``flowchart``/``graph``/
                 ``sequenceDiagram``/``stateDiagram`` (case-insensitive).
        register: ``personal`` (warmer, hand-drawn quality, looser composition)
                  or ``professional`` (crisper, schematic, restrained).
                  Defaults to ``professional`` (the typical diagram use-case).
        model_hint: Force a specific provider/model. ``gemini`` (default),
                    ``openai``, ``gpt-image-2``, ``nano-banana-pro``. FLUX
                    and Recraft are rejected.
        dimensions: Explicit ``WxH`` (e.g. ``'1600x900'``). Defaults to
                    ``1600x900`` for flow/state and ``1200x1600`` for sequence.

    Returns:
        Hosted URL plus ai_attribution, dimensions, model. Reuses the same
        storage + sidecar + gallery pipeline as generate_image — diagrams
        land under ``casey/`` for register=personal/professional.
    """
    from mcp_bildsprache.diagrams import (
        MermaidParseError,
        compose_render_brief,
        parse_mermaid,
    )

    if not prompt and not mermaid:
        raise ToolError("INVALID_INPUT: Provide exactly one of `prompt` or `mermaid`.")
    if prompt and mermaid:
        raise ToolError("INVALID_INPUT: Provide either `prompt` OR `mermaid`, not both.")

    parsed = None
    if mermaid:
        try:
            parsed = parse_mermaid(mermaid)
        except MermaidParseError as e:
            raise ToolError(f"MERMAID_PARSE_ERROR: {e}") from e
        if parsed.format != format:
            raise ToolError(
                f"MERMAID_FORMAT_MISMATCH: Mermaid header is {parsed.format!r} but format "
                f"argument is {format!r}. Pass format='{parsed.format}' "
                "or use a Mermaid source that matches."
            )

    # Route to provider (default gemini for diagrams).
    try:
        selected_provider = route_model(
            model_hint=model_hint,
            intent="diagram",
        )
    except ProviderTemporarilyDisabled as e:
        raise ToolError(f"PROVIDER_TEMPORARILY_DISABLED: {e.message}") from e
    except ValueError as e:
        raise ToolError(f"INVALID_MODEL_HINT: {e}") from e

    specific_model = _model_used(selected_provider, model_hint)

    # Compose engineered prompt (palette + register + format conventions).
    enhanced_prompt = compose_render_brief(
        parsed=parsed,
        prompt=prompt,
        format=format,
        register=register,
    )

    # Resolve dimensions. Sequence diagrams render better tall.
    if dimensions:
        try:
            d_parts = dimensions.lower().replace(" ", "").split("x")
            w, h = int(d_parts[0]), int(d_parts[1])
        except (ValueError, IndexError):
            raise ToolError(
                f"INVALID_DIMENSIONS: Invalid dimensions {dimensions!r}. Use 'WxH' "
                "(e.g. '1600x900')."
            ) from None
    elif format == "sequence":
        w, h = 1200, 1600
    else:
        w, h = 1600, 900

    # Cost-confirmation gate (defensive elicit) before the paid render.
    est_cost = estimate_cost_eur(
        provider=selected_provider,
        model=specific_model,
        width=w,
        height=h,
    )
    if not await _confirm_cost(
        ctx, what="Rendering this diagram", estimated_cost_eur=est_cost, provider=selected_provider
    ):
        return GenerateDiagramResult(**{
            "cancelled": True,
            "response_mode": "cancelled",
            "brand_context": "casey",
            "register": register,
            "format": format,
            "dimensions": f"{w}x{h}",
            "model": specific_model or selected_provider,
            "estimated_cost_eur": est_cost,
        })

    # --- Async dispatch+poll (CDI-1266) — same detached-render contract as
    # generate_image. Diagrams always carry the casey brand context.
    job_id = _ledger.new_request_id()


    sync_wait = 0 if background else max(0, int(settings.sync_wait_seconds))


    def _coro_factory():
        return _render_diagram_job(
            job_id=job_id,
            selected_provider=selected_provider,
            specific_model=specific_model,
            enhanced_prompt=enhanced_prompt,
            prompt=prompt,
            format=format,
            register=register,
            w=w,
            h=h,
            est_cost=est_cost,
        )

    dispatched = await _dispatch_and_maybe_wait(
        job_id=job_id,
        coro_factory=_coro_factory,
        model=specific_model or selected_provider,
        brand="casey",
        dimensions=f"{w}x{h}",
        sync_wait_seconds=sync_wait,
        est_cost=est_cost,
    )

    if dispatched.get("status") == "pending":
        # Diagram job handle: keep the diagram-specific envelope fields so the
        # response is self-describing even before the render finishes.
        dispatched.setdefault("register", register)
        dispatched.setdefault("format", format)

    return GenerateDiagramResult(**dispatched)


@mcp.tool(
    tags={GUEST},
    annotations=ToolAnnotations(
        title="Edit Image",
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
@_with_sync_wait_doc
async def edit_image(
    image: str,
    instruction: str,
    regions: list[EditRegion] | None = None,
    context: BrandContext | None = None,
    dimensions: str | None = None,
    background: bool = False,
    ctx: Context | None = None,
) -> EditImageResult:
    """[image] Edit an existing image with FLUX: change one thing, keep the rest.

    Use this instead of re-generating when an image is nearly right ("make the
    mug green", "remove the lamp", "move the dog to the left"). FLUX changes
    what the instruction names and leaves the other pixels as they were. The
    original is never overwritten: the edit is stored as a new image.

    With ``regions`` on a stored image at its own size the edit runs on FLUX 3.1
    (about 7 s). If every changing region is ``kind="edit"``, the pixels outside
    the boxes come back identical, so draw each box around everything that may
    change, light and shadow included. A ``move`` or ``add`` region lets the
    surroundings adapt. Without regions, with ``dimensions`` or for an external
    URL the edit runs on FLUX 3 (30-70 s).

    Response shape is the same UNION as ``generate_image``: the hosted edit
    inline when it finishes within {sync_wait}s, otherwise ``{job_id, status:
    "pending", poll_with: {tool: "get_image_result", wait_seconds}}`` while the
    edit keeps running.

    Args:
        image: The image to edit. A Bildsprache ``hosted_url`` or its storage
            ``path`` (e.g. ``casey/foo-1600x900.webp`` from
            ``list_recent_generations``), or any public https URL.
        instruction: What to change, in plain words. Name the element precisely
            enough that only one thing matches. Text to render goes in quotes.
        regions: Optional bounding boxes for precise control, on a 0-1000 grid
            over the image (``[left, top, right, bottom]``, origin top-left).
            Tag them in the instruction as ``<id>``. ``kind``: ``edit``/``add``
            render something new in the box, ``keep`` pins an element, ``move``
            moves the element in ``box`` to ``to``. Very small boxes (a few
            percent of the image) often fail.
        context: Brand directory to store the edit under. Defaults to the
            source image's brand; no brand preset is injected (the edit keeps
            the source's look).
        dimensions: Output size as ``WxH``. Defaults to the source size.
        background: Return the job handle immediately instead of waiting.

    Cost: FLUX 3.1 region edit $0.03 around 1 MP, $0.042 around 2 MP, $0.06
    around 4 MP. FLUX 3: $0.048 up to ~1 MP, $0.10 up to ~4 MP, $0.61 above.
    """
    if not settings.bfl_api_key.get_secret_value():
        raise ToolError("PROVIDER_UNAVAILABLE: edit_image needs BFL_API_KEY (FLUX).")
    if not instruction.strip():
        raise ToolError("INVALID_INPUT: `instruction` is empty.")
    if regions and len({r.id for r in regions}) != len(regions):
        raise ToolError("INVALID_INPUT: region ids must be unique.")

    context = caller_brand(context)
    ref = guest_image_ref(image) if is_guest() else image
    local = resolve_stored_image(ref)
    storage_root = Path(settings.image_storage_path).resolve()
    if local is not None and not may_see(local.relative_to(storage_root).parts[0]):
        local = None  # another brand's image gets the same answer as a missing one
    source: str | bytes
    if local is not None:
        source = await asyncio.to_thread(local.read_bytes)
        relative = local.relative_to(storage_root)
        source_url = f"{settings.image_domain.rstrip('/')}/{relative.as_posix()}"
        if context is None and len(relative.parts) > 1 and relative.parts[0] != "gen":
            context = normalize_brand(relative.parts[0]) or relative.parts[0]
    elif ref.startswith("https://"):
        source = source_url = ref
    else:
        raise ToolError(
            f"INVALID_IMAGE: {image!r} is not a stored Bildsprache image or an https URL."
        )
    # Our own image of another brand is not linked in the public sidecar. guest_image_ref also
    # recognises the URL forms that go to the provider as external for the owner.
    stored = local or resolve_stored_image(guest_image_ref(image))
    link_source = stored is None or (
        normalize_brand(stored.relative_to(storage_root).parts[0]) == (normalize_brand(context) or "gen")
    )

    if dimensions:
        try:
            d_parts = dimensions.lower().replace(" ", "").split("x")
            w, h = int(d_parts[0]), int(d_parts[1])
        except (ValueError, IndexError):
            raise ToolError(f"INVALID_DIMENSIONS: {dimensions!r}. Use 'WxH', e.g. '1600x900'.") from None
        if w <= 0 or h <= 0:
            raise ToolError(f"INVALID_DIMENSIONS: {dimensions!r} must be positive.")
        _check_guest_edge(w, h)
        size: tuple[int, int] | None = (w, h)
    elif isinstance(source, bytes):
        try:
            size = await asyncio.to_thread(_image_size, source)
        except Exception as e:
            raise ToolError(f"INVALID_IMAGE: could not read {image!r}: {e}") from e
    else:
        size = None

    flux_regions = [
        Region(
            id=r.id,
            box=tuple(r.box),
            desc=r.desc,
            kind=r.kind,
            to=tuple(r.to) if r.to else None,
        )
        for r in regions or []
    ]
    # Region edit of a stored image at its own size → FLUX 3.1 (COS-513).
    use31 = (
        isinstance(source, bytes) and not dimensions and size is not None
        and takes_flux31(*size, flux_regions)
    )
    model = FLUX31_MODEL if use31 else FLUX3_MODEL
    edit_prompt = compose_edit_prompt(instruction, flux_regions, rows=not use31)

    # No size → edit_flux3 keeps the source framing at the 1k tier.
    est_cost = estimate_cost_eur(
        provider="bfl",
        model=cost_model_31(flux31_tier(*size)) if use31
        else cost_model_for(resolution_for(*size) if size else "1k"),
    )
    if not await _confirm_cost(
        ctx, what="Editing this image", estimated_cost_eur=est_cost, provider="bfl"
    ):
        return EditImageResult(**{
            "cancelled": True,
            "response_mode": "cancelled",
            "source_image": source_url,
            "brand_context": context,
            "dimensions": f"{size[0]}x{size[1]}" if size else None,
            "model": model,
            "estimated_cost_eur": est_cost,
        })

    job_id = _ledger.new_request_id()
    sync_wait = 0 if background else max(0, int(settings.sync_wait_seconds))
    params = {
        "operation": "edit",
        "regions": [r.model_dump(exclude_none=True) for r in regions or []],
    }

    def _coro_factory():
        return _render_edit_job(
            job_id=job_id,
            edit_prompt=edit_prompt,
            instruction=instruction,
            source=source,
            source_url=source_url,
            link_source=link_source,
            w=size[0] if size else None,
            h=size[1] if size else None,
            context=context,
            params=params,
            est_cost=est_cost,
            regions31=flux_regions if use31 else None,
        )

    dispatched = await _dispatch_and_maybe_wait(
        job_id=job_id,
        coro_factory=_coro_factory,
        model=model,
        brand=context,
        dimensions=f"{size[0]}x{size[1]}" if size else "source",
        sync_wait_seconds=sync_wait,
        est_cost=est_cost,
    )
    dispatched.setdefault("source_image", source_url)
    return EditImageResult(**dispatched)


@mcp.tool(
    tags={GUEST},
    annotations=ToolAnnotations(
        title="Engineer Image Prompt",
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def generate_prompt(
    prompt: str,
    context: BrandContext | None = None,
    register: Register | None = None,
    model: Model | None = None,
    platform: Platform | None = None,
    mood: str | None = None,
) -> GeneratePromptResult:
    """[image] Generate an engineered image prompt without generating the image.

    Useful for previewing what will be sent to the model, or for manual generation.

    Args:
        prompt: What the image should show.
        context: Brand context for preset injection.
        register: For ``context='casey'`` only — ``personal`` or ``professional``.
        model: Target model (affects prompt style). FLUX/Recraft hints raise
                PROVIDER_TEMPORARILY_DISABLED.
        platform: Target platform (affects dimensions recommendation).
        mood: Emotional register.
    """
    context = caller_brand(context)
    try:
        selected_model = route_model(
            context=context, platform=platform, model_hint=model, intent="raster"
        )
    except ProviderTemporarilyDisabled as e:
        raise ToolError(f"PROVIDER_TEMPORARILY_DISABLED: {e.message}") from e

    parts = []
    if context:
        parts.append(get_preset(context, register=register, prompt=prompt))
    parts.append(prompt)
    if mood:
        parts.append(f"Mood/emotional register: {mood}")

    dimensions = get_dimensions(platform) if platform else (1200, 1200)

    return GeneratePromptResult(**{
        "engineered_prompt": "\n".join(parts),
        "model": selected_model,
        "dimensions": f"{dimensions[0]}x{dimensions[1]}",
        "brand_context": context,
        "register": register,
        "platform": platform,
    })


@mcp.tool(
    annotations=ToolAnnotations(
        title="List Image Models",
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def list_models() -> ModelsResult:
    """[image] List active image generation providers and their capabilities.

    Returns a mapping with ``providers`` (active providers reachable via the
    dispatcher), ``disabled_providers`` (modules in-tree but not dispatched
    per the May 2026 brand collapse), and ``identity_packs`` (brand → bool
    indicating whether an identity pack is currently loaded).
    """
    from mcp_bildsprache.presets import DISABLED_PROVIDERS

    available = []

    if settings.openai_api_key.get_secret_value():
        # model= picks per call; OPENAI_IMAGE_MODEL forces one; else the split.
        available.append({
            "id": "openai",
            "name": "OpenAI gpt-image",
            "models": list(OPENAI_MODELS),
            "default": settings.openai_image_model
            or "gpt-image-2.6-sunburst for identity scenes, else gpt-image-2.5-sunburst",
            "best_for": (
                "Default raster path. Without a model hint, identity scenes "
                "(person reference images) use gpt-image-2.6-sunburst (closest "
                "likeness, bake-off 2026-11-05) and everything else gpt-image-2.5-sunburst. "
                "Strong typography in-image, "
                "sibling-series consistency, reference image support. "
                "gpt-image-2.5-flare is fast; gpt-image-2.5-sunburst is the "
                "premium/editing model (both add xhigh/max quality and "
                "transparent backgrounds). gpt-image-2.6-flare and "
                "gpt-image-2.6-sunburst are the newer pair with the same "
                "controls, by explicit model only. Default quality: medium."
            ),
            "cost": "usage-based, same token rates for every model (real figure in ai_attribution)",
            "rate_limit": "Tier 1: 5 IPM / 100K TPM (sequential dispatch)",
            "status": "available",
            "outputs": {
                "raster": "default: WebP",
                "gif": (
                    "on request only (output='gif'), gpt-image-2.6-flare/-sunburst: "
                    "animated, 512 px frames, 2-16 frames; about 4x a small still "
                    "(~€0.06 for 9 frames), 10-30 s"
                ),
                "svg": (
                    f"on request only (output='svg'), gpt-image-2.6-flare/-sunburst, "
                    f"written by {settings.openai_svg_model}: about €0.25 and about "
                    "2 minutes (job handle, poll get_image_result)"
                ),
            },
        })

    if settings.gemini_api_key.get_secret_value():
        available.append({
            "id": "gemini",
            "name": "Gemini Nano Banana",
            "models": [
                "gemini-nano-banana-2.1",
                "gemini-3-pro-image-preview",
                "gemini-3.1-flash-image-preview",
            ],
            "default": "gemini-3-pro-image-preview",
            "best_for": (
                "Diagram path (default for generate_diagram → Nano Banana Pro: "
                "top editing/control + 4K brand graphics, best in-image text "
                "legibility, 'thinking' pre-render). For raster (model='gemini') "
                "Nano Banana 2.1 leads: Google rates it best on character "
                "consistency; identity scenes get at most 4 person/dog refs."
            ),
            "cost": "~$0.067/image (flash) – ~$0.24/image (Pro, 4K)",  # noqa: RUF001 (typography)
            "status": "available",
        })

    if settings.bfl_api_key.get_secret_value():
        available.append({
            "id": "bfl",
            "name": "FLUX 3 / 3.1 Image",
            "models": [FLUX3_MODEL, FLUX31_MODEL],
            "default": FLUX3_MODEL,
            "best_for": (
                "edit_image only: change one element of an existing image and "
                "leave the rest pixel-stable. Region edits of a stored image run "
                "on FLUX 3.1 (about 7 s, pixel-identical outside 'edit' boxes); "
                "edits without regions run on FLUX 3. Not used by generate_image."
            ),
            "cost": (
                "FLUX 3.1 region edit: $0.03 around 1 MP, $0.042 around 2 MP, $0.06 around 4 MP. "
                "FLUX 3: $0.048 up to ~1 MP, $0.10 up to ~4 MP, $0.61 at 4K"
            ),
            "status": "available",
        })

    loaded = get_loaded_packs()
    identity_packs = {brand: True for brand in loaded}

    return ModelsResult(**{
        "providers": available,
        "disabled_providers": list(DISABLED_PROVIDERS),
        "identity_packs": identity_packs,
        "diagram_capable": ["openai", "gemini"],
        "diagram_formats": ["flow", "sequence", "state"],
    })


@mcp.tool(
    tags={GUEST},
    annotations=ToolAnnotations(
        title="List Recent Generations",
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def list_recent_generations(
    limit: int = 20,
    offset: int = 0,
    brand: BrandContext | None = None,
) -> RecentGenerationsResult:
    """[image] List the most recently generated images (newest first).

    Reads the on-disk artifact index (the same sidecar metadata the gallery
    serves) under the image storage directory and returns each artifact's
    public ``hosted_url`` plus metadata (timestamp, dimensions, brand, model,
    cost, and the stored prompt).

    Recovery use-case: ``generate_image`` / ``generate_diagram`` renders take
    30-80s. If the streamable-HTTP session times out mid-render, the image is
    still written + indexed server-side but the caller never receives the URL.
    This tool surfaces those completed-but-orphaned artifacts so the hosted
    URL is recoverable without re-running (and re-paying for) the generation.

    Does NOT call any provider and incurs no cost — it only reads local
    metadata. An empty result (``total == 0``) is a clean response, not an
    error.

    Args:
        limit: Max artifacts to return (1-500). Clamped into range; values
               below 1 yield an empty page (with the full ``total`` still
               reported). Defaults to 20.
        offset: Number of (filtered, newest-first) artifacts to skip before
                the page. Defaults to 0.
        brand: Optional brand filter. Active brands: ``casey``, ``yorizon``.
               Legacy variants are normalised to their stored directory, so
               e.g. ``casey-berlin`` also matches the ``casey-berlin/`` dir.
               When omitted, artifacts across all brands are returned.
    """
    from mcp_bildsprache.brands import normalize_brand
    from mcp_bildsprache.gallery.index import GalleryIndex

    brand = caller_brand(brand)

    # Build a fresh index off the live storage dir. This is the same cheap
    # filesystem walk the gallery runs on every reindex tick, so it always
    # reflects artifacts written since the gallery's last timer tick —
    # including a render whose response was lost to a session timeout.
    index = GalleryIndex(
        data_dir=Path(settings.image_storage_path),
        public_base_url=settings.image_domain,
    )
    # Offload the per-call filesystem walk so the recovery tool itself can't
    # freeze the event loop (CDI-1312).
    await asyncio.to_thread(index.refresh)

    # Match the caller's brand against stored directory names. New artifacts
    # land under the normalized brand dir (e.g. 'casey'); legacy directories
    # ('casey-berlin', 'cdit') are matched verbatim. Include both the raw and
    # normalized keys so either form resolves.
    brand_filter: list[str] | None = None
    if brand:
        candidates = {brand, normalize_brand(brand)}
        brand_filter = [b for b in candidates if b]

    total, entries = index.filter_and_sort(
        brand=brand_filter,
        sort="created_desc",
        limit=limit,
        offset=offset,
    )

    generations = [e.to_public_dict() for e in entries]
    if is_guest():  # older prompts hold a preset text that describes the other brand
        others = [b for b in CANONICAL_BRANDS if b != settings.guest_brand]
        for g in generations:
            if any(b in g["prompt"].lower() for b in others):
                g["prompt"] = ""
    # Effective (clamped) page size, mirroring GalleryIndex.filter_and_sort.
    effective_limit = max(0, min(limit, 500))
    effective_offset = max(0, offset)

    return RecentGenerationsResult(**{
        "generations": generations,
        "total": total,
        "returned": len(generations),
        "limit": effective_limit,
        "offset": effective_offset,
        "brand": brand,
    })


@mcp.tool(
    annotations=ToolAnnotations(
        title="Generation Outcome Stats",
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def generation_stats(
    days: int | None = 30,
    since: str | None = None,
    limit: int | None = None,
) -> GenerationStatsResult:
    """[image] Per-model success/failure stats from the generation outcome ledger.

    Reads the durable, append-only outcome ledger (CDI-1264) — one record per
    generation ATTEMPT, written on BOTH the success and failure paths — and
    reports attempts / successes / failures and success% grouped by model over a
    time window. Unlike ``list_recent_generations`` (which only sees stored
    *successes*), this surfaces failures (provider errors, timeouts) too, so the
    attempts-vs-model-vs-outcome picture is measurable over time and survives a
    container restart.

    Reads only local JSONL — NO provider call, NO cost. An empty ledger or a
    window with no records returns clean zeros (``totals.attempts == 0``), never
    an error.

    Window resolution: an explicit ``since`` wins; otherwise ``days`` (default
    30) bounds it to ``now - days``; pass ``days=None`` (and no ``since``) for
    all-time. The ledger is tailed newest-first and capped, so even a very large
    ledger answers in bounded memory.

    Outcome vocabulary: ``success`` | ``provider_error`` | ``timeout`` |
    ``teardown_closed_stream`` | ``other``. A torn-down-delivery render is still
    a generation ``success`` (the image was produced + stored) — the
    succeeded-but-undelivered count is surfaced separately under
    ``totals.teardown_closed_stream``.

    Args:
        days: Look-back window in days (default 30). Ignored when ``since`` is
              given. Pass ``None`` (with no ``since``) for the full ledger.
        since: Explicit lower bound as an ISO-8601 timestamp (e.g.
               ``'2026-06-01T00:00:00Z'``). Overrides ``days`` when set.
        limit: Cap on how many of the most-recent records are scanned. Defaults
               to no caller cap (still hard-capped internally for safety).

    Returns:
        ``window`` (the applied bounds), ``totals`` (attempts/successes/failures/
        success_rate/success_pct + delivered vs teardown_closed_stream), and
        ``by_model`` (one row per model with the same counts plus an ``outcomes``
        breakdown).
    """
    since_dt = None
    if since:
        since_dt = _ledger._parse_ts(since)
        if since_dt is None:
            raise ToolError(
                f"INVALID_SINCE: Invalid `since` timestamp {since!r}. Use ISO-8601, "
                "e.g. '2026-06-01T00:00:00Z'."
            )

    # An explicit `since` wins; otherwise fall back to the `days` window. When
    # `since` is provided we do NOT also apply `days`.
    effective_days = None if since_dt is not None else days

    return GenerationStatsResult(**_ledger.compute_stats(
        since=since_dt,
        days=effective_days,
        limit=limit,
    ))


@mcp.tool(
    tags={GUEST},
    annotations=ToolAnnotations(
        title="Get Image Result",
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def get_image_result(
    job_id: str,
    wait_seconds: int = 0,
) -> GetImageResult:
    """[image] Retrieve (or poll for) the result of an async image/diagram render.

    Pair tool for the CDI-1266 async dispatch+poll flow: when ``generate_image`` /
    ``generate_diagram`` returns ``{job_id, status: "pending"}`` (because the
    render exceeded the safe inline budget under the ~60s Cloudflare-portal
    timeout), call this with the ``job_id`` to get the eventual ``hosted_url``.

    Returns ``{job_id, status, ...}`` where ``status`` is one of:

    * ``done``      — the render finished. The full generate_* result is spread in
      at the top level (``hosted_url``, ``model``, ``cost_estimate``,
      ``ai_attribution``, ``latency_ms``, ...).
    * ``pending``   — still rendering. Poll again (optionally raise
      ``wait_seconds`` to long-poll).
    * ``error``     — the render failed; ``error`` carries the message and
      ``error_category`` the exception class.
    * ``not_found`` — the ``job_id`` is unknown to both the in-process registry
      AND the durable ledger (never dispatched, or evicted with no ledger line).

    Resolution order:

    1. The in-process job registry (live status + the exact result dict).
    2. **Durable ledger fallback** (CDI-1264): if the registry has no record
      (container restarted mid/after render, or a different worker handled the
      dispatch), the ledger is consulted by ``request_id == job_id``. A
      ``success`` record yields ``status: "done"`` with its stored ``hosted_url``;
      a failure record yields ``status: "error"``. This makes results recoverable
      across restarts. ``list_recent_generations`` remains the broad recovery path
      when you don't have the ``job_id``.

    Reads only local state (registry + JSONL ledger) — NO provider call, NO cost.

    Args:
        job_id: The id returned by generate_image/generate_diagram in the
            ``{job_id, status: "pending"}`` handle (== the generation request_id).
        wait_seconds: Optional long-poll budget. When > 0, waits up to this many
            seconds (clamped to a safe ceiling under the portal limit) for a
            ``pending`` job to finish before returning. Default 0 = return current
            status immediately so the client controls the poll cadence.
    """
    registry = _jobs.get_registry()

    # Clamp the long-poll budget under the portal read timeout so a poll can
    # never itself be severed by the ~60s gateway.
    budget = max(0, min(int(wait_seconds), int(settings.poll_wait_max_seconds)))

    # Another brand's job is not waited for: the delay alone would show it exists.
    known = registry.get(job_id)
    visible = known is not None and may_see(known.brand)
    record = await registry.wait_for(job_id, timeout=budget) if visible else None
    if record is not None:
        out = record.to_status_dict()
        if is_guest() and not (out.get("ai_attribution") or {}).get("sources"):
            out.pop("source_image", None)  # an edit without sources: the image is another brand's
        out["source"] = "registry"
        return GetImageResult(**out)

    # Registry miss → durable ledger fallback (recoverable across restarts /
    # workers). The ledger keys on request_id, which IS the job_id.
    led = _ledger.find_by_request_id(job_id)
    if led is not None and may_see(led.get("brand")):
        outcome = led.get("outcome")
        if outcome == "success":
            return GetImageResult(**{
                "job_id": job_id,
                "status": "done",
                "hosted_url": led.get("hosted_url"),
                "model": led.get("model"),
                "brand_context": led.get("brand"),
                "dimensions": led.get("requested_size"),
                "latency_ms": led.get("latency_ms"),
                "cost_estimate_eur": led.get("cost_estimate_eur"),
                "source": "ledger",
            })
        # Any non-success ledger outcome is a recorded failure.
        return GetImageResult(**{
            "job_id": job_id,
            "status": "error",
            "model": led.get("model"),
            "brand_context": led.get("brand"),
            "error": led.get("error_message") or outcome,
            "error_category": led.get("error_category"),
            "latency_ms": led.get("latency_ms"),
            "source": "ledger",
        })

    # Unknown everywhere. NOT an error — the caller can retry or fall back to
    # list_recent_generations to browse by metadata.
    return GetImageResult(**{
        "job_id": job_id,
        "status": "not_found",
        "source": "none",
    })


@mcp.tool(
    annotations=ToolAnnotations(
        title="Get Visual Presets",
        read_only_hint=True,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def get_visual_presets(
    context: BrandContext | None = None,
    register: Register | None = None,
) -> VisualPresetsResult:
    """[image] Get visual style presets for image generation. For voice/writing rules, use klartext's generate_text_context (or its klartext://brands/{brand} resource) instead.

    Active brands (May 2026 brand collapse): ``casey`` (with personal/professional
    registers), ``yorizon``. Legacy keys resolve to ``casey``.

    Args:
        context: Specific brand context to retrieve. If omitted, returns all presets.
        register: For ``context='casey'`` only. ``personal`` or ``professional``.
                  When provided, the response preset includes the matching
                  register overlay.
    """
    from mcp_bildsprache.presets import CASEY_REGISTER_OVERLAYS

    loaded = get_loaded_packs()
    if context:
        return VisualPresetsResult(**{
            "context": context,
            "register": register,
            "preset": get_preset(context, register=register),
            "identity_pack_loaded": (
                context in loaded
                or any(b in loaded for b in ("casey", "@casey", "@casey.berlin", "casey-berlin"))
                if context in {"casey", "@casey", "casey-berlin", "@casey.berlin"}
                else context in loaded
            ),
        })
    return VisualPresetsResult(**{
        "presets": PRESETS,
        "casey_register_overlays": CASEY_REGISTER_OVERLAYS,
        "platforms": PLATFORM_SIZES,
        "identity_packs": {brand: True for brand in loaded},
    })


# --- Resources: brand reference data ------------------------------------
#
# Reference data (presets, palette, platform sizes, model capabilities,
# diagram formats, contract/status) is exposed as cacheable, citable
# resources under the `bildsprache://` URI scheme. These mirror the same
# in-memory sources the read tools serve, so a client can fetch context
# once and cache it instead of round-tripping a tool call per lookup.


@mcp.resource(
    "bildsprache://presets",
    name="Brand visual presets",
    description="All brand visual presets plus the casey personal/professional register overlays.",
    mime_type="application/json",
)
def resource_presets() -> dict:
    """Full PRESETS map + casey register overlays (visual DNA per brand)."""
    return {
        "presets": PRESETS,
        "casey_register_overlays": CASEY_REGISTER_OVERLAYS,
    }


@mcp.resource(
    "bildsprache://palette/casey",
    name="Casey botanical palette",
    description="The locked casey botanical colour palette (hex/oklch/role) from the May 2026 brand-decisions doc.",
    mime_type="application/json",
)
def resource_casey_palette() -> dict:
    """Locked casey palette tokens (paper bone, forest moss, ...)."""
    from mcp_bildsprache.presets import CASEY_PALETTE

    return {"brand": "casey", "palette": CASEY_PALETTE}


@mcp.resource(
    "bildsprache://platforms",
    name="Platform sizes",
    description="Platform -> (width, height) auto-sizing table used by generate_image.",
    mime_type="application/json",
)
def resource_platforms() -> dict:
    """Platform sizing table (linkedin-post, blog-hero, og-image, ...)."""
    return {
        "platforms": {name: list(size) for name, size in PLATFORM_SIZES.items()},
    }


@mcp.resource(
    "bildsprache://models",
    name="Image model capabilities",
    description="Active providers + costs, disabled providers, loaded identity packs, and diagram capabilities.",
    mime_type="application/json",
)
async def resource_models() -> dict:
    """Same payload as the list_models tool, addressable as a resource."""
    return (await list_models()).model_dump(mode="json", by_alias=True, exclude_none=True)


@mcp.resource(
    "bildsprache://status",
    name="Server status",
    description="Server version, uptime, and the shared ai_attribution schema + cost-table contract state.",
    mime_type="application/json",
)
def resource_status() -> dict:
    """Contract + version status (mirrors the /health endpoint body)."""
    contract = get_contract_state()
    return {
        "service": "mcp-bildsprache",
        "version": _version,
        "status": "healthy" if contract["healthy"] else "degraded",
        "uptime_seconds": int(
            (datetime.now(UTC) - _start_time).total_seconds()
        ),
        "attribution": {
            "schema_version": contract["schema_version"],
            "cost_table_version": contract["cost_table_version"],
            "providers_available": contract["providers_available"],
        },
    }


# --- Prompts: guided multi-step workflows -------------------------------
#
# These encode the parameter combinatorics of the signature jobs so the
# client follows the intended path (brand -> register -> platform -> mood,
# or Mermaid -> register -> diagram) instead of rediscovering it per call.


@mcp.prompt(
    name="brand_image_brief",
    description="Guided brief for a branded image: walks brand -> register -> platform -> mood, then calls generate_image.",
)
def brand_image_brief(
    subject: str,
    brand: str = "casey",
    register: str = "professional",
    platform: str = "linkedin-post",
    mood: str = "",
) -> str:
    """Compose a brand_image_brief guidance message for generate_image."""
    mood_line = (
        f"- Mood/emotional register: {mood}\n"
        if mood
        else "- Mood: infer from the subject if helpful, else omit\n"
    )
    return (
        "Create a brand-aware image with the `generate_image` tool.\n\n"
        "Decision path (fill each, then call the tool once):\n"
        f"- Subject: {subject}\n"
        f"- context (brand): {brand}  "
        "(active brands: casey, yorizon; legacy keys normalise to casey)\n"
        f"- register: {register}  "
        "(casey only — personal = warmer/kitchen-table, professional = crisper/schematic)\n"
        f"- platform: {platform}  "
        "(drives auto-sizing; or pass explicit dimensions='WxH')\n"
        f"{mood_line}"
        "\nBefore generating you may preview the engineered prompt with "
        "`generate_prompt` (no provider call, no cost). Consult "
        "`bildsprache://presets` and `bildsprache://platforms` for the exact "
        "brand DNA and sizes. Then call `generate_image` and report the "
        "returned hosted_url and ai_attribution cost."
    )


@mcp.prompt(
    name="mermaid_to_diagram",
    description="Guided workflow: take Mermaid source, pick a register, and render a brand-locked diagram via generate_diagram.",
)
def mermaid_to_diagram(
    mermaid: str,
    format: str = "flow",
    register: str = "professional",
) -> str:
    """Compose a mermaid_to_diagram guidance message for generate_diagram."""
    return (
        "Render the following Mermaid source into a brand-locked diagram with "
        "the `generate_diagram` tool.\n\n"
        f"Mermaid source:\n```\n{mermaid.strip()}\n```\n\n"
        "Decision path:\n"
        f"- format: {format}  "
        "(must match the Mermaid header — flow|sequence|state; other Mermaid "
        "types are rejected)\n"
        f"- register: {register}  "
        "(personal = warmer/hand-drawn, professional = crisper/schematic)\n"
        "- Default provider is Gemini Nano Banana Pro (best in-image text); "
        "pass model_hint='openai' only if sibling-series consistency matters.\n\n"
        "Call `generate_diagram(format=..., mermaid=..., register=...)` and "
        "report the returned hosted_url. If you get MERMAID_FORMAT_MISMATCH, "
        "set format to the value named in the error."
    )


class CfAccessHeaderMiddleware:
    """Expose the CF Access identity JWT as an ``Authorization`` bearer.

    Cloudflare Access puts the team-signed JWT in ``Cf-Access-Jwt-Assertion``,
    not ``Authorization`` — so the JWTVerifier never sees it. When that header
    is present (and the request isn't already a ``bmcp_`` or guest bearer: a guest
    must never be upgraded to the owner's login), copy it into
    ``Authorization: Bearer <jwt>`` so the verifier can validate it. No crypto
    here — the JWTVerifier does the signature/aud/exp check.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http":
            headers = scope["headers"]
            cf = next((v for k, v in headers if k == b"cf-access-jwt-assertion"), None)
            authz = next((v for k, v in headers if k == b"authorization"), b"")
            guest_key = settings.mcp_guest_api_key.get_secret_value().encode()
            is_guest_key = bool(guest_key) and hmac.compare_digest(authz[7:].strip(), guest_key)
            if cf and not is_guest_key and not authz.startswith(b"Bearer bmcp_"):
                headers = [(k, v) for k, v in headers if k != b"authorization"]
                headers.append((b"authorization", b"Bearer " + cf))
                scope = {**scope, "headers": headers}
        await self.app(scope, receive, send)


def _install_cf_access_middleware(app) -> None:
    """Enable the CF Access header bridge when Managed OAuth is configured."""
    if settings.cf_access_team_domain and settings.cf_access_aud:
        app.add_middleware(CfAccessHeaderMiddleware)
        logger.info(
            "CF Access auth enabled (team=%s aud=%s…)",
            settings.cf_access_team_domain,
            settings.cf_access_aud[:8],
        )


def _mount_static_files(app) -> None:
    """Mount the image storage directory for static serving."""
    import mimetypes
    from pathlib import Path

    from starlette.exceptions import HTTPException
    from starlette.staticfiles import StaticFiles

    # Ensure image mime types are registered (python:slim may lack these)
    mimetypes.add_type("image/webp", ".webp")
    mimetypes.add_type("image/avif", ".avif")
    mimetypes.add_type("image/svg+xml", ".svg")

    class _ImageFiles(StaticFiles):
        async def get_response(self, path, scope):
            if path.startswith("_"):  # _ledger/: callers and costs, not an image
                raise HTTPException(404)
            response = await super().get_response(path, scope)
            if path.endswith(".svg"):
                response.headers["Content-Security-Policy"] = SVG_CSP
                response.headers["X-Content-Type-Options"] = "nosniff"
            return response

    storage_path = Path(settings.image_storage_path)
    storage_path.mkdir(parents=True, exist_ok=True)

    app.mount("/", _ImageFiles(directory=str(storage_path)), name="images")
    logger.info("Static file serving enabled at %s", storage_path)


def _mount_gallery(app) -> None:
    """Mount the Tailnet-only gallery sub-app at `/gallery`.

    The TailnetOnlyMiddleware is installed on the parent app so that the
    Host-header check fires for every `/gallery/*` request regardless of
    which sub-app ends up handling it.

    Lifespan wiring (2026-05-09 fix): FastMCP's ``http_app()`` provides
    its own parent lifespan that does NOT delegate to mounted sub-apps,
    so the gallery's ``create_gallery_app`` lifespan never fires by
    default — meaning ``GalleryIndex.refresh()`` never runs at startup
    and ``_reindex_loop`` never gets scheduled. The gallery responds to
    requests but the index is empty until someone POSTs ``/api/reindex``
    manually.

    Fix: drive the gallery's startup/shutdown ourselves from this mount
    helper. Initial scan runs synchronously (filesystem walk, no event
    loop required); the periodic reindex task is started inside a
    wrapper around the parent app's existing lifespan so it survives
    FastMCP's ASGI shape.
    """
    import asyncio
    import contextlib
    from contextlib import asynccontextmanager
    from pathlib import Path

    from mcp_bildsprache.gallery.app import create_gallery_app
    from mcp_bildsprache.gallery.index import _reindex_loop
    from mcp_bildsprache.gallery.middleware import TailnetOnlyMiddleware

    if not settings.gallery_enabled:
        logger.info("Gallery disabled via settings")
        return

    data_dir = Path(settings.image_storage_path)
    data_dir.mkdir(parents=True, exist_ok=True)

    gallery_app = create_gallery_app(
        data_dir=data_dir,
        public_base_url=settings.image_domain,
        reindex_interval_seconds=settings.gallery_reindex_interval_seconds,
    )

    # Initial scan: synchronous filesystem walk, runs before uvicorn binds.
    # This guarantees /gallery/api/images returns populated data on the
    # very first request, regardless of how the parent lifespan behaves.
    index = gallery_app.state.gallery_index
    initial_count = index.refresh()
    logger.info(
        "Gallery initial scan: %d entries from %s",
        initial_count,
        data_dir,
    )

    # Mount BEFORE the `/` static mount runs so the `/gallery` prefix wins.
    app.router.routes.insert(0, _build_gallery_mount(gallery_app))
    app.add_middleware(
        TailnetOnlyMiddleware,
        allowed_host=settings.gallery_tailnet_hostname,
    )

    # Wrap the parent's lifespan so the periodic reindex task starts and
    # stops with the parent's ASGI lifespan. Doing this AFTER mounting
    # ensures we wrap whatever FastMCP put in place.
    interval_s = max(1, int(settings.gallery_reindex_interval_seconds))
    parent_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _wrapped_lifespan(scope_app):
        async with parent_lifespan(scope_app):
            task = asyncio.create_task(_reindex_loop(index, interval_s))
            logger.info(
                "Gallery periodic reindex started (interval %ds)",
                interval_s,
            )
            try:
                yield
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    app.router.lifespan_context = _wrapped_lifespan

    logger.info(
        "Gallery mounted at /gallery (tailnet hostname: %s)",
        settings.gallery_tailnet_hostname or "<unset>",
    )


def _build_gallery_mount(gallery_app):
    """Factor out the Mount() construction so it's easy to test."""
    from starlette.routing import Mount

    return Mount("/gallery", app=gallery_app)


def _run_backfill() -> int:
    """One-shot, idempotent ledger backfill from existing gallery sidecars.

    Seeds one ``success`` record per gallery sidecar so the outcome ledger
    (CDI-1264) isn't empty on day one. Idempotent — re-running skips records
    already seeded (keyed by ``backfill:<relative_path>``). NOT run on startup;
    invoke explicitly via ``python -m mcp_bildsprache --backfill``.
    """
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    summary = _ledger.backfill_from_gallery()
    logger.info(
        "Ledger backfill complete: scanned=%d seeded=%d skipped=%d -> %s",
        summary["scanned"],
        summary["seeded"],
        summary["skipped"],
        settings.resolved_ledger_path,
    )
    return 0


def main() -> None:
    """Entry point for the mcp-bildsprache server."""
    import sys

    if "--backfill" in sys.argv[1:]:
        raise SystemExit(_run_backfill())

    if settings.transport == "http":
        # stateless_http=True → eliminates orphaned SSE sessions after CF
        # kills idle connections. See openspec mcp-stateless-transport.
        app = mcp.http_app(transport="streamable-http", stateless_http=True)
        _install_cf_access_middleware(app)
        _mount_gallery(app)
        _mount_static_files(app)
        import uvicorn

        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
        uvicorn.run(app, host=settings.host, port=settings.port)
    else:
        mcp.run()


if __name__ == "__main__":
    main()
