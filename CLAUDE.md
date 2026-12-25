# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

FastMCP 4 server that exposes brand-aware image generation as MCP tools. The active dispatched providers are OpenAI (raster default at medium quality: gpt-image-2.6-sunburst for identity scenes, gpt-image-2.5-sunburst otherwise (bake-off 2026-11-05), via `server.py::_pick_raster_model`; `OPENAI_IMAGE_MODEL` forces one; `model` can pick `gpt-image-2.5-flare` / `gpt-image-2.5-sunburst` or the 2.6 pair `gpt-image-2.6-flare` / `gpt-image-2.6-sunburst` (COS-5, same controls) per call, with `quality` and `transparent` options) and Google Gemini (Nano Banana Pro `gemini-3-pro-image-preview` for diagrams; raster by explicit hint only, trying Nano Banana 2.1 `gemini-nano-banana-2.1` first, then Nano Banana 2 `gemini-3.1-flash-image-preview`. Gemini caps character images per call, so identity refs are spread one per slot to `GEMINI_MAX_CHARACTER_REFS` = 4; 2.1 has no cost-table row yet, so it is unpriced). Black Forest Labs FLUX (needs `BFL_API_KEY`) backs `edit_image` only: FLUX 3.1 (`flux-3.1-image`) for region edits of a stored image at its own size, FLUX 3 (`flux-3-image`) for every other edit (COS-513). There is no automatic cross-provider fallback: a provider error fails the job. The FLUX.2 and Recraft modules and the `FALLBACKS` map were deleted on 2026-06-30; FLUX/Recraft hints to `generate_image`/`generate_diagram` are still rejected with `ProviderTemporarilyDisabled` so the tool schema did not change. It injects a brand visual preset, generates via the provider API, then runs a post-processing pipeline (resize/crop → WebP → EXIF provenance) and stores the result on disk to be served under `https://img.cdit-works.de`.

### MCP tool surface

`server.py` exposes these tools: `generate_image` (the full raster pipeline described below), `generate_diagram` (Mermaid-aware flow/sequence/state diagrams via Gemini Nano Banana Pro by default), `edit_image` (FLUX edit of an existing image: instruction + optional bounding-box regions, stored as a new image), `get_image_result` (CDI-1266 — poll for an async-dispatched render's result by `job_id`), `generate_prompt` (prompt engineering only, no provider call), `list_models` (capabilities/costs per provider — splits active vs. disabled), `get_visual_presets` (returns the `PRESETS` dict + `CASEY_REGISTER_OVERLAYS`, optionally filtered by `context` and `register`), `list_recent_generations` (newest-first artifact index — recovery path), and `generation_stats` (per-model outcome stats from the CDI-1264 ledger). When adding tools, keep the heavy lifting in helper modules — tool bodies should stay thin orchestrators.

**Async dispatch+poll (CDI-1266):** `generate_image` / `generate_diagram` reach clients through a Cloudflare-managed MCP portal with a hard ~60s upstream read timeout. gpt-image-2 / Nano-Banana-Pro renders take 50-80s, so a synchronous response is severed (`-32001`) even though the render completes server-side. Fix: the render is dispatched on a DETACHED background task (`jobs.spawn_detached` — a module-level strong-ref task set on the running loop, NOT bound to the request's cancellation scope, so it survives request teardown) and the tool inline-waits only up to `SYNC_WAIT_SECONDS` (default 20s, under the portal limit). Fast renders return the `hosted_url` inline (backward compatible); slow ones return `{job_id, status: "pending", poll_with: {tool: "get_image_result", wait_seconds: 20}}`. `job_id` IS the CDI-1264 ledger `request_id`, so `get_image_result` resolves from the in-process registry first and falls back to the durable ledger by that id (recoverable across restarts/workers). The detached render owns its own ledger write (success AND failure) — the CDI-1264 ledger still fires on the async path.

**GIF and SVG (COS-21):** `generate_image(output="gif"|"svg")`, only when a caller asks (they cost more). GPT Image 2.6 only (no `model` = gpt-image-2.6-flare), no reference images. Skips the WebP pipeline: the file is stored as returned (`.gif` / `.svg`). GIF frames are 512 px on the long edge (1024 px frames do not fit OpenAI's frame sheet). SVG sends `svg.model` = `OPENAI_SVG_MODEL` (default gpt-5.5), takes about 2 minutes (300 s HTTP timeout, job + poll), and its `svg_usage` is priced on that model's cost-table row. Every `.svg` on the static mount carries a script-blocking CSP (`SVG_CSP`). The ledger line carries `output` for gif/svg. The pre-call cost estimate is per output too (COS-37, `estimate_cost_eur(output=)`): GIF from about 900 sheet plus 130 output tokens per frame; non-square frames (512x272) confirmed live 6 Nov 2026, SVG adds a reference gpt-5.5 author usage; both calibrated on the 5 Nov live renders.

### Module map

- `server.py` — FastMCP app, tool definitions, orchestration, HTTP static mount.
- `providers/` — `openai.py` and `gemini.py`. Each exports an async `generate_*(prompt, width, height, ...)` returning `ProviderResult`. Dumb bytes-fetchers; no brand/sizing logic. `bfl.py` is the FLUX edit provider (`edit_flux3`, `edit_flux31`, `compose_edit_prompt`); it is not in `PROVIDERS` and only `edit_image` calls it.
- `presets.py` — `PRESETS` (active brands: `casey`, `yorizon`), `CASEY_PALETTE`, `CASEY_REGISTER_OVERLAYS`, `PLATFORM_SIZES`, `PRESET_BUNDLES` (`"<register>/<platform>"` → `generate_image(presets=)`), `route_model` (intent="raster"|"diagram"), `get_dimensions`, `get_preset(context, register)`. `ACTIVE_PROVIDERS` and `DISABLED_PROVIDERS` are surfaced via `list_models`.
- `diagrams.py` — `parse_mermaid` (flowchart/sequenceDiagram/stateDiagram only) and `compose_render_brief` (palette-injected, register-tilted prompt for the image model). Other Mermaid types raise `MermaidParseError`.
- `pipeline.py` — `process_image` (resize/crop → WebP → EXIF).
- `jobs.py` — async dispatch+poll core (CDI-1266): `JobRegistry` (in-process `job_id -> JobRecord`, pending|done|error + long-poll `wait_for`) and `spawn_detached` (run a render on the event loop detached from the request scope, held by a module-level strong-ref set so it survives request teardown and isn't GC'd mid-flight).
- `ledger.py` — append-only JSONL outcome ledger (CDI-1264) + `find_by_request_id` (the CDI-1266 durable fallback used by `get_image_result`).
- `storage.py` — `store_image` / `store_raw_image`, slug collisions, JSON sidecars. `resolve_stored_image` maps a hosted URL or storage path back to the file (never outside the storage root).
- `slugs.py` — slug generation + `BRAND_PREFIXES` (URL-path dir per brand). New `casey/` prefix; legacy `casey-berlin/` and `cdit/` paths preserved on the static mount for historical URLs.
- `config.py` — pydantic-settings env surface (API keys, `TRANSPORT`, Keycloak/API-key auth vars, data dir).
- `guest.py` — the optional guest key: closed-by-default middleware, brand lock, spend cap (see *Guest key*).
- `types.py` — shared dataclasses, notably `ProviderResult(image_data, mime_type, model, cost_estimate, usage?, revised_prompt?, model_version?, cost_model?)` and `ProviderTemporarilyDisabled` exception.
- `auth.py` — `create_auth` returning the composed `MultiAuth` for HTTP mode.

Package: `mcp_bildsprache` · Entry point: `mcp-bildsprache = mcp_bildsprache.server:main` · Python ≥3.11.

## Commands

```bash
# Install (editable) with dev deps
uv sync

# Run locally in HTTP mode (what production uses)
OPENAI_API_KEY=... GEMINI_API_KEY=... MCP_BILDSPRACHE_API_KEY=... TRANSPORT=http uv run mcp-bildsprache

# Stdio mode (default — for local MCP clients like Claude Desktop)
uv run mcp-bildsprache

# Tests
uv run pytest                           # full suite
uv run pytest tests/test_pipeline.py    # single file
uv run pytest tests/test_storage.py::TestStoreImage::test_stores_and_returns_url  # single test
uv run pytest -x                        # stop on first failure (what CI runs)

# Lint
uv run ruff check .

# Docker (mirrors production)
docker compose up --build
```

`asyncio_mode = "auto"` is set in `pyproject.toml` — do not add `@pytest.mark.asyncio` decorators.

Tests mirror modules one-to-one: `tests/test_<module>.py` holds unit tests for `mcp_bildsprache/<module>.py` (plus `test_integration.py` for end-to-end flows). When adding a module, add the matching test file — don't scatter new tests into `test_integration.py`.

## Release flow

`main` is protected and is the release branch. The `release.yml` workflow runs on every push to `main` (skips if the commit contains `[skip ci]` or only `*.md`/`tests/**` changed):

1. `uv sync` + `uv run pytest -x`, then `pip-audit`.
2. Tags the next patch `v<new>` (tag-only: nothing is committed back, `pyproject.toml` and the CHANGELOG stay static).
3. Builds a multi-arch image to `ghcr.io/<repo>:<version>` and `:latest`. Production does not use it (see Production deployment).

**After any release that changes a tool, parameter or enum (portal catalog refresh, COS-64):** clients behind the Cloudflare portal see a cached tool list, in two layers.

1. The portal's server record (`/accounts/{acct}/access/ai-controls/mcp/servers`, id `mcp-bildsprache`) re-polls on its own within about 2 hours. To skip the wait, `POST .../servers/mcp-bildsprache/sync` with a short-lived token minted per the `cf` skill from the 1Password item `CF api token creation`, holding only the "MCP Portals Write" permission group (group id `db3d398df73946acb755c05b69edfc30`, not a token), and revoked after the sync, then check that the record's `tools[]` contains the new name (for example `frame_count`).
2. The claude.ai account connector keeps the tool list it fetched at OAuth-connect time. A synced record does not reach it, and neither does a new Claude Code session or `/mcp`. Casey disconnects and reconnects the Cloudflare connector in claude.ai Settings > Connectors. Done when the `generate_image` schema in a new session shows the new parameter.

On 6 Nov 2026 the record already had `output`, `frame_count` and the 2.6 models (synced 13:29 UTC, a day after PR #69), while every session still showed the 5 Nov schema: layer 2 was the drift. Until layer 2 is done, a new parameter is reachable only over the Tailnet host.

`pyproject.toml`'s `version` therefore lags the tags; `/health` reports it plus the `git_commit` baked at build time.

## Architecture

### Request flow (generate_image)

`server.py` orchestrates. Provider modules only fetch bytes; everything else (brand injection, sizing, post-processing, storage) lives in the package.

```
tool call
  → get_pack_for_context(context)               [identity.py]   # loaded at startup
  → resolve_identity_for_call(pack, prompt,
      include_dogs, include_people)             [identity.py]   # [] if person-excluding
  → read reference bytes (cached per process)   [server.py]
  → route_model(context, platform, model_hint,
      has_references=bool(refs))                [presets.py]    # picks "openai"|"gemini"
  → get_dimensions(platform) or explicit WxH    [presets.py]
  → get_preset(context) + [composition clause if @casey.berlin + refs]
    + prompt + mood                             [presets.py]    # enhanced_prompt string
  → PROVIDERS[key](enhanced_prompt, w, h,
      reference_images=refs)                    [providers/*]   # returns ProviderResult(bytes, mime, model, cost)
      └── on Exception → ledger row + job error (no fallback provider)
  → process_image(...)                          [pipeline.py]   # resize+crop (ImageOps.fit) → WebP → EXIF
  → store_image(...)                            [storage.py]    # writes /data/images/<brand>/<slug>.webp + .json sidecar
  → (optional) store_raw_image(...)             [storage.py]    # provider-original bytes, "-raw" suffix
  → returns {hosted_url, model, cost_estimate, fallback_used?, ...}
```

Key invariants:
- **Provider layer is dumb**: it submits a prompt (plus optional `reference_images`) and returns raw bytes + metadata. All brand/sizing/identity logic is upstream; all processing is downstream. Do not bake brand presets into providers.
- **No fallback provider.** A provider error is recorded in the ledger and fails the job. With reference images present, never add a fallback to a text-only model: the identity signal would be lost silently.
- **Routing**: `route_model` sends raster to OpenAI and diagrams to Gemini; an explicit `model_hint` wins. See *Provider routing* below.

### Brand presets

`presets.py::PRESETS` is the source of truth for visual DNA per brand context. Active brands (May 2026 brand collapse): `casey` (one voice, two registers — `personal` and `professional`) and `yorizon` (fully isolated, no shared palette tokens). Legacy keys (`casey-berlin`, `cdit-works`, `casey.berlin`, `@cdit`, `storykeep`, `nah`, ...) all normalise to `casey` via `mcp_bildsprache.brands.normalize_brand`.

The `casey` preset injects the locked botanical palette from the 7 May 2026 brand-decisions doc: paper bone `#F4EFE3` (background, ~70% of surface), forest moss `#2C4A38` (primary form), pine ink `#1F2E26` (body text), weathered ochre `#B8884A` (accent ≤5%), soft moss `#C7CFB8` (hairlines). Vollkorn-style typography and anti-anchor exclusions (chrome, lens flare, neon, gradient mesh, generic AI aesthetic) are part of the base preset. The preset carries no brand name or tagline: `get_preset(..., prompt=)` adds the Vollkorn typography clause only when the prompt asks for text/logo/wordmark (`prompt_requests_text`), otherwise `NO_BRAND_TEXT_CLAUSE` (Track B5: models were painting "casey" wordmarks and taglines into scenes). Per-register overlays (`CASEY_REGISTER_OVERLAYS`) tilt prompt direction: personal = warmer / kitchen-table / lower contrast; professional = crisper / schematic / higher contrast, on an engineer's bench, never a woodworking shop (`CASEY_BENCH_CLAUSE`, COS-108; images only, diagrams leave it out). Each overlay also carries a place line (2026-10-14): personal = Brandenburg toward the Danish/Baltic coast (dunes, marram grass, jetties, Nordic daylight); professional = a lighter Nordic calm (soft northern light, pale wood, uncluttered rooms).

`slugs.py::BRAND_PREFIXES` maps brand keys to URL-path directories. New generations land under `casey/`. Legacy `casey-berlin/` and `cdit/` directories stay populated and continue to serve historical URLs (no backfill).

`PLATFORM_SIZES` is the auto-sizing table. Adding a platform requires updating the `Platform` `Literal` in `server.py` too.

### Provider routing (May 2026 collapse)

`presets.py::route_model(intent="raster"|"diagram", model_hint?, ...)`:

- `intent="raster"` (default for `generate_image`): default → OpenAI; `_pick_raster_model` chooses gpt-image-2.6-sunburst for identity scenes and gpt-image-2.5-sunburst otherwise (Casey's 2026-11-05 bake-off). Gemini is reachable only by explicit hint.
- `intent="diagram"` (used by `generate_diagram`): default → Gemini Nano Banana Pro. OpenAI gpt-image-2 available via `model_hint="openai"`.
- `model_hint="flux"` / `"flux-*"` / `"recraft"` → raises `ProviderTemporarilyDisabled`. The replacement message names the active provider for the caller's intent (openai for raster, gemini for diagram).
- The FLUX/Recraft modules were deleted on 2026-06-30 (only the rejection remains). Re-adding a provider means a new `providers/` module plus a `PROVIDERS` entry in `server.py`.

Tier 1 OpenAI rate-limit posture: existing `_post_with_backoff` (1s/4s/10s + jitter) absorbs 429s. Sequential dispatch — no parallel fan-out in v1. `event=image_generated` and `event=diagram_generated` log lines support cost aggregation via container log queries.

### Edit tool (`edit_image`)

`edit_image(image, instruction, regions?, context?, dimensions?)` sends one source image to FLUX 3 (`POST https://api.bfl.ai/v1/flux-3-image`, then poll `polling_url` for `result.sample`). A stored Bildsprache image is read from disk and sent as base64; any other https URL is passed to BFL to fetch (the server never fetches arbitrary URLs itself). No brand preset is injected: the edit keeps the source's look. Output size defaults to the source size; FLUX 3 only takes an `aspect_ratio` token and an equal-area `resolution` tier (1k/2k/4k at $0.048/$0.10/$0.607), and the pipeline crops to the exact size. `grounding` (web search) is always off.

Regions are `[left, top, right, bottom]` on a 0-1000 grid. BFL wants boxes inside the prompt as `<id>` tags plus a JSON rows array, in `[y0, x0, y1, x1]` order (their `to_bbox` helper); `providers/bfl.py::_bfl_box` is the only place that knows the order. Kinds map to BFL's: `edit`/`add` → `new`, `keep` → `anchor`, `move` → `move`. The cost table prices each tier as its own row (`bfl.flux-3-image-1k|2k|4k`); `edit_flux3` sets `ProviderResult.cost_model` to the tier it requested so `ai_attribution` is table-priced (`method: table-v1`).

**Region edits on FLUX 3.1 (COS-513).** When the call has `regions`, the source is a stored image, no `dimensions` are given, at least one region is not `keep` and the area is 0.25 to 4.19 MP (`takes_flux31`), the edit goes to `POST https://api.bfl.ai/v1/flux-3.1-image` (`edit_flux31`, `mode: quality`, PNG out, about 7 s against 30-70 s). Boxes go in the `bounding_boxes` field on a 0-1 scale (`_row31`), not in the prompt (`compose_edit_prompt(rows=False)`). If every changing region is `edit`, a mask built from the boxes (`build_mask`) locks all other pixels: measured difference to the source 0.0. A `move` or `add` goes without mask, because a masked move left both boxes visible as rectangles (the lamp's glow could not follow). Always send exact `width`/`height`: `resolution: match_first_image` was quoted at the 4K price (14 credits against 1.5). Cost rows `bfl.flux-3.1-image-1mp|2mp|4mp` hold list prices at the nearest megapixel tier (`flux31_tier`); the launch discount to 31 Dec 2026 is not modelled. Edits without regions stay on FLUX 3: in the 4 Dec 2026 bake-off FLUX 3.1 painted a shop sign into a rewrite that said "no readable text". FLUX 3.1 is not used for `generate_image`: it turned the palette grey and printed the preset's hex codes as text.

### Diagram tool (`generate_diagram`)

`diagrams.py::parse_mermaid` covers `flowchart`/`graph`, `sequenceDiagram`, `stateDiagram`/`stateDiagram-v2`. Other graph types (`classDiagram`, `erDiagram`, `gantt`, `pie`, `gitGraph`, `mindmap`, `timeline`, `journey`, `quadrantChart`, `requirementDiagram`) raise `MermaidParseError` with a hint pointing at the supported set.

`compose_render_brief(parsed, prompt, format, register)`: builds the engineered prompt sent to the image model. Always injects the botanical palette + Vollkorn typography + anti-caps rule. Format-specific UML conventions (lifelines/horizontal arrows/activation boxes for sequence; rounded boxes/filled circle/double-circle for state) are baked into the brief regardless of input shape (Mermaid or free-text).

`generate_diagram` writes output to `/data/images/casey/` and the gallery indexes it like any other image. Default dimensions: `1600x900` for flow/state, `1200x1600` for sequence (taller for readability).

### Identity packs

Brand presets handle *visual DNA* (palette, mood, composition). Identity packs handle *personal likeness* for the casey brand (a person plus companion animals).

Identity packs live on the `identity-data` Docker volume, mounted **read-only** at `/data/identity/<brand-dir>/`. Each brand has its own `manifest.json` plus reference images. Nothing identity-related is committed to this repo — see `docs/identity/README.md` for the volume contract and `docs/identity/manifest.example.json` for the schema.

- **Loader**: `mcp_bildsprache/identity.py::load_identity_packs` runs at server startup, caches packs in a module-level dict. Missing/malformed manifests → WARN once, server keeps running with text-only prompts.
- **Resolver**: `resolve_identity_for_call(pack, prompt, include_dogs, include_people)` returns a deterministic list of reference-image paths (manifest declaration order). Person-excluding markers (`"icon"`, `"flat illustration"`, `"abstract pattern"`, `"logo"`, `"architectural detail"`, `"svg"`) short-circuit to `[]`. `include_people=None` falls back to `people_hint(prompt)` (negation like "no people"/"still life" → drop person slots; person word → force them; neither → manifest). Only person refs make an "identity scene" (gpt-image-2.6-sunburst); dog-only refs go to gpt-image-2.5-sunburst.
- **Composition clause**: `presets.py::CASEY_COMPOSITION_CLAUSE` is prepended to the enhanced prompt *only* when the identity pack resolves to a non-empty list and the resolved canonical brand is `casey` (covers all legacy aliases). The gating lives in `server.py` so person-excluding prompts stay clean.
- **`list_models`** returns `identity_packs: {brand: bool}`; `get_visual_presets(context=...)` returns `identity_pack_loaded: bool`.
- **Volume rename in flight**: production may be on `/data/identity/casey-berlin/` (pre-rename) or `/data/identity/casey/` (post-rename). The loader handles both and `get_pack_for_context` tries multiple candidate keys (`casey`, `@casey`, `casey-berlin`, `@casey-berlin`, `@casey.berlin`) so deploy ordering can't break the lookup.
- **Static mount hygiene**: `_mount_static_files` mounts `image_storage_path` only — `/data/identity` is never exposed via `img.cdit-works.de`. A regression test enforces this.

### Storage layout

```
/data/images/
  <brand-prefix>/
    <slug>-<WxH>.webp           # processed WebP (what hosted_url points to)
    <slug>-<WxH>.json           # sidecar: prompt, prompt_hash, model, cost, dims, file_size
    <slug>-<WxH>-raw.<ext>      # optional raw provider output (when raw=true)
    <slug>-<WxH>-<4hex>.webp    # collision suffix (sha256 of bytes, first 4 hex)
```

Slug collisions (same prompt+dimensions+brand) get a 4-hex suffix derived from image bytes. The JSON sidecar never stores the raw prompt in EXIF — only a SHA-256 hash is embedded in `UserComment` (for provenance without leaking prompt content in the file itself). The sidecar file does store the full prompt.

### HTTP serving

In HTTP mode, `server.py::main()` calls `mcp.http_app(transport="streamable-http", stateless_http=True)` (FastMCP 4) and then `_mount_static_files(app)` mounts `/data/images` at `/`. This is what makes hosted URLs like `https://img.cdit-works.de/cdit/foo-1200x630.webp` resolve. The `/mcp` path is reserved for the MCP protocol. `mimetypes.add_type("image/webp"/".avif")` is needed because `python:3.12-slim` does not register them by default (see commit `406df0c`).

#### Gallery (Tailnet-only)

`server.py::_mount_gallery(app)` inserts a Starlette sub-app at `/gallery` **before** the root static mount, so the prefix wins routing. The sub-app's routes are:

- `GET  /gallery/`                  → vanilla JS shell (`gallery/static/index.html`)
- `GET  /gallery/static/<path>`     → CSS/JS/`fflate.min.js`
- `GET  /gallery/api/images`        → filtered + paged list (query: `brand`, `platform`, `from`, `to`, `q`, `min_width`, `min_height`, `sort`, `limit ≤ 500`, `offset`)
- `GET  /gallery/api/images/<path>` → single entry (deep links)
- `POST /gallery/api/reindex`       → synchronous rescan of `/data/images/**/*.json`

The index lives in memory (`gallery/index.py::GalleryIndex`), built by walking JSON sidecars. It's rebuilt on Starlette startup (blocking), on a background timer (`GALLERY_REINDEX_INTERVAL_SECONDS`, default 300), and on demand via the reindex endpoint. There is no database and no file watcher.

Auth is hostname-based: `gallery/middleware.py::TailnetOnlyMiddleware` rejects `/gallery/*` requests whose `Host` header doesn't match `GALLERY_TAILNET_HOSTNAME` with HTTP 404 (not 403 — don't advertise existence). The production hostname comes from the docktail `service.name` label in `compose.yaml` plus the `GALLERY_TAILNET_HOSTNAME` env. When the env var is unset, the middleware is a no-op and logs one startup WARN. Other paths (`/mcp`, `/<brand>/*.webp`) are never gated. The container is exposed on the Tailnet by docktail (Tailscale serve via labels) — no separate `tailscale serve` config required.

Bulk download is client-side: the frontend `fetch`es selected WebPs, feeds them to the vendored `fflate` (`gallery/static/fflate.min.js`, version pinned — see the neighboring `README.md` for SHA-256), and triggers a single Blob URL download. This is what makes it work on iOS Safari.

### Auth (HTTP mode only)

`auth.py::create_auth` returns a `MultiAuth` composed of:
- **OIDCProxy** for Keycloak (issuer and audience from `KEYCLOAK_*` settings) — this is the path Claude.ai connectors take. No DCR; credentials are pre-registered.
- **BearerTokenVerifier** for a static API key prefixed `bmcp_` — used by Claude Code, n8n, scripts.

Auth in HTTP mode is **fail-fast** (see commit `c637e42`): `_build_auth()` reads **only** `MCP_BILDSPRACHE_API_KEY` (the fleet's one sanctioned exception to `MCP_API_KEY`; the stack's `MCP_API_KEY` var is ignored) and raises `SystemExit` if it is unset, rather than silently running unauthenticated. `MCP_GUEST_API_KEY` adds a second, restricted key (below). `CF_ACCESS_TEAM_DOMAIN` + `CF_ACCESS_AUD` add a Cloudflare Access JWT verifier alongside the bearer. If `KEYCLOAK_CLIENT_SECRET` is set, the server returns the full `MultiAuth` (Keycloak + bearer); if only the API key is set, the server returns a `BearerTokenVerifier` alone (the current production shape post-Keycloak-decommission).

Stdio mode skips auth entirely.

### Guest key (`guest.py`, COS-868)

`MCP_GUEST_API_KEY` is an optional second bearer key, locked to `GUEST_BRAND` with a monthly cap (`GUEST_MONTHLY_CAP_EUR`). `config.py::_check_guest` refuses to start on a half-set guest. Rules when you change something:

- **Callers are told apart by scope**: the guest's token carries `GUEST_ORG`, the owner's token has no scopes. Never use `client_id`: MultiAuth rewrites it.
- **Closed by default**: `GuestMiddleware` hides and refuses every tool, resource and prompt without `tags={GUEST}`. Before you tag one, route its brand through `caller_brand()` and its stored data through `may_see()`. `generate_diagram` stays untagged: it always draws in the casey brand.
- **Every paid render goes through `_dispatch_and_maybe_wait`**: it takes the caller there (the detached task has no request), checks the cap and reserves the estimate on the `JobRecord` until the ledger row (`caller`) is written. The estimate ignores quality, so guest renders also queue (`render_in_turn`) and re-read the ledger one by one.
- **Own image URLs**: `guest_image_ref` turns any URL form on `IMAGE_DOMAIN`, `MCP_BILDSPRACHE_PUBLIC_URL` or `GALLERY_TAILNET_HOSTNAME` into a storage path before the brand check. Another hostname that serves the images must be added there.
- `CfAccessHeaderMiddleware` must leave every `bmcp_` bearer alone, or the Access identity logs a guest in as the owner. That is why the guest key must have the prefix: a replaced key is then refused too.

## fastmcp 4 idioms

- Fleet conventions (tag-only releases, bearer auth behind the Cloudflare portal, usage telemetry, job + poll): `CDiT-infrastructure/docs/wiki/topics/mcp-fleet.md`.
- Tests: the `mcp-testing` skill. Release/deploy workflow changes: the `cdit-release-pipeline` skill.
- Bearer env is `MCP_BILDSPRACHE_API_KEY`, not `MCP_API_KEY`. Rename both sides together or auth fails fast on deploy.
- Long renders use job + poll: 20 s inline wait (`SYNC_WAIT_SECONDS`), then `get_image_result`, whose `wait_seconds` is clamped to `POLL_WAIT_MAX_SECONDS` (20 s). The portal cuts responses at about 60 s and forwards no elicitation.
- The gallery is Tailnet-only (`TailnetOnlyMiddleware` + docktail); its index is in memory, rebuilt from sidecars.
- New tools or params need a Cloudflare portal catalog refresh before clients see them.

## Production deployment

Production runs the `compose.yaml` stack on a single Docker host, built from a git clone (`build: .`) on each deploy; the GHCR image from the release workflow is not used. Stored images are served from the public image domain (`IMAGE_DOMAIN`) and the MCP endpoint is `<public-host>/mcp`. `FASTMCP_HOME=/data/fastmcp` and two named volumes (`fastmcp-data`, `images-data`) persist state. `/health` reports the static `pyproject.toml` version (it lags the tags) plus `git_commit`, which a Dockerfile stage reads from the clone's `.git`; that commit is what identifies a deploy.

## Single source of truth

There is no longer a local `~/.claude/skills/bildsprache/` skill or an `install.sh` distribution path — this MCP server is the only way to reach Bildsprache. Brand visual presets live in `mcp_bildsprache/presets.py`; identity packs live on the `identity-data` volume; the AI-attribution contract is mirrored from `CaseyRo/CDiT-marketingskills/shared/`; drift is checked by hand in the monthly CDiT OS update (`docs/cdit-os-update.md` in `CaseyRo/CDiT-infrastructure`), not by CI. When you change brand DNA, model routing, or sizing, edit it here and let CI ship — every client (Claude.ai, Claude Code, n8n) gets the change from the same server.
