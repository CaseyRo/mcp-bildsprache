"""Configuration loaded from environment variables."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings

from mcp_bildsprache.brands import CANONICAL_BRANDS

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    # Image provider API keys.
    #
    # Active providers (May 2026 brand collapse): openai (raster default,
    # also accepts gpt-image-* hints) and gemini (diagram default for
    # generate_diagram).
    gemini_api_key: SecretStr = SecretStr("")
    openai_api_key: SecretStr = SecretStr("")
    # Black Forest Labs. Optional: only edit_image (FLUX 3) needs it.
    bfl_api_key: SecretStr = SecretStr("")

    # OpenAI image model. Empty (default) = generate_image picks per call:
    # gpt-image-2.6-sunburst for identity scenes, gpt-image-2.5-sunburst otherwise
    # (bake-off 2026-11-05). Set it (e.g. to pin a snapshot) to force one model.
    openai_image_model: str = ""
    # Text model that writes the SVG for output="svg" (COS-21). Needs a row in
    # the cost table (_shared/provider_costs.v1.yaml) to be priced.
    openai_svg_model: str = "gpt-5.5"

    # Image hosting
    enable_hosting: bool = True
    image_domain: str = "https://img.cdit-works.de"
    image_storage_path: str = "/data/images"

    # Generation outcome ledger (CDI-1264). Append-only JSONL on the same
    # persistent volume as the gallery, recording one record per generation
    # ATTEMPT (success AND failure) so attempts-vs-model-vs-outcome is
    # measurable over time — failures otherwise live only in ephemeral
    # container logs and vanish on restart. Writes are best-effort and never
    # break a generation. When ``ledger_path`` is unset (the default) it is
    # derived from ``image_storage_path`` as
    # ``<image_storage_path>/_ledger/generations.jsonl``.
    ledger_enabled: bool = True
    ledger_path: str = ""

    # Async dispatch+poll budget (CDI-1266). Clients reach this server through a
    # Cloudflare-managed MCP portal with a hard ~60s upstream read timeout we
    # cannot change; gpt-image-2 / Nano-Banana-Pro renders take 50-80s, so a
    # synchronous generate_image response is severed by the portal (-32001) even
    # though the render completes server-side.
    #
    # generate_image / generate_diagram dispatch the render in the BACKGROUND
    # (detached from the request scope so it survives request teardown) and then
    # inline-wait up to `sync_wait_seconds` for it to finish. Fast renders return
    # the hosted_url inline (backward compatible); slow ones return a {job_id,
    # status: "pending"} handle the caller polls with get_image_result. Set well
    # under the ~60s portal limit. `background=True` (per call) or
    # `sync_wait_seconds=0` forces an immediate job-handle return.
    # ponytail: must stay UNDER the CF portal's real request budget (the old 40
    # assumed ~60s and never delivered — renders -32001'd). Returning the {job_id}
    # handle at 20s gets it back before the portal severs; the client then polls
    # get_image_result. Tune via SYNC_WAIT_SECONDS once the portal's exact cap is known.
    sync_wait_seconds: int = 20
    # Long-poll ceiling for get_image_result(wait_seconds=...). Caller-supplied
    # wait_seconds is clamped to this so a poll can never exceed the portal budget.
    poll_wait_max_seconds: int = 20

    # Identity packs (personal likeness reference images; private volume)
    identity_dir: Path = Path("/data/identity")
    identity_enabled: bool = True

    # Server transport
    transport: Literal["stdio", "http"] = "stdio"
    host: str = "127.0.0.1"
    port: int = 8000

    # MCP server auth
    mcp_bildsprache_api_key: SecretStr = SecretStr("")
    mcp_bildsprache_public_url: str = ""

    # Optional second bearer key for a guest organisation (COS-868, guest.py).
    # Unset = no guest. Set = org, brand and cap are required.
    mcp_guest_api_key: SecretStr = SecretStr("")
    guest_org: str = ""  # the guest token's scope, and the ledger's `caller`
    guest_brand: str = ""  # one of the active brands
    guest_monthly_cap_eur: float = Field(default=0.0, allow_inf_nan=False)
    guest_openai_api_key: SecretStr = SecretStr("")  # empty = the shared key

    # Keycloak OIDC. Enabled when KEYCLOAK_CLIENT_SECRET is set; the issuer
    # (e.g. https://auth.example.com/realms/<realm>) is then required and the
    # server refuses to start without it.
    keycloak_issuer: str = ""
    keycloak_audience: str = "mcp-bildsprache"
    keycloak_client_id: str = "mcp-bildsprache"
    keycloak_client_secret: SecretStr = SecretStr("")

    # Cloudflare Access (Managed OAuth). When both are set,
    # a request carrying a valid Cf-Access-Jwt-Assertion (team-signed, aud-matched)
    # authenticates without a bmcp_ bearer — the portal-less GitHub-gated path.
    cf_access_team_domain: str = ""  # e.g. <team>.cloudflareaccess.com
    cf_access_aud: str = ""          # the Access application AUD tag

    # Gallery (Tailnet-only browse/download UI)
    gallery_enabled: bool = True
    gallery_reindex_interval_seconds: int = 300
    gallery_tailnet_hostname: str | None = None
    gallery_soft_zip_cap_mb: int = 250

    model_config = {"env_prefix": "", "case_sensitive": False}

    def model_post_init(self, __context: Any) -> None:
        missing = []
        if not self.gemini_api_key.get_secret_value():
            missing.append("GEMINI_API_KEY")
        if not self.openai_api_key.get_secret_value():
            missing.append("OPENAI_API_KEY")
        if missing:
            logger.warning("Missing API keys: %s — those providers will be unavailable", ", ".join(missing))

        self._check_guest()

    def _check_guest(self) -> None:
        # SystemExit, not a pydantic error: that one prints its input, the keys included.
        guest_key = self.mcp_guest_api_key.get_secret_value()
        if not guest_key:
            return
        problem = None
        if re.search(r"\s", guest_key):  # HTTP strips it, so "<owner's key> " would log in as the owner
            problem = "MCP_GUEST_API_KEY must not contain whitespace"
        elif guest_key == self.mcp_bildsprache_api_key.get_secret_value():
            problem = "MCP_GUEST_API_KEY must differ from MCP_BILDSPRACHE_API_KEY"
        elif not guest_key.startswith("bmcp_"):  # CfAccessHeaderMiddleware knows a guest key by it
            problem = "MCP_GUEST_API_KEY must start with 'bmcp_'"
        elif not re.fullmatch(r"[A-Za-z0-9._-]+", self.guest_org) or self.guest_org.lower() == "owner":
            problem = "GUEST_ORG must be one word (letters, digits, '.', '_', '-') and not 'owner'"
        elif self.guest_brand not in CANONICAL_BRANDS:
            problem = f"GUEST_BRAND must be one of {', '.join(CANONICAL_BRANDS)}"
        elif self.guest_monthly_cap_eur <= 0:
            problem = "GUEST_MONTHLY_CAP_EUR must be a positive number"
        elif not self.ledger_enabled:
            problem = "LEDGER_ENABLED must stay on, the guest's cap is counted from the ledger"
        if problem:
            raise SystemExit(f"{problem}. Refusing to start with a guest key.")

    def ensure_api_key(self) -> str:
        """Return the API key, generating one if not configured."""
        existing = self.mcp_bildsprache_api_key.get_secret_value()
        if existing:
            return existing

        from mcp_bildsprache.auth import generate_api_key

        key = generate_api_key()
        self.mcp_bildsprache_api_key = SecretStr(key)
        logger.warning("Generated API key: %s (set MCP_BILDSPRACHE_API_KEY to persist)", key)
        return key

    @property
    def base_url(self) -> str:
        """Public URL for OAuth metadata, or computed from host:port."""
        if self.mcp_bildsprache_public_url:
            return self.mcp_bildsprache_public_url.rstrip("/")
        return f"http://{self.host}:{self.port}"

    @property
    def resolved_ledger_path(self) -> Path:
        """Absolute path to the generation outcome ledger (JSONL).

        Defaults to ``<image_storage_path>/_ledger/generations.jsonl`` so the
        ledger lives on the same persistent volume as the gallery (survives a
        container restart). The ``_ledger`` directory sits *outside* any brand
        prefix, so the static mount never serves it. Set ``LEDGER_PATH`` to
        override with an explicit file path.
        """
        if self.ledger_path:
            return Path(self.ledger_path)
        return Path(self.image_storage_path) / "_ledger" / "generations.jsonl"


settings = Settings()
