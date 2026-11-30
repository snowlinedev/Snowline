"""Optional source-IP allowlist for the machine-to-machine endpoints.

The MCP clients this front serves (Claude.ai's connector backend) call from a
small set of published address ranges, so everything they call — the MCP
resource, /token, /register, /revoke — can refuse every other address before
any OAuth or upstream work happens. The browser-facing steps (/authorize,
/login) and the discovery metadata are NOT guarded: the owner's browser reaches
them from wherever the owner is.

The client address is the socket peer unless `client_ip_header` names a header
set by a trusted proxy in front of the app (fly.io: `Fly-Client-IP`, which
fly's proxy sets itself, so a client cannot supply its own). Naming a header
that the proxy does NOT overwrite would let any caller choose its own address
— only set it behind such a proxy.

Fail closed: a missing or unparsable address is refused.
"""

from __future__ import annotations

import ipaddress
import logging

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

log = logging.getLogger("snowline_remote_front.source_ip")

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


class SourceIPAllowlist:
    """Pure ASGI middleware: 403 a guarded path unless the client address is in
    one of `networks`. Every other path passes through untouched."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        networks: tuple[Network, ...],
        guarded_paths: frozenset[str],
        client_ip_header: str | None = None,
    ) -> None:
        self.app = app
        self.networks = networks
        self.guarded_paths = guarded_paths
        self._header = client_ip_header.lower().encode("latin-1") if client_ip_header else None

    def _client_ip(self, scope: Scope) -> str | None:
        if self._header is not None:
            # Header mode never falls back to the socket peer: behind the
            # proxy that is the proxy's own address, not the caller's.
            values = [v for k, v in scope.get("headers", []) if k == self._header]
            if len(values) != 1:
                return None
            return values[0].decode("latin-1").strip()
        client = scope.get("client")
        return client[0] if client else None

    def _allowed(self, raw: str | None) -> bool:
        if not raw:
            return False
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            return False
        # An IPv4 caller arriving as ::ffff:a.b.c.d is that IPv4 address.
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        return any(addr.version == net.version and addr in net for net in self.networks)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] not in self.guarded_paths:
            await self.app(scope, receive, send)
            return
        raw = self._client_ip(scope)
        if self._allowed(raw):
            await self.app(scope, receive, send)
            return
        log.warning(
            "refused %s %s from %r: not in REMOTE_FRONT_ALLOWED_SOURCE_CIDRS",
            scope.get("method"), scope["path"], raw,
        )
        response = JSONResponse(
            {"error": "forbidden", "error_description": "source address not allowed"},
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )
        await response(scope, receive, send)
