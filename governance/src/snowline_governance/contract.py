"""Plugin-contract event registry — the published contract governance EMITs
(governance-plugin spec §7).

These constants are a deliberate, self-contained COPY of the monolith's
`snowline_substrate.contract` (#663) / the `snowline-plugin-sdk`'s vendored
`snowline_plugin_sdk.contract` (#666, decision 3fa71698). Governance is the
PRODUCER; the SDK is the CONSUMER. Both vendor the SAME literals so the wire
contract is byte-compatible, while neither imports the other at runtime:

  - Governance must NOT import the SDK at runtime — it is an independent plugin
    (import-purity: `snowline_governance` pulls no monolith/substrate code, and
    the SDK is a separate dev-only round-trip dependency, spec §10).
  - The SDK must NOT import substrate (it is the light dependency external
    plugins install).

So the registry is VENDORED in three places and pinned EQUAL by drift-guard
tests. Governance's guard (`tests/test_contract_drift.py`, a dev-only dep on the
SDK) asserts THIS copy equals `snowline_plugin_sdk.contract`'s, so the producer
and consumer can never silently fork.

Pure constants — no imports beyond stdlib.
"""

from __future__ import annotations

EVENT_DECISION_RECORDED: str = "decision.recorded"
EVENT_DECISION_SUPERSEDED: str = "decision.superseded"
# The missing half of §6.1's reconciliation sentence — "the flag clears once the
# supersession edge exists (OR the pair is explicitly marked compatible)" (#97).
# A permanent, idempotent judgment anchored to the immutable normalized pair on
# `decision_concurrences` (decisions are content-immutable — an "edit" is a
# supersession with a NEW id, so there is nothing to re-flag). No LWW, no unmark:
# apply is an order-independent upsert. Additive vocabulary (§3.2) — it lands in
# BOTH pinned EVENT_TYPES copies in ONE commit with NO CONTRACT_VERSION bump: a
# new event type does not change the envelope's keying fields, unlike v2's #77
# addition (epoch/emit-seq/peer_seen) that forced the bump.
EVENT_DECISION_MARKED_COMPATIBLE: str = "decision.marked_compatible"
# The owner-review state of a decision recorded through the public `remote`
# surface (Snowline#341): `unconfirmed` when recorded, then `confirmed` or
# `rejected`. Replicated so the flag follows the decision to the paired
# instance and a confirm/reject on either side reaches the other. Apply is an
# order-independent monotone merge (unconfirmed < confirmed < rejected), so no
# LWW register is needed. Additive vocabulary - both pinned EVENT_TYPES copies
# in one commit, NO CONTRACT_VERSION bump.
EVENT_DECISION_REMOTE_REVIEW_SET: str = "decision.remote_review_set"

# Full-write-surface coverage (replication-continuity §4 / §9 item 3, #79):
# one event type per lifecycle write, so two instances' governance stores can
# converge from events alone. The SHADOW graph events cover every shadow write
# (the conversation appender is ONE write path — `_append_conversation_event` —
# so message + agent.error share one event type); `shadow.graduated` is the
# provenance stamp both graduation shapes perform AFTER the decision event
# (node-level carries a `node_id`, branch-level carries none). The ARTIFACT
# events cover the spec/plan/reference docs — governance's "specs" ARE
# artifacts (`doc_kind`), there is no separate spec store.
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
# Artifact-level supersession (#166) — the consolidate/retire pointer: the
# retired artifact's `superseded_by_id`/`superseded_at` set in one write. A
# register-class event (LWW on the pointer — a partitioned double-supersede of
# the same artifact converges on the later write). Additive vocabulary (§3.2):
# lands in BOTH pinned EVENT_TYPES copies in ONE commit, NO CONTRACT_VERSION
# bump (envelope keying fields unchanged — the marked_compatible precedent).
EVENT_ARTIFACT_SUPERSEDED: str = "artifact.superseded"
# Structured code anchors (#172) — the spec↔code map set as one wholesale
# replace (mirrors governs_set). Register-class (LWW on the whole list).
# Additive vocabulary — both pinned copies, one commit, no version bump.
EVENT_ARTIFACT_CODE_REFS_SET: str = "artifact.code_refs_set"
# The platform's own adoption (replication-continuity §8, §9 item 5, issue
# #81): the scope namespace dogfoods the same contract it offers plugins.
# Governance does not emit these — they're vendored here ONLY so this copy
# stays equal to the SDK's (the drift guard below), which is what proves the
# producer/consumer registries can never silently fork.
EVENT_SCOPE_CREATED: str = "scope.created"
EVENT_SCOPE_UPDATED: str = "scope.updated"
# Memory's replication vocabulary (replication-continuity §4 coverage note, #80).
# Governance does not EMIT these — but EVENT_TYPES is the whole platform's
# drift-guarded vocabulary, not just governance's own: §3.2 pins every plugin's
# event types into BOTH copies (this producer copy and the SDK's) in one commit,
# so the drift guard (`tests/test_contract_drift.py`) keeps them byte-equal.
EVENT_MEMORY_SET: str = "memory.set"
EVENT_MEMORY_FORGOTTEN: str = "memory.forgotten"
# The owner-review state of a memory saved through the public `remote` surface
# (Snowline#341): `unconfirmed` when saved, `confirmed` once the owner confirms
# (a reject is an ordinary `memory.forgotten`). A per-name last-writer-wins
# register on its own clock, so a confirm beats the save it reviews and a
# later remote save under the same name re-opens the review.
EVENT_MEMORY_REMOTE_REVIEW_SET: str = "memory.remote_review_set"
# The platform's milestone-registry REPLICATION vocabulary (milestones.md §9,
# issue #145). Governance does not EMIT these — vendored here ONLY so this copy
# stays byte-equal to the SDK's (the drift guard). Additive vocabulary, NO
# CONTRACT_VERSION bump (envelope keying fields unchanged), same as scope/memory.
EVENT_MILESTONE_CREATED: str = "milestone.created"
EVENT_MILESTONE_UPDATED: str = "milestone.updated"
EVENT_MILESTONE_TRANSITIONED: str = "milestone.transitioned"
EVENT_MILESTONE_DEPENDENCY_CHANGED: str = "milestone.dependency_changed"
EVENT_MILESTONE_MERGED: str = "milestone.merged"

# The events GOVERNANCE'S OWN write surface emits — the coverage set the §4
# full-write-surface test pins (#117). Distinct from EVENT_TYPES below, which
# is the whole PLATFORM's drift-guarded vocabulary: when #80/#81 vendored the
# scope/memory events in (so the producer/SDK copies stay byte-equal), the
# coverage test kept asserting the FULL set and went permanently red —
# governance can never emit another plugin's events.
GOVERNANCE_EVENT_TYPES: frozenset[str] = frozenset(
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
    }
)

EVENT_TYPES: frozenset[str] = GOVERNANCE_EVENT_TYPES | frozenset(
    {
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

# The published contract version, stamped into every emitted payload. A consumer
# (the SDK) refuses a payload whose `contract_version` is NEWER than it
# understands; bumping this is a deliberate major contract change.
# Version 2 (replication-continuity §3.2, #77): the stream envelope — `epoch`,
# EMIT-time `seq`, `peer_seen` — a breaking addition, bumped in BOTH pinned
# copies in one commit (the drift guard keeps them equal).
# DEPLOY ORDERING: this version rides the legacy bus's payloads too
# (`build_decision_event` stamps it), and an SDK-v1 consumer's `verify_event`
# rejects it — the bus's attempt cap (default 5) then dead-letters those
# deliveries. Upgrade webhook consumers before or together with governance.
CONTRACT_VERSION: int = 2
