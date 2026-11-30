"""The remote surface's one write: an add-only, size-capped, marked
`record_decision` (what the public remote front can reach)."""

from __future__ import annotations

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
