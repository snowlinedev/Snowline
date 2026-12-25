"""Governance's replication APPLY half — the §10 acceptance criteria for §6
same-object convergence, §6.1 sibling flagging (including the non-inheriting
negative case), flag clearing, and the retryable-never-skip error posture
(replication-continuity, issue #79).

Structure: direct `apply(session, envelope)` tests for the domain semantics,
plus SDK `ingest_delivery` round-trips where the transaction/gate contract is
itself under test (no-echo, duplicate ACK, 503-then-park-then-reapply), plus
one HTTP pass through the real governance app's ingest route. DB-backed (skips
cleanly without Postgres); the scope service is the conftest stub.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import timedelta

import pytest
from snowline_plugin_sdk.replication import emit as sdk_emit
from snowline_plugin_sdk.replication import ingest as sdk_ingest
from snowline_plugin_sdk.replication.envelope import build_envelope, sign_body
from snowline_plugin_sdk.replication.models import (
    ReplicationInboundStream,
    ReplicationOutboxRow,
)
from sqlalchemy import func, select

from snowline_governance import artifacts, concurrence, decisions, graduation, shadow
from snowline_governance.contract import (
    EVENT_ARTIFACT_MATURITY_SET,
    EVENT_ARTIFACT_REGISTERED,
    EVENT_ARTIFACT_REVISED,
    EVENT_ARTIFACT_CODE_REFS_SET,
    EVENT_ARTIFACT_SUPERSEDED,
    EVENT_DECISION_MARKED_COMPATIBLE,
    EVENT_DECISION_RECORDED,
    EVENT_DECISION_SUPERSEDED,
    EVENT_SHADOW_BRANCH_ARCHIVED,
    EVENT_SHADOW_CITATION_ADDED,
    EVENT_SHADOW_CONVERSATION_APPENDED,
    EVENT_SHADOW_GRADUATED,
    EVENT_TYPES,
)
from snowline_governance import replication_stream
from snowline_governance.models import (
    Artifact,
    ArtifactVersion,
    Decision,
    ShadowConversationEvent,
    ShadowNode,
    ShadowNodeCitation,
)
from snowline_governance.replication_apply import build_apply
from snowline_governance.replication_stream import utcnow
from snowline_governance.scope_client import ScopeServiceError

SOURCE = "primary.governance"  # this instance
PEER = "roam.governance"  # the authoring peer
TREE = {"acme": None, "acme/widget": "acme", "acme/other": "acme"}
APPLY_LOG = "snowline.governance.replication_apply"


def _sid(slug: str) -> uuid.UUID:
    return uuid.uuid5(uuid.NAMESPACE_URL, f"scope:{slug}")


def _pair_outbound(session) -> dict:
    """This instance's outbound stream toward the peer — the stream whose
    outbox seqs `peer_seen` counts (§3.2 causal context)."""
    return sdk_emit.create_outbound_subscription(
        session,
        "http://roam.example/events/ingest",
        "stream-secret",
        sorted(EVENT_TYPES),
        epoch="e1",
        source_id=SOURCE,
        peer_source_id=PEER,
    )


def _envelope(event_type: str, payload: dict, *, seq: int = 1, peer_seen: int = 0):
    return build_envelope(
        event_type, payload, source_id=PEER, epoch="pe1", seq=seq,
        peer_seen=peer_seen,
    )


def _payload(**fields) -> dict:
    return {
        "event_id": str(uuid.uuid4()),
        "at": utcnow().isoformat(),
        **fields,
    }


def _decision_payload(
    scope: str = "acme/widget",
    decision: str = "peer decision",
    *,
    decision_id: str | None = None,
    supersedes_id: str | None = None,
) -> dict:
    return _payload(
        id=decision_id or str(uuid.uuid4()),
        scope_id=str(_sid(scope)),
        scope=scope,
        decision=decision,
        rationale=None,
        recorded_at=utcnow().isoformat(),
        supersedes_id=supersedes_id,
    )


@pytest.fixture()
def apply_fn(stub_scope_client):
    return build_apply(stub_scope_client(TREE))


# --- idempotent apply, identity preserved -------------------------------------


def test_decision_apply_preserves_identity_and_is_idempotent(db_session, apply_fn):
    p = _decision_payload(decision="use postgres")
    env = _envelope(EVENT_DECISION_RECORDED, p)
    apply_fn(db_session, env)
    apply_fn(db_session, env)  # §4 checklist 4: replay is a no-op

    rows = list(db_session.scalars(select(Decision)))
    assert len(rows) == 1
    assert str(rows[0].id) == p["id"]  # authoring UUID preserved
    assert rows[0].scope_slug == "acme/widget"
    assert rows[0].decision == "use postgres"


def test_losing_superseded_event_is_applied_never_skipped(db_session, apply_fn):
    """§6: 'X superseded by A here and by B there' takes BOTH paths — B's
    append half survives as a second superseding leaf (branching DAG; the
    store converges mechanically), AND §6.1 flags A-vs-B for review."""
    _pair_outbound(db_session)
    x = decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "X"
    )
    a = decisions.supersede_decision(db_session, x["id"], "A supersedes X")

    b_payload = _decision_payload(decision="B supersedes X", supersedes_id=x["id"])
    apply_fn(
        db_session, _envelope(EVENT_DECISION_SUPERSEDED, b_payload, peer_seen=0)
    )

    b_row = db_session.get(Decision, uuid.UUID(b_payload["id"]))
    assert b_row is not None  # applied, never skipped
    assert str(b_row.supersedes_id) == x["id"]
    # Both superseders stand as leaves — and the pair is flagged (§6.1).
    assert concurrence.concurrent_with(db_session, uuid.UUID(a["id"])) == [
        {"id": b_payload["id"], "compatible": False}
    ]


# --- §6.1 concurrent-sibling detection -----------------------------------------


def test_siblings_flagged_in_same_scope(db_session, apply_fn):
    _pair_outbound(db_session)
    local = decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "local take"
    )
    incoming = _decision_payload(scope="acme/widget", decision="peer take")
    apply_fn(db_session, _envelope(EVENT_DECISION_RECORDED, incoming, peer_seen=0))

    view = concurrence.unreconciled_pairs(db_session)
    assert view["items_total"] == 1
    flagged = {d["id"] for d in view["pairs"][0]["decisions"]}
    assert flagged == {local["id"], incoming["id"]}
    # Markers surface on BOTH decisions' full reads.
    assert decisions.get_decision(db_session, local["id"])["concurrent_with"] == [
        {"id": incoming["id"], "compatible": False}
    ]
    assert decisions.get_decision(db_session, incoming["id"])[
        "concurrent_with"
    ] == [{"id": local["id"], "compatible": False}]


def test_siblings_flagged_along_the_applicability_chain_both_directions(
    db_session, apply_fn
):
    """A parent-scope decision governs descendants, so the collision surface is
    the ancestors-until-isolated chain in EITHER direction."""
    _pair_outbound(db_session)
    # Local decision at the PARENT scope; incoming at the child.
    parent = decisions.record_decision(db_session, "acme", _sid("acme"), "org rule")
    child_in = _decision_payload(scope="acme/widget")
    apply_fn(db_session, _envelope(EVENT_DECISION_RECORDED, child_in, peer_seen=0))
    assert concurrence.concurrent_with(db_session, uuid.UUID(parent["id"])) == [
        {"id": child_in["id"], "compatible": False}
    ]

    # Local decision at the CHILD scope; incoming at the parent (seq 2).
    child_local = decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "widget rule"
    )
    parent_in = _decision_payload(scope="acme")
    apply_fn(
        db_session,
        _envelope(EVENT_DECISION_RECORDED, parent_in, seq=2, peer_seen=0),
    )
    assert parent_in["id"] in {
        e["id"]
        for e in concurrence.concurrent_with(
            db_session, uuid.UUID(child_local["id"])
        )
    }


def test_non_inheriting_sibling_scopes_are_not_flagged(db_session, apply_fn):
    """The §10 NEGATIVE case: distinct scopes that merely share an ancestor
    (`acme/widget` vs `acme/other`) do not inherit each other's governance —
    concurrent decisions there are NOT flagged."""
    _pair_outbound(db_session)
    decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "widget take"
    )
    incoming = _decision_payload(scope="acme/other")
    apply_fn(db_session, _envelope(EVENT_DECISION_RECORDED, incoming, peer_seen=0))
    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 0


def test_isolated_scope_blocks_chain_collision(db_session, stub_scope_client):
    """An `isolated` child halts inheritance from above — a concurrent pair
    (parent scope vs isolated child) does not collide."""
    apply_fn = build_apply(stub_scope_client(TREE, isolated={"acme/widget"}))
    _pair_outbound(db_session)
    decisions.record_decision(db_session, "acme", _sid("acme"), "org rule")
    incoming = _decision_payload(scope="acme/widget")
    apply_fn(db_session, _envelope(EVENT_DECISION_RECORDED, incoming, peer_seen=0))
    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 0


def test_peer_seen_makes_sequential_decisions_unflagged(db_session, apply_fn):
    """Causality, not clocks: a peer decision authored AFTER applying my seq 1
    (peer_seen=1) is sequential with it — same scope, no flag."""
    _pair_outbound(db_session)
    decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "local take"
    )
    incoming = _decision_payload(scope="acme/widget")
    apply_fn(db_session, _envelope(EVENT_DECISION_RECORDED, incoming, peer_seen=1))
    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 0


def test_flag_clears_via_local_supersession(db_session, apply_fn):
    """Reconciliation is ordinary governance: superseding either member makes
    the pair reconciled — derived state, no marker write."""
    _pair_outbound(db_session)
    local = decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "local take"
    )
    incoming = _decision_payload(scope="acme/widget")
    apply_fn(db_session, _envelope(EVENT_DECISION_RECORDED, incoming, peer_seen=0))
    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 1

    decisions.supersede_decision(
        db_session, incoming["id"], "merged: local take stands"
    )
    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 0
    assert (
        decisions.get_decision(db_session, local["id"])["concurrent_with"] == []
    )


def test_flag_clears_when_the_supersession_arrives_as_an_event(
    db_session, apply_fn
):
    """The OTHER side of §10's flag clearing: the reconciling supersession is a
    normal event — applying it clears the flag here too (both sides converge
    from events alone)."""
    _pair_outbound(db_session)
    decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "local take"
    )
    incoming = _decision_payload(scope="acme/widget")
    apply_fn(db_session, _envelope(EVENT_DECISION_RECORDED, incoming, peer_seen=0))
    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 1

    # The peer reconciles after heal (it has applied my seq 1 → peer_seen=1),
    # superseding its own member of the pair.
    fix = _decision_payload(
        scope="acme/widget",
        decision="merged: local take stands",
        supersedes_id=incoming["id"],
    )
    apply_fn(
        db_session, _envelope(EVENT_DECISION_SUPERSEDED, fix, seq=2, peer_seen=1)
    )
    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 0


# --- §6.1 explicit compatibility marking (#97) ---------------------------------


def _flag_a_pair(db_session, apply_fn) -> tuple[dict, dict]:
    """Detect one concurrent pair the standard way; return (local, incoming)."""
    _pair_outbound(db_session)
    local = decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "local take"
    )
    incoming = _decision_payload(scope="acme/widget", decision="peer take")
    apply_fn(db_session, _envelope(EVENT_DECISION_RECORDED, incoming, peer_seen=0))
    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 1
    return local, incoming


def _marked_compatible_payload(lo, hi, *, at=None) -> dict:
    return _payload(
        decision_id=str(lo),
        concurrent_with_id=str(hi),
        actor="peer",
        marked_compatible_at=(at or utcnow()).isoformat(),
    )


def test_mark_compatible_clears_the_flag_and_keeps_both_decisions(
    db_session, apply_fn
):
    """§6.1's second reconciliation path (#97): marking a flagged pair compatible
    drops it from the unreconciled view while BOTH decisions stay active leaves —
    and `concurrent_with` still EXPOSES the pair, now `compatible=True` (the
    marker is history, not a disappearance)."""
    local, incoming = _flag_a_pair(db_session, apply_fn)

    decisions.mark_decisions_compatible(db_session, local["id"], incoming["id"])

    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 0
    # Both decisions are still active leaves — nothing superseded.
    assert decisions.get_decision(db_session, local["id"])["superseded_by"] is None
    assert (
        decisions.get_decision(db_session, incoming["id"])["superseded_by"] is None
    )
    # The pair still surfaces on both full reads, flagged compatible.
    assert decisions.get_decision(db_session, local["id"])["concurrent_with"] == [
        {"id": incoming["id"], "compatible": True}
    ]
    assert decisions.get_decision(db_session, incoming["id"])[
        "concurrent_with"
    ] == [{"id": local["id"], "compatible": True}]


def test_mark_compatible_is_idempotent_and_order_independent(db_session, apply_fn):
    """Re-marking (arguments in EITHER order — normalization collapses them to the
    same pair) is a no-op that keeps the first stamp; the judgment is permanent."""
    local, incoming = _flag_a_pair(db_session, apply_fn)
    lo, hi = sorted([uuid.UUID(local["id"]), uuid.UUID(incoming["id"])])
    decisions.mark_decisions_compatible(db_session, local["id"], incoming["id"])
    row = concurrence.get_pair(db_session, lo, hi)
    stamp = row.marked_compatible_at
    # Re-mark with the arguments SWAPPED.
    decisions.mark_decisions_compatible(db_session, incoming["id"], local["id"])
    db_session.refresh(row)
    assert row.marked_compatible_at == stamp
    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 0


def test_mark_compatible_rejects_an_unflagged_pair(db_session):
    """You can only judge a pair detection surfaced — an unflagged pair raises
    clearly instead of inventing a marker row."""
    a = decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "a"
    )
    b = decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "b"
    )
    with pytest.raises(decisions.PairNotConcurrentError):
        decisions.mark_decisions_compatible(db_session, a["id"], b["id"])


def test_marked_compatible_event_upserts_before_detection(db_session, apply_fn):
    """The mark can arrive BEFORE this side has detected the pair itself (the peer
    decision / its detection still in flight). Apply UPSERTS the concurrence row,
    and the LATER detection tolerates the pre-existing row (no clobber) — the pair
    is compatible on both paths, order-independent."""
    _pair_outbound(db_session)
    local = decisions.record_decision(
        db_session, "acme/widget", _sid("acme/widget"), "local take"
    )
    incoming = _decision_payload(scope="acme/widget", decision="peer take")
    lo, hi = sorted([uuid.UUID(local["id"]), uuid.UUID(incoming["id"])])

    # The mark arrives FIRST — before the peer decision even applies here.
    apply_fn(
        db_session,
        _envelope(
            EVENT_DECISION_MARKED_COMPATIBLE,
            _marked_compatible_payload(lo, hi),
            peer_seen=0,
        ),
    )
    row = concurrence.get_pair(db_session, lo, hi)
    assert row is not None and row.marked_compatible_at is not None

    # Now the peer decision arrives and detection runs — it must TOLERATE the
    # pre-existing row, leaving the pair compatible / off-view.
    apply_fn(
        db_session,
        _envelope(EVENT_DECISION_RECORDED, incoming, seq=2, peer_seen=0),
    )
    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 0
    assert decisions.get_decision(db_session, local["id"])["concurrent_with"] == [
        {"id": incoming["id"], "compatible": True}
    ]


def test_marked_compatible_apply_keeps_earliest_stamp_and_is_idempotent(
    db_session, apply_fn
):
    """Convergence: out-of-order / redelivered marks converge to the EARLIEST
    stamp — the judgment is a permanent fact with no clock or tiebreak."""
    local, incoming = _flag_a_pair(db_session, apply_fn)
    lo, hi = sorted([uuid.UUID(local["id"]), uuid.UUID(incoming["id"])])
    early = utcnow() - timedelta(hours=1)
    late_mark = _marked_compatible_payload(lo, hi)  # ~now
    early_mark = _marked_compatible_payload(lo, hi, at=early)

    # Apply the LATER mark first, then the EARLIER one (out of order).
    apply_fn(
        db_session,
        _envelope(EVENT_DECISION_MARKED_COMPATIBLE, late_mark, seq=2, peer_seen=0),
    )
    apply_fn(
        db_session,
        _envelope(EVENT_DECISION_MARKED_COMPATIBLE, early_mark, seq=3, peer_seen=0),
    )
    row = concurrence.get_pair(db_session, lo, hi)
    assert row.marked_compatible_at == early

    # Redelivery of the later mark does not move the earliest stamp.
    apply_fn(
        db_session,
        _envelope(EVENT_DECISION_MARKED_COMPATIBLE, late_mark, seq=2, peer_seen=0),
    )
    db_session.refresh(row)
    assert row.marked_compatible_at == early
    assert concurrence.unreconciled_pairs(db_session)["items_total"] == 0


# --- retryable errors: never a silent skip --------------------------------------


class _OutageScopeClient:
    def resolve(self, slug: str):
        raise ScopeServiceError("platform scope service unreachable (test)")

    def ancestors(self, slug: str):
        raise ScopeServiceError("platform scope service unreachable (test)")


def _ingest(session, apply_fn, envelope: dict, secret: str, park_after=None):
    body = json.dumps(envelope).encode()
    return sdk_ingest.ingest_delivery(
        session,
        body,
        f"sha256={sign_body(secret, body)}",
        apply_fn,
        park_after=park_after,
    )


def test_scope_outage_is_retryable_then_parks_then_reapplies(
    migrated_db, clean_db, stub_scope_client
):
    """§6.1/§8.1: a scope-service outage during detection is a BOUNDED
    RETRYABLE apply error — 503s (nothing applied, gate pinned), parks loudly
    at the bound (gate advances, applied frontier pins), and the parked event
    re-applies successfully once the platform is back — never a silent skip of
    detection."""
    from snowline_governance.db import session_scope

    with session_scope() as s:
        _pair_outbound(s)
        decisions.record_decision(
            s, "acme/widget", _sid("acme/widget"), "local take"
        )
        secret = sdk_ingest.register_inbound_stream(s, PEER, "pe1")["secret"]

    incoming = _decision_payload(scope="acme/widget")
    envelope = _envelope(EVENT_DECISION_RECORDED, incoming, peer_seen=0)
    broken = build_apply(_OutageScopeClient())

    # Attempt 1: retryable (503) — the failed apply rolled back, gate pinned.
    with session_scope() as s:
        status, body = _ingest(s, broken, envelope, secret, park_after=2)
        assert (status, body["status"]) == (503, "retry")
    with session_scope() as s:
        assert s.get(Decision, uuid.UUID(incoming["id"])) is None
        stream = s.get(ReplicationInboundStream, (PEER, "pe1"))
        assert (stream.gate_seq, stream.applied_seq) == (0, 0)

    # Attempt 2 hits the bound: PARKED — ACKs, gate advances, frontier pins.
    with session_scope() as s:
        status, body = _ingest(s, broken, envelope, secret, park_after=2)
        assert (status, body["status"]) == (200, "parked")
    with session_scope() as s:
        stream = s.get(ReplicationInboundStream, (PEER, "pe1"))
        assert (stream.gate_seq, stream.applied_seq) == (1, 0)
        assert s.get(Decision, uuid.UUID(incoming["id"])) is None

    # Cause fixed (platform back): re-apply from the park — the decision lands
    # AND detection runs (the flag appears), frontier unpins.
    working = build_apply(stub_scope_client(TREE))
    with session_scope() as s:
        sdk_ingest.reapply_parked(s, PEER, "pe1", 1, working)
    with session_scope() as s:
        assert s.get(Decision, uuid.UUID(incoming["id"])) is not None
        assert concurrence.unreconciled_pairs(s)["items_total"] == 1
        stream = s.get(ReplicationInboundStream, (PEER, "pe1"))
        assert stream.applied_seq == 1


def test_backfill_branch_collision_parks_now_live_stays_retryable(db_session, apply_fn):
    """Review of #98 (L4): a same-(scope, name) shadow branch authored on BOTH
    sides across a partition is a PERMANENT collision on a backfill stream —
    the other side's branch pre-dates pairing and never goes away — so apply
    parks NOW instead of stalling the union for the whole retry bound. A live
    stream keeps the ordinary retryable posture (§8)."""
    from sqlalchemy.exc import IntegrityError

    _pair_outbound(db_session)
    scope, sid = "acme/widget", _sid("acme/widget")
    shadow.create_branch(db_session, scope, sid, "line-a")
    db_session.flush()
    payload = _payload(
        id=str(uuid.uuid4()),
        scope_id=str(uuid.uuid4()),
        scope=scope,
        name="line-a",
        narrative_notes=None,
        created_at=utcnow().isoformat(),
    )
    backfilled = build_envelope(
        "shadow.branch_created", payload, source_id=f"{PEER}#backfill",
        epoch="bf1", seq=1, peer_seen=0,
    )
    with pytest.raises(sdk_ingest.ParkNow, match="permanent collision"):
        apply_fn(db_session, backfilled)
    db_session.rollback()  # the park path's rollback discipline (also the test's branch)
    _pair_outbound(db_session)
    shadow.create_branch(db_session, scope, sid, "line-a")
    db_session.flush()
    with pytest.raises(IntegrityError):
        apply_fn(db_session, _envelope("shadow.branch_created", payload))
    db_session.rollback()


def test_unknown_scope_slug_is_retryable(db_session, apply_fn):
    """§8: a branch in a scope this instance doesn't know yet raises (ordinary
    scope-stream lag self-heals on redelivery) — never half-applies."""
    payload = _payload(
        id=str(uuid.uuid4()),
        scope_id=str(uuid.uuid4()),
        scope="acme/unknown",
        name="line-x",
        narrative_notes=None,
        created_at=utcnow().isoformat(),
    )
    with pytest.raises(ValueError, match="unknown scope slug"):
        apply_fn(db_session, _envelope("shadow.branch_created", payload))


def test_unknown_event_type_is_retryable(db_session, apply_fn):
    with pytest.raises(ValueError, match="unknown replicated event type"):
        apply_fn(db_session, _envelope("governance.future_thing", _payload()))


def test_decision_event_in_unknown_scope_is_retryable(db_session, apply_fn):
    """§8 for decision events too: the gate cannot ride the §6.1 ancestors
    walk (which only runs when concurrent candidates exist — here there are
    none), so an unpaired/common-case decision in a not-yet-replicated scope
    must STILL raise instead of applying ungated."""
    incoming = _decision_payload(scope="acme/unknown")
    with pytest.raises(ValueError, match="unknown scope slug"):
        apply_fn(db_session, _envelope(EVENT_DECISION_RECORDED, incoming))
    assert db_session.get(Decision, uuid.UUID(incoming["id"])) is None


# --- SDK round-trip: no echo, duplicate ACK, HTTP route ---------------------------


def test_ingest_roundtrip_no_echo_and_duplicate_ack(migrated_db, clean_db, stub_scope_client):
    """§10: an applied event never re-emits (the paired outbound stream's
    outbox stays quiet), and redelivery is a watermark duplicate ACK applied
    exactly once."""
    from snowline_governance.db import session_scope

    with session_scope() as s:
        _pair_outbound(s)  # a live outbound stream an echo WOULD land on
        secret = sdk_ingest.register_inbound_stream(s, PEER, "pe1")["secret"]

    apply_fn = build_apply(stub_scope_client(TREE))
    incoming = _decision_payload()
    envelope = _envelope(EVENT_DECISION_RECORDED, incoming)

    with session_scope() as s:
        status, body = _ingest(s, apply_fn, envelope, secret)
        assert (status, body["status"]) == (200, "applied")
    with session_scope() as s:
        assert s.get(Decision, uuid.UUID(incoming["id"])) is not None
        assert list(s.scalars(select(ReplicationOutboxRow))) == []  # NO ECHO

    with session_scope() as s:  # redelivery: duplicate no-op ACK
        status, body = _ingest(s, apply_fn, envelope, secret)
        assert (status, body["status"]) == (200, "duplicate")
    with session_scope() as s:
        assert len(list(s.scalars(select(Decision)))) == 1


def test_http_ingest_through_the_governance_app(migrated_db, clean_db, stub_scope_client, monkeypatch):
    """The wired surface: the SDK router in `create_app` serves the manifest's
    `/events/ingest` over governance's own session_scope — one signed delivery
    lands, from a trusted (loopback) peer."""
    import anyio
    import httpx

    from snowline_governance.app import create_app
    from snowline_governance.db import session_scope

    monkeypatch.setenv("SNOWLINE_WEBHOOK_DISABLED", "1")
    app = create_app(
        scope_client=stub_scope_client(TREE),
        migrate_on_startup=False,
        register_on_startup=False,
    )
    with session_scope() as s:
        secret = sdk_ingest.register_inbound_stream(s, PEER, "pe1")["secret"]

    incoming = _decision_payload()
    body = json.dumps(_envelope(EVENT_DECISION_RECORDED, incoming)).encode()

    async def deliver() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 4242))
        async with httpx.AsyncClient(
            transport=transport, base_url="http://gov"
        ) as client:
            return await client.post(
                "/events/ingest",
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Snowline-Signature": f"sha256={sign_body(secret, body)}",
                },
            )

    resp = anyio.run(deliver)
    assert resp.status_code == 200
    assert resp.json()["status"] == "applied"
    with session_scope() as s:
        assert s.get(Decision, uuid.UUID(incoming["id"])) is not None


# --- §6 same-object LWW ----------------------------------------------------------


def test_lww_incoming_older_write_loses_and_is_logged(db_session, apply_fn, caplog):
    """§10 same-object convergence, this side's half: the local write is newer
    → the incoming (older) mutation yields, at WARNING with both event ids."""
    art = artifacts.register_artifact(db_session, body="# spec")
    artifacts.set_maturity(db_session, art["id"], "stable")  # local, newer

    older = _payload(artifact_id=art["id"], maturity="draft")
    older["at"] = (utcnow() - timedelta(minutes=5)).isoformat()
    with caplog.at_level(logging.WARNING, logger=APPLY_LOG):
        apply_fn(db_session, _envelope(EVENT_ARTIFACT_MATURITY_SET, older))

    assert artifacts.get_artifact(db_session, art["id"])["maturity"] == "stable"
    conflict_logs = [r for r in caplog.records if "resolved by LWW" in r.message]
    assert len(conflict_logs) == 1
    logged = conflict_logs[0].getMessage()
    assert older["event_id"] in logged  # the losing event id…
    # …and the winning (register) event id — the local set_maturity write.
    from snowline_governance.models import LwwRegister

    reg = db_session.get(LwwRegister, ("artifact", uuid.UUID(art["id"]), "maturity"))
    assert reg.event_ref in logged


def test_lww_incoming_newer_write_wins(db_session, apply_fn):
    art = artifacts.register_artifact(db_session, body="# spec")
    artifacts.set_maturity(db_session, art["id"], "exploratory")

    newer = _payload(artifact_id=art["id"], maturity="stable")
    newer["at"] = (utcnow() + timedelta(minutes=5)).isoformat()
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_MATURITY_SET, newer))
    assert artifacts.get_artifact(db_session, art["id"])["maturity"] == "stable"


def test_lww_is_order_independent(db_session, apply_fn):
    """The §6 pure-function property: two conflicting register writes converge
    to the SAME winner whichever order they apply in (two fresh objects, same
    two coordinates, opposite orders)."""
    t1 = (utcnow() - timedelta(minutes=10)).isoformat()
    t2 = (utcnow() - timedelta(minutes=5)).isoformat()

    def events_for(artifact_id: str):
        older = _payload(artifact_id=artifact_id, maturity="draft")
        older["at"] = t1
        newer = _payload(artifact_id=artifact_id, maturity="stable")
        newer["at"] = t2
        return older, newer

    a1 = artifacts.register_artifact(db_session, body="# a1")
    older, newer = events_for(a1["id"])
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_MATURITY_SET, older, seq=1))
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_MATURITY_SET, newer, seq=2))

    a2 = artifacts.register_artifact(db_session, body="# a2")
    older, newer = events_for(a2["id"])
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_MATURITY_SET, newer, seq=3))
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_MATURITY_SET, older, seq=4))

    assert artifacts.get_artifact(db_session, a1["id"])["maturity"] == "stable"
    assert artifacts.get_artifact(db_session, a2["id"])["maturity"] == "stable"


def test_lww_source_id_tiebreak_is_deterministic(db_session, apply_fn):
    """Equal timestamps (a skewed race): the `source_id` tiebreak still picks
    one winner — the same one on both sides."""
    art = artifacts.register_artifact(db_session, body="# spec")
    at = utcnow().isoformat()
    # The local register write is from "governance"; PEER ("roam.governance")
    # sorts HIGHER, so at an exactly-equal timestamp the peer's write wins.
    from snowline_governance.models import LwwRegister
    from snowline_governance.replication_stream import parse_at, record_register

    record_register(
        db_session, "artifact", uuid.UUID(art["id"]), "maturity",
        at=parse_at(at), source="governance", event_ref=str(uuid.uuid4()),
    )
    incoming = _payload(artifact_id=art["id"], maturity="stable")
    incoming["at"] = at
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_MATURITY_SET, incoming))
    assert artifacts.get_artifact(db_session, art["id"])["maturity"] == "stable"
    reg = db_session.get(LwwRegister, ("artifact", uuid.UUID(art["id"]), "maturity"))
    assert reg.source_id == PEER


def test_lww_winning_concurrent_override_logs_warning_with_both_event_ids(
    db_session, apply_fn, caplog
):
    """The WINNING side of a §6 conflict also logs: the incoming event beats a
    local register write its author had NOT applied (genuine concurrency, read
    off peer_seen against the outbox) — WARNING with both event ids. A
    SEQUENTIAL cross-source follow-up (peer_seen past the local write) stays
    quiet: no false conflict noise."""
    from snowline_governance.models import LwwRegister

    _pair_outbound(db_session)
    art = artifacts.register_artifact(db_session, body="# spec")
    artifacts.set_maturity(db_session, art["id"], "exploratory")  # on the stream
    local_ref = db_session.get(
        LwwRegister, ("artifact", uuid.UUID(art["id"]), "maturity")
    ).event_ref

    newer = _payload(artifact_id=art["id"], maturity="stable")
    newer["at"] = (utcnow() + timedelta(minutes=5)).isoformat()
    with caplog.at_level(logging.WARNING, logger=APPLY_LOG):
        apply_fn(
            db_session,
            _envelope(EVENT_ARTIFACT_MATURITY_SET, newer, peer_seen=0),
        )
    assert artifacts.get_artifact(db_session, art["id"])["maturity"] == "stable"
    won = [
        r.getMessage()
        for r in caplog.records
        if "WON over concurrent" in r.getMessage()
    ]
    assert len(won) == 1
    assert newer["event_id"] in won[0]
    assert local_ref in won[0]

    # The quiet path: a fresh artifact's local write that the peer HAS applied
    # (peer_seen at my stream head) — the peer's later overwrite is ordinary
    # sequential LWW, not a conflict.
    caplog.clear()
    art2 = artifacts.register_artifact(db_session, body="# spec2")
    artifacts.set_maturity(db_session, art2["id"], "exploratory")
    head = db_session.scalar(select(func.max(ReplicationOutboxRow.seq))) or 0
    follow = _payload(artifact_id=art2["id"], maturity="stable")
    follow["at"] = (utcnow() + timedelta(minutes=10)).isoformat()
    with caplog.at_level(logging.WARNING, logger=APPLY_LOG):
        apply_fn(
            db_session,
            _envelope(EVENT_ARTIFACT_MATURITY_SET, follow, seq=2, peer_seen=head),
        )
    assert artifacts.get_artifact(db_session, art2["id"])["maturity"] == "stable"
    assert not [
        r for r in caplog.records if "resolved by LWW" in r.getMessage()
    ]


def test_superseded_by_is_deterministic_on_a_branched_dag(db_session, apply_fn):
    """Two superseders of one decision is a PERMANENT state after a §6 race —
    the scalar `superseded_by` must pick the same child on both converged
    stores (newest recorded_at, id-tiebroken), not scan order."""
    _pair_outbound(db_session)
    x = decisions.record_decision(db_session, "acme/widget", _sid("acme/widget"), "X")
    a = decisions.supersede_decision(db_session, x["id"], "A supersedes X")

    b = _decision_payload(decision="B supersedes X", supersedes_id=x["id"])
    b["recorded_at"] = (utcnow() - timedelta(hours=1)).isoformat()  # older child
    apply_fn(db_session, _envelope(EVENT_DECISION_SUPERSEDED, b, peer_seen=0))

    # A is the newest superseder — the deterministic pick, regardless of which
    # child applied first; B still surfaces via concurrent_with.
    got = decisions.get_decision(db_session, x["id"])
    assert got["superseded_by"] == a["id"]


def test_concurrent_double_graduation_resolves_by_lww_append_survives(
    db_session, apply_fn, caplog
):
    """Both sides graduate the SAME node across a partition: the node's
    pointer resolves by LWW, and the losing side's graduated decision is
    applied-then-overridden — its row and provenance stamps survive; only the
    contested pointer yields. WARNING carries both event ids."""
    _pair_outbound(db_session)
    scope, sid = "acme/widget", _sid("acme/widget")
    shadow.create_branch(db_session, scope, sid, "line-a")
    node = shadow.add_node(db_session, scope, "line-a", "spec it")
    grad = graduation.graduate_node(db_session, node["id"])  # local, newer

    # The peer's competing graduation, authored EARLIER in the partition:
    # its decision event first (append), then its stamp (the contested write).
    peer_decision = _decision_payload(decision="peer graduation")
    peer_decision["at"] = (utcnow() - timedelta(minutes=5)).isoformat()
    apply_fn(
        db_session, _envelope(EVENT_DECISION_RECORDED, peer_decision, seq=1)
    )
    stamp = _payload(
        decision_id=peer_decision["id"],
        node_id=node["id"],
        label=f"{scope}:line-a",
        kind=None,
    )
    stamp["at"] = (utcnow() - timedelta(minutes=5)).isoformat()
    with caplog.at_level(logging.WARNING, logger=APPLY_LOG):
        apply_fn(db_session, _envelope(EVENT_SHADOW_GRADUATED, stamp, seq=2))

    # The contested pointer kept the newer (local) graduation…
    node_row = db_session.get(ShadowNode, uuid.UUID(node["id"]))
    assert str(node_row.graduated_decision_id) == grad["decision_id"]
    # …but the peer's decision survived WITH its provenance stamps (the
    # applied-then-overridden append half).
    peer_row = db_session.get(Decision, uuid.UUID(peer_decision["id"]))
    assert peer_row.shadow_origin_node_id == node["id"]
    assert peer_row.shadow_origin_label == f"{scope}:line-a"
    assert any("resolved by LWW" in r.message for r in caplog.records)


# --- the rest of the write surface: convergence semantics -------------------------


def test_conversation_apply_reallocates_seq_and_bypasses_archive_guard(
    db_session, apply_fn
):
    """A replicated message lands with a locally-allocated seq (the set
    converges; seq is presentation-local), is idempotent by id, and is applied
    even on an archived branch — authored before its author saw the archive,
    applied, never skipped."""
    scope, sid = "acme/widget", _sid("acme/widget")
    branch = shadow.create_branch(db_session, scope, sid, "line-a")
    shadow.add_message(db_session, branch["id"], "local one", "agent")
    shadow.archive_branch(db_session, scope, "line-a")

    incoming = _payload(
        id=str(uuid.uuid4()),
        branch_id=branch["id"],
        kind="message",
        payload={"author": "human", "markdown": "typed on the spoke"},
        created_at=utcnow().isoformat(),
    )
    env = _envelope(EVENT_SHADOW_CONVERSATION_APPENDED, incoming)
    apply_fn(db_session, env)
    apply_fn(db_session, env)  # idempotent

    rows = list(
        db_session.scalars(
            select(ShadowConversationEvent).order_by(ShadowConversationEvent.seq)
        )
    )
    assert [r.seq for r in rows] == [1, 2]  # re-allocated after the local one
    assert str(rows[-1].id) == incoming["id"]


def test_branch_archive_converges_to_the_earliest_archival(db_session, apply_fn):
    scope, sid = "acme/widget", _sid("acme/widget")
    branch = shadow.create_branch(db_session, scope, sid, "line-a")
    archived = shadow.archive_branch(db_session, scope, "line-a")

    earlier = (utcnow() - timedelta(hours=1)).replace(microsecond=0)
    incoming = _payload(branch_id=branch["id"], archived_at=earlier.isoformat())
    apply_fn(db_session, _envelope(EVENT_SHADOW_BRANCH_ARCHIVED, incoming))
    got = shadow.get_branch(db_session, scope, "line-a")
    assert got["archived_at"] == earlier.isoformat()  # min() — deterministic
    assert got["archived_at"] < archived["archived_at"]

    later = _payload(
        branch_id=branch["id"],
        archived_at=(utcnow() + timedelta(hours=1)).isoformat(),
    )
    apply_fn(db_session, _envelope(EVENT_SHADOW_BRANCH_ARCHIVED, later))
    assert (
        shadow.get_branch(db_session, scope, "line-a")["archived_at"]
        == earlier.isoformat()
    )


def test_citation_apply_dedupes_on_the_edge(db_session, apply_fn):
    """The same (node → target) edge authored on both sides converges on ONE
    edge (the row id is display-only); a distinct edge still applies."""
    scope, sid = "acme/widget", _sid("acme/widget")
    dec = decisions.record_decision(db_session, scope, sid, "use postgres")
    dec2 = decisions.record_decision(db_session, scope, sid, "use uv")
    shadow.create_branch(db_session, scope, sid, "line-a")
    node = shadow.add_node(db_session, scope, "line-a", "spec it")
    shadow.add_citation(db_session, node["id"], cited_decision_id=dec["id"])

    same_edge = _payload(
        id=str(uuid.uuid4()),
        node_id=node["id"],
        cited_node_id=None,
        cited_decision_id=dec["id"],
        created_at=utcnow().isoformat(),
    )
    apply_fn(db_session, _envelope(EVENT_SHADOW_CITATION_ADDED, same_edge))
    assert len(shadow.list_citations(db_session, node["id"])) == 1

    other_edge = _payload(
        id=str(uuid.uuid4()),
        node_id=node["id"],
        cited_node_id=None,
        cited_decision_id=dec2["id"],
        created_at=utcnow().isoformat(),
    )
    apply_fn(db_session, _envelope(EVENT_SHADOW_CITATION_ADDED, other_edge, seq=2))
    citations = shadow.list_citations(db_session, node["id"])
    assert len(citations) == 2
    assert str(
        db_session.get(ShadowNodeCitation, uuid.UUID(other_edge["id"])).id
    ) == other_edge["id"]  # a NEW edge keeps its authoring id


# --- #141: the milestone soft ref survives the replication seam ------------------


def _artifact_registered_payload(milestone=None):
    """A peer-authored `artifact.registered` body (fresh ids) — an inline
    artifact + its initial version, optionally carrying a milestone stamp."""
    return _payload(
        id=str(uuid.uuid4()),
        doc_kind="spec",
        backend="inline",
        maturity="draft",
        governs_all=False,
        governs=[],
        created_at=utcnow().isoformat(),
        version={
            "id": str(uuid.uuid4()),
            "body_snapshot": "# feature list",
            "milestone": milestone,
            "created_at": utcnow().isoformat(),
        },
    )


def test_milestone_applies_on_artifact_registered(db_session, apply_fn):
    p = _artifact_registered_payload(milestone="v1-launch")
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_REGISTERED, p))
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_REGISTERED, p))  # replay no-ops
    v = db_session.get(ArtifactVersion, uuid.UUID(p["version"]["id"]))
    assert v is not None and v.milestone == "v1-launch"


def test_milestone_none_applies_as_null_on_registered(db_session, apply_fn):
    p = _artifact_registered_payload(milestone=None)
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_REGISTERED, p))
    v = db_session.get(ArtifactVersion, uuid.UUID(p["version"]["id"]))
    assert v is not None and v.milestone is None


def test_milestone_applies_on_artifact_revised(db_session, apply_fn):
    # The revised event's version FKs the artifact — register locally first.
    art = artifacts.register_artifact(db_session, body="v1")
    p = _payload(
        artifact_id=art["id"],
        version={
            "id": str(uuid.uuid4()),
            "supersedes_id": art["current_version"]["id"],
            "relation": "refines",
            "body_snapshot": "# v2",
            "summary": "cut for release",
            "milestone": "v2-launch",
            "created_at": utcnow().isoformat(),
        },
    )
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_REVISED, p))
    v = db_session.get(ArtifactVersion, uuid.UUID(p["version"]["id"]))
    assert v is not None and v.milestone == "v2-launch"


def test_milestone_round_trips_emit_to_apply(db_session, apply_fn):
    """End-to-end across the seam: the emit builder's payload, fed through apply,
    reconstructs the version WITH its milestone (fresh id so apply actually
    writes rather than no-opping on a PK collision)."""
    local = artifacts.register_artifact(
        db_session, body="# spec", milestone="v1-launch"
    )
    local_v = db_session.get(
        ArtifactVersion, uuid.UUID(local["current_version"]["id"])
    )
    built = replication_stream.artifact_registered_payload(
        db_session, db_session.get(Artifact, local_v.artifact_id), local_v
    )
    # Re-key to a fresh artifact + version so apply writes a NEW row.
    built["id"] = str(uuid.uuid4())
    built["version"]["id"] = str(uuid.uuid4())
    assert built["version"]["milestone"] == "v1-launch"
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_REGISTERED, built))
    v = db_session.get(ArtifactVersion, uuid.UUID(built["version"]["id"]))
    assert v is not None and v.milestone == "v1-launch"


def test_title_is_rederived_at_apply_not_shipped(db_session, apply_fn):
    """#168: `title` is a pure function of the body — apply re-derives it from
    the payload's `body_snapshot`, converging byte-for-byte with the author's
    store although no payload carries a title field."""
    local = artifacts.register_artifact(db_session, body="# Author title\nbody")
    local_v = db_session.get(
        ArtifactVersion, uuid.UUID(local["current_version"]["id"])
    )
    built = replication_stream.artifact_registered_payload(
        db_session, db_session.get(Artifact, local_v.artifact_id), local_v
    )
    assert "title" not in built["version"]  # derived state never rides the wire
    built["id"] = str(uuid.uuid4())
    built["version"]["id"] = str(uuid.uuid4())
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_REGISTERED, built))
    v = db_session.get(ArtifactVersion, uuid.UUID(built["version"]["id"]))
    assert v.title == "Author title"


# --- artifact-level supersession apply (#166) ---------------------------------


def test_artifact_superseded_apply_sets_pointer_from_domain_stamp(
    db_session, apply_fn
):
    """Apply reconstructs the retire pointer byte-for-byte: `superseded_by_id`
    from the payload, `superseded_at` from the DOMAIN field (not the envelope
    `at`). Replay is idempotent (same coordinate ties apply cleanly)."""
    a = artifacts.register_artifact(db_session, body="# early")
    b = artifacts.register_artifact(db_session, body="# consolidated")
    stamped = (utcnow() - timedelta(minutes=1)).isoformat()
    p = _payload(
        artifact_id=a["id"], superseded_by_id=b["id"], superseded_at=stamped
    )
    env = _envelope(EVENT_ARTIFACT_SUPERSEDED, p)
    apply_fn(db_session, env)
    apply_fn(db_session, env)  # replay no-ops without conflict noise

    row = db_session.get(Artifact, uuid.UUID(a["id"]))
    assert str(row.superseded_by_id) == b["id"]
    assert row.superseded_at.isoformat() == stamped


def test_artifact_superseded_lww_older_incoming_loses(db_session, apply_fn):
    """A local supersede newer than the incoming one keeps the local pointer —
    the same §6 register the other artifact mutations ride."""
    a = artifacts.register_artifact(db_session, body="# early")
    b = artifacts.register_artifact(db_session, body="# local replacement")
    c = artifacts.register_artifact(db_session, body="# peer replacement")
    artifacts.supersede_artifact(db_session, a["id"], b["id"])  # local, newer

    older = _payload(
        artifact_id=a["id"],
        superseded_by_id=c["id"],
        superseded_at=(utcnow() - timedelta(minutes=5)).isoformat(),
    )
    older["at"] = (utcnow() - timedelta(minutes=5)).isoformat()
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_SUPERSEDED, older))
    row = db_session.get(Artifact, uuid.UUID(a["id"]))
    assert str(row.superseded_by_id) == b["id"]  # local write stood

    newer = _payload(
        artifact_id=a["id"],
        superseded_by_id=c["id"],
        superseded_at=utcnow().isoformat(),
    )
    newer["at"] = (utcnow() + timedelta(minutes=5)).isoformat()
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_SUPERSEDED, newer))
    row = db_session.get(Artifact, uuid.UUID(a["id"]))
    assert str(row.superseded_by_id) == c["id"]  # newer incoming re-pointed


def test_artifact_superseded_self_pointer_is_rejected(db_session, apply_fn):
    """No legitimate author mints a self-pointer (the local write rejects it) —
    malformed input parks loudly instead of corrupting the row."""
    a = artifacts.register_artifact(db_session, body="# spec")
    p = _payload(
        artifact_id=a["id"],
        superseded_by_id=a["id"],
        superseded_at=utcnow().isoformat(),
    )
    with pytest.raises(ValueError, match="at itself"):
        apply_fn(db_session, _envelope(EVENT_ARTIFACT_SUPERSEDED, p))
    assert db_session.get(Artifact, uuid.UUID(a["id"])).superseded_by_id is None


def test_artifact_superseded_missing_stamp_falls_back_to_envelope_at(
    db_session, apply_fn
):
    """A payload missing `superseded_at` must never land a set pointer with a
    NULL retirement stamp — the envelope `at` is the hard-keyed fallback."""
    a = artifacts.register_artifact(db_session, body="# early")
    b = artifacts.register_artifact(db_session, body="# consolidated")
    p = _payload(artifact_id=a["id"], superseded_by_id=b["id"])
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_SUPERSEDED, p))
    row = db_session.get(Artifact, uuid.UUID(a["id"]))
    assert str(row.superseded_by_id) == b["id"]
    assert row.superseded_at == replication_stream.parse_at(p["at"])


def test_code_refs_apply_is_lww_wholesale_replace(db_session, apply_fn):
    """#172: the code-refs list rides the same §6 register the other artifact
    mutations do — an older incoming replace loses to a newer local one; a
    newer incoming wins wholesale."""
    art = artifacts.register_artifact(db_session, body="# spec")
    artifacts.set_code_refs(db_session, art["id"], [{"path": "lib/new.dart"}])

    older = _payload(artifact_id=art["id"], code_refs=[{"path": "lib/old.dart"}])
    older["at"] = (utcnow() - timedelta(minutes=5)).isoformat()
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_CODE_REFS_SET, older))
    assert db_session.get(Artifact, uuid.UUID(art["id"])).code_refs == [
        {"path": "lib/new.dart"}
    ]

    newer = _payload(artifact_id=art["id"], code_refs=[{"path": "lib/peer.dart"}])
    newer["at"] = (utcnow() + timedelta(minutes=5)).isoformat()
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_CODE_REFS_SET, newer))
    assert db_session.get(Artifact, uuid.UUID(art["id"])).code_refs == [
        {"path": "lib/peer.dart"}
    ]


def test_reason_only_retirement_applies_without_replacement(db_session, apply_fn):
    """#174: a reason-only retirement event (NULL pointer) needs no replacement
    row and lands the reason + stamp; a later pointer event replaces the full
    retirement state wholesale (LWW-newer)."""
    a = artifacts.register_artifact(db_session, body="# checklist")
    p = _payload(
        artifact_id=a["id"],
        superseded_by_id=None,
        retirement_reason="completed one-time QA pass",
        superseded_at=utcnow().isoformat(),
    )
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_SUPERSEDED, p))
    row = db_session.get(Artifact, uuid.UUID(a["id"]))
    assert row.superseded_by_id is None
    assert row.retirement_reason == "completed one-time QA pass"
    assert row.superseded_at is not None

    b = artifacts.register_artifact(db_session, body="# absorber")
    newer = _payload(
        artifact_id=a["id"],
        superseded_by_id=b["id"],
        retirement_reason=None,
        superseded_at=utcnow().isoformat(),
    )
    newer["at"] = (utcnow() + timedelta(minutes=5)).isoformat()
    apply_fn(db_session, _envelope(EVENT_ARTIFACT_SUPERSEDED, newer))
    row = db_session.get(Artifact, uuid.UUID(a["id"]))
    assert str(row.superseded_by_id) == b["id"]
    assert row.retirement_reason is None  # wholesale state replace


def test_artifact_superseded_missing_replacement_is_retryable(
    db_session, apply_fn
):
    """The replacement's registration still in flight → raise (bounded
    retryable), never a silent skip or a dangling pointer."""
    a = artifacts.register_artifact(db_session, body="# early")
    p = _payload(
        artifact_id=a["id"],
        superseded_by_id=str(uuid.uuid4()),
        superseded_at=utcnow().isoformat(),
    )
    with pytest.raises(ValueError, match="replacement artifact"):
        apply_fn(db_session, _envelope(EVENT_ARTIFACT_SUPERSEDED, p))
    assert db_session.get(Artifact, uuid.UUID(a["id"])).superseded_by_id is None


# --- remote-write review state (decision.remote_review_set) -------------------


def _review_payload(decision_id, state, *, reviewed_at=None, note=None, recorded_at=None):
    return _payload(
        decision_id=str(decision_id),
        state=state,
        recorded_at=(recorded_at or utcnow()).isoformat(),
        reviewed_at=reviewed_at.isoformat() if reviewed_at else None,
        note=note,
    )


def _review_state(db_session, decision_id):
    from snowline_governance.models import RemoteDecisionReview

    db_session.expire_all()
    row = db_session.get(RemoteDecisionReview, decision_id)
    return None if row is None else (row.state, row.note)


def test_remote_record_emits_the_source_and_no_review_event(db_session):
    """#386: a remote decision rides the stream as an ordinary decision event
    carrying `source: remote`; the retired review event is not emitted."""
    _pair_outbound(db_session)
    scope, sid = "acme/widget", _sid("acme/widget")
    decisions.record_decision(db_session, scope, sid, "remote a", from_remote=True)
    decisions.record_decision(
        db_session, scope, sid, "musher b", source=("musher", "run-9")
    )
    decisions.record_decision(db_session, scope, sid, "typed c")
    rows = db_session.scalars(
        select(ReplicationOutboxRow).order_by(ReplicationOutboxRow.seq)
    ).all()
    assert [(r.event_type, r.payload["payload"]["source"]) for r in rows] == [
        ("decision.recorded", {"kind": "remote", "run_id": None}),
        ("decision.recorded", {"kind": "musher", "run_id": "run-9"}),
        ("decision.recorded", {"kind": "typed", "run_id": None}),
    ]


def test_decision_apply_carries_the_source(db_session, apply_fn):
    for kind, run_id in (("remote", None), ("musher", "run-1"), ("typed", None)):
        d = _decision_payload(decision=f"from {kind}")
        d["source"] = {"kind": kind, "run_id": run_id}
        apply_fn(db_session, _envelope("decision.recorded", d, seq=1))
        got = decisions.get_decision(db_session, d["id"])
        assert got["source"] == {"kind": kind, "run_id": run_id}


def test_decision_apply_from_an_older_peer_reads_not_recorded(db_session, apply_fn):
    """N-1 skew: a peer on the older code sends no `source`; its decision reads
    `source: null` (not recorded), never typed. A malformed or unknown source
    is also not recorded, never an apply failure."""
    d = _decision_payload(decision="old peer")
    apply_fn(db_session, _envelope("decision.recorded", d, seq=1))
    assert decisions.get_decision(db_session, d["id"])["source"] is None
    for bad in ("remote", {"kind": "telepathy"}, None):
        e = _decision_payload(decision=f"bad {bad!r}")
        e["source"] = bad
        apply_fn(db_session, _envelope("decision.recorded", e, seq=1))
        assert decisions.get_decision(db_session, e["id"])["source"] is None


def test_older_peer_unconfirmed_review_marks_the_decision_remote(db_session, apply_fn):
    """The failover case from an older peer: a decision recorded through ITS
    public door arrives with no source, then its `unconfirmed` review event.
    The decision reads `source: remote`, in force, with no flag and no row."""
    d = _decision_payload(decision="from the other door")
    apply_fn(db_session, _envelope("decision.recorded", d, seq=1))
    apply_fn(
        db_session,
        _envelope(
            "decision.remote_review_set", _review_payload(d["id"], "unconfirmed"), seq=2
        ),
    )
    got = decisions.get_decision(db_session, d["id"])
    assert got["source"] == {"kind": "remote", "run_id": None}
    assert "unconfirmed_remote" not in got and "caution" not in got
    assert _review_state(db_session, uuid.UUID(d["id"])) is None
    listed = decisions.list_decisions(
        db_session, scope_id=_sid("acme/widget"), scope_slug="acme/widget"
    )
    assert [x["id"] for x in listed["decisions"]] == [d["id"]]


def test_older_peer_review_never_overwrites_a_recorded_source(db_session, apply_fn):
    d = _decision_payload(decision="musher wrote it")
    d["source"] = {"kind": "musher", "run_id": "r1"}
    apply_fn(db_session, _envelope("decision.recorded", d, seq=1))
    apply_fn(
        db_session,
        _envelope(
            "decision.remote_review_set", _review_payload(d["id"], "confirmed"), seq=2
        ),
    )
    assert decisions.get_decision(db_session, d["id"])["source"]["kind"] == "musher"


def test_a_rejection_that_arrives_first_marks_the_late_decision_remote(
    db_session, apply_fn
):
    d = _decision_payload(decision="rejected before it landed")
    apply_fn(
        db_session,
        _envelope(
            "decision.remote_review_set",
            _review_payload(d["id"], "rejected", reviewed_at=utcnow(), note="no"),
            seq=1,
        ),
    )
    apply_fn(db_session, _envelope("decision.recorded", d, seq=2))
    got = decisions.get_decision(db_session, d["id"])
    assert got["source"] == {"kind": "remote", "run_id": None}
    assert got["rejected_remote"] is True


def test_remote_review_apply_stores_only_rejections(db_session, apply_fn):
    did = uuid.uuid4()
    t = utcnow()

    def send(state, seq, **kw):
        apply_fn(
            db_session,
            _envelope(
                "decision.remote_review_set", _review_payload(did, state, **kw), seq=seq
            ),
        )

    # The retired states store nothing (#386).
    send("confirmed", 1, reviewed_at=t)
    send("unconfirmed", 2)
    assert _review_state(db_session, did) is None
    # A rejection is stored, and a later state never undoes it.
    send("rejected", 4, reviewed_at=t + timedelta(seconds=5), note="no")
    assert _review_state(db_session, did) == ("rejected", "no")
    send("confirmed", 5, reviewed_at=t + timedelta(seconds=9))
    send("unconfirmed", 6)
    assert _review_state(db_session, did) == ("rejected", "no")
    # Re-delivery is a no-op; of two rejections the earliest one's note stands.
    send("rejected", 7, reviewed_at=t + timedelta(seconds=5), note="no")
    assert _review_state(db_session, did) == ("rejected", "no")
    send("rejected", 8, reviewed_at=t + timedelta(seconds=1), note="first")
    assert _review_state(db_session, did) == ("rejected", "first")


def test_remote_review_apply_rejects_unknown_state(db_session, apply_fn):
    with pytest.raises(ValueError):
        apply_fn(
            db_session,
            _envelope(
                "decision.remote_review_set", _review_payload(uuid.uuid4(), "maybe")
            ),
        )


def test_rejection_arriving_by_replication_hides_the_decision(db_session, apply_fn):
    d = _decision_payload(decision="rejected elsewhere")
    apply_fn(db_session, _envelope("decision.recorded", d, seq=1))
    apply_fn(
        db_session,
        _envelope(
            "decision.remote_review_set",
            _review_payload(d["id"], "rejected", reviewed_at=utcnow(), note="spam"),
            seq=2,
        ),
    )
    listed = decisions.list_decisions(
        db_session, scope_id=_sid("acme/widget"), scope_slug="acme/widget"
    )
    assert d["id"] not in [x["id"] for x in listed["decisions"]]
