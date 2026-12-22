"""OpenAI GPT Image provider: gpt-image-2, and the 2.5 and 2.6 flare / sunburst models (CDI-1014 §4).

Uses httpx directly (matching the pattern of the other providers) rather
than the `openai` SDK to keep the dependency footprint small. The Images
API is stable enough that a raw POST is fine.

Endpoint: POST https://api.openai.com/v1/images/generations

Defaults:
- model:          per call, else OPENAI_IMAGE_MODEL, else gpt-image-2
- quality:        medium (2.5 and 2.6 models add xhigh and max)
- output_format:  webp (gif and svg on the 2.6 models only, COS-21)
- compression:    90 (only applied for jpeg/webp)
- background:     opaque (transparent only on the 2.5 and 2.6 models, png/webp output)
- moderation:     auto

Guardrails:
- Strip input_fidelity from any caller kwargs (API rejects it for gpt-image-2).
- Reject background="transparent" on gpt-image-2 with a clear error.
- Validate size against OpenAI constraints before dispatch; snap non-
  compliant sizes to the nearest legal size. The existing post-processing
  pipeline trims to the caller's exact target size.
- Exponential backoff on 429 (3 retries, ~30s total budget); after budget
  exhaustion raise a structured RuntimeError the MCP tool surfaces as
  PROVIDER_RATE_LIMITED.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import random
from typing import Any

import httpx

from mcp_bildsprache.config import settings
from mcp_bildsprache.providers.gemini import _probe_mime
from mcp_bildsprache.types import ProviderResult

logger = logging.getLogger(__name__)

OPENAI_IMAGES_URL = "https://api.openai.com/v1/images/generations"
OPENAI_EDITS_URL = "https://api.openai.com/v1/images/edits"

# OpenAI size constraints for gpt-image-2 (from the docs as of 2026-04-24):
#   - max edge <= 3840 px
#   - both edges multiples of 16
#   - aspect ratio <= 3:1
#   - total pixels in [655_360, 8_294_400]
_MAX_EDGE = 3840
_SNAP = 16
_MAX_RATIO = 3.0
_MIN_PIXELS = 655_360
_MAX_PIXELS = 8_294_400

# Models callers may pick. Size limits are the same for all three (docs,
# 2026-09-28); the 2.5 and 2.6 models add xhigh/max quality and transparent
# backgrounds. 2.6 (released 4 Nov 2026) takes the same controls as 2.5.
IMAGE_MODELS = (
    "gpt-image-2",
    "gpt-image-2.5-flare", "gpt-image-2.5-sunburst",
    "gpt-image-2.6-flare", "gpt-image-2.6-sunburst",
)

# /images/edits takes at most 16 input images on every GPT image model (API
# reference, 2026-10-14). Extra refs are dropped from the end, so manifest
# order decides what survives (the person slot comes first).
MAX_REFERENCE_IMAGES = 16

_MIME_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
_OUTPUT_MIME = {
    "webp": "image/webp",
    "png": "image/png",
    "jpeg": "image/jpeg",
    "gif": "image/gif",
    "svg": "image/svg+xml",
}
# GIF and SVG (COS-21): generations only, 2.6 models only, no refs.
SPECIAL_OUTPUTS = ("gif", "svg")
GIF_MODELS = ("gpt-image-2.6-flare", "gpt-image-2.6-sunburst")
# GIF frames go on one sheet that must fit the pixel budget: 1024 px frames do
# not fit at any frame count, 512 px fit up to 16 (5 Nov 2026 bake-off + ofox).
_GIF_MAX_EDGE = 512
_QUALITIES = ("low", "medium", "high", "auto")
_QUALITIES_25 = ("low", "medium", "high", "xhigh", "max", "auto")


def gif_frame_size(width: int, height: int) -> tuple[int, int]:
    """Frame size for GIF output: the caller's aspect, long edge 512, multiples of 16."""
    scale = _GIF_MAX_EDGE / max(width, height)
    return (
        max(_SNAP, round(width * scale / _SNAP) * _SNAP),
        max(_SNAP, round(height * scale / _SNAP) * _SNAP),
    )


def has_25_options(model: str) -> bool:
    """xhigh/max quality and transparent backgrounds: the 2.5 and 2.6 models."""
    return model.startswith(("gpt-image-2.5", "gpt-image-2.6"))


def check_options(model: str, quality: str, background: str, output_format: str = "webp") -> None:
    """Raise ValueError for a quality/background the model does not accept."""
    allowed = _QUALITIES_25 if has_25_options(model) else _QUALITIES
    if quality not in allowed:
        raise ValueError(f"openai: {model} does not support quality '{quality}' (allowed: {allowed})")
    if background == "transparent":
        if not has_25_options(model):
            raise ValueError(
                f"openai: {model} does not support background='transparent'. "
                "Use a 2.5 or 2.6 model (flare or sunburst)."
            )
        if output_format not in ("png", "webp"):
            raise ValueError("openai: a transparent background needs png or webp output")
    elif background not in ("opaque", "auto"):
        raise ValueError(f"openai: unsupported background '{background}'")


# Tier-1 OpenAI rate limit is 5 IPM. Serialise dispatch at the process level
# so concurrent MCP calls don't fan-out and burn the per-minute budget faster
# than the backoff loop can recover. One process-wide gate covers both
# /generations and /edits because the 5 IPM ceiling is shared across the
# images surface.
_OPENAI_DISPATCH_LOCK = asyncio.Semaphore(1)


class OpenAISizeError(ValueError):
    """Raised when the requested size cannot be made OpenAI-compliant."""


class OpenAIRateLimited(RuntimeError):
    """Raised after exponential-backoff budget is exhausted on 429."""


# gpt-image-1-mini accepts only this fixed set (verified empirically against
# the OpenAI Images API on 2026-05-09 — see CHANGELOG / brand-collapse smoke).
# Anything else returns 400 invalid_value. The post-processing pipeline crops
# the response to the caller's exact target dims, so we just pick the closest
# legal size whose aspect ratio matches the request.
_MINI_SIZES: tuple[tuple[int, int], ...] = (
    (1024, 1024),  # square
    (1024, 1536),  # portrait (2:3)
    (1536, 1024),  # landscape (3:2)
)


def _snap_size_for_mini(width: int, height: int) -> tuple[int, int]:
    """Snap to the closest gpt-image-1-mini legal size matching the aspect.

    Picks by aspect-ratio similarity. The post-processing pipeline trims
    the provider response to the caller's exact requested dimensions, so
    the only constraint here is "send a size the API accepts."
    """
    if width <= 0 or height <= 0:
        raise OpenAISizeError(f"invalid dimensions {width}x{height}")

    target_ratio = width / height

    # Rank candidates by absolute log-ratio distance (handles portrait
    # vs landscape symmetrically).
    def _distance(c: tuple[int, int]) -> float:
        cw, ch = c
        return abs(math.log(target_ratio) - math.log(cw / ch))

    return min(_MINI_SIZES, key=_distance)


def _validate_and_snap_size(
    width: int, height: int, model: str = "gpt-image-2"
) -> tuple[int, int]:
    """Return the nearest OpenAI-compliant size for a caller-requested WxH.

    Branches per model:
    - ``gpt-image-1-mini``: snap to one of the three fixed sizes the model
      accepts. Aspect-ratio match wins.
    - ``gpt-image-2`` (and any other gpt-image-2.* dated snapshot): apply
      the looser constraints (≤3840 max edge, multiple of 16, total pixels
      in [655K, 8.3M], aspect ≤3:1).

    Raises OpenAISizeError if the input is fundamentally out of bounds
    (ratio >3:1 or pixels outside the supported range — gpt-image-2 path).
    """
    if width <= 0 or height <= 0:
        raise OpenAISizeError(f"invalid dimensions {width}x{height}")

    if model.startswith("gpt-image-1-mini"):
        return _snap_size_for_mini(width, height)

    # Default: gpt-image-2 family constraints.
    ratio = max(width, height) / min(width, height)
    if ratio > _MAX_RATIO:
        raise OpenAISizeError(
            f"aspect ratio {ratio:.2f}:1 exceeds OpenAI max of 3:1 for {width}x{height}"
        )

    # Cap edges FIRST (proportionally) so an over-sized request like
    # 5000x1700 scales down to fit 3840 max edge before we check pixels.
    if max(width, height) > _MAX_EDGE:
        scale = _MAX_EDGE / max(width, height)
        width = int(width * scale)
        height = int(height * scale)

    pixels = width * height
    if pixels > _MAX_PIXELS:
        raise OpenAISizeError(
            f"pixel count {pixels} exceeds OpenAI max of {_MAX_PIXELS} for {width}x{height}"
        )
    if pixels < _MIN_PIXELS:
        # Caller asked for smaller than OpenAI supports — scale up to the
        # minimum while preserving aspect ratio. Post-crop trims it back.
        scale = math.sqrt(_MIN_PIXELS / pixels)
        width = max(width, int(width * scale))
        height = max(height, int(height * scale))

    # Snap to nearest multiple of 16, capped at max edge.
    width = min(_MAX_EDGE, max(_SNAP, round(width / _SNAP) * _SNAP))
    height = min(_MAX_EDGE, max(_SNAP, round(height / _SNAP) * _SNAP))

    # Final sanity — after snapping pixel count could dip below min.
    if width * height < _MIN_PIXELS:
        scale = math.sqrt(_MIN_PIXELS / (width * height))
        width = min(_MAX_EDGE, round(width * scale / _SNAP) * _SNAP)
        height = min(_MAX_EDGE, round(height * scale / _SNAP) * _SNAP)

    return width, height


def _strip_unsupported_kwargs(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Drop parameters gpt-image-2 does not accept."""
    cleaned = dict(kwargs)
    if cleaned.pop("input_fidelity", None) is not None:
        logger.debug("openai: stripped input_fidelity (not supported on gpt-image-2)")
    return cleaned


async def generate_openai(
    prompt: str,
    width: int = 1024,
    height: int = 1024,
    *,
    reference_images: list[bytes] | None = None,
    model: str | None = None,
    quality: str = "medium",
    output_format: str = "webp",
    output_compression: int = 90,
    background: str = "opaque",
    moderation: str = "auto",
    stream: bool = False,
    frame_count: int | None = None,
    frame_duration_ms: int | None = None,
    api_key: str | None = None,
    **kwargs: Any,
) -> ProviderResult:
    """Generate an image using an OpenAI GPT Image model.

    Args:
        prompt: Text prompt.
        width / height: Caller-requested pixel dimensions. Snapped to the
            nearest OpenAI-compliant size for the API call; the existing
            pipeline trims to the exact requested size post-download.
        reference_images: Sent to /images/edits as ``image[]`` uploads with
            their real mime type, at most MAX_REFERENCE_IMAGES (extras are
            dropped with a WARN).
        model: One of IMAGE_MODELS; None → OPENAI_IMAGE_MODEL.
        quality: "low" | "medium" | "high" | "auto" (+ "xhigh" | "max" on
            the 2.5 and 2.6 models). Default "medium".
        output_format: "webp" (default), "png", or "jpeg"; "gif" or "svg"
            on the 2.6 models only (no reference images). GIF frames are 512 px
            on the long edge; SVG sends ``svg.model`` = OPENAI_SVG_MODEL and
            returns the author's tokens as ``usage["svg_usage"]``.
        output_compression: 0-100. Only applied for jpeg/webp.
        background: "opaque" | "auto" | "transparent" ("transparent" only on
            the 2.5 and 2.6 models with png/webp output).
        moderation: "auto" | "low". Default "auto".
        stream: Not supported in v1 — rejected with a clear error.
        frame_count / frame_duration_ms: GIF only (API: 2-16 frames, >= 20 ms).
        api_key: Key to bill instead of OPENAI_API_KEY.

    Returns:
        ProviderResult with raw bytes, usage block, revised_prompt (when
        OpenAI returns one), and model_version pinned to the model id used.

    Raises:
        ValueError: OPENAI_API_KEY not set, invalid params for the model,
            streaming requested.
        OpenAISizeError: size inputs fundamentally out of bounds.
        OpenAIRateLimited: 429 after retry budget.
        httpx.HTTPStatusError: other HTTP errors propagated to caller.
    """
    api_key = api_key or settings.openai_api_key.get_secret_value()
    if not api_key:
        raise ValueError("OPENAI_API_KEY not configured")

    if stream:
        raise ValueError("openai: streaming is not enabled in v1")

    model = model or settings.openai_image_model or "gpt-image-2"
    check_options(model, quality, background, output_format)
    special = output_format in SPECIAL_OUTPUTS
    if special and model not in GIF_MODELS:
        raise ValueError(f"openai: {output_format} output needs {' or '.join(GIF_MODELS)}, not {model}")
    if special and reference_images:
        raise ValueError(f"openai: {output_format} output takes no reference images")

    # Strip params gpt-image-2 rejects.
    _strip_unsupported_kwargs(kwargs)

    if output_format == "gif":
        snapped_w, snapped_h = gif_frame_size(width, height)
    else:
        snapped_w, snapped_h = _validate_and_snap_size(width, height, model=model)
    size = f"{snapped_w}x{snapped_h}"

    headers_json = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    headers_multipart = {
        "Authorization": f"Bearer {api_key}",
        # Don't set Content-Type — httpx sets the multipart boundary.
    }

    if reference_images and len(reference_images) > MAX_REFERENCE_IMAGES:
        logger.warning(
            "openai: %d reference images, sending the first %d",
            len(reference_images),
            MAX_REFERENCE_IMAGES,
        )
        reference_images = reference_images[:MAX_REFERENCE_IMAGES]
    probed = [(_probe_mime(i, b), b) for i, b in enumerate(reference_images or [])]

    # An SVG takes about 2 minutes (the text model writes it), past the 120 s default.
    timeout = 300.0 if output_format == "svg" else 120.0
    async with httpx.AsyncClient(timeout=timeout) as client, _OPENAI_DISPATCH_LOCK:
        if probed:
            # Reference-bearing path: POST /v1/images/edits with multipart
            # `image[]` uploads. Per the brief's hero shots (which used
            # `image[]=dog-2.jpg`), the edits endpoint is the canonical way
            # to generate identity-aware images on gpt-image-2.
            logger.info(
                "openai: routing to /images/edits with %d reference image(s)",
                len(reference_images),
            )
            data_form: list[tuple[str, Any]] = [
                ("model", (None, model)),
                ("prompt", (None, prompt)),
                ("size", (None, size)),
                ("quality", (None, quality)),
                ("n", (None, "1")),
                ("output_format", (None, output_format)),
                ("background", (None, background)),
            ]
            if output_format in ("jpeg", "webp"):
                data_form.append(
                    ("output_compression", (None, str(int(output_compression))))
                )
            files: list[tuple[str, tuple[str, bytes, str]]] = []
            for idx, (mime, ref_bytes) in enumerate(probed):
                files.append(
                    (
                        "image[]",
                        (f"reference_{idx}.{_MIME_EXT[mime]}", ref_bytes, mime),
                    )
                )
            response = await _post_multipart_with_backoff(
                client, OPENAI_EDITS_URL, data_form + files, headers_multipart
            )
        else:
            payload: dict[str, Any] = {
                "model": model,
                "prompt": prompt,
                "size": size,
                "quality": quality,
                "n": 1,
                "output_format": output_format,
                "moderation": moderation,
            }
            if not special:  # the bake-off's gif/svg calls sent no background
                payload["background"] = background
            if output_format == "gif":
                if frame_count is not None:
                    payload["frame_count"] = frame_count
                if frame_duration_ms is not None:
                    payload["frame_duration_ms"] = frame_duration_ms
            if output_format == "svg":
                payload["svg"] = {"model": settings.openai_svg_model}
            # output_compression only valid for jpeg/webp
            if output_format in ("jpeg", "webp"):
                payload["output_compression"] = int(output_compression)
            response = await _post_with_backoff(client, payload, headers_json)

    data = response.json()
    if not data.get("data"):
        raise ValueError(f"openai: empty response data: {data}")

    entry = data["data"][0]
    b64 = entry.get("b64_json")
    if not b64:
        raise ValueError(f"openai: response missing b64_json: {entry}")
    image_bytes = base64.b64decode(b64)

    mime = _OUTPUT_MIME.get(output_format, "image/webp")

    usage = data.get("usage") or {}
    if data.get("svg_usage"):
        # The SVG author's tokens; attribution prices them on their own row.
        usage = {**usage, "svg_usage": data["svg_usage"]}
    revised_prompt = entry.get("revised_prompt")

    # Compute a legacy cost string for backward-compat. The authoritative
    # cost lives in ai_attribution; this string is what pre-attribution
    # callers still read.
    cost_estimate = _legacy_cost_string(model, usage)

    return ProviderResult(
        image_data=image_bytes,
        mime_type=mime,
        model=model,
        cost_estimate=cost_estimate,
        usage=usage,
        revised_prompt=revised_prompt,
        model_version=model,
        provenance_flags={"synthid": False, "c2pa": False},
    )


async def _post_with_backoff(
    client: httpx.AsyncClient, payload: dict[str, Any], headers: dict[str, str]
) -> httpx.Response:
    """POST JSON to /images/generations with exponential backoff on 429.

    Budget: 3 retries, ~30s total. On a non-429 4xx/5xx, raises with the
    response body included so the caller can see what OpenAI complained
    about (otherwise the default raise_for_status() strips the body).
    """
    delays = (1.0, 4.0, 10.0)
    for attempt, delay in enumerate((*delays, None)):
        response = await client.post(OPENAI_IMAGES_URL, json=payload, headers=headers)
        if response.status_code != 429:
            _raise_for_status_with_body(response)
            return response
        if delay is None:
            logger.error(
                "event=image_rate_limited provider=openai endpoint=generations "
                "attempts=%d budget_exhausted=true",
                len(delays),
            )
            raise OpenAIRateLimited(
                "openai: 429 after retry budget exhausted (3 retries, ~15s)"
            )
        jittered = delay * (0.75 + 0.5 * random.random())
        logger.warning(
            "openai: 429 on attempt %d — sleeping %.1fs before retry",
            attempt + 1,
            jittered,
        )
        await asyncio.sleep(jittered)
    raise OpenAIRateLimited("openai: unreachable backoff exit")


async def _post_multipart_with_backoff(
    client: httpx.AsyncClient,
    url: str,
    files: list[tuple[str, Any]],
    headers: dict[str, str],
) -> httpx.Response:
    """POST multipart to /images/edits with exponential backoff on 429.

    The `files` list mixes form fields (tuple value `(None, value)`) and
    file uploads (tuple value `(filename, bytes, mime)`); httpx accepts
    both shapes in the `files=` kwarg.
    """
    delays = (1.0, 4.0, 10.0)
    for attempt, delay in enumerate((*delays, None)):
        response = await client.post(url, files=files, headers=headers)
        if response.status_code != 429:
            _raise_for_status_with_body(response)
            return response
        if delay is None:
            logger.error(
                "event=image_rate_limited provider=openai endpoint=edits "
                "attempts=%d budget_exhausted=true",
                len(delays),
            )
            raise OpenAIRateLimited(
                "openai: 429 after retry budget exhausted (edits endpoint)"
            )
        jittered = delay * (0.75 + 0.5 * random.random())
        logger.warning(
            "openai (edits): 429 on attempt %d — sleeping %.1fs before retry",
            attempt + 1,
            jittered,
        )
        await asyncio.sleep(jittered)
    raise OpenAIRateLimited("openai: unreachable backoff exit (edits)")


def _raise_for_status_with_body(response: httpx.Response) -> None:
    """Raise HTTPStatusError on 4xx/5xx, including the response body in the
    message so log readers can see *why* OpenAI rejected the call.
    """
    if response.is_success:
        return
    body_snippet = response.text[:600] if response.text else "(empty body)"
    logger.warning(
        "openai: HTTP %d for %s — body: %s",
        response.status_code,
        response.url,
        body_snippet,
    )
    response.raise_for_status()


def _legacy_cost_string(model: str, usage: dict[str, Any]) -> str:
    """Approximate cost string from usage counts (backward-compat display only).

    The authoritative figure comes from attribution.compute_cost via the
    shared cost table. This is purely for the legacy `cost_estimate` field
    in case the attribution path is disabled.
    """
    # Published rates per 1M tokens (2026-04-24):
    rates = {
        "gpt-image-2": (8.0, 30.0),
        "gpt-image-2.5-flare": (8.0, 30.0),
        "gpt-image-2.5-sunburst": (8.0, 30.0),
        "gpt-image-2.6-flare": (8.0, 30.0),
        "gpt-image-2.6-sunburst": (8.0, 30.0),
        "gpt-image-1.5": (8.0, 32.0),
        "gpt-image-1-mini": (2.5, 8.0),
    }
    rate_in, rate_out = rates.get(model, (8.0, 30.0))
    in_tokens = usage.get("input_tokens") or 0
    out_tokens = usage.get("output_tokens") or 0
    usd = in_tokens * rate_in / 1_000_000 + out_tokens * rate_out / 1_000_000
    return f"${usd:.4f}"
