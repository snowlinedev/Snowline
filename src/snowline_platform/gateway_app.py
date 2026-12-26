"""Mount the gateway's aggregated MCP surfaces on the platform app.

For each NAMED platform surface the registry knows about (`main`, `shadow`, …)
the gateway serves ONE streamable-HTTP MCP endpoint that aggregates every
registered plugin-surface mapped to it (gateway.md §2). This module is the glue
between `gateway.build_surface_server` (the per-surface low-level MCP server) and
the FastAPI/Starlette app: it builds a `StreamableHTTPSessionManager` per surface
and mounts it at the surface's platform route, behind the existing trust gate.

Surface → route convention: the ROOT_SURFACE (``main``) is the daily-driver
surface at ``/mcp``; every other named surface ``X`` is mounted at ``/X/mcp``
(so ``shadow`` → matches ``/shadow/mcp``, mirroring how the governance plugin
lays out its own paths). Routes are mounted MOST-SPECIFIC first — by path-segment
depth, then length — so a route that is a path-prefix of another (e.g. ``/a/mcp``
vs ``/a/b/mcp``) can never shadow the deeper one under Starlette's first-match.

Configurable surface set, NOT manifest-derived. The surfaces are mounted at
create_app time, but plugins register LATER (they POST ``/plugins`` on their own
boot, after the platform is up), so at mount time the registry is empty — the
live surface set cannot be derived from registered manifests at startup. And a
``StreamableHTTPSessionManager.run()`` is once-per-instance, so a brand-new
surface can't be added at runtime by re-entering a mount. The set is therefore
read from config (`config.surfaces()` ← ``SNOWLINE_SURFACES``, default
``"main,shadow"``): adding a surface is a config change + a restart, not a code
edit. FUTURE: runtime dynamic-add of a surface (mount + a fresh lifespan-scoped
session manager within the running app) is out of scope here, gated on the
run()-once constraint.

The session managers' `run()` is a required-for-lifespan async context (the
StreamableHTTP manager owns the task group serving sessions); they are entered in
the platform app's lifespan and torn down on shutdown.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial

from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import Receive, Scope, Send

from snowline_platform import config
from snowline_platform.gateway import (
    ROOT_SURFACE,
    StreamableHttpConnector,
    GatewayServer,
    UpstreamConnector,
    build_surface_server,
)
from snowline_platform.registry import PluginRegistry
from snowline_platform.registry_state import StartupGrace

# ROOT_SURFACE — the composed daily-driver surface, served at the bare ``/mcp``
# (every other named surface ``X`` lives at ``/X/mcp``). It is DEFINED in
# `gateway` (the bottom of the import graph — discovery needs it for the
# manifest default and issue-#38 projection) and re-exported here, where
# `surface_route` and `config.surfaces()` (which always keeps it present)
# reference it — one constant, one assumption.
__all__ = [
    "ROOT_SURFACE",
    "surface_route",
    "build_surface_mounts",
    "build_platform_tools_mount",
    "mount_gateway",
    "gateway_lifespan",
]

log = logging.getLogger("snowline_platform.gateway_app")

# Bodies above this are not parsed for `initialize` (a real initialize is tiny).
_MAX_PEEK_BYTES = 1024 * 1024

# DNS-rebinding protection off on the streamable-HTTP transport: the gateway sits
# behind the platform trust gate (reached on the tailnet or loopback, per
# governance decision 35546152), matching the governance plugin's own surfaces.
# Public exposure never widens this CIDR gate to cover it (Snowline#120's
# OAuth-terminating edge front authenticates instead) — so there is no "tighten
# the CIDR set" increment triggered by exposure; only a platform-served public
# path would need a new (bearer-token) TrustProvider alongside this one.
_SECURITY = TransportSecuritySettings(enable_dns_rebinding_protection=False)

# The request-body limit on every gateway-served MCP surface. The MCP library
# refuses bodies over 4 MiB by default (mcp 1.30), but the gateway forwards
# tool calls whose arguments are legitimately larger: PM takes one image of
# 4 MiB (about 5.3 MiB base64'd) on `add_attachment` and 16 MiB of images
# (about 21.3 MiB base64'd) on one `create_work_item`. The gateway must not be
# the smaller pipe, so this is kept equal to PM's `MCP_REQUEST_BODY_LIMIT` by
# hand (nothing enforces it); each plugin still enforces its own argument
# limits (snowline-pm#287).
MCP_REQUEST_BODY_LIMIT = 24 * 1024 * 1024


def surface_route(surface: str) -> str:
    """The platform route a named surface is served at: ROOT_SURFACE → ``/mcp``,
    any other ``X`` → ``/X/mcp``."""
    return "/mcp" if surface == ROOT_SURFACE else f"/{surface}/mcp"


class _ServerMount:
    """One low-level MCP `Server` served over streamable-HTTP at `route`: holds
    the session manager + ASGI handler so the lifespan can enter its `run()` and
    the app can mount its `handle_request`.

    The shared base for an aggregated gateway surface (`_SurfaceMount`) AND the
    platform's OWN tool app (`build_platform_tools_mount`, decision 0503fff0) —
    both serve a low-level `Server` over the same streamable-HTTP machinery, so
    the mount/lifespan wiring is written once here rather than duplicated. The
    platform tool app is served EXACTLY like a composed surface; the only thing
    that makes it "the platform's own upstream" is the registry self-entry that
    the gateway then dials back over loopback."""

    def __init__(self, route: str, server: Server) -> None:
        self.route = route
        # stateless=True: neither the gateway (each list/call re-discovers
        # upstreams + opens a fresh upstream session) nor the platform tool app
        # (each tool opens a fresh `session_scope()`) holds per-session server
        # state, so a stateless transport is the honest model and avoids
        # session-affinity bookkeeping across the proxy.
        self._manager = StreamableHTTPSessionManager(
            app=server,
            stateless=True,
            security_settings=_SECURITY,
            max_request_body_size=MCP_REQUEST_BODY_LIMIT,
        )

    async def asgi(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._manager.handle_request(scope, receive, send)

    def run(self):
        return self._manager.run()


def _has_initialize(body: bytes) -> bool:
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    items = payload if isinstance(payload, list) else [payload]
    return any(
        isinstance(m, dict) and m.get("method") == "initialize" for m in items
    )


class _SurfaceMount(_ServerMount):
    """A `_ServerMount` for one NAMED platform surface: the low-level server is
    the gateway aggregator (`build_surface_server`) for that surface."""

    def __init__(
        self,
        surface: str,
        registry: PluginRegistry,
        connector: UpstreamConnector,
        allowlist: frozenset[str] | None = None,
        grace: StartupGrace | None = None,
    ) -> None:
        self.surface = surface
        server = build_surface_server(
            registry,
            surface,
            connector,
            allowlist,
            # Post-restart grace (issue #240): this surface's list waits only
            # for the previously-registered plugins that would serve IT.
            before_list=(
                partial(grace.wait, surface, allowlist)
                if grace is not None
                else None
            ),
            # A call waits only for ITS plugin, never the whole surface.
            before_call=(
                partial(grace.wait_for_tool, surface, allowlist)
                if grace is not None
                else None
            ),
        )
        super().__init__(surface_route(surface), server)
        assert isinstance(server, GatewayServer)
        self._gateway = server.gateway
        # Post-restart grace for `initialize` (issue #251), same wait as list.
        self._grace_wait = (
            partial(grace.wait, surface, allowlist) if grace is not None else None
        )

    async def _prepare_initialize(self) -> None:
        """Before an `initialize` is served: hold for the startup grace (so a
        session doesn't start with half the instructions), then bring the
        composed instructions up to date (cached per plugin -- only new or
        re-registered plugins are contacted). Never raises."""
        try:
            if self._grace_wait is not None:
                await self._grace_wait()
        except Exception:
            log.exception("gateway: initialize grace wait failed")
        await self._gateway.refresh_instructions()

    async def asgi(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Peek POST bodies for a JSON-RPC `initialize` -- the only place the
        grace + async instructions refresh can run, since the SDK builds
        initialization options synchronously -- then replay the body."""
        if scope["type"] != "http" or scope.get("method") != "POST":
            await super().asgi(scope, receive, send)
            return
        messages: list[dict] = []
        body = b""
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break
            if len(body) <= _MAX_PEEK_BYTES:
                body += message.get("body", b"")
            if not message.get("more_body", False):
                break
        if len(body) <= _MAX_PEEK_BYTES and _has_initialize(body):
            await self._prepare_initialize()

        replay = iter(messages)

        async def _receive():
            try:
                return next(replay)
            except StopIteration:
                return await receive()

        await super().asgi(scope, _receive, send)


def build_surface_mounts(
    registry: PluginRegistry,
    connector: UpstreamConnector | None = None,
    surfaces: tuple[str, ...] | None = None,
    grace: StartupGrace | None = None,
) -> list[_SurfaceMount]:
    """One `_SurfaceMount` per named surface. `surfaces` defaults to the
    configured set (`config.surfaces()` ← ``SNOWLINE_SURFACES``); `connector`
    defaults to the production streamable-HTTP connector; tests inject an
    in-memory one. `grace` (issue #240) is the shared post-restart
    `StartupGrace` each surface's `tools/list` awaits; None = no grace.

    This is where `SNOWLINE_SURFACE_PLUGINS` is parsed + validated ONCE (issue
    #36 review): `config.surface_plugins()` fail-louds on malformed shape, then
    `config.validate_surface_plugins` rejects an allowlist naming a surface not
    in the mounted set (operators list a constrained surface in BOTH envs — the
    left-hand-typo guard). The per-surface allowlists are handed down FROZEN to
    each surface's gateway; `discover_upstreams` never re-reads the env, so a
    bad config is structurally a boot failure, never a mid-run surprise."""
    conn = connector or StreamableHttpConnector()
    names = config.surfaces() if surfaces is None else surfaces
    allowlists = config.surface_plugins()
    config.validate_surface_plugins(allowlists, tuple(names))
    return [
        _SurfaceMount(s, registry, conn, allowlists.get(s), grace) for s in names
    ]


def build_platform_tools_mount() -> _ServerMount:
    """The SERVE half of the platform-as-its-own-upstream (decision 0503fff0): the
    platform's native scope/milestone tool app (`platform_tools.
    build_platform_tools_surface`) as a `_ServerMount` at `/platform/mcp`, using
    the SAME streamable-HTTP machinery as an aggregated surface.

    The COMPOSE half is the registry self-entry (`platform_tools.
    platform_self_manifest`), seeded at app startup: the gateway dials THIS app
    back over the platform's own loopback base_url and aggregates it onto `main`
    like any plugin. Imported lazily to keep `gateway_app` free of a
    `platform_tools` → services import at module load (and to avoid any import
    cycle)."""
    from snowline_platform.platform_tools import (
        PLATFORM_MCP_PATH,
        build_platform_tools_surface,
    )

    # FastMCP wraps a low-level `Server` (`._mcp_server`) — the same server type
    # `build_surface_server` returns — so it drops straight into `_ServerMount`.
    surface = build_platform_tools_surface()
    return _ServerMount(PLATFORM_MCP_PATH, surface._mcp_server)


def build_platform_remote_tools_mount() -> _ServerMount:
    """The platform's curated `remote` tool app (`platform_tools.
    build_platform_remote_surface`, Snowline#346) as a `_ServerMount` at
    `/platform/remote/mcp` — the serve half of the self-entry's `remote`
    mapping, the twin of `build_platform_tools_mount`."""
    from snowline_platform.platform_tools import (
        PLATFORM_REMOTE_MCP_PATH,
        build_platform_remote_surface,
    )

    surface = build_platform_remote_surface()
    return _ServerMount(PLATFORM_REMOTE_MCP_PATH, surface._mcp_server)


def mount_gateway(app, mounts: list[_ServerMount]) -> None:
    """Mount each surface's ASGI handler on the FastAPI/Starlette `app`.

    Routes are added MOST-SPECIFIC first so Starlette's first-match routing
    picks the right surface; ``/mcp`` (the ROOT_SURFACE) is mounted last.
    Specificity is PREFIX specificity — number of path segments desc, then length
    desc — NOT raw `len(route)`: a route that is a path-prefix of another (e.g.
    ``/a/mcp`` is a prefix of ``/a/b/mcp``) must be mounted AFTER it so it can't
    shadow the deeper route, and segment count captures that where length does
    not. Mounting (vs a single route) lets the streamable-HTTP transport own the
    sub-path (GET/POST/DELETE + the session sub-routes it manages)."""
    ordered = sorted(
        mounts,
        key=lambda m: (m.route.count("/"), len(m.route)),
        reverse=True,
    )
    for mount in ordered:
        app.mount(mount.route, mount.asgi)


@asynccontextmanager
async def gateway_lifespan(
    mounts: list[_ServerMount],
) -> AsyncIterator[None]:
    """Enter every surface session manager's `run()` for the app lifespan."""
    async with AsyncExitStack() as stack:
        for mount in mounts:
            await stack.enter_async_context(mount.run())
        yield
