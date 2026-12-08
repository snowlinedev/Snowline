"""The reverse-proxy half: forward Streamable-HTTP MCP to the upstream gateway.

This ASGI app is mounted BEHIND the bearer gate (see app.py), so it only ever
runs for a request that already carried a valid access token — nothing
unauthenticated reaches the tailnet. It is a transparent HTTP proxy to the
CURRENT upstream — `REMOTE_FRONT_UPSTREAM` (the primary), or the optional
`REMOTE_FRONT_STANDBY_UPSTREAM` while the failover prober has the primary marked
down (failover.py) — preserving MCP's streaming semantics:

  - POST (JSON-RPC request) → upstream POST; the upstream's response — a JSON
    body OR a ``text/event-stream`` SSE response — is streamed back verbatim.
  - GET (open the server→client SSE channel) → upstream GET, streamed back.
  - DELETE (session teardown) → forwarded.
  - The MCP session headers (`Mcp-Session-Id`, `MCP-Protocol-Version`) and
    `Last-Event-ID` are passed through in BOTH directions, so session affinity
    and SSE resumability survive the hop.

Upstream unreachable (primary down / tailnet severed) → a clean 502, never a
hang: the CONNECT is bounded (config) while the READ is unbounded (an SSE stream
is meant to stay open). This module imports neither fly nor tailscale — the
upstream is just a URL.

The upstream is read ONCE at request start: a request in flight when the
prober flips finishes against its original upstream. A failed request is a 502
and is NEVER retried against the other upstream (no double writes; the
caller's own retry lands wherever the router points by then). The role
(`primary`/`standby`, never the URL) is on the per-request `caller` log line
and in the `X-Snowline-Upstream` response header.
"""

from __future__ import annotations

import json
import logging

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse, StreamingResponse
from starlette.types import Receive, Scope, Send

from snowline_remote_front.failover import UpstreamRouter

log = logging.getLogger("snowline_remote_front.proxy")

# Hop-by-hop headers (RFC 7230 §6.1) plus ones the proxy must own itself. We do
# NOT forward the client's Authorization: the upstream gateway trusts the tailnet
# by network position (its CIDR gate), not our bearer — and our access token is
# meaningless to it. `host`/`content-length` are recomputed by httpx;
# `accept-encoding` is dropped so the upstream returns identity bytes we can
# stream through without re-encoding. Incoming `x-forwarded-*` / `x-real-ip`
# (fly's edge stamps these with the caller's public IP) are dropped too — the
# upstream gateway's trust gate reasons about PEER IPs, and a forwarded-for
# header on the tailnet hop is at best noise, at worst a spoofing channel.
_STRIP_REQUEST_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "authorization",
        "accept-encoding",
        "connection",
        "keep-alive",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "x-real-ip",
    }
)
_STRIP_REQUEST_PREFIXES = ("x-forwarded-",)

# Bound the buffered request body (a JSON-RPC message; 10 MiB is far beyond any
# legitimate MCP payload) so an authenticated-but-hostile client can't balloon
# the front's memory. Exceeding it is a 413. Module-level so tests can
# monkeypatch it down.
MAX_REQUEST_BODY = 10 * 1024 * 1024

# Response header naming the upstream ROLE (primary/standby) that served the
# request — never the URL.
UPSTREAM_HEADER = "x-snowline-upstream"

# On the way back, `content-type` is carried via StreamingResponse's media_type,
# and the framing headers are recomputed by the ASGI server — so we drop them to
# avoid duplicate/contradictory values. Everything else (notably `mcp-session-id`
# and `mcp-protocol-version`) passes through. Our own `x-snowline-upstream` is
# dropped from the upstream's headers and set by the front.
_STRIP_RESPONSE_HEADERS = frozenset(
    {
        UPSTREAM_HEADER,
        "content-type",
        "content-length",
        "content-encoding",
        "connection",
        "keep-alive",
        "transfer-encoding",
    }
)


def _forward_request_headers(headers) -> list[tuple[str, str]]:
    return [
        (k, v)
        for k, v in headers.items()
        if k.lower() not in _STRIP_REQUEST_HEADERS
        and not k.lower().startswith(_STRIP_REQUEST_PREFIXES)
    ]


def _forward_response_headers(headers: httpx.Headers) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in _STRIP_RESPONSE_HEADERS}


def _clip(value: object, limit: int = 120) -> str:
    """A caller-supplied string made safe for one log line: repr'd (no raw
    newlines/control characters) and clamped."""
    text = str(value)
    return repr(text if len(text) <= limit else text[: limit - 1] + "…")


def _describe_caller(scope: Scope, headers, body: bytes | None) -> str:
    """One log line saying WHO is calling: the OAuth client the token was
    issued to, the User-Agent, and — from the JSON-RPC body — the method, the
    tool name on `tools/call`, and the self-reported `clientInfo` on
    `initialize`. Names only: never arguments, results or tokens. Everything
    here except the OAuth client id is SELF-REPORTED by the caller — good for
    telling products apart, not a security control."""
    user = scope.get("user")
    token = getattr(user, "access_token", None)
    parts = [
        f"client_id={_clip(getattr(token, 'client_id', None))}",
        f"ua={_clip(headers.get('user-agent', ''))}",
    ]
    if body:
        try:
            msg = json.loads(body)
        except ValueError:
            msg = None
        if isinstance(msg, dict):
            method = msg.get("method")
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            if method is not None:
                parts.append(f"rpc={_clip(method, 60)}")
            if method == "tools/call":
                parts.append(f"tool={_clip(params.get('name'), 80)}")
            if method == "initialize":
                info = params.get("clientInfo")
                if isinstance(info, dict):
                    parts.append(
                        f"client={_clip(info.get('name'), 80)}"
                        f"/{_clip(info.get('version'), 40)}"
                    )
        elif isinstance(msg, list):
            parts.append(f"rpc=batch[{len(msg)}]")
    return " ".join(parts)


class UpstreamProxy:
    """ASGI app that proxies one request to the router's current upstream.

    The httpx client is looked up from the ASGI app state at request time (set in
    the app lifespan), so a single pooled client — with the right connect/read
    timeouts — is shared across requests and torn down on shutdown."""

    def __init__(self, router: UpstreamRouter) -> None:
        self._router = router

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        # The upstream is fixed HERE, at request start: a flip while this
        # request is in flight does not move it.
        role, upstream_url = self._router.current()
        request = Request(scope, receive)
        method = scope["method"]
        client: httpx.AsyncClient = scope["app"].state.upstream_client

        body: bytes | None = None
        if method in ("POST", "PUT", "PATCH"):
            # Buffer with a hard cap (413 on exceed) — see MAX_REQUEST_BODY.
            chunks: list[bytes] = []
            total = 0
            async for chunk in request.stream():
                total += len(chunk)
                if total > MAX_REQUEST_BODY:
                    response = JSONResponse(
                        {
                            "error": "payload_too_large",
                            "error_description": "request body exceeds the proxy limit",
                        },
                        status_code=413,
                    )
                    await response(scope, receive, send)
                    return
                chunks.append(chunk)
            body = b"".join(chunks)

        log.info(
            "caller %s %s upstream=%s",
            method,
            _describe_caller(scope, request.headers, body),
            role,
        )

        upstream_request = client.build_request(
            method,
            upstream_url,
            headers=_forward_request_headers(request.headers),
            content=body,
        )

        try:
            upstream_response = await client.send(upstream_request, stream=True)
        except httpx.RequestError as exc:
            # Primary down / tailnet path down: a clean upstream error, not a
            # hang (issue #120 acceptance). Detail goes to the LOG only — the
            # exception text carries the tailnet hostname, which must not leak
            # into a public-facing response body. NO retry against the other
            # upstream: a request that may have reached the first is never
            # sent twice.
            log.warning(
                "remote-front: upstream %s (%s) unreachable: %s", role, upstream_url, exc
            )
            response = JSONResponse(
                {
                    "error": "upstream_unavailable",
                    "error_description": "upstream gateway unreachable",
                },
                status_code=502,
                headers={UPSTREAM_HEADER: role},
            )
            await response(scope, receive, send)
            return

        async def body_stream():
            try:
                async for chunk in upstream_response.aiter_raw():
                    yield chunk
            finally:
                await upstream_response.aclose()

        headers = _forward_response_headers(upstream_response.headers)
        headers[UPSTREAM_HEADER] = role
        response = StreamingResponse(
            body_stream(),
            status_code=upstream_response.status_code,
            headers=headers,
            media_type=upstream_response.headers.get("content-type"),
        )
        await response(scope, receive, send)


def build_upstream_client(*, connect_timeout: float) -> httpx.AsyncClient:
    """The shared upstream HTTP client. CONNECT is bounded so a dead upstream
    fails fast (clean 502); READ is unbounded so a long-lived SSE stream is never
    cut off mid-flight."""
    timeout = httpx.Timeout(connect=connect_timeout, read=None, write=30.0, pool=5.0)
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False)
