"""The remote surface's one write: an add-only, size-capped, marked
`record_decision` (what the public remote front can reach)."""

from __future__ import annotations

import json

import anyio
import pytest

from snowline_governance import decisions
from snowline_governance.mcp_surface import (
    _REMOTE_INSTRUCTIONS,
    REMOTE_DECISION_MARKER,
    REMOTE_DECISION_MAX,
    REMOTE_RATIONALE_MAX,
    build_remote_surface,
)

TREE = {"acme": None, "acme/widget": "acme"}

WRITES_THAT_MUST_STAY_OFF = {
    "supersede_decision",
    "mark_decisions_compatible",
    "register_artifact",
    "revise_artifact",
    "resolve_artifact",
    "supersede_artifact",
    "retire_artifact",
    "set_governs",
    "set_maturity",
    "set_code_refs",
    "graduate",
    "graduate_branch",
    "record_branch_rejection",
    # Owner review of remote writes: the public door must never confirm (or
    # reject) its own writes (work item 4a5c16d8).
    "list_unconfirmed_remote_decisions",
    "confirm_remote_decision",
    "reject_remote_decision",
}


def _call(surface, **args):
    return anyio.run(surface.call_tool, "record_decision", args)


def _names(surface) -> set[str]:
    return {t.name for t in anyio.run(surface.list_tools)}


def test_remote_surface_has_no_other_write(stub_scope_client):
    names = _names(build_remote_surface(scope_client=stub_scope_client(TREE)))
    assert "record_decision" in names
    assert not names & WRITES_THAT_MUST_STAY_OFF
    assert "`record_decision`" in _REMOTE_INSTRUCTIONS


def test_remote_record_adds_a_marked_leaf(db_session, stub_scope_client):
    surface = build_remote_surface(scope_client=stub_scope_client(TREE))
    _call(surface, scope="acme/widget", decision="  use postgres  ", rationale="it's solid")
    _call(surface, scope="acme/widget", decision="no rationale given")
    db_session.expire_all()
    rows = {
        d.decision: d
        for d in db_session.query(decisions.Decision).all()
    }
    assert rows["use postgres"].rationale == f"it's solid\n\n{REMOTE_DECISION_MARKER}"
    assert rows["no rationale given"].rationale == REMOTE_DECISION_MARKER
    # Always a fresh leaf, and never replication provenance.
    assert all(d.supersedes_id is None and d.origin_source is None for d in rows.values())


def test_remote_record_refuses_unknown_scope_empty_and_oversize(
    db_session, stub_scope_client
):
    surface = build_remote_surface(scope_client=stub_scope_client(TREE))
    for args in (
        dict(scope="nope/missing", decision="x"),
        dict(scope="acme/widget", decision="   "),
        dict(scope="acme/widget", decision="d" * (REMOTE_DECISION_MAX + 1)),
        dict(scope="acme/widget", decision="x", rationale="r" * (REMOTE_RATIONALE_MAX + 1)),
    ):
        with pytest.raises(Exception):
            _call(surface, **args)
    db_session.expire_all()
    assert db_session.query(decisions.Decision).count() == 0
    # At the cap is accepted.
    _call(surface, scope="acme/widget", decision="d" * REMOTE_DECISION_MAX)
    db_session.expire_all()
    assert db_session.query(decisions.Decision).count() == 1


# --- section reads on the remote surface (artifact-sections.md §5) -----------

_BODY = "# Doc\n\n## Null\n\nnull text\n\n## Part\n<!-- snowline: reveal=early -->\n\npart text\n"


def _read(surface, tool, **args):
    """Call a read tool and return its structured dict result."""
    out = anyio.run(surface.call_tool, tool, args)
    if isinstance(out, tuple):
        return out[1].get("result", out[1])
    return json.loads(out[0].text)


def test_section_reads_are_on_the_remote_surface(stub_scope_client):
    names = _names(build_remote_surface(scope_client=stub_scope_client(TREE)))
    assert {"get_artifact_outline", "get_artifact_section"} <= names
    assert "`get_artifact_outline`" in _REMOTE_INSTRUCTIONS


def test_remote_outline_and_section_read_end_to_end(
    db_session, stub_scope_client, stub_milestone_client
):
    from snowline_governance import artifacts

    art = artifacts.register_artifact(db_session, body=_BODY)
    db_session.commit()
    surface = build_remote_surface(
        scope_client=stub_scope_client(TREE),
        milestone_client=stub_milestone_client({}),
    )
    o = _read(surface, "get_artifact_outline", artifact_id=art["id"])
    assert [r["id"] for r in o["sections"]] == ["doc", "doc/null", "doc/part"]
    assert o["version_id"] == art["current_version"]["id"]

    # A reference that reads as JSON `null` reaches the service as text.
    s = _read(surface, "get_artifact_section", artifact_id=art["id"], section="null")
    assert [r["id"] for r in s["sections"]] == ["doc/null"]

    # A list sent as a JSON string, and a meta object sent as a JSON string.
    s = _read(
        surface, "get_artifact_section", artifact_id=art["id"],
        section='["doc"]', meta='{"reveal": "early"}',
    )
    assert [r["id"] for r in s["sections"]] == ["doc/part"]
    assert s["filtered_out"] == ["doc"]
    # A numeric filter value is accepted and compared as text (it matches
    # nothing here; it must not be a validation error).
    o = _read(surface, "get_artifact_outline", artifact_id=art["id"],
              meta={"chapter": 3})
    assert o["sections"] == []

    with pytest.raises(Exception, match="unknown parameter"):
        _read(surface, "get_artifact_section", artifact_id=art["id"],
              section="doc", sections="doc")
    with pytest.raises(Exception, match="ambiguous|no section"):
        _read(surface, "get_artifact_section", artifact_id=art["id"],
              section="missing")


def test_remote_search_names_a_section_and_takes_meta(
    db_session, stub_scope_client, stub_milestone_client
):
    from snowline_governance import artifacts

    art = artifacts.register_artifact(db_session, body=_BODY)
    db_session.commit()
    surface = build_remote_surface(
        scope_client=stub_scope_client(TREE),
        milestone_client=stub_milestone_client({}),
    )
    out = _read(surface, "governance_corpus_search", query="part text")
    (hit,) = out["results"]
    assert hit["id"] == art["id"] and hit["section"]["id"] == "doc/part"
    kept = _read(surface, "governance_corpus_search", query="text",
                 meta={"reveal": "early"})
    assert [r["section"]["id"] for r in kept["results"]] == ["doc/part"]
    none = _read(surface, "governance_corpus_search", query="text",
                 meta={"reveal": "late"})
    assert none["results"] == []
