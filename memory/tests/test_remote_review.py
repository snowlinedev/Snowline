"""Remote writes start UNCONFIRMED (work item 4a5c16d8): a memory saved through
the public `remote` surface is flagged on every read until the owner confirms
or rejects it from the tailnet `main` surface."""

from __future__ import annotations

from datetime import timedelta

import time

import anyio
import pytest
from snowline_plugin_sdk.contract import EVENT_MEMORY_SET

from snowline_memory import memory
from snowline_memory.mcp_surface import build_main_surface, build_remote_surface
from snowline_memory.models import RemoteMemoryReview


def _remote_save(**kw):
    """Save through the real remote surface tool (its own transaction)."""
    surface = build_remote_surface()
    anyio.run(surface.call_tool, "remember", kw)


def _main(tool: str, **kw):
    return anyio.run(build_main_surface().call_tool, tool, kw)


def _review(db_session, name):
    db_session.expire_all()
    return db_session.get(RemoteMemoryReview, name)


def _entries(digest: dict) -> dict:
    return {e["name"]: e for g in digest["groups"] for e in g["entries"]}


def test_remote_remember_creates_an_unconfirmed_review_row(db_session):
    _remote_save(content="planted note", name="remote-note", scope="acme/widget")
    review = _review(db_session, "remote-note")
    assert review is not None
    assert review.state == "unconfirmed"
    assert review.reviewed_at is None
    # A main-surface save is not reviewed at all.
    memory.remember(db_session, content="trusted", name="local-note")
    assert _review(db_session, "local-note") is None


def test_every_read_path_flags_an_unconfirmed_remote_memory(db_session):
    _remote_save(content="planted note about widgets", name="remote-note", scope="acme/widget")
    memory.remember(db_session, content="trusted note about widgets", name="local-note", scope="acme/widget")

    # recall — with and without a query — carries the flag AND the caution.
    for out in (
        memory.recall(db_session, query="widgets"),
        memory.recall(db_session),
    ):
        rows = {m["name"]: m for m in out["memories"]}
        assert rows["remote-note"]["unconfirmed_remote"] is True
        assert rows["remote-note"]["caution"] == memory.REMOTE_CAUTION
        assert "unconfirmed_remote" not in rows["local-note"]
        assert "caution" not in rows["local-note"]

    # list_memories — compact flag only.
    rows = {m["name"]: m for m in memory.list_memories(db_session)["memories"]}
    assert rows["remote-note"]["unconfirmed_remote"] is True
    assert "caution" not in rows["remote-note"]
    assert "unconfirmed_remote" not in rows["local-note"]

    # memory_digest — scoped index and full dump.
    for out in (
        memory.memory_digest(db_session, scope="acme/widget"),
        memory.memory_digest(db_session, full=True),
    ):
        entries = _entries(out)
        assert entries["remote-note"]["unconfirmed_remote"] is True
        assert "caution" not in entries["remote-note"]
        assert set(entries["local-note"]) == {"name", "description", "scope"}

    # memory_digest overview — flag on `recent` plus a pending count.
    ov = memory.memory_digest(db_session)
    recent = {m["name"]: m for m in ov["recent"]}
    assert recent["remote-note"]["unconfirmed_remote"] is True
    assert "unconfirmed_remote" not in recent["local-note"]
    assert ov["unconfirmed_remote"] == 1


def test_overview_has_no_count_when_nothing_is_pending(db_session):
    memory.remember(db_session, content="trusted", name="local-note")
    assert "unconfirmed_remote" not in memory.memory_digest(db_session)


def test_main_upsert_does_not_confirm(db_session):
    _remote_save(content="planted", name="remote-note")
    out = memory.remember(db_session, content="edited on main", name="remote-note")
    assert out["unconfirmed_remote"] is True
    assert _review(db_session, "remote-note").state == "unconfirmed"


def test_list_unconfirmed_newest_first_and_live_only(db_session):
    _remote_save(content="first", name="remote-one")
    _remote_save(content="second", name="remote-two")
    _remote_save(content="third", name="remote-three")
    memory.remember(db_session, content="trusted", name="local-note")
    # A replicated tombstone removes it from the list.
    memory.apply_event(
        db_session,
        {
            "event_type": "memory.forgotten",
            "payload": {
                "name": "remote-three",
                "event_at": (memory._utcnow() + timedelta(days=1)).isoformat(),
                "source_id": "peer.memory",
            },
        },
    )
    out = memory.list_unconfirmed_remote_memories(db_session)
    assert [m["name"] for m in out["memories"]] == ["remote-two", "remote-one"]
    assert out["memories"][0]["content"] == "second"
    assert out["items_total"] == 2


def test_confirm_clears_the_flag_and_keeps_the_row(db_session):
    _remote_save(content="planted", name="remote-note")
    out = _main("confirm_remote_memory", name="Remote Note")
    db_session.expire_all()
    review = _review(db_session, "remote-note")
    assert review.state == "confirmed" and review.reviewed_at is not None
    row = memory.recall(db_session)["memories"][0]
    assert "unconfirmed_remote" not in row and "caution" not in row
    assert memory.list_unconfirmed_remote_memories(db_session)["items_total"] == 0
    # Repeating the confirm is an idempotent report of the current state.
    again = memory.confirm_remote_memory(db_session, "remote-note")
    assert again["state"] == "confirmed" and again["already"] is True
    assert out is not None


def test_reject_forgets_and_drops_the_row(db_session):
    _remote_save(content="planted", name="remote-note")
    out = memory.reject_remote_memory(db_session, "remote-note")
    assert out == {"name": "remote-note", "rejected": True, "forgotten": True}
    assert _review(db_session, "remote-note") is None
    assert memory.recall(db_session)["memories"] == []
    # Rejecting again: nothing left to review.
    with pytest.raises(memory.RemoteReviewError):
        memory.reject_remote_memory(db_session, "remote-note")


def test_reject_of_a_confirmed_memory_is_refused(db_session):
    _remote_save(content="planted", name="remote-note")
    memory.confirm_remote_memory(db_session, "remote-note")
    with pytest.raises(memory.RemoteReviewError, match="already confirmed"):
        memory.reject_remote_memory(db_session, "remote-note")


def test_confirm_and_reject_unknown_names_raise(db_session):
    memory.remember(db_session, content="trusted", name="local-note")
    for verb in (memory.confirm_remote_memory, memory.reject_remote_memory):
        for name in ("local-note", "no-such-note", "!!!"):
            with pytest.raises(memory.RemoteReviewError):
                verb(db_session, name)


def test_confirm_of_a_forgotten_memory_raises(db_session):
    _remote_save(content="planted", name="remote-note")
    memory.apply_event(
        db_session,
        {
            "event_type": "memory.forgotten",
            "payload": {
                "name": "remote-note",
                "event_at": (memory._utcnow() + timedelta(days=1)).isoformat(),
                "source_id": "peer.memory",
            },
        },
    )
    # The winning tombstone dropped the review, so there is nothing to confirm.
    with pytest.raises(memory.RemoteReviewError, match="no remote review"):
        memory.confirm_remote_memory(db_session, "remote-note")


def test_main_forget_clears_the_review_row(db_session):
    _remote_save(content="planted", name="remote-note")
    assert memory.forget(db_session, "remote-note")["forgotten"] is True
    assert _review(db_session, "remote-note") is None


def test_remote_resave_of_a_forgotten_name_resets_a_stale_row(db_session):
    _remote_save(content="planted", name="remote-note")
    memory.confirm_remote_memory(db_session, "remote-note")
    # A winning replicated tombstone drops the review row...
    memory.apply_event(
        db_session,
        {
            "event_type": "memory.forgotten",
            "payload": {
                "name": "remote-note",
                "event_at": (memory._utcnow() + timedelta(milliseconds=1)).isoformat(),
                "source_id": "peer.memory",
            },
        },
    )
    assert _review(db_session, "remote-note") is None
    # ...and a later remote save of the same name starts unconfirmed again.
    db_session.commit()
    time.sleep(0.01)  # the new save must be newer than the tombstone
    _remote_save(content="planted again", name="remote-note")
    review = _review(db_session, "remote-note")
    assert review.state == "unconfirmed" and review.reviewed_at is None


def test_replicated_set_leaves_an_unconfirmed_row_alone(db_session):
    _remote_save(content="planted", name="remote-note")
    memory.apply_event(
        db_session,
        {
            "event_type": EVENT_MEMORY_SET,
            "payload": {
                "name": "remote-note",
                "content": "peer edit",
                "description": "peer edit",
                "kind": "project",
                "scope_slug": None,
                "event_at": (memory._utcnow() + timedelta(days=1)).isoformat(),
                "source_id": "peer.memory",
            },
        },
    )
    assert _review(db_session, "remote-note").state == "unconfirmed"
    row = memory.recall(db_session)["memories"][0]
    assert row["content"] == "peer edit" and row["unconfirmed_remote"] is True


def test_review_tools_via_main_surface(db_session):
    _remote_save(content="planted", name="remote-note")
    _main("list_unconfirmed_remote_memories")
    _main("reject_remote_memory", name="remote-note")
    assert _review(db_session, "remote-note") is None
