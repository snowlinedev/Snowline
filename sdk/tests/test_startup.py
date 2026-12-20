"""Startup waits for the database instead of exiting (issue #370)."""

from __future__ import annotations

import asyncio
import logging

import pytest

from snowline_plugin_sdk.startup import is_database_unreachable, run_when_database_ready


def _unreachable() -> Exception:
    import psycopg
    from sqlalchemy.exc import OperationalError

    inner = psycopg.OperationalError(
        'connection is bad: connection to server on socket "/tmp/.s.PGSQL.5432" '
        "failed: No such file or directory"
    )
    try:
        raise OperationalError("connect", None, inner) from inner
    except OperationalError as exc:
        return exc


def test_recognises_the_outage_from_issue_370():
    assert is_database_unreachable(_unreachable())


def test_other_errors_are_not_an_outage():
    from sqlalchemy.exc import OperationalError

    assert not is_database_unreachable(RuntimeError("connection refused"))
    assert not is_database_unreachable(
        OperationalError("ALTER TABLE", None, Exception("canceling statement due to lock timeout"))
    )


def test_retries_until_the_database_answers(caplog):
    calls = []

    def migrate() -> None:
        calls.append(1)
        if len(calls) < 4:
            raise _unreachable()

    logger = logging.getLogger("test_startup")
    with caplog.at_level(logging.INFO, logger=logger.name):
        asyncio.run(
            run_when_database_ready(migrate, logger=logger, first_delay=0.001, max_delay=0.002)
        )
    assert len(calls) == 4
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 3
    assert all(r.exc_info is None for r in errors)  # one line each, no traceback
    assert all("\n" not in r.getMessage() for r in errors)
    assert "attempt 3" in errors[-1].getMessage()
    assert "reachable again after 3 failed attempts" in caplog.records[-1].getMessage()


def test_a_real_migration_error_still_raises():
    def migrate() -> None:
        raise ValueError("bad revision")

    with pytest.raises(ValueError):
        asyncio.run(run_when_database_ready(migrate, logger=logging.getLogger("test_startup")))
