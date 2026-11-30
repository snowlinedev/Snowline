"""The plugin's MCP surface served over the REAL streamable-HTTP transport — a
true `ClientSession` connecting to the MOUNTED app at `/mcp` exactly as the
platform gateway does (driven in-process via httpx ASGITransport, but the full
transport stack runs).

This pins the served endpoint to the manifest path (`/mcp`, NOT `/mcp/mcp`) — the
#28 lesson governance encountered: `streamable_http_app()` already serves at its
own internal `/mcp`, so the surface must be mounted at the PREFIX (`/`).

No database needed: `list_tools` touches no store, migration + registration are
off — so the lifespan only starts the surface's session manager.
"""

from __future__ import annotations

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from snowline_memory.app import create_app


def _app():
    # No store in these transport tests — the replication delivery loop (which
    # would open a session each tick) stays off alongside migrate/register.
    return create_app(
        migrate_on_startup=False,
        register_on_startup=False,
        replicate_on_startup=False,
    )


def _http(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://mem",
        timeout=httpx.Timeout(30.0),
        follow_redirects=True,
    )


async def _list_tools(app, route: str) -> list[str]:
    async with app.router.lifespan_context(app):
        async with _http(app) as http:
            async with streamable_http_client(
                f"http://mem{route}", http_client=http
            ) as (read, write, _sid):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return sorted(t.name for t in (await session.list_tools()).tools)


def test_main_surface_served_at_mcp():
    """A real client reaches the memory surface at exactly `/mcp` (the manifest
    path) and sees the five memory tools plus the three owner-review tools."""
    names = anyio.run(_list_tools, _app(), "/mcp")
    assert set(names) == {
        "remember",
        "recall",
        "memory_digest",
        "list_memories",
        "forget",
        "list_unconfirmed_remote_memories",
        "confirm_remote_memory",
        "reject_remote_memory",
    }


REVIEW_TOOLS = (
    "list_unconfirmed_remote_memories",
    "confirm_remote_memory",
    "reject_remote_memory",
)


def test_remote_surface_served_at_remote_mcp_without_forget():
    """The `remote` surface (what the public remote front reaches) is at exactly
    `/remote/mcp`: the reads plus `remember`, and NOT `forget`. Pinned as an
    exact set so a new `main` tool never reaches the public door by accident."""
    names = anyio.run(_list_tools, _app(), "/remote/mcp")
    assert names == ["list_memories", "memory_digest", "recall", "remember"]
    main = anyio.run(_list_tools, _app(), "/mcp")
    # The owner-review tools are main-only: the public door must never be able
    # to confirm (or reject) its own writes.
    for review_tool in REVIEW_TOOLS:
        assert review_tool in main
        assert review_tool not in names
    assert "forget" in main


def test_remote_surface_fails_loud_on_an_unknown_allowlisted_tool(monkeypatch):
    """A renamed/removed tool left in `REMOTE_TOOLS` must not silently shrink
    the surface."""
    import pytest

    from snowline_memory import mcp_surface

    monkeypatch.setattr(
        mcp_surface, "REMOTE_TOOLS", mcp_surface.REMOTE_TOOLS | {"no_such_tool"}
    )
    with pytest.raises(RuntimeError, match="no_such_tool"):
        mcp_surface.build_remote_surface()


def test_no_double_path_mount():
    """Regression: mounting `streamable_http_app()` at `/mcp` would serve the
    endpoint at `/mcp/mcp`. With the surface mounted at the prefix (`/`) the
    doubled path must 404, proving the real endpoint is `/mcp` (#28 lesson)."""
    app = _app()

    async def go() -> int:
        async with app.router.lifespan_context(app):
            async with _http(app) as http:
                return (await http.get("http://mem/mcp/mcp")).status_code

    assert anyio.run(go) == 404


def test_health_endpoint():
    """`/health` wins over the `/` mount and reports the plugin name."""
    app = _app()

    async def go() -> dict:
        async with app.router.lifespan_context(app):
            async with _http(app) as http:
                return (await http.get("http://mem/health")).json()

    body = anyio.run(go)
    assert body["status"] == "ok"
    assert body["plugin"] == "memory"
    # The SDK delivery-health block rides along (issue #241).
    assert body["replication"]["status"] == "ok"
    assert set(body["replication"]["outbox"]) >= {
        "pending", "oldest_pending_age_s", "peers", "tick"
    }
