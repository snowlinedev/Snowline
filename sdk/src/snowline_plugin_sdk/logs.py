"""Log hygiene for a long-running Snowline service (issue #370).

A service's stdout/stderr go to files that launchd appends to forever. Left
alone they reached 1 GB per service: one line per health probe, and a full
traceback per failed loop tick for as long as Postgres was down. This module
is the one place that keeps those files bounded and readable:

- `install_log_hygiene()` — call once from the app module. Drops the log lines
  of successful probe traffic, puts a timestamp on every line, and starts a
  daemon thread that caps the size of the files behind stdout/stderr.
- `FailureStreak` — for a loop that swallows per-tick exceptions: one traceback
  when a failure streak starts (or the error changes), one line per repeat,
  one line on recovery.

Stdlib only: the package root's import-purity rule (issue #50/#77) holds for
every module a plugin may import without an extra.
"""

from __future__ import annotations

import logging
import os
import re
import stat
import sys
import threading
import time

log = logging.getLogger("snowline_plugin_sdk.logs")

# --- probe traffic ---------------------------------------------------------

# Requests that arrive, or are sent, every few seconds forever and carry no
# information when they succeed. A failing one (any non-2xx) always logs.
_PROBE_REQUESTS = frozenset(
    {
        ("GET", "/health"),
        ("GET", "/front/health"),
        ("GET", "/standby/local"),
        ("GET", "/stack/report"),
        ("GET", "/replication/manifest"),
        ("POST", "/plugins"),
    }
)


def _is_probe(method: str, path: str) -> bool:
    return (method.upper(), path.split("?", 1)[0]) in _PROBE_REQUESTS


class ProbeAccessLogFilter(logging.Filter):
    """Drops uvicorn's access line for a successful probe request. uvicorn's
    record args are (client_addr, method, path_with_query, http_version,
    status); anything shaped differently passes through."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if not isinstance(args, tuple) or len(args) != 5:
            return True
        _, method, path, _, status_code = args
        if not isinstance(method, str) or not isinstance(path, str):
            return True
        if not isinstance(status_code, int) or not 200 <= status_code < 300:
            return True
        return not _is_probe(method, path)


class ProbeHttpxLogFilter(logging.Filter):
    """Drops httpx's per-request INFO line for a successful outbound probe
    (the platform's health poll, the standby poll, the front's hub probe).
    Every other request, and every failing probe, still traces through."""

    # 'HTTP Request: GET http://host:port/path "HTTP/1.1 200 OK"'
    _LINE_RE = re.compile(r'^HTTP Request: (\S+) \w+://[^/\s]+(/\S*)? "HTTP/[\d.]+ (\d{3})')

    def filter(self, record: logging.LogRecord) -> bool:
        match = self._LINE_RE.match(record.getMessage())
        if match is None:
            return True
        method, path, status_code = match.group(1), match.group(2) or "/", match.group(3)
        if not status_code.startswith("2"):
            return True
        return not _is_probe(method, path)


class SessionChurnLogFilter(logging.Filter):
    """Drops the MCP library's line for closing a stateless request's session
    ("Terminating session: None", one per request)."""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.getMessage() != "Terminating session: None"


# One shared instance each: `addFilter` dedupes by identity, so repeated
# installs (per create_app, several apps in one test process) attach one.
_ACCESS_FILTER = ProbeAccessLogFilter()
_HTTPX_FILTER = ProbeHttpxLogFilter()
_SESSION_FILTER = SessionChurnLogFilter()

# --- timestamps ------------------------------------------------------------

_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S"


class _TimestampedFormatter(logging.Formatter):
    """Prefixes whatever another formatter renders with the record's local
    time, so uvicorn's and the MCP library's handlers keep their own layout."""

    def __init__(self, inner: logging.Formatter | None) -> None:
        super().__init__()
        self._inner = inner or logging.Formatter("%(message)s")

    def format(self, record: logging.LogRecord) -> str:
        stamp = time.strftime(_TIMESTAMP_FORMAT, time.localtime(record.created))
        return f"{stamp} {self._inner.format(record)}"


def _has_asctime(formatter: logging.Formatter | None) -> bool:
    fmt = getattr(formatter, "_fmt", None)
    return isinstance(fmt, str) and "asctime" in fmt


def _timestamp_handlers(logger: logging.Logger) -> None:
    for handler in logger.handlers:
        # Exactly the stream handlers uvicorn and the MCP library install: a
        # subclass (a test runner's capture handler, a rich console) keeps its
        # own layout.
        if type(handler) is not logging.StreamHandler:
            continue
        formatter = handler.formatter
        if isinstance(formatter, _TimestampedFormatter) or _has_asctime(formatter):
            continue
        handler.setFormatter(_TimestampedFormatter(formatter))


# Loggers that own handlers in a uvicorn-served Snowline app: the root (the
# MCP library's basicConfig, or ours) and uvicorn's own three.
_HANDLER_OWNERS = ("", "uvicorn", "uvicorn.error", "uvicorn.access")

# --- size cap --------------------------------------------------------------

_DEFAULT_MAX_MB = 50.0
_DEFAULT_CHECK_SECONDS = 60.0
# After a trim the file keeps this fraction of the cap: the newest lines.
_KEEP_FRACTION = 0.2


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _fd_path(fd: int) -> str | None:
    """The path of the file open on `fd`, when the OS can say."""
    try:
        import fcntl

        getpath = getattr(fcntl, "F_GETPATH", None)
        if getpath is not None:  # macOS
            raw = fcntl.fcntl(fd, getpath, b"\0" * 1024)
            return raw.split(b"\0", 1)[0].decode("utf-8", "surrogateescape") or None
    except (ImportError, OSError):
        pass
    try:
        return os.readlink(f"/proc/self/fd/{fd}")  # Linux
    except OSError:
        return None


def cap_log_file(fd: int, max_bytes: int, keep_bytes: int) -> int:
    """Trim the file open on `fd` to its newest `keep_bytes` when it is a
    regular `*.log` file larger than `max_bytes`. Returns the bytes removed
    (0 when nothing was done).

    Trimming is done in place on the descriptor the process already holds:
    launchd opened it in append mode, so the service keeps writing to the same
    file and no restart, rename or root access is needed. Lines written between
    the read and the truncate are lost; that window is a few milliseconds.

    Only a path ending in `.log`, opened in append mode, is touched, so a test
    runner's capture file or a plain `>` redirect is never trimmed."""
    try:
        info = os.fstat(fd)
    except OSError:
        return 0
    if not stat.S_ISREG(info.st_mode) or info.st_size <= max_bytes:
        return 0
    path = _fd_path(fd)
    if path is None or not path.endswith(".log"):
        return 0
    # Append mode only (how launchd opens the service logs). On a descriptor
    # with its own file offset a concurrent writer lands at the old offset
    # after the truncate and leaves a hole of NUL bytes.
    try:
        import fcntl

        if not fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_APPEND:
            return 0
    except (ImportError, OSError):
        return 0
    keep_bytes = max(0, min(keep_bytes, max_bytes))
    try:
        with open(path, "rb") as reader:
            if os.fstat(reader.fileno()).st_ino != info.st_ino:
                return 0  # the path now names a different file; leave both alone
            reader.seek(max(0, info.st_size - keep_bytes))
            tail = reader.read()
        newline = tail.find(b"\n")
        tail = tail[newline + 1 :] if newline >= 0 else b""
        stamp = time.strftime(_TIMESTAMP_FORMAT)
        marker = (
            f"{stamp} log trimmed: was {info.st_size} bytes, over the "
            f"{max_bytes}-byte cap; kept the newest {len(tail)} bytes\n"
        ).encode()
        os.ftruncate(fd, 0)
        os.write(fd, marker + tail)
    except OSError:
        return 0
    return max(0, info.st_size - len(marker) - len(tail))


def cap_own_logs(max_bytes: int | None = None) -> int:
    """Cap the files behind this process's stdout and stderr. Returns the
    bytes removed. `SNOWLINE_LOG_MAX_MB` sets the cap (default 50)."""
    if max_bytes is None:
        max_bytes = int(_env_float("SNOWLINE_LOG_MAX_MB", _DEFAULT_MAX_MB) * 1024 * 1024)
    keep_bytes = int(max_bytes * _KEEP_FRACTION)
    removed = 0
    seen: set[tuple[int, int]] = set()
    for fd in (1, 2):
        try:
            info = os.fstat(fd)
        except OSError:
            continue
        key = (info.st_dev, info.st_ino)
        if key in seen:  # stdout and stderr share one file on the hub
            continue
        seen.add(key)
        removed += cap_log_file(fd, max_bytes, keep_bytes)
    return removed


_cap_thread_lock = threading.Lock()
_cap_thread: threading.Thread | None = None


def _cap_forever(interval: float) -> None:
    while True:
        try:
            # No flush of sys.stdout/stderr here: a daemon thread holding a
            # buffered stream's lock at interpreter shutdown aborts the
            # process. Buffered lines reach the file on their own.
            cap_own_logs()
        except Exception:  # noqa: BLE001 - a housekeeping thread must not die
            pass
        time.sleep(interval)


def start_log_cap_thread() -> None:
    """Start the daemon thread that caps this process's log files (idempotent).
    `SNOWLINE_LOG_CAP_DISABLED` turns it off."""
    global _cap_thread
    if os.environ.get("SNOWLINE_LOG_CAP_DISABLED"):
        return
    with _cap_thread_lock:
        if _cap_thread is not None and _cap_thread.is_alive():
            return
        interval = _env_float("SNOWLINE_LOG_CAP_CHECK_SECONDS", _DEFAULT_CHECK_SECONDS)
        _cap_thread = threading.Thread(
            target=_cap_forever, args=(interval,), name="snowline-log-cap", daemon=True
        )
        _cap_thread.start()


# --- the one call ----------------------------------------------------------


def install_log_hygiene(*, claim_root: bool = True) -> None:
    """Make this process's logs bounded and datable (idempotent). Call once
    from the service's app module, before or after the MCP surface is built.

    `claim_root=True` suits a service that builds an MCP surface: that library
    sets the root logger to INFO anyway, so claiming it first changes only the
    line format. A process that configures its own logging and leaves the root
    at WARNING (the front) passes `claim_root=False`, or it would start
    logging every library's INFO lines."""
    root = logging.getLogger()
    if claim_root and not root.handlers:
        # Claim the root before the MCP library's `basicConfig("%(message)s")`
        # does; its call is then a no-op and every line carries a level and name.
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
            datefmt=_TIMESTAMP_FORMAT,
        )
    for name in _HANDLER_OWNERS:
        _timestamp_handlers(logging.getLogger(name))
    logging.getLogger("uvicorn.access").addFilter(_ACCESS_FILTER)
    logging.getLogger("httpx").addFilter(_HTTPX_FILTER)
    logging.getLogger("mcp.server.streamable_http").addFilter(_SESSION_FILTER)
    start_log_cap_thread()


# --- repeated failures -----------------------------------------------------


class FailureStreak:
    """Logging for a loop that must outlive any one failing tick.

    `log.exception` on every tick writes a full traceback per tick: about
    12 KB each, 62,000 of them per service during one Postgres outage (issue
    #370). A streak logs the traceback once, when the failure starts or the
    error changes, then one line per repeat, and one line when a tick succeeds
    again.

        streak = FailureStreak(log, "replication delivery tick")
        while True:
            try:
                tick()
            except Exception as exc:
                streak.failed(exc)
            else:
                streak.succeeded()
    """

    def __init__(self, logger: logging.Logger, what: str) -> None:
        self._log = logger
        self._what = what
        self._count = 0
        self._signature: tuple[type, str] | None = None

    @property
    def count(self) -> int:
        """Consecutive failures so far (0 when the last tick succeeded)."""
        return self._count

    def failed(self, exc: BaseException) -> None:
        self._count += 1
        summary = " ".join(str(exc).split())[:300]
        signature = (type(exc), summary)
        if signature != self._signature:
            self._signature = signature
            self._log.error(
                "%s failed; loop continues (failure %d in a row)",
                self._what,
                self._count,
                exc_info=(type(exc), exc, exc.__traceback__),
            )
            return
        self._log.error(
            "%s failed again (failure %d in a row, same error): %s: %s",
            self._what,
            self._count,
            type(exc).__name__,
            summary,
        )

    def succeeded(self) -> None:
        if self._count:
            self._log.info("%s recovered after %d failed ticks", self._what, self._count)
        self._count = 0
        self._signature = None
