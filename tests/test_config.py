"""Tests for configuration module."""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from mcp_bildsprache.config import Settings


class TestDefaultSettings:
    def test_default_settings_values(self):
        """Verify default values for transport, host, port, enable_hosting."""
        with patch.dict("os.environ", {}, clear=True):
            s = Settings()
        assert s.transport == "stdio"
        assert s.host == "127.0.0.1"
        assert s.port == 8000
        assert s.enable_hosting is True


class TestMissingApiKeysWarning:
    def test_missing_api_keys_warns(self, caplog):
        """With no API keys set, a warning is logged listing missing keys."""
        with patch.dict("os.environ", {}, clear=True):
            with caplog.at_level(logging.WARNING):
                Settings()
        assert "Missing API keys" in caplog.text
        assert "GEMINI_API_KEY" in caplog.text
        assert "OPENAI_API_KEY" in caplog.text


class TestEnsureApiKey:
    def test_ensure_api_key_returns_configured_key(self):
        with patch.dict("os.environ", {"MCP_BILDSPRACHE_API_KEY": "my-fixed-key"}, clear=True):
            s = Settings()
        assert s.ensure_api_key() == "my-fixed-key"

    def test_ensure_api_key_generates_when_empty(self):
        with patch.dict("os.environ", {}, clear=True):
            s = Settings()
        key = s.ensure_api_key()
        assert key.startswith("bmcp_")
        # Should be stored on the instance now. The field is a SecretStr
        # (since 4fe6b83), so compare the unwrapped value.
        assert s.mcp_bildsprache_api_key.get_secret_value() == key


class TestBaseUrl:
    def test_base_url_from_public_url(self):
        with patch.dict(
            "os.environ",
            {"MCP_BILDSPRACHE_PUBLIC_URL": "https://bildsprache.example.com/"},
            clear=True,
        ):
            s = Settings()
        # Trailing slash should be stripped
        assert s.base_url == "https://bildsprache.example.com"

    def test_base_url_fallback_to_host_port(self):
        with patch.dict("os.environ", {}, clear=True):
            s = Settings()
        assert s.base_url == "http://127.0.0.1:8000"


GUEST_ENV = {
    "MCP_BILDSPRACHE_API_KEY": "owner-key",
    "MCP_GUEST_API_KEY": "bmcp_guest-key",
    "GUEST_ORG": "acme",
    "GUEST_BRAND": "yorizon",
    "GUEST_MONTHLY_CAP_EUR": "25",
}


class TestGuestSettings:
    def test_complete_guest_starts(self):
        with patch.dict("os.environ", GUEST_ENV, clear=True):
            assert Settings().guest_monthly_cap_eur == 25

    def test_no_guest_key_ignores_the_rest(self):
        env = {"MCP_GUEST_API_KEY": "", "GUEST_ORG": "", "GUEST_BRAND": "nope", "GUEST_MONTHLY_CAP_EUR": "0"}
        with patch.dict("os.environ", env, clear=True):
            Settings()

    @pytest.mark.parametrize(
        ("change", "message"),
        [
            ({"MCP_GUEST_API_KEY": "owner-key"}, "must differ"),
            # HTTP strips the space, so this key would log in as the owner.
            ({"MCP_GUEST_API_KEY": "owner-key "}, "whitespace"),
            ({"MCP_GUEST_API_KEY": " "}, "whitespace"),
            # Without the prefix an old key would be swapped for the CF Access identity.
            ({"MCP_GUEST_API_KEY": "guest-key"}, "must start with 'bmcp_'"),
            ({"GUEST_ORG": ""}, "GUEST_ORG"),
            ({"GUEST_ORG": "two words"}, "GUEST_ORG"),
            ({"GUEST_ORG": "Owner"}, "GUEST_ORG"),
            ({"GUEST_BRAND": ""}, "GUEST_BRAND"),
            ({"GUEST_BRAND": "storykeep"}, "GUEST_BRAND"),
            ({"GUEST_MONTHLY_CAP_EUR": "0"}, "GUEST_MONTHLY_CAP_EUR"),
            ({"GUEST_MONTHLY_CAP_EUR": "-1"}, "GUEST_MONTHLY_CAP_EUR"),
            ({"LEDGER_ENABLED": "false"}, "LEDGER_ENABLED"),
        ],
    )
    def test_incomplete_guest_refuses_to_start(self, change, message):
        with patch.dict("os.environ", GUEST_ENV | change, clear=True):
            with pytest.raises(SystemExit, match=message) as exc:
                Settings()
        assert "owner-key" not in str(exc.value) and "guest-key" not in str(exc.value)

    @pytest.mark.parametrize("cap", ["nan", "inf", "lots"])
    def test_cap_must_be_a_number(self, cap):
        with patch.dict("os.environ", GUEST_ENV | {"GUEST_MONTHLY_CAP_EUR": cap}, clear=True):
            with pytest.raises(ValueError, match="guest_monthly_cap_eur") as exc:
                Settings()
        assert "owner-key" not in str(exc.value) and "guest-key" not in str(exc.value)
