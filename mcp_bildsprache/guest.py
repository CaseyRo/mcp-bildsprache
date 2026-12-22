"""The guest caller: a second bearer key locked to one brand, with a monthly cap (COS-868).

A proxy in front of the server sends one stored key per login, so the key is the only thing
that tells callers apart. The guest's token carries ``GUEST_ORG`` as its scope (the scope and
not the client_id, which MultiAuth rewrites); the owner's token carries none. The guest reaches
only components tagged ``guest``, so a new tool, resource or prompt stays closed until tagged.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any
from urllib.parse import unquote, urlsplit

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import AuthMiddleware
from fastmcp.utilities.authorization import AuthContext

from mcp_bildsprache import jobs, ledger
from mcp_bildsprache.brands import normalize_brand
from mcp_bildsprache.config import settings

logger = logging.getLogger(__name__)

TAG = "guest"

INSTRUCTIONS = """\
Bildsprache turns a text prompt into a hosted image in the brand `{brand}`, the only brand
of this login and the default everywhere.

- `generate_image`: render an image. `platform` or `dimensions` sets the size.
- `edit_image`: change one thing in an image of this brand, or in any public https image.
- `generate_prompt`: preview the engineered prompt, free of charge.
- `get_image_result`: poll a render that came back as `{{job_id, status: "pending"}}`.
- `list_recent_generations`: the newest images of this brand.

Stored images are public to anyone with the URL. Renders cost money and count against a
monthly cap; they run one at a time.
"""


def is_guest() -> bool:
    """True when this request carries the guest key."""
    token = get_access_token()
    return token is not None and settings.guest_org in token.scopes


def current_caller() -> str:
    """Who pays for this request: the guest's org, or ``owner``."""
    return settings.guest_org if is_guest() else ledger.OWNER


def caller_brand(brand: str | None) -> str | None:
    """The brand to use: unchanged for the owner, always ``GUEST_BRAND`` for the guest."""
    if not is_guest():
        return brand
    own = settings.guest_brand
    if brand is not None and normalize_brand(brand) != own:
        raise ToolError(f"BRAND_NOT_ALLOWED: this login only has the brand '{own}'. Omit it, or pass '{own}'.")
    return own


def may_see(brand: str | None) -> bool:
    """Whether this caller may reach a stored image or job of ``brand``."""
    return not is_guest() or normalize_brand(brand) == settings.guest_brand


# Strict on purpose: user info, backslashes, encoded or non-ASCII hosts can hide our own host.
_EXTERNAL_URL = re.compile(r"https?://([a-z0-9.-]+)(?::\d*)?((?:[/?#][^\\\s]*)?)", re.ASCII | re.IGNORECASE)


def guest_image_ref(image: str) -> str:
    """What the guest's ``image`` points at: a storage path for any URL on one of our own
    hosts, the URL itself when it is external, "" when it can't be told.

    Without this a URL that ``resolve_stored_image`` doesn't recognise (other case, a port,
    an encoded path) would go to the provider as external, and it would fetch another
    brand's public image.
    """
    if ":" not in image:
        return image
    match = _EXTERNAL_URL.fullmatch(image)
    if match is None:
        return ""
    # shortcut: only the hosts in the settings count as ours, add a setting if another one serves the images
    own = {
        urlsplit(settings.image_domain).hostname,
        urlsplit(settings.base_url).hostname,
        (settings.gallery_tailnet_hostname or "").lower(),
    }
    if match[1].lower().rstrip(".") not in own:
        return image
    return unquote(re.split(r"[?#]", match[2], maxsplit=1)[0])


def check_cap(org: str, running_eur: float = 0.0) -> None:
    """Refuse when this month's ledger cost plus ``running_eur`` has reached the cap."""
    path = settings.resolved_ledger_path
    try:  # the ledger's readers and writer swallow errors, which here would mean "nothing spent"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.open("a+").close()
    except OSError as e:
        logger.error("guest render refused, ledger not readable and writable: %s", e)
        raise ToolError("SPENDING_UNKNOWN: this month's spending can't be checked, so nothing is rendered.") from e
    cap = settings.guest_monthly_cap_eur
    if ledger.month_cost_eur(org) + running_eur < cap:
        return
    reset = (ledger.month_start() + timedelta(days=32)).replace(day=1)
    raise ToolError(
        f"MONTHLY_CAP_REACHED: the cap of €{cap:.2f} for this login is used up, running renders "
        f"included. It resets on {reset:%Y-%m-%d} (00:00 UTC)."
    )


_RENDER_LOCK = asyncio.Lock()


async def render_in_turn(job_id: str, org: str, render: Callable[[], Awaitable[Any]]) -> Any:
    """Run a guest render after the previous one, re-reading the ledger first.

    The estimate reserved at dispatch ignores quality, so parallel renders could pass the cap
    by several images; one at a time, only the last one can.
    """
    registry = jobs.get_registry()
    async with _RENDER_LOCK:
        try:
            check_cap(org, registry.reserved_eur(org, finished_only=True))  # those whose row was not written
        except ToolError as e:
            registry.release(job_id)
            registry.mark_error(job_id, error=str(e), error_category="ToolError")
            raise
        return await render()


def _may_use(ctx: AuthContext) -> bool:
    return ctx.token is None or settings.guest_org not in ctx.token.scopes or TAG in ctx.component.tags


class GuestMiddleware(AuthMiddleware):
    """Closes everything untagged to the guest; the owner's requests pass untouched."""

    def __init__(self) -> None:
        super().__init__(auth=_may_use)

    async def __call__(self, context, call_next):
        if not is_guest():
            return await call_next(context)
        return await super().__call__(context, call_next)

    async def on_initialize(self, context, call_next):
        return _own_instructions(await call_next(context))

    async def on_discover(self, context, call_next):
        return _own_instructions(await call_next(context))


def _own_instructions(result: Any) -> Any:
    text = INSTRUCTIONS.format(brand=settings.guest_brand)
    if result is None:
        return result
    if isinstance(result, dict):  # server/discover may answer with the raw payload
        return {**result, "instructions": text}
    return result.model_copy(update={"instructions": text})
