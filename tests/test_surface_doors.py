"""Surface doors: an extra listener that answers ONLY one surface's MCP route
(what the public remote front's Tailscale grant points at)."""

from __future__ import annotations

import socket

import anyio
import httpx
import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from snowline_platform.config import ConfigError
from snowline_platform.surface_doors import (
    Door,
    SurfaceDoor,
    parse_surface_doors,
    surface_doors_lifespan,
)

MOUNTED = ("main", "shadow", "remote")


def _inner() -> Starlette:
    async def ok(request):
        return PlainTextResponse(f"inner:{request.url.path}")

    return Starlette(
        routes=[
            Route("/{rest:path}", ok, methods=["GET", "POST", "DELETE"]),
        ]
    )


def test_parse_blank_is_no_doors():
    assert parse_surface_doors("", MOUNTED, "main") == ()
    assert parse_surface_doors(" ; ", MOUNTED, "main") == ()


def test_parse_entries():
    doors = parse_surface_doors(
        "remote=100.81.176.75:8851; shadow = 127.0.0.1:9000", MOUNTED, "main"
    )
    assert doors == (
        Door("remote", "100.81.176.75", 8851),
        Door("shadow", "127.0.0.1", 9000),
    )


@pytest.mark.parametrize(
    "raw",
    [
        "remote",  # no address
        "remote=8851",  # no host
        "remote=host:",  # no port
        "remote=host:abc",
        "remote=host:0",
        "remote=host:70000",
        "main=127.0.0.1:8851",  # the root surface
        "nope=127.0.0.1:8851",  # not mounted
        "remote=127.0.0.1:8851;remote=127.0.0.1:8852",  # repeated surface
        "remote=127.0.0.1:8851;shadow=127.0.0.1:8851",  # repeated address
    ],
)
def test_parse_rejects_bad_config(raw):
    with pytest.raises(ConfigError):
        parse_surface_doors(raw, MOUNTED, "main")


@pytest.mark.parametrize(
    "path,allowed",
    [
        ("/remote/mcp", True),
        ("/remote/mcp/", True),
        ("/mcp", False),
        ("/mcp/", False),
        ("/core/mcp/", False),
        ("/shadow/mcp/", False),
        ("/platform/mcp/", False),
        ("/ui", False),
        ("/health", False),
        ("/plugins", False),
        ("/remote/mcp/extra", False),
        ("/remote/mcp/../../mcp/", False),
        ("/remote/mcp%2f..%2f..%2fmcp", False),
        ("/Remote/mcp/", False),
        ("//remote/mcp/", False),
        ("/", False),
    ],
)
def test_door_passes_only_the_surface_route(path, allowed):
    door = SurfaceDoor(_inner(), "remote")

    async def go():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=door), base_url="http://door"
        ) as client:
            # Send the path verbatim (no client-side normalization).
            request = client.build_request("POST", "http://door/")
            request.url = httpx.URL(f"http://door{path}")
            return await client.send(request)

    resp = anyio.run(go)
    if allowed:
        assert resp.status_code == 200 and resp.text.startswith("inner:/remote/mcp")
    else:
        assert resp.status_code == 404
        assert "inner" not in resp.text


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_door_answers_its_own_health_probe(method):
    """The door answers `/health` itself (never the inner app's `/health`),
    with a status and nothing else."""
    door = SurfaceDoor(_inner(), "remote")

    async def go():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=door), base_url="http://door"
        ) as client:
            return await client.request(method, "/health")

    resp = anyio.run(go)
    assert resp.status_code == 200
    assert "inner" not in resp.text
    if method == "GET":
        assert resp.json() == {"status": "ok"}


@pytest.mark.parametrize("path", ["/health/", "/health/x", "/Health", "/remote/health"])
def test_door_health_is_exact_path_only(path):
    door = SurfaceDoor(_inner(), "remote")

    async def go():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=door), base_url="http://door"
        ) as client:
            return await client.get(path)

    assert anyio.run(go).status_code == 404


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_door_listens_and_restricts_over_a_real_socket():
    port = _free_port()

    async def go():
        async with surface_doors_lifespan(_inner(), (Door("remote", "127.0.0.1", port),)):
            async with httpx.AsyncClient() as client:
                for _ in range(50):
                    try:
                        ok = await client.post(f"http://127.0.0.1:{port}/remote/mcp/")
                        break
                    except httpx.ConnectError:
                        await anyio.sleep(0.05)
                blocked = await client.post(f"http://127.0.0.1:{port}/mcp/")
                return ok.status_code, blocked.status_code

    assert anyio.run(go, backend="asyncio") == (200, 404)
    # The listener is gone after the lifespan exits.
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", port)) != 0


def test_unbindable_door_is_skipped_not_fatal(caplog):
    taken = socket.socket()
    taken.bind(("127.0.0.1", 0))
    taken.listen(1)
    port = taken.getsockname()[1]

    async def go():
        async with surface_doors_lifespan(_inner(), (Door("remote", "127.0.0.1", port),)):
            return "entered"

    try:
        with caplog.at_level("ERROR", logger="snowline_platform.surface_doors"):
            assert anyio.run(go, backend="asyncio") == "entered"
    finally:
        taken.close()
    assert any("could not bind" in r.getMessage() for r in caplog.records)


def test_create_app_rejects_bad_door_config(monkeypatch):
    from snowline_platform.app import create_app

    monkeypatch.setenv("SNOWLINE_SURFACE_DOORS", "nope=127.0.0.1:8851")
    with pytest.raises(ConfigError):
        create_app(migrate_on_startup=False)
