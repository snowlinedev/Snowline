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


def _seed_rejected(decision_id, note="no") -> None:
    """Reject a decision the way a rejection still arrives since #386 (the
    reject tool is gone): a replicated `decision.remote_review_set` from a
    peer on the older code, or a row that predates the #386 migration."""
    with session_scope() as s:
        decisions.merge_remote_review(
            s, uuid.UUID(str(decision_id)), decisions.REVIEW_REJECTED, note=note
        )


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
    assert out["source"] == {"kind": "remote", "run_id": None}
    assert "unconfirmed_remote" not in out
    assert out["decision_full"] == "Widgets ship in green packaging"

    db_session.expire_all()
    new = db_session.get(Decision, uuid.UUID(out["id"]))
    assert str(new.supersedes_id) == prior["id"]
    assert new.rationale == f"new brand\n\n{REMOTE_DECISION_MARKER}"
    # Recorded exactly like any remote decision: marked remote, no review row.
    assert new.source_kind == "remote"
    assert db_session.get(RemoteDecisionReview, new.id) is None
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
    leaf goes out as `decision.superseded` (carrying `supersedes_id` and the
    `remote` source mark); no review event goes out any more (#386)."""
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
        "decision.recorded", "decision.superseded",
    ]
    assert rows[1].payload["payload"]["id"] == out["id"]
    assert rows[1].payload["payload"]["supersedes_id"] == prior
    assert rows[1].payload["payload"]["source"] == {"kind": "remote", "run_id": None}
    assert rows[0].payload["payload"]["source"] == {"kind": "typed", "run_id": None}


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
    _seed_rejected(prior["id"])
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
    """Atomicity: if the stream emit fails after the new row and the link were
    written, nothing is stored and the prior stays current."""
    from snowline_governance import replication_stream

    prior = _main_record(client, "the prior")

    def boom(*_a, **_k):
        raise RuntimeError("emit failed")

    monkeypatch.setattr(replication_stream, "emit", boom)
    before = _counts(db_session)
    with pytest.raises(Exception, match="emit failed"):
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
    assert db_session.scalar(select(func.count()).select_from(RemoteDecisionReview)) == 0


# --- interactions with the review state --------------------------------------


def test_rejecting_a_superseding_remote_decision_restores_the_prior(
    db_session, remote, client
):
    prior = _main_record(client, "Widgets use REST")
    out = _record(remote, decision="Widgets use gRPC", supersedes=prior)
    assert _current_ids(db_session, client) == {out["id"]}

    _seed_rejected(out["id"], "not decided")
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


def test_superseding_a_remote_prior(db_session, remote, client):
    a = _record(remote, decision="remote A")
    b = _record(remote, decision="remote B", supersedes=a["id"])
    assert _current_ids(db_session, client) == {b["id"]}
    db_session.expire_all()
    # Neither has a review row: both are in force with no confirm step.
    assert db_session.get(RemoteDecisionReview, uuid.UUID(a["id"])) is None
    assert db_session.get(RemoteDecisionReview, uuid.UUID(b["id"])) is None
    # A (pre-#386) rejection of the superseded A changes nothing current.
    _seed_rejected(a["id"])
    db_session.expire_all()
    assert _current_ids(db_session, client) == {b["id"]}
    # Rejecting B too leaves no current decision on the chain.
    _seed_rejected(b["id"])
    db_session.expire_all()
    assert _current_ids(db_session, client) == set()


def test_rejecting_superseding_b_restores_remote_a(db_session, remote, client):
    a = _record(remote, decision="remote A")
    b = _record(remote, decision="remote B", supersedes=a["id"])
    _seed_rejected(b["id"])
    db_session.expire_all()
    sc = client.resolve("acme/widget")
    rows = decisions.list_decisions(db_session, sc["id"], sc["slug"])["decisions"]
    assert [r["id"] for r in rows] == [a["id"]]
    assert rows[0]["source"] == {"kind": "remote", "run_id": None}
    assert "unconfirmed_remote" not in rows[0]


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


def test_nearby_lists_remote_decisions_plainly_and_empty_when_nothing_matches(
    db_session, remote
):
    a = _record(remote, decision="Widget gears are brass")
    out = _record(remote, decision="Widget gears are steel")
    assert out["nearby"] == [
        {"id": a["id"], "decision": "Widget gears are brass",
         "recorded_at": a["recorded_at"]}
    ]
    lone = _record(remote, decision="Zebra xylophone quokka", scope="other")
    assert lone["nearby"] == []


def test_nearby_failure_does_not_undo_the_write(db_session, remote, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("search down")

    monkeypatch.setattr(search, "nearby_decisions", boom)
    out = _record(remote, decision="still recorded")
    assert out["nearby"] == [] and "nearby search failed" in out["nearby_error"]
    assert _counts(db_session) == (1, 0)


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


# --- the full "counts as a superseder" rule (#373 review) --------------------


def _reject(client, decision_id):
    # Since #386 there is no reject tool; a rejection is a pre-#386 row or a
    # replicated one from a peer on the older code (see `_seed_rejected`).
    _seed_rejected(decision_id)


def _confirm(client, decision_id):
    # A replicated `confirmed` from an older peer: stores nothing (#386).
    with session_scope() as s:
        decisions.merge_remote_review(
            s, uuid.UUID(decision_id), decisions.REVIEW_CONFIRMED
        )


def _get(client, decision_id) -> dict:
    surface = build_main_surface(scope_client=client)
    return _result(anyio.run(surface.call_tool, "get_decision",
                             {"decision_id": decision_id}))


@pytest.mark.parametrize("confirm_c", [False, True])
def test_rejecting_the_middle_of_a_chain_keeps_the_prior_replaced(
    db_session, remote, client, confirm_c
):
    a = _main_record(client, "Widgets use REST")
    b = _record(remote, decision="Widgets use gRPC", supersedes=a)
    c = _record(remote, decision="Widgets use gRPC with TLS", supersedes=b["id"])
    if confirm_c:
        _confirm(client, c["id"])
    _reject(client, b["id"])
    db_session.expire_all()

    # A stays replaced; only C is current, on every read.
    assert _current_ids(db_session, client) == {c["id"]}
    app = decisions.applicable_decisions(db_session, "acme/widget", client)
    assert [r["id"] for r in app["decisions"]] == [c["id"]]
    hits = search.corpus_search(db_session, "widgets")["results"]
    assert [h["id"] for h in hits] == [c["id"]]
    assert _get(client, a)["superseded_by"] == b["id"]
    got_b = _get(client, b["id"])
    assert got_b["rejected_remote"] is True
    assert got_b["superseded_by"] == c["id"]

    # A cannot be superseded again; the refusal names the current one (C).
    msg = _refused(db_session, remote, "already superseded",
                   decision="Widgets use SOAP", supersedes=a)
    assert c["id"] in msg
    # Nor can the rejected B.
    _refused(db_session, remote, "rejected by the owner",
             decision="Widgets use SOAP", supersedes=b["id"])


def test_rejecting_the_last_of_a_chain_after_the_middle_restores_a(
    db_session, remote, client
):
    a = _main_record(client, "Widgets use REST")
    b = _record(remote, decision="Widgets use gRPC", supersedes=a)
    c = _record(remote, decision="Widgets use gRPC with TLS", supersedes=b["id"])
    _reject(client, b["id"])
    _reject(client, c["id"])
    db_session.expire_all()
    # Neither B nor C counts any more: A is current again.
    assert _current_ids(db_session, client) == {a}
    assert _get(client, a)["superseded_by"] is None
    assert _get(client, b["id"])["superseded_by"] is None
    again = _record(remote, decision="Widgets use GraphQL", supersedes=a)
    assert _current_ids(db_session, client) == {again["id"]}


def test_a_long_chain_of_rejections_counts_through_to_a_standing_head(
    db_session, remote, client
):
    """A <- B <- C <- D with B and C rejected and D standing: A stays
    replaced (the recursion reaches D)."""
    a = _main_record(client, "v1")
    b = _record(remote, decision="v2", supersedes=a)
    c = _record(remote, decision="v3", supersedes=b["id"])
    d = _record(remote, decision="v4", supersedes=c["id"])
    _reject(client, c["id"])
    _reject(client, b["id"])
    db_session.expire_all()
    assert _current_ids(db_session, client) == {d["id"]}
    _reject(client, d["id"])
    db_session.expire_all()
    assert _current_ids(db_session, client) == {a}


def test_a_rejected_superseder_does_not_settle_a_concurrent_pair(
    db_session, remote, client
):
    from snowline_governance import concurrence

    p = _main_record(client, "take A")
    q = _main_record(client, "take B")
    with session_scope() as s:
        concurrence.flag_pair(s, uuid.UUID(p), uuid.UUID(q))
    main = build_main_surface(scope_client=client)

    def open_pairs():
        return _result(anyio.run(main.call_tool, "unreconciled_decisions", {}))[
            "items_total"
        ]

    assert open_pairs() == 1
    r = _record(remote, decision="take A, refined", supersedes=p)
    assert open_pairs() == 0
    assert _get(client, p)["concurrent_with"] == []
    _reject(client, r["id"])
    # The reject brings the real conflict back.
    assert open_pairs() == 1
    assert [x["id"] for x in _get(client, p)["concurrent_with"]] == [q]


def test_reads_unchanged_when_nothing_is_rejected(db_session, client):
    """With no rejected rows the #373 rule is exactly the plain leaf filter:
    chains, branches and remote-but-unrejected superseders read as before."""
    from snowline_governance import branching
    from sqlalchemy import true

    remote = build_remote_surface(scope_client=client)
    a = _main_record(client, "v1")
    with session_scope() as s:
        b = decisions.supersede_decision(s, a, "v2")["id"]
    with session_scope() as s:
        decisions.supersede_decision(s, b, "v3 left")
        decisions.supersede_decision(s, b, "v3 right")
    r = _record(remote, decision="remote standalone")
    _record(remote, decision="remote over it", supersedes=r["id"])
    _main_record(client, "elsewhere", scope="acme")
    db_session.expire_all()

    plain = set(db_session.scalars(select(Decision.id).where(
        branching.leaf_filter(Decision.id, Decision.supersedes_id, true())
    )))
    ruled = set(db_session.scalars(select(Decision.id).where(
        decisions.current_leaf_filter(true())
    )))
    assert plain == ruled and len(ruled) == 4
    assert list(db_session.scalars(decisions.void_superseder_ids_subquery())) == []
    for d in db_session.scalars(select(Decision)):
        succ = db_session.scalars(
            select(Decision.id).where(Decision.supersedes_id == d.id)
            .order_by(Decision.recorded_at.desc(), Decision.id.desc())
        ).first()
        got = decisions.get_decision(db_session, str(d.id))
        assert got["superseded_by"] == (str(succ) if succ else None)


def test_other_full_id_spellings_are_accepted(db_session, remote, client):
    prior = _main_record(client, "the prior")
    out = _record(remote, decision="new", supersedes=prior.upper().replace("-", ""))
    assert out["replaced"]["id"] == prior
