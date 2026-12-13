from __future__ import annotations

import httpx2 as httpx
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver.server import MCPServer

from mcp_silverbullet.sb_client import SBClient
from mcp_silverbullet.server import build_mcp
from tool_results import payload as _payload, strip_paging as _strip_paging


TOKEN = "test-secret-do-not-use-in-prod"
RESOURCE_URL = "http://bridge.test/mcp"
APP_HOST = "bridge.test"


def _build_app(handler) -> MCPServer:
    sb = SBClient.__new__(SBClient)
    sb._client = httpx.AsyncClient(
        base_url="http://sb.test",
        headers={"Authorization": f"Bearer {TOKEN}"},
        transport=httpx.MockTransport(handler),
    )
    return build_mcp(sb, token=TOKEN, resource_url=RESOURCE_URL)


def _wire_app(handler) -> MCPServer:
    mcp = _build_app(handler)
    return mcp.streamable_http_app(host=APP_HOST)


@pytest.mark.asyncio
async def test_post_without_authorization_returns_401_with_resource_metadata() -> None:
    app = _wire_app(lambda req: httpx.Response(200, text="should not be called"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://bridge.test",
    ) as client:
        response = await client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            content=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
        )

    assert response.status_code == 401
    www_auth = response.headers.get("WWW-Authenticate", "")
    assert www_auth.startswith("Bearer ")
    assert 'error="invalid_token"' in www_auth
    assert 'resource_metadata="http://bridge.test/.well-known/oauth-protected-resource/mcp"' in www_auth


@pytest.mark.asyncio
async def test_post_with_wrong_token_returns_401_with_same_shape() -> None:
    app = _wire_app(lambda req: httpx.Response(200, text="should not be called"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://bridge.test",
    ) as client:
        response = await client.post(
            "/mcp",
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Authorization": "Bearer not-the-real-token",
            },
            content=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
        )

    assert response.status_code == 401
    www_auth = response.headers.get("WWW-Authenticate", "")
    assert www_auth.startswith("Bearer ")
    assert 'error="invalid_token"' in www_auth
    assert 'resource_metadata="http://bridge.test/.well-known/oauth-protected-resource/mcp"' in www_auth


@pytest.mark.asyncio
async def test_discovery_doc_returns_rfc_9728_metadata() -> None:
    app = _wire_app(lambda req: httpx.Response(200, text="unused"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://bridge.test",
    ) as client:
        response = await client.get("/.well-known/oauth-protected-resource/mcp")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    doc = response.json()
    assert doc["resource"] == RESOURCE_URL
    assert doc["authorization_servers"] == [RESOURCE_URL]
    assert doc["bearer_methods_supported"] == ["header"]
    assert "scopes_supported" not in doc


@pytest.mark.asyncio
async def test_post_with_wrong_accept_header_returns_406() -> None:
    app = _wire_app(lambda req: httpx.Response(200, text="should not be called"))
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge.test",
        ) as client:
            response = await client.post(
                "/mcp",
                headers={
                    "Accept": "text/plain",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {TOKEN}",
                },
                content=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
            )

    assert response.status_code == 406
    assert "application/json" in response.text
    assert "text/event-stream" in response.text


@pytest.mark.asyncio
async def test_full_initialize_then_read_page_roundtrip_over_http() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/.fs/index.md"
        return httpx.Response(200, text="# hello over the wire")

    app = _wire_app(handler)
    async with app.router.lifespan_context(app):
        http_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge.test",
            headers={"Authorization": f"Bearer {TOKEN}"},
        )
        async with http_client:
            async with streamable_http_client(
                url=f"{RESOURCE_URL}",
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    init_result = await session.initialize()
                    assert init_result.server_info.name == "mcp-silverbullet"

                    tools = await session.list_tools()
                    tool_names = sorted(t.name for t in tools.tools)
                    assert tool_names == [
                        "append_to_page",
                        "check_task",
                        "create_page",
                        "delete_attachment",
                        "delete_page",
                        "diff_pages",
                        "eval_lua",
                        "list_pages",
                        "list_tasks",
                        "move_attachment",
                        "move_page",
                        "page_exists",
                        "patch_page_lines",
                        "patch_page_replace",
                        "prepend_to_page",
                        "read_attachment",
                        "read_page",
                        "search_index",
                        "server_info",
                        "write_attachment",
                        "write_page",
                    ]

                    call_result = await session.call_tool(
                        "read_page", {"name": "index.md"}
                    )
                    assert call_result.is_error is False
                    assert _strip_paging(_payload(call_result)) == {
                        "body": "# hello over the wire",
                        "etag": None,
                        "size_bytes": None,
                        "last_modified_ms": None,
                    }


@pytest.fixture
def jwks_server_url(monkeypatch):
    import base64

    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(
        public_exponent=65537, key_size=2048
    )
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
    numbers = (
        serialization.load_pem_public_key(public_pem.encode())
        .public_numbers()
    )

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

    def fake_fetch_data(self) -> dict:
        return {"keys": [jwk]}

    monkeypatch.setattr(
        "jwt.PyJWKClient.fetch_data", fake_fetch_data, raising=True
    )
    return "https://test.local/.well-known/jwks.json", private_pem


def _build_jwt_app(jwks_url: str) -> MCPServer:
    from mcp_silverbullet.verifier import JWTVerifier

    sb = SBClient.__new__(SBClient)
    sb._client = httpx.AsyncClient(
        base_url="http://sb.test",
        headers={"Authorization": "Bearer unused"},
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, text="placeholder")
        ),
    )
    mcp = build_mcp(
        sb,
        verifier=JWTVerifier(
            issuer="https://acme.cloudflareaccess.com",
            audience="00000000000000000000000000000000",
            jwks_url=jwks_url,
        ),
        resource_url=RESOURCE_URL,
    )
    return mcp.streamable_http_app(host=APP_HOST)


@pytest.mark.asyncio
async def test_jwt_mode_accepts_valid_jwt_and_rejects_expired(
    jwks_server_url,
) -> None:
    import time

    import jwt as pyjwt

    jwks_url, private_pem = jwks_server_url
    app = _build_jwt_app(jwks_url)
    async with app.router.lifespan_context(app):
        now = int(time.time())
        valid_token = pyjwt.encode(
            {
                "iss": "https://acme.cloudflareaccess.com",
                "aud": "00000000000000000000000000000000",
                "sub": "user-uuid-1234",
                "iat": now,
                "exp": now + 300,
            },
            private_pem,
            algorithm="RS256",
            headers={"kid": "test-key-1"},
        )
        http_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge.test",
            headers={"Authorization": f"Bearer {valid_token}"},
        )
        async with http_client:
            async with streamable_http_client(
                url=f"{RESOURCE_URL}",
                http_client=http_client,
            ) as (read, write):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    assert init.server_info.name == "mcp-silverbullet"
                    tools = await session.list_tools()
                    assert len(tools.tools) == 21

            expired_token = pyjwt.encode(
                {
                    "iss": "https://acme.cloudflareaccess.com",
                    "aud": "00000000000000000000000000000000",
                    "sub": "user-uuid-1234",
                    "iat": now - 600,
                    "exp": now - 60,
                },
                private_pem,
                algorithm="RS256",
                headers={"kid": "test-key-1"},
            )
            response = await http_client.post(
                "/mcp",
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {expired_token}",
                },
                content=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
            )
            assert response.status_code == 401
            www_auth = response.headers.get("WWW-Authenticate", "")
            assert 'error="invalid_token"' in www_auth

