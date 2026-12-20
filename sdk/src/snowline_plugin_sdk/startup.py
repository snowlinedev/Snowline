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
import os
import signal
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
    "server closed the connection unexpectedly",
    # The database host's name does not resolve (DNS not up yet at boot).
    "failed to resolve host",
    "name or service not known",
    "nodename nor servname provided",
    "temporary failure in name resolution",
)

# The server answered and refused with FATAL. Only these mean "try again
# later"; every other FATAL (database or role does not exist, password
# authentication failed, no pg_hba.conf entry) is a configuration error that
# waiting cannot fix, so it must fail fast and visibly.
_TRANSIENT_FATAL_MARKERS = (
    "the database system is starting up",
    "the database system is shutting down",
    "the database system is in recovery mode",
    "too many clients already",
)

# A connection string the driver rejected before talking to any server.
_CONFIG_ERROR_MARKERS = ("invalid ", "unsupported ", "missing ")


def _is_outage_text(text: str) -> bool:
    if any(marker in text for marker in _TRANSIENT_FATAL_MARKERS):
        return True
    if "fatal:" in text:
        return False
    if any(marker in text for marker in _CONFIG_ERROR_MARKERS):
        return False
    return any(marker in text for marker in _UNREACHABLE_MARKERS)


def is_database_unreachable(exc: BaseException) -> bool:
    """True when `exc`, or anything it was raised from, is the database
    driver saying the server could not be reached (or is still starting).
    False for a configuration error the server or driver reported: a missing
    database or role, a refused login, an invalid connection option."""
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
            if _is_outage_text(str(current).lower()):
                return True
        current = current.__cause__ or current.__context__
    return False


class DatabaseWaitInterrupted(RuntimeError):
    """The process was asked to stop (SIGTERM/SIGINT) while waiting for the
    database. Raised out of the lifespan so the server exits instead of
    ignoring the signal."""


class _StopSignals:
    """While active, SIGTERM/SIGINT set an event the wait can observe, then
    run the handler that was installed before (uvicorn's). uvicorn only
    records the signal and does not look at it until startup completes, so
    without this a service waiting for the database cannot be stopped short of
    SIGKILL. Signal handlers can only be set from the main thread; elsewhere
    (tests, an embedded loop) this is a no-op."""

    def __init__(self) -> None:
        self.event = asyncio.Event()
        self._previous: dict[int, object] = {}
        self._loop = asyncio.get_running_loop()

    def _handle(self, signum, frame) -> None:
        self._loop.call_soon_threadsafe(self.event.set)
        previous = self._previous.get(signum)
        if callable(previous):
            previous(signum, frame)

    def __enter__(self) -> "_StopSignals":
        for signum in (signal.SIGTERM, signal.SIGINT):
            try:
                self._previous[signum] = signal.signal(signum, self._handle)
            except (ValueError, OSError):  # not the main thread
                pass
        return self

    def __exit__(self, *exc_info) -> None:
        for signum, previous in self._previous.items():
            try:
                signal.signal(signum, previous)  # type: ignore[arg-type]
            except (ValueError, OSError, TypeError):
                pass


def _max_wait_seconds() -> float | None:
    """`SNOWLINE_DB_WAIT_MAX_SECONDS`: give up (re-raise) after this long.
    Unset means wait as long as the outage lasts, which is what a service
    under launchd wants; a one-shot boot (a release smoke test) sets it."""
    raw = os.environ.get("SNOWLINE_DB_WAIT_MAX_SECONDS")
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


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
    60 s). Any other exception propagates unchanged, as before, including a
    database configuration error. SIGTERM/SIGINT during the wait raise
    `DatabaseWaitInterrupted`, so the service can be stopped."""
    attempt = 0
    started = time.monotonic()
    max_wait = _max_wait_seconds()
    with _StopSignals() as stop:
        while True:
            try:
                fn()
            except Exception as exc:  # noqa: BLE001 - re-raised unless it is an outage
                if not is_database_unreachable(exc):
                    raise
                waited = time.monotonic() - started
                if max_wait is not None and waited >= max_wait:
                    logger.error(
                        "%s: database still not reachable after %ds "
                        "(SNOWLINE_DB_WAIT_MAX_SECONDS); giving up",
                        what,
                        int(waited),
                    )
                    raise
                attempt += 1
                delay = min(first_delay * (2 ** (attempt - 1)), max_delay)
                logger.error(
                    "%s: database not reachable (attempt %d, waiting %ds so far); "
                    "retrying in %ds: %s: %s",
                    what,
                    attempt,
                    int(waited),
                    int(delay),
                    type(exc).__name__,
                    _one_line(exc),
                )
                try:
                    await asyncio.wait_for(stop.event.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    continue
                logger.error(
                    "%s: asked to stop while waiting for the database; exiting",
                    what,
                )
                raise DatabaseWaitInterrupted(
                    f"{what}: stopped while waiting for the database"
                ) from exc
            if attempt:
                logger.info(
                    "%s: database reachable again after %d failed attempts (%ds)",
                    what,
                    attempt,
                    int(time.monotonic() - started),
                )
            return
