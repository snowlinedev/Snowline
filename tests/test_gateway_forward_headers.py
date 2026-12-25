"""The Musher run header reaches the plugin tool THROUGH the gateway
(Snowline#386).

Real streamable HTTP on both hops, in-process: an MCP `ClientSession` talks
to the platform app's `/mcp` (httpx `ASGITransport`), the gateway routes the
call with the PRODUCTION `StreamableHttpConnector` (its `transport` seam
pointed at an in-process FastMCP plugin app), and the plugin tool reads the
header from the MCP request context with `snowline_plugin_sdk.write_source`.
"""

from __future__ import annotations

import json

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from snowline_platform.app import create_app
from snowline_platform.gateway import StreamableHttpConnector, forwarded_headers
from snowline_platform.gateway_app import gateway_lifespan
from snowline_platform.manifest import PluginManifest
from snowline_platform.registry import PluginRegistry
from snowline_platform.trust import Principal, TrustResolver
from snowline_plugin_sdk.write_source import (
    MUSHER_RUN_HEADER,
    request_header,
    write_source,
)


class _AlwaysTrust:
    def resolve(self, peer_ip, headers):
        return Principal(id="test-owner", source="test")


def _probe_plugin() -> FastMCP:
    mcp = FastMCP(
        "probe",
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=False
        ),
    )

    @mcp.tool()
    async def whoami() -> dict:
        kind, run_id = write_source()
        return {
            "kind": kind,
            "run_id": run_id,
            "raw": request_header(MUSHER_RUN_HEADER),
            "other": request_header("x-not-forwarded"),
        }

    def _sync() -> dict:
        kind, run_id = write_source()
        return {"kind": kind, "run_id": run_id}

    @mcp.tool()
    async def whoami_in_thread() -> dict:
        # The plugins run DB work in a worker thread; the request context
        # must be visible there too (anyio copies the context).
        return await anyio.to_thread.run_sync(_sync)

    return mcp


async def _call_through_gateway(
    headers: dict, tool: str, surface: str = "main"
) -> dict:
    plugin = _probe_plugin()
    plugin_app = plugin.streamable_http_app()
    connector = StreamableHttpConnector(
        transport=httpx.ASGITransport(app=plugin_app)
    )
    reg = PluginRegistry()
    reg.upsert(
        PluginManifest(name="probe", base_url="http://probe", surfaces={"/mcp": surface})
    )
    app = create_app(
        resolver=TrustResolver([_AlwaysTrust()]),
        registry=reg,
        migrate_on_startup=False,
        connector=connector,
    )
    async with plugin.session_manager.run():
        async with gateway_lifespan(app.state.gateway_mounts):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://platform",
                timeout=httpx.Timeout(30.0),
                follow_redirects=True,
                headers=headers,
            ) as http_client:
                route = "/mcp" if surface == "main" else f"/{surface}/mcp"
                async with streamable_http_client(
                    f"http://platform{route}", http_client=http_client
                ) as (read, write, _sid):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        res = await session.call_tool(f"probe__{tool}", {})
    assert res.isError is not True, res.content[0].text
    return json.loads(res.content[0].text)


def test_musher_header_reaches_plugin_tool_through_gateway():
    out = anyio.run(
        _call_through_gateway,
        {MUSHER_RUN_HEADER: "run-42", "X-Not-Forwarded": "nope"},
        "whoami",
    )
    assert out == {
        "kind": "musher",
        "run_id": "run-42",
        "raw": "run-42",
        # Only the named header is passed through.
        "other": None,
    }


def test_header_visible_in_worker_thread():
    out = anyio.run(
        _call_through_gateway, {MUSHER_RUN_HEADER: "r:7"}, "whoami_in_thread"
    )
    assert out == {"kind": "musher", "run_id": "r:7"}


def test_no_header_is_typed():
    out = anyio.run(_call_through_gateway, {}, "whoami")
    assert out["kind"] == "typed" and out["run_id"] is None and out["raw"] is None


@pytest.mark.parametrize(
    "value", ["bad value!", "x" * 101, b"caf\xe9", b"run-\xff\xfe"]
)
def test_invalid_header_is_dropped_and_the_call_succeeds_typed(value):
    """An invalid value (spaces, over-long, non-ASCII) is dropped at the
    gateway: the call succeeds, nothing reaches the plugin, the write is
    typed. A non-ASCII value used to fail the whole call (it cannot be put
    on the upstream request)."""
    out = anyio.run(_call_through_gateway, {MUSHER_RUN_HEADER: value}, "whoami")
    assert out == {"kind": "typed", "run_id": None, "raw": None, "other": None}


def test_header_is_not_forwarded_on_a_non_main_surface():
    """Only `main` passes the header: a public client on another surface
    (e.g. `remote`) cannot claim a Musher run through a projected tool."""
    out = anyio.run(
        _call_through_gateway, {MUSHER_RUN_HEADER: "run-42"}, "whoami", "shadow"
    )
    assert out == {"kind": "typed", "run_id": None, "raw": None, "other": None}


def test_forwarded_headers_empty_outside_a_call():
    assert forwarded_headers() == {}
