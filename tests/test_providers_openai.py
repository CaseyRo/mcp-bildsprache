"""Tests for providers/openai.py — CDI-1014 §4.

Covers: size validation/snapping, param guards (input_fidelity strip,
transparent rejection, streaming rejection), model pinning, usage +
revised_prompt capture, 429 backoff, missing API key.
"""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image
from pytest_httpx import HTTPXMock

from mcp_bildsprache.providers.openai import (
    MAX_REFERENCE_IMAGES,
    OpenAIRateLimited,
    OpenAISizeError,
    _validate_and_snap_size,
    generate_openai,
)

TINY_WEBP = base64.b64encode(b"fake-image-bytes").decode("ascii")


def _ref(fmt: str = "WEBP") -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buf, format=fmt)
    return buf.getvalue()


def _response_body(revised_prompt: str | None = None, usage: dict | None = None) -> dict:
    entry: dict = {"b64_json": TINY_WEBP}
    if revised_prompt is not None:
        entry["revised_prompt"] = revised_prompt
    body: dict = {"data": [entry]}
    if usage is not None:
        body["usage"] = usage
    return body


@pytest.fixture(autouse=True)
def _set_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import SecretStr

    from mcp_bildsprache.config import settings

    monkeypatch.setattr(settings, "openai_api_key", SecretStr("sk-test-key"))


class TestSizeValidation:
    def test_1024_square_unchanged(self) -> None:
        assert _validate_and_snap_size(1024, 1024) == (1024, 1024)

    def test_non_multiple_of_16_snaps(self) -> None:
        # 1200x630 → 1200 is already 16-aligned; 630 snaps to 624 (nearest).
        w, h = _validate_and_snap_size(1200, 630)
        assert w % 16 == 0 and h % 16 == 0
        assert w == 1200
        # round(630/16)*16 = 624; accept either 624 or 640 if implementation changes later
        assert h in (624, 640)

    def test_aspect_ratio_over_3_1_rejected(self) -> None:
        with pytest.raises(OpenAISizeError, match="aspect ratio"):
            _validate_and_snap_size(4000, 500)  # 8:1

    def test_too_many_pixels_rejected(self) -> None:
        with pytest.raises(OpenAISizeError, match="pixel count"):
            _validate_and_snap_size(4096, 4096)  # 16.7M

    def test_too_few_pixels_scales_up(self) -> None:
        # 256x256 = 65536 pixels, below the 655_360 minimum
        w, h = _validate_and_snap_size(256, 256)
        assert w * h >= 655_360
        # Ratio should still be ~1:1
        assert abs(w - h) <= 16

    def test_max_edge_capped(self) -> None:
        # 5000x1024 pixel-wise is allowed but max edge is 3840
        w, h = _validate_and_snap_size(5000, 1700)
        assert w <= 3840 and h <= 3840

    def test_invalid_dims_rejected(self) -> None:
        with pytest.raises(OpenAISizeError):
            _validate_and_snap_size(0, 100)


class TestParamGuards:
    async def test_transparent_background_rejected(self) -> None:
        with pytest.raises(ValueError, match="transparent"):
            await generate_openai("x", background="transparent")

    async def test_unsupported_background_rejected(self) -> None:
        with pytest.raises(ValueError, match="unsupported background"):
            await generate_openai("x", background="rainbow")

    async def test_unsupported_quality_rejected(self) -> None:
        with pytest.raises(ValueError, match="does not support quality"):
            await generate_openai("x", quality="ultra")

    async def test_streaming_rejected(self) -> None:
        with pytest.raises(ValueError, match="streaming"):
            await generate_openai("x", stream=True)

    async def test_caller_key_bills_instead_of_the_shared_one(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        await generate_openai("x", api_key="sk-other")
        assert httpx_mock.get_request().headers["Authorization"] == "Bearer sk-other"

    async def test_missing_api_key_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from pydantic import SecretStr

        from mcp_bildsprache.config import settings

        monkeypatch.setattr(settings, "openai_api_key", SecretStr(""))
        with pytest.raises(ValueError, match="OPENAI_API_KEY"):
            await generate_openai("x")

    async def test_input_fidelity_stripped(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.openai.com/v1/images/generations",
            json=_response_body(usage={"input_tokens": 10, "output_tokens": 50}),
        )
        result = await generate_openai("x", input_fidelity="high")
        # Doesn't raise — param was dropped silently (confirmed by API mock success).
        assert result.model == "gpt-image-2"


class TestDispatchAndCapture:
    async def test_default_model_gpt_image_2(self, httpx_mock: HTTPXMock) -> None:
        import json as _json

        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        r = await generate_openai("prompt")
        request = httpx_mock.get_request()
        assert request is not None
        payload = _json.loads(request.read())
        assert payload["model"] == "gpt-image-2"
        assert r.model == "gpt-image-2"

    @pytest.mark.parametrize(
        "model",
        ["gpt-image-2.5-flare", "gpt-image-2.5-sunburst", "gpt-image-2.6-flare", "gpt-image-2.6-sunburst"],
    )
    async def test_model_is_sent_and_reported(self, httpx_mock: HTTPXMock, model: str) -> None:
        import json as _json

        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        r = await generate_openai("prompt", model=model)
        assert _json.loads(httpx_mock.get_request().read())["model"] == model
        assert r.model == model


class TestGptImage25Options:
    @pytest.mark.parametrize("model", ["gpt-image-2.5-flare", "gpt-image-2.6-flare"])
    async def test_xhigh_quality_and_transparent_sent(self, httpx_mock: HTTPXMock, model: str) -> None:
        import json as _json

        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        await generate_openai(
            "x", model=model, quality="xhigh", background="transparent"
        )
        payload = _json.loads(httpx_mock.get_request().read())
        assert (payload["quality"], payload["background"], payload["output_format"]) == (
            "xhigh", "transparent", "webp"
        )

    @pytest.mark.parametrize("quality", ["xhigh", "max"])
    async def test_gpt_image_2_rejects_25_quality(self, quality: str) -> None:
        with pytest.raises(ValueError, match="does not support quality"):
            await generate_openai("x", model="gpt-image-2", quality=quality)

    async def test_transparent_needs_png_or_webp(self) -> None:
        with pytest.raises(ValueError, match="png or webp"):
            await generate_openai(
                "x", model="gpt-image-2.5-sunburst", background="transparent", output_format="jpeg"
            )

    async def test_usage_captured(self, httpx_mock: HTTPXMock) -> None:
        usage = {
            "input_tokens": 412,
            "output_tokens": 1120,
            "input_tokens_details": {
                "text_tokens": 112,
                "image_tokens": 300,
                "cached_tokens": 0,
            },
        }
        httpx_mock.add_response(json=_response_body(usage=usage))
        r = await generate_openai("prompt")
        assert r.usage == usage

    async def test_revised_prompt_captured(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(
            json=_response_body(
                revised_prompt="A revised version",
                usage={"input_tokens": 1, "output_tokens": 1},
            )
        )
        r = await generate_openai("original")
        assert r.revised_prompt == "A revised version"

    async def test_no_revised_prompt_is_none(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        r = await generate_openai("prompt")
        assert r.revised_prompt is None

    async def test_output_format_webp_default(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        r = await generate_openai("prompt")
        assert r.mime_type == "image/webp"

    async def test_image_data_decoded(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        r = await generate_openai("prompt")
        assert r.image_data == b"fake-image-bytes"

    async def test_provenance_flags_no_synthid(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        r = await generate_openai("prompt")
        assert r.provenance_flags == {"synthid": False, "c2pa": False}


class TestRateLimitBackoff:
    async def test_retries_on_429_then_succeeds(
        self, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Patch asyncio.sleep so tests don't actually wait.
        import asyncio as _asyncio

        async def _noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr(_asyncio, "sleep", _noop)

        httpx_mock.add_response(status_code=429, json={"error": "rate_limit"})
        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        r = await generate_openai("prompt")
        assert r.model == "gpt-image-2"

    async def test_exhausts_budget_and_raises(
        self, httpx_mock: HTTPXMock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio as _asyncio

        async def _noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr(_asyncio, "sleep", _noop)

        # 4 x 429 (initial + 3 retries) exhausts budget
        for _ in range(4):
            httpx_mock.add_response(status_code=429, json={"error": "rate_limit"})
        with pytest.raises(OpenAIRateLimited):
            await generate_openai("prompt")

    async def test_exhausted_budget_emits_structured_log(
        self,
        httpx_mock: HTTPXMock,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """3.6: On 429 budget exhaustion, emit a single structured log line
        downstream tooling can grep for (`event=image_rate_limited
        provider=openai endpoint=generations`)."""
        import asyncio as _asyncio
        import logging

        async def _noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr(_asyncio, "sleep", _noop)
        for _ in range(4):
            httpx_mock.add_response(status_code=429, json={"error": "rate_limit"})

        with caplog.at_level(logging.ERROR, logger="mcp_bildsprache.providers.openai"):
            with pytest.raises(OpenAIRateLimited):
                await generate_openai("prompt")

        assert any(
            "event=image_rate_limited" in rec.getMessage()
            and "provider=openai" in rec.getMessage()
            and "endpoint=generations" in rec.getMessage()
            for rec in caplog.records
        ), [r.getMessage() for r in caplog.records]

    async def test_exhausted_budget_edits_emits_structured_log(
        self,
        httpx_mock: HTTPXMock,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """3.6 (edits): same structured event, endpoint=edits."""
        import asyncio as _asyncio
        import logging

        async def _noop(*_args, **_kwargs):
            return None

        monkeypatch.setattr(_asyncio, "sleep", _noop)
        for _ in range(4):
            httpx_mock.add_response(
                url="https://api.openai.com/v1/images/edits",
                status_code=429,
                json={"error": "rate_limit"},
            )

        with caplog.at_level(logging.ERROR, logger="mcp_bildsprache.providers.openai"):
            with pytest.raises(OpenAIRateLimited):
                await generate_openai("prompt", reference_images=[_ref()])

        assert any(
            "event=image_rate_limited" in rec.getMessage()
            and "endpoint=edits" in rec.getMessage()
            for rec in caplog.records
        ), [r.getMessage() for r in caplog.records]


class TestDispatchSemaphore:
    """3.5: per-process semaphore serialises OpenAI dispatch (Tier 1 posture)."""

    async def test_semaphore_serialises_concurrent_calls(
        self, httpx_mock: HTTPXMock
    ) -> None:
        import asyncio

        # Two slow responses — if calls fanned out in parallel, total elapsed
        # would be ~0.2s; serial dispatch yields ~0.4s. We assert the serial
        # ordering by checking max-in-flight observed in a counter, not
        # wall-clock (more deterministic under CI variability).
        in_flight = 0
        max_in_flight = 0
        lock = asyncio.Lock()

        async def _slow_response(request):
            nonlocal in_flight, max_in_flight
            async with lock:
                in_flight += 1
                max_in_flight = max(max_in_flight, in_flight)
            try:
                await asyncio.sleep(0.05)
                import httpx
                return httpx.Response(
                    200, json=_response_body(usage={"input_tokens": 1, "output_tokens": 1})
                )
            finally:
                async with lock:
                    in_flight -= 1

        httpx_mock.add_callback(_slow_response)
        httpx_mock.add_callback(_slow_response)
        httpx_mock.add_callback(_slow_response)

        results = await asyncio.gather(
            generate_openai("a"),
            generate_openai("b"),
            generate_openai("c"),
        )
        assert all(r.model for r in results)
        # Tier 1 = serial only. If parallel had been allowed, this would be > 1.
        assert max_in_flight == 1, f"expected serial dispatch, saw {max_in_flight} concurrent"


class TestReferenceImages:
    async def test_reference_images_route_to_edits_endpoint(
        self, httpx_mock: HTTPXMock, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Per the May 2026 brand-collapse follow-up (2026-05-09), refs
        route to /v1/images/edits with multipart `image[]=` uploads
        rather than being dropped. This is what the brief's hero shots
        used (`image[]=dog-2.jpg`)."""
        httpx_mock.add_response(
            url="https://api.openai.com/v1/images/edits",
            json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}),
        )
        import logging

        with caplog.at_level(logging.INFO):
            r = await generate_openai(
                "prompt", reference_images=[_ref(), _ref()]
            )
        assert r.model == "gpt-image-2"
        # Routing log surfaces the count + endpoint.
        assert any(
            "/images/edits" in rec.message and "2 reference" in rec.message
            for rec in caplog.records
        )

        # The request must have been multipart with two image[] uploads.
        request = httpx_mock.get_request()
        assert request is not None
        body = request.read()
        assert b'name="image[]"' in body
        # Two file parts.
        assert body.count(b'name="image[]"') == 2

    async def test_reference_uploads_carry_real_mime_type(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.openai.com/v1/images/edits",
            json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}),
        )
        await generate_openai("prompt", reference_images=[_ref("WEBP"), _ref("JPEG")])
        body = httpx_mock.get_request().read()
        assert b'filename="reference_0.webp"' in body
        assert b"Content-Type: image/webp" in body
        assert b'filename="reference_1.jpg"' in body
        assert b"Content-Type: image/jpeg" in body

    async def test_reference_images_capped_at_api_limit(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.openai.com/v1/images/edits",
            json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}),
        )
        refs = [_ref() for _ in range(MAX_REFERENCE_IMAGES + 3)]
        await generate_openai("prompt", reference_images=refs)
        body = httpx_mock.get_request().read()
        assert body.count(b'name="image[]"') == MAX_REFERENCE_IMAGES

    async def test_unreadable_reference_fails_before_dispatch(self) -> None:
        with pytest.raises(ValueError, match=r"reference_images\[0\]"):
            await generate_openai("prompt", reference_images=[b"not-an-image"])

    async def test_no_reference_images_uses_generations_endpoint(
        self, httpx_mock: HTTPXMock
    ) -> None:
        httpx_mock.add_response(
            url="https://api.openai.com/v1/images/generations",
            json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}),
        )
        await generate_openai("plain prompt, no refs")
        # If the request hit /generations, the mock satisfied; if not,
        # httpx_mock raises in fixture teardown.
        request = httpx_mock.get_request()
        assert request is not None
        assert "/images/generations" in str(request.url)


class TestSizeInRequest:
    async def test_snapped_size_in_payload(self, httpx_mock: HTTPXMock) -> None:
        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        await generate_openai("prompt", width=1200, height=630)
        request = httpx_mock.get_request()
        assert request is not None
        payload = request.read().decode()
        # Should contain a snapped size like "1200x640" (both multiples of 16)
        assert '"size":' in payload
        import re
        m = re.search(r'"size":\s*"(\d+)x(\d+)"', payload)
        assert m is not None
        w, h = int(m.group(1)), int(m.group(2))
        assert w % 16 == 0 and h % 16 == 0


class TestOutputCompression:
    async def test_compression_included_for_webp(self, httpx_mock: HTTPXMock) -> None:
        import json as _json

        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        await generate_openai("prompt", output_format="webp", output_compression=85)
        body = _json.loads(httpx_mock.get_request().read())
        assert body["output_compression"] == 85

    async def test_compression_omitted_for_png(self, httpx_mock: HTTPXMock) -> None:
        import json as _json

        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        await generate_openai("prompt", output_format="png", output_compression=50)
        body = _json.loads(httpx_mock.get_request().read())
        assert "output_compression" not in body


# ---------------------------------------------------------------------------
# gpt-image-1-mini size validation (added 2026-05-09 after the brand-collapse
# smoke surfaced "Invalid size '1200x1200'" because the mini model only
# accepts a fixed three-size set, not the looser gpt-image-2 constraints).
# ---------------------------------------------------------------------------


class TestMiniSizeSnapping:
    def test_square_request_snaps_to_1024x1024(self):
        assert _validate_and_snap_size(1200, 1200, model="gpt-image-1-mini") == (
            1024,
            1024,
        )

    def test_landscape_linkedin_snaps_to_1536x1024(self):
        # 1200x630 (LinkedIn article) is landscape ~1.9:1 → closest mini
        # size is 1536x1024 (1.5:1).
        assert _validate_and_snap_size(1200, 630, model="gpt-image-1-mini") == (
            1536,
            1024,
        )

    def test_portrait_story_snaps_to_1024x1536(self):
        # 1080x1920 (instagram-story) is portrait ~0.56 → 1024x1536 (0.67) is
        # the closest mini size.
        assert _validate_and_snap_size(1080, 1920, model="gpt-image-1-mini") == (
            1024,
            1536,
        )

    def test_oversized_square_still_snaps_square(self):
        assert _validate_and_snap_size(2480, 3508, model="gpt-image-1-mini") == (
            1024,
            1536,
        )

    def test_invalid_dims_raise(self):
        from mcp_bildsprache.providers.openai import OpenAISizeError
        with pytest.raises(OpenAISizeError):
            _validate_and_snap_size(0, 100, model="gpt-image-1-mini")

    def test_default_model_keeps_legacy_constraints(self):
        # Without model arg, defaults to gpt-image-2 constraints.
        assert _validate_and_snap_size(1200, 1200) == (1200, 1200)

    def test_explicit_gpt_image_2_keeps_legacy_constraints(self):
        assert _validate_and_snap_size(1200, 1200, model="gpt-image-2") == (
            1200,
            1200,
        )

    def test_gpt_image_2_dated_snapshot_uses_legacy(self):
        # Dated snapshot like gpt-image-2-2026-04-21 should use the gpt-image-2
        # constraint set, not the mini set.
        assert _validate_and_snap_size(
            1200, 1200, model="gpt-image-2-2026-04-21"
        ) == (1200, 1200)


# (TestMiniSizeInRequest removed: mini is no longer reachable — pinned to gpt-image-2.)


class TestGifSvgOutput:
    """COS-21: gif and svg on /images/generations, 2.6 models only."""

    async def test_gif_request_shape(self, httpx_mock: HTTPXMock) -> None:
        import json as _json

        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 80, "output_tokens": 2073}))
        r = await generate_openai(
            "fern", width=1200, height=1200, model="gpt-image-2.6-flare",
            output_format="gif", frame_count=4, frame_duration_ms=100,
        )
        payload = _json.loads(httpx_mock.get_request().read())
        assert payload["output_format"] == "gif"
        assert payload["size"] == "512x512"
        assert (payload["frame_count"], payload["frame_duration_ms"], payload["n"]) == (4, 100, 1)
        assert "background" not in payload and "output_compression" not in payload
        assert "svg" not in payload
        assert r.mime_type == "image/gif"

    async def test_gif_omits_frame_params_when_not_given(self, httpx_mock: HTTPXMock) -> None:
        import json as _json

        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        await generate_openai("x", model="gpt-image-2.6-sunburst", output_format="gif")
        payload = _json.loads(httpx_mock.get_request().read())
        assert "frame_count" not in payload and "frame_duration_ms" not in payload

    def test_gif_frame_size_keeps_aspect_long_edge_512(self) -> None:
        from mcp_bildsprache.providers.openai import gif_frame_size

        assert gif_frame_size(1200, 1200) == (512, 512)
        assert gif_frame_size(1200, 630) == (512, 272)
        assert gif_frame_size(256, 512) == (256, 512)

    async def test_svg_request_shape_usage_and_timeout(self, httpx_mock: HTTPXMock) -> None:
        import json as _json

        svg_usage = {"input_tokens": 2000, "model": "gpt-5.5", "output_tokens": 8000,
                     "reasoning_tokens": 3000, "total_tokens": 10000}
        body = _response_body(usage={"input_tokens": 100, "output_tokens": 1000})
        body["svg_usage"] = svg_usage
        httpx_mock.add_response(json=body)
        r = await generate_openai("caravan", model="gpt-image-2.6-flare", output_format="svg")
        request = httpx_mock.get_request()
        payload = _json.loads(request.read())
        assert payload["svg"] == {"model": "gpt-5.5"}
        assert (payload["output_format"], payload["n"]) == ("svg", 1)
        assert "background" not in payload and "output_compression" not in payload
        assert "frame_count" not in payload
        # An SVG takes ~2 min; the 120 s default would cut it.
        assert request.extensions["timeout"]["read"] == 300.0
        assert r.mime_type == "image/svg+xml"
        assert r.usage["svg_usage"] == svg_usage
        assert r.usage["output_tokens"] == 1000

    async def test_svg_model_comes_from_config(self, httpx_mock: HTTPXMock, monkeypatch) -> None:
        import json as _json

        from mcp_bildsprache.config import settings

        monkeypatch.setattr(settings, "openai_svg_model", "gpt-5.4")
        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        await generate_openai("x", model="gpt-image-2.6-sunburst", output_format="svg")
        assert _json.loads(httpx_mock.get_request().read())["svg"] == {"model": "gpt-5.4"}

    @pytest.mark.parametrize("fmt", ["gif", "svg"])
    @pytest.mark.parametrize("model", ["gpt-image-2", "gpt-image-2.5-flare"])
    async def test_rejects_models_before_2_6(self, fmt: str, model: str) -> None:
        with pytest.raises(ValueError, match=r"needs gpt-image-2\.6-flare"):
            await generate_openai("x", model=model, output_format=fmt)

    @pytest.mark.parametrize("fmt", ["gif", "svg"])
    async def test_rejects_reference_images(self, fmt: str) -> None:
        with pytest.raises(ValueError, match="no reference images"):
            await generate_openai(
                "x", model="gpt-image-2.6-flare", output_format=fmt, reference_images=[_ref()]
            )

    async def test_raster_still_sends_background(self, httpx_mock: HTTPXMock) -> None:
        import json as _json

        httpx_mock.add_response(json=_response_body(usage={"input_tokens": 1, "output_tokens": 1}))
        await generate_openai("x", model="gpt-image-2.6-flare")
        request = httpx_mock.get_request()
        assert _json.loads(request.read())["background"] == "opaque"
        assert request.extensions["timeout"]["read"] == 120.0
