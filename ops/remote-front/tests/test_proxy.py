"""The reverse-proxy half: the spec-correct 401s that trigger Claude.ai's OAuth
walk, the authenticated round-trip (session headers passed through both ways,
bearer stripped from the upstream hop), SSE streaming across the hop, and a clean
502 when the upstream is unreachable — never a hang."""

from __future__ import annotations

import anyio
import httpx

from ._helpers import (
    build_config,
    build_front,
    front_client,
    full_grant,
)


async def _unauth_post(app):
    async with front_client(app) as client:
        return await client.post("/mcp", json={"jsonrpc": "2.0", "method": "ping", "id": 1})


def test_unauthenticated_request_is_401_with_www_authenticate():
    app = build_front()
    resp = anyio.run(_unauth_post, app)
    assert resp.status_code == 401
    www = resp.headers["www-authenticate"]
    assert www.startswith("Bearer ")
    # RFC 9728: the 401 carries the protected-resource metadata pointer that
    # kicks off Claude.ai's discovery.
    assert "resource_metadata=" in www
    assert "oauth-protected-resource/mcp" in www


async def _bad_token(app):
    async with front_client(app) as client:
        return await client.post(
            "/mcp",
            headers={"Authorization": "Bearer not-a-real-token"},
            json={"jsonrpc": "2.0", "method": "ping", "id": 1},
        )


def test_garbage_bearer_token_is_401():
    app = build_front()
    resp = anyio.run(_bad_token, app)
    assert resp.status_code == 401
    assert "www-authenticate" in resp.headers


async def _expired_token(app):
    # Mint an already-expired access token with the app's own codec.
    token, _exp = app.state.provider._codec.mint(
        client_id="c", subject="owner", scopes=[], ttl=-10
    )
    async with front_client(app) as client:
        return await client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "method": "ping", "id": 1},
        )


def test_expired_access_token_is_401():
    app = build_front()
    resp = anyio.run(_expired_token, app)
    assert resp.status_code == 401


async def _authed_post(app):
    async with front_client(app) as client:
        grant = await full_grant(client)
        access = grant["tokens"]["access_token"]
        return await client.post(
            "/mcp",
            headers={
                "Authorization": f"Bearer {access}",
                "Mcp-Session-Id": "client-session-abc",
                "MCP-Protocol-Version": "2025-06-18",
                # Edge/forwarding headers a public proxy front sees — these must
                # NOT reach the tailnet hop.
                "X-Forwarded-For": "203.0.113.7",
                "X-Forwarded-Proto": "https",
                "X-Real-IP": "203.0.113.7",
            },
            json={"jsonrpc": "2.0", "method": "tools/list", "id": 1},
        )


def test_authenticated_round_trip_passes_session_headers_and_strips_bearer():
    app = build_front()
    resp = anyio.run(_authed_post, app)
    assert resp.status_code == 200
    body = resp.json()
    received = body["received_headers"]
    # MCP session headers reached the upstream...
    assert received["mcp-session-id"] == "client-session-abc"
    assert received["mcp-protocol-version"] == "2025-06-18"
    # ...but our bearer did NOT (the upstream trusts the tailnet by position)...
    assert "authorization" not in received
    # ...and neither did the edge's forwarding headers.
    assert "x-forwarded-for" not in received
    assert "x-forwarded-proto" not in received
    assert "x-real-ip" not in received
    # The request body was forwarded intact.
    assert '"tools/list"' in body["received_body"]
    # And the upstream's session header came back through the front.
    assert resp.headers["mcp-session-id"] == "upstream-session-xyz"


async def _authed_sse(app):
    async with front_client(app) as client:
        grant = await full_grant(client)
        access = grant["tokens"]["access_token"]
        return await client.get(
            "/mcp",
            headers={
                "Authorization": f"Bearer {access}",
                "Accept": "text/event-stream",
            },
        )


def test_sse_streaming_survives_the_hop():
    app = build_front()
    resp = anyio.run(_authed_sse, app)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    assert resp.headers["mcp-session-id"] == "upstream-session-sse"
    text = resp.text
    assert "data: chunk-0" in text
    assert "data: chunk-1" in text
    assert "data: chunk-2" in text


def _raising_client() -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("tailnet path down", request=request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def _upstream_down(app):
    async with front_client(app) as client:
        grant = await full_grant(client)
        access = grant["tokens"]["access_token"]
        return await client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {access}"},
            json={"jsonrpc": "2.0", "method": "ping", "id": 1},
        )


def test_upstream_unreachable_returns_clean_502_not_a_hang():
    app = build_front(upstream_client=_raising_client())
    resp = anyio.run(_upstream_down, app)
    assert resp.status_code == 502
    assert resp.json()["error"] == "upstream_unavailable"
    # The body is GENERIC: neither the upstream (tailnet) host nor the raw
    # exception text may leak into a public-facing response.
    assert "upstream.test" not in resp.text
    assert "tailnet path down" not in resp.text


async def _oversize_post(app):
    async with front_client(app) as client:
        grant = await full_grant(client)
        access = grant["tokens"]["access_token"]
        return await client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {access}"},
            content=b"x" * 4096,
        )


def test_oversize_request_body_is_413(monkeypatch):
    import snowline_remote_front.proxy as proxy_module

    monkeypatch.setattr(proxy_module, "MAX_REQUEST_BODY", 1024)
    app = build_front()
    resp = anyio.run(_oversize_post, app)
    assert resp.status_code == 413
    assert resp.json()["error"] == "payload_too_large"


async def _foreign_resource_post(app, token):
    async with front_client(app) as client:
        return await client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "method": "ping", "id": 1},
        )


def test_token_minted_for_another_resource_is_401():
    # RFC 8707 audience binding: a token signed with the SAME key but stamped
    # for a DIFFERENT resource (e.g. another deployment sharing a signing key)
    # must not authenticate here. Same for a token with no `res` at all.
    from ._helpers import SIGNING_KEY
    from snowline_remote_front.tokens import AccessTokenCodec

    app = build_front()
    minting_codec = AccessTokenCodec(SIGNING_KEY)  # mint-only, no res check
    foreign, _ = minting_codec.mint(
        client_id="c",
        subject="owner",
        scopes=[],
        ttl=900,
        resource="http://other.example/mcp",
    )
    resless, _ = minting_codec.mint(
        client_id="c", subject="owner", scopes=[], ttl=900
    )
    resp_foreign = anyio.run(_foreign_resource_post, app, foreign)
    resp_resless = anyio.run(_foreign_resource_post, app, resless)
    assert resp_foreign.status_code == 401
    assert resp_resless.status_code == 401


async def _post_with_raw_bearer(app, token: str):
    # The header goes out as raw BYTES: an HTTP client is free to put non-ASCII
    # octets in a header value, and the ASGI server hands them to us as a
    # latin-1-decoded (so non-ASCII) str.
    async with front_client(app) as client:
        return await client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}".encode()},
            json={"jsonrpc": "2.0", "method": "ping", "id": 1},
        )


def test_non_ascii_bearer_token_is_401_not_500():
    # The codec verifies an UNTRUSTED string, so signing/comparing it must run
    # over bytes: `.encode("ascii")` would raise UnicodeEncodeError and
    # `compare_digest` TypeError on a non-ASCII str, surfacing an auth failure
    # as a 500 instead of the spec 401.
    app = build_front()
    for token in ("pä.yload", "payload.signé", "nödots"):
        resp = anyio.run(_post_with_raw_bearer, app, token)
        assert resp.status_code == 401, token


def test_codec_verify_rejects_non_ascii_and_non_object_payloads():
    from ._helpers import SIGNING_KEY
    from snowline_remote_front.tokens import AccessTokenCodec, _b64u_encode

    codec = AccessTokenCodec(SIGNING_KEY)
    for token in ("pä.yload", "payload.signé", "nödots", ""):
        assert codec.verify(token) is None
    # A validly-signed payload that isn't a claims object must not blow up the
    # claim reads either.
    payload_b64 = _b64u_encode(b"[1, 2, 3]")
    assert codec.verify(f"{payload_b64}.{codec._sign(payload_b64)}") is None


def test_caller_is_logged_by_name_without_arguments(caplog):
    """One `caller` line per proxied request: OAuth client id, User-Agent, the
    JSON-RPC method, the tool name on tools/call and clientInfo on initialize —
    and never the arguments."""

    async def run():
        app = build_front()
        async with front_client(app) as client:
            grant = await full_grant(client)
            headers = {
                "Authorization": f"Bearer {grant['tokens']['access_token']}",
                "User-Agent": "Some-Client/1.0\nforged line",
            }
            await client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"clientInfo": {"name": "claude-ai", "version": "0.1.0"}},
            })
            await client.post("/mcp", headers=headers, json={
                "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                "params": {"name": "pm__briefing", "arguments": {"secret": "s3cr3t-arg"}},
            })
            await client.post("/mcp", headers=headers, content=b"not json")
            return grant["registration"]["client_id"]

    with caplog.at_level("INFO", logger="snowline_remote_front.proxy"):
        client_id = anyio.run(run)
    lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("caller ")]
    assert len(lines) == 3
    assert all(f"client_id='{client_id}'" in line for line in lines)
    assert "rpc='initialize'" in lines[0] and "client='claude-ai'/'0.1.0'" in lines[0]
    assert "rpc='tools/call'" in lines[1] and "tool='pm__briefing'" in lines[1]
    assert "rpc=" not in lines[2]
    joined = "\n".join(lines)
    assert "s3cr3t-arg" not in joined
    # A newline in a caller-supplied value cannot start a new log line.
    assert all("\n" not in line for line in lines)
