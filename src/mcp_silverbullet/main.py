"""Entry point: read env settings and serve the MCP bridge over HTTP."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from dataclasses import dataclass

from mcp.server.auth.provider import TokenVerifier
from mcp.server.transport_security import TransportSecuritySettings

from mcp_silverbullet.http_debug import (
    RequestDumpMiddleware,
    install_http_debug_hooks,
)
from mcp_silverbullet.journal import (
    JournalConfig,
    _is_truthy,
    resolve_journal_config,
)
from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.server import build_mcp
from mcp_silverbullet.verifier import (
    DEFAULT_ALGORITHMS,
    DEFAULT_LEEWAY_SECONDS,
    select_verifier,
)

_DEFAULT_HOST = "127.0.0.1"
_DEFAULT_PORT = 8000
_DEFAULT_SB_URL = "http://127.0.0.1:3000"

_DEFAULT_AUTH_MODE = "jwt"

_DEFAULT_LOG_LEVEL = "INFO"
_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})


@dataclass(frozen=True)
class Settings:
    token: str
    sb_url: str
    sb_token: str
    resource_url: str
    host: str
    port: int
    allowed_hosts: tuple[str, ...]
    journal: JournalConfig
    list_pages_hydrate_etags: bool
    auth_mode: str
    jwt_issuer: str | None
    jwt_audience: str | None
    jwt_jwks_url: str | None
    jwt_algorithms: tuple[str, ...]
    jwt_leeway_seconds: int
    log_level: str


def _parse_csv(raw: str) -> tuple[str, ...]:
    return tuple(entry.strip() for entry in raw.split(",") if entry.strip())


def load_settings(environ: dict[str, str] | None = None) -> Settings:
    env = os.environ if environ is None else environ
    auth_mode = (
        env.get("MCP_SILVERBULLET_AUTH_MODE") or _DEFAULT_AUTH_MODE
    ).strip().lower()
    if auth_mode not in ("jwt", "static"):
        raise SystemExit(
            f"MCP_SILVERBULLET_AUTH_MODE must be 'jwt' or 'static', "
            f"got {auth_mode!r}"
        )

    token = (env.get("MCP_SILVERBULLET_TOKEN") or "").strip()
    if auth_mode == "static" and not token:
        raise SystemExit(
            "MCP_SILVERBULLET_AUTH_MODE=static requires "
            "MCP_SILVERBULLET_TOKEN to be set"
        )
    if auth_mode == "jwt" and not token:
        logging.basicConfig(level=logging.INFO, force=True)
        logging.info(
            "MCP_SILVERBULLET_TOKEN is set but ignored in JWT mode; "
            "the bridge validates tokens against the IdP's JWKS "
            "(MCP_SILVERBULLET_JWT_ISSUER / _AUDIENCE / _JWKS_URL). "
            "To switch back to v1.x static-token auth, set "
            "MCP_SILVERBULLET_AUTH_MODE=static."
        )

    jwt_issuer = (
        (env.get("MCP_SILVERBULLET_JWT_ISSUER") or "").strip() or None
    )
    jwt_audience = (
        (env.get("MCP_SILVERBULLET_JWT_AUDIENCE") or "").strip() or None
    )
    jwt_jwks_url = (
        (env.get("MCP_SILVERBULLET_JWT_JWKS_URL") or "").strip() or None
    )
    jwt_algos_raw = (
        env.get("MCP_SILVERBULLET_JWT_ALGORITHMS") or ""
    ).strip()
    jwt_algorithms = (
        _parse_csv(jwt_algos_raw) if jwt_algos_raw else DEFAULT_ALGORITHMS
    )
    jwt_leeway_raw = (
        env.get("MCP_SILVERBULLET_JWT_LEEWAY_SECONDS") or ""
    ).strip()
    try:
        jwt_leeway_seconds = (
            int(jwt_leeway_raw) if jwt_leeway_raw else DEFAULT_LEEWAY_SECONDS
        )
    except ValueError as exc:
        raise SystemExit(
            f"MCP_SILVERBULLET_JWT_LEEWAY_SECONDS must be an integer, "
            f"got {jwt_leeway_raw!r}"
        ) from exc
    if jwt_leeway_seconds < 0:
        raise SystemExit(
            f"MCP_SILVERBULLET_JWT_LEEWAY_SECONDS must be non-negative, "
            f"got {jwt_leeway_seconds}"
        )

    if auth_mode == "jwt":
        missing = [
            name
            for name, value in (
                ("MCP_SILVERBULLET_JWT_ISSUER", jwt_issuer),
                ("MCP_SILVERBULLET_JWT_AUDIENCE", jwt_audience),
                ("MCP_SILVERBULLET_JWT_JWKS_URL", jwt_jwks_url),
            )
            if not value
        ]
        if missing:
            raise SystemExit(
                "MCP_SILVERBULLET_AUTH_MODE=jwt requires: "
                + ", ".join(missing)
            )

    port_raw = (env.get("MCP_SILVERBULLET_PORT") or str(_DEFAULT_PORT)).strip()
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise SystemExit(
            f"MCP_SILVERBULLET_PORT must be an integer, got {port_raw!r}"
        ) from exc
    hosts_raw = (env.get("MCP_SILVERBULLET_ALLOWED_HOSTS") or "").strip()
    allowed = tuple(h.strip() for h in hosts_raw.split(",") if h.strip())
    sb_token = env.get("MCP_SILVERBULLET_SB_TOKEN")
    if sb_token is None:
        sb_token = token
    else:
        sb_token = sb_token.strip()
    host = (env.get("MCP_SILVERBULLET_HOST") or _DEFAULT_HOST).strip()
    resource_default = f"http://{host}:{port}/mcp"
    list_pages_hydrate_etags = _is_truthy(
        env.get("MCP_SILVERBULLET_LIST_PAGES_HYDRATE_ETAGS", "")
    )
    log_level_raw = (env.get("MCP_SILVERBULLET_LOG_LEVEL") or "").strip()
    if log_level_raw:
        log_level = log_level_raw.upper()
    elif _is_truthy(env.get("MCP_SILVERBULLET_DEBUG", "")):
        log_level = "DEBUG"
    else:
        log_level = _DEFAULT_LOG_LEVEL
    if log_level not in _LOG_LEVELS:
        raise SystemExit(
            f"MCP_SILVERBULLET_LOG_LEVEL must be one of "
            f"{sorted(_LOG_LEVELS)}, got {log_level_raw!r}"
        )
    return Settings(
        token=token,
        sb_url=(env.get("MCP_SILVERBULLET_SB_URL") or _DEFAULT_SB_URL).rstrip("/"),
        sb_token=sb_token,
        resource_url=(
            env.get("MCP_SILVERBULLET_RESOURCE_URL") or resource_default
        ).rstrip("/"),
        host=host,
        port=port,
        allowed_hosts=allowed,
        journal=resolve_journal_config(env),
        list_pages_hydrate_etags=list_pages_hydrate_etags,
        auth_mode=auth_mode,
        jwt_issuer=jwt_issuer,
        jwt_audience=jwt_audience,
        jwt_jwks_url=jwt_jwks_url,
        jwt_algorithms=jwt_algorithms,
        jwt_leeway_seconds=jwt_leeway_seconds,
        log_level=log_level,
    )


def _transport_security(
    settings: Settings,
) -> TransportSecuritySettings | None:
    if not settings.allowed_hosts:
        return None
    hosts = list(dict.fromkeys((settings.host, *settings.allowed_hosts)))
    return TransportSecuritySettings(allowed_hosts=hosts)


def build_verifier(settings: Settings) -> TokenVerifier:
    return select_verifier(
        auth_mode=settings.auth_mode,
        static_token=settings.token or None,
        jwt_issuer=settings.jwt_issuer,
        jwt_audience=settings.jwt_audience,
        jwt_jwks_url=settings.jwt_jwks_url,
        jwt_algorithms=settings.jwt_algorithms,
        jwt_leeway_seconds=settings.jwt_leeway_seconds,
    )


async def serve(settings: Settings | None = None) -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    settings = settings if settings is not None else load_settings()
    if settings.log_level == "DEBUG":
        logging.getLogger().setLevel(logging.DEBUG)
        for name in (
            "mcp_silverbullet",
            "mcp.server",
            "mcp.server.lowlevel",
            "mcp.server.mcpserver",
            "uvicorn",
            "uvicorn.error",
        ):
            logging.getLogger(name).setLevel(logging.DEBUG)
    else:
        logging.getLogger().setLevel(settings.log_level)
    if settings.log_level == "DEBUG":
        install_http_debug_hooks()
        logging.info(
            "debug logging on (MCP_SILVERBULLET_LOG_LEVEL=%s); "
            "non-HTTP/1 first-bytes and sanitized request metadata "
            "will be logged. UVICORN_LOG_LEVEL is ignored — uvicorn "
            "is configured from this env var, not its own.",
            settings.log_level,
        )
    async with SBClient(settings.sb_url, settings.sb_token) as sb:
        verifier = build_verifier(settings)
        mcp = build_mcp(
            sb,
            verifier=verifier,
            resource_url=settings.resource_url,
            journal=settings.journal,
            list_pages_hydrate_etags=settings.list_pages_hydrate_etags,
            log_level=settings.log_level,
        )
        print(
            f"mcp-silverbullet listening on http://{settings.host}:{settings.port}/mcp "
            f"(SB {settings.sb_url}, auth={settings.auth_mode}, "
            f"log={settings.log_level})",
            file=sys.stderr,
        )
        await _run_http(mcp, settings)


async def _run_http(mcp: object, settings: Settings) -> None:
    import uvicorn
    from mcp.server.mcpserver.server import MCPServer

    assert isinstance(mcp, MCPServer)
    starlette_app = mcp.streamable_http_app(
        transport_security=_transport_security(settings),
        host=settings.host,
    )
    if settings.log_level == "DEBUG":
        starlette_app.add_middleware(RequestDumpMiddleware)
    config = uvicorn.Config(
        starlette_app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=True,
        proxy_headers=True,
    )
    server = uvicorn.Server(config)
    await server.serve()


def run() -> None:
    asyncio.run(serve())


_select_verifier = select_verifier


if __name__ == "__main__":  # pragma: no cover
    run()