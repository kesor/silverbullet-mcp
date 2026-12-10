from __future__ import annotations

import pytest

from mcp_silverbullet.main import (
    _DEFAULT_AUTH_MODE,
    build_verifier,
    load_settings,
)
from mcp_silverbullet.verifier import JWTVerifier, StaticTokenVerifier


_JWT_ENV = {
    "MCP_SILVERBULLET_JWT_ISSUER": "https://acme.cloudflareaccess.com",
    "MCP_SILVERBULLET_JWT_AUDIENCE": "00000000000000000000000000000000",
    "MCP_SILVERBULLET_JWT_JWKS_URL": "https://acme.cloudflareaccess.com/cdn-cgi/access/certs",
}


def test_default_auth_mode_is_jwt() -> None:
    s = load_settings(_JWT_ENV)
    assert s.auth_mode == "jwt"
    assert s.auth_mode == _DEFAULT_AUTH_MODE


def test_jwt_mode_requires_jwt_env_vars() -> None:
    with pytest.raises(SystemExit, match="MCP_SILVERBULLET_JWT_ISSUER"):
        load_settings({})


def test_jwt_mode_lists_every_missing_var() -> None:
    with pytest.raises(SystemExit) as excinfo:
        load_settings(
            {"MCP_SILVERBULLET_JWT_ISSUER": "https://acme.cloudflareaccess.com"}
        )
    msg = str(excinfo.value)
    assert "MCP_SILVERBULLET_JWT_AUDIENCE" in msg
    assert "MCP_SILVERBULLET_JWT_JWKS_URL" in msg


def test_static_mode_requires_token() -> None:
    with pytest.raises(SystemExit, match="MCP_SILVERBULLET_TOKEN"):
        load_settings(
            {
                "MCP_SILVERBULLET_AUTH_MODE": "static",
            }
        )


def test_static_mode_back_compat_matches_v1_x() -> None:
    s = load_settings(
        {
            "MCP_SILVERBULLET_AUTH_MODE": "static",
            "MCP_SILVERBULLET_TOKEN": "secret",
        }
    )
    assert s.auth_mode == "static"
    assert s.token == "secret"
    assert s.sb_token == "secret"
    assert s.jwt_issuer is None


def test_unknown_auth_mode_rejected() -> None:
    with pytest.raises(SystemExit, match="MCP_SILVERBULLET_AUTH_MODE must be"):
        load_settings(
            {
                "MCP_SILVERBULLET_AUTH_MODE": "sttic",
            }
        )


def test_jwt_mode_with_token_logs_info() -> None:

    with pytest.raises(SystemExit):
        load_settings(
            {
                "MCP_SILVERBULLET_TOKEN": "old-secret",
            }
        )


def test_jwt_mode_default_fields() -> None:
    s = load_settings(_JWT_ENV)
    assert s.jwt_issuer == "https://acme.cloudflareaccess.com"
    assert s.jwt_audience == "00000000000000000000000000000000"
    assert (
        s.jwt_jwks_url
        == "https://acme.cloudflareaccess.com/cdn-cgi/access/certs"
    )
    assert s.jwt_algorithms == ("RS256",)
    assert s.jwt_leeway_seconds == 30


def test_jwt_mode_algorithms_csv_parse() -> None:
    s = load_settings(
        {
            **_JWT_ENV,
            "MCP_SILVERBULLET_JWT_ALGORITHMS": "RS256, ES256",
        }
    )
    assert s.jwt_algorithms == ("RS256", "ES256")


def test_jwt_mode_empty_algorithms_string_falls_back_to_default() -> None:
    s = load_settings(
        {
            **_JWT_ENV,
            "MCP_SILVERBULLET_JWT_ALGORITHMS": "   ",
        }
    )
    assert s.jwt_algorithms == ("RS256",)


def test_jwt_mode_leeway_override() -> None:
    s = load_settings(
        {
            **_JWT_ENV,
            "MCP_SILVERBULLET_JWT_LEEWAY_SECONDS": "60",
        }
    )
    assert s.jwt_leeway_seconds == 60


def test_jwt_mode_leeway_must_be_non_negative_integer() -> None:
    with pytest.raises(SystemExit, match="MCP_SILVERBULLET_JWT_LEEWAY_SECONDS"):
        load_settings({**_JWT_ENV, "MCP_SILVERBULLET_JWT_LEEWAY_SECONDS": "-1"})
    with pytest.raises(SystemExit, match="MCP_SILVERBULLET_JWT_LEEWAY_SECONDS"):
        load_settings(
            {**_JWT_ENV, "MCP_SILVERBULLET_JWT_LEEWAY_SECONDS": "thirty"}
        )


def test_defaults_match_v1_x() -> None:
    s = load_settings(
        {
            "MCP_SILVERBULLET_AUTH_MODE": "static",
            "MCP_SILVERBULLET_TOKEN": "secret",
        }
    )
    assert s.sb_token == "secret"
    assert s.sb_url == "http://127.0.0.1:3000"
    assert s.host == "127.0.0.1"
    assert s.port == 8000
    assert s.resource_url == "http://127.0.0.1:8000/mcp"
    assert s.allowed_hosts == ()
    assert s.journal.enabled is False
    assert s.journal.space_path is None
    assert s.list_pages_hydrate_etags is False


def test_sb_token_may_be_empty_when_sb_has_no_auth() -> None:
    s = load_settings(
        {
            "MCP_SILVERBULLET_AUTH_MODE": "static",
            "MCP_SILVERBULLET_TOKEN": "inbound",
            "MCP_SILVERBULLET_SB_TOKEN": "",
            "MCP_SILVERBULLET_SB_URL": "http://127.0.0.1:63000/",
            "MCP_SILVERBULLET_ALLOWED_HOSTS": "mcp.local, example.trycloudflare.com",
            "MCP_SILVERBULLET_PORT": "9000",
        }
    )
    assert s.sb_token == ""
    assert s.sb_url == "http://127.0.0.1:63000"
    assert s.port == 9000
    assert s.resource_url == "http://127.0.0.1:9000/mcp"
    assert s.allowed_hosts == ("mcp.local", "example.trycloudflare.com")


def test_bad_port() -> None:
    with pytest.raises(SystemExit, match="MCP_SILVERBULLET_PORT"):
        load_settings(
            {
                "MCP_SILVERBULLET_AUTH_MODE": "static",
                "MCP_SILVERBULLET_TOKEN": "x",
                "MCP_SILVERBULLET_PORT": "nope",
            }
        )


@pytest.mark.parametrize("raw", ["1", "true", "yes", "on", "TRUE", "  on  "])
def test_list_pages_hydrate_etags_truthy_values_enable(raw: str) -> None:
    s = load_settings(
        {
            "MCP_SILVERBULLET_AUTH_MODE": "static",
            "MCP_SILVERBULLET_TOKEN": "x",
            "MCP_SILVERBULLET_LIST_PAGES_HYDRATE_ETAGS": raw,
        }
    )
    assert s.list_pages_hydrate_etags is True


@pytest.mark.parametrize("raw", ["", "0", "no", "false", "off", "anything-else"])
def test_list_pages_hydrate_etags_other_values_disable(raw: str) -> None:
    s = load_settings(
        {
            "MCP_SILVERBULLET_AUTH_MODE": "static",
            "MCP_SILVERBULLET_TOKEN": "x",
            "MCP_SILVERBULLET_LIST_PAGES_HYDRATE_ETAGS": raw,
        }
    )
    assert s.list_pages_hydrate_etags is False


def test_build_verifier_picks_jwt_in_jwt_mode() -> None:
    s = load_settings(_JWT_ENV)
    v = build_verifier(s)
    assert isinstance(v, JWTVerifier)
    assert v._issuer == "https://acme.cloudflareaccess.com"  # noqa: SLF001
    assert v._audience == "00000000000000000000000000000000"  # noqa: SLF001
    assert (
        v._jwks_client.uri  # noqa: SLF001
        == "https://acme.cloudflareaccess.com/cdn-cgi/access/certs"
    )


def test_build_verifier_picks_static_in_static_mode() -> None:
    s = load_settings(
        {
            "MCP_SILVERBULLET_AUTH_MODE": "static",
            "MCP_SILVERBULLET_TOKEN": "secret",
        }
    )
    v = build_verifier(s)
    assert isinstance(v, StaticTokenVerifier)
    assert v._token == b"secret"  # noqa: SLF001


def test_log_level_defaults_to_info() -> None:
    s = load_settings(_JWT_ENV)
    assert s.log_level == "INFO"


def test_log_level_debug_from_env() -> None:
    s = load_settings({**_JWT_ENV, "MCP_SILVERBULLET_LOG_LEVEL": "debug"})
    assert s.log_level == "DEBUG"


def test_debug_flag_enables_debug_log_level() -> None:
    s = load_settings({**_JWT_ENV, "MCP_SILVERBULLET_DEBUG": "1"})
    assert s.log_level == "DEBUG"


def test_explicit_log_level_wins_over_debug_flag() -> None:
    s = load_settings(
        {
            **_JWT_ENV,
            "MCP_SILVERBULLET_DEBUG": "1",
            "MCP_SILVERBULLET_LOG_LEVEL": "warning",
        }
    )
    assert s.log_level == "WARNING"


def test_unknown_log_level_rejected() -> None:
    with pytest.raises(SystemExit, match="MCP_SILVERBULLET_LOG_LEVEL"):
        load_settings({**_JWT_ENV, "MCP_SILVERBULLET_LOG_LEVEL": "verbose"})