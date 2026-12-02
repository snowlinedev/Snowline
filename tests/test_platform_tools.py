"""The platform's OWN MCP tool surface, served by the platform registering ITSELF
as an upstream (governance decision 0503fff0): the native scope + milestone verbs
(scope-namespace.md §4, milestones.md §5) compose onto `main` through the
ORDINARY gateway aggregation path — no special-casing in the aggregator.

Two layers, mirroring the existing gateway tests:

  - **Composition unit** (`discover_upstreams`, no DB): the seeded `platform`
    self-entry is an ordinary manifest — it composes onto `main`, is ABSENT from
    an isolation surface like `shadow`, and PROJECTS onto an explicitly-
    allowlisted surface via its ROOT_SURFACE mapping exactly like any plugin
    (gateway.md §2a / issue #38).

  - **End-to-end over the REAL streamable-HTTP transport** (mirrors
    test_gateway_app): the platform's tool FastMCP is wired at the connector seam
    (in-memory MCP transport) at the platform's own loopback URL, so the COMPOSED
    gateway surface is exercised without standing up HTTP. `list_tools` shows the
    tools namespaced `platform__*`; a routed `platform__resolve_milestone`
    genuinely round-trips into the (disposable) platform DB — including a MISS
    whose near-miss suggestions survive into the tool error.
"""

from __future__ import annotations

import json

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from snowline_platform import config, milestones, scopes
from snowline_platform.app import create_app
from snowline_platform.db import session_scope
from snowline_platform.gateway import discover_upstreams
from snowline_platform.platform_tools import (
    PLATFORM_MCP_PATH,
    PLATFORM_REMOTE_MCP_PATH,
    build_platform_remote_surface,
    PLATFORM_PLUGIN_NAME,
    build_platform_tools_surface,
    platform_self_manifest,
)
from snowline_platform.registry import PluginRegistry
from snowline_platform.trust import Principal, TrustResolver

from ._gateway_helpers import InMemoryConnector, make_stub_plugin

# Every tool the platform surface exposes, namespaced (scope-namespace.md §4 +
# milestones.md §5). The `platform__` prefix is the `<plugin>__<tool>` convention
# applied to the self-entry's registry name.
_SCOPE_TOOLS = {
    "list_scopes",
    "resolve_scope",
    "scope_tree",
    "scope_ancestors",
    "create_scope",
    "update_scope",
}
_MILESTONE_TOOLS = {
    "create_milestone",
    "resolve_milestone",
    "list_milestones",
    "get_milestone",
    "milestone_transitions",
    "activate_milestone",
    "deactivate_milestone",
    "achieve_milestone",
    "cancel_milestone",
    "update_milestone",
    "merge_milestone",
    "add_milestone_dependency",
    "remove_milestone_dependency",
    "milestone_dependencies",
    "milestone_aliases",
    "place_in_line",
    "remove_from_line",
}
_ALL_PLATFORM_TOOLS = {f"platform__{t}" for t in _SCOPE_TOOLS | _MILESTONE_TOOLS}


class _AlwaysTrust:
    def resolve(self, peer_ip, headers):
        return Principal(id="test-owner", source="test")


def _platform_upstream_url() -> str:
    """The URL the gateway dials for the self-entry — its loopback base_url +
    `/platform/mcp` (i.e. `Upstream.url` for the self manifest)."""
    return config.platform_self_url() + PLATFORM_MCP_PATH


def _connector_with_platform(extra: dict | None = None) -> InMemoryConnector:
    """An in-memory connector wiring the platform self-entry URL to a fresh
    platform tool surface (plus any `extra` plugin servers)."""
    servers = {_platform_upstream_url(): build_platform_tools_surface()}
    servers.update(extra or {})
    return InMemoryConnector(servers)


def _app(connector: InMemoryConnector, registry: PluginRegistry | None = None):
    # create_app seeds the platform self-entry into whatever registry it uses,
    # so a fresh registry still composes the platform upstream.
    return create_app(
        resolver=TrustResolver([_AlwaysTrust()]),
        registry=registry or PluginRegistry(),
        migrate_on_startup=False,
        connector=connector,
    )


def _asgi_client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://platform",
        timeout=httpx.Timeout(30.0),
        follow_redirects=True,
    )


async def _run_against_surface(app, route, fn):
    from snowline_platform.gateway_app import gateway_lifespan

    async with gateway_lifespan(app.state.gateway_mounts):
        async with _asgi_client(app) as http_client:
            async with streamable_http_client(
                f"http://platform{route}", http_client=http_client
            ) as (read, write, _sid):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await fn(session)


# --- composition unit (discover_upstreams) ----------------------------------


def test_self_entry_composes_on_main_and_is_absent_from_shadow():
    """The seeded `platform` manifest composes onto `main` (its only surface
    mapping) and NOWHERE else: an isolation surface like `shadow` gets no platform
    upstream, purely by composition (the self-entry maps only `main`)."""
    reg = PluginRegistry()
    reg.upsert(platform_self_manifest())

    main = discover_upstreams(reg, "main")
    assert [u.plugin_name for u in main] == [PLATFORM_PLUGIN_NAME]
    assert main[0].plugin_path == PLATFORM_MCP_PATH
    assert main[0].base_url == config.platform_self_url()

    assert discover_upstreams(reg, "shadow") == []


def test_self_entry_projects_onto_allowlisted_surface_like_any_plugin():
    """gateway.md §2a / issue #38: the platform self-entry has no native mapping
    for an operator-invented surface, so on an ALLOWLISTED surface it behaves like
    any plugin — its ROOT_SURFACE (`main`) mapping PROJECTS when the allowlist
    names it, and it is filtered out when the allowlist does not. Zero
    special-casing: the same projection code as governance/pm produces this."""
    reg = PluginRegistry()
    reg.upsert(platform_self_manifest())

    # `platform` in the allowlist → its main mapping projects onto `core`.
    projected = discover_upstreams(reg, "core", allowlist=frozenset({"platform"}))
    assert [u.plugin_name for u in projected] == [PLATFORM_PLUGIN_NAME]

    # `platform` absent from the allowlist → filtered out (no projection leak).
    assert discover_upstreams(reg, "core", allowlist=frozenset({"governance"})) == []


def test_self_entry_does_not_break_plugin_listing_or_health_manifest():
    """The self-entry is a PLAIN registry entry: it lists in GET /plugins next to
    real plugins, and carries a sane health-checkable manifest (default
    `/health` on its own loopback, NOT the tool path — so the poller checks the
    platform's own liveness endpoint like any plugin)."""
    from starlette.testclient import TestClient

    reg = PluginRegistry()
    app = _app(_connector_with_platform(), registry=reg)
    client = TestClient(app)

    # A real plugin registers alongside; the listing carries both.
    client.post(
        "/plugins", json={"name": "governance", "base_url": "http://127.0.0.1:8801"}
    )
    listed = {p["name"]: p for p in client.get("/plugins").json()["plugins"]}
    assert {"platform", "governance"} <= set(listed)

    self_entry = listed["platform"]
    assert self_entry["status"] == "unknown"  # not yet health-checked
    assert self_entry["manifest"]["base_url"] == config.platform_self_url()
    assert self_entry["manifest"]["surfaces"] == {
        PLATFORM_MCP_PATH: "main",
        PLATFORM_REMOTE_MCP_PATH: "remote",
    }
    # health_path stays the default /health (the platform's own liveness), and
    # health_url therefore points at the platform, not the tool app.
    assert self_entry["manifest"]["health_path"] == "/health"

    from snowline_platform.health import health_url

    manifest = platform_self_manifest()
    assert health_url(manifest) == config.platform_self_url() + "/health"


def test_self_entry_name_is_reserved_on_the_registration_surface():
    """The registration surface must not touch the self-entry: a POST with the
    `platform` name would hijack the `platform__*` tool namespace onto a foreign
    base_url, and a DELETE would silently drop every native tool until restart —
    both 409, and the seeded entry survives untouched."""
    from starlette.testclient import TestClient

    app = _app(_connector_with_platform())
    client = TestClient(app)

    hijack = client.post(
        "/plugins", json={"name": "platform", "base_url": "http://evil:9999"}
    )
    assert hijack.status_code == 409

    assert client.delete("/plugins/platform").status_code == 409

    listed = {p["name"]: p for p in client.get("/plugins").json()["plugins"]}
    assert listed["platform"]["manifest"]["base_url"] == config.platform_self_url()


# --- end-to-end over the composed streamable-HTTP surface --------------------


def test_composed_main_lists_platform_tools_namespaced():
    """Through the REAL streamable-HTTP `main` surface, every platform scope +
    milestone tool is listed, namespaced `platform__*` by the ordinary gateway
    prefix convention."""
    app = _app(_connector_with_platform())

    async def _list(session):
        return await session.list_tools()

    tools = anyio.run(_run_against_surface, app, "/mcp", _list)
    names = {t.name for t in tools.tools}
    assert _ALL_PLATFORM_TOOLS <= names, sorted(_ALL_PLATFORM_TOOLS - names)


def test_composed_main_merges_platform_with_a_plugin():
    """The self-entry aggregates WITH real plugins on `main` — no special path: a
    stub plugin's tools and the platform's native tools merge into one surface."""
    stub = make_stub_plugin("governance", ["record_decision"])
    reg = PluginRegistry()
    from snowline_platform.manifest import PluginManifest

    reg.upsert(
        PluginManifest(name="governance", base_url="http://gov", surfaces={"/mcp": "main"})
    )
    app = _app(
        _connector_with_platform({"http://gov/mcp": stub}), registry=reg
    )

    async def _list(session):
        return await session.list_tools()

    names = {t.name for t in anyio.run(_run_against_surface, app, "/mcp", _list).tools}
    assert "governance__record_decision" in names
    assert "platform__resolve_scope" in names


def test_shadow_surface_has_no_platform_tools():
    """The isolation surface `shadow` carries NO platform tools — the self-entry
    maps only `main`, so composition alone keeps them off `shadow`."""
    app = _app(_connector_with_platform())

    async def _list(session):
        return await session.list_tools()

    names = {t.name for t in anyio.run(_run_against_surface, app, "/shadow/mcp", _list).tools}
    assert not any(n.startswith("platform__") for n in names)


def test_resolve_milestone_round_trips_through_composed_surface(clean_db):
    """A routed `platform__resolve_milestone` genuinely reaches the platform's own
    DB through the composed surface and returns the canonical row incl.
    `resolved_via_alias` — the marquee: the platform serving its own tools by
    self-registration actually works end to end."""
    with session_scope() as s:
        scopes.create(s, slug="acme/widget", name="Widget", kind="project")
        milestones.create(s, anchor="acme/widget", name="v1-launch", outcome="ship it")

    app = _app(_connector_with_platform())

    async def _call(session):
        return await session.call_tool(
            "platform__resolve_milestone", {"ref": "acme/widget/v1-launch"}
        )

    res = anyio.run(_run_against_surface, app, "/mcp", _call)
    assert res.isError is not True
    payload = json.loads(res.content[0].text)
    assert payload["address"] == "acme/widget/v1-launch"
    assert payload["status"] == "planned"
    assert payload["resolved_via_alias"] is False


def test_resolve_milestone_miss_carries_suggestions_into_the_tool_error(clean_db):
    """A MISS through the composed surface is a tool error whose text carries the
    service's near-miss SUGGESTIONS (milestones bakes them into the message via
    `_suggestion_tail`), so they survive the round-trip to the agent — the
    error-mapping contract the tool descriptions promise."""
    with session_scope() as s:
        scopes.create(s, slug="acme/widget", name="Widget", kind="project")
        milestones.create(s, anchor="acme/widget", name="v1-launch")

    app = _app(_connector_with_platform())

    async def _call(session):
        return await session.call_tool(
            # A one-character typo on the name → a direct-address miss with a
            # near-miss suggestion.
            "platform__resolve_milestone",
            {"ref": "acme/widget/v1-launchh"},
        )

    res = anyio.run(_run_against_surface, app, "/mcp", _call)
    assert res.isError is True
    text = res.content[0].text
    assert "unknown milestone" in text
    assert "did you mean" in text and "v1-launch" in text


def test_merge_milestone_round_trips_through_composed_surface(clean_db):
    """The increment-2 marquee: `platform__merge_milestone` tombstones one
    milestone into another through the composed surface, and a follow-up
    `platform__resolve_milestone` on the merged-away address follows the alias to
    the target with `resolved_via_alias=true` — end to end over the real
    transport."""
    with session_scope() as s:
        scopes.create(s, slug="acme/widget", name="Widget", kind="project")
        milestones.create(s, anchor="acme/widget", name="v1-launch")
        milestones.create(s, anchor="acme/widget", name="launch")

    app = _app(_connector_with_platform())

    async def _merge_then_resolve(session):
        # One session (the streamable-HTTP manager runs once per app): merge, then
        # resolve the merged-away address to prove the alias committed.
        merged = await session.call_tool(
            "platform__merge_milestone",
            {
                "from_address": "acme/widget/v1-launch",
                "into_address": "acme/widget/launch",
            },
        )
        resolved = await session.call_tool(
            "platform__resolve_milestone", {"ref": "acme/widget/v1-launch"}
        )
        return merged, resolved

    res, resolved = anyio.run(_run_against_surface, app, "/mcp", _merge_then_resolve)
    assert res.isError is not True, res.content[0].text
    payload = json.loads(res.content[0].text)
    assert payload["target"] == "acme/widget/launch"
    assert payload["tombstone"]["merged_into"] == "acme/widget/launch"
    assert "list_artifact_versions" in payload["reminder"]

    body = json.loads(resolved.content[0].text)
    assert body["address"] == "acme/widget/launch"
    assert body["resolved_via_alias"] is True


def test_milestone_aliases_round_trips_through_composed_surface(clean_db):
    """`platform__milestone_aliases` returns the target's tombstone closure through
    the composed surface — the read consumers use to match stored stamps against
    the full alias set (§5)."""
    with session_scope() as s:
        scopes.create(s, slug="acme/widget", name="Widget", kind="project")
        milestones.create(s, anchor="acme/widget", name="v1-launch")
        milestones.create(s, anchor="acme/widget", name="launch")
        # Merge in-process so the closure has content to return.
        milestones.merge(s, "acme/widget/v1-launch", "acme/widget/launch")

    app = _app(_connector_with_platform())

    async def _call(session):
        return await session.call_tool(
            "platform__milestone_aliases", {"address": "acme/widget/launch"}
        )

    res = anyio.run(_run_against_surface, app, "/mcp", _call)
    assert res.isError is not True, res.content[0].text
    payload = json.loads(res.content[0].text)
    assert payload == {
        "target": "acme/widget/launch",
        "aliases": ["acme/widget/v1-launch"],
    }


def test_release_line_tools_round_trip_through_composed_surface(clean_db):
    """`platform__place_in_line` / `platform__remove_from_line` and
    `platform__list_milestones(in_line=True)` round-trip through the composed
    surface (release-line.md §3)."""
    with session_scope() as s:
        scopes.create(s, slug="acme/widget", name="Widget", kind="project")
        for n in ("v1", "v2", "v3"):
            milestones.create(s, anchor="acme/widget", name=n)

    app = _app(_connector_with_platform())

    async def _calls(session):
        out = []
        for args in (
            {"address": "acme/widget/v1"},
            {"address": "acme/widget/v3"},
            {"address": "acme/widget/v2", "before": "v3"},
        ):
            out.append(await session.call_tool("platform__place_in_line", args))
        out.append(
            await session.call_tool(
                "platform__list_milestones", {"anchor": "acme/widget", "in_line": True}
            )
        )
        out.append(
            await session.call_tool(
                "platform__remove_from_line", {"address": "acme/widget/v1"}
            )
        )
        out.append(
            await session.call_tool(
                "platform__place_in_line",
                {"address": "acme/widget/v1", "after": "acme/widget/v1"},
            )
        )
        return out

    placed1, placed3, placed2, listed, removed, bad = anyio.run(
        _run_against_surface, app, "/mcp", _calls
    )
    for res in (placed1, placed3, placed2, listed, removed):
        assert res.isError is not True, res.content[0].text
    assert json.loads(placed2.content[0].text)["line"] == [
        "acme/widget/v1", "acme/widget/v2", "acme/widget/v3"
    ]
    assert [m["address"] for m in json.loads(listed.content[0].text)["milestones"]] == [
        "acme/widget/v1", "acme/widget/v2", "acme/widget/v3"
    ]
    body = json.loads(removed.content[0].text)
    assert body["line_rank"] is None
    assert body["line"] == ["acme/widget/v2", "acme/widget/v3"]
    assert bad.isError is True


def test_create_scope_write_verb_round_trips_and_persists(clean_db):
    """A WRITE verb (`platform__create_scope`) routed through the composed surface
    mutates the platform DB — the write tools are live, not just reads."""
    app = _app(_connector_with_platform())

    async def _call(session):
        return await session.call_tool(
            "platform__create_scope",
            {"slug": "acme/gadget", "name": "Gadget", "kind": "project"},
        )

    res = anyio.run(_run_against_surface, app, "/mcp", _call)
    assert res.isError is not True
    payload = json.loads(res.content[0].text)
    assert payload["slug"] == "acme/gadget"

    # The write committed — the row is visible from a fresh session.
    with session_scope() as s:
        assert scopes.resolve(s, "acme/gadget") is not None


def test_platform_instructions_size_and_content():
    """Instructions are injected into every session (Snowline#263): keep them
    terse and free of dangling tool references."""
    import re

    from snowline_platform.platform_tools import _INSTRUCTIONS

    assert len(_INSTRUCTIONS.encode("utf-8")) <= 900
    assert "list_milestones" in _INSTRUCTIONS
    tools = {t.name for t in anyio.run(build_platform_tools_surface().list_tools)}
    assert set(re.findall(r"`([a-z_]+)(?:\(|`)", _INSTRUCTIONS)) <= tools


# --- the curated `remote` app (Snowline#346) ---------------------------------


def test_self_entry_maps_only_the_curated_app_onto_remote():
    """On `remote` the self-entry contributes its curated read-only app, never
    the full `/platform/mcp` set — natively, and under a `native:` allowlist
    (which is how the production remote surface is configured)."""
    from snowline_platform.config import NativeOnlyAllowlist

    reg = PluginRegistry()
    reg.upsert(platform_self_manifest())

    native = discover_upstreams(reg, "remote")
    assert [u.plugin_path for u in native] == [PLATFORM_REMOTE_MCP_PATH]

    listed = discover_upstreams(
        reg, "remote", allowlist=NativeOnlyAllowlist({"platform"})
    )
    assert [u.plugin_path for u in listed] == [PLATFORM_REMOTE_MCP_PATH]

    # Not named in the native-only allowlist -> absent (fails closed).
    assert (
        discover_upstreams(reg, "remote", allowlist=NativeOnlyAllowlist({"pm"}))
        == []
    )


def test_remote_app_exposes_list_scopes_only_and_it_is_read_only(clean_db):
    """The remote app carries exactly one tool. Its rows give slug + parent so
    a client can pick a scope, and no write verb exists to call."""
    with session_scope() as s:
        scopes.create(s, slug="acme", name="Acme", kind="org")
        scopes.create(s, slug="acme/widget", name="Widget", kind="project")

    surface = build_platform_remote_surface()
    tools = anyio.run(surface.list_tools)
    assert [t.name for t in tools] == ["list_scopes"]

    def _call(args: dict) -> dict:
        res = anyio.run(surface.call_tool, "list_scopes", args)
        content = res[0] if isinstance(res, tuple) else res
        return json.loads(content[0].text)

    assert _call({}) == {
        "scopes": [
            {
                "slug": "acme",
                "name": "Acme",
                "kind": "org",
                "parent": None,
                "org": "acme",
                "status": "active",
            },
            {
                "slug": "acme/widget",
                "name": "Widget",
                "kind": "project",
                "parent": "acme",
                "org": "acme",
                "status": "active",
            },
        ]
    }

    assert _call({"org": "other"}) == {"scopes": []}


def test_remote_surface_composes_platform_list_scopes_and_no_writes(
    clean_db, monkeypatch
):
    """End to end through the gateway on a native-only `remote` surface: the
    client sees `platform__list_scopes` and none of the scope/milestone writes."""
    from snowline_platform.platform_tools import build_platform_tools_surface as _full

    base = config.platform_self_url()
    connector = InMemoryConnector(
        {
            base + PLATFORM_MCP_PATH: _full(),
            base + PLATFORM_REMOTE_MCP_PATH: build_platform_remote_surface(),
        }
    )
    monkeypatch.setenv("SNOWLINE_SURFACES", "main,remote")
    monkeypatch.setenv("SNOWLINE_SURFACE_PLUGINS", "main=*;remote=native:platform")
    app = _app(connector)

    async def _list(session):
        return await session.list_tools()

    names = {
        t.name for t in anyio.run(_run_against_surface, app, "/remote/mcp", _list).tools
    }
    assert names == {"platform__list_scopes"}
