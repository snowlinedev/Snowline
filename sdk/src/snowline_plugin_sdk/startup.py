"""Startup that waits for the database instead of crash-looping (issue #370).

Every Snowline service migrates its schema in the app lifespan. When Postgres
is down that raised, uvicorn exited, and launchd restarted the service about
every 10 seconds — each start writing a 12 KB chained traceback. One 7.7-day
Postgres outage on the spoke produced 62,000 restarts and 700 MB of log per
service.

`run_when_database_ready` keeps the process alive and retries with a capped
backoff, logging one line per attempt. The service does not listen until the
database answers, so health checks keep failing visibly for the whole outage.

Stdlib only (the package root's import-purity rule, issue #50/#77): the
database driver's exception types are recognised by name, not imported.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

_FIRST_DELAY_SECONDS = 5.0
_MAX_DELAY_SECONDS = 60.0

# What a connection-level failure says, across psycopg and libpq: the server
# is not there, is refusing, or is still starting. An OperationalError raised
# by a statement (lock timeout, deadlock, disk full) matches none of these and
# is not retried.
_UNREACHABLE_MARKERS = (
    "connection is bad",
    "connection failed",
    "connection refused",
    "connection timeout",
    "could not connect",
    "connection to server",
    "the database system is starting up",
    "the database system is shutting down",
    "the database system is in recovery mode",
    "server closed the connection unexpectedly",
)


def is_database_unreachable(exc: BaseException) -> bool:
    """True when `exc`, or anything it was raised from, is the database
    driver saying it could not get a connection."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        cls = type(current)
        if cls.__name__ == "OperationalError" and cls.__module__.split(".", 1)[0] in (
            "sqlalchemy",
            "psycopg",
            "psycopg2",
        ):
            text = str(current).lower()
            if any(marker in text for marker in _UNREACHABLE_MARKERS):
                return True
        current = current.__cause__ or current.__context__
    return False


def _one_line(exc: BaseException) -> str:
    return " ".join(str(exc).split())[:300]


async def run_when_database_ready(
    fn: Callable[[], None],
    *,
    logger: logging.Logger,
    what: str = "startup migration",
    first_delay: float = _FIRST_DELAY_SECONDS,
    max_delay: float = _MAX_DELAY_SECONDS,
) -> None:
    """Run `fn` (the boot migration); while it fails because the database is
    unreachable, log one line and try again after a backoff (5 s doubling to
    60 s). Any other exception propagates unchanged, as before."""
    attempt = 0
    started = time.monotonic()
    while True:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - re-raised unless it is an outage
            if not is_database_unreachable(exc):
                raise
            attempt += 1
            delay = min(first_delay * (2 ** (attempt - 1)), max_delay)
            logger.error(
                "%s: database not reachable (attempt %d, waiting %ds so far); "
                "retrying in %ds: %s: %s",
                what,
                attempt,
                int(time.monotonic() - started),
                int(delay),
                type(exc).__name__,
                _one_line(exc),
            )
            await asyncio.sleep(delay)
            continue
        if attempt:
            logger.info(
                "%s: database reachable again after %d failed attempts (%ds)",
                what,
                attempt,
                int(time.monotonic() - started),
            )
        return
