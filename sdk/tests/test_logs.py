"""Log hygiene (issue #370): probe filters, timestamps, the size cap, and
one-traceback-per-streak failure logging."""

from __future__ import annotations

import logging
import os
import re
import time

import pytest

from snowline_plugin_sdk import logs
from snowline_plugin_sdk.logs import (
    FailureStreak,
    ProbeAccessLogFilter,
    ProbeHttpxLogFilter,
    SessionChurnLogFilter,
    cap_log_file,
)


def _access(method: str, path: str, status: int) -> logging.LogRecord:
    return logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:5", method, path, "1.1", status), None,
    )


def _httpx(line: str) -> logging.LogRecord:
    return logging.LogRecord("httpx", logging.INFO, __file__, 1, line, None, None)


@pytest.mark.parametrize(
    ("method", "path", "status", "kept"),
    [
        ("GET", "/health", 200, False),
        ("GET", "/health?deep=1", 200, False),
        ("POST", "/plugins", 200, False),
        ("POST", "/plugins", 201, False),
        ("GET", "/standby/local", 200, False),
        ("GET", "/health", 503, True),  # a failing probe always logs
        ("POST", "/plugins", 422, True),
        ("GET", "/plugins", 200, True),  # only the heartbeat POST is a probe
        ("POST", "/mcp", 200, True),
        ("GET", "/healthz", 200, True),
    ],
)
def test_access_filter_drops_only_successful_probes(method, path, status, kept):
    assert ProbeAccessLogFilter().filter(_access(method, path, status)) is kept


def test_access_filter_passes_records_it_does_not_recognise():
    record = logging.LogRecord("uvicorn.access", logging.INFO, __file__, 1, "plain", None, None)
    assert ProbeAccessLogFilter().filter(record) is True


@pytest.mark.parametrize(
    ("line", "kept"),
    [
        ('HTTP Request: GET http://127.0.0.1:8801/health "HTTP/1.1 200 OK"', False),
        ('HTTP Request: GET http://127.0.0.1:8850/front/health "HTTP/1.1 200 OK"', False),
        ('HTTP Request: GET http://100.91.164.87:8848/stack/report "HTTP/1.1 200 OK"', False),
        ('HTTP Request: GET http://h:1/replication/manifest "HTTP/1.1 200 OK"', False),
        ('HTTP Request: POST http://127.0.0.1:8848/plugins "HTTP/1.1 200 OK"', False),
        ('HTTP Request: GET http://127.0.0.1:8801/health "HTTP/1.1 503 Service Unavailable"', True),
        ('HTTP Request: GET http://127.0.0.1:8848/scopes/turtlesedge "HTTP/1.1 200 OK"', True),
        ('HTTP Request: POST http://h:1/via/pm/events/ingest "HTTP/1.1 200 OK"', True),
        ("something else entirely", True),
    ],
)
def test_httpx_filter_drops_only_successful_probes(line, kept):
    assert ProbeHttpxLogFilter().filter(_httpx(line)) is kept


def test_session_churn_filter():
    f = SessionChurnLogFilter()
    assert f.filter(_httpx("Terminating session: None")) is False
    assert f.filter(_httpx("Terminating session: abc123")) is True


def test_timestamp_wraps_an_existing_formatter_once():
    logger = logging.getLogger("test_logs.timestamp")
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s:%(message)s"))
    logger.addHandler(handler)
    try:
        logs._timestamp_handlers(logger)
        logs._timestamp_handlers(logger)  # idempotent
        record = logging.LogRecord("x", logging.INFO, __file__, 1, "hello", None, None)
        out = handler.format(record)
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d INFO:hello", out), out
    finally:
        logger.removeHandler(handler)


def test_timestamp_leaves_a_formatter_that_already_has_one():
    logger = logging.getLogger("test_logs.timestamp2")
    handler = logging.StreamHandler()
    formatter = logging.Formatter("%(asctime)s %(message)s")
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    try:
        logs._timestamp_handlers(logger)
        assert handler.formatter is formatter
    finally:
        logger.removeHandler(handler)


def _fill(path, lines: int) -> int:
    with open(path, "w") as fh:
        for i in range(lines):
            fh.write(f"line {i:06d} {'x' * 80}\n")
    return os.path.getsize(path)


def test_cap_trims_in_place_and_keeps_the_newest_lines(tmp_path):
    path = tmp_path / "snowline-test.err.log"
    size = _fill(path, 2000)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND)
    try:
        removed = cap_log_file(fd, max_bytes=size // 2, keep_bytes=10_000)
        assert removed > 0
        os.write(fd, b"written after the trim\n")
    finally:
        os.close(fd)
    text = path.read_text()
    lines = text.splitlines()
    assert "log trimmed" in lines[0]
    assert lines[1].startswith("line ")  # no partial first line
    assert lines[-2].startswith("line 001999")
    assert lines[-1] == "written after the trim"
    assert os.path.getsize(path) < 11_000
    assert "\0" not in text  # the writer did not leave a hole


def test_cap_leaves_a_descriptor_not_opened_for_append_alone(tmp_path):
    """A descriptor with its own offset is never trimmed: a concurrent writer
    would land at the old offset and leave a hole of NUL bytes."""
    path = tmp_path / "snowline-test.out.log"
    size = _fill(path, 2000)
    fd = os.open(path, os.O_WRONLY)
    try:
        os.lseek(fd, 0, os.SEEK_END)
        assert cap_log_file(fd, max_bytes=size // 2, keep_bytes=10_000) == 0
    finally:
        os.close(fd)
    assert path.stat().st_size == size


def test_cap_under_concurrent_append_writers(tmp_path):
    """The launchd shape: several threads appending while the cap trims. No
    NUL holes, no torn lines, and the file stays near the cap."""
    import threading

    path = tmp_path / "snowline-busy.log"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    stop = threading.Event()
    line = b"x" * 99 + b"\n"

    def write() -> None:
        while not stop.is_set():
            os.write(fd, line)

    writers = [threading.Thread(target=write) for _ in range(4)]
    for w in writers:
        w.start()
    try:
        trims = 0
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            trims += cap_log_file(fd, max_bytes=200_000, keep_bytes=40_000) > 0
            time.sleep(0.005)
    finally:
        stop.set()
        for w in writers:
            w.join()
        os.close(fd)
    data = path.read_bytes()
    assert trims > 0
    assert b"\0" not in data
    body = [ln for ln in data.split(b"\n") if ln and b"log trimmed" not in ln]
    assert all(ln == b"x" * 99 for ln in body)


def test_install_does_not_raise_the_root_level_when_asked_not_to():
    """The front keeps its root at WARNING: hygiene must not turn on every
    library's INFO lines there."""
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    root.handlers[:] = []
    root.setLevel(logging.WARNING)
    try:
        logs.install_log_hygiene(claim_root=False)
        assert root.level == logging.WARNING and root.handlers == []
    finally:
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


def test_cap_leaves_small_files_and_non_log_files_alone(tmp_path):
    small = tmp_path / "small.log"
    size = _fill(small, 10)
    other = tmp_path / "capture.txt"
    other_size = _fill(other, 2000)
    for path, expected in ((small, size), (other, other_size)):
        fd = os.open(path, os.O_WRONLY | os.O_APPEND)
        try:
            assert cap_log_file(fd, max_bytes=1000 if path is other else 10**9, keep_bytes=100) == 0
        finally:
            os.close(fd)
        assert os.path.getsize(path) == expected


def test_failure_streak_logs_one_traceback_then_one_line_per_repeat(caplog):
    logger = logging.getLogger("test_logs.streak")
    streak = FailureStreak(logger, "delivery tick")

    def boom(message: str) -> Exception:
        try:
            raise RuntimeError(message)
        except RuntimeError as exc:
            return exc

    with caplog.at_level(logging.INFO, logger=logger.name):
        streak.succeeded()  # nothing to report
        streak.failed(boom("db down"))
        streak.failed(boom("db down"))
        streak.failed(boom("db down"))
        streak.failed(boom("different"))
        streak.succeeded()
        streak.failed(boom("db down"))

    with_traceback = [r for r in caplog.records if r.exc_info]
    assert [r.getMessage() for r in with_traceback] == [
        "delivery tick failed; loop continues (failure 1 in a row)",
        "delivery tick failed; loop continues (failure 4 in a row)",
        "delivery tick failed; loop continues (failure 1 in a row)",
    ]
    messages = [r.getMessage() for r in caplog.records]
    assert "delivery tick failed again (failure 3 in a row, same error): RuntimeError: db down" in messages
    assert "delivery tick recovered after 4 failed ticks" in messages
    assert len(messages) == 6
