"""Keep FastMCP from JSON-decoding free-text tool arguments.

FastMCP's `FuncMetadata.pre_parse_json` runs `json.loads` on every string
argument whose annotation is not exactly `str`, to rescue clients that send a
list or object as a JSON-encoded string. For governance that is right for the
container params (`governs: str | list[str] | None`, `code_refs`) and wrong for
every free-text param typed `str | None` — an artifact `body_snapshot`, a
`summary`, a decision `rationale`. A JSON document body (a store listing, a
policy set) arrived as a dict and failed validation; a rationale reading
`null` silently became None (snowlinedev/Snowline#315).

`install_text_safe_pre_parse(mcp)` swaps each registered tool's metadata for a
subclass that hands FastMCP's own pre-parse only the arguments whose param can
hold something other than plain text. Text params reach the tool exactly as
sent, including an explicit `null`. It also rejects
unknown parameters (see `_reject_unknown`) on every tool of the surface, read
and write alike. Call it once, after every tool is registered.
"""

from __future__ import annotations

import enum
import types
import typing
from typing import Any

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.func_metadata import FuncMetadata
from pydantic import PrivateAttr

# Annotations that can only ever be a scalar. Anything not provably made of
# these keeps FastMCP's JSON decode (the safe default: an unresolved forward
# ref, a dataclass or a NewType behaves exactly as it did before this module).
_SCALARS = (str, int, float, bool, type(None))


def is_text_only(annotation: Any) -> bool:
    """True if every value `annotation` admits is a scalar (text, number,
    bool, None, a Literal or an Enum) — so a JSON string sent for it must
    never be decoded into a container."""
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        return is_text_only(typing.get_args(annotation)[0])
    if origin in (typing.Union, types.UnionType):
        return all(is_text_only(a) for a in typing.get_args(annotation))
    if origin is typing.Literal:
        return True
    if annotation is None:
        return True
    if isinstance(annotation, type):
        return issubclass(annotation, (*_SCALARS, enum.Enum))
    return False


def _reject_unknown(meta: FuncMetadata, data: dict[str, Any]) -> None:
    """FastMCP's argument model silently drops parameters it does not know, so
    a misnamed one (`body=` for `body_snapshot=`) ran the tool without it and
    reported success. Refuse instead, naming the stray and the valid ones."""
    valid: set[str] = set()
    for name, info in meta.arg_model.model_fields.items():
        valid.add(name)
        if info.alias:
            valid.add(info.alias)
    unknown = sorted(k for k in data if k not in valid)
    if unknown:
        raise ValueError(
            f"unknown parameter{'s' if len(unknown) > 1 else ''} "
            f"{', '.join(repr(k) for k in unknown)}; valid parameters: "
            f"{', '.join(sorted(valid))}. Nothing was changed."
        )


class TextSafeFuncMetadata(FuncMetadata):
    """`FuncMetadata` whose JSON pre-parse never touches a text-only param.
    Everything else goes through FastMCP's own `pre_parse_json` unchanged."""

    _text_keys: frozenset[str] = PrivateAttr(default=frozenset())
    _scalar_rejects: dict[str, tuple[type, ...]] = PrivateAttr(default_factory=dict)

    def pre_parse_json(self, data: dict[str, Any]) -> dict[str, Any]:
        _reject_unknown(self, data)
        decodable = {k: v for k, v in data.items() if k not in self._text_keys}
        parsed = super().pre_parse_json(decodable)
        # A string param that also takes a container (`section: str |
        # list[str]`) must not lose the string to a JSON scalar its
        # annotation cannot hold: `"null"` decoding to None would only fail
        # validation. Keep the text as sent instead. (FastMCP itself already
        # keeps a string that decodes to a str, number or bool.)
        for key, rejected in self._scalar_rejects.items():
            if (
                key in parsed
                and isinstance(decodable.get(key), str)
                and isinstance(parsed[key], rejected)
            ):
                parsed[key] = decodable[key]
        return {**data, **parsed}


def _text_keys(meta: FuncMetadata) -> frozenset[str]:
    keys: set[str] = set()
    for name, info in meta.arg_model.model_fields.items():
        if is_text_only(info.annotation):
            keys.add(name)
            if info.alias:
                keys.add(info.alias)
    return frozenset(keys)


def _members(annotation: Any) -> set[Any]:
    origin = typing.get_origin(annotation)
    if origin is typing.Annotated:
        return _members(typing.get_args(annotation)[0])
    if origin in (typing.Union, types.UnionType):
        out: set[Any] = set()
        for a in typing.get_args(annotation):
            out |= _members(a)
        return out
    if annotation is None:
        return {type(None)}
    return {annotation}


def _scalar_rejects(meta: FuncMetadata) -> dict[str, tuple[type, ...]]:
    """For each non-text param that admits plain `str` but not None: the
    decoded type (NoneType) to revert to the original string in
    `TextSafeFuncMetadata`. None is the only JSON scalar FastMCP's own
    pre-parse lets through for such a param."""
    out: dict[str, tuple[type, ...]] = {}
    for name, info in meta.arg_model.model_fields.items():
        if is_text_only(info.annotation):
            continue
        members = _members(info.annotation)
        if str not in members:
            continue
        rejected = tuple(t for t in (type(None),) if t not in members)
        if rejected:
            out[name] = rejected
            if info.alias:
                out[info.alias] = rejected
    return out


def install_text_safe_pre_parse(mcp: FastMCP) -> None:
    """Swap every registered tool's metadata for `TextSafeFuncMetadata`."""
    for tool in mcp._tool_manager.list_tools():
        meta = tool.fn_metadata
        if isinstance(meta, TextSafeFuncMetadata):
            continue
        safe = TextSafeFuncMetadata.model_construct(
            **{name: getattr(meta, name) for name in type(meta).model_fields}
        )
        safe._text_keys = _text_keys(meta)
        safe._scalar_rejects = _scalar_rejects(meta)
        tool.fn_metadata = safe
