"""Remote `record_decision(supersedes=...)` (snowlinedev/Snowline#373): the
remote surface can replace an earlier decision on the same scope, checked at
record time (a refusal stores nothing), reading back what it replaced, and
every result lists nearby current decisions on the scope."""

from __future__ import annotations

import json
import threading
import time
import uuid

import anyio
import pytest
from sqlalchemy import func, select

from snowline_governance import decisions, search
from snowline_governance.db import session_scope
from snowline_governance.mcp_surface import (
    _REMOTE_INSTRUCTIONS,
    REMOTE_DECISION_MARKER,
    REMOTE_DECISION_MAX,
    REMOTE_RATIONALE_MAX,
    build_main_surface,
    build_remote_surface,
)
from snowline_governance.models import Decision, RemoteDecisionReview

TREE = {"acme": None, "acme/widget": "acme", "other": None}


@pytest.fixture()
def client(stub_scope_client):
    return stub_scope_client(TREE)


@pytest.fixture()
def remote(client):
    return build_remote_surface(scope_client=client)


def _result(out) -> dict:
    if isinstance(out, tuple):
        return out[1].get("result", out[1])
    return json.loads(out[0].text)


def _record(surface, **args) -> dict:
    args.setdefault("scope", "acme/widget")
    return _result(anyio.run(surface.call_tool, "record_decision", args))


def _main_record(client, decision, scope="acme/widget") -> str:
    sc = client.resolve(scope)
    with session_scope() as s:
        return decisions.record_decision(
            s, scope_slug=sc["slug"], scope_id=sc["id"], decision=decision
        )["id"]


def _counts(db_session) -> tuple[int, int]:
    db_session.expire_all()
    return (
        db_session.scalar(select(func.count()).select_from(Decision)),
        db_session.scalar(select(func.count()).select_from(RemoteDecisionReview)),
    )


def _current_ids(db_session, client, scope="acme/widget") -> set[str]:
    sc = client.resolve(scope)
    out = decisions.list_decisions(db_session, sc["id"], sc["slug"], limit=500)
    return {r["id"] for r in out["decisions"]}


# --- the tool shape ---------------------------------------------------------


def test_tool_names_unchanged_and_supersedes_is_optional(remote, client):
    tools = {t.name: t for t in anyio.run(remote.list_tools)}
    main = {t.name: t for t in anyio.run(build_main_surface(scope_client=client).list_tools)}
    assert "supersede_decision" not in tools
    schema = tools["record_decision"].inputSchema
    assert set(schema["properties"]) == {"scope", "decision", "rationale", "supersedes"}
    assert set(schema["required"]) == {"scope", "decision"}
    # The main surface is unchanged: no `supersedes` on its record_decision.
    assert "supersedes" not in main["record_decision"].inputSchema["properties"]
    assert set(main["supersede_decision"].inputSchema["properties"]) == {
        "prior_decision_id", "decision", "rationale", "scope", "allow_markup",
    }
    doc = tools["record_decision"].description
    for phrase in ("supersedes", "nearby", "replaced", "list_decisions", "NOTHING is stored"):
        assert phrase in doc
    assert "only ADDS" not in _REMOTE_INSTRUCTIONS
    assert "`supersedes`" in _REMOTE_INSTRUCTIONS


# --- a valid supersede --------------------------------------------------------


def test_valid_supersede_replaces_the_prior(db_session, remote, client):
    prior = _record(remote, decision="Widgets ship in blue packaging",
                    rationale="brand colour")
    out = _record(remote, decision="Widgets ship in green packaging",
                  rationale="new brand", supersedes=prior["id"])

    assert out["supersedes"] == prior["id"]
    assert out["replaced"] == {
        "id": prior["id"],
        "decision": "Widgets ship in blue packaging",
        "recorded_at": prior["recorded_at"],
    }
    assert out["unconfirmed_remote"] is True
    assert out["decision_full"] == "Widgets ship in green packaging"

    db_session.expire_all()
    new = db_session.get(Decision, uuid.UUID(out["id"]))
    assert str(new.supersedes_id) == prior["id"]
    assert new.rationale == f"new brand\n\n{REMOTE_DECISION_MARKER}"
    # Recorded exactly like any remote decision: an unconfirmed review row.
    assert db_session.get(RemoteDecisionReview, new.id).state == "unconfirmed"
    # The prior is no longer current; the new one is.
    assert _current_ids(db_session, client) == {out["id"]}
    got = decisions.get_decision(db_session, prior["id"])
    assert got["superseded_by"] == out["id"]
    hits = search.corpus_search(db_session, "packaging")["results"]
    assert [h["id"] for h in hits] == [out["id"]]


def test_plain_record_reads_back_replaced_null(remote):
    out = _record(remote, decision="a fresh one")
    assert out["replaced"] is None and out["supersedes"] is None
    # A blank `supersedes` means "replaces nothing".
    out = _record(remote, decision="another fresh one", supersedes="   ")
    assert out["replaced"] is None and out["supersedes"] is None


def test_supersede_a_main_surface_decision(db_session, remote, client):
    prior = _main_record(client, "Use Postgres for widgets")
    out = _record(remote, decision="Use Postgres 17 for widgets", supersedes=prior)
    assert out["replaced"]["id"] == prior
    assert _current_ids(db_session, client) == {out["id"]}


def test_superseding_emits_the_main_paths_events(db_session, remote, client):
    """Replication reuses the main supersede path's events: the superseding
    leaf goes out as `decision.superseded` (carrying `supersedes_id`) and the
    review state still goes out as `decision.remote_review_set`."""
    from snowline_plugin_sdk.replication import emit as sdk_emit
    from snowline_plugin_sdk.replication.models import ReplicationOutboxRow

    from snowline_governance.contract import EVENT_TYPES

    sdk_emit.create_outbound_subscription(
        db_session, "http://roam.example/events/ingest", "s",
        sorted(EVENT_TYPES), epoch="e1",
        source_id="primary.governance", peer_source_id="roam.governance",
    )
    db_session.commit()
    prior = _main_record(client, "first")
    out = _record(remote, decision="second", supersedes=prior)
    db_session.expire_all()
    rows = list(db_session.scalars(
        select(ReplicationOutboxRow).order_by(ReplicationOutboxRow.seq)
    ))
    assert [r.event_type for r in rows] == [
        "decision.recorded", "decision.superseded", "decision.remote_review_set",
    ]
    assert rows[1].payload["payload"]["id"] == out["id"]
    assert rows[1].payload["payload"]["supersedes_id"] == prior
    assert rows[2].payload["payload"]["decision_id"] == out["id"]


# --- refusals store nothing -------------------------------------------------


def _refused(db_session, remote, match, **args):
    before = _counts(db_session)
    with pytest.raises(Exception, match=match) as err:
        _record(remote, **args)
    assert "Nothing was stored" in str(err.value)
    assert _counts(db_session) == before
    return str(err.value)


def test_refuses_malformed_and_short_ids(db_session, remote, client):
    prior = _main_record(client, "the prior")
    for bad in (prior[:8], "not-an-id", "null", prior + "x"):
        _refused(db_session, remote, "not a full decision id",
                 decision="new", supersedes=bad)


def test_refuses_missing_prior(db_session, remote):
    _refused(db_session, remote, "no decision has the id",
             decision="new", supersedes=str(uuid.uuid4()))


def test_refuses_already_superseded_and_names_the_newer(db_session, remote, client):
    prior = _main_record(client, "v1")
    v2 = _record(remote, decision="v2", supersedes=prior)
    msg = _refused(db_session, remote, "already superseded",
                   decision="v3", supersedes=prior)
    assert v2["id"] in msg and "'v2'" in msg
    # Superseding the current one works.
    v3 = _record(remote, decision="v3", supersedes=v2["id"])
    assert _current_ids(db_session, client) == {v3["id"]}


def test_refuses_already_superseded_on_main(db_session, remote, client):
    prior = _main_record(client, "v1")
    with session_scope() as s:
        decisions.supersede_decision(s, prior, "v2 from main")
    _refused(db_session, remote, "already superseded",
             decision="v3", supersedes=prior)


def test_refuses_other_scope(db_session, remote, client):
    elsewhere = _main_record(client, "a decision on acme", scope="acme")
    msg = _refused(db_session, remote, "same scope",
                   decision="new", supersedes=elsewhere)
    assert "'acme'" in msg and "rationale" in msg
    # Even an ancestor's decision: supersession is within one scope.
    other = _main_record(client, "unrelated", scope="other")
    _refused(db_session, remote, "same scope", decision="x", supersedes=other)


def test_refuses_rejected_prior(db_session, remote):
    prior = _record(remote, decision="planted")
    with session_scope() as s:
        decisions.reject_remote_decision(s, prior["id"], "no")
    _refused(db_session, remote, "rejected by the owner",
             decision="new", supersedes=prior["id"])


def test_size_and_markup_limits_still_apply_with_supersedes(db_session, remote, client):
    prior = _main_record(client, "the prior")
    before = _counts(db_session)
    for args in (
        dict(decision="d" * (REMOTE_DECISION_MAX + 1)),
        dict(decision="x", rationale="r" * (REMOTE_RATIONALE_MAX + 1)),
        dict(decision="x</decision>"),
        dict(decision="   "),
        dict(decision="x", scope="nope/missing"),
    ):
        with pytest.raises(Exception):
            _record(remote, supersedes=prior, **args)
    assert _counts(db_session) == before
    assert _current_ids(db_session, client) == {prior}


def test_a_failure_after_the_insert_rolls_everything_back(
    db_session, remote, client, monkeypatch
):
    """Atomicity: if the review row fails after the new row and the link were
    written, nothing is stored and the prior stays current."""
    prior = _main_record(client, "the prior")

    def boom(*_a, **_k):
        raise RuntimeError("review insert failed")

    monkeypatch.setattr(decisions, "_add_remote_review", boom)
    before = _counts(db_session)
    with pytest.raises(Exception, match="review insert failed"):
        _record(remote, decision="new", supersedes=prior)
    assert _counts(db_session) == before
    assert _current_ids(db_session, client) == {prior}


# --- the race ---------------------------------------------------------------


def test_two_racing_supersedes_one_wins(db_session, client):
    prior = _main_record(client, "the prior")
    sc = client.resolve("acme/widget")
    errors: list[BaseException] = []

    def second():
        try:
            with session_scope() as s:
                decisions.remote_supersede_decision(
                    s, prior, sc["id"], sc["slug"], "second writer"
                )
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    with session_scope() as first:
        decisions.remote_supersede_decision(
            first, prior, sc["id"], sc["slug"], "first writer"
        )
        t = threading.Thread(target=second)
        t.start()
        time.sleep(0.5)
        # The second call is blocked on the prior's row lock.
        assert t.is_alive()
    t.join(timeout=10)
    assert not t.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], decisions.SupersedeRefusedError)
    assert "already superseded" in str(errors[0])
    db_session.expire_all()
    rows = db_session.scalars(select(Decision).where(Decision.supersedes_id == uuid.UUID(prior))).all()
    assert [d.decision for d in rows] == ["first writer"]
    assert db_session.scalar(select(func.count()).select_from(RemoteDecisionReview)) == 1


# --- interactions with the review state --------------------------------------


def test_rejecting_a_superseding_remote_decision_restores_the_prior(
    db_session, remote, client
):
    prior = _main_record(client, "Widgets use REST")
    out = _record(remote, decision="Widgets use gRPC", supersedes=prior)
    assert _current_ids(db_session, client) == {out["id"]}

    surface = build_main_surface(scope_client=client)
    anyio.run(surface.call_tool, "reject_remote_decision",
              {"decision_id": out["id"], "reason": "not decided"})
    db_session.expire_all()
    # The prior is the current leaf again on every read.
    assert _current_ids(db_session, client) == {prior}
    app = decisions.applicable_decisions(db_session, "acme/widget", client)
    assert [r["id"] for r in app["decisions"]] == [prior]
    hits = search.corpus_search(db_session, "widgets")["results"]
    assert [h["id"] for h in hits] == [prior]
    got = decisions.get_decision(db_session, prior)
    assert got["superseded_by"] is None
    # The rejected decision keeps its link for audit, served by id.
    rejected = decisions.get_decision(db_session, out["id"])
    assert rejected["rejected_remote"] is True and rejected["supersedes"] == prior
    # And the prior can be superseded again.
    again = _record(remote, decision="Widgets use GraphQL", supersedes=prior)
    assert _current_ids(db_session, client) == {again["id"]}


def test_superseding_an_unconfirmed_remote_prior(db_session, remote, client):
    a = _record(remote, decision="remote A")
    b = _record(remote, decision="remote B", supersedes=a["id"])
    assert _current_ids(db_session, client) == {b["id"]}
    db_session.expire_all()
    # Both stay under review; A's review is untouched by being superseded.
    assert db_session.get(RemoteDecisionReview, uuid.UUID(a["id"])).state == "unconfirmed"
    assert db_session.get(RemoteDecisionReview, uuid.UUID(b["id"])).state == "unconfirmed"
    # Rejecting the superseded A changes nothing current: B still stands.
    decisions.reject_remote_decision(db_session, a["id"])
    db_session.commit()
    assert _current_ids(db_session, client) == {b["id"]}
    # Rejecting B too leaves no current decision on the chain (both were
    # refused by the owner).
    decisions.reject_remote_decision(db_session, b["id"])
    db_session.commit()
    assert _current_ids(db_session, client) == set()


def test_rejecting_superseding_b_restores_unconfirmed_a(db_session, remote, client):
    a = _record(remote, decision="remote A")
    b = _record(remote, decision="remote B", supersedes=a["id"])
    decisions.reject_remote_decision(db_session, b["id"])
    db_session.commit()
    sc = client.resolve("acme/widget")
    rows = decisions.list_decisions(db_session, sc["id"], sc["slug"])["decisions"]
    assert [r["id"] for r in rows] == [a["id"]]
    assert rows[0]["unconfirmed_remote"] is True


# --- nearby -----------------------------------------------------------------


def test_nearby_lists_close_current_decisions_on_the_scope(db_session, remote, client):
    close = _main_record(client, "Widget packaging uses recycled cardboard")
    _main_record(client, "Deploys happen on Tuesdays")
    _main_record(client, "Packaging labels are printed in-house", scope="acme")
    out = _record(remote, decision="Widget packaging moves to recycled paper")
    ids = [r["id"] for r in out["nearby"]]
    assert ids[0] == close
    assert out["id"] not in ids
    row = out["nearby"][0]
    assert set(row) == {"id", "decision", "recorded_at"}
    assert row["decision"] == "Widget packaging uses recycled cardboard"
    # Exact scope only: the ancestor's decision is not listed.
    assert all(r["decision"] != "Packaging labels are printed in-house"
               for r in out["nearby"])


def test_nearby_excludes_the_superseded_prior_and_is_bounded(db_session, remote, client):
    for i in range(8):
        _main_record(client, f"Widget colour option {i} is allowed")
    prior = _main_record(client, "Widget colour default is blue")
    out = _record(remote, decision="Widget colour default is green",
                  supersedes=prior)
    ids = [r["id"] for r in out["nearby"]]
    assert len(ids) == search.NEARBY_LIMIT == 5
    assert prior not in ids and out["id"] not in ids
    assert len(json.dumps(out["nearby"])) < 2_000


def test_nearby_flags_unconfirmed_and_empty_when_nothing_matches(db_session, remote):
    a = _record(remote, decision="Widget gears are brass")
    out = _record(remote, decision="Widget gears are steel")
    assert out["nearby"] == [
        {"id": a["id"], "decision": "Widget gears are brass",
         "recorded_at": a["recorded_at"], "unconfirmed_remote": True}
    ]
    lone = _record(remote, decision="Zebra xylophone quokka", scope="other")
    assert lone["nearby"] == []


def test_nearby_failure_does_not_undo_the_write(db_session, remote, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("search down")

    monkeypatch.setattr(search, "nearby_decisions", boom)
    out = _record(remote, decision="still recorded")
    assert out["nearby"] == [] and "nearby search failed" in out["nearby_error"]
    assert _counts(db_session) == (1, 1)


# --- the main surface is unchanged -------------------------------------------


def test_main_supersede_still_allows_a_branch(db_session, client):
    """The main surface keeps its behavior: superseding an already-superseded
    decision makes a branch (the record-time leaf check is remote-only)."""
    prior = _main_record(client, "v1")
    with session_scope() as s:
        decisions.supersede_decision(s, prior, "v2a")
    with session_scope() as s:
        decisions.supersede_decision(s, prior, "v2b")
    assert len(_current_ids(db_session, client)) == 2
