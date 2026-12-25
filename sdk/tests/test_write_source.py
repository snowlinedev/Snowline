"""`snowline_plugin_sdk.write_source` (Snowline#386): run-id validation, the
read shape, tolerant payload parsing, and the no-request fallback. The header
path through a real MCP request is covered end to end in the platform's
`tests/test_gateway_forward_headers.py` and each plugin's `test_source_mark`."""

from __future__ import annotations

import pytest

from snowline_plugin_sdk.write_source import (
    MUSHER_RUN_HEADER,
    parse_source_filter,
    request_header,
    source_from_payload,
    source_out,
    valid_run_id,
    write_source,
)


@pytest.mark.parametrize("value", ["r", "run-42", "a.b_c:d-1", "x" * 100, "  padded  "])
def test_valid_run_ids(value):
    assert valid_run_id(value) == value.strip()


@pytest.mark.parametrize(
    "value", [None, "", "   ", "x" * 101, "has space", "a/b", "semi;", "caf\u00e9", 42]
)
def test_invalid_run_ids(value):
    assert valid_run_id(value) is None


def test_outside_a_request_everything_is_typed():
    assert request_header(MUSHER_RUN_HEADER) is None
    assert write_source() == ("typed", None)
    assert write_source(remote=True) == ("remote", None)


def test_read_shape():
    assert source_out(None, None) is None
    assert source_out("musher", "r1") == {"kind": "musher", "run_id": "r1"}


@pytest.mark.parametrize(
    "value, want",
    [
        ({"kind": "remote", "run_id": None}, ("remote", None)),
        ({"kind": "musher", "run_id": "r1"}, ("musher", "r1")),
        ({"kind": "musher", "run_id": "bad id"}, ("musher", None)),
        ({"kind": "typed", "run_id": "ignored"}, ("typed", None)),
        ({"kind": "martian"}, (None, None)),
        ("remote", (None, None)),
        (None, (None, None)),
    ],
)
def test_source_from_payload_is_tolerant(value, want):
    assert source_from_payload(value) == want


def test_parse_source_filter():
    assert parse_source_filter(None) is None
    assert parse_source_filter(" Remote ") == "remote"
    with pytest.raises(ValueError, match="source must be one of"):
        parse_source_filter("martian")
