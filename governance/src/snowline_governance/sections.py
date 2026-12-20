"""Artifact sections: a derived view of a version's body (artifact-sections.md).

A section is a markdown ATX heading and the text under it, up to the next
heading of any level. Sections are a PURE function of `body_snapshot`, like
the derived title (`artifacts.derive_title`): nothing is stored, so every
version is addressable by section the moment it exists.

This module has no database or SQLAlchemy imports. It provides:

  - `iter_lines`: the line scanner with the fence rule, shared with
    `artifacts.derive_title` so the two can never disagree about what is code.
  - `parse`: body -> `Section` list (own text, level, heading, parent, path
    id, metadata from the `<!-- snowline: ... -->` line, effective metadata).
  - `count`: the section count without building the list.
  - `resolve`: a reference (full id or unique trailing path segments) ->
    one section, or `SectionResolutionError` carrying the candidates.
  - `normalize_meta_filter` / `matches_meta`: the fail-closed meta filter.
  - `subtree`: a section plus its descendants, in document order.
  - `pack`: the whole-section char-budget packing used by the section read.
"""

from __future__ import annotations

import difflib
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterator

PREAMBLE_ID = "_preamble"
MAX_CANDIDATES = 20

# An ATX heading, matched against the STRIPPED line (the same normalisation
# `derive_title` applies): one to six `#` then whitespace then text. Because
# the line is stripped, `## ` (no text) does not match.
_HEADING_RE = re.compile(r"(#{1,6})\s")
_META_LINE_RE = re.compile(r"<!--\s*snowline:(.*?)-->", re.DOTALL)
_PAIR_RE = re.compile(r"([a-z][a-z0-9_-]*)=([A-Za-z0-9._:/-]+)")
_EXPLICIT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


class SectionResolutionError(ValueError):
    """A section reference matched no section or more than one. `candidates`
    lists the ids the caller can choose from (every match when ambiguous; the
    closest ids when nothing matched)."""

    def __init__(self, ref: str, candidates: list[str], ambiguous: bool):
        self.ref = ref
        self.candidates = candidates
        self.ambiguous = ambiguous
        if ambiguous:
            msg = (
                f"section {ref!r} is ambiguous: it matches {len(candidates)} "
                f"sections. Pass one of these ids: {', '.join(candidates)}"
            )
        elif candidates:
            msg = (
                f"no section {ref!r}. Closest ids: {', '.join(candidates)}. "
                "Read get_artifact_outline for the full list."
            )
        else:
            msg = (
                f"no section {ref!r}. Read get_artifact_outline for the "
                "section ids of this version."
            )
        super().__init__(msg)


@dataclass
class Section:
    """One section of a body. `text` is its OWN text (heading line included,
    descendants excluded); `start`/`end` are its char offsets in the body."""

    id: str
    heading: str | None
    level: int
    parent_id: str | None
    index: int
    start: int
    end: int
    text: str
    own_meta: dict[str, str] = field(default_factory=dict)
    meta: dict[str, str] = field(default_factory=dict)
    meta_errors: list[str] = field(default_factory=list)
    explicit_id: str | None = None
    children: list[str] = field(default_factory=list)

    @property
    def chars(self) -> int:
        return len(self.text)


# --- line scanning (shared with artifacts.derive_title) ----------------------


def is_fence(stripped: str) -> bool:
    """True when a stripped line opens or closes a fenced code block."""
    return stripped.startswith(("```", "~~~"))


def iter_lines(body: str) -> Iterator[tuple[str, str, bool]]:
    """Yield `(line, stripped, is_code)` for every line of `body`, line endings
    kept on `line` (so the lines concatenate back to `body`). `is_code` is True
    for a fence line and for every line inside a fence.

    The fence rule is deliberately the one `derive_title` has always used: any
    stripped line starting with ``` or ~~~ toggles the fence state (the two
    markers are not distinguished, and indentation is ignored). `derive_title`
    calls this, so sections and the derived title cannot drift apart."""
    in_fence = False
    for line in body.splitlines(keepends=True):
        stripped = line.strip()
        if is_fence(stripped):
            in_fence = not in_fence
            yield line, stripped, True
            continue
        yield line, stripped, in_fence


def heading_of(stripped: str) -> tuple[int, str] | None:
    """`(level, heading text)` when a stripped, non-code line is an ATX
    heading, else None. The text is derived exactly as `derive_title` derives
    it (hash markers and surrounding whitespace stripped)."""
    m = _HEADING_RE.match(stripped)
    if m is None:
        return None
    return len(m.group(1)), stripped.lstrip("#").strip()


# --- slugs and metadata -------------------------------------------------------


def slugify(text: str) -> str:
    """Unicode NFKD, combining marks dropped (so `é` becomes `e`, not `e-`),
    lowercased, every run of characters that is not a letter or digit becomes
    one `-`, leading/trailing `-` stripped. Empty becomes `section`."""
    decomposed = unicodedata.normalize("NFKD", text)
    base = "".join(
        ch for ch in decomposed if not unicodedata.category(ch).startswith("M")
    ).lower()
    out: list[str] = []
    pending_dash = False
    for ch in base:
        if ch.isalnum():
            if pending_dash and out:
                out.append("-")
            pending_dash = False
            out.append(ch)
        else:
            pending_dash = True
    return "".join(out) or "section"


def parse_meta_line(stripped: str) -> tuple[dict[str, str], list[str]] | None:
    """Parse a `<!-- snowline: k=v ... -->` line. None when the line is not a
    snowline metadata comment (any other comment is ordinary text). Malformed
    pairs and repeated keys are reported in the returned error list, never
    raised; a repeated key keeps its last value."""
    m = _META_LINE_RE.fullmatch(stripped)
    if m is None:
        return None
    pairs: dict[str, str] = {}
    errors: list[str] = []
    for token in m.group(1).split():
        pm = _PAIR_RE.fullmatch(token)
        if pm is None:
            errors.append(
                f"malformed pair {token!r}: expected key=value, key matching "
                "[a-z][a-z0-9_-]* and value matching [A-Za-z0-9._:/-]+"
            )
            continue
        key, value = pm.group(1), pm.group(2)
        if key in pairs:
            errors.append(f"key {key!r} given more than once; the last value is used")
        pairs[key] = value
    return pairs, errors


def _first_meta(lines: list[str]) -> tuple[dict[str, str], list[str]]:
    """Metadata from the first non-blank line AFTER the heading line of a
    section's own lines (`lines[0]` is the heading). Only that one line is
    considered; a metadata comment further down is ordinary text."""
    for line in lines[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        parsed = parse_meta_line(stripped)
        return parsed if parsed is not None else ({}, [])
    return {}, []


# --- parsing -----------------------------------------------------------------


def _split(body: str) -> list[tuple[int, str | None, list[str]]]:
    """Split a body into raw chunks `(level, heading, lines)`: the text before
    the first heading (level 0, heading None) then one chunk per heading."""
    chunks: list[tuple[int, str | None, list[str]]] = [(0, None, [])]
    for line, stripped, is_code in iter_lines(body):
        h = None if is_code else heading_of(stripped)
        if h is not None:
            chunks.append((h[0], h[1], [line]))
        else:
            chunks[-1][2].append(line)
    return chunks


def parse(body: str | None) -> list[Section]:
    """Parse a body into its sections, in document order.

    Concatenating every section's `text` reproduces the body exactly, for any
    body that has at least one section (the round-trip invariant). A body that
    is empty or only whitespace has no sections. Text before the first heading
    becomes the `_preamble` section (level 0, no heading) only when it is not
    blank; leading blank lines before the first heading are kept at the start
    of the first section's own text instead, so the invariant still holds."""
    if not body:
        return []
    chunks = _split(body)
    _, _, pre_lines = chunks[0]
    pre_text = "".join(pre_lines)
    heading_chunks = chunks[1:]
    if not pre_text.strip():
        if not heading_chunks:
            return []
        # Blank text before the first heading: fold it into that section.
        lvl, head, lines = heading_chunks[0]
        heading_chunks[0] = (lvl, head, [pre_text, *lines] if pre_text else lines)
        pre_text = ""

    out: list[Section] = []
    pos = 0
    if pre_text:
        out.append(
            Section(
                id=PREAMBLE_ID,
                heading=None,
                level=0,
                parent_id=None,
                index=0,
                start=0,
                end=len(pre_text),
                text=pre_text,
            )
        )
        pos = len(pre_text)

    # Stack of open heading sections (the preamble is never a parent).
    stack: list[Section] = []
    used: dict[str | None, set[str]] = {}
    for level, heading, lines in heading_chunks:
        text = "".join(lines)
        # The heading line is the first line that is not the folded blank
        # prefix; metadata is read from the first non-blank line after it.
        heading_at = 0
        if lines and not lines[0].strip():
            heading_at = 1
        own_meta, meta_errors = _first_meta(lines[heading_at:])

        while stack and stack[-1].level >= level:
            stack.pop()
        parent = stack[-1] if stack else None
        parent_id = parent.id if parent else None

        segment = slugify(heading or "")
        explicit = own_meta.pop("id", None)
        explicit_id = None
        if explicit is not None:
            if _EXPLICIT_ID_RE.fullmatch(explicit):
                explicit_id = explicit.lower()
                segment = explicit_id
            else:
                meta_errors.append(
                    f"id={explicit!r} ignored: an explicit id must match "
                    "[A-Za-z0-9][A-Za-z0-9_-]* (one path segment, no '/')"
                )
        siblings = used.setdefault(parent_id, set())
        if segment in siblings:
            if explicit_id is not None:
                meta_errors.append(
                    f"id={explicit_id!r} is already used by a sibling; "
                    "a numeric suffix was added"
                )
            n = 2
            while f"{segment}-{n}" in siblings:
                n += 1
            segment = f"{segment}-{n}"
        siblings.add(segment)
        sid = f"{parent_id}/{segment}" if parent_id else segment

        effective = dict(parent.meta) if parent else {}
        effective.update(own_meta)
        sec = Section(
            id=sid,
            heading=heading,
            level=level,
            parent_id=parent_id,
            index=len(out),
            start=pos,
            end=pos + len(text),
            text=text,
            own_meta=own_meta,
            meta=effective,
            meta_errors=meta_errors,
            explicit_id=explicit_id,
        )
        if parent is not None:
            parent.children.append(sid)
        out.append(sec)
        stack.append(sec)
        pos += len(text)
    return out


def count(body: str | None) -> int:
    """`len(parse(body))` without building the sections (the cheap signal
    version headers carry as `section_count`)."""
    if not body:
        return 0
    n = 0
    pre_blank = True
    seen_heading = False
    for _line, stripped, is_code in iter_lines(body):
        if not is_code and heading_of(stripped) is not None:
            n += 1
            seen_heading = True
        elif not seen_heading and stripped:
            pre_blank = False
    return n + (0 if pre_blank else 1)


# --- lookup ------------------------------------------------------------------


def _norm_ref(ref: str) -> str:
    return ref.strip().strip("/").lower()


def resolve(sections: list[Section], ref: str) -> Section:
    """Resolve one reference to one section. A reference matches when it equals
    a section's full id, or a trailing run of whole path segments of it
    (`six-months-later`, `lysara/six-months-later`). Compared case-insensitively
    after trimming whitespace and `/`. Raises `SectionResolutionError` (a
    `ValueError`) with candidates when nothing or more than one matches."""
    if not isinstance(ref, str):
        raise ValueError(f"a section reference must be a string, got {ref!r}")
    norm = _norm_ref(ref)
    if not norm:
        raise ValueError("a section reference must not be empty")
    exact = [s for s in sections if s.id == norm]
    if exact:
        return exact[0]
    suffix = "/" + norm
    hits = [s for s in sections if s.id.endswith(suffix)]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise SectionResolutionError(ref, [s.id for s in hits], ambiguous=True)
    raise SectionResolutionError(ref, _closest(sections, norm), ambiguous=False)


def _closest(sections: list[Section], norm: str) -> list[str]:
    """Ids a caller probably meant: those whose last segment contains (or is
    close to) the reference's last segment."""
    last = norm.rsplit("/", 1)[-1]
    by_last: dict[str, list[str]] = {}
    for s in sections:
        by_last.setdefault(s.id.rsplit("/", 1)[-1], []).append(s.id)
    picked: list[str] = []
    for seg, ids in by_last.items():
        if last and last in seg:
            picked.extend(ids)
    for seg in difflib.get_close_matches(last, list(by_last), n=5, cutoff=0.6):
        picked.extend(i for i in by_last[seg] if i not in picked)
    return picked[:MAX_CANDIDATES]


def subtree(sections: list[Section], target: Section) -> list[Section]:
    """`target` plus all its descendants, in document order. Descendants are
    the contiguous run after it with a deeper level; the preamble has none."""
    if target.level == 0:
        return [target]
    out = [target]
    for s in sections[target.index + 1:]:
        if s.level <= target.level:
            break
        out.append(s)
    return out


def subtree_chars(sections: list[Section], target: Section) -> int:
    return sum(s.chars for s in subtree(sections, target))


# --- metadata filter ---------------------------------------------------------


def normalize_meta_filter(meta) -> dict[str, frozenset[str]] | None:
    """Validate a `meta` filter (`key -> value` or `key -> [values]`) into
    `key -> allowed values`. None or `{}` means no filter. Numbers are compared
    as their text. Raises `ValueError` on a malformed filter, and on `id`
    (an explicit id is an address, not metadata)."""
    if meta is None:
        return None
    if not isinstance(meta, dict):
        raise ValueError(
            f"meta must be an object of key -> value or key -> [values], got {meta!r}"
        )
    out: dict[str, frozenset[str]] = {}
    for key, value in meta.items():
        if not isinstance(key, str) or not key:
            raise ValueError(f"meta keys must be non-empty strings, got {key!r}")
        if key == "id":
            raise ValueError(
                "meta cannot filter on 'id': an explicit id is a section "
                "address, not metadata. Pass it as the section reference."
            )
        values = value if isinstance(value, (list, tuple)) else [value]
        if not values:
            raise ValueError(f"meta[{key!r}] is an empty list; nothing could match")
        allowed: set[str] = set()
        for v in values:
            if isinstance(v, bool) or not isinstance(v, (str, int, float)):
                raise ValueError(
                    f"meta[{key!r}] values must be strings, got {v!r}"
                )
            allowed.add(str(v))
        out[key] = frozenset(allowed)
    return out or None


def matches_meta(effective: dict[str, str], flt: dict[str, frozenset[str]] | None) -> bool:
    """True when, for every filtered key, the section's EFFECTIVE value is one
    of the allowed values. A section with no effective value for a filtered key
    does not match (fail closed)."""
    if not flt:
        return True
    for key, allowed in flt.items():
        value = effective.get(key)
        if value is None or value not in allowed:
            return False
    return True


# --- budget packing ----------------------------------------------------------


def pack(rows: list[Section], max_chars: int) -> tuple[list[Section], list[Section], bool]:
    """Pack whole rows, in order, into `max_chars`. Returns `(returned,
    remaining, over_budget)`. Rows are added until the next one would exceed
    the budget; nothing after that is added (order is never skipped). The first
    row is always returned, even alone over budget (`over_budget=True`), so a
    read always makes progress."""
    returned: list[Section] = []
    total = 0
    over = False
    for i, row in enumerate(rows):
        if not returned:
            returned.append(row)
            total = row.chars
            over = row.chars > max_chars
            continue
        if total + row.chars > max_chars:
            return returned, rows[i:], over
        returned.append(row)
        total += row.chars
    return returned, [], over
