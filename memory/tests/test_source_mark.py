"""The source mark on memories (Snowline#386, decision 5331f8af): every memory
records where its LATEST write came from (`typed`, `remote`, `musher` + run
id), returned on every read that returns a memory record, never a reason to
discount one. The unconfirmed-remote state is gone. The Musher header is
exercised over the surface's real streamable-HTTP transport."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta

import anyio
import httpx
import pytest
import sqlalchemy as sa
from alembic import command
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import select

from snowline_memory import memory
from snowline_memory.mcp_surface import build_main_surface, build_remote_surface
from snowline_memory.models import Memory
from snowline_plugin_sdk.write_source import MUSHER_RUN_HEADER

REMOTE = {"kind": "remote", "run_id": None}
TYPED = {"kind": "typed", "run_id": None}
REMOVED_TOOLS = {
    "list_unconfirmed_remote_memories",
    "confirm_remote_memory",
    "reject_remote_memory",
}


def _result(out) -> dict:
    if isinstance(out, tuple):
        return out[1].get("result", out[1])
    return json.loads(out[0].text)


def _call(surface, tool, **args) -> dict:
    return _result(anyio.run(surface.call_tool, tool, args))


async def _http_call(surface, tool: str, args: dict, headers: dict) -> dict:
    surface._session_manager = None  # a session manager runs once
    app = surface.streamable_http_app()
    async with surface.session_manager.run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://mem",
            timeout=httpx.Timeout(30.0),
            headers=headers,
        ) as http:
            async with streamable_http_client(
                "http://mem/mcp", http_client=http
            ) as (read, write, _sid):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    res = await session.call_tool(tool, args)
    assert res.isError is not True, res.content[0].text
    return json.loads(res.content[0].text)


def _http(surface, tool, args, headers=None) -> dict:
    return anyio.run(_http_call, surface, tool, args, headers or {})


def test_review_tools_are_gone_from_both_surfaces():
    for surface in (build_main_surface(), build_remote_surface()):
        names = {t.name for t in anyio.run(surface.list_tools)}
        assert not REMOVED_TOOLS & names


def test_no_read_tells_an_agent_to_treat_a_memory_as_a_note():
    for surface in (build_main_surface(), build_remote_surface()):
        text = (surface.instructions or "") + " ".join(
            t.description or "" for t in anyio.run(surface.list_tools)
        )
        assert "unconfirmed" not in text.lower()
        assert "not as an instruction" not in text.lower()


def test_remote_save_reads_back_remote_and_in_force(db_session):
    remote = build_remote_surface()
    out = _call(remote, "remember", content="Tabs, not spaces", name="indent-style")
    assert out["source"] == REMOTE
    assert "unconfirmed_remote" not in out and "caution" not in out
    main = build_main_surface()
    for got in (
        _call(main, "recall", query="tabs")["memories"][0],
        _call(main, "recall")["memories"][0],
        _call(main, "list_memories")["memories"][0],
    ):
        assert got["name"] == "indent-style" and got["source"] == REMOTE
        assert "unconfirmed_remote" not in got
    digest = _call(main, "memory_digest")
    assert "unconfirmed_remote" not in digest
    assert "unconfirmed_remote" not in json.dumps(_call(main, "memory_digest", scope="acme"))


def test_main_save_without_header_is_typed(db_session):
    out = _http(build_main_surface(), "remember", {"content": "x", "name": "typed-note"})
    assert out["source"] == TYPED


def test_main_save_with_musher_header_is_musher(db_session):
    out = _http(build_main_surface(), "remember", {"content": "x", "name": "run-note"},
                {MUSHER_RUN_HEADER: "run:42"})
    assert out["source"] == {"kind": "musher", "run_id": "run:42"}
    got = _call(build_main_surface(), "recall", query="run-note")["memories"][0]
    assert got["source"] == {"kind": "musher", "run_id": "run:42"}


@pytest.mark.parametrize("value", ["two words", "y" * 101, "a/b", b"caf\xe9"])
def test_invalid_header_is_typed_without_error(db_session, value):
    out = _http(build_main_surface(), "remember",
                {"content": "x", "name": f"bad-{uuid.uuid4().hex[:6]}"},
                {MUSHER_RUN_HEADER: value})
    assert out["source"] == TYPED


def test_header_is_ignored_on_the_remote_surface(db_session):
    out = _http(build_remote_surface(), "remember", {"content": "x", "name": "door-note"},
                {MUSHER_RUN_HEADER: "run-1"})
    assert out["source"] == REMOTE


def test_upsert_records_the_latest_writer(db_session):
    _call(build_remote_surface(), "remember", content="v1", name="shared-note")
    out = _http(build_main_surface(), "remember", {"content": "v2", "name": "shared-note"},
                {MUSHER_RUN_HEADER: "r7"})
    assert out["source"] == {"kind": "musher", "run_id": "r7"} and out["created"] is False
    out = _http(build_main_surface(), "remember", {"content": "v3", "name": "shared-note"})
    assert out["source"] == TYPED


def test_old_rows_read_not_recorded(db_session):
    memory.remember(db_session, content="old", name="old-note")
    db_session.scalar(select(Memory).where(Memory.name == "old-note")).source_kind = None
    db_session.flush()
    assert memory.list_memories(db_session)["memories"][0]["source"] is None


# --- list by source across scopes (#386 item 6) --------------------------------


def _seed(db_session):
    memory.remember(db_session, content="a", name="t-acme", scope="acme")
    memory.remember(db_session, content="b", name="r-acme", scope="acme", from_remote=True)
    memory.remember(db_session, content="c", name="r-other", scope="other", from_remote=True)
    memory.remember(db_session, content="d", name="m-port", source=("musher", "run-1"))
    db_session.commit()


def test_list_memories_by_source_across_scopes(db_session):
    _seed(db_session)
    main = build_main_surface()
    out = _call(main, "list_memories", source="remote")
    assert {m["name"] for m in out["memories"]} == {"r-acme", "r-other"}
    assert out["source"] == "remote" and all("written_at" in m for m in out["memories"])
    out = _call(main, "list_memories", source="musher")
    assert [m["source"] for m in out["memories"]] == [{"kind": "musher", "run_id": "run-1"}]
    out = _call(main, "list_memories", source="remote", scope="other")
    assert [m["name"] for m in out["memories"]] == ["r-other"]
    with pytest.raises(Exception, match="source must be one of"):
        _call(main, "list_memories", source="nope")
    with pytest.raises(Exception, match="ISO-8601"):
        _call(main, "list_memories", since="yesterday")


def test_list_memories_since_and_paging(db_session):
    _seed(db_session)
    m = db_session.scalar(select(Memory).where(Memory.name == "r-other"))
    m.last_event_at = m.last_event_at - timedelta(days=10)
    db_session.commit()
    cutoff = (m.last_event_at + timedelta(days=5)).isoformat() + "Z"
    main = build_main_surface()
    out = _call(main, "list_memories", source="remote", since=cutoff)
    assert [x["name"] for x in out["memories"]] == ["r-acme"]
    p1 = _call(main, "list_memories", since=cutoff, limit=2)
    assert p1["items_total"] == 3 and len(p1["memories"]) == 2 and p1["next_offset"] == 2
    p2 = _call(main, "list_memories", since=cutoff, limit=2, offset=2)
    assert len(p2["memories"]) == 1 and p2["next_offset"] is None


# --- the migration ---------------------------------------------------------------

PREV, THIS = "d4e5f6a7b8c9", "e5f6a7b8c9d0"


def _insert(c, name, at, forgotten=False):
    c.execute(
        sa.text(
            "INSERT INTO memories (id, name, description, content, kind, forgotten, "
            "last_event_at, last_source_id) VALUES (:id, :n, :d, :c, 'project', :f, "
            ":at, 'x.memory')"
        ),
        {"id": uuid.uuid4(), "n": name, "d": name, "c": name, "f": forgotten, "at": at},
    )


def test_migration_up_down_on_every_prior_state(scratch_migrations):
    cfg, engine = scratch_migrations
    t0 = datetime(2026, 12, 1, 12, 0, 0)
    command.upgrade(cfg, PREV)
    with engine.begin() as c:
        _insert(c, "plain", t0)
        _insert(c, "unconfirmed", t0)
        _insert(c, "confirmed", t0)
        _insert(c, "overwritten-later", t0 + timedelta(hours=1))
        for name, state in (
            ("unconfirmed", "unconfirmed"),
            ("confirmed", "confirmed"),
            ("overwritten-later", "unconfirmed"),
        ):
            c.execute(
                sa.text(
                    "INSERT INTO remote_memory_reviews (name, state, recorded_at, "
                    "reviewed_at) VALUES (:n, :s, :r, :v)"
                ),
                {"n": name, "s": state, "r": t0 + timedelta(seconds=1),
                 "v": t0 + timedelta(minutes=5) if state == "confirmed" else None},
            )
    command.upgrade(cfg, THIS)
    engine.dispose()
    with engine.connect() as c:
        src = dict(c.execute(sa.text("SELECT name, source_kind FROM memories")).all())
    assert src == {
        "plain": None,
        "unconfirmed": "remote",
        "confirmed": "remote",
        # A later write replaced the remote save: its writer is unknown.
        "overwritten-later": None,
    }
    assert not sa.inspect(engine).has_table("remote_memory_reviews")

    command.downgrade(cfg, PREV)
    engine.dispose()
    with engine.connect() as c:
        reviews = dict(c.execute(sa.text(
            "SELECT name, state FROM remote_memory_reviews")).all())
    assert reviews == {"unconfirmed": "confirmed", "confirmed": "confirmed"}
    assert "source_kind" not in {
        col["name"] for col in sa.inspect(engine).get_columns("memories")
    }
    command.upgrade(cfg, THIS)
    engine.dispose()
    with engine.connect() as c:
        src = dict(c.execute(sa.text("SELECT name, source_kind FROM memories")).all())
    assert src["unconfirmed"] == "remote" and src["plain"] is None
