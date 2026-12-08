"""Surface doors — an extra listener that serves ONE gateway surface only.

The platform's main listener serves every surface plus the dashboard and the
admin routes, and the trust gate admits the whole tailnet. That is right for
the owner's machines and wrong for a tailnet node that should only ever see a
curated surface — the public remote front (ops/remote-front): its Tailscale
grant can name a single port, but if that port is the main one, a compromised
front reaches `main` just by asking for `/mcp`.

A door is a second listener, in this same process, wrapped so that the ONLY
thing it answers is its surface's MCP route (`/<surface>/mcp`, with or without
the trailing slash). Everything else is a 404 before the app is touched. Point
the node's Tailscale grant at the door's port instead of the main one.

Config: ``SNOWLINE_SURFACE_DOORS="remote=100.81.176.75:8851"`` —
``;``-separated ``<surface>=<host>:<port>`` entries. The surface must be
mounted (`SNOWLINE_SURFACES`) and cannot be the root surface.

A door that cannot bind (port taken, address not up yet) is logged as an ERROR
and skipped: the main listener keeps serving, and the front fails closed (its
upstream is unreachable) until the next restart.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
from contextlib import asynccontextmanager
from dataclasses import dataclass

import uvicorn
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from snowline_platform.config import ConfigError

log = logging.getLogger("snowline_platform.surface_doors")


@dataclass(frozen=True)
class Door:
    surface: str
    host: str
    port: int


def parse_surface_doors(
    raw: str, mounted_surfaces: tuple[str, ...], root_surface: str
) -> tuple[Door, ...]:
    """Parse `SNOWLINE_SURFACE_DOORS`. Blank → no doors. Any malformed entry,
    unmounted surface, the root surface, or a repeated surface/port is a
    `ConfigError` (boot fails loud — a typo must not leave the front pointed
    at a door that silently is not there)."""
    doors: list[Door] = []
    for entry in (e.strip() for e in raw.split(";")):
        if not entry:
            continue
        surface, sep, addr = (p.strip() for p in entry.partition("="))
        host, colon, port_text = addr.rpartition(":")
        if not sep or not surface or not colon or not host or not port_text.isdigit():
            raise ConfigError(
                f"SNOWLINE_SURFACE_DOORS entry {entry!r} must be "
                "<surface>=<host>:<port>"
            )
        port = int(port_text)
        if not 1 <= port <= 65535:
            raise ConfigError(f"SNOWLINE_SURFACE_DOORS entry {entry!r}: bad port")
        if surface == root_surface:
            raise ConfigError(
                f"SNOWLINE_SURFACE_DOORS: {surface!r} is the root surface; a "
                "door is for a constrained surface"
            )
        if surface not in mounted_surfaces:
            raise ConfigError(
                f"SNOWLINE_SURFACE_DOORS names surface {surface!r}, which is "
                f"not in the mounted set {mounted_surfaces!r}"
            )
        if any(d.surface == surface or (d.host, d.port) == (host, port) for d in doors):
            raise ConfigError(
                f"SNOWLINE_SURFACE_DOORS entry {entry!r} repeats a surface or "
                "an address"
            )
        doors.append(Door(surface, host.strip("[]"), port))
    return tuple(doors)


# The door's own liveness path (see `SurfaceDoor`).
DOOR_HEALTH_PATH = "/health"


class SurfaceDoor:
    """ASGI wrapper: pass through ONLY the surface's MCP route; 404 the rest.

    One exception, answered by the door ITSELF and never forwarded: `GET` or
    `HEAD` on `/health` returns `200 {"status": "ok"}`. It says only that this
    process is serving the door, with no plugin, version or surface detail, so
    a front that can reach nothing but this port has something to probe when
    it decides whether to fail over to a standby (Snowline#360).

    The match is on the exact route (`/<surface>/mcp` or with a trailing
    slash), compared against the decoded path the app itself routes on, so
    there is no prefix or traversal play: `/remote/mcp/../../mcp` is simply a
    different path and gets the 404."""

    def __init__(self, app: ASGIApp, surface: str) -> None:
        self.app = app
        route = f"/{surface}/mcp"
        self._allowed = frozenset({route, route + "/"})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope.get("path") in self._allowed:
            await self.app(scope, receive, send)
            return
        if (
            scope["type"] == "http"
            and scope.get("path") == DOOR_HEALTH_PATH
            and scope.get("method") in ("GET", "HEAD")
        ):
            response = JSONResponse({"status": "ok"})
            await response(scope, receive, send)
            return
        if scope["type"] == "http":
            response = JSONResponse({"error": "not_found"}, status_code=404)
            await response(scope, receive, send)
            return
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
        # lifespan and anything else: not ours (the door runs lifespan="off").


class _DoorServer(uvicorn.Server):
    """A uvicorn server that leaves the process's signal handlers alone — the
    main listener owns them; the door is stopped by the app lifespan."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def _bind(door: Door) -> socket.socket | None:
    try:
        infos = socket.getaddrinfo(door.host, door.port, type=socket.SOCK_STREAM)
        family, _, _, _, sockaddr = infos[0]
        sock = socket.socket(family, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(sockaddr)
        sock.setblocking(False)
        return sock
    except OSError as exc:
        log.error(
            "surface door %s=%s:%d could not bind (%s) — the door is DOWN; "
            "the main listener is unaffected",
            door.surface, door.host, door.port, exc,
        )
        return None


@asynccontextmanager
async def surface_doors_lifespan(app: ASGIApp, doors: tuple[Door, ...]):
    """Run each door for the app's lifespan. Entered INSIDE the gateway
    lifespan, so the surfaces' session managers are already running when a
    door accepts its first request."""
    running: list[tuple[_DoorServer, asyncio.Task]] = []
    for door in doors:
        sock = _bind(door)
        if sock is None:
            continue
        server = _DoorServer(
            uvicorn.Config(
                SurfaceDoor(app, door.surface),
                lifespan="off",
                log_level="info",
                access_log=True,
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        running.append((server, task))
        log.info(
            "surface door open: %s:%d serves only /%s/mcp",
            door.host, door.port, door.surface,
        )
    try:
        yield
    finally:
        for server, _ in running:
            server.should_exit = True
        for _, task in running:
            with contextlib.suppress(Exception, asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=10)
