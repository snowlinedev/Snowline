# Governance plugin

> **Status: draft.** The functional contract for Snowline's first plugin. It
> describes EXPECTED FUNCTIONALITY, not extraction mechanics — the implementation
> route happens to be a carve from the frozen monolith (`snowlinedev/snowline-v3`),
> but this spec is what the plugin must DO and could be handed to a fresh agent.

## 1. Purpose

Governance is Snowline's **durable, cross-session memory of reasoning**: the
**decision graph** (what was decided, why, and how decisions supersede each
other), a **shadow/speculation graph** (explore rival directions in isolation
from the real graph until promoted), and **specs/artifacts** (governing
documents with versions, maturity, and scope-applicability). It is the flagship
capability the platform showcases.

Governance does **not** own scopes — the **platform** owns the scope namespace
(see §3). Governance *references* scopes and reads the platform's scope tree to
compute applicability.

## 2. Place in the platform

Governance is a plugin: an out-of-process module the platform's gateway composes
and the platform's health poller checks. It:

- **Registers** with the platform via a manifest declaring its `base_url`, its
  MCP surfaces, its health endpoint, and its scope dependency.
- **Maps three MCP surfaces** onto platform named-surfaces (decision `70b415fd`):
  - `main` — the real-write decision + artifact tools and the read tools.
  - `shadow` — the speculation write tools + read-real grounding, **no
    real-write** (the isolation property, decision `8a7f0a11`). Mirrors the
    monolith's `/shadow/mcp`.
  - `remote` — the shared read tools plus one write, `record_decision`;
    reached from outside through the authenticated remote front, mounted at
    `/remote/mcp` (decision `e89078da`; §5).
- **Emits decision events** on the platform's webhook channel (§7).
- **Has a UI** (a later increment): the decision/scope/spec views and a
  *separately-mounted* shadow view (UX isolation mirrors the MCP isolation).

## 3. Dependency on the platform scope namespace

The platform owns scopes — the `Scope` identity + the `parent_id` tree + the
`isolated` flag (decision `61e50214`). Governance:

- Stores a **scope reference** (slug/id) on every decision and artifact-governs
  edge — a soft reference, not a cross-service FK.
- Reads the platform's **scope tree** to compute ancestor-inherited applicability
  (§6.1). This requires a platform-provided **scope read/resolve surface**.

> **Prerequisite / sequencing:** governance's applicability behavior depends on
> the platform scope service existing. That service (platform-owned) should be
> built before — or alongside — this plugin.

## 4. Data model (schema-compatible with the monolith)

Carried over unchanged in shape (a lift, per the develop-in-public carve), minus
`Scope` (which is the platform's):

- **Decision** — `id`, `scope` (ref), `decision` (statement), `rationale`,
  `recorded_at`, `supersedes_id` (self-FK, **non-unique** → a branching
  supersession DAG, not a single chain), plus shadow-graduation provenance
  fields. Decisions FK only to their scope ref and to other decisions.
- **Shadow graph** — `ShadowBranch` (named, scope-anchored speculation lines
  with running narrative notes), `ShadowNode` (speculative decisions + rationale),
  `ShadowNodeCitation` (inward-only: a node may cite another node in its own
  branch, or a real decision — never the reverse), `ShadowConversationEvent`
  (durable, resumable per-branch conversation log).
- **Artifacts** — `Artifact` (a governing doc: `doc_kind` spec/plan/reference,
  `backend` git|inline, `maturity` draft→exploratory→stable, `governs_all`,
  plus the #166 artifact-level supersession pointer — `superseded_by_id` a
  nullable self-FK to the artifact that replaced it, `superseded_at` the
  retirement stamp; NULL = live, and N retired docs may point at the one spec
  that absorbed them),
  `ArtifactVersion` (supersession DAG + content snapshot/locator, plus a
  derived display `title` (#168) — the body's first markdown heading, a pure
  function of the snapshot computed at mint AND re-derived at replication
  apply (never shipped on the wire), surfaced on every version read and the
  compact list rows — plus an
  optional `milestone` — a SOFT release-correlation slug stamped verbatim at
  mint, never resolved, the portfolio's cross-plugin key: PM tags work items
  with the same slug, so a stamped version records which artifact version a
  release shipped as; grammar-validated + canonical-lowercase like a scope slug,
  case-insensitive input per #139.
  **Amended for first-class milestones** (`milestones.md` §6.1): the stamp
  graduates from soft annotation to resolution key — validated against the
  platform milestone registry at mint, and a leaf stamped with a *planned*
  milestone is *pending*, not canonical/competing, until its milestone goes
  active),
  `ArtifactGoverns` (artifact↔scope, multi-scope).
- **Webhook bus** — `WebhookSubscription`, `WebhookDelivery` (§7).

## 5. MCP surfaces

### `main` surface
- **Decisions (write):** `record_decision`, `supersede_decision`.
- **Decisions (read):** `get_decision`, `list_decisions`, `applicable_decisions`
  (ancestor-inherited — §6.1).
- **Artifacts (write):** `register_artifact`, `revise_artifact`
  (both accept an optional `milestone` release slug stamped on the version),
  `resolve_artifact` (leaf resolution), `supersede_artifact` (#166 — retire a
  whole artifact in favor of another: the consolidation verb; the replacement
  must be live, re-pointing an already-retired artifact is the correction
  path, and there is no un-supersede), `retire_artifact` (#174 — retirement
  with a required reason and NO successor, for docs nothing live replaces:
  completed checklists, extracted-package plans, point-in-time audits;
  retirement is the shared state — `superseded_at` — and the pointer/reason
  are its two orthogonal forms), `set_governs`, `set_maturity`,
  `set_code_refs` (#172 — the structured spec↔code anchor map:
  `[{repo?, path, symbol?, note?}]`, a wholesale replace mirroring governs;
  paths are stored, never resolved — the drift sweep validates anchors, and a
  non-resolving path is a drift finding, not a write error).
  **Amended for first-class milestones** (`milestones.md` §6.1): the write
  verbs validate + resolve the milestone ref against the platform registry
  (hard-fail on unknown; canonical address stored); `revise_artifact`'s
  `supersedes` default becomes the current **canonical** version (not the DAG
  leaf, which may be a pending draft), and an unstamped revision superseding a
  pending/dead version is rejected. `get_artifact` gains a `milestone=REF`
  read parameter, and `list_artifact_versions`' filter resolves its ref and
  matches stamps against the target's alias set. (The validated posture rides
  an injectable `MilestoneClient` both surfaces always wire; clientless direct
  service calls keep the pre-registry #141 verbatim posture —
  `milestones.md` §6.1.1 note.)
- **Artifacts (read):** `get_artifact` (the full record — `current_version`
  carries the canonical inline body by default; `include_body=False` for the
  lean header), `get_artifact_version` (one version's body by (artifact,
  version) pair — competing leaves for branch comparison, superseded versions
  for audit/pinned reads), `list_artifacts` (lean headers only; superseded
  artifacts hidden unless `include_superseded=True`, each row carrying its
  `superseded_by_id`), `list_artifact_versions` (versions across all artifacts
  stamped with a given `milestone` slug — the release-correlation read). Every
  version read surfaces its `milestone`; `applicable_artifacts` never returns
  a superseded artifact (its replacement applies instead).
  `governance_corpus_search` (#170) is the real-graph full-text read: ranked
  hits over current artifact versions (derived title + body) and current
  decision leaves, scope-narrowable, on the shared read set (all three surfaces).
  Superseded artifacts/decisions and historical versions never match.
  Each artifact hit names its best-matching `section`, and `meta` filters by
  section metadata (artifact-sections spec §6).
  `artifacts_for_path` (#172) is the reverse code-map read: which live
  artifacts cite a code path in their `code_refs` (exact-or-directory-prefix
  matching in both directions, optional repo narrowing) — one call replacing a
  grep-and-read pass when editing code.
  `get_artifact_outline` and `get_artifact_section` (#371,
  `artifact-sections.md`) read a large body in parts: the outline lists a
  version's sections (heading-path ids, sizes, effective `snowline:`
  metadata) without text; the section read returns chosen sections whole,
  within a char budget, with a `remaining` list to continue. Both default to
  the version `get_artifact` serves, take `version_id` for any other version
  of the same artifact, and filter on section metadata (`meta`, fail closed).
  They are on the shared read set (main, shadow and remote). Every version row
  carries `body_chars` and `section_count` (both null without a snapshot), so
  a lean `get_artifact(include_body=False)` shows when to use them.
- **Scope reads:** delegated to / proxied from the platform scope surface (a
  reader needs the tree to make sense of inheritance).

### `shadow` surface (isolation by construction)
- **Shadow write:** `create_branch`, `list_branches`, `get_branch`,
  `set_narrative_notes`, `add_node`, `add_citation`, `list_citations`,
  `shadow_corpus_search`.
- **Read-real grounding:** the read tools above (`get_decision`,
  `list_decisions`, `applicable_decisions`, artifact reads, scope reads) so a
  speculation agent can ground in the real graph.
- **Absent by construction:** every real-write verb (`record_decision`,
  `supersede_decision`, the artifact writes). This absence IS the isolation
  guarantee — a speculation session physically cannot mutate the real graph.

### `remote` surface (the public door)
Reached from outside through the authenticated remote front
(`ops/remote-front`), mounted at `/remote/mcp` (decision `e89078da`).
- **Reads:** the shared read set above.
- **One write:** `record_decision(scope, decision, rationale?, supersedes?)`,
  size-capped (`decision` ≤ 4,000 chars, `rationale` ≤ 8,000), rationale
  marked as recorded remotely, stamped `source: remote` (see "Source mark"
  below) and in force as soon as it is recorded. There is no confirm step
  (#386, decision `5331f8af`); the owner corrects a wrong decision the normal
  way, by superseding it on `main`.
- **`supersedes`** (#373, decision `5331f8af`: a remote session has the same
  authority as a typed one, and a remote supersede takes effect when
  recorded): the full id of an earlier decision this one replaces. Same
  supersession and replication events as `supersede_decision`. Checked at
  record time, and refused with the reason while storing nothing, when the id
  is not a full decision id (any UUID spelling) (short prefixes are not resolved, as on `main`), no
  decision has it, it is on another scope (supersession is within one scope:
  name the other decision in the rationale instead), the owner rejected it, or
  it is no longer current (a superseder that counts, see below, already
  replaces it; the refusal names the current decision on that line). The checks, the new row, the link
  and their outbox events are one transaction; the prior row is
  locked `FOR UPDATE` before the leaf check, so of two racing remote
  supersedes of one prior exactly one lands and the other is refused as
  already superseded. (`main`'s `supersede_decision` takes no lock and keeps
  allowing a branch.)
- **Result:** the usual write echo plus `replaced` (id, one-line summary,
  recorded date of the replaced decision, or null) and `nearby`: up to 5
  current decisions on the same exact scope that best full-text match the new
  decision (id, summary, recorded date),
  excluding the new decision and what it replaced. `nearby` is read after the
  write commits; if that search fails the write still stands and the result
  carries `nearby_error`.
- **Rejected decisions.** The retired review flow (work item `4a5c16d8`,
  retired by #386) let the owner reject a remote decision. Decisions rejected
  then stay rejected: they are rows in `remote_decision_reviews` with state
  `rejected` (the only state left after the #386 migration), hidden from the
  default reads, served by id with `rejected_remote` + `rejected_note`. No
  tool writes a rejection any more; a paired instance still on the older code
  can still send one (`decision.remote_review_set`), and it is applied.
- **Which superseders count.** A decision counts as replacing its prior
  when the owner has not rejected it, or when it was rejected but a decision
  that counts has itself replaced it (checked all the way along the chain).
  A rejected decision with nothing standing after it replaces nothing. So:
  - rejecting the LAST decision of a chain makes its prior current again,
    and that prior can be superseded anew;
  - rejecting one in the MIDDLE (A <- B <- C, B rejected) changes nothing
    current: A stays replaced (`superseded_by` still names B), C is the only
    current decision, and B reads by id as rejected and superseded by C;
  - if C is then rejected too, neither B nor C counts and A is current again.

  The same rule drives every read (the leaf filter behind `list_decisions`,
  `applicable_decisions` and search; `superseded_by`), the remote
  "still current?" check (whose refusal names the current decision on that
  line), and concurrent-pair settlement (`concurrent_with`,
  `unreconciled_decisions`): a rejected superseder that does not count does
  not settle a flagged pair. With no rejected decisions it is exactly the
  plain leaf rule. Rejected decisions keep their `supersedes` link for audit.
- **Absent by construction:** `supersede_decision`, `mark_decisions_compatible`,
  every artifact write and the shadow writes.

### Source mark (#386, decision `5331f8af`)
Every decision records where it was written from, set once at write time on
every write path (record, supersede, the remote record, graduation, branch
rejection) and replicated with the decision:

- `typed`: an operator session on `main`;
- `remote`: the `remote` surface (always; a Musher header is ignored there);
- `musher`: a write on `main` whose MCP request carried
  `X-Snowline-Musher-Run: <run id>` (1-100 characters of `[A-Za-z0-9._:-]`;
  an invalid value is ignored and the write is `typed`). The gateway passes
  exactly that header through to the plugin; the plugin reads it from the MCP
  request context (`snowline_plugin_sdk.write_source`).

Read shape: `source: {"kind": ..., "run_id": ...}`, or `null` for a decision
written before the mark existed (not recorded; old rows are not backfilled as
typed, except that the #386 migration marks every decision the review flow
knew about as `remote`). It appears on `get_decision`, `list_decisions` rows,
`applicable_decisions` rows, decision hits of `governance_corpus_search`, and
the write results. It is provenance only: no read discounts a decision
because of its source.

`list_decisions` lists across every scope when `scope` is left out, which
then needs `source` and/or `since` (ISO date or time; `recorded_at >=`), and
pages with `limit`/`offset`/`next_offset`: "everything remote or Musher wrote
since T" is `list_decisions(source="remote", since=T)` and the same with
`musher`.

Replication: `decision.recorded` / `decision.superseded` carry `source` as a
widened key (decision `54447516`), read only on presence; a peer on the older
code ignores it, and its own decisions arrive with the source not recorded
(then `remote` if its review event for that decision arrives). Deploy:
Existing rows converge whichever side migrates first, but a record written on an upgraded side while the other side is still on the old version keeps its mark only on the upgraded side: the older side drops the key, and the record is never re-sent. So upgrade both sides together.

## 6. Behaviors (the functional contract)

1. **Ancestor-inherited applicability** (`applicable_decisions`, decision
   `ee999c8d`): from a reader at scope X, applicable decisions = X's own current
   leaves PLUS every ancestor's, walking the platform's `parent_id` tree UPWARD
   and **halting at the first `isolated` scope** and the forest root. Each
   inherited row carries `from_scope`. The same isolation-aware walk governs
   artifact `governs`-matching. `parent_id` edges are authoritative (`4440aca5`).
2. **Supersession / leaves:** a "current" decision is a leaf of the supersession
   DAG (nothing supersedes it); supersession is intra-scope. Two decisions may
   supersede one (a branch); leaves surface without inference.
3. **Artifacts:** `governs` accepts one slug, a list, or `*` (all scopes);
   maturity is a descriptor ladder (not a gate); content resolves via a backend
   adapter — `git` (repo doc, sha-pinnable) or `inline` (content in the
   substrate). `resolve_artifact` collapses competing version leaves.
   **Artifact-level supersession** (#166): `supersede_artifact` retires a whole
   artifact in favor of a live replacement — the N→1 consolidation shape
   (revise/register the surviving spec, then supersede each absorbed doc
   pointing at it). Distinct from version-level resolution: the version DAG is
   untouched. Register-class for replication (LWW on the pointer, the
   `artifact.superseded` event).
4. **Shadow isolation + graduation:** speculation is invisible to the real graph
   until explicitly graduated; graduation translates a shadow node into the real
   primitives it implies (`record_decision` + `set_governs`), agent-curated,
   human-ratified. Archive may carry a rejection-decision facet.

## 7. Events — the webhook channel

Governance emits `decision.recorded` / `decision.superseded` on a signed webhook
bus (HMAC-SHA256 over the raw body; `contract_version` in the payload; a
transactional outbox + async delivery with per-subscription monotonic `seq`).
Event-type registry + `CONTRACT_VERSION` are the published contract (the
`snowline-plugin-sdk` consumes them). Subscribers are other plugins/services.

> **Amended for replication** (`replication-continuity.md` §3.2, #77): the
> per-subscription delivery-time `seq` above (decision `97907576`, #630) is the
> fire-and-forget webhook shape only. Replication streams use the SDK's
> `snowline_plugin_sdk.replication` modules — `seq` allocated at EMIT time in
> the domain write's transaction, streams keyed `(source_id, epoch)`,
> `peer_seen` causal context, contract version 2 — which governance adopts in
> replication-continuity §9 item 3 (#79). Signatures stay delivery-time over
> the exact bytes POSTed in both classes.

## 8. Out of scope (these are other plugins / the platform)

- The PM layer — work items, initiatives, phases, roadmap, `whats_next`,
  briefing, triage, recurring work, task sinks.
- GitHub / Todoist integration and reconcile.
- The drift / triage **carriers** (separate carrier plugins).
- **Scopes** — owned by the platform, not governance.

## 9. Implementation note (carve, not redesign)

Built by carving the already-clean governance modules from the frozen monolith
as read-only reference — `decisions`, `shadow`, `branching`, `replication`
(EMIT), `replication_ingest`, the substrate-core models (`models_core` minus
`Scope`), the artifact layer, and the `snowline-plugin-sdk` — and writing the
de-PM'd versions of the entangled bits fresh (the MCP surfaces split main/shadow
per the monolith's pattern; an inline-capable `artifacts` without the
`scope_config`/git-PM edges; scopes referenced from the platform, not owned).
Schema stays compatible with the monolith so existing decisions/scopes can be
migrated into the running instance later.

## 10. Acceptance criteria

- Registers with the platform and exposes `main` + `shadow` surfaces; the gateway
  composes them; `record_decision` is provably **absent** from `shadow`.
- `applicable_decisions` returns own + ancestor-inherited decisions, halting at
  `isolated`, tagged with `from_scope`, reading the platform scope tree —
  verified against production-faithful data.
- Decision supersession, artifact governs/maturity/resolve, and shadow
  create/add/cite/graduate all work, with tests.
- Emits signed, versioned `decision.*` events a subscriber can verify with the
  SDK.
- Imports no PM code (import-pure); runs against a substrate-only DB.
