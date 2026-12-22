"""The guest key: real HTTP requests with both bearer keys, no provider ever called."""

from __future__ import annotations

import asyncio
import io
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx2
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from PIL import Image
from pydantic import SecretStr

from mcp_bildsprache import guest, jobs, ledger, server
from mcp_bildsprache.auth import BearerTokenVerifier
from mcp_bildsprache.config import settings
from mcp_bildsprache.identity import get_loaded_packs, set_loaded_packs
from mcp_bildsprache.server import mcp
from mcp_bildsprache.types import IdentityPack, IdentitySlot, ProviderResult

TOOLS = {"generate_image", "edit_image", "generate_prompt", "get_image_result", "list_recent_generations"}
OWN = "yorizon"
DOMAIN = "https://img.example.com"
DENIED = r"(?i)not found|not authorized|authorization|permission"


def _png(size=(1200, 1200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color=(80, 120, 160)).save(buf, format="PNG")
    return buf.getvalue()


def _result(usd: str = "$1.00", model: str = "unpriced-model") -> ProviderResult:
    # A model without a cost-table row is billed by its own price string.
    return ProviderResult(image_data=_png(), mime_type="image/png", model=model, cost_estimate=usd)


@pytest.fixture
def env(monkeypatch, tmp_path):
    for name, value in {
        "guest_org": "acme",
        "guest_brand": OWN,
        "guest_monthly_cap_eur": 25.0,
        "image_domain": DOMAIN,
        "mcp_bildsprache_public_url": "https://mcp.example.com",
        "image_storage_path": str(tmp_path),
        "ledger_path": "",
        "ledger_enabled": True,
        "sync_wait_seconds": 30,
        "openai_image_model": "",
        "openai_api_key": SecretStr("sk-shared"),
        "guest_openai_api_key": SecretStr(""),
        "bfl_api_key": SecretStr("bfl-test"),
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(jobs, "_REGISTRY", jobs.JobRegistry())
    monkeypatch.setattr(guest, "_RENDER_LOCK", asyncio.Lock())
    provider = AsyncMock(return_value=_result())
    monkeypatch.setattr(server, "PROVIDERS", {"openai": provider, "gemini": provider})
    edit = AsyncMock(return_value=_result(model="flux-3-image"))
    monkeypatch.setattr(server, "edit_flux3", edit)
    for brand in (OWN, "casey"):
        (tmp_path / brand).mkdir()
        (tmp_path / brand / "a-1200x1200.webp").write_bytes(_png())
        (tmp_path / brand / "a-1200x1200.json").write_text(json.dumps({"dimensions": "1200x1200"}))
    provider.edit = edit
    return provider


@pytest.fixture
async def connect(env, monkeypatch):
    monkeypatch.setattr(mcp, "auth", BearerTokenVerifier("owner-key", "guest-key", "acme"))
    app = mcp.http_app(stateless_http=True)

    @asynccontextmanager
    async def _connect(key, mode="auto"):
        def factory(**kw):
            kw.pop("transport", None)
            return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), **kw)

        transport = StreamableHttpTransport("http://test/mcp", auth=key, httpx_client_factory=factory)
        async with app.router.lifespan_context(app), Client(transport, mode=mode) as c:
            yield c

    return _connect


async def _call(client, tool, **args):
    return (await client.call_tool(tool, args)).structured_content


def _rows():
    return list(reversed(ledger.read_records()))


def _row(cost, caller=None, ts=None, **extra):
    extra |= {"ts": ts} if ts else {}
    extra |= {"caller": caller} if caller else {}
    ledger.append_record(ledger.build_record(
        request_id=extra.pop("request_id", "r"), outcome="success", model="m", provider="openai",
        brand=extra.pop("brand", OWN), width=1, height=1, cost_estimate_eur=cost, extra=extra,
    ))


# --- What the guest reaches ----------------------------------------------


async def test_guest_lists_only_the_tagged_tools(connect):
    async with connect("guest-key") as c:
        assert {t.name for t in await c.list_tools()} == TOOLS
        assert await c.list_resources() == []
        assert await c.list_resource_templates() == []
        assert await c.list_prompts() == []


async def test_guest_cannot_use_a_closed_component_by_name(connect):
    async with connect("owner-key") as c:
        closed = {t.name for t in await c.list_tools()} - TOOLS
        uris = [str(r.uri) for r in await c.list_resources()]
        prompts = [p.name for p in await c.list_prompts()]
    assert "generate_diagram" in closed and uris and prompts
    async with connect("guest-key") as c:
        for name in closed:
            with pytest.raises(ToolError, match=DENIED):
                await c.call_tool(name, {})
        for uri in uris:
            with pytest.raises(Exception, match=DENIED):
                await c.read_resource(uri)
        for name in prompts:
            with pytest.raises(Exception, match=DENIED):
                await c.get_prompt(name, {"subject": "x", "mermaid": "x"})


async def test_a_component_added_without_the_tag_stays_closed(connect):
    @mcp.tool
    def later() -> str:
        return "x"

    @mcp.resource("bildsprache://later/{name}")
    def later_template(name: str) -> str:
        return name

    try:
        async with connect("guest-key") as c:
            assert {t.name for t in await c.list_tools()} == TOOLS
            assert await c.list_resource_templates() == []
            with pytest.raises(ToolError, match=DENIED):
                await c.call_tool("later", {})
            with pytest.raises(Exception, match=DENIED):
                await c.read_resource("bildsprache://later/x")
        async with connect("owner-key") as c:
            assert (await c.call_tool("later", {})).data == "x"
    finally:
        mcp.local_provider.remove_tool("later")
        mcp.local_provider.remove_template("bildsprache://later/{name}")


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_guest_gets_its_own_instructions(connect, mode):
    async with connect("guest-key", mode) as c:
        assert OWN in c.instructions and "casey" not in c.instructions.lower()
    async with connect("owner-key", mode) as c:
        assert c.instructions == server.SERVER_INSTRUCTIONS


async def test_owner_is_unchanged(connect):
    async with connect("owner-key") as c:
        assert {t.name for t in await c.list_tools()} > TOOLS
        assert await c.list_resources() and await c.list_prompts()
        assert (await _call(c, "generate_prompt", prompt="x"))["brand_context"] is None
        assert (await _call(c, "list_recent_generations"))["total"] == 2
        assert (await _call(c, "generate_image", prompt="x", context="casey"))["brand_context"] == "casey"
        with pytest.raises(ToolError, match="Unknown tool"):
            await c.call_tool("nope", {})
    assert _rows()[-1]["caller"] == "owner"


# --- Brand ---------------------------------------------------------------


async def test_guest_brand_is_the_default(connect, env):
    async with connect("guest-key") as c:
        for args in ({}, {"context": OWN}, {"context": "@yorizon"}):
            out = await _call(c, "generate_prompt", prompt="a tree", **args)
            assert out["brand_context"] == OWN
            assert "#3E4227" in out["engineered_prompt"] and "casey" not in json.dumps(out).lower()
        out = await _call(c, "generate_image", prompt="a tree", raw=True)
    assert out["hosted_url"].startswith(f"{DOMAIN}/{OWN}/") and out["raw_url"].startswith(f"{DOMAIN}/{OWN}/")
    assert "#3E4227" in env.await_args.args[0]
    assert "casey" not in json.dumps(out).lower()


@pytest.mark.parametrize("brand", ["casey", "cdit-works", "@casey.berlin", "storykeep", "raw", "none", ""])
async def test_guest_cannot_ask_for_another_brand(connect, env, brand):
    async with connect("guest-key") as c:
        for tool, args in (
            ("generate_image", {"prompt": "x", "context": brand}),
            ("generate_prompt", {"prompt": "x", "context": brand}),
            ("edit_image", {"image": f"{OWN}/a-1200x1200.webp", "instruction": "x", "context": brand}),
            ("list_recent_generations", {"brand": brand}),
        ):
            with pytest.raises(ToolError):
                await c.call_tool(tool, args)
    env.assert_not_awaited()
    env.edit.assert_not_awaited()


async def test_a_preset_bundle_keeps_the_guests_brand(connect):
    async with connect("guest-key") as c:
        out = await _call(c, "generate_image", prompt="x", presets="personal/blog-hero")
    assert (out["brand_context"], out["platform"], out["dimensions"]) == (OWN, "blog-hero", "1600x900")


async def test_guest_gets_no_identity_photos(connect, env, tmp_path):
    photo = tmp_path / "photo.png"
    photo.write_bytes(_png())
    slot = IdentitySlot(name="person", files=(photo,))
    before = dict(get_loaded_packs())
    set_loaded_packs({b: IdentityPack(brand=b, slots=(slot,), always_include=("person",)) for b in ("casey", OWN)})
    try:
        async with connect("owner-key") as c:
            await _call(c, "generate_image", prompt="a man", context=OWN, include_people=True)
            assert env.await_args.kwargs["reference_images"]
        async with connect("guest-key") as c:
            await _call(c, "generate_image", prompt="a man", include_people=True, include_dogs=True)
            assert "reference_images" not in env.await_args.kwargs
    finally:
        set_loaded_packs(before)


# --- Data ----------------------------------------------------------------


async def test_recent_generations_are_the_guests_brand(connect):
    async with connect("guest-key") as c:
        out = await _call(c, "list_recent_generations")
        assert out["total"] == out["returned"] == 1
        assert out["generations"][0]["brand"] == OWN
        assert (await _call(c, "list_recent_generations", offset=1))["total"] == 1


async def test_the_guest_gets_no_stored_prompt(connect, tmp_path):
    # Preset text as v0.3.13 stored it: it names the other brand by a former name.
    old = "A desk. No CDiT branding, no personal aesthetic. Never: Personal brand aesthetic, CDiT colors/logo."
    (tmp_path / OWN / "old-1x1.json").write_text(json.dumps({"prompt": old}))

    async def prompts(key):
        async with connect(key) as c:
            out = await _call(c, "list_recent_generations", brand=OWN)
        return {g["path"].split("/")[1][:3]: g["prompt"] for g in out["generations"]}

    assert await prompts("guest-key") == {"old": "", "a-1": ""}
    assert (await prompts("owner-key"))["old"] == old


@pytest.mark.parametrize(("image", "linked"), [
    (f"{OWN}/a-1200x1200.webp", True),
    ("https://example.org/p.jpg", True),
    ("casey/a-1200x1200.webp", False),
    ("https://IMG.Example.com:443/casey/a-1200x1200.webp", False),
    ("https://mcp.example.com/casey/a-1200x1200.webp", False),
])
async def test_the_source_of_an_owners_edit_is_linked_unless_another_brands(connect, tmp_path, image, linked):
    async with connect("owner-key") as c:
        made = await _call(c, "edit_image", image=image, instruction="x", context=OWN)
        assert made["source_image"].endswith(image.removeprefix("https://"))
        job_id = next(iter(jobs.get_registry()._jobs))
        assert (await _call(c, "get_image_result", job_id=job_id))["source_image"] == made["source_image"]
    async with connect("guest-key") as c:
        seen = await _call(c, "get_image_result", job_id=job_id)
    sidecar = json.loads((tmp_path / OWN / "edit-x-1200x1200.json").read_text())
    links = [s["href"] for s in sidecar["sources"]]
    assert seen["hosted_url"] == made["hosted_url"]
    assert links == [s["href"] for s in seen["ai_attribution"]["sources"]] == ([made["source_image"]] if linked else [])
    assert seen.get("source_image") == (made["source_image"] if linked else None)
    if not linked:
        assert "casey" not in json.dumps([seen, sidecar]).lower()


async def test_a_job_of_another_brand_looks_like_none(connect, monkeypatch):
    registry = jobs.get_registry()
    for job_id, brand in (("theirs", "casey"), ("nobrand", None), ("ours", "@yorizon")):
        registry.create(job_id, brand=brand)
    _row(0.1, request_id="led-theirs", brand="casey")
    _row(0.1, request_id="led-ours")
    # A wait on a hidden job would tell that it exists.
    waited = []
    real = registry.wait_for

    async def wait_for(job_id, timeout):
        waited.append(job_id)
        return await real(job_id, 0)

    monkeypatch.setattr(registry, "wait_for", wait_for)
    async with connect("guest-key") as c:
        missing = await _call(c, "get_image_result", job_id="missing", wait_seconds=5)
        assert missing["status"] == "not_found"
        for job_id in ("theirs", "nobrand", "led-theirs"):
            out = await _call(c, "get_image_result", job_id=job_id, wait_seconds=5)
            assert out == missing | {"job_id": job_id}
        assert waited == []
        assert (await _call(c, "get_image_result", job_id="ours"))["status"] == "pending"
        assert (await _call(c, "get_image_result", job_id="led-ours"))["status"] == "done"
    async with connect("owner-key") as c:
        assert (await _call(c, "get_image_result", job_id="theirs"))["status"] == "pending"
        assert (await _call(c, "get_image_result", job_id="led-theirs"))["status"] == "done"


@pytest.mark.parametrize("form", [
    "{b}/a-1200x1200.webp",
    "/{b}/a-1200x1200.webp",
    "yorizon/../{b}/a-1200x1200.webp",
    "https://img.example.com/{b}/a-1200x1200.webp",
    "https://img.example.com/{b}/a-1200x1200.webp?x=1#y",
    "https://img.example.com/yorizon/../{b}/a-1200x1200.webp",
    "https://img.example.com/yorizon/%2e%2e/{b}/a-1200x1200.webp",
    "https://img.example.com/{b}%2Fa-1200x1200.webp",
    "https://IMG.Example.com/{b}/a-1200x1200.webp",
    "https://img.example.com:443/{b}/a-1200x1200.webp",
    "https://img.example.com./{b}/a-1200x1200.webp",
    "http://img.example.com/{b}/a-1200x1200.webp",
    "HTTPS://img.example.com/{b}/a-1200x1200.webp",
    "https://mcp.example.com/{b}/a-1200x1200.webp",
])
async def test_edit_reaches_only_the_guests_stored_images(connect, env, form):
    async with connect("guest-key") as c:
        out = await _call(c, "edit_image", image=form.format(b=OWN), instruction="x")
        assert out["brand_context"] == OWN
        assert out["source_image"] == f"{DOMAIN}/{OWN}/a-1200x1200.webp"
        env.edit.reset_mock()
        answers = set()
        for brand in ("casey", "nosuch"):  # existing and not: one answer
            image = form.format(b=brand)
            with pytest.raises(ToolError, match="INVALID_IMAGE") as exc:
                await c.call_tool("edit_image", {"image": image, "instruction": "x"})
            answers.add(str(exc.value).replace(image, "<image>"))
        assert len(answers) == 1
    env.edit.assert_not_awaited()


@pytest.mark.parametrize("image", [
    "https://user@img.example.com/casey/a-1200x1200.webp",
    "https://user:1@img.example.com/casey/a-1200x1200.webp",
    "https://img.example.com\\casey\\a-1200x1200.webp",
    "https://img%2eexample.com/casey/a-1200x1200.webp",
    "https://img.example\u3002com/casey/a-1200x1200.webp",
    "https://img.example.\tcom/casey/a-1200x1200.webp",
    "https:///img.example.com/casey/a-1200x1200.webp",
    "https:img.example.com/casey/a-1200x1200.webp",
    "//img.example.com/casey/a-1200x1200.webp",
    "_ledger/generations.jsonl",
    "",
])
async def test_edit_refuses_a_disguised_host(connect, env, image):
    async with connect("guest-key") as c:
        with pytest.raises(ToolError, match="INVALID_IMAGE"):
            await c.call_tool("edit_image", {"image": image, "instruction": "x"})
    env.edit.assert_not_awaited()


async def test_external_edit_is_stored_under_the_guests_brand(connect, env):
    async with connect("guest-key") as c:
        out = await _call(c, "edit_image", image="https://example.org/p.jpg?w=1", instruction="x")
    assert env.edit.await_args.args[1] == "https://example.org/p.jpg?w=1"
    assert out["hosted_url"].startswith(f"{DOMAIN}/{OWN}/")


# --- Money ---------------------------------------------------------------


async def test_ledger_names_the_caller(connect, env):
    async with connect("guest-key") as c:
        await _call(c, "generate_image", prompt="x")
        await _call(c, "edit_image", image=f"{OWN}/a-1200x1200.webp", instruction="x")
        env.side_effect = RuntimeError("boom")
        with pytest.raises(ToolError, match="boom"):
            await c.call_tool("generate_image", {"prompt": "x"})
    async with connect("owner-key") as c:
        with pytest.raises(ToolError, match="boom"):
            await c.call_tool("generate_image", {"prompt": "x", "context": OWN})
    assert [r["caller"] for r in _rows()] == ["acme", "acme", "acme", "owner"]
    assert jobs.get_registry().reserved_eur("acme") == 0


async def test_background_render_keeps_its_caller(connect, env):
    async with connect("guest-key") as c:
        job = await _call(c, "generate_image", prompt="x", background=True)
        assert job["status"] == "pending"
        assert (await _call(c, "get_image_result", job_id=job["job_id"], wait_seconds=10))["status"] == "done"
    assert _rows()[-1]["caller"] == "acme"


async def test_spent_cap_refuses_before_the_provider(connect, env):
    last_month = ledger.month_start() - timedelta(seconds=1)
    _row(100, "acme", ts=last_month.strftime("%Y-%m-%dT%H:%M:%SZ"))
    _row(100)  # a row from before the field existed is the owner's
    _row(100, "owner")
    async with connect("guest-key") as c:
        await _call(c, "generate_image", prompt="x")
        _row(24.5, "acme")
        reset = (ledger.month_start() + timedelta(days=32)).strftime("%Y-%m-01")
        for tool, args in (
            ("generate_image", {"prompt": "x"}),
            ("edit_image", {"image": f"{OWN}/a-1200x1200.webp", "instruction": "x"}),
        ):
            with pytest.raises(ToolError, match=rf"€25\.00.*{reset}"):
                await c.call_tool(tool, args)
        assert (await _call(c, "generate_prompt", prompt="x"))["brand_context"] == OWN
    assert env.await_count == 1
    env.edit.assert_not_awaited()
    async with connect("owner-key") as c:  # the owner has no cap
        await _call(c, "generate_image", prompt="x")


async def test_parallel_guest_renders_overshoot_by_one_image_at_most(connect, env):
    """The estimate (cents) is far below the real cost (€0.92): only the queue holds the cap."""
    _row(24.5, "acme")
    async with connect("guest-key") as c:
        results = await asyncio.gather(
            *(c.call_tool("generate_image", {"prompt": f"x{i}"}, raise_on_error=False) for i in range(4))
        )
    assert sorted(r.is_error for r in results) == [False, True, True, True]
    assert all("MONTHLY_CAP_REACHED" in r.content[0].text for r in results if r.is_error)
    assert env.await_count == 1
    assert ledger.month_cost_eur("acme") == pytest.approx(24.5 + 0.92)
    assert jobs.get_registry().reserved_eur("acme") == 0


async def test_running_renders_count_against_the_cap(connect, env):
    gate = asyncio.Event()

    async def slow(*_a, **_kw):
        await gate.wait()
        return _result()

    env.side_effect = slow
    _row(24.99, "acme")
    async with connect("guest-key") as c:
        job = await _call(c, "generate_image", prompt="x", background=True)
        with pytest.raises(ToolError, match="MONTHLY_CAP_REACHED"):
            await c.call_tool("generate_image", {"prompt": "y", "background": True})
        gate.set()
        assert (await _call(c, "get_image_result", job_id=job["job_id"], wait_seconds=10))["status"] == "done"


async def test_a_failed_ledger_write_still_counts(connect, monkeypatch):
    async with connect("guest-key") as c:
        with monkeypatch.context() as m:
            m.setattr(ledger, "append_record", lambda *_a, **_kw: False)
            await _call(c, "generate_image", prompt="x")
    assert jobs.get_registry().reserved_eur("acme") == pytest.approx(0.92)  # the real cost, not the estimate


async def test_a_failed_ledger_write_stops_the_queued_render(connect, env, monkeypatch):
    _row(24.5, "acme")
    monkeypatch.setattr(ledger, "append_record", lambda *_a, **_kw: False)
    async with connect("guest-key") as c:
        results = await asyncio.gather(
            *(c.call_tool("generate_image", {"prompt": f"x{i}"}, raise_on_error=False) for i in range(3))
        )
    assert sorted(r.is_error for r in results) == [False, True, True]
    assert env.await_count == 1


async def test_an_unreadable_ledger_refuses_before_the_provider(connect, env, tmp_path):
    (tmp_path / "_ledger" / "generations.jsonl").mkdir(parents=True)  # opening a folder is an OSError, for root too
    async with connect("guest-key") as c:
        with pytest.raises(ToolError, match="SPENDING_UNKNOWN"):
            await c.call_tool("generate_image", {"prompt": "x"})
    env.assert_not_awaited()


async def test_a_render_without_usage_counts_at_its_estimate(connect, env):
    env.return_value = _result("$0.00", model="gpt-image-2.5-sunburst")
    env.edit.return_value = _result("$0.00")
    _row(24.99, "acme")
    async with connect("guest-key") as c:
        await _call(c, "generate_image", prompt="x")
        with pytest.raises(ToolError, match="MONTHLY_CAP_REACHED"):
            await c.call_tool("generate_image", {"prompt": "x"})
    assert _rows()[-1]["cost_estimate_eur"] > 0.01
    assert env.await_count == 1
    async with connect("owner-key") as c:  # the owner's row keeps what the provider reported
        await _call(c, "edit_image", image=f"{OWN}/a-1200x1200.webp", instruction="x")
    assert _rows()[-1]["cost_estimate_eur"] == 0


@pytest.mark.parametrize("dimensions", ["8193x100", "100x17000"])
async def test_a_huge_size_is_refused_before_the_provider(connect, env, dimensions):
    async with connect("guest-key") as c:
        for tool, args in (
            ("generate_image", {"prompt": "x"}),
            ("edit_image", {"image": f"{OWN}/a-1200x1200.webp", "instruction": "x"}),
        ):
            with pytest.raises(ToolError, match=r"INVALID_DIMENSIONS.*8192"):
                await c.call_tool(tool, args | {"dimensions": dimensions})
    env.assert_not_awaited()
    env.edit.assert_not_awaited()
    assert _rows() == []


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("generate_image", {"prompt": "x"}),
        ("generate_diagram", {"format": "flow", "prompt": "a to b"}),
        ("edit_image", {"image": f"{OWN}/a-1200x1200.webp", "instruction": "x"}),
    ],
)
async def test_the_owner_has_no_size_limit(connect, tool, args):
    async with connect("owner-key") as c:
        assert (await _call(c, tool, **args, dimensions="9000x100"))["dimensions"] == "9000x100"


async def test_unpriced_render_is_refused(connect, env, monkeypatch):
    monkeypatch.setattr(server, "estimate_cost_eur", lambda **_kw: None)
    async with connect("guest-key") as c:
        with pytest.raises(ToolError, match="COST_UNKNOWN"):
            await c.call_tool("generate_image", {"prompt": "x"})
    env.assert_not_awaited()


@pytest.mark.parametrize(
    ("key", "own", "used"),
    [("guest-key", "sk-guest", "sk-guest"), ("guest-key", "", None), ("owner-key", "sk-guest", None)],
)
async def test_openai_key_per_caller(connect, env, monkeypatch, tmp_path, key, own, used):
    monkeypatch.setattr(settings, "guest_openai_api_key", SecretStr(own))
    async with connect(key) as c:
        out = await _call(c, "generate_image", prompt="x", context=OWN, output="gif")
    assert env.await_args.kwargs.get("api_key") == used
    written = json.dumps(out) + "".join(p.read_text() for p in tmp_path.rglob("*.json*"))
    assert "sk-guest" not in written


def test_month_cost_window(env):
    assert ledger.month_start() <= datetime.now(UTC)
    _row(None, "acme")
    _row(1.5, "acme")
    assert ledger.month_cost_eur("acme") == 1.5
