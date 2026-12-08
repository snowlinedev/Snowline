"""Vendored plugin-contract constants + the contract-version compatibility check
(the published contract dependency, issue #19).

These constants are a deliberate COPY of governance's PRODUCER copy
(`snowline_governance.contract`). The SDK is the published, light dependency that
EXTERNAL plugins install, so it must NOT depend on snowline-governance (or the
platform) at runtime — governance pulls sqlalchemy/psycopg, far too heavy for a
plugin client. Vendoring keeps this module to stdlib only; a drift-guard test
(`governance/tests/test_contract_drift.py`, a dev-only dep on this SDK) pins this
copy EQUAL to the governance source of truth so the two can never silently fork.

Pure constants + one pure function — no imports beyond stdlib.
"""

EVENT_DECISION_RECORDED: str = "decision.recorded"
EVENT_DECISION_SUPERSEDED: str = "decision.superseded"
# §6.1's explicit compatibility judgment — the missing half of "the flag clears
# once the supersession edge exists (OR the pair is explicitly marked
# compatible)" (#97). A permanent idempotent mark on the immutable normalized
# concurrence pair; apply is an order-independent upsert (no LWW, no unmark).
# Additive vocabulary — vendored EQUAL to the producer, both packages one commit,
# NO CONTRACT_VERSION bump (the envelope keying fields are unchanged).
EVENT_DECISION_MARKED_COMPATIBLE: str = "decision.marked_compatible"
# The owner-review state of a decision recorded through the public `remote`
# surface (Snowline#341): `unconfirmed` when recorded, then `confirmed` or
# `rejected`. Replicated so the flag follows the decision to the paired
# instance and a confirm/reject on either side reaches the other. Apply is an
# order-independent monotone merge (unconfirmed < confirmed < rejected), so no
# LWW register is needed. Additive vocabulary - both pinned EVENT_TYPES copies
# in one commit, NO CONTRACT_VERSION bump.
EVENT_DECISION_REMOTE_REVIEW_SET: str = "decision.remote_review_set"

# Full-write-surface coverage (replication-continuity §4 / §9 item 3, #79) —
# governance's shadow-graph, artifact (spec/plan/reference doc), and graduation
# provenance events, one per lifecycle write. Vendored EQUAL to the producer's
# copy (`snowline_governance.contract`) — both packages, one commit; the drift
# guard keeps them from silently forking.
EVENT_SHADOW_BRANCH_CREATED: str = "shadow.branch_created"
EVENT_SHADOW_BRANCH_ARCHIVED: str = "shadow.branch_archived"
EVENT_SHADOW_NOTES_SET: str = "shadow.notes_set"
EVENT_SHADOW_NODE_ADDED: str = "shadow.node_added"
EVENT_SHADOW_CITATION_ADDED: str = "shadow.citation_added"
EVENT_SHADOW_CONVERSATION_APPENDED: str = "shadow.conversation_appended"
EVENT_SHADOW_GRADUATED: str = "shadow.graduated"
EVENT_ARTIFACT_REGISTERED: str = "artifact.registered"
EVENT_ARTIFACT_REVISED: str = "artifact.revised"
EVENT_ARTIFACT_RESOLVED: str = "artifact.resolved"
EVENT_ARTIFACT_MATURITY_SET: str = "artifact.maturity_set"
EVENT_ARTIFACT_GOVERNS_SET: str = "artifact.governs_set"
# Artifact-level supersession (#166) — the consolidate/retire pointer
# (`superseded_by_id`/`superseded_at` on the retired artifact). Register-class
# (LWW on the pointer). Additive vocabulary — vendored EQUAL to the producer,
# both packages one commit, NO CONTRACT_VERSION bump.
EVENT_ARTIFACT_SUPERSEDED: str = "artifact.superseded"
# Structured code anchors (#172) — register-class wholesale replace of the
# spec↔code map. Vendored EQUAL to the producer, same additive posture.
EVENT_ARTIFACT_CODE_REFS_SET: str = "artifact.code_refs_set"
# The platform's own adoption (replication-continuity §8, §9 item 5, issue
# #81): the scope namespace dogfoods the same contract it offers plugins.
EVENT_SCOPE_CREATED: str = "scope.created"
EVENT_SCOPE_UPDATED: str = "scope.updated"
# Memory's replication vocabulary (replication-continuity §4 coverage note, #80).
# Memory is a per-name last-writer-wins register with tombstoned deletes: `set`
# carries the winning write, `forgotten` the tombstone. EVERY event type any
# plugin introduces lands in BOTH pinned EVENT_TYPES copies in one commit (§3.2),
# so this registry stays the whole platform's vocabulary — not just governance's.
EVENT_MEMORY_SET: str = "memory.set"
EVENT_MEMORY_FORGOTTEN: str = "memory.forgotten"
# The owner-review state of a memory saved through the public `remote` surface
# (Snowline#341): `unconfirmed` when saved, `confirmed` once the owner confirms
# (a reject is an ordinary `memory.forgotten`). A per-name last-writer-wins
# register on its own clock, so a confirm beats the save it reviews and a
# later remote save under the same name re-opens the review.
EVENT_MEMORY_REMOTE_REVIEW_SET: str = "memory.remote_review_set"
# The platform's milestone-registry REPLICATION vocabulary (milestones.md §9,
# issue #145): the platform's second identity primitive dogfoods the same
# replication-class contract scopes do, on the platform's own stream. Each event
# carries FULL ROW STATE plus an authored-at LWW stamp; identity on the wire is
# the canonical address (anchor slug + name), never the instance-local UUID.
# `dependency_changed` carries an add/remove edge DELTA (idempotent, no
# concurrent-edge clobber); `merged` carries the tombstone + terminal-target
# addresses. Additive vocabulary — vendored EQUAL to the producer's copy, both
# packages one commit, NO CONTRACT_VERSION bump (the envelope keying fields are
# unchanged, exactly like the scope/memory additions). NOT to be confused with
# the DEFERRED webhook-class notification bus (milestones.md §5): these are the
# replication-class peer-stream events, unusable as notifications under origin
# suppression.
EVENT_MILESTONE_CREATED: str = "milestone.created"
EVENT_MILESTONE_UPDATED: str = "milestone.updated"
EVENT_MILESTONE_TRANSITIONED: str = "milestone.transitioned"
EVENT_MILESTONE_DEPENDENCY_CHANGED: str = "milestone.dependency_changed"
EVENT_MILESTONE_MERGED: str = "milestone.merged"

EVENT_TYPES: frozenset[str] = frozenset(
    {
        EVENT_DECISION_RECORDED,
        EVENT_DECISION_SUPERSEDED,
        EVENT_DECISION_MARKED_COMPATIBLE,
        EVENT_DECISION_REMOTE_REVIEW_SET,
        EVENT_SHADOW_BRANCH_CREATED,
        EVENT_SHADOW_BRANCH_ARCHIVED,
        EVENT_SHADOW_NOTES_SET,
        EVENT_SHADOW_NODE_ADDED,
        EVENT_SHADOW_CITATION_ADDED,
        EVENT_SHADOW_CONVERSATION_APPENDED,
        EVENT_SHADOW_GRADUATED,
        EVENT_ARTIFACT_REGISTERED,
        EVENT_ARTIFACT_REVISED,
        EVENT_ARTIFACT_RESOLVED,
        EVENT_ARTIFACT_MATURITY_SET,
        EVENT_ARTIFACT_GOVERNS_SET,
        EVENT_ARTIFACT_SUPERSEDED,
        EVENT_ARTIFACT_CODE_REFS_SET,
        EVENT_SCOPE_CREATED,
        EVENT_SCOPE_UPDATED,
        EVENT_MEMORY_SET,
        EVENT_MEMORY_FORGOTTEN,
        EVENT_MEMORY_REMOTE_REVIEW_SET,
        EVENT_MILESTONE_CREATED,
        EVENT_MILESTONE_UPDATED,
        EVENT_MILESTONE_TRANSITIONED,
        EVENT_MILESTONE_DEPENDENCY_CHANGED,
        EVENT_MILESTONE_MERGED,
    }
)

# Version 2 (replication-continuity §3.2, #77): the stream envelope — `epoch`,
# EMIT-time `seq`, `peer_seen` — is a breaking addition over v1's
# delivery-time-seq shape. Without the bump, a v1 peer would silently accept
# and misprocess a v2 event under `check_contract_version`'s <= rule.
# DEPLOY ORDERING: governance's legacy fire-and-forget bus stamps this version
# into its (v1-shaped) payloads too, and a still-deployed SDK-v1 consumer's
# `verify_event` REJECTS version 2 — under the bus's attempt cap (default 5)
# those deliveries dead-letter. Upgrade webhook consumers to this SDK before
# or together with governance.
CONTRACT_VERSION: int = 2


class IncompatibleContractVersion(Exception):
    """Raised when an event/payload declares a `contract_version` NEWER than this
    SDK understands — i.e. the emitter (governance) is ahead of the consumer (this
    SDK). The consumer must upgrade before it can safely parse the payload."""


def check_contract_version(payload_version: int | None) -> None:
    """Raise `IncompatibleContractVersion` if an event/payload's contract version
    is newer (major-incompatible) than this SDK's `CONTRACT_VERSION`.

    Rule (kept deliberately simple for v1):
      * `None`  → a pre-versioning event; defaults to 1 and is ACCEPTED.
      * `<= CONTRACT_VERSION` → ACCEPTED (the SDK is at-or-ahead of the emitter).
      * `>  CONTRACT_VERSION` → REJECTED (the SDK is OLDER than the emitter and
        cannot assume forward compatibility across a major contract bump).

    The <= rule is for consumers of a STABLE envelope (fire-and-forget webhook
    subscribers via `verify_event`). Replication STREAMS do not use it: a
    stream's keying fields changed in v2, so `replication.ingest` holds ANY
    version-skewed envelope retryably in both directions
    (replication-continuity §3.2) rather than accepting an older one.
    """
    version = 1 if payload_version is None else payload_version
    if version > CONTRACT_VERSION:
        raise IncompatibleContractVersion(
            f"payload contract_version {version} is newer than this SDK's "
            f"CONTRACT_VERSION {CONTRACT_VERSION}; upgrade snowline-plugin-sdk"
        )
