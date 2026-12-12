from __future__ import annotations

import time

import jwt
import pytest

from mcp_silverbullet.verifier import (
    JWTVerifier,
    StaticTokenVerifier,
    _SCOPES,
    select_verifier,
)


@pytest.fixture
def rsa_keypair() -> tuple[str, str]:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private_pem, public_pem


@pytest.fixture
def jwks_server_url(rsa_keypair, monkeypatch) -> str:
    _private_pem, public_pem = rsa_keypair
    import base64

    from cryptography.hazmat.primitives import serialization as _ser

    pubkey = _ser.load_pem_public_key(public_pem.encode())
    numbers = pubkey.public_numbers()  # type: ignore[attr-defined]

    def _b64u(value: int) -> str:
        raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    jwk = {
        "kty": "RSA",
        "kid": "test-key-1",
        "alg": "RS256",
        "use": "sig",
        "n": _b64u(numbers.n),
        "e": _b64u(numbers.e),
    }
    jwks_doc = {"keys": [jwk]}

    def fake_fetch_data(self) -> dict:  # noqa: ANN001
        return jwks_doc

    monkeypatch.setattr(
        "jwt.PyJWKClient.fetch_data", fake_fetch_data, raising=True
    )
    return "https://test.local/.well-known/jwks.json"


@pytest.fixture
def verifier(jwks_server_url: str) -> JWTVerifier:
    return JWTVerifier(
        issuer="https://acme.cloudflareaccess.com",
        audience="00000000000000000000000000000000",
        jwks_url=jwks_server_url,
    )


def _sign(private_pem: str, **claim_overrides) -> str:
    now = int(time.time())
    claims = {
        "iss": "https://acme.cloudflareaccess.com",
        "aud": "00000000000000000000000000000000",
        "sub": "user-uuid-1234",
        "email": "[email protected]",
        "auth_status": "PASS",
        "iat": now,
        "exp": now + 300,
    }
    for key, value in list(claim_overrides.items()):
        if value is None:
            claims.pop(key, None)
            del claim_overrides[key]
    claims.update(claim_overrides)
    return jwt.encode(claims, private_pem, algorithm="RS256", headers={"kid": "test-key-1"})


@pytest.mark.asyncio
async def test_valid_token_returns_access_token(
    verifier: JWTVerifier, rsa_keypair: tuple[str, str]
) -> None:
    private_pem, _ = rsa_keypair
    token = _sign(private_pem)

    info = await verifier.verify_token(token)

    assert info is not None
    assert info.subject == "user-uuid-1234"
    assert info.client_id == "cloudflare-access"
    assert info.scopes == list(_SCOPES)
    assert info.claims is not None
    assert info.claims["email"] == "[email protected]"
    assert info.claims["auth_status"] == "PASS"
    assert info.expires_at is not None
    assert info.expires_at == pytest.approx(int(time.time()) + 300, abs=5)


@pytest.mark.asyncio
async def test_azp_claim_used_for_client_id(
    verifier: JWTVerifier, rsa_keypair: tuple[str, str]
) -> None:
    private_pem, _ = rsa_keypair
    token = _sign(private_pem, azp="my-app-client-id")

    info = await verifier.verify_token(token)
    assert info is not None
    assert info.client_id == "my-app-client-id"


@pytest.mark.asyncio
async def test_client_id_claim_used_when_no_azp(
    verifier: JWTVerifier, rsa_keypair: tuple[str, str]
) -> None:
    private_pem, _ = rsa_keypair
    token = _sign(private_pem, client_id="oauth-client-id")

    info = await verifier.verify_token(token)
    assert info is not None
    assert info.client_id == "oauth-client-id"


@pytest.mark.asyncio
async def test_wrong_signature_returns_none(
    verifier: JWTVerifier, rsa_keypair: tuple[str, str]
) -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    other_private = (
        rsa.generate_private_key(public_exponent=65537, key_size=2048)
        .private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode()
    )
    token = _sign(other_private)

    assert await verifier.verify_token(token) is None


@pytest.mark.asyncio
async def test_expired_token_returns_none(
    verifier: JWTVerifier, rsa_keypair: tuple[str, str]
) -> None:
    private_pem, _ = rsa_keypair
    now = int(time.time())
    token = _sign(private_pem, iat=now - 600, exp=now - 60)

    assert await verifier.verify_token(token) is None


@pytest.mark.asyncio
async def test_expired_token_within_leeway_accepted(
    jwks_server_url: str, rsa_keypair: tuple[str, str]
) -> None:
    private_pem, _ = rsa_keypair
    verifier = JWTVerifier(
        issuer="https://acme.cloudflareaccess.com",
        audience="00000000000000000000000000000000",
        jwks_url=jwks_server_url,
        leeway_seconds=30,
    )
    now = int(time.time())
    token = _sign(private_pem, iat=now - 60, exp=now - 5)

    assert await verifier.verify_token(token) is not None


@pytest.mark.asyncio
async def test_future_nbf_returns_none(
    verifier: JWTVerifier, rsa_keypair: tuple[str, str]
) -> None:
    private_pem, _ = rsa_keypair
    now = int(time.time())
    token = _sign(private_pem, nbf=now + 600)

    assert await verifier.verify_token(token) is None


@pytest.mark.asyncio
async def test_wrong_issuer_returns_none(
    verifier: JWTVerifier, rsa_keypair: tuple[str, str]
) -> None:
    private_pem, _ = rsa_keypair
    token = _sign(
        private_pem, iss="https://attacker.example.com"
    )

    assert await verifier.verify_token(token) is None


@pytest.mark.asyncio
async def test_wrong_audience_returns_none(
    verifier: JWTVerifier, rsa_keypair: tuple[str, str]
) -> None:
    private_pem, _ = rsa_keypair
    token = _sign(
        private_pem, aud="ffffffffffffffffffffffffffffffff"
    )

    assert await verifier.verify_token(token) is None


@pytest.mark.asyncio
async def test_missing_sub_returns_none(
    verifier: JWTVerifier, rsa_keypair: tuple[str, str]
) -> None:
    private_pem, _ = rsa_keypair
    claims = {
        "iss": "https://acme.cloudflareaccess.com",
        "aud": "00000000000000000000000000000000",
        "iat": int(time.time()),
        "exp": int(time.time()) + 300,
    }
    token = jwt.encode(claims, private_pem, algorithm="RS256")

    assert await verifier.verify_token(token) is None


@pytest.mark.asyncio
async def test_missing_exp_returns_none(
    verifier: JWTVerifier, rsa_keypair: tuple[str, str]
) -> None:
    private_pem, _ = rsa_keypair
    now = int(time.time())
    claims = {
        "iss": "https://acme.cloudflareaccess.com",
        "aud": "00000000000000000000000000000000",
        "sub": "user-uuid-1234",
        "iat": now,
    }
    token = jwt.encode(claims, private_pem, algorithm="RS256")

    assert await verifier.verify_token(token) is None


@pytest.mark.asyncio
async def test_hs256_downgrade_returns_none(
    jwks_server_url: str, rsa_keypair: tuple[str, str]
) -> None:
    from cryptography.hazmat.primitives import serialization as _ser

    _, public_pem = rsa_keypair
    pubkey = _ser.load_pem_public_key(public_pem.encode())
    numbers = pubkey.public_numbers()  # type: ignore[attr-defined]
    hmac_secret = numbers.n.to_bytes(
        (numbers.n.bit_length() + 7) // 8, "big"
    )
    now = int(time.time())
    claims = {
        "iss": "https://acme.cloudflareaccess.com",
        "aud": "00000000000000000000000000000000",
        "sub": "attacker",
        "iat": now,
        "exp": now + 300,
    }
    import json as _json

    from jwt.api_jws import PyJWS

    token = PyJWS().encode(
        _json.dumps(claims, separators=(",", ":")).encode(),
        hmac_secret,
        algorithm="HS256",
        headers={"kid": "test-key-1"},
    )

    verifier = JWTVerifier(
        issuer="https://acme.cloudflareaccess.com",
        audience="00000000000000000000000000000000",
        jwks_url=jwks_server_url,
        algorithms=["RS256"],
    )
    assert await verifier.verify_token(token) is None


@pytest.mark.asyncio
async def test_garbage_token_returns_none(
    verifier: JWTVerifier,
) -> None:
    assert await verifier.verify_token("not-a-jwt") is None


@pytest.mark.asyncio
async def test_empty_token_returns_none(
    verifier: JWTVerifier,
) -> None:
    assert await verifier.verify_token("") is None


@pytest.mark.asyncio
async def test_extra_required_claim_enforced(
    jwks_server_url: str, rsa_keypair: tuple[str, str]
) -> None:
    private_pem, _ = rsa_keypair
    verifier = JWTVerifier(
        issuer="https://acme.cloudflareaccess.com",
        audience="00000000000000000000000000000000",
        jwks_url=jwks_server_url,
        required_claims=("exp", "iat", "iss", "aud", "sub", "email"),
    )
    token_no_email = _sign(private_pem, email=None)
    decoded = jwt.decode(
        token_no_email, options={"verify_signature": False}
    )
    assert "email" not in decoded
    assert await verifier.verify_token(token_no_email) is None

    token_with_email = _sign(private_pem, email="[email protected]")
    assert await verifier.verify_token(token_with_email) is not None


def test_select_verifier_picks_jwt_in_jwt_mode() -> None:
    v = select_verifier(
        auth_mode="jwt",
        static_token=None,
        jwt_issuer="https://acme.cloudflareaccess.com",
        jwt_audience="aud",
        jwt_jwks_url="https://acme.cloudflareaccess.com/certs",
    )
    assert isinstance(v, JWTVerifier)


def test_select_verifier_picks_static_in_static_mode() -> None:
    v = select_verifier(
        auth_mode="static",
        static_token="secret",
        jwt_issuer=None,
        jwt_audience=None,
        jwt_jwks_url=None,
    )
    assert isinstance(v, StaticTokenVerifier)


@pytest.mark.parametrize(
    "missing",
    [
        {"jwt_issuer": None},
        {"jwt_audience": None},
        {"jwt_jwks_url": None},
        {"jwt_issuer": None, "jwt_audience": None},
        {"jwt_issuer": None, "jwt_jwks_url": None},
        {"jwt_audience": None, "jwt_jwks_url": None},
        {"jwt_issuer": None, "jwt_audience": None, "jwt_jwks_url": None},
    ],
)
def test_select_verifier_jwt_mode_requires_all_three(missing: dict) -> None:
    kwargs = {
        "auth_mode": "jwt",
        "static_token": None,
        "jwt_issuer": "https://acme.cloudflareaccess.com",
        "jwt_audience": "aud",
        "jwt_jwks_url": "https://acme.cloudflareaccess.com/certs",
    }
    kwargs.update(missing)
    with pytest.raises(ValueError, match="MCP_SILVERBULLET_JWT_"):
        select_verifier(**kwargs)


def test_select_verifier_static_mode_requires_token() -> None:
    with pytest.raises(ValueError, match="MCP_SILVERBULLET_TOKEN"):
        select_verifier(
            auth_mode="static",
            static_token="",
            jwt_issuer=None,
            jwt_audience=None,
            jwt_jwks_url=None,
        )


def test_select_verifier_unknown_mode_rejected() -> None:
    with pytest.raises(ValueError, match="unknown MCP_SILVERBULLET_AUTH_MODE"):
        select_verifier(
            auth_mode="foo",
            static_token=None,
            jwt_issuer=None,
            jwt_audience=None,
            jwt_jwks_url=None,
        )