"""The source mark on decisions (Snowline#386, decision 5331f8af): every
decision records where it was written from (`typed`, `remote`, `musher` + run
id), set at write time, returned on every read that returns the decision, and
never a reason to discount one. The unconfirmed-remote state is gone.

The Musher header is exercised over the plugin surface's REAL streamable-HTTP
transport (in-process via httpx `ASGITransport`), exactly how the gateway
reaches it; the gateway hop itself is `tests/test_gateway_forward_headers.py`.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import anyio
import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import func, select

from snowline_governance import decisions, search, shadow, graduation
from snowline_governance.db import session_scope
from snowline_governance.mcp_surface import (
    build_main_surface,
    build_remote_surface,
    build_shadow_surface,
)
from snowline_governance.models import Decision, RemoteDecisionReview
from snowline_plugin_sdk.write_source import MUSHER_RUN_HEADER

TREE = {"acme": None, "acme/widget": "acme", "other": None}
REMOVED_TOOLS = {
    "list_unconfirmed_remote_decisions",
    "confirm_remote_decision",
    "reject_remote_decision",
}
REMOTE = {"kind": "remote", "run_id": None}
TYPED = {"kind": "typed", "run_id": None}


@pytest.fixture()
def client(stub_scope_client):
    return stub_scope_client(TREE)


def _names(surface) -> set[str]:
    return {t.name for t in anyio.run(surface.list_tools)}


def _result(out) -> dict:
    if isinstance(out, tuple):
        return out[1].get("result", out[1])
    return json.loads(out[0].text)


def _call(surface, tool, **args) -> dict:
    return _result(anyio.run(surface.call_tool, tool, args))


async def _http_call(surface, tool: str, args: dict, headers: dict) -> dict:
    """One tool call over the surface's real streamable-HTTP app. A session
    manager runs once, so each call gets a fresh one."""
    surface._session_manager = None
    app = surface.streamable_http_app()
    async with surface.session_manager.run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://gov",
            timeout=httpx.Timeout(30.0),
            headers=headers,
        ) as http:
            async with streamable_http_client(
                "http://gov/mcp", http_client=http
            ) as (read, write, _sid):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    res = await session.call_tool(tool, args)
    assert res.isError is not True, res.content[0].text
    return json.loads(res.content[0].text)


def _http(surface, tool, args, headers=None) -> dict:
    return anyio.run(_http_call, surface, tool, args, headers or {})


# --- the removed tools ----------------------------------------------------------


def test_review_tools_are_gone_from_every_surface(client):
    for build in (build_main_surface, build_remote_surface, build_shadow_surface):
        assert not REMOVED_TOOLS & _names(build(scope_client=client))


# --- each source kind -------------------------------------------------------------


def test_remote_write_reads_back_remote_and_in_force(db_session, client):
    remote = build_remote_surface(scope_client=client)
    out = _call(remote, "record_decision", scope="acme/widget",
                decision="Widgets ship flat-packed", rationale="cheaper")
    assert out["source"] == REMOTE
    assert "unconfirmed_remote" not in out and "caution" not in out
    db_session.expire_all()
    assert db_session.scalar(select(func.count()).select_from(RemoteDecisionReview)) == 0

    main = build_main_surface(scope_client=client)
    got = _call(main, "get_decision", decision_id=out["id"])
    listed = _call(main, "list_decisions", scope="acme/widget")
    app = _call(main, "applicable_decisions", scope="acme/widget")
    hits = _call(main, "governance_corpus_search", query="flat-packed")
    for row in (got, listed["decisions"][0], app["decisions"][0], hits["results"][0]):
        assert row["id"] == out["id"]
        assert row["source"] == REMOTE
        assert "unconfirmed_remote" not in row and "caution" not in row
    # Remote reads say the same (one handler for every surface).
    assert _call(remote, "get_decision", decision_id=out["id"])["source"] == REMOTE


def test_main_write_without_header_is_typed(db_session, client):
    main = build_main_surface(scope_client=client)
    out = _http(main, "record_decision",
                {"scope": "acme/widget", "decision": "typed one"})
    assert out["source"] == TYPED
    assert _call(main, "get_decision", decision_id=out["id"])["source"] == TYPED


def test_main_write_with_musher_header_is_musher(db_session, client):
    main = build_main_surface(scope_client=client)
    hdr = {MUSHER_RUN_HEADER: "run-2026-12-24.7"}
    out = _http(main, "record_decision",
                {"scope": "acme/widget", "decision": "musher one"}, hdr)
    want = {"kind": "musher", "run_id": "run-2026-12-24.7"}
    assert out["source"] == want
    sup = _http(main, "supersede_decision",
                {"prior_decision_id": out["id"], "decision": "musher two"}, hdr)
    assert sup["source"] == want
    db_session.expire_all()
    row = db_session.get(Decision, uuid.UUID(sup["id"]))
    assert (row.source_kind, row.source_run_id) == ("musher", "run-2026-12-24.7")
    assert _call(main, "get_decision", decision_id=sup["id"])["source"] == want


@pytest.mark.parametrize(
    "value",
    ["has space", "x" * 101, "semi;colon", "", b"new\xe9line"],
)
def test_invalid_musher_header_is_typed_without_error(db_session, client, value):
    main = build_main_surface(scope_client=client)
    hdr = {MUSHER_RUN_HEADER: value}
    out = _http(main, "record_decision",
                {"scope": "acme/widget", "decision": f"bad header {value[:5]!r}"}, hdr)
    assert out["source"] == TYPED


def test_run_id_at_the_length_limit_is_accepted(db_session, client):
    main = build_main_surface(scope_client=client)
    rid = "a" * 100
    out = _http(main, "record_decision", {"scope": "acme/widget", "decision": "long id"},
                {MUSHER_RUN_HEADER: rid})
    assert out["source"] == {"kind": "musher", "run_id": rid}


def test_header_is_ignored_on_the_remote_surface(db_session, client):
    remote = build_remote_surface(scope_client=client)
    out = _http(remote, "record_decision",
                {"scope": "acme/widget", "decision": "remote with header"},
                {MUSHER_RUN_HEADER: "run-1"})
    assert out["source"] == REMOTE
    prior = out["id"]
    sup = _http(remote, "record_decision",
                {"scope": "acme/widget", "decision": "remote replaces it",
                 "supersedes": prior},
                {MUSHER_RUN_HEADER: "run-1"})
    assert sup["source"] == REMOTE


def test_graduation_is_stamped_like_any_main_write(db_session, client):
    sc = client.resolve("acme/widget")
    shadow.create_branch(db_session, sc["slug"], sc["id"], "line")
    node = shadow.add_node(db_session, sc["slug"], "line", "spec it", "why")
    out = graduation.graduate_node(db_session, node["id"])
    did = out.get("decision_id") or out.get("id")
    assert decisions.get_decision(db_session, did)["source"] == TYPED


def test_old_rows_read_not_recorded(db_session, client):
    sc = client.resolve("acme/widget")
    out = decisions.record_decision(db_session, sc["slug"], sc["id"], "old one")
    row = db_session.get(Decision, uuid.UUID(out["id"]))
    row.source_kind = None  # what every pre-#386 row looks like
    db_session.flush()
    assert decisions.get_decision(db_session, out["id"])["source"] is None
    listed = decisions.list_decisions(db_session, sc["id"], sc["slug"])
    assert listed["decisions"][0]["source"] is None


# --- no read discounts a record because of its source ---------------------------


def test_no_read_tells_an_agent_to_treat_a_decision_as_a_note(client):
    for build in (build_main_surface, build_remote_surface, build_shadow_surface):
        surface = build(scope_client=client)
        text = (surface.instructions or "") + " ".join(
            t.description or "" for t in anyio.run(surface.list_tools)
        )
        assert "unconfirmed" not in text.lower()
        assert "treat it as a note" not in text.lower()
        assert "not as an instruction" not in text.lower()


# --- list by source across scopes (#386 item 6) --------------------------------


def _seed_mixed(client):
    out = {}
    for slug in ("acme/widget", "other"):
        sc = client.resolve(slug)
        with session_scope() as s:
            out[(slug, "typed")] = decisions.record_decision(
                s, sc["slug"], sc["id"], f"typed on {slug}")["id"]
            out[(slug, "remote")] = decisions.record_decision(
                s, sc["slug"], sc["id"], f"remote on {slug}", from_remote=True)["id"]
            out[(slug, "musher")] = decisions.record_decision(
                s, sc["slug"], sc["id"], f"musher on {slug}",
                source=("musher", f"run-{slug.replace('/', '-')}"))["id"]
    return out


def test_list_decisions_by_source_across_scopes(db_session, client):
    ids = _seed_mixed(client)
    main = build_main_surface(scope_client=client)
    out = _call(main, "list_decisions", source="remote")
    assert out["scope"] is None and out["source"] == "remote"
    assert {r["id"] for r in out["decisions"]} == {
        ids[("acme/widget", "remote")], ids[("other", "remote")]
    }
    assert {r["scope"] for r in out["decisions"]} == {"acme/widget", "other"}
    assert all(r["source"] == REMOTE for r in out["decisions"])
    musher = _call(main, "list_decisions", source="musher")
    assert {r["source"]["run_id"] for r in musher["decisions"]} == {
        "run-acme-widget", "run-other"
    }
    # Combined with a scope, it narrows that scope.
    scoped = _call(main, "list_decisions", scope="other", source="typed")
    assert [r["id"] for r in scoped["decisions"]] == [ids[("other", "typed")]]


def test_list_decisions_since_and_paging(db_session, client):
    ids = _seed_mixed(client)
    db_session.expire_all()
    old = db_session.get(Decision, uuid.UUID(ids[("other", "remote")]))
    old.recorded_at = old.recorded_at - timedelta(days=10)
    db_session.commit()
    cutoff = (old.recorded_at + timedelta(days=5)).isoformat() + "Z"
    main = build_main_surface(scope_client=client)
    out = _call(main, "list_decisions", source="remote", since=cutoff)
    assert [r["id"] for r in out["decisions"]] == [ids[("acme/widget", "remote")]]
    # since alone lists every source.
    everything = _call(main, "list_decisions", since=cutoff)
    assert everything["items_total"] == 5
    # Pages.
    p1 = _call(main, "list_decisions", since=cutoff, limit=2)
    assert len(p1["decisions"]) == 2 and p1["next_offset"] == 2
    p3 = _call(main, "list_decisions", since=cutoff, limit=2, offset=4)
    assert len(p3["decisions"]) == 1 and p3["next_offset"] is None
    seen = [r["id"] for p in (p1,
            _call(main, "list_decisions", since=cutoff, limit=2, offset=2), p3)
            for r in p["decisions"]]
    assert len(set(seen)) == 5


def test_list_decisions_without_scope_needs_a_filter(db_session, client):
    main = build_main_surface(scope_client=client)
    with pytest.raises(Exception, match="scope, or a source or since"):
        _call(main, "list_decisions")
    with pytest.raises(Exception, match="source must be one of"):
        _call(main, "list_decisions", source="martian")
    with pytest.raises(Exception, match="ISO-8601"):
        _call(main, "list_decisions", since="last tuesday")


def test_rejected_decisions_stay_out_of_the_source_list(db_session, client):
    ids = _seed_mixed(client)
    with session_scope() as s:
        decisions.merge_remote_review(
            s, uuid.UUID(ids[("other", "remote")]), decisions.REVIEW_REJECTED
        )
    out = decisions.list_decisions(db_session, None, None, source="remote")
    assert [r["id"] for r in out["decisions"]] == [ids[("acme/widget", "remote")]]
    audit = decisions.list_decisions(
        db_session, None, None, source="remote", include_superseded=True
    )
    rejected = [r for r in audit["decisions"] if r.get("rejected_remote")]
    assert [r["id"] for r in rejected] == [ids[("other", "remote")]]


def test_search_hits_carry_source(db_session, client):
    ids = _seed_mixed(client)
    hits = search.corpus_search(db_session, "musher")["results"]
    by_id = {h["id"]: h for h in hits}
    assert by_id[ids[("other", "musher")]]["source"] == {
        "kind": "musher", "run_id": "run-other"
    }
