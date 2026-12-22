"""CF Access auth bridge: header rewrite + verifier gating."""
from mcp_bildsprache.auth import build_cf_access_verifier
from mcp_bildsprache.server import CfAccessHeaderMiddleware


async def _run(headers):
    seen = {}

    async def inner(scope, receive, send):
        seen["headers"] = dict(scope["headers"])

    await CfAccessHeaderMiddleware(inner)({"type": "http", "headers": headers}, None, None)
    return seen["headers"]


async def test_cf_jwt_becomes_bearer():
    h = await _run([(b"cf-access-jwt-assertion", b"JWT123")])
    assert h[b"authorization"] == b"Bearer JWT123"


async def test_bmcp_bearer_wins_over_cf_header():
    # An explicit bmcp_ bearer must not be clobbered by the CF header.
    h = await _run(
        [(b"cf-access-jwt-assertion", b"JWT123"), (b"authorization", b"Bearer bmcp_real")]
    )
    assert h[b"authorization"] == b"Bearer bmcp_real"


async def test_guest_bearer_is_never_swapped_for_the_cf_identity(monkeypatch):
    # The JWT would log the guest in as the owner.
    from pydantic import SecretStr

    from mcp_bildsprache.config import settings

    monkeypatch.setattr(settings, "mcp_guest_api_key", SecretStr("guest-key"))
    for authz in (b"Bearer guest-key", b"bearer guest-key"):
        h = await _run([(b"cf-access-jwt-assertion", b"JWT123"), (b"authorization", authz)])
        assert h[b"authorization"] == authz


async def test_no_cf_header_is_passthrough():
    h = await _run([(b"authorization", b"Bearer bmcp_real")])
    assert h[b"authorization"] == b"Bearer bmcp_real"


async def test_non_http_scope_does_not_crash():
    seen = {}

    async def inner(scope, receive, send):
        seen["ok"] = True

    await CfAccessHeaderMiddleware(inner)({"type": "lifespan"}, None, None)
    assert seen["ok"]


def test_verifier_gating():
    assert build_cf_access_verifier("", "") is None
    assert build_cf_access_verifier("example.cloudflareaccess.com", "") is None
    assert build_cf_access_verifier("", "aud123") is None
    assert build_cf_access_verifier("example.cloudflareaccess.com", "aud123") is not None
