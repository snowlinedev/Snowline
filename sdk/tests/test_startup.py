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


# --- classification against what the driver really raises (review of #377) ---


def _op(message: str) -> Exception:
    import psycopg
    from sqlalchemy.exc import OperationalError

    inner = psycopg.OperationalError(message)
    try:
        raise OperationalError("connect", None, inner) from inner
    except OperationalError as exc:
        return exc


def test_a_real_refused_connection_is_an_outage():
    import sqlalchemy as sa

    engine = sa.create_engine("postgresql+psycopg://127.0.0.1:1/x")
    with pytest.raises(sa.exc.OperationalError) as caught:
        engine.connect()
    assert is_database_unreachable(caught.value)


@pytest.mark.parametrize(
    "message",
    [
        "failed to resolve host 'db.invalid': [Errno 8] nodename nor servname provided, or not known",
        'connection failed: connection to server at "10.0.0.5", port 5432 failed: '
        "FATAL:  the database system is starting up",
        'connection failed: connection to server on socket "/tmp/.s.PGSQL.5432" failed: '
        "FATAL:  sorry, too many clients already",
    ],
)
def test_transient_failures_are_waited_out(message):
    assert is_database_unreachable(_op(message))


@pytest.mark.parametrize(
    "message",
    [
        'connection failed: connection to server on socket "/tmp/.s.PGSQL.5432" failed: '
        'FATAL:  database "nope" does not exist',
        'connection failed: connection to server on socket "/tmp/.s.PGSQL.5432" failed: '
        'FATAL:  role "nope" does not exist',
        'connection failed: connection to server at "127.0.0.1", port 5432 failed: '
        'FATAL:  password authentication failed for user "snowline"',
        'connection is bad: invalid sslmode value: "bogus"',
    ],
)
def test_configuration_errors_fail_fast(message):
    """Waiting cannot fix these; retrying forever would hide them."""
    exc = _op(message)
    assert not is_database_unreachable(exc)
    with pytest.raises(type(exc)):
        asyncio.run(
            run_when_database_ready(
                lambda: (_ for _ in ()).throw(exc), logger=logging.getLogger("test_startup")
            )
        )


def test_max_wait_gives_up(monkeypatch):
    monkeypatch.setenv("SNOWLINE_DB_WAIT_MAX_SECONDS", "0.01")

    def migrate() -> None:
        raise _unreachable()

    with pytest.raises(Exception) as caught:
        asyncio.run(
            run_when_database_ready(
                migrate, logger=logging.getLogger("test_startup"),
                first_delay=0.005, max_delay=0.005,
            )
        )
    assert is_database_unreachable(caught.value)


_SIGNAL_SCRIPT = """
import asyncio, logging, sys
import psycopg
from snowline_plugin_sdk.startup import DatabaseWaitInterrupted, run_when_database_ready

def migrate():
    raise psycopg.OperationalError("connection failed: connection refused")

async def main():
    print("waiting", flush=True)
    try:
        await run_when_database_ready(migrate, logger=logging.getLogger("t"))
    except DatabaseWaitInterrupted:
        sys.exit(42)

asyncio.run(main())
"""


def test_sigterm_ends_the_wait(tmp_path):
    """A service waiting for the database must stop when asked (uvicorn alone
    ignores SIGTERM until startup completes)."""
    import signal
    import subprocess
    import sys

    proc = subprocess.Popen(
        [sys.executable, "-c", _SIGNAL_SCRIPT],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )
    try:
        assert proc.stdout.readline().strip() == "waiting"
        import time

        time.sleep(0.5)  # inside the first backoff sleep (5s)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=10) == 42
    finally:
        if proc.poll() is None:
            proc.kill()
