"""Remote writes start UNCONFIRMED (work item 4a5c16d8): a decision recorded
through the public `remote` surface is flagged on every read until the owner
confirms or rejects it from the tailnet `main` surface."""

from __future__ import annotations

import anyio
import pytest
from sqlalchemy import select

from snowline_governance import decisions, search
from snowline_governance.mcp_surface import (
    build_main_surface,
    build_remote_surface,
    build_shadow_surface,
)
from snowline_governance.models import Decision, RemoteDecisionReview

TREE = {"acme": None, "acme/widget": "acme"}
REVIEW_TOOLS = {
    "list_unconfirmed_remote_decisions",
    "confirm_remote_decision",
    "reject_remote_decision",
}


@pytest.fixture()
def client(stub_scope_client):
    return stub_scope_client(TREE)


def _names(surface) -> set[str]:
    return {t.name for t in anyio.run(surface.list_tools)}


def _remote_record(client, db_session, decision, scope="acme/widget", rationale=None):
    surface = build_remote_surface(scope_client=client)
    args = {"scope": scope, "decision": decision}
    if rationale is not None:
        args["rationale"] = rationale
    anyio.run(surface.call_tool, "record_decision", args)
    db_session.expire_all()
    return db_session.scalars(
        select(Decision).where(Decision.decision == decision)
    ).one()


def _local_record(client, db_session, decision, scope="acme/widget"):
    sc = client.resolve(scope)
    out = decisions.record_decision(
        db_session, scope_slug=sc["slug"], scope_id=sc["id"], decision=decision
    )
    return out["id"]


def _list(db_session, client, scope="acme/widget", **kw):
    sc = client.resolve(scope)
    return decisions.list_decisions(
        db_session, scope_id=sc["id"], scope_slug=sc["slug"], **kw
    )


def _by_id(rows) -> dict:
    return {r["id"]: r for r in rows}


def test_review_tools_are_main_only(client):
    assert REVIEW_TOOLS <= _names(build_main_surface(scope_client=client))
    assert not REVIEW_TOOLS & _names(build_remote_surface(scope_client=client))
    assert not REVIEW_TOOLS & _names(build_shadow_surface(scope_client=client))


def test_remote_record_creates_an_unconfirmed_review_row(db_session, client):
    d = _remote_record(client, db_session, "remote widgets policy")
    review = db_session.get(RemoteDecisionReview, d.id)
    assert review.state == "unconfirmed"
    assert review.reviewed_at is None and review.note is None
    # A main-surface record is not reviewed at all.
    local = _local_record(client, db_session, "local widgets policy")
    db_session.expire_all()
    assert db_session.get(RemoteDecisionReview, local) is None


def test_every_read_path_flags_an_unconfirmed_remote_decision(db_session, client):
    remote = str(_remote_record(client, db_session, "remote widgets policy").id)
    local = _local_record(client, db_session, "local widgets policy")

    def check(rows):
        assert rows[remote]["unconfirmed_remote"] is True
        assert rows[remote]["caution"] == decisions.REMOTE_CAUTION
        assert "unconfirmed_remote" not in rows[local]
        assert "caution" not in rows[local]

    got = decisions.get_decision(db_session, remote)
    assert got["unconfirmed_remote"] is True and got["caution"]
    assert "unconfirmed_remote" not in decisions.get_decision(db_session, local)

    check(_by_id(_list(db_session, client)["decisions"]))
    check(_by_id(_list(db_session, client, include_superseded=True)["decisions"]))
    # Inherited from an ancestor's reader too.
    check(
        _by_id(
            decisions.applicable_decisions(db_session, "acme/widget", client)[
                "decisions"
            ]
        )
    )
    hits = search.corpus_search(db_session, "widgets policy")["results"]
    check(_by_id(h for h in hits if h["kind"] == "decision"))


def test_list_unconfirmed_newest_first_and_scope_filter(db_session, client):
    a = _remote_record(client, db_session, "first remote", rationale="why one")
    b = _remote_record(client, db_session, "second remote", scope="acme")
    _local_record(client, db_session, "a local one")
    out = decisions.list_unconfirmed_remote_decisions(db_session)
    assert [r["id"] for r in out["decisions"]] == [str(b.id), str(a.id)]
    first = out["decisions"][1]
    assert first["scope"] == "acme/widget"
    assert first["summary"] == "first remote"
    assert first["rationale"].startswith("why one")
    assert first["recorded_at"]
    scoped = decisions.list_unconfirmed_remote_decisions(
        db_session, scope_id=client.resolve("acme/widget")["id"]
    )
    assert [r["id"] for r in scoped["decisions"]] == [str(a.id)]


def test_confirm_clears_the_flag_and_keeps_the_row(db_session, client):
    d = _remote_record(client, db_session, "remote policy")
    surface = build_main_surface(scope_client=client)
    anyio.run(surface.call_tool, "confirm_remote_decision", {"decision_id": str(d.id)})
    db_session.expire_all()
    review = db_session.get(RemoteDecisionReview, d.id)
    assert review.state == "confirmed" and review.reviewed_at is not None
    got = decisions.get_decision(db_session, str(d.id))
    assert "unconfirmed_remote" not in got and "caution" not in got
    row = _list(db_session, client)["decisions"][0]
    assert "unconfirmed_remote" not in row
    assert decisions.list_unconfirmed_remote_decisions(db_session)["items_total"] == 0
    # Idempotent repeat reports the current state.
    again = decisions.confirm_remote_decision(db_session, str(d.id))
    assert again["state"] == "confirmed" and again["already"] is True
    # A confirmed decision cannot then be rejected (supersede it instead).
    with pytest.raises(decisions.RemoteReviewError, match="supersede"):
        decisions.reject_remote_decision(db_session, str(d.id))


def test_reject_hides_from_default_reads_but_get_still_serves_it(db_session, client):
    d = _remote_record(client, db_session, "remote widgets policy")
    local = _local_record(client, db_session, "local widgets policy")
    rid = str(d.id)
    out = decisions.reject_remote_decision(db_session, rid, reason="  planted  ")
    assert out["state"] == "rejected" and out["note"] == "planted"

    got = decisions.get_decision(db_session, rid)
    assert got["rejected_remote"] is True and got["rejected_note"] == "planted"
    assert "unconfirmed_remote" not in got

    default = _list(db_session, client)
    assert [r["id"] for r in default["decisions"]] == [local]
    assert default["items_total"] == 1
    audit = _by_id(_list(db_session, client, include_superseded=True)["decisions"])
    assert audit[rid]["rejected_remote"] is True
    for kw in ({}, {"include_superseded": True}):
        app = decisions.applicable_decisions(db_session, "acme/widget", client, **kw)
        assert [r["id"] for r in app["decisions"]] == [local]
    hits = search.corpus_search(db_session, "widgets policy")
    assert [h["id"] for h in hits["results"]] == [local]
    assert decisions.list_unconfirmed_remote_decisions(db_session)["items_total"] == 0

    # Idempotent repeat; confirming a rejected decision is refused.
    assert decisions.reject_remote_decision(db_session, rid)["already"] is True
    with pytest.raises(decisions.RemoteReviewError, match="rejected"):
        decisions.confirm_remote_decision(db_session, rid)


def test_superseding_a_rejected_decision_shows_the_successor(db_session, client):
    """A main-surface supersession of a rejected remote decision is ordinary:
    the successor is a leaf and reads normally; the rejected one stays hidden."""
    d = _remote_record(client, db_session, "remote policy")
    decisions.reject_remote_decision(db_session, str(d.id))
    succ = decisions.supersede_decision(db_session, str(d.id), "the real policy")
    rows = _list(db_session, client)["decisions"]
    assert [r["id"] for r in rows] == [succ["id"]]
    assert "rejected_remote" not in rows[0]


def test_confirm_and_reject_unknown_ids_raise(db_session, client):
    local = _local_record(client, db_session, "a local one")
    for verb in (decisions.confirm_remote_decision, decisions.reject_remote_decision):
        with pytest.raises(decisions.RemoteReviewError):
            verb(db_session, local)
        with pytest.raises(decisions.RemoteReviewError):
            verb(db_session, "00000000-0000-0000-0000-000000000000")
        with pytest.raises(decisions.DecisionNotFoundError):
            verb(db_session, "not-a-uuid")


def test_list_unconfirmed_unknown_scope_raises(db_session, client):
    surface = build_main_surface(scope_client=client)
    with pytest.raises(Exception):
        anyio.run(
            surface.call_tool,
            "list_unconfirmed_remote_decisions",
            {"scope": "nope/missing"},
        )
