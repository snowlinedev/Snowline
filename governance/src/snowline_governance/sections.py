"""Artifact sections: a derived view of a version's body (artifact-sections.md).

A section is a markdown ATX heading and the text under it, up to the next
heading of any level. Sections are a PURE function of `body_snapshot`, like
the derived title (`artifacts.derive_title`): nothing is stored, so every
version is addressable by section the moment it exists.

This module has no database or SQLAlchemy imports. It provides:

  - `iter_lines`: the line scanner with the CommonMark fence rule.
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
    # True when this section's metadata, or an ancestor's, cannot be trusted
    # (see `_first_meta`). Such a section never matches a meta filter.
    meta_invalid: bool = False
    explicit_id: str | None = None
    children: list[str] = field(default_factory=list)

    @property
    def chars(self) -> int:
        return len(self.text)


# --- line scanning ------------------------------------------------------------


# A fence line: up to three spaces of indentation, then three or more backticks
# or tildes, then the rest of the line (the info string on an opener).
_FENCE_RE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")


def _scan(body: str) -> tuple[list[tuple[str, str, bool]], int | None]:
    """Every line of `body` as `(line, stripped, is_code)`, line endings kept
    on `line`, plus the index of the line that opened a fence which never
    closed (None when every fence closed).

    Fences follow CommonMark: an opener is three or more backticks or tildes
    (a backtick opener's info string may not contain a backtick, so a line
    that merely starts with inline code such as "```foo``` is the command" is
    text). The closer must use the same character, be at least as long as the
    opener, and carry nothing after it. A shorter or different marker inside
    an open fence is code, so a fenced example may itself contain fences. An
    unclosed fence runs to the end of the body.

    This is stricter than the rule `artifacts.derive_title` uses (any line
    starting with a marker toggles). The two agree on every body whose fences
    are well formed."""
    rows: list[tuple[str, str, bool]] = []
    fence: tuple[str, int] | None = None
    opened_at: int | None = None
    for i, line in enumerate(body.splitlines(keepends=True)):
        stripped = line.strip()
        m = _FENCE_RE.fullmatch(line.rstrip())
        if fence is None:
            if m is not None and (m.group(1)[0] == "~" or "`" not in m.group(2)):
                fence = (m.group(1)[0], len(m.group(1)))
                opened_at = i
                rows.append((line, stripped, True))
            else:
                rows.append((line, stripped, False))
            continue
        if (
            m is not None
            and m.group(1)[0] == fence[0]
            and len(m.group(1)) >= fence[1]
            and not m.group(2).strip()
        ):
            fence = None
            opened_at = None
        rows.append((line, stripped, True))
    return rows, opened_at


def iter_lines(body: str) -> Iterator[tuple[str, str, bool]]:
    """Yield `(line, stripped, is_code)` for every line of `body` (see
    `_scan`). The lines concatenate back to `body`."""
    yield from _scan(body)[0]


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
    raised. Any error makes the section's metadata invalid (`_first_meta`)."""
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
            errors.append(f"key {key!r} given more than once")
        pairs[key] = value
    return pairs, errors


# A comment that is evidently MEANT as section metadata, well formed or not.
_META_ATTEMPT_RE = re.compile(r"<!--\s*snowline\b", re.IGNORECASE)
_META_HELP = (
    "section metadata must be one line directly under the heading, written "
    "<!-- snowline: key=value key=value -->"
)


def _first_meta(
    lines: list[tuple[str, bool]],
) -> tuple[dict[str, str], list[str], bool]:
    """`(pairs, errors, invalid)` for a section's own lines (`lines[0]` is the
    heading; each entry is `(line, is_code)`).

    Metadata is read from the first non-blank line after the heading, and only
    from there. `invalid` is True when the author evidently tried to write
    metadata and it cannot be trusted: a malformed pair, a repeated key, a
    `snowline` comment that is not the one-line form, or one that is not on
    the first line under the heading. An invalid section never matches a meta
    filter (the filter fails closed), so a typo in a restriction can never
    fall back to a parent's more permissive value. A `snowline` comment inside
    a fence or indented four or more spaces is an example, not an attempt."""
    pairs: dict[str, str] = {}
    errors: list[str] = []
    seen_first = False
    for line, is_code in lines[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        attempt = (
            not is_code
            and not line.startswith(("    ", "\t"))
            and _META_ATTEMPT_RE.match(stripped) is not None
        )
        if not seen_first:
            seen_first = True
            if not attempt:
                continue
            parsed = parse_meta_line(stripped)
            if parsed is None:
                errors.append(f"metadata comment not understood: {_META_HELP}")
            else:
                pairs, errs = parsed
                errors.extend(errs)
            continue
        if attempt:
            errors.append(
                f"metadata comment ignored, it is not on the first line under "
                f"the heading: {_META_HELP}"
            )
    return pairs, errors, bool(errors)


# --- parsing -----------------------------------------------------------------


def _split(
    body: str,
) -> tuple[list[tuple[int, str | None, list[tuple[str, bool]]]], int | None]:
    """Split a body into raw chunks `(level, heading, lines)`: the text before
    the first heading (level 0, heading None) then one chunk per heading. Each
    line is `(line, is_code)`. Also returns the index of the chunk holding a
    fence that never closed (None when every fence closed)."""
    chunks: list[tuple[int, str | None, list[tuple[str, bool]]]] = [(0, None, [])]
    rows, opened_at = _scan(body)
    unclosed_chunk: int | None = None
    for i, (line, stripped, is_code) in enumerate(rows):
        h = None if is_code else heading_of(stripped)
        if h is not None:
            chunks.append((h[0], h[1], [(line, False)]))
        else:
            chunks[-1][2].append((line, is_code))
        if i == opened_at:
            unclosed_chunk = len(chunks) - 1
    return chunks, unclosed_chunk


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
    chunks, unclosed_chunk = _split(body)
    _, _, pre_lines = chunks[0]
    pre_text = "".join(line for line, _code in pre_lines)
    heading_chunks = chunks[1:]
    if not pre_text.strip():
        if not heading_chunks:
            return []
        # Blank text before the first heading: fold it into that section.
        lvl, head, lines = heading_chunks[0]
        heading_chunks[0] = (
            lvl, head, [(pre_text, False), *lines] if pre_text else lines
        )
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
    next_suffix: dict[tuple[str | None, str], int] = {}
    for chunk_no, (level, heading, lines) in enumerate(heading_chunks, start=1):
        text = "".join(line for line, _code in lines)
        # The heading line is the first line that is not the folded blank
        # prefix; metadata is read from the first non-blank line after it.
        heading_at = 0
        if lines and not lines[0][0].strip():
            heading_at = 1
        own_meta, meta_errors, own_invalid = _first_meta(lines[heading_at:])
        if chunk_no == unclosed_chunk:
            # Everything after an unclosed fence is code, including any later
            # heading and its metadata. Do not let this section vouch for it.
            meta_errors.append(
                "a code fence opened in this section is never closed, so the "
                "rest of the document is part of this section"
            )
            own_invalid = True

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
            n = next_suffix.get((parent_id, segment), 2)
            while f"{segment}-{n}" in siblings:
                n += 1
            next_suffix[(parent_id, segment)] = n + 1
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
            meta_invalid=own_invalid or (parent.meta_invalid if parent else False),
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


def matches_meta(
    effective: dict[str, str],
    flt: dict[str, frozenset[str]] | None,
    invalid: bool = False,
) -> bool:
    """True when, for every filtered key, the section's EFFECTIVE value is one
    of the allowed values. Fails closed: a section with no effective value for
    a filtered key does not match, and neither does one whose metadata is
    `invalid` (`Section.meta_invalid`), whatever values it appears to carry.
    With no filter everything matches."""
    if not flt:
        return True
    if invalid:
        return False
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
