"""Memory replication convergence (replication-continuity §10 memory criterion,
#80): two complete memory stores — a hub (`primary.memory`) and a spoke
(`roam.memory`) — wired sender→receiver through an httpx transport that drives
the receiver's SDK `ingest_delivery` (no HTTP server), with memory's own
`remember`/`forget` as the local writes and `memory.apply_event` as the apply.

The write model is a per-name last-writer-wins register with tombstoned deletes,
so these tests pin the three §10 memory races:

  * concurrent `remember("x")` converges to the NEWER write on both sides,
  * a tombstoned `forget` beats an OLDER `set`,
  * a NEWER `set` beats the tombstone (resurrects the memory),

plus the SDK emit/ingest adoption itself (a partitioned write lands exactly once
on reconnect, redelivery is a watermark no-op, an applied write never echoes) and
the `source_id` tiebreak for a same-instant race.

The authoring clock is controlled by patching `memory._utcnow`, so "older" and
"newer" are deterministic rather than wall-clock races.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest import mock

import httpx
import pytest
from sqlalchemy import select

from snowline_plugin_sdk.contract import (
    EVENT_MEMORY_FORGOTTEN,
    EVENT_MEMORY_REMOTE_REVIEW_SET,
    EVENT_MEMORY_SET,
)
from snowline_plugin_sdk.replication import emit, ingest
from snowline_plugin_sdk.replication.models import ReplicationOutboxRow

from snowline_memory import memory
from snowline_memory.models import Memory

_BASE = datetime(2026, 7, 4, 12, 0, 0)


def _t(seconds: int) -> datetime:
    """A deterministic authoring timestamp `seconds` past a fixed base."""
    return _BASE + timedelta(seconds=seconds)


@contextmanager
def _authoring(source_id: str, at: datetime):
    """Pin the instance identity (LWW tiebreak + stream source) and the authoring
    clock for one local write."""
    with mock.patch.object(memory, "_utcnow", return_value=at), mock.patch.dict(
        os.environ, {"SNOWLINE_REPLICATION_SOURCE_ID": source_id}
    ):
        yield


class Instance:
    """One complete memory store + its replication identity."""

    def __init__(self, sessions, source_id: str):
        self.sessions = sessions
        self.source_id = source_id

    def remember(self, name: str, content: str, at: datetime, **kw) -> dict:
        with _authoring(self.source_id, at):
            with self.sessions() as s:
                out = memory.remember(s, content=content, name=name, **kw)
                s.commit()
        return out

    def forget(self, name: str, at: datetime) -> dict:
        with _authoring(self.source_id, at):
            with self.sessions() as s:
                out = memory.forget(s, name)
                s.commit()
        return out

    def source(self, name: str):
        """The stored source mark for `name` (read shape), or the string
        'missing' when there is no row."""
        with self.sessions() as s:
            m = s.scalar(select(Memory).where(Memory.name == name))
            if m is None:
                return "missing"
            return (
                None if m.source_kind is None
                else {"kind": m.source_kind, "run_id": m.source_run_id}
            )

    def register(self, name: str):
        """The stored register for `name`: (content, forgotten, last_source_id) or
        None. Reads the row directly — tombstones (excluded from the read verbs)
        included, so convergence of the whole register is observable."""
        with self.sessions() as s:
            m = s.scalar(select(Memory).where(Memory.name == name))
            return None if m is None else (m.content, m.forgotten, m.last_source_id)

    def digest_names(self) -> set[str]:
        with self.sessions() as s:
            out = memory.memory_digest(s, full=True)  # name sets need the index, not the overview (#199)
        return {e["name"] for g in out["groups"] for e in g["entries"]}

    def outbox(self) -> list[ReplicationOutboxRow]:
        with self.sessions() as s:
            return list(s.scalars(select(ReplicationOutboxRow)))

    def ingest_transport(self) -> httpx.BaseTransport:
        inst = self

        class _T(httpx.BaseTransport):
            def handle_request(self, request: httpx.Request) -> httpx.Response:
                if request.method == "GET":
                    return httpx.Response(405)  # reachable (POST-only route)
                session = inst.sessions()
                try:
                    status, body = ingest.ingest_delivery(
                        session,
                        request.content,
                        request.headers.get("X-Snowline-Signature"),
                        memory.apply_event,
                    )
                    session.commit()
                finally:
                    session.close()
                return httpx.Response(status, json=body)

        return _T()


def _pair(a: Instance, b: Instance) -> None:
    """The §5 handshake both directions for the memory event vocabulary: each
    receiver registers the inbound stream and MINTS the secret, each sender's
    subscription carries it."""
    for sender, receiver, epoch in ((a, b, "ep-a"), (b, a, "ep-b")):
        with receiver.sessions() as s:
            reg = ingest.register_inbound_stream(s, sender.source_id, epoch)
            s.commit()
        with mock.patch.dict(
            os.environ, {"SNOWLINE_REPLICATION_SOURCE_ID": sender.source_id}
        ):
            with sender.sessions() as s:
                emit.create_outbound_subscription(
                    s,
                    f"http://{receiver.source_id}/events/ingest",
                    reg["secret"],
                    [
                        EVENT_MEMORY_SET,
                        EVENT_MEMORY_FORGOTTEN,
                        EVENT_MEMORY_REMOTE_REVIEW_SET,
                    ],
                    epoch=epoch,
                    peer_source_id=receiver.source_id,
                )
                s.commit()


def _deliver(sender: Instance, receiver: Instance) -> int:
    with httpx.Client(transport=receiver.ingest_transport()) as client:
        with sender.sessions() as s:
            n = emit.deliver_pending(s, client, reachability={})
            s.commit()
    return n


def _sync(a: Instance, b: Instance) -> None:
    """One delivery pass each direction — enough to converge when each side
    authored its events before this call (the partition heals)."""
    _deliver(a, b)
    _deliver(b, a)


@pytest.fixture()
def hub_spoke(memory_stores):
    return (
        Instance(memory_stores["repl_a"], "primary.memory"),
        Instance(memory_stores["repl_b"], "roam.memory"),
    )


# --- §10 memory criteria -----------------------------------------------------


def test_concurrent_remember_converges_to_newer(hub_spoke):
    """Concurrent `remember("x")` on both sides during a partition converges to
    the NEWER write on BOTH sides after heal."""
    hub, spoke = hub_spoke
    _pair(hub, spoke)

    hub.remember("x", "from-primary", at=_t(10))
    spoke.remember("x", "from-roam", at=_t(20))  # newer
    _sync(hub, spoke)

    for inst in (hub, spoke):
        content, forgotten, _ = inst.register("x")
        assert (content, forgotten) == ("from-roam", False)


def test_tombstoned_forget_beats_older_set(hub_spoke):
    """A tombstoned `forget` (t=20) beats an OLDER `set` (t=10) authored on the
    peer — both sides converge to the tombstone, and the memory is gone from the
    digest on both."""
    hub, spoke = hub_spoke
    _pair(hub, spoke)

    hub.remember("x", "hub-content", at=_t(5))
    hub.forget("x", at=_t(20))
    spoke.remember("x", "spoke-content", at=_t(10))  # older than the forget
    _sync(hub, spoke)

    for inst in (hub, spoke):
        assert inst.register("x")[1] is True  # tombstone
        assert "x" not in inst.digest_names()


def test_newer_set_beats_tombstone(hub_spoke):
    """A NEWER `set` (t=30) beats the tombstone (forget t=20) — both sides
    resurrect the memory to the newer content."""
    hub, spoke = hub_spoke
    _pair(hub, spoke)

    hub.remember("x", "hub-content", at=_t(5))
    hub.forget("x", at=_t(20))
    spoke.remember("x", "spoke-newer", at=_t(30))  # newer than the forget
    _sync(hub, spoke)

    for inst in (hub, spoke):
        content, forgotten, _ = inst.register("x")
        assert (content, forgotten) == ("spoke-newer", False)
        assert "x" in inst.digest_names()


def test_source_id_tiebreak_on_equal_timestamps(hub_spoke):
    """A same-instant race resolves by the `source_id` tiebreak — deterministic
    and identical on both sides (`roam.memory` > `primary.memory`)."""
    hub, spoke = hub_spoke
    _pair(hub, spoke)

    hub.remember("x", "hub-content", at=_t(10))
    spoke.remember("x", "roam-content", at=_t(10))  # SAME timestamp
    _sync(hub, spoke)

    for inst in (hub, spoke):
        content, _, winner = inst.register("x")
        assert winner == "roam.memory"  # the higher source_id wins the tiebreak
        assert content == "roam-content"


# --- SDK emit/ingest adoption ------------------------------------------------


def test_partitioned_set_replicates_once_and_redelivery_is_noop(hub_spoke):
    """A write authored while partitioned lands on the peer exactly once on
    reconnect (the outbox WAS the offline buffer); a forced redelivery is a
    watermark no-op — applied exactly once."""
    hub, spoke = hub_spoke
    _pair(hub, spoke)

    hub.remember("note", "hello", at=_t(10))
    assert spoke.register("note") is None  # nothing delivered during the partition
    assert [r.status for r in hub.outbox()] == ["pending"]

    assert _deliver(hub, spoke) == 1
    assert spoke.register("note") == ("hello", False, "primary.memory")

    # Force a resend — the receiver's gate ACKs it as a duplicate, no re-apply.
    with hub.sessions() as s:
        row = s.scalars(select(ReplicationOutboxRow)).one()
        row.status, row.next_attempt_at = "pending", None
        s.commit()
    assert _deliver(hub, spoke) == 1  # duplicate ACK still counts as delivered
    assert spoke.register("note") == ("hello", False, "primary.memory")


def test_forget_replicates_as_tombstone(hub_spoke):
    """`forget` propagates as a `memory.forgotten` event that tombstones the peer
    copy — the memory leaves the peer's digest."""
    hub, spoke = hub_spoke
    _pair(hub, spoke)

    hub.remember("gone", "here", at=_t(5))
    assert _deliver(hub, spoke) == 1
    assert "gone" in spoke.digest_names()

    hub.forget("gone", at=_t(20))
    assert _deliver(hub, spoke) == 1
    assert spoke.register("gone")[1] is True
    assert "gone" not in spoke.digest_names()


def test_applied_write_never_echoes(hub_spoke):
    """Origin suppression (§3.2 hard rule): after the spoke applies a hub write,
    the spoke's outbox stays empty — the applied write does not re-emit onto the
    spoke→hub stream."""
    hub, spoke = hub_spoke
    _pair(hub, spoke)

    hub.remember("n", "c", at=_t(10))
    assert _deliver(hub, spoke) == 1
    assert spoke.outbox() == []  # no echo


def test_redelivered_forget_is_idempotent(hub_spoke):
    """Re-applying the same `memory.forgotten` is a no-op — LWW ties the stored
    clock, so the tombstone state is unchanged."""
    hub, spoke = hub_spoke
    _pair(hub, spoke)

    hub.remember("x", "v", at=_t(5))
    _deliver(hub, spoke)
    hub.forget("x", at=_t(20))
    _deliver(hub, spoke)
    before = spoke.register("x")

    with spoke.sessions() as s:
        env = {
            "event_type": EVENT_MEMORY_FORGOTTEN,
            "payload": {
                "name": "x",
                "event_at": _t(20).isoformat(),
                "source_id": "primary.memory",
            },
        }
        memory.apply_event(s, env)
        s.commit()
    assert spoke.register("x") == before


# --- §7.1 cold-start union merge (#98) ---------------------------------------
#
# Two stores that accumulated history while UNPAIRED are reunited: pair the
# live streams first, then backfill each direction with memory's enumerator
# over a `<source>#backfill` stream (receiver-minted secret, fresh epoch), drain
# it through the ordinary delivery loop, verify, and retire both halves.


def _backfill(sender: Instance, receiver: Instance, epoch: str) -> dict:
    """One backfill direction, start to finish: register the receiver's
    `#backfill` inbound stream, open + walk on the sender, drain, verify
    (`applied_seq` == the walker's final seq, nothing parked), retire both
    halves. Returns the open record."""
    bf_source = f"{sender.source_id}#backfill"
    with receiver.sessions() as s:
        secret = ingest.register_inbound_stream(s, bf_source, epoch)["secret"]
        s.commit()
    with sender.sessions() as s:
        opened = emit.open_backfill_subscription(
            s,
            f"http://{receiver.source_id}/events/ingest",
            secret,
            epoch=epoch,
            live_source_id=sender.source_id,
            enumerator=memory.enumerate_backfill,
        )
        s.commit()
    _deliver(sender, receiver)
    with receiver.sessions() as s:
        stream = next(
            st for st in ingest.list_inbound_streams(s)
            if st["source_id"] == bf_source and st["epoch"] == epoch
        )
        assert stream["applied_seq"] == opened["final_seq"]
        assert ingest.list_parked(s) == []
        ingest.retire_inbound_stream(s, bf_source, epoch)
        s.commit()
    with sender.sessions() as s:
        emit.retire_backfill_subscription(s, opened["id"])
        s.commit()
    return opened


def _union(a: Instance, b: Instance, tag: str = "1") -> None:
    _backfill(a, b, f"bf-a-{tag}")
    _backfill(b, a, f"bf-b-{tag}")


def _registers(inst: Instance) -> dict:
    """The whole converged register set — tombstones and LWW clocks included.
    A tombstone's leftover body is NOT register state (excluded from every
    read; a replicated forget that reaches a peer before its `set` leaves an
    empty one live, too), so it compares as None."""
    with inst.sessions() as s:
        return {
            m.name: (
                None if m.forgotten else m.content,
                m.forgotten,
                m.last_event_at,
                m.last_source_id,
            )
            for m in s.scalars(select(Memory))
        }


def _rows(inst: Instance) -> dict:
    """Every row byte-for-byte that a re-run could touch (incl. updated_at)."""
    with inst.sessions() as s:
        return {
            m.name: (
                m.id, m.content, m.description, m.kind, m.scope_slug,
                m.forgotten, m.last_event_at, m.last_source_id, m.updated_at,
            )
            for m in s.scalars(select(Memory))
        }


def test_union_of_divergent_stores_loses_no_write(hub_spoke):
    """§7.1 acceptance: two stores with disjoint unpaired history — including a
    tombstone — converge to the UNION on both sides; no write is absent."""
    hub, spoke = hub_spoke
    hub.remember("hub-only", "h", at=_t(1))
    hub.remember("hub-gone", "x", at=_t(2))
    hub.forget("hub-gone", at=_t(3))
    spoke.remember("spoke-only", "s", at=_t(4))
    spoke.remember("shared", "spoke-newer", at=_t(9))
    hub.remember("shared", "hub-older", at=_t(5))
    assert hub.outbox() == [] and spoke.outbox() == []  # nothing was ever emitted

    _pair(hub, spoke)
    _union(hub, spoke)

    assert _registers(hub) == _registers(spoke)
    regs = _registers(hub)
    assert set(regs) == {"hub-only", "hub-gone", "spoke-only", "shared"}
    assert regs["hub-gone"][1] is True  # the tombstone travelled, not skipped
    assert regs["shared"][:2] == ("spoke-newer", False)  # same object: LWW
    assert regs["hub-only"][3] == "primary.memory"  # original author kept


def _race(hub: Instance, spoke: Instance, *, spoke_set_at: int) -> None:
    hub.remember("x", "hub-content", at=_t(10))
    hub.forget("x", at=_t(30))
    spoke.remember("x", "spoke-content", at=_t(spoke_set_at))


@pytest.mark.parametrize("spoke_set_at", [20, 40], ids=["forget-wins", "set-wins"])
@pytest.mark.parametrize("mode", ["live", "backfill"])
def test_backfilled_remember_forget_race_matches_live(hub_spoke, mode, spoke_set_at):
    """A remember/forget race resolves IDENTICALLY whether its events arrived
    live or by backfill — the original authored-at is the LWW clock, never
    import time (§7.1)."""
    hub, spoke = hub_spoke
    if mode == "live":
        _pair(hub, spoke)
        _race(hub, spoke, spoke_set_at=spoke_set_at)
        _sync(hub, spoke)
    else:
        _race(hub, spoke, spoke_set_at=spoke_set_at)
        _pair(hub, spoke)
        _union(hub, spoke)

    expected = (
        ("", True, _t(30), "primary.memory")
        if spoke_set_at == 20
        else ("spoke-content", False, _t(40), "roam.memory")
    )
    for inst in (hub, spoke):
        content, forgotten, at, src = _registers(inst)["x"]
        assert (forgotten, at, src) == expected[1:]
        if not forgotten:
            assert content == expected[0]


def test_rerun_of_a_completed_backfill_under_a_fresh_epoch_changes_nothing(hub_spoke):
    """Idempotence end-to-end: replaying the whole union again (fresh epochs)
    leaves every row on both sides byte-identical."""
    hub, spoke = hub_spoke
    hub.remember("a", "1", at=_t(1))
    hub.remember("b", "2", at=_t(2))
    hub.forget("b", at=_t(3))
    spoke.remember("a", "spoke", at=_t(5))
    spoke.remember("c", "3", at=_t(6))
    _pair(hub, spoke)
    _union(hub, spoke, "1")
    before = (_rows(hub), _rows(spoke))

    _union(hub, spoke, "2")
    assert (_rows(hub), _rows(spoke)) == before


def test_after_retirement_one_live_stream_per_direction_remains(hub_spoke):
    """Steady state after the union is the steady state before it: exactly one
    ACTIVE live stream per direction — the backfill halves are retired on both
    sides (kept for audit), and live replication still flows."""
    hub, spoke = hub_spoke
    hub.remember("a", "1", at=_t(1))
    _pair(hub, spoke)
    _union(hub, spoke)

    for inst, peer in ((hub, spoke), (spoke, hub)):
        with inst.sessions() as s:
            outs = emit.list_outbound_subscriptions(s)
            ins = ingest.list_inbound_streams(s)
        assert [o["source_id"] for o in outs if o["active"]] == [inst.source_id]
        assert [i["source_id"] for i in ins if i["active"]] == [peer.source_id]
        assert {o["source_id"] for o in outs if not o["active"]} == {
            f"{inst.source_id}#backfill"
        }

    spoke.remember("after", "live", at=_t(50))
    _sync(hub, spoke)
    assert hub.register("after") == ("live", False, "roam.memory")


def test_memory_app_serves_the_backfill_open_verb(db_session):
    """The wired surface: `create_app` hands the SDK router memory's
    enumerator, so the §7.1 open verb walks the store (not a 501)."""
    import anyio

    from snowline_memory.app import create_app

    with mock.patch.dict(os.environ, {"SNOWLINE_REPLICATION_SOURCE_ID": "mini.memory"}):
        memory.remember(db_session, content="c", name="n")
        db_session.commit()
    app = create_app(
        migrate_on_startup=False, register_on_startup=False, replicate_on_startup=False
    )

    async def call() -> httpx.Response:
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 4242))
        async with httpx.AsyncClient(transport=transport, base_url="http://mem") as c:
            return await c.post("/replication-admin/backfill/open", json={
                "target_url": "http://roam/events/ingest", "secret": "s",
                "epoch": "bf-1", "source_id": "mini.memory",
            })

    resp = anyio.run(call)
    assert resp.status_code == 200, resp.text
    assert resp.json()["enumerated"] == {EVENT_MEMORY_SET: 1}


# --- the #386 source mark ---------------------------------------------------


def _sync(a: Instance, b: Instance) -> None:
    _deliver(a, b)
    _deliver(b, a)


REMOTE = {"kind": "remote", "run_id": None}
TYPED = {"kind": "typed", "run_id": None}


def _legacy_review(inst: Instance, name: str, state: str, at: datetime) -> None:
    """A `memory.remote_review_set` exactly as a peer on the older code sends it."""
    with inst.sessions() as s:
        memory.apply_event(
            s,
            {
                "event_type": EVENT_MEMORY_REMOTE_REVIEW_SET,
                "payload": {
                    "name": name,
                    "state": state,
                    "event_at": at.isoformat(),
                    "source_id": "old.memory",
                },
            },
        )
        s.commit()


def _legacy_set(inst: Instance, name: str, content: str, at: datetime) -> None:
    """A `memory.set` from a peer on the older code: no `source` key."""
    with inst.sessions() as s:
        memory.apply_event(
            s,
            {
                "event_type": EVENT_MEMORY_SET,
                "payload": {
                    "id": "00000000-0000-0000-0000-000000000001",
                    "name": name,
                    "description": content,
                    "content": content,
                    "kind": "project",
                    "scope_slug": None,
                    "event_at": at.isoformat(),
                    "source_id": "old.memory",
                },
            },
        )
        s.commit()


def test_source_mark_replicates_both_directions(hub_spoke):
    hub, spoke = hub_spoke
    _pair(hub, spoke)
    spoke.remember("from-the-door", "planted", _t(1), from_remote=True)
    spoke.remember("trusted", "local", _t(2))
    hub.remember("from-a-run", "run output", _t(3), source=("musher", "run-5"))
    _sync(spoke, hub)
    for name, want in (
        ("from-the-door", REMOTE),
        ("trusted", TYPED),
        ("from-a-run", {"kind": "musher", "run_id": "run-5"}),
    ):
        assert hub.source(name) == spoke.source(name) == want
    # Reads on the peer carry it, and the remote memory is simply in force.
    with hub.sessions() as s:
        got = memory.recall(s, query="planted")["memories"][0]
        listed = memory.list_memories(s, source="remote")
    assert got["source"] == REMOTE and "unconfirmed_remote" not in got
    assert [m["name"] for m in listed["memories"]] == ["from-the-door"]


def test_source_is_the_latest_writer_everywhere(hub_spoke):
    """An upsert replaces the mark with the content (LWW register value), so
    both instances agree on who wrote what the memory says now."""
    hub, spoke = hub_spoke
    _pair(hub, spoke)
    spoke.remember("note", "v1", _t(1), from_remote=True)
    _sync(spoke, hub)
    hub.remember("note", "v2", _t(2), source=("musher", "r9"))
    _sync(hub, spoke)
    assert hub.source("note") == spoke.source("note") == {"kind": "musher", "run_id": "r9"}
    # A write that LOSES the LWW compare does not move the mark either.
    _legacy_set(hub, "note", "stale", _t(1))
    assert hub.source("note") == {"kind": "musher", "run_id": "r9"}


def test_older_peer_set_reads_not_recorded_then_its_review_marks_remote(hub_spoke):
    hub, _spoke = hub_spoke
    _legacy_set(hub, "door", "planted", _t(1))
    assert hub.source("door") is None  # not recorded, never typed
    _legacy_review(hub, "door", "unconfirmed", _t(1) + timedelta(microseconds=5))
    assert hub.source("door") == REMOTE
    # A later `confirmed` from the old peer changes nothing.
    _legacy_review(hub, "door", "confirmed", _t(5))
    assert hub.source("door") == REMOTE


def test_older_peer_confirm_never_marks_a_later_typed_upsert_remote(hub_spoke):
    """Old peer: remote save at T1, typed upsert at T2, confirm at T3. The
    confirm's clock (T3) is newer than the T2 content, but T2 was not a
    remote write, so it must not be marked remote."""
    hub, _spoke = hub_spoke
    _legacy_set(hub, "note", "remote v1", _t(1))
    _legacy_set(hub, "note", "typed v2", _t(2))
    _legacy_review(hub, "note", "confirmed", _t(3))
    assert hub.source("note") is None
    # The late `unconfirmed` for the T1 save is older than T2: ignored too.
    _legacy_review(hub, "note", "unconfirmed", _t(1) + timedelta(microseconds=5))
    assert hub.source("note") is None


def test_older_peer_review_never_overwrites_a_recorded_source(hub_spoke):
    hub, _spoke = hub_spoke
    hub.remember("note", "typed", _t(5))
    _legacy_review(hub, "note", "unconfirmed", _t(6))
    assert hub.source("note") == TYPED


def test_older_peer_review_older_than_the_value_or_tombstone_is_ignored(hub_spoke):
    hub, _spoke = hub_spoke
    _legacy_set(hub, "note", "v2", _t(5))
    _legacy_review(hub, "note", "unconfirmed", _t(2))  # reviewed an older value
    assert hub.source("note") is None
    hub.remember("gone", "g", _t(1))
    hub.forget("gone", _t(5))
    _legacy_review(hub, "gone", "unconfirmed", _t(6))
    assert hub.register("gone")[1] is True  # still a tombstone
    # An unknown state still parks loudly.
    with pytest.raises(ValueError):
        _legacy_review(hub, "note", "maybe", _t(9))


def test_backfill_carries_the_source(hub_spoke):
    hub, spoke = hub_spoke
    hub.remember("r", "remote one", _t(1), from_remote=True)
    hub.remember("m", "musher one", _t(2), source=("musher", "run-x"))
    with hub.sessions() as s:
        sets = {
            p["name"]: p["source"]
            for t, p in memory.enumerate_backfill(s)
            if t == EVENT_MEMORY_SET
        }
        types = {t for t, _p in memory.enumerate_backfill(s)}
    assert sets == {"r": REMOTE, "m": {"kind": "musher", "run_id": "run-x"}}
    assert EVENT_MEMORY_REMOTE_REVIEW_SET not in types


# --- N-1 skew guard (decision 54447516, #216) ---------------------------------


def test_emitted_payload_keys_match_declared(hub_spoke):
    """A: both memory events carry exactly the declared baseline + widened keys
    (a `remember` with every optional field, an update, and a `forget`)."""
    from snowline_plugin_sdk.replication.skew import check_emitted_payloads

    hub, spoke = hub_spoke
    _pair(hub, spoke)
    hub.remember("k1", "body", _t(1), description="d", kind="note")
    hub.remember("k1", "body 2", _t(2))
    hub.forget("k1", _t(3))
    hub.remember("k2", "remote body", _t(4), from_remote=True)
    driven: dict[str, list[dict]] = {}
    for row in hub.outbox():
        driven.setdefault(row.event_type, []).append(row.payload["payload"])
    errors = check_emitted_payloads(memory.KEY_INVENTORY, driven)
    assert not errors, "\n".join(errors)


def test_every_widened_key_has_an_apply_side_presence_guard():
    """B: ast tripwire over memory.py's apply (armed even while the widened sets
    are empty)."""
    import inspect

    from snowline_plugin_sdk.replication.skew import find_unguarded_widened_keys

    errors = find_unguarded_widened_keys(
        memory.KEY_INVENTORY, inspect.getsource(memory)
    )
    assert not errors, "\n".join(errors)
