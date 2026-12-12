"""Bearer token verifiers: Cloudflare Access JWT or a static shared secret."""

from __future__ import annotations

import hmac
from collections.abc import Iterable
from typing import Any

import jwt
from jwt import PyJWKClient
from mcp.server.auth.provider import AccessToken, TokenVerifier


_SCOPES = ("notes:read", "notes:write")
DEFAULT_LEEWAY_SECONDS = 30
# Pinned, never taken from the token or JWKS: blocks HS256 algorithm confusion.
DEFAULT_ALGORITHMS: tuple[str, ...] = ("RS256",)


class JWTVerifier:
    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_url: str,
        algorithms: Iterable[str] = DEFAULT_ALGORITHMS,
        leeway_seconds: int = DEFAULT_LEEWAY_SECONDS,
        required_claims: Iterable[str] = (
            "exp",
            "iat",
            "iss",
            "aud",
            "sub",
        ),
    ) -> None:
        self._algorithms = tuple(algorithms)
        self._issuer = issuer
        self._audience = audience
        self._leeway = leeway_seconds
        self._required_claims = frozenset(required_claims)
        self._jwks_client = PyJWKClient(jwks_url)

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            signing_key = self._jwks_client.get_signing_key_from_jwt(token).key
            claims = jwt.decode(
                token,
                signing_key,
                algorithms=self._algorithms,
                issuer=self._issuer,
                audience=self._audience,
                leeway=self._leeway,
                options={"require": list(self._required_claims)},
            )
        except jwt.PyJWTError:
            return None
        return _access_token_from_claims(claims, token)


def _access_token_from_claims(
    claims: dict[str, Any], token: str
) -> AccessToken:
    return AccessToken(
        token=token,
        client_id=str(
            claims.get("azp")
            or claims.get("client_id")
            or "cloudflare-access"
        ),
        scopes=list(_SCOPES),
        subject=str(claims["sub"]),
        expires_at=claims.get("exp"),
        claims=claims,
    )


class StaticTokenVerifier:
    def __init__(self, token: str) -> None:
        self._token = token.encode()

    async def verify_token(self, token: str) -> AccessToken | None:
        if hmac.compare_digest(token.encode(), self._token):
            return AccessToken(
                token=token,
                client_id="grok",
                scopes=list(_SCOPES),
                subject="local",
            )
        return None


def select_verifier(
    *,
    auth_mode: str,
    static_token: str | None,
    jwt_issuer: str | None,
    jwt_audience: str | None,
    jwt_jwks_url: str | None,
    jwt_algorithms: Iterable[str] = DEFAULT_ALGORITHMS,
    jwt_leeway_seconds: int = DEFAULT_LEEWAY_SECONDS,
) -> TokenVerifier:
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
            raise ValueError(
                "MCP_SILVERBULLET_AUTH_MODE=jwt requires "
                + ", ".join(missing)
                + " to be set"
            )
        return JWTVerifier(
            issuer=jwt_issuer,  # type: ignore[arg-type]
            audience=jwt_audience,  # type: ignore[arg-type]
            jwks_url=jwt_jwks_url,  # type: ignore[arg-type]
            algorithms=jwt_algorithms,
            leeway_seconds=jwt_leeway_seconds,
        )
    if auth_mode == "static":
        if not static_token:
            raise ValueError(
                "MCP_SILVERBULLET_AUTH_MODE=static requires "
                "MCP_SILVERBULLET_TOKEN to be set"
            )
        return StaticTokenVerifier(static_token)
    raise ValueError(
        f"unknown MCP_SILVERBULLET_AUTH_MODE {auth_mode!r}; "
        "expected 'jwt' or 'static'"
    )


__all__ = [
    "JWTVerifier",
    "StaticTokenVerifier",
    "select_verifier",
]