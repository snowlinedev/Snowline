"""Real-graph corpus search (#170) — full-text over the governing artifacts and
the decision graph, the `shadow_corpus_search` pattern applied to the REAL side.

Two corpora, merged and ranked:

  * `artifact` — the CURRENT structural leaf version (derived title + body) of
    every live artifact. Superseded artifacts (#166) and non-current versions
    are excluded — a hit is always the content `get_artifact` would serve, so
    search never resurrects retired or historical prose. Structural (not
    milestone-aware) canonicality: a hit is a pointer, and the milestone-aware
    read happens on the follow-up `get_artifact`.
  * `decision` — current decision leaves (statement + rationale); superseded
    predecessors stay searchable only through their superseding leaf, matching
    the default read posture everywhere else. Remote decisions the owner
    REJECTED never match; unconfirmed ones carry `unconfirmed_remote` +
    `caution` (work item 4a5c16d8).

Row shape mirrors the shadow tool (`{kind, id, snippet, rank}` + per-kind
identity: artifacts carry `title` + `governs`/`governs_all`, decisions carry
`scope`). `scope_id` (resolved by the MCP surface) narrows each corpus: a
decision matches its exact scope; an artifact matches via a governs edge OR
`governs_all` — the same matching `list_artifacts(governs=...)` uses. The
query is ALWAYS a bound parameter (func args bind), never interpolated.

Section-level hits (artifact-sections spec §6): every artifact hit on the
returned page also carries `section` (the best-matching section of the matched
version: `id`, `heading`, `level`, `meta`, `snippet`, `rank`, `matched_on`)
and `sections_matched`. WHICH artifacts match, and their order, is the
artifact-level search above; sections are ranked afterwards, each on its OWN
text plus its heading path (the headings above it and its own, weighted
higher), so a hit lands on the most specific section and a query naming a
parent and a child heading still lands. `matched_on` is `text` when the
section's own text matches by itself, else `heading_path`. `section` is null
when no single section matches.
`meta` (the section metadata filter, spec §4.1) keeps an artifact hit only
when a matching section passes it; decision hits ignore it. Under a filter
nothing from a non-passing section is served: the hit's `snippet` is the
passing section's, `title` is null unless the body's first heading passes, and
headings of non-passing ancestors are not searchable. A section `id` is still
its full address and so spells its ancestors' heading slugs, exactly as the
filtered outline does.
"""

from __future__ import annotations

import re
import uuid

from sqlalchemy import bindparam, func, null, or_, select, text as sql_text, true
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.types import Integer, Text
from sqlalchemy.orm import Session

from snowline_governance import branching, decisions, sections
from snowline_governance.models import (
    Artifact,
    ArtifactGoverns,
    ArtifactVersion,
    Decision,
)

SEARCH_DEFAULT_LIMIT = 20
SEARCH_MAX_LIMIT = 100
# With a `meta` filter every artifact-level match has to be read and parsed to
# decide whether it is a hit. This bounds that read (best-ranked first); past
# it the result says `meta_scan_truncated` and `results_total` is a floor.
SEARCH_META_SCAN_MAX = 500
_TS_CONFIG = "english"
_KIND_ORDER = ("artifact", "decision")


def _resolve_limit(limit: int | None) -> int:
    if limit is None:
        return SEARCH_DEFAULT_LIMIT
    return max(1, min(int(limit), SEARCH_MAX_LIMIT))


def _artifact_stmt_parts(scope_id: uuid.UUID | None):
    """The artifact corpus: current-leaf versions of live artifacts. The leaf
    sub-select runs GLOBALLY (constraint `true()`) — supersession is
    intra-artifact by construction, so a global NOT-IN is equivalent to the
    per-artifact filter `_leaf_stmt` applies, in one query."""
    text = func.concat_ws(
        " ", ArtifactVersion.title, ArtifactVersion.body_snapshot
    )
    joins = [(Artifact, Artifact.id == ArtifactVersion.artifact_id)]
    filters = [
        ArtifactVersion.status != "superseded",
        branching.leaf_filter(
            ArtifactVersion.id, ArtifactVersion.supersedes_id, true()
        ),
        Artifact.superseded_at.is_(None),
    ]
    if scope_id is not None:
        governing = select(ArtifactGoverns.artifact_id).where(
            ArtifactGoverns.scope_id == scope_id
        )
        filters.append(
            or_(Artifact.id.in_(governing), Artifact.governs_all.is_(True))
        )
    return text, joins, filters


def _decision_stmt_parts(scope_id: uuid.UUID | None):
    """The decision corpus: current leaves only (global NOT-IN — supersession
    is intra-scope, so this equals the per-scope leaf filter)."""
    text = func.concat_ws(" ", Decision.decision, Decision.rationale)
    filters = [
        # A rejected remote superseder does not hide its prior (#373).
        decisions.current_leaf_filter(true()),
        Decision.id.not_in(decisions.rejected_ids_subquery()),
    ]
    if scope_id is not None:
        filters.append(Decision.scope_id == scope_id)
    return text, [], filters


# One statement ranks every candidate section of a page of artifact hits. The
# section texts travel as bound arrays (`unnest`), so a page of large bodies
# cannot run into the driver's parameter limit. A section is searched on its
# own text plus its heading path (`p`: the headings above it and its own), so
# "Vaelor voice" finds the `Voice` section under `Vaelor` although that
# section never repeats the name. Heading-path words carry weight A, so a
# section the headings name outranks one that merely mentions the same words
# in passing. `own` records whether the section's own text matches by itself.
# `m` is every match; the outer query keeps the best per artifact (rank, then
# document order, so a parent precedes its children on a tie) and builds a
# snippet for that one only.
_SECTION_RANK_SQL = sql_text(
    """
    WITH q AS (SELECT websearch_to_tsquery(:cfg, :query) AS tsq),
    v AS (
        SELECT u.a, u.s, u.t,
               to_tsvector(:cfg, u.t) AS own_vec,
               setweight(to_tsvector(:cfg, u.p), 'A')
                   || to_tsvector(:cfg, u.t) AS vec
        FROM unnest(:arts, :secs, :texts, :paths) AS u(a, s, t, p)
    ),
    m AS (
        SELECT v.a, v.s, v.t, (v.own_vec @@ q.tsq) AS own,
               ts_rank(v.vec, q.tsq) AS r
        FROM v, q
        WHERE v.vec @@ q.tsq
    ),
    best AS (
        SELECT DISTINCT ON (a) a, s, t, r, own
        FROM m ORDER BY a, r DESC, s ASC
    )
    SELECT best.a, best.s, best.r, best.own,
           ts_headline(:cfg, best.t, q.tsq),
           (SELECT count(*) FROM m AS m2 WHERE m2.a = best.a AND m2.own = best.own)
    FROM best, q
    """
).bindparams(
    bindparam("arts", type_=ARRAY(Integer)),
    bindparam("secs", type_=ARRAY(Integer)),
    bindparam("texts", type_=ARRAY(Text)),
    bindparam("paths", type_=ARRAY(Text)),
)


def _best_sections(
    session: Session,
    query: str,
    bodies: list[str | None],
    flt: dict[str, frozenset[str]] | None,
) -> list[tuple[dict | None, int, bool]]:
    """For each body, `(best matching section, number of matching sections,
    title_visible)`. Only sections that pass `flt` are candidates (fail-closed,
    §4.1), so with a filter the count is of matching sections the caller may
    see, and a section's heading path holds only the headings of ancestors
    that pass too (a hidden heading must not be searchable through a visible
    child). `title_visible` says whether the section the artifact's title
    comes from (its first heading) passes the filter."""
    arts: list[int] = []
    secs: list[int] = []
    texts: list[str] = []
    paths: list[str] = []
    title_ok: list[bool] = []
    parsed: list[list[sections.Section]] = []
    for a, body in enumerate(bodies):
        rows = sections.parse(body)
        parsed.append(rows)
        by_id = {sec.id: sec for sec in rows}
        first = next((sec for sec in rows if sec.heading), None)
        title_ok.append(
            flt is None
            or (
                first is not None
                and sections.matches_meta(first.meta, flt, first.meta_invalid)
            )
        )
        for sec in rows:
            if not sec.text.strip():
                continue
            if not sections.matches_meta(sec.meta, flt, sec.meta_invalid):
                continue
            arts.append(a)
            secs.append(sec.index)
            texts.append(sec.text)
            above: list[str] = [sec.heading] if sec.heading else []
            parent = by_id.get(sec.parent_id) if sec.parent_id else None
            while parent is not None:
                if parent.heading and sections.matches_meta(
                    parent.meta, flt, parent.meta_invalid
                ):
                    above.append(parent.heading)
                parent = by_id.get(parent.parent_id) if parent.parent_id else None
            paths.append(" ".join(reversed(above)))
    out: list[tuple[dict | None, int, bool]] = [
        (None, 0, ok) for ok in title_ok
    ]
    if not texts:
        return out
    by_index = [{sec.index: sec for sec in rows} for rows in parsed]
    for a, s, rank, own, snippet, matched in session.execute(
        _SECTION_RANK_SQL,
        {
            "cfg": _TS_CONFIG, "query": query,
            "arts": arts, "secs": secs, "texts": texts, "paths": paths,
        },
    ):
        sec = by_index[a][s]
        out[a] = (
            {
                "id": sec.id,
                "heading": sec.heading,
                "level": sec.level,
                "meta": dict(sec.meta),
                "snippet": snippet,
                "rank": float(rank),
                "matched_on": "text" if own else "heading_path",
            },
            int(matched),
            title_ok[a],
        )
    return out


def corpus_search(
    session: Session,
    query: str,
    scope_id: uuid.UUID | str | None = None,
    scope_slug: str | None = None,
    limit: int | None = None,
    meta=None,
) -> dict:
    """Ranked full-text search over the real governance graph — see the module
    docstring for corpus and shape. Raises `ValueError` on a blank query."""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("`query` must be a non-empty string")
    sid = None
    if scope_id is not None:
        sid = (
            scope_id
            if isinstance(scope_id, uuid.UUID)
            else uuid.UUID(str(scope_id))
        )
    lim = _resolve_limit(limit)
    flt = sections.normalize_meta_filter(meta)
    tsq = func.websearch_to_tsquery(_TS_CONFIG, query)

    rows: list[dict] = []
    total = 0

    # --- artifact corpus ------------------------------------------------------
    text, joins, filters = _artifact_stmt_parts(sid)
    vec = func.to_tsvector(_TS_CONFIG, text)
    match = vec.op("@@")(tsq)
    rank = func.ts_rank(vec, tsq)
    snippet = func.ts_headline(_TS_CONFIG, text, tsq)
    # With a filter the whole-artifact headline is never served (it can quote
    # a section that does not pass), so it is not computed.
    stmt = select(
        Artifact.id, ArtifactVersion.title,
        snippet if flt is None else null(), rank,
        ArtifactVersion.body_snapshot,
    ).select_from(ArtifactVersion)
    for join in joins:
        stmt = stmt.join(*join)
    stmt = stmt.where(match, *filters).order_by(rank.desc(), Artifact.id.asc())
    # top-lim per kind ⊇ the merged top-lim; a filter reads further (bounded).
    stmt = stmt.limit(lim if flt is None else SEARCH_META_SCAN_MAX + 1)
    found = session.execute(stmt).all()
    section_of: dict[uuid.UUID, tuple[dict | None, int, bool]] = {}
    bodies = {rid: body for rid, _t, _s, _r, body in found}
    art_total: int | None = None
    scan_truncated = False
    if flt is not None:
        # A `meta` filter decides which artifacts are hits at all, so every
        # artifact-level match is checked, not just one page of them.
        scan_truncated = len(found) > SEARCH_META_SCAN_MAX
        found = found[:SEARCH_META_SCAN_MAX]
        best = _best_sections(session, query, [r[4] for r in found], flt)
        kept = []
        for row, (sec, matched, title_visible) in zip(found, best):
            if sec is None:
                continue
            section_of[row[0]] = (sec, matched, title_visible)
            # Nothing from a section that does not pass may be served: the
            # snippet is the passing section's, and the title (the body's
            # first heading) is withheld when that heading does not pass.
            kept.append(
                (row[0], row[1] if title_visible else None, sec["snippet"], row[3], row[4])
            )
        art_total = len(kept)
        found = kept[:lim]
    art_rows = [(rid, t, sn, rk) for rid, t, sn, rk, _body in found]
    # ONE batched governs read for the matched artifacts (the compact-row
    # labeling, not a per-row query).
    art_ids = [rid for rid, _t, _s, _r in art_rows]
    governs_map: dict[uuid.UUID, list[str]] = {aid: [] for aid in art_ids}
    governs_all: dict[uuid.UUID, bool] = {}
    if art_ids:
        for aid, slug in session.execute(
            select(ArtifactGoverns.artifact_id, ArtifactGoverns.scope_slug)
            .where(ArtifactGoverns.artifact_id.in_(art_ids))
            .order_by(ArtifactGoverns.scope_slug.asc())
        ):
            governs_map.setdefault(aid, []).append(slug)
        for aid, gall in session.execute(
            select(Artifact.id, Artifact.governs_all).where(
                Artifact.id.in_(art_ids)
            )
        ):
            governs_all[aid] = gall
    rows.extend(
        {
            "kind": "artifact",
            "id": str(rid),
            "title": rtitle,
            "governs": governs_map.get(rid, []),
            "governs_all": governs_all.get(rid, False),
            "snippet": rsnippet,
            "rank": float(rrank),
        }
        for rid, rtitle, rsnippet, rrank in art_rows
    )
    if art_total is not None:
        total += art_total
    else:
        cstmt = select(func.count()).select_from(ArtifactVersion)
        for join in joins:
            cstmt = cstmt.join(*join)
        total += session.scalar(cstmt.where(match, *filters)) or 0

    # --- decision corpus ------------------------------------------------------
    text, _joins, filters = _decision_stmt_parts(sid)
    vec = func.to_tsvector(_TS_CONFIG, text)
    match = vec.op("@@")(tsq)
    rank = func.ts_rank(vec, tsq)
    snippet = func.ts_headline(_TS_CONFIG, text, tsq)
    stmt = (
        select(Decision.id, Decision.scope_slug, snippet, rank)
        .where(match, *filters)
        .order_by(rank.desc(), Decision.id.asc())
        .limit(lim)
    )
    dec_rows = session.execute(stmt).all()
    # ONE batched review read for the matched decisions (never per row).
    reviews = decisions.review_states(session, [rid for rid, *_ in dec_rows])
    rows.extend(
        decisions.flag_row(
            {
                "kind": "decision",
                "id": str(rid),
                "scope": rscope,
                "snippet": rsnippet,
                "rank": float(rrank),
            },
            reviews.get(rid),
        )
        for rid, rscope, rsnippet, rrank in dec_rows
    )
    total += (
        session.scalar(
            select(func.count()).select_from(Decision).where(match, *filters)
        )
        or 0
    )

    order = {k: i for i, k in enumerate(_KIND_ORDER)}
    rows.sort(key=lambda r: (-r["rank"], order[r["kind"]], r["id"]))
    page = rows[:lim]
    # Sections are ranked for the artifact hits actually returned (with a
    # `meta` filter they were ranked above, to decide the hits).
    hits = [r for r in page if r["kind"] == "artifact"]
    if flt is None and hits:
        best = _best_sections(
            session, query, [bodies[uuid.UUID(r["id"])] for r in hits], None
        )
        for r, found_section in zip(hits, best):
            section_of[uuid.UUID(r["id"])] = found_section
    for r in hits:
        sec, matched, _title = section_of.get(uuid.UUID(r["id"]), (None, 0, True))
        r["section"] = sec
        r["sections_matched"] = matched
    out = {
        "query": query,
        "scope": scope_slug if sid is not None else None,
        "kinds": list(_KIND_ORDER),
        "results": page,
        "results_total": total,
    }
    if flt is not None:
        out["meta"] = {k: sorted(v) for k, v in flt.items()}
        if scan_truncated:
            out["meta_scan_truncated"] = True
    return out


# --- nearby decisions (#373) -------------------------------------------------
# After a remote `record_decision`, the result lists the nearest CURRENT
# decisions on the same scope, so the session can see which earlier decision
# (if any) it should have named in `supersedes`. Full-text, via
# `corpus_search`, on the new decision's own words.
NEARBY_LIMIT = 5
_NEARBY_MAX_TERMS = 40
# Read a few more hits than shown: artifacts governing the scope share the
# ranked page, and the new decision and the prior it replaced are dropped.
_NEARBY_SEARCH_LIMIT = 25
_WORD = re.compile(r"[^\W_]{3,}")


def _any_word_query(text: str) -> str | None:
    """`websearch_to_tsquery` ANDs bare words, so a whole decision as the
    query would match almost nothing. Join its distinct words with `or`
    instead (websearch syntax), so ranking decides closeness. None when the
    text has no usable word."""
    seen: dict[str, None] = {}
    for w in _WORD.findall(text or ""):
        seen.setdefault(w.lower(), None)
        if len(seen) >= _NEARBY_MAX_TERMS:
            break
    words = [w for w in seen if w != "or"]
    return " or ".join(words) if words else None


def nearby_decisions(
    session: Session,
    text: str,
    scope_id: uuid.UUID | str,
    scope_slug: str,
    exclude_ids=(),
    limit: int = NEARBY_LIMIT,
) -> list[dict]:
    """The nearest current decisions on ONE scope to `text`: at most `limit`
    rows of `id`, one-line `decision` summary and `recorded_at`, best match
    first, never one of `exclude_ids`. Unconfirmed remote decisions carry
    `unconfirmed_remote: true`. Rejected and superseded decisions never
    appear (the corpus search serves current leaves only)."""
    query = _any_word_query(text)
    if query is None:
        return []
    skip = {str(i) for i in exclude_ids}
    found = corpus_search(
        session, query, scope_id=scope_id, scope_slug=scope_slug,
        limit=_NEARBY_SEARCH_LIMIT,
    )
    hits = [
        r for r in found["results"]
        if r["kind"] == "decision" and r["id"] not in skip
    ][:limit]
    if not hits:
        return []
    ids = [uuid.UUID(r["id"]) for r in hits]
    rows = {d.id: d for d in session.scalars(select(Decision).where(Decision.id.in_(ids)))}
    out = []
    for r, key in zip(hits, ids):
        d = rows.get(key)
        if d is None:
            continue
        row = decisions.decision_brief(d)
        if r.get("unconfirmed_remote"):
            row["unconfirmed_remote"] = True
        out.append(row)
    return out
