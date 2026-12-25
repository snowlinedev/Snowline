"""The #386 migration (`c9d0e1f2a3b4`) on seeded data of every prior state:
plain decisions, unconfirmed / confirmed / rejected remote decisions, and a
rejected superseder (#373). Up, re-run safety, down, and up again, on a
scratch database of its own."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import sqlalchemy as sa
from alembic import command
from sqlalchemy.orm import Session

PREV = "b8c9d0e1f2a3"
THIS = "c9d0e1f2a3b4"
SCOPE_ID = uuid.uuid4()


def _seed(engine) -> dict:
    t0 = datetime(2026, 12, 1, 12, 0, 0)
    ids = {k: uuid.uuid4() for k in (
        "plain", "unconfirmed", "confirmed", "rejected", "chain_a", "chain_b",
    )}
    rows = [
        ("plain", None, 0),
        ("unconfirmed", None, 1),
        ("confirmed", None, 2),
        ("rejected", None, 3),
        ("chain_a", None, 4),
        ("chain_b", "chain_a", 5),
    ]
    with engine.begin() as c:
        for key, sup, i in rows:
            c.execute(
                sa.text(
                    "INSERT INTO decisions (id, scope_id, scope_slug, decision, "
                    "recorded_at, supersedes_id) VALUES (:id, :sid, 'acme/widget', "
                    ":d, :at, :sup)"
                ),
                {"id": ids[key], "sid": SCOPE_ID, "d": f"decision {key}",
                 "at": t0 + timedelta(minutes=i),
                 "sup": ids[sup] if sup else None},
            )
        for key, state in (
            ("unconfirmed", "unconfirmed"),
            ("confirmed", "confirmed"),
            ("rejected", "rejected"),
            ("chain_b", "rejected"),
        ):
            c.execute(
                sa.text(
                    "INSERT INTO remote_decision_reviews (decision_id, state, "
                    "reviewed_at, note) VALUES (:id, :st, :rv, :n)"
                ),
                {"id": ids[key], "st": state,
                 "rv": None if state == "unconfirmed" else t0,
                 "n": "no" if state == "rejected" else None},
            )
    return ids


def _sources(engine) -> dict:
    with engine.connect() as c:
        return {
            r.id: (r.source_kind, r.source_run_id)
            for r in c.execute(
                sa.text("SELECT id, source_kind, source_run_id FROM decisions")
            )
        }


def _reviews(engine) -> dict:
    with engine.connect() as c:
        return {
            r.decision_id: r.state
            for r in c.execute(sa.text("SELECT decision_id, state FROM remote_decision_reviews"))
        }


def _current(engine) -> set[uuid.UUID]:
    from snowline_governance import decisions

    with Session(engine) as s:
        out = decisions.list_decisions(s, SCOPE_ID, "acme/widget", limit=500)
    return {uuid.UUID(r["id"]) for r in out["decisions"]}


def test_upgrade_clears_the_review_state_and_marks_remote(scratch_migrations):
    cfg, engine = scratch_migrations
    command.upgrade(cfg, PREV)
    ids = _seed(engine)
    command.upgrade(cfg, THIS)
    engine.dispose()

    src = _sources(engine)
    remote = ("remote", None)
    assert src[ids["unconfirmed"]] == remote
    assert src[ids["confirmed"]] == remote
    assert src[ids["rejected"]] == remote
    assert src[ids["chain_b"]] == remote
    # Not backfilled as typed: unknown stays unknown.
    assert src[ids["plain"]] == (None, None)
    assert src[ids["chain_a"]] == (None, None)
    # Only the rejections remain.
    assert _reviews(engine) == {ids["rejected"]: "rejected", ids["chain_b"]: "rejected"}

    # Reads: everything that read before, the formerly unconfirmed one in
    # force, rejected ones hidden, and the rejected superseder (#373) does not
    # replace chain_a.
    assert _current(engine) == {
        ids["plain"], ids["unconfirmed"], ids["confirmed"], ids["chain_a"],
    }

    # Re-running the data step changes nothing (the UPDATE only fills NULL).
    with engine.begin() as c:
        c.execute(sa.text(
            "UPDATE decisions SET source_kind = 'remote' WHERE source_kind IS NULL "
            "AND id IN (SELECT decision_id FROM remote_decision_reviews)"
        ))
        c.execute(sa.text("DELETE FROM remote_decision_reviews WHERE state <> 'rejected'"))
    assert _sources(engine) == src


def test_downgrade_restores_an_in_force_review_row_then_upgrades_again(scratch_migrations):
    cfg, engine = scratch_migrations
    command.upgrade(cfg, PREV)
    ids = _seed(engine)
    command.upgrade(cfg, THIS)
    # A decision written remotely AFTER the upgrade (no review row).
    new_id = uuid.uuid4()
    with engine.begin() as c:
        c.execute(
            sa.text(
                "INSERT INTO decisions (id, scope_id, scope_slug, decision, "
                "source_kind) VALUES (:id, :sid, 'acme/widget', 'later', 'remote')"
            ),
            {"id": new_id, "sid": SCOPE_ID},
        )
    command.downgrade(cfg, PREV)
    engine.dispose()
    cols = {c["name"] for c in sa.inspect(engine).get_columns("decisions")}
    assert "source_kind" not in cols and "source_run_id" not in cols
    # The older code reads remote decisions as confirmed (in force, unflagged);
    # rejections are untouched.
    assert _reviews(engine) == {
        ids["unconfirmed"]: "confirmed",
        ids["confirmed"]: "confirmed",
        new_id: "confirmed",
        ids["rejected"]: "rejected",
        ids["chain_b"]: "rejected",
    }
    command.upgrade(cfg, THIS)
    engine.dispose()
    assert _sources(engine)[new_id] == ("remote", None)
    assert set(_reviews(engine).values()) == {"rejected"}
