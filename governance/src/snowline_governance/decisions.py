"""The decision substrate — record / supersede / read of `Decision` rows.

Carried (functionality-first, NOT imported) from the frozen monolith's
`snowline_server.decisions`: `record_decision`, `supersede_decision`,
`get_decision`, `list_decisions`, and the ancestor-inherited applicability
(`applicable_decisions`, the monolith's `related_decisions_for_scope`). The
leaf/supersession filter is carried in `branching.py`.

THE ONE STRUCTURAL CHANGE from the monolith: scopes live in the PLATFORM now, not
in this DB. So:
  - `record_decision(scope_slug, scope_id, ...)` takes the scope as a soft
    reference the CALLER resolved against the platform (governance does not look
    scopes up in a local table — there is none).
  - `applicable_decisions` gets the ancestor chain from an injected
    `ScopeClient` (the platform's `GET /scopes/{slug}/ancestors`) instead of the
    monolith's in-process `graph.ancestor_scopes_until_isolated`. The platform
    already halts at the first `isolated` node and the root; governance collects
    each chain scope's current decision leaves and tags inherited rows with
    `from_scope`. This is the §6.1 behavior, carried over HTTP.

Supersession stays INTRA-scope (a leaf is scoped by `scope_id`); the leaf filter
is per-scope. Decisions FK only to other decisions (the self-FK), never to a
scope (which is platform-owned, in another DB).
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

from snowline_plugin_sdk.write_source import (
    SOURCE_REMOTE,
    parse_source_filter,
    source_out,
    write_source,
)
from sqlalchemy import and_, func, select, true
from sqlalchemy.orm import Session, aliased

from snowline_governance import branching, concurrence, replication, replication_stream
from snowline_governance.contract import (
    EVENT_DECISION_MARKED_COMPATIBLE,
    EVENT_DECISION_RECORDED,
    EVENT_DECISION_SUPERSEDED,
)
from snowline_governance.models import Decision, RemoteDecisionReview
from snowline_governance.scope_client import ScopeClient


class DecisionNotFoundError(Exception):
    """No decision with the given id."""


class PairNotConcurrentError(Exception):
    """`mark_decisions_compatible` was asked to judge a pair the system never
    flagged as concurrent siblings. You can only mark a pair `unreconciled`
    detection actually surfaced — record the judgment against a real flag."""


class DecisionScopeMismatchError(Exception):
    """A `supersede_decision` call supplied a `scope` that doesn't match the prior
    decision's scope. Supersession stays within a scope — to "rewrite" a decision
    into a different scope, record a fresh one there."""


class SupersedeRefusedError(ValueError):
    """A remote `record_decision(supersedes=...)` named a prior that cannot be
    superseded (bad id, missing, not current, other scope). Raised BEFORE
    anything is written, and the surrounding transaction rolls back, so
    nothing is stored. The message says why and what to do instead."""


# --- the source mark (Snowline#386) and rejected remote decisions -----------
# Every decision records where it was written from (`source_kind` /
# `source_run_id`, see `models.Decision`): `typed`, `remote` or `musher`. The
# mark is provenance only: it never changes whether a decision is in force,
# and no read tells an agent to discount a decision because of it.
#
# The old owner-review flow (work item 4a5c16d8: remote writes started
# "unconfirmed" until the owner confirmed or rejected them) is retired. What
# remains of it is the decisions the owner REJECTED: they stay hidden from the
# default reads, and a rejected superseder does not count (#373). They live in
# `remote_decision_reviews` (every row `rejected` after the #386 migration).
# No tool writes a rejection any more; a paired instance still on the older
# code can still send one (`decision.remote_review_set`), and it is applied.
REVIEW_UNCONFIRMED = "unconfirmed"
REVIEW_CONFIRMED = "confirmed"
REVIEW_REJECTED = "rejected"
_REVIEW_STATES = frozenset({REVIEW_UNCONFIRMED, REVIEW_CONFIRMED, REVIEW_REJECTED})


def merge_remote_review(
    session: Session,
    decision_id: uuid.UUID,
    state: str,
    *,
    recorded_at=None,
    reviewed_at=None,
    note: str | None = None,
) -> None:
    """Apply a REPLICATED `decision.remote_review_set` (sent only by a paired
    instance on the pre-#386 code, or by a backfill of rejected rows).

      * `rejected` is stored (the decision is hidden, as before). Re-delivery
        is a no-op; the EARLIEST `reviewed_at` (and that review's note) is
        kept, so both instances converge whatever the order.
      * `unconfirmed` / `confirmed` store nothing: the review flow is gone.
        They do say the decision was written through the remote surface, so
        a decision whose source is not recorded is marked `remote`. (On the
        older peer the decision event comes first on the same stream, so the
        row is normally present; if it is not, nothing is lost but the mark.)
        Unlike a memory, a decision is immutable and the old code created a
        review row only for a remote write, so even a `confirmed` event
        (stamped with the confirm time) can only describe a remote decision.
      * a rejection, once stored, is never undone by a later state.

    Raises `ValueError` for an unknown state, so a newer peer's vocabulary
    parks loudly."""
    if state not in _REVIEW_STATES:
        raise ValueError(f"unknown remote review state {state!r}")
    if state != REVIEW_REJECTED:
        d = session.get(Decision, decision_id)
        if d is not None and d.source_kind is None:
            d.source_kind = SOURCE_REMOTE
            d.source_run_id = None
            session.flush()
        return
    review = session.get(RemoteDecisionReview, decision_id)
    if review is None:
        review = RemoteDecisionReview(
            decision_id=decision_id, state=state, reviewed_at=reviewed_at, note=note
        )
        if recorded_at is not None:
            review.recorded_at = recorded_at
        session.add(review)
        session.flush()
        return
    if recorded_at is not None and (
        review.recorded_at is None or recorded_at < review.recorded_at
    ):
        review.recorded_at = recorded_at
    earlier = reviewed_at is not None and (
        review.reviewed_at is None or reviewed_at < review.reviewed_at
    )
    if review.state != REVIEW_REJECTED or earlier:
        review.state = REVIEW_REJECTED
        review.reviewed_at = reviewed_at
        review.note = note
    session.flush()


def rejected_ids_subquery():
    """`SELECT decision_id … WHERE state = 'rejected'` — for a
    `Decision.id.not_in(...)` filter that drops rejected remote decisions from
    a read IN SQL, so limits and totals stay honest."""
    return select(RemoteDecisionReview.decision_id).where(
        RemoteDecisionReview.state == REVIEW_REJECTED
    )


def void_superseder_ids_subquery():
    """The ids of REJECTED decisions that do not count as superseding
    anything (#373). The rule: a decision counts as replacing its prior when
    it is not rejected, OR when it is rejected but is itself superseded by a
    decision that counts (recursively). So rejecting a remote decision at the
    END of a chain makes its prior current again, while rejecting one in the
    MIDDLE of a chain (A <- B <- C, B rejected) keeps A replaced and C current.

    SQL shape (uncorrelated; empty and cheap when nothing is rejected):

        WITH RECURSIVE counting(id) AS (
            -- rejected decisions with a non-rejected successor
            SELECT s.supersedes_id FROM decisions s
             WHERE s.id NOT IN (rejected) AND s.supersedes_id IN (rejected)
            UNION
            -- rejected decisions with a successor that counts
            SELECT s.supersedes_id FROM decisions s JOIN counting c ON s.id = c.id
             WHERE s.supersedes_id IN (rejected)
        )
        SELECT decision_id FROM remote_decision_reviews
         WHERE state = 'rejected' AND decision_id NOT IN (SELECT id FROM counting)
    """
    rej = rejected_ids_subquery()
    base_s = aliased(Decision)
    counting = (
        select(base_s.supersedes_id.label("id"))
        .where(base_s.id.not_in(rej), base_s.supersedes_id.in_(rej))
        .cte("counting_rejected", recursive=True)
    )
    step_s = aliased(Decision)
    counting = counting.union(
        select(step_s.supersedes_id)
        .join(counting, step_s.id == counting.c.id)
        .where(step_s.supersedes_id.in_(rej))
    )
    return select(RemoteDecisionReview.decision_id).where(
        RemoteDecisionReview.state == REVIEW_REJECTED,
        RemoteDecisionReview.decision_id.not_in(select(counting.c.id)),
    )


def counts_as_superseder():
    """WHERE condition on `Decision`: this row counts as replacing its prior
    (see `void_superseder_ids_subquery`)."""
    return Decision.id.not_in(void_superseder_ids_subquery())


def current_leaf_filter(scope_filter):
    """The decision LEAF filter under the #373 rule: a decision is current
    when nothing that COUNTS supersedes it (`void_superseder_ids_subquery`).
    Rejecting the last remote decision of a chain restores its prior as the
    current leaf; rejecting one in the middle of a chain changes nothing
    current.

    `scope_filter` constrains the superseder sub-select exactly as in
    `branching.leaf_filter` (supersession is intra-scope)."""
    return branching.leaf_filter(
        Decision.id,
        Decision.supersedes_id,
        and_(scope_filter, counts_as_superseder()),
    )


def rejected_reviews(session: Session, ids) -> dict[uuid.UUID, RemoteDecisionReview]:
    """The rejection rows for `ids`, in ONE query (only rejections change a
    read)."""
    ids = [i if isinstance(i, uuid.UUID) else uuid.UUID(str(i)) for i in ids]
    if not ids:
        return {}
    return {
        r.decision_id: r
        for r in session.scalars(
            select(RemoteDecisionReview).where(
                RemoteDecisionReview.decision_id.in_(ids),
                RemoteDecisionReview.state == REVIEW_REJECTED,
            )
        )
    }


def flag_row(row: dict, review: RemoteDecisionReview | None) -> dict:
    """Mark a read row as owner-rejected — ONLY when it is, so every other row
    keeps its exact shape. (Only `get_decision` and the audit view of
    `list_decisions` ever return a rejected decision.)"""
    if review is not None and review.state == REVIEW_REJECTED:
        row["rejected_remote"] = True
        row["rejected_note"] = review.note
    return row


def decision_source(d: Decision) -> dict | None:
    """The read shape of a decision's source mark (None = not recorded)."""
    return source_out(d.source_kind, d.source_run_id)


def _stamp_source(row: Decision, source: tuple[str, str | None] | None, from_remote: bool) -> None:
    """Set the source mark on a NEW decision row: `from_remote` is always
    `remote`; an explicit `source` wins next; otherwise it is read from the
    MCP request being served (`write_source`: `musher` with the run id when
    the request carries the Musher run header, else `typed`)."""
    if from_remote:
        kind, run_id = write_source(remote=True)
    elif source is not None:
        kind, run_id = source
    else:
        kind, run_id = write_source()
    row.source_kind = kind
    row.source_run_id = run_id


# --- decision-write safety (snowlinedev/Snowline#200) ------------------------
# THE INCIDENT: a `supersede_decision` call landed with the rationale AND literal
# tool-call XML absorbed into the `decision` field (a closing tag, then a
# `<parameter name="rationale">` tag, then the rationale text), with `rationale`
# stored NULL. Decisions are append-only, so the only repair was to supersede
# the bad row, leaving a permanent junk node in the DAG. So a write whose text
# carries leaked tool-call markup is REFUSED before anything is stored.
#
# Each pattern targets the leak shape narrowly, so ordinary text that mentions
# XML, HTML (`<br>`), generics (`List<int>`) or markdown is never refused. All
# are case-insensitive. `allow_markup=True` (main surface only) skips them.
LEAKED_MARKUP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # A tag named after this tool's own text parameters. Closing tags are never
    # placeholders, so all four names are refused. Opening tags only for
    # `decision`/`rationale`: `<scope>` is a common placeholder in prose
    # ("`<scope>:<name>`").
    (
        "closing tag named after a tool parameter",
        re.compile(r"</\s*(?:decision|rationale|scope|prior_decision_id)\s*>", re.I),
    ),
    (
        "opening tag named after a tool parameter",
        re.compile(r"<\s*(?:decision|rationale)\s*>", re.I),
    ),
    # The function-call parameter wrapper itself.
    ("tool-call parameter tag", re.compile(r"<\s*parameter\s+name\s*=", re.I)),
    ("tool-call parameter closing tag", re.compile(r"</\s*parameter\s*>", re.I)),
    # The invocation wrapper (`<invoke ...>` / `</invoke>`).
    ("tool-call invoke tag", re.compile(r"</?\s*invoke(?:\s|>)", re.I)),
    # Namespaced and block wrappers around tool calls — tag form only, so the
    # bare words in prose are fine.
    ("namespaced tool-call tag", re.compile(r"</?\s*antml:", re.I)),
    ("function-calls wrapper tag", re.compile(r"</?\s*function_calls\s*>", re.I)),
)

# Only checked when `rationale` is empty: `decision` contains `rationale`
# followed by tag or JSON-key punctuation (`rationale>`, `rationale">`,
# `"rationale":`) — the trace of a rationale pasted INTO the decision. A plain
# "Rationale:" line or the word in a sentence does not match.
PASTED_RATIONALE_PATTERN = re.compile(
    r"rationale[\"']?\s*>|[\"']rationale[\"']\s*:", re.I
)

_MARKUP_GUIDANCE = (
    "Nothing was stored. Pass `decision` and `rationale` as separate plain-text "
    "arguments, with no tool-call markup inside either one."
)
_ALLOW_MARKUP_HINT = (
    " If this markup is genuinely part of the decision text, the main-surface "
    "record_decision and supersede_decision accept allow_markup=true."
)


class DecisionMarkupError(ValueError):
    """A decision write was refused because `decision` or `rationale` carries
    leaked tool-call markup (snowlinedev/Snowline#200). Nothing was stored."""


def _fragment(text: str, start: int, end: int, pad: int = 30) -> str:
    """A short quote of the offending markup with a little context."""
    lo, hi = max(0, start - pad), min(len(text), end + pad)
    frag = text[lo:hi].replace("\n", "\\n")
    return ("…" if lo > 0 else "") + frag + ("…" if hi < len(text) else "")


def check_decision_text(
    decision: str | None,
    rationale: str | None,
    *,
    allow_markup: bool = False,
    offer_escape_hatch: bool = True,
) -> None:
    """Raise `DecisionMarkupError` if `decision`/`rationale` look like a
    mangled tool call (see `LEAKED_MARKUP_PATTERNS`). Call BEFORE any write.
    `offer_escape_hatch=False` drops the `allow_markup` hint from the message
    (the remote surface has no such parameter)."""
    if allow_markup:
        return
    hint = _ALLOW_MARKUP_HINT if offer_escape_hatch else ""
    for field, text in (("decision", decision), ("rationale", rationale)):
        if not text:
            continue
        for label, pattern in LEAKED_MARKUP_PATTERNS:
            m = pattern.search(text)
            if m:
                raise DecisionMarkupError(
                    f"Refused: `{field}` contains what looks like leaked "
                    f"tool-call markup ({label}): \"{_fragment(text, m.start(), m.end())}\". "
                    f"{_MARKUP_GUIDANCE}{hint}"
                )
    if decision and not (rationale and rationale.strip()):
        m = PASTED_RATIONALE_PATTERN.search(decision)
        if m:
            raise DecisionMarkupError(
                "Refused: `rationale` is empty but `decision` contains what "
                "looks like a pasted rationale field: "
                f"\"{_fragment(decision, m.start(), m.end())}\". {_MARKUP_GUIDANCE}{hint}"
            )


# The write result echoes the stored `decision` in full up to this many
# characters (remote decisions are capped at 4,000; main ones may be longer).
# Past it, `decision_full` is cut and `decision_full_truncated` is true.
DECISION_ECHO_MAX = 16_000


def _write_echo(row: Decision) -> dict:
    """The fields that let a caller verify a write from its result alone:
    the stored decision text in full (bounded, with an explicit flag), its
    length, and whether a rationale was stored and how long it is."""
    text = row.decision or ""
    return {
        "decision_full": text[:DECISION_ECHO_MAX],
        "decision_full_truncated": len(text) > DECISION_ECHO_MAX,
        "decision_chars": len(text),
        "rationale_stored": bool(row.rationale),
        "rationale_chars": len(row.rationale or ""),
    }


def _decision_summary(text: str, limit: int = 200) -> str:
    """The first line of a decision statement, clamped — the 'header' view."""
    first = (text or "").strip().split("\n", 1)[0].strip()
    return first if len(first) <= limit else first[: limit - 1].rstrip() + "…"


def _decision_row(d: Decision, *, from_scope: str | None = None) -> dict:
    """The read-shape for one `Decision` row. `from_scope` (a slug) records which
    ANCESTOR scope an inherited decision was resolved from — absent (None) on the
    reader's own-scope rows, so a reader can tell inherited-from-ancestor from
    own-scope (decision ee999c8d)."""
    row = {
        "id": str(d.id),
        "decision": d.decision,
        "rationale": d.rationale,
        "at": d.recorded_at.isoformat() if d.recorded_at else None,
        "supersedes": str(d.supersedes_id) if d.supersedes_id else None,
        "shadow_origin": (
            {"node_id": d.shadow_origin_node_id, "label": d.shadow_origin_label}
            if d.shadow_origin_label
            else None
        ),
        "source": decision_source(d),
    }
    if from_scope is not None:
        row["from_scope"] = from_scope
    return row


def _leaves_for_one_scope(
    session: Session,
    scope_id: uuid.UUID | str,
    *,
    include_superseded: bool,
    limit: int,
) -> list[Decision]:
    """The newest `limit` decisions in exactly ONE scope (matched by the STABLE
    `scope_id` soft reference — survives a platform-side slug rename), leaves-only
    unless `include_superseded`. Supersession is intra-scope, so the leaf filter
    is applied PER scope — the unit the inherited walk collects once per ancestor.
    """
    sid = scope_id if isinstance(scope_id, uuid.UUID) else uuid.UUID(str(scope_id))
    stmt = (
        select(Decision)
        .where(Decision.scope_id == sid)
        .order_by(Decision.recorded_at.desc())
        .limit(limit)
    )
    if not include_superseded:
        stmt = stmt.where(current_leaf_filter(Decision.scope_id == sid))
    return list(session.scalars(stmt))


def _leaves_for_scopes(
    session: Session,
    scope_ids: list[uuid.UUID],
    *,
    include_superseded: bool,
    limit: int,
) -> dict[uuid.UUID, list[Decision]]:
    """The newest `limit` decisions PER scope for a whole set of scopes, in ONE
    query — the batched form of `_leaves_for_one_scope` for the ancestor-inherited
    walk (issue #14: avoid a per-ancestor query storm).

    Supersession is strictly intra-scope (a superseding leaf carries the SAME
    `scope_id` as the row it supersedes), so the leaf filter's "is some sibling's
    supersedes target" sub-select can be scoped to the WHOLE set
    (`scope_id IN (:ids)`) and still resolve exactly as the per-scope filter does:
    a row only appears in the sub-select via a same-scope superseder. Rows are
    fetched newest-first across all scopes, then grouped in Python and each
    scope's group clamped to `limit` — identical to N separate per-scope queries
    each `ORDER BY recorded_at DESC LIMIT limit`.
    """
    by_scope: dict[uuid.UUID, list[Decision]] = {sid: [] for sid in scope_ids}
    if not scope_ids:
        return by_scope
    stmt = (
        select(Decision)
        .where(
            Decision.scope_id.in_(scope_ids),
            # Rejected remote decisions never apply (work item 4a5c16d8).
            Decision.id.not_in(rejected_ids_subquery()),
        )
        .order_by(Decision.recorded_at.desc(), Decision.id.desc())
    )
    if not include_superseded:
        stmt = stmt.where(current_leaf_filter(Decision.scope_id.in_(scope_ids)))
    for d in session.scalars(stmt):
        bucket = by_scope.get(d.scope_id)
        if bucket is None:  # defensive; every chain id is pre-seeded above
            bucket = by_scope[d.scope_id] = []
        if len(bucket) < limit:  # per-scope LIMIT, applied in Python
            bucket.append(d)
    return by_scope


# --- writes -----------------------------------------------------------------


def record_decision(
    session: Session,
    scope_slug: str,
    scope_id: uuid.UUID | str,
    decision: str,
    rationale: str | None = None,
    *,
    from_remote: bool = False,
    allow_markup: bool = False,
    source: tuple[str, str | None] | None = None,
) -> dict:
    """Record a design/planning decision against a scope.

    The caller resolves the scope against the PLATFORM first (governance has no
    local scope table) and passes the soft reference: `scope_slug` + `scope_id`.
    Always creates a fresh leaf.

    Source mark (#386): `from_remote=True` (the public `remote` surface)
    stamps `remote`; else an explicit `source=(kind, run_id)`; else it is read
    from the MCP request being served (`musher` + run id with the Musher run
    header, otherwise `typed`). Every graduation path records through here,
    so it is stamped the same way.

    Refuses (`DecisionMarkupError`, nothing stored) text carrying leaked
    tool-call markup unless `allow_markup` (#200). Every graduation path
    records through here, so they are covered too. The result carries the
    write echo (`decision_full`, `rationale_stored`, ...; see `_write_echo`).
    """
    check_decision_text(
        decision, rationale, allow_markup=allow_markup,
        offer_escape_hatch=not from_remote,
    )
    sid = scope_id if isinstance(scope_id, uuid.UUID) else uuid.UUID(str(scope_id))
    row = Decision(
        scope_id=sid,
        scope_slug=scope_slug,
        decision=decision,
        rationale=rationale,
    )
    _stamp_source(row, source, from_remote)
    session.add(row)
    session.flush()
    # EMIT (spec §7): write a pending WebhookDelivery per matching subscriber IN
    # this same transaction (transactional outbox) — a near-zero-cost no-op when
    # nobody is subscribed. The delivery loop signs + POSTs it asynchronously.
    replication.emit_decision_event(
        session, EVENT_DECISION_RECORDED, row, scope_slug
    )
    # STREAM emit (replication-continuity §3.2, #79): the same write on the
    # replication-class outbox, v2 envelope, emit-time seq (no-op unpaired).
    replication_stream.emit(
        session, EVENT_DECISION_RECORDED, replication_stream.decision_payload(row)
    )
    out = {
        "id": str(row.id),
        "scope": scope_slug,
        "decision": _decision_summary(row.decision),
        "recorded_at": row.recorded_at.isoformat() if row.recorded_at else None,
        "supersedes": None,
        "source": decision_source(row),
        **_write_echo(row),
    }
    return out


def supersede_decision(
    session: Session,
    prior_decision_id: str,
    decision: str,
    rationale: str | None = None,
    scope: str | None = None,
    *,
    allow_markup: bool = False,
    from_remote: bool = False,
    source: tuple[str, str | None] | None = None,
) -> dict:
    """Record a new decision that supersedes an existing one. The prior row stays
    in the table for audit; future reads return only the new leaf by default.

    `scope` is optional and defaults to the prior decision's scope. Passing a
    `scope` slug different from the prior's raises — supersession is an
    intra-scope edit, not a cross-scope rewrite. Chains extend by one link.

    Refuses leaked tool-call markup exactly as `record_decision` does (#200),
    before the prior is even looked up; the result carries the same echo.

    The source mark is set exactly as `record_decision` sets it
    (`from_remote=True` only via `remote_supersede_decision`).
    """
    check_decision_text(
        decision, rationale, allow_markup=allow_markup,
        offer_escape_hatch=not from_remote,
    )
    try:
        prior_uuid = uuid.UUID(str(prior_decision_id))
    except (ValueError, AttributeError) as exc:
        raise DecisionNotFoundError(
            f"not a valid decision id: {prior_decision_id!r}"
        ) from exc
    prior = session.get(Decision, prior_uuid)
    if prior is None:
        raise DecisionNotFoundError(f"no decision with id {prior_decision_id!r}")
    if scope is not None and scope != prior.scope_slug:
        raise DecisionScopeMismatchError(
            f"supersede_decision: scope={scope!r} does not match prior decision's "
            f"scope {prior.scope_slug!r}. Record a fresh decision in the new "
            f"scope instead."
        )
    row = Decision(
        scope_id=prior.scope_id,
        scope_slug=prior.scope_slug,
        decision=decision,
        rationale=rationale,
        supersedes_id=prior.id,
    )
    _stamp_source(row, source, from_remote)
    session.add(row)
    session.flush()
    # EMIT (spec §7): the superseding leaf is itself a decision event — emit
    # `decision.superseded` for it (transactional outbox, same txn). Its payload's
    # `supersedes_id` carries the prior link a receiver orders by.
    replication.emit_decision_event(
        session, EVENT_DECISION_SUPERSEDED, row, prior.scope_slug
    )
    # STREAM emit (replication-continuity §3.2, #79) — the superseding leaf's
    # payload carries `supersedes_id`, the link apply preserves.
    replication_stream.emit(
        session,
        EVENT_DECISION_SUPERSEDED,
        replication_stream.decision_payload(row),
    )
    out = {
        "id": str(row.id),
        "scope": prior.scope_slug,
        "decision": _decision_summary(row.decision),
        "recorded_at": row.recorded_at.isoformat() if row.recorded_at else None,
        "supersedes": str(prior.id),
        "source": decision_source(row),
        **_write_echo(row),
    }
    return out


_FIND_THE_ID = (
    "Find the id in the `nearby` list of an earlier record_decision result, "
    "or with list_decisions, applicable_decisions or governance_corpus_search."
)


def decision_brief(d: Decision) -> dict:
    """id + one-line summary + recorded date: what a voice session reads out."""
    return {
        "id": str(d.id),
        "decision": _decision_summary(d.decision),
        "recorded_at": d.recorded_at.isoformat() if d.recorded_at else None,
    }


def remote_supersede_decision(
    session: Session,
    prior_decision_id: str,
    scope_id: uuid.UUID | str,
    scope_slug: str,
    decision: str,
    rationale: str | None = None,
) -> dict:
    """The remote surface's supersede (#373): checks the prior at record time,
    then records through `supersede_decision(from_remote=True)` — the same
    supersession and events as every other path, stamped `remote` — in the caller's
    ONE transaction. Any refusal raises `SupersedeRefusedError` before a row
    is written; the caller's `session_scope` rolls back, so nothing is stored.

    Checks: the id is a full decision id (any spelling `uuid.UUID` accepts;
    the main surface does not resolve
    short prefixes, so neither does this); the prior exists; it is on the
    same scope (`scope_id`) as the new decision; it was not rejected by the
    owner; and it is a CURRENT leaf (nothing that counts supersedes it, the
    same rule the reads use: `current_leaf_filter`).

    Race: the prior row is locked `FOR UPDATE` before the leaf check, so two
    remote calls superseding the same prior serialize; the second re-reads
    after the first commits, sees the new superseder and is refused as
    already superseded. (The main `supersede_decision` takes no such lock:
    the main surface deliberately allows a branch.)

    The result is `supersede_decision`'s, plus `replaced`: the prior's id,
    one-line summary and recorded date."""
    check_decision_text(decision, rationale, offer_escape_hatch=False)
    raw = (prior_decision_id or "").strip()
    try:
        prior_uuid = uuid.UUID(raw)
    except (ValueError, AttributeError):
        raise SupersedeRefusedError(
            f"Nothing was stored: supersedes={prior_decision_id!r} is not a "
            "full decision id. Pass the whole id, like "
            "'3f1c2a9e-0b7d-4c55-9a51-2e8f6d4b7c10'; a short prefix is not "
            f"accepted. {_FIND_THE_ID}"
        ) from None
    sid = scope_id if isinstance(scope_id, uuid.UUID) else uuid.UUID(str(scope_id))
    prior = session.scalars(
        select(Decision).where(Decision.id == prior_uuid).with_for_update()
    ).first()
    if prior is None:
        raise SupersedeRefusedError(
            f"Nothing was stored: no decision has the id {raw!r}. "
            f"{_FIND_THE_ID}"
        )
    if prior.scope_id != sid:
        raise SupersedeRefusedError(
            f"Nothing was stored: decision {raw!r} is on scope "
            f"{prior.scope_slug!r}, not {scope_slug!r}. A decision can only "
            "replace an earlier decision on the same scope. Record this "
            "decision without `supersedes` and name the other decision in the "
            "rationale instead."
        )
    review = session.get(RemoteDecisionReview, prior.id)
    if review is not None and review.state == REVIEW_REJECTED:
        raise SupersedeRefusedError(
            f"Nothing was stored: decision {raw!r} was rejected by the owner "
            "and is not a current decision, so there is nothing to replace. "
            "Record this decision without `supersedes`."
        )
    superseder = _counting_successor(session, prior.id)
    if superseder is not None:
        # Name the CURRENT decision on that line (follow the successors that
        # count), which is what the session should replace instead.
        head, seen = superseder, {prior.id}
        while head.id not in seen:
            seen.add(head.id)
            nxt = _counting_successor(session, head.id)
            if nxt is None:
                break
            head = nxt
        raise SupersedeRefusedError(
            f"Nothing was stored: decision {raw!r} is already superseded, so "
            f"it is no longer current. The current decision on that line is "
            f"{head.id} ({_decision_summary(head.decision)!r}). If this "
            "decision replaces that one, pass its id in `supersedes` instead."
        )
    out = supersede_decision(
        session, str(prior.id), decision, rationale, from_remote=True
    )
    out["replaced"] = decision_brief(prior)
    return out


def _counting_successor(session: Session, decision_id: uuid.UUID) -> Decision | None:
    """The newest decision that supersedes `decision_id` AND counts (#373),
    id-tiebroken like `get_decision`'s `superseded_by`; None if none."""
    return session.scalars(
        select(Decision)
        .where(Decision.supersedes_id == decision_id, counts_as_superseder())
        .order_by(Decision.recorded_at.desc(), Decision.id.desc())
    ).first()


def mark_decisions_compatible(
    session: Session,
    decision_id: str,
    other_id: str,
    actor: str | None = None,
) -> dict:
    """Record §6.1's explicit compatibility judgment over a flagged concurrent
    pair (#97) — the missing half of "the flag clears once the supersession edge
    exists (or the pair is explicitly marked compatible)". Both decisions STAY
    active; the pair leaves the `unreconciled` view on both instances.

    The pair MUST already be flagged locally (`PairNotConcurrentError` otherwise)
    — you can only judge a pair detection surfaced. Idempotent + permanent: the
    judgment anchors to the immutable normalized pair, re-marking is a no-op, and
    there is no unmark verb (a wrong call is corrected by superseding a member,
    the existing path). Replicates through both the legacy webhook bus and the
    replication stream, matching `decision.superseded`'s emit site.
    """
    try:
        a = uuid.UUID(str(decision_id))
        b = uuid.UUID(str(other_id))
    except (ValueError, AttributeError) as exc:
        raise DecisionNotFoundError(
            f"not a valid decision id pair: {decision_id!r}, {other_id!r}"
        ) from exc
    row = concurrence.get_pair(session, a, b)
    if row is None:
        raise PairNotConcurrentError(
            f"decisions {decision_id!r} and {other_id!r} are not a flagged "
            f"concurrent-sibling pair on this instance — nothing to mark "
            f"compatible (see the unreconciled view for judgeable pairs)."
        )
    lo, hi = row.decision_id, row.concurrent_with_id
    who = actor or replication_stream.source_id()
    already_marked = row.marked_compatible_at is not None
    row = concurrence.mark_compatible(
        session, lo, hi, replication_stream.utcnow(), create_if_absent=False
    )
    # The STORED stamp is the truth everywhere (the earliest wins) — the
    # payloads and the response carry it, never a fresher wall-clock that the
    # store rejected.
    marked_at = row.marked_compatible_at
    if not already_marked:
        # EMIT (spec §7 / §6.1, #97) — only when the mark actually landed: a
        # re-mark is a pure no-op, so re-emitting it would just replay the same
        # permanent fact (and misstamp it with a later timestamp). The scope_ids
        # of the two members anchor the legacy bus's scope filter; the stream
        # carries the normalized pair.
        d_lo = session.get(Decision, lo)
        d_hi = session.get(Decision, hi)
        replication.emit_marked_compatible_event(
            session,
            lo,
            hi,
            who,
            marked_at,
            {d.scope_id for d in (d_lo, d_hi) if d is not None},
        )
        replication_stream.emit(
            session,
            EVENT_DECISION_MARKED_COMPATIBLE,
            replication_stream.marked_compatible_payload(lo, hi, who, marked_at),
        )
    return {
        "decision_id": str(lo),
        "concurrent_with_id": str(hi),
        "marked_compatible_at": marked_at.isoformat(),
        "actor": who,
    }


# --- reads ------------------------------------------------------------------


def get_decision(session: Session, decision_id: str) -> dict:
    """The full decision — statement + rationale + lineage — by id. Read-only;
    raises on an unknown/invalid id."""
    try:
        key = uuid.UUID(str(decision_id))
    except (ValueError, TypeError):
        raise DecisionNotFoundError(
            f"not a valid decision id: {decision_id!r}"
        ) from None
    d = session.get(Decision, key)
    if d is None:
        raise DecisionNotFoundError(f"no decision with id {decision_id!r}")
    # The supersession DAG is BRANCHING (≥2 children is a permanent state after
    # a §6 partition race), so the scalar pick must be deterministic — the
    # NEWEST superseder, id-tiebroken — or converged stores would answer
    # differently. `concurrent_with` below is where a competing pair surfaces.
    # Only a superseder that counts replaces anything (#373).
    superseded_by = session.scalars(
        select(Decision.id)
        .where(Decision.supersedes_id == d.id, counts_as_superseder())
        .order_by(Decision.recorded_at.desc(), Decision.id.desc())
    ).first()
    row = {
        "id": str(d.id),
        "scope": d.scope_slug,
        "decision": d.decision,
        "rationale": d.rationale,
        "at": d.recorded_at.isoformat() if d.recorded_at else None,
        "supersedes": str(d.supersedes_id) if d.supersedes_id else None,
        "superseded_by": str(superseded_by) if superseded_by else None,
        # §6.1 concurrent-sibling markers: the OTHER member of each still-
        # unreconciled flagged pair. Empty once a supersession touches either
        # member (the flag is derived, so it clears on both sides).
        "concurrent_with": concurrence.concurrent_with(session, d.id),
        "shadow_origin": (
            {"node_id": d.shadow_origin_node_id, "label": d.shadow_origin_label}
            if d.shadow_origin_label
            else None
        ),
        "source": decision_source(d),
    }
    # A decision the owner rejected (pre-#386) is still served by id (with
    # `rejected_remote` + the reject note) — the default reads drop it.
    return flag_row(row, rejected_reviews(session, [d.id]).get(d.id))


def _resolve_list_limit(limit: int | None, default: int = 50, cap: int = 500) -> int:
    if limit is None:
        return default
    return max(1, min(int(limit), cap))


def parse_since(value: str | None) -> datetime | None:
    """An ISO-8601 date or datetime (`2026-12-24`, `2026-12-24T09:30`,
    `...Z`, `...+01:00`) to naive UTC, the stored convention. Raises
    `ValueError` with a usable message on anything else."""
    if value is None or not str(value).strip():
        return None
    raw = str(value).strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        raise ValueError(
            f"since must be an ISO-8601 date or time like '2026-12-24' or "
            f"'2026-12-24T09:30:00Z'; got {value!r}"
        ) from None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def list_decisions(
    session: Session,
    scope_id: uuid.UUID | str | None,
    scope_slug: str | None,
    limit: int | None = None,
    include_superseded: bool = False,
    *,
    source: str | None = None,
    since: str | datetime | None = None,
    offset: int = 0,
) -> dict:
    """Browse decision history — headers only (id, one-line summary, recorded
    `at`, supersedes/superseded_by lineage markers, `source`), newest-first,
    payload-capped and paged.

    With a scope: EXACT-scope, matched by the STABLE `scope_id` (the caller
    resolves the slug against the platform first); `scope_slug` is carried for
    the response's display `scope` field only. Without a scope (`scope_id`
    None): every scope, each row carrying its `scope` — then `source` or
    `since` is required, so the cross-scope read always answers a narrow
    question ("what did remote / Musher write since T", #386).

    `source` keeps only decisions written from that source (`typed`,
    `remote`, `musher`; decisions written before the source mark existed have
    none and never match). `since` keeps decisions recorded at or after that
    time (ISO-8601; naive = UTC).

    By default (`include_superseded=False`) returns only chain leaves — the
    current decisions; `include_superseded=True` exposes full chains for audit.
    Decisions the owner rejected (pre-#386) are left out of the default view
    and included (flagged `rejected_remote`) in the audit view.
    Capped at `limit` (default 50, max 500) from `offset`, with `items_total`
    carrying the true depth and `next_offset` the next page's offset (null at
    the end). Expand any row's full body via `get_decision(id)`. Read-only.

    Keying on `scope_id` (not the mutable slug) keeps pre-rename decisions visible
    after a platform-side slug rename — the slug changes, the id survives (#11).
    """
    lim = _resolve_list_limit(limit)
    offset = max(0, int(offset or 0))
    source = parse_source_filter(source)
    since_at = since if isinstance(since, datetime) else parse_since(since)
    cross_scope = scope_id is None
    if cross_scope and source is None and since_at is None:
        raise ValueError(
            "list_decisions needs a scope, or a source or since filter to list "
            "across every scope"
        )
    filters = []
    if cross_scope:
        sid = None
        scope_filter = true()
    else:
        sid = scope_id if isinstance(scope_id, uuid.UUID) else uuid.UUID(str(scope_id))
        scope_filter = Decision.scope_id == sid
        filters.append(scope_filter)
    if source is not None:
        filters.append(Decision.source_kind == source)
    if since_at is not None:
        filters.append(Decision.recorded_at >= since_at)
    if not include_superseded:
        filters.append(current_leaf_filter(scope_filter))
        filters.append(Decision.id.not_in(rejected_ids_subquery()))
    total = session.scalar(
        select(func.count()).select_from(Decision).where(*filters)
    ) or 0
    page = list(
        session.scalars(
            select(Decision)
            .where(*filters)
            .order_by(Decision.recorded_at.desc(), Decision.id.desc())
            .offset(offset)
            .limit(lim)
        )
    )
    reviews = rejected_reviews(session, [d.id for d in page])
    superseder: dict[uuid.UUID, uuid.UUID] = {}
    if include_superseded and page:
        # Ascending order + overwrite ⇒ the retained entry is the NEWEST
        # superseder (id-tiebroken) — the same deterministic pick as
        # `get_decision`'s `superseded_by` (branching DAG: ≥2 children is a
        # reachable permanent state).
        for prior_id, succ_id in session.execute(
            select(Decision.supersedes_id, Decision.id)
            .where(
                Decision.supersedes_id.in_([d.id for d in page]),
                counts_as_superseder(),
            )
            .order_by(Decision.recorded_at, Decision.id)
        ):
            superseder[prior_id] = succ_id
    rows = []
    for d in page:
        row = _decision_list_row(d, superseder)
        if cross_scope:
            row["scope"] = d.scope_slug
        rows.append(flag_row(row, reviews.get(d.id)))
    end = offset + len(page)
    out = {
        "scope": scope_slug if not cross_scope else None,
        "include_superseded": include_superseded,
        "decisions": rows,
        "items_total": total,
        "next_offset": end if end < total else None,
    }
    if source is not None:
        out["source"] = source
    if since_at is not None:
        out["since"] = since_at.isoformat()
    return out


def _decision_list_row(
    d: Decision, superseder: dict[uuid.UUID, uuid.UUID]
) -> dict:
    """Header row for `list_decisions` — id + one-line summary + at + lineage
    markers + source. `get_decision(id)` expands the full body + rationale on
    demand."""
    succ = superseder.get(d.id)
    return {
        "id": str(d.id),
        "decision": _decision_summary(d.decision),
        "at": d.recorded_at.isoformat() if d.recorded_at else None,
        "supersedes": str(d.supersedes_id) if d.supersedes_id else None,
        "superseded_by": str(succ) if succ else None,
        "source": decision_source(d),
    }


def applicable_decisions(
    session: Session,
    scope_slug: str,
    scope_client: ScopeClient,
    *,
    include_superseded: bool = False,
    limit: int = 50,
) -> dict:
    """Decisions APPLICABLE at a scope, ANCESTOR-INHERITED (decision ee999c8d) —
    the §6.1 behavior, carried over HTTP.

    The ancestor chain lives in the PLATFORM now, so this asks the injected
    `scope_client` for it (`GET /scopes/{slug}/ancestors`): the reader's own
    scope first, then each `parent_id` ancestor nearest-first, the platform
    already HALTING at the first `isolated` node and the forest root. For each
    chain scope, governance collects that scope's current decision leaves (the
    leaf filter stays PER scope — supersession is intra-scope). Each INHERITED
    row carries `from_scope` (the ancestor slug it came from); the reader's OWN
    rows omit it.

    The result is OWN scope first, then ancestors by distance, newest-first
    WITHIN each scope, capped at `limit` — so the cap never truncates the
    reader's own current decisions in favour of a fresher ancestor's (#651
    review). `scope_client` is injectable so tests stub it without a running
    platform; the chain ROWS carry `id` + `slug` (the platform's `to_row` shape).

    Decisions the owner rejected (pre-#386) are never applicable. Every row
    carries its `source` mark (provenance only).

    Leaves are collected by each chain scope's STABLE `id` (not its slug), so a
    platform-side slug rename can't make pre-rename governance invisible — the
    slug the platform now serves drives `from_scope` (display) only (#11).
    """
    chain = scope_client.ancestors(scope_slug)
    chain_ids = [uuid.UUID(str(sc["id"])) for sc in chain]
    # ONE query for every chain scope's leaves (issue #14), then group + tag in
    # Python — preserving the walk's own-first / nearest-ancestor-next order and
    # the per-scope LIMIT (supersession is intra-scope, so the batched leaf filter
    # is exactly the per-scope one).
    by_scope = _leaves_for_scopes(
        session,
        chain_ids,
        include_superseded=include_superseded,
        limit=limit,
    )
    collected: list[dict] = []
    for depth, (sc, sid) in enumerate(zip(chain, chain_ids)):
        sc_slug = sc["slug"]
        for d in by_scope.get(sid, ()):
            collected.append(
                _decision_row(d, from_scope=None if depth == 0 else sc_slug)
            )
    total = len(collected)  # true depth BEFORE the cap, so a reader sees "more"
    collected = collected[:limit]
    return {"scope": scope_slug, "decisions": collected, "items_total": total}
