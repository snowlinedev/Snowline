"""Where a write came from: the source mark (Snowline#386, decision 5331f8af).

Every decision, memory, work item and note records the session that wrote it.
The mark is provenance only: it never changes whether a record is in force.

Three kinds:

  * ``typed``  - an operator session on the tailnet ``main`` surface;
  * ``remote`` - the public remote front (the ``remote`` surface);
  * ``musher`` - a Musher run, with the run's id.

A Musher run names itself with the request header ``X-Snowline-Musher-Run``
on its MCP requests. The platform gateway passes exactly that header through
to the plugin surface it routes the call to (``snowline_platform.gateway``).
A plugin tool reads it from the MCP SDK's per-request context
(``mcp.server.lowlevel.server.request_ctx`` - its ``.request`` is the
Starlette request the stateless streamable-HTTP transport is serving), so no
tool signature changes. An invalid value is ignored (the write is ``typed``):
this is provenance on a trusted tailnet, not a security control.

Read shape on every record: ``{"kind": ..., "run_id": ...}``, or ``None``
when the record predates the mark ("not recorded").

Stdlib-only at import; ``mcp`` is imported lazily, so this module is safe in
the dependency-free SDK root install (it then always answers "no header").
"""

from __future__ import annotations

import re

MUSHER_RUN_HEADER = "X-Snowline-Musher-Run"

SOURCE_TYPED = "typed"
SOURCE_REMOTE = "remote"
SOURCE_MUSHER = "musher"
SOURCE_KINDS: tuple[str, ...] = (SOURCE_TYPED, SOURCE_REMOTE, SOURCE_MUSHER)

RUN_ID_MAX = 100
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,%d}$" % RUN_ID_MAX)


def valid_run_id(value: object) -> str | None:
    """`value` stripped when it is a usable run id (1-100 characters of
    ``[A-Za-z0-9._:-]``), else None."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if _RUN_ID_RE.match(value) else None


def request_header(name: str) -> str | None:
    """The value of header `name` on the MCP request being served, or None
    outside a request (a direct call, a test, a non-HTTP transport)."""
    try:
        from mcp.server.lowlevel.server import request_ctx
    except ImportError:  # the SDK root install has no `mcp`
        return None
    ctx = request_ctx.get(None)
    request = getattr(ctx, "request", None) if ctx is not None else None
    headers = getattr(request, "headers", None)
    if headers is None:
        return None
    try:
        return headers.get(name)
    except Exception:  # noqa: BLE001 - provenance must never fail a write
        return None


def musher_run_id() -> str | None:
    """The valid Musher run id on the current request, else None."""
    return valid_run_id(request_header(MUSHER_RUN_HEADER))


def write_source(*, remote: bool = False) -> tuple[str, str | None]:
    """The `(kind, run_id)` to stamp on a write made now.

    `remote=True` (the remote surface) is always ``("remote", None)``: the
    header is ignored there. Otherwise ``("musher", <id>)`` when the request
    carries a valid run header, else ``("typed", None)``."""
    if remote:
        return SOURCE_REMOTE, None
    run_id = musher_run_id()
    if run_id is not None:
        return SOURCE_MUSHER, run_id
    return SOURCE_TYPED, None


def source_out(kind: str | None, run_id: str | None) -> dict | None:
    """The read shape: ``{"kind", "run_id"}``, or None when not recorded."""
    if not kind:
        return None
    return {"kind": kind, "run_id": run_id}


def source_from_payload(value: object) -> tuple[str | None, str | None]:
    """A replicated `source` value back to `(kind, run_id)`. Tolerant: an
    unknown kind or a malformed value reads as not recorded rather than
    failing the apply (every apply exception parks the stream)."""
    if not isinstance(value, dict):
        return None, None
    kind = value.get("kind")
    if kind not in SOURCE_KINDS:
        return None, None
    run_id = valid_run_id(value.get("run_id")) if kind == SOURCE_MUSHER else None
    return kind, run_id


def parse_source_filter(value: str | None) -> str | None:
    """Validate a `source` read filter (`typed` / `remote` / `musher`)."""
    if value is None:
        return None
    value = value.strip().lower()
    if not value:
        return None
    if value not in SOURCE_KINDS:
        raise ValueError(
            f"source must be one of {', '.join(SOURCE_KINDS)}; got {value!r}"
        )
    return value


__all__ = [
    "MUSHER_RUN_HEADER",
    "RUN_ID_MAX",
    "SOURCE_KINDS",
    "SOURCE_MUSHER",
    "SOURCE_REMOTE",
    "SOURCE_TYPED",
    "musher_run_id",
    "parse_source_filter",
    "request_header",
    "source_from_payload",
    "source_out",
    "valid_run_id",
    "write_source",
]
