# Milestones

> **Status: draft.** The platform-owned milestone registry — identity, lifecycle,
> resolution, merge — plus the contracts governance and PM consume from it. Read
> `architecture.md` and `scope-namespace.md` first; the governance consumer
> contract here amends `governance-plugin.md` §4/§5.

## 1. Purpose

A **milestone** is a **release**: a verifiable, integrated delivery grouping
named for what ships — *v1 launch*, *turtletracks v1.5* (decision `0fda34e5`).
Today it exists only as a free-text tag on PM
work items and a **soft** release slug stamped on governance artifact versions
(#141/#143). Three pressures push it to a first-class platform primitive:

1. **Identity drift.** Two sessions minted the same real milestone twice —
   `v1-launch` (37 items) and `turtlesedge/turtletracks/v1-launch` (104 items) —
   because the owner spoke shorthand and the tag surface stored it literally.
   Every roll-up read of that milestone is now silently split.
2. **Spec validity across releases.** A spec revision targeted at a *future*
   milestone must be draftable while the previous version stays the canonical
   spec for the *active* milestone. The version DAG can hold both; nothing today
   can say which leaf is valid *when*.
3. **Multi-release delivery planning** (the TurtleTracks internationalization
   pressure test): milestones need lifecycle, dependencies, cross-scope
   aggregation, and explicit — never automatic — achievement.

The **platform owns the registry** for the same reason it owns scopes: it is a
shared identity primitive several plugins must resolve identically (PM tags,
governance version stamps, marketing follow-through). Plugins reference
milestones by address and read the registry; they never own it.

**Boundaries (the fence, held deliberately):** *initiative* = durable outcome
stream (PM); *phase* = ordered workstream within an initiative (PM);
*milestone* = a **release** — a scheduled delivery grouping named for the
release, potentially spanning phases, initiatives, scopes, and non-code work
(decision `0fda34e5`). A capability, feature or gate is never a milestone: it
is an initiative or one of its phases.

## 2. The Milestone model

- `anchor_scope_id` — FK to the platform `Scope`; the anchor's slug must be
  **1 or 2 segments** (org- or repo-level; the check is by segment count, which
  the address grammar below depends on — expected kinds `org` | `project`).
  No portfolio/global level. The anchor is the **namespace and resolution
  home, not a membership fence** — work from any scope may contribute (open
  membership; membership itself lives in PM, §6.2).
- `name` — **slash-free** slug; canonical lowercase, case-insensitive input
  (the #134/#139 convention, composing with scope-slug folding in addresses);
  unique within its anchor scope, **including merge tombstones** (§7).
  **Reserved names** (amendment, PR #149 review): `transitions`, `aliases`,
  `dependencies`, `activate`, `deactivate`, `achieve`, `cancel`, `line` can
  never be milestone names (`deactivate` added with the verb, decision
  `68f4ed4b`; `line` with the release-line route, whose migration fails
  loudly if a row is already so named) —
  they collide with the HTTP surface's address-suffix route grammar, and a
  milestone so named would make requests to its own address misroute to the
  suffix handler with a shorter address. (The fixed single-segment paths —
  `resolve`, `resolve-batch`, `merge` — cannot collide: an address is always
  ≥2 segments.)
- **Address grammar — self-describing by segment count** (possible only because
  names are slash-free): `v1-launch` = bare name, resolved via context (§3);
  `turtlesedge/v1-launch` = org-anchored; `turtlesedge/turtletracks/v1-launch`
  = repo-anchored. No parse ambiguity anywhere.
- `title` — optional human-friendly **display title** (snowlinedev/Snowline#156),
  e.g. "Spanish GA" beside `turtlesedge/turtletracks/qa-spanish-general-availability-20260724`.
  Editable (`create` / `update`, HTTP + MCP), nullable, at most 120 characters,
  trimmed, and empty or whitespace-only folds to null (an explicit null or `""`
  clears it). It is **never identity**: the address stays the stable reference
  every consumer stores and resolves. Rows (`GET`, list, resolve) carry `title`
  plus a convenience `display_name` (= `title` when set, else the slug `name`)
  that UIs render, with the address as secondary text. Descriptive-register
  state for replication (§9); merge clears the tombstone's title and an untitled
  `into` inherits `from`'s (§7).
- `outcome` — the outcome statement / exit-criteria prose. Machine-checkable
  and human criteria are **not** modeled here — they are PM work items (§6.2).
- `status` — `planned` | `active` | `achieved` | `cancelled`, with
  `activated_at` / `achieved_at` / `cancelled_at` and optional `target_date`.
  **Transitions are explicit verbs; nothing is automatic** — all tagged items
  going terminal does not achieve a milestone, and achieving one cancels no
  work. **Concurrent active milestones on one anchor are legal and intended**
  (the i18n scenario runs several release lines at once; parallel iOS and
  Android release lines).
- **`active` = the scope's current release** (decision `68f4ed4b`). There is
  no separate current-milestone field: a release milestone is **activated when
  work on it STARTS**, not as a closing step at ship time, and `achieve` is the
  ship step. PM's `whats_next` / `briefing` focus on a scope's active
  milestones (§6.2). Activation is also the governance promotion (§6.1.6) —
  versions stamped with the milestone become canonical — and that coupling is
  accepted. `deactivate` (active→planned) undoes a mistaken activation.
- **Transition log** — an append-only record per transition: from/to status,
  authored-at timestamp (the replication LWW clock, §9), and optional
  free-text `reason`. This is where the lifecycle verbs' `reason` lands.
- `depends_on` — milestone→milestone edges (a cycle-guarded DAG): *spanish-beta
  depends on localization-foundation*. **Cross-anchor edges are allowed** (the
  anchor is not a fence); the cycle guard runs over the global edge set. Gates
  are for **readiness reads only** — they never block lifecycle verbs (§4).
- `merged_into_id` — self-FK alias tombstone (§7).
- `line_rank` — nullable fractional rank placing the milestone in its
  anchor's **release line** (ship order: which release comes next). The line
  is the anchor's live ranked milestones, exact anchor only, ordered by
  `(line_rank, address)`. Independent of `depends_on` and of status. Stored as
  unbounded `NUMERIC`, carried as a string on the wire. The model lives in
  `snowline-pm/docs/specs/release-line.md` §2.
- `created_at` / `updated_at`.

## 3. Resolution (the drift killer)

Shorthand is a **legitimate input format** — humans speak it in conversation
and agents relay it — so the tools resolve it; **storage is always canonical**.

- `resolve(ref, context_scope=None)`: a 2- or 3-segment address resolves
  directly. A **bare name** requires a context and walks it most-specific-first:
  the context scope is first normalized to its nearest ancestor-or-self
  **repo-level** scope (an initiative context walks up to its repo; an org
  context skips the repo step), then the walk tries that repo anchor, then its
  org anchor; first hit wins (repo shadows org, predictably).
- **Bare names never resolve outside the walk.** A walk miss hard-fails; other
  anchors' same-named milestones appear as *suggestions only*, never as an
  automatic resolution. A bare name with **no context always hard-fails**,
  listing candidates — even a unique one. (Uniform strictness: providing
  context must never make resolution stricter than omitting it.)
- **Unknown never mints.** An unresolvable ref **hard-fails** listing near-miss
  candidates (`unknown milestone 'v1-lanch' — did you mean
  turtlesedge/turtletracks/v1-launch (active)?`). There is no auto-vivify at
  any surface (mirrors the scope `resolve` posture).
- A ref resolving to a merge tombstone follows the alias to its **terminal
  target** (tombstones store the terminal target directly, so chains stay
  depth-1 — §7) and returns it, noting the traversed alias. Stamping or
  tagging *via* a tombstoned address therefore stores the target's canonical
  address — a merged-away name can never accrue new references.

## 4. Operations (the milestone service)

- `resolve(ref, context=None)` — as §3. `get(address)` — the row; on a
  tombstone address, returns the tombstone itself with its target noted (the
  audit read; `resolve` is the one that follows the alias).
- `list(anchor=None, status=None)` — subtree-filters by anchor; **excludes
  tombstones by default** (`include_merged=` opts in). `in_line=True` (needs
  `anchor`) returns the anchor's release line instead: exact anchor, ranked
  live rows, line order.
- `create(anchor, name, outcome, target_date=None)` — the only mint path;
  enforces slash-free name, 1-or-2-segment anchor, and uniqueness **against
  live rows and tombstones alike** (a tombstoned name is reserved forever; the
  error names the alias target).
- `activate` / `deactivate` / `achieve` / `cancel` — explicit lifecycle verbs
  (`reason` recorded on the transition log; optional except on `deactivate`,
  where it is required). Legal moves: planned→active→achieved;
  planned|active→cancelled; active→planned (`deactivate`, decision `68f4ed4b`
  — the undo of a mistaken activation; only an *active* milestone deactivates).
  `deactivate` **clears `activated_at`** — a planned-again row reads as
  never-activated (the log keeps the history), so `activated_at` stays an
  honest was-active witness for the cancel-from-active warning and PM's
  current-release ordering; it replicates as an ordinary full-row
  `milestone.transitioned` (§9). Governance needs no write for the stamped
  versions: they bucket `pending` again on the next read (§6.1.2). It is not a
  full rewind — an unstamped child revised onto a stamped version while the
  milestone was active stays an eligible leaf, and `resolve_artifact`
  supersessions made in that window stand — so deactivate early, and check the
  affected artifacts. A peer older than `deactivate` flags active→planned as
  unreconciled; the flag is dropped once that peer upgrades, so upgrade every
  peer before relying on the verb. `achieve` on a *planned*
  milestone is **rejected** ("activate first" — never auto-activates). No
  transition is ever implied by member-item state. **Dependencies never gate
  transitions**: activating or achieving with unachieved (or cancelled)
  dependencies succeeds, but the response carries a warning listing them.
  Cancelling an **active** milestone is a deliberate retraction — the response
  warns that governance versions stamped with it will demote (§6.1.6).
- `add_dependency` / `remove_dependency` — cycle-guarded (globally, §2) DAG
  edges. A dependency on a **cancelled** milestone is *not* silently ignored:
  readiness reads surface it as `blocked_by_cancelled` until explicitly
  removed — silent ignoring would hide real plan breakage.
- `merge(from_address, into_address)` — §7.
- `update` — outcome / target_date / display fields; never identity.
- `place_in_line(address, after=None, before=None)` /
  `remove_from_line(address)` — release-line placement (release-line.md §3).
  At most one neighbour; neither appends at the end; re-placing moves. The
  neighbour must resolve (alias-following) to the same anchor and already be
  in the line; tombstones are rejected. Any status may be ranked, placement
  **never transitions**, and achieved/cancelled members keep their rank. Both
  return the row plus `line: [address…]`.

## 5. Surfaces

- **HTTP read/resolve API** behind the trust gate (for out-of-process plugins,
  exactly like the scope surface):
  - `GET /milestones`, `GET /milestones/{address}`,
    `GET /milestones/{address}/dependencies`.
  - `GET /milestones/resolve?ref=&context=` — single-ref resolution.
  - `POST /milestones/resolve-batch` — body of refs → `{ref: {address, status,
    resolved_via_alias}}` in one round-trip. This is the read governance's
    canonicality computation uses (§6.1) — per-stamp fan-out would be N
    round-trips per artifact read.
  - `GET /milestones/{address}/aliases` — the transitive closure of tombstones
    resolving to this milestone. Milestone-keyed consumer reads match stored
    stamps/tags against **the target's full alias set**, or §7's "reads via
    either address agree" is mechanically impossible.
  - Release line: `POST /milestones/{address}/line` body `{after?|before?}`,
    `DELETE /milestones/{address}/line`, and
    `GET /milestones?anchor=<slug>&in_line=true` (exact anchor, line order).
    MCP: `place_in_line`, `remove_from_line`, `list_milestones(in_line=)`.
- **Display title** (#156): `POST /milestones` and `PATCH /milestones/{address}`
  accept `title`; MCP `create_milestone(title=)` / `update_milestone(title=)`
  (`""` clears). Every row read carries `title` + `display_name` (§2). The
  shell's plugin page header already renders a payload's `page_title` /
  `page_subtitle`, so a consumer page shows `display_name` as the title and
  the address as the subtitle.
- **MCP tools on the platform `main` surface**: `create_milestone`,
  `resolve_milestone`, `list_milestones` (registry rows — distinct from PM's
  work roll-up read of the same name; prefixes disambiguate),
  `activate_milestone`, `deactivate_milestone`, `achieve_milestone`,
  `cancel_milestone`,
  `get_milestone`, `milestone_transitions`, `merge_milestone`, dependency verbs.
  These reach `main` by the platform **registering itself as an upstream**
  (decision `0503fff0`; `gateway.md` §2): thin FastMCP wrappers over this
  service, mounted at `/platform/mcp` and composed onto `main` through the
  ordinary gateway path, surfacing namespaced `platform__<tool>`. *(First cut
  landed the service + read API + create/resolve/lifecycle; the platform MCP
  surface — create/resolve/list/lifecycle/get/transitions — followed via
  self-registration. Merge, dependency verbs, and `update_milestone` still
  follow.)*
- **Events — two classes, one real today.** The REPLICATION-class stream is
  real: every milestone write emits `milestone.created` / `milestone.updated`
  / `milestone.transitioned` / `milestone.merged` into the platform's
  pairing-scoped peer stream (§9; drift-guarded `EVENT_TYPES` in both the
  platform and the SDK since PR #152), with per-row LWW registers (§9, PR #270)
  and the `line_rank` absent-key rule (release-line.md §2.3). That stream is
  peer replication, not a subscribable channel: origin suppression makes its
  events unusable as notifications. The WEBHOOK-class bus — a platform-owned
  component in the shape of governance-plugin.md §7 (HMAC, contract version,
  outbox) that consumers could subscribe to — is still **deferred**; until it
  exists, consumers poll the read API and the transition log (`GET
  /milestones/{address}/transitions`), which PM's lifecycle-event design
  (pm#64) should treat as the source it will eventually subscribe to.

## 6. Consumer contracts

### 6.1 Governance — spec validity across milestones

Amends `governance-plugin.md` §4/§5. The `ArtifactVersion.milestone` stamp
graduates from soft annotation to **resolution key**. The load-bearing change:
**canonicality stops being bare DAG-leaf-ness and becomes a function of
milestone state** — so every write default that assumed leaf = canonical is
restated here.

1. **Validated at mint.** `register_artifact` / `revise_artifact` resolve the
   milestone ref against the platform and store the canonical address; unknown
   refs hard-fail. *(Implementation note, PR #150: the validated posture rides
   an injectable `MilestoneClient` that every wired surface always supplies; a
   clientless DIRECT service call degrades to the pre-registry #141
   grammar-verbatim posture so the service stays standalone-callable — no
   production surface takes that path, and an explicit per-milestone read
   without a client fails loudly rather than degrading.)* Bare-name context = the artifact's governing scope,
   normalized per §3 — an artifact with **list or `*` governs has no bare-name
   context**: bare refs are rejected at mint (full address required).
   Stamping a version with an **achieved or cancelled** milestone is rejected
   absent an explicit override flag — a post-hoc stamp rewrites what
   `list_artifact_versions(milestone=…)` reports a release shipped as.
   This supersedes the "stamped verbatim, never resolved" posture of #141.
2. **State buckets.** Versions bucket by their stamp's milestone status, read
   from the platform (batch endpoint, §5):
   - **eligible** — stamp absent, or milestone `active` / `achieved`;
   - **pending** — milestone `planned`;
   - **dead** — milestone `cancelled`;
   - **legacy** — stamp doesn't resolve (pre-registry verbatim stamps, §7):
     treated as *absent* for canonicality (annotation-only), flagged on
     version reads for agent-driven backfill.
   A milestone-status read failure is a **hard error on the governance read**
   — never treat an unreadable stamp as absent; a transient platform outage
   must not flip canonicality (co-located loopback reads, same rationale as
   replication-continuity §6.1).
3. **Canonical = the leaf of the eligible subgraph.** Take the version DAG
   induced on *eligible* versions only — where "induced" is **transitive
   contraction, not strict induction** (amendment, PR #150): supersession
   edges pass *through* non-eligible intermediates, so a pending or dead
   version sitting between two eligible ones transmits the line rather than
   forking it (strict induction would make an eligible ancestor spuriously
   compete with its own eligible descendant). The canonical version is that
   subgraph's leaf. Pending/dead versions do not supersede for canonicality
   purposes — drafting the v2 spec no longer dethrones the v1 spec. If the eligible
   subgraph has **multiple leaves** (e.g. an active-stamped fix to v1 and a
   just-activated v2 both fork from v1), that is a **genuine competition**:
   the default read returns the newest leaf by version creation **plus an
   explicit `competing_leaves` warning** — never a silent tie-break — and
   `resolve_artifact` collapses it (agent judgment merges the lines). Note
   this competition can *appear at activation time with no governance write*,
   which is exactly why it must be surfaced on read rather than checked on
   write. Two parallel pending forks of one parent are legal at mint (v2 and
   v3 drafts) — they surface as competition when their milestones activate,
   because neither contains the other's changes.
4. **Write defaults follow canonicality, not leaf-ness.** `revise_artifact`'s
   `supersedes` **defaults to the current canonical version** — *not* the DAG
   leaf, which may be a pending draft. (Old default: a typo fix to the active
   spec would land as an unstamped child of the pending leaf and instantly
   leak unreleased content into canonical.) Superseding a pending version is
   legal but must be **explicit**, and a revision whose supersedes-target is
   pending or dead **must carry an explicit stamp** (inherit-or-state; an
   unstamped child of a non-eligible version is rejected) — otherwise the
   child would be eligible-absent and instantly canonical.
5. **Per-milestone reads.** `get_artifact(..., milestone=REF)` returns the
   version valid *for* that milestone: the leaf of the subgraph induced on
   versions stamped with it (alias-set matching, §5) — multiple stampings
   along one line are the normal iterate-toward-a-release shape, and the leaf
   wins; competing stamped leaves are surfaced as in item 3. No stamped
   version → the canonical version. The default read is unchanged (canonical).
6. **Promotion and demotion are implicit.** planned→active moves a pending
   version to eligible **by resolution** — no governance write, no
   cross-plugin choreography; the platform transition *is* the promotion.
   Symmetrically, the bucket formula is **authoritative for cancellation**:
   cancelling a *planned* milestone strands only never-canonical drafts (dead
   branches — auditable; recover by an explicitly-stamped revision
   superseding the dead leaf, per item 4), but cancelling an **active**
   milestone *demotes* its stamped versions and canonicality reverts to the
   prior eligible leaf. That demotion is deliberate retraction semantics; the
   registry's `cancel` verb warns (§4), and version reads flag the dead line.
   `resolve_artifact` keeps its role for genuine competing leaves *within*
   the eligible bucket.

### 6.2 PM — validated tagging (private plugin; adoption tracked in snowline-pm)

- `set_milestone` / item-create **validate + resolve** via the platform, using
  the item's primary scope as bare-name context (normalized per §3; org-level
  items walk org-only); store canonical. The original drift becomes
  inexpressible.
- `milestone_status` / `whats_next(milestone=)` resolve refs identically,
  match stored tags against the resolved target's **alias set** (§5), and
  surface the canonical matched address (closes the misread reported in
  feedback `489a30ff`). Items tagged before a merge keep their stored address;
  alias-set matching keeps every read whole with no retag.
- An item keeps **one** target milestone; a `required` | `optional` membership
  attribute (default required) is PM-side. Later milestones depend on earlier
  ones rather than re-counting foundation items.
- **Manual exit criteria are human-owned work items** (`set_human_owned`)
  tagged required to the milestone — no parallel checklist system;
  `milestone_status` stays one computation.
- Readiness reporting (required-remaining, blockers incl. `blocked_by_cancelled`
  dependencies, scope churn — never a lone percentage) and roll-forward audit
  history (original milestone, new milestone, reason, actor) are PM-side over
  the registry.
- pm#68's release verb folds in: "release" = `achieve` on the registry plus
  PM's lifecycle event (pm#64; polling until the platform bus exists, §5).
  #68's "slug owned by nobody" posture is **superseded** by this registry —
  the drift evidence is what changed the call.
- **Phase milestone targets** (amendment, 2026-07-24 design session — feedback
  `481e7f5c`/`e4cc0a6d`, hardened by adversarial review): an initiative PHASE
  (or the initiative itself) may declare a `targets_milestone` address. The tie
  is **annotation + default, never authority** — the fence against milestones
  becoming a second priority system:
  - **Declaration**: the target ref is validated + resolved through the
    registry; bare-name context = the **owning initiative's scope**, normalized
    per §3 (no resolvable context → full address required, the §6.1.1
    list-governs posture). The stored value is the canonical address, but it is
    **re-resolved (alias-following `resolve`, never the tombstone-frozen `get`)
    at every use** — placement, backfill, roll-up — so a target whose milestone
    is later merged keeps working and a merged-away name never accrues new
    references (§3). Changing a target never re-stamps placed items; clearing
    a target is legal, side-effect-free (stamps persist — one-time defaults),
    and needs no override even on a terminal milestone.
  - **Default-stamping fills absence only, visibly, and respects explicit
    clears.** Placing an item under an *effective target* — the phase's, else
    the initiative's (most specific wins); the initiative-level target applies
    to any placement into the initiative, phased or not — stamps the target's
    **terminal canonical address** as the item's milestone tag **iff the item
    has none AND its history does not end in an explicit clear**
    (`set_milestone(None)` is a recorded decision; a bulk default must never
    reverse it). An existing tag is NEVER overwritten. The stamp arrives with
    the default membership attribute (`required`) and **writes a roll-forward
    history entry with distinct provenance** (`phase-default via <phase>`,
    actor = the placing caller) so audits can tell default-origin tags from
    chosen ones. The placement/backfill **response reports what was stamped**
    (count + milestone) — a readiness-needle move must be visible the moment
    it happens — and equally reports a default NOT applied and why (terminal
    target, explicit clear). A registry read failure **hard-fails the
    placement** (§6.1.2's rationale: the default is one-shot, so a silently
    dropped stamp is a durable wrong state, not a transient glitch).
  - **The item's tag stays the single membership fact.** Phase membership is
    never *derived* milestone membership; removing an item from the phase does
    not clear its tag. The backfill verb operates **per-initiative** with the
    same shadowing (covering phaseless items), skipping explicit-clears, and
    never stamps from a terminal target.
  - **Divergence is legal and visible.** Target-vs-tag comparison is over the
    **alias set** (§5), so a merge never false-positives a mismatch.
    `milestone_status` and the initiative view surface three per-phase counts:
    on-target, **off-target** (tagged differently — deliberate roll-forward vs
    drift, owner/agent triage), and **untagged-in-targeting-phase** (backfill
    candidates — items placed before the target existed are otherwise
    invisible non-members).
  - **Roll-up both directions**: `milestone_status` groups remaining/required
    work by initiative + phase; the initiative view shows which milestones its
    phases feed.
  - **Terminal targets**: declaring a target on an `achieved`/`cancelled`
    milestone is rejected absent an explicit override, and an override-declared
    terminal target is **annotation-only** (documents which milestone a
    historical phase fed; never stamps — unlike §6.1.1's override, which
    genuinely stamps). A target whose milestone LATER goes terminal stops
    default-stamping (a terminal milestone accrues no new default members),
    with the inert default reported in the placement/backfill response and
    surfaced on the initiative view.
  - **Edge rules**: an item reachable by several targeting phases
    (cross-initiative membership) takes whichever placement fills its absent
    tag first — order-dependent but harmless: only absence fills, every stamp
    is recorded with provenance, and the losing phase's off-target flag
    surfaces the disagreement either way.

## 7. Merge + migration (pre-registry drift)

- `merge(from, into)` marks `from` as an **alias tombstone**: resolving it
  returns `into`, forever. Mechanics:
  - `into` must not itself be a tombstone — it is resolved to its **terminal
    target** first and that target is stored, so alias chains stay depth-1;
    a merge whose terminal target equals `from` is rejected (cycle guard,
    same posture as `depends_on`). **Symmetrically** (amendment, PR #149):
    tombstones that already alias `from` are re-pointed onto the terminal
    target too — depth-1 must hold in BOTH merge orderings (`merge(a,b)` then
    `merge(b,c)` leaves `a` pointing at `c`, not at the tombstoned `b`), or
    single-hop resolution returns a tombstone. A `from` that is already a
    tombstone is rejected.
  - **Cross-anchor merges are allowed** (org-anchored into repo-anchored and
    vice versa — the known drift case *is* cross-anchor); the tombstone stays
    at its original anchor, occupying its name there forever (§4 `create`).
  - **State compatibility is required**: `merge` is legal iff
    `from.status == into.status` **or** `from.status == planned`. This is
    what keeps merge from silently rewriting governance history — merging a
    *cancelled* milestone into a live one would resurrect dead spec versions
    through the alias, and merging an *achieved* one into a planned one would
    retroactively demote shipped stamps to pending. Those cases are rejected;
    re-stamp explicitly if that's truly intended.
  - `from`'s `depends_on` edges (both directions) are re-pointed to `into`,
    deduplicated, and the cycle guard re-runs — the merge **fails** if the
    union would cycle.
  - **Release line** (release-line.md §2.2): the tombstone's `line_rank` is
    cleared. `into` inherits `from`'s rank when `into` had none and shares the
    anchor (the merged release keeps its place); otherwise `into` keeps its
    own. An inheriting merge also emits `milestone.updated` for `into`.
  - **Display title** (#156): the tombstone's `title` is cleared; `into`
    keeps its own, inheriting `from`'s only when it had none (no anchor
    condition — a title is not positional). Inheriting also emits
    `milestone.updated` for `into`.
  - The platform **never bulk-retags plugin data** (it cannot write plugin
    stores — the LLM is the integration runtime); consumers' stored addresses
    stay put and reads agree via alias-set matching (§5). The merge response
    reminds the caller to review affected rows agent-side
    (`list_artifact_versions(milestone=from)`, `milestone_status(from)`) —
    the platform cannot count them itself.
- Known first customer: the `v1-launch` split above. Its reconciliation is
  **owner-manual by explicit decision** — the alias makes both addresses read
  as one milestone without touching a single item.
- Bootstrap: the registry is seeded by **explicit creates** from observed tags,
  not auto-imported — same no-vivify posture as everywhere else. Pre-registry
  stamps/tags that never get a registry row remain **legacy** (annotation-only,
  §6.1.2) until backfilled.

## 8. Out of scope

- Membership storage, required/optional, readiness computation, roll-forward
  history — PM's, over the registry.
- Artifact content/version mechanics beyond §6.1's resolution change.
- Deploy tracking — a milestone is the release (decision `0fda34e5`); the
  deployed artifact (builds, stores, channels) is not modeled here.
- **The platform event bus** — a separate component spec (§5 Events); until it
  exists there are no `milestone.*` emissions of any class except replication.
- Auto-achievement, progress percentages, and any scheduling authority:
  milestones must not become a second priority system — an explicit
  milestone *focus* filter on `whats_next` is PM-side and visibly stateful.

## 9. Implementation note

A new platform-owned table + service beside scopes (Postgres + Alembic). The
governance change is a resolution-layer change plus stamp validation — the
schema already carries `milestone` (#143). The HTTP surface mirrors the scope
read/resolve API. PM adoption is its own work items on
`snowlinedev/snowline-pm` (this spec is the contract they build against).

**Replication** (per `replication-continuity.md`; milestones are *not* the
easy adopter scopes are — a lifecycle state machine plus a mutable DAG needs
the §6 rules stated, not implied):

- **Cross-instance identity is the canonical address** `(anchor slug, name)` —
  UUIDs are instance-local, apply is address-keyed, and `anchor_scope_id` is
  re-resolved from the anchor slug at apply (the scope-slug identity rule of
  replication §7.1 carries over).
- **Event vocabulary**: `milestone.created` / `milestone.updated` /
  `milestone.transitioned` / `milestone.dependency_changed` /
  `milestone.merged`, each carrying **full row state** plus an **authored-at
  stamp** — the LWW clock (per register for the row events — see "Two LWW
  registers" below) (replication §6: pure two-event resolution, LWW by
  authored-at, `source_id` tiebreak). `update` and dependency edits replicate
  too — a verb with no event silently never replicates.
- **`line_rank`** (release-line.md §2.3) rides the full-row payload of every
  row event as a string or null. Placement (and a rare rebalance, one event
  per renumbered row) emits `milestone.updated`; ordinary per-row LWW
  resolves it. **Old-peer safety:** on apply, a payload **without** the
  `line_rank` key preserves the local value, and only an explicit `null`
  clears it, so an edit from a peer that predates the field cannot wipe the
  line (`_write_descriptive`).
- **`title`** (#156) rides the same full-row payloads under the **same
  absent-key rule**: a payload without the `title` key (a pre-#156 peer)
  preserves the local title; only an explicit `null` clears it. Apply writes
  a tombstone's title as null.
- **Two LWW registers per row** (snowlinedev/Snowline#247). A row is not one
  last-writer-wins value but two, each with its own clock, so a concurrent
  `update` can never silently revert a transition (the bug: instance A
  deactivates at t1, unsynced instance B edits `outcome` at t2 > t1, and B's
  full row — still `active` — won on A by whole-row LWW, with no transition
  logged and no flag raised):
  - **Lifecycle register** — `status`, `activated_at`, `achieved_at`,
    `cancelled_at`; clock `lifecycle_authored_at` / `lifecycle_source_id`.
    Stamped only by `create` and the lifecycle verbs. On apply it moves
    **only** on `milestone.created` and `milestone.transitioned`, ordered by
    the payload's `lifecycle_authored_at` (falling back to `authored_at`,
    which on a transition is the same instant), `source_id` tiebreak.
  - **Descriptive register** — `title`, `outcome`, `target_date`,
    `line_rank`; clock
    `lww_authored_at` / `lww_source_id`. Stamped by `create`, `update`, and
    release-line placement. On apply it moves **only** on `milestone.created`
    and `milestone.updated`, ordered by `descriptive_authored_at` (falling
    back to `authored_at`). The `line_rank` and `title` absent-key rules
    above are unchanged.
  - The merge pointer (`merged_into`) is owned by `milestone.merged` apply and
    LWW-compares against the descriptive clock, as before.
  - A **`created`** seeds both registers; an event that **inserts** a row this
    instance has not seen (any of the three) seeds both from its full row.
  - Every full-row payload carries `descriptive_authored_at` and
    `lifecycle_authored_at` beside `authored_at`, whose meaning is unchanged
    (the descriptive clock on created/updated, the transition instant on
    transitioned).
  - **Old-peer behaviour.** `milestone.updated` still carries the full row
    (status and stamps included) so a peer older than #247 — whose apply
    requires those keys — keeps working; a current receiver **ignores** the
    lifecycle keys on `updated`. Because lifecycle has only ever changed via
    transition verbs, an `updated` from *any* peer, old or new, can no longer
    revert status here. An older peer *receiving* still applies whole-row LWW
    and keeps the old bug until it upgrades. A benign race (B's `updated`
    carries a status that A has since transitioned away from) is not a
    contradiction and raises **no** unreconciled flag; only an illegal
    converged transition history does.
- **Concurrent transitions** (e.g. `activate` on the hub, `cancel` on the
  spoke, during a partition): the row converges by LWW per replication §6,
  the loser's transition stays in the transition log, and a pair that is
  **illegal under §4's legality table** (the converged history implies e.g.
  cancelled→active) is flagged as **first-class unreconciled state** for
  agent triage — apply never silently invents a legal history, and never
  parks on mere LWW loss. Status disagreement between instances also means
  §6.1 canonicality disagrees until convergence — one more reason apply must
  converge rather than park.
  **Triage surface (#248).** The flags are readable and closable:
  `GET /milestones/conflicts[?anchor=&include_resolved=true]` →
  `{conflicts, count}` (MCP `platform__list_milestone_conflicts`), and
  `POST /milestones/conflicts/{id}/resolve` `{disposition, reason}` (MCP
  `platform__resolve_milestone_conflict(id, disposition, reason, actor?)`),
  `reason` REQUIRED. Dispositions: `keep_row` (accept the applied row, close the
  flag), `replay_transition` (re-apply the log's last transition's target status
  as a NEW transition authored now, through the normal verb path — fresh
  lifecycle stamp, replicated like any transition — then close the flag; 409 and
  the flag stays open if the row already has that status or the move is illegal
  from it), `dismiss` (close, no row change). The disposition
  (`resolved_at`, `disposition`, `resolution_reason`, `actor`) is recorded on the
  flag row; resolved flags drop out of the default read and keep deduping
  re-detection of the same move. Closed flags are **local triage state and do not
  replicate** (like the open flags). `/health` carries `milestones: {conflicts: N}`
  without changing `status` — a conflict is a triage task, not a service fault —
  and the dashboard Plugins page shows an amber attention row only when N > 0.
  On startup, after migrations, the platform deletes stored flags the current
  legality table accepts (written by pre-`deactivate` peers); idempotent, logged.
- **DAG races**: `add_dependency(A→B)` and `add_dependency(B→A)` (or
  `merge(a,b)` / `merge(b,a)`) can each pass their local cycle guard and
  cycle only in the union — the second-applied edge is **rejected and
  parked** (replication §8.1 posture) as unreconciled state, keeping §3's
  alias traversal and the dependency walk loop-free by construction.

## 10. Acceptance criteria

Adapted from the internationalization pressure test:

- Create `localization-foundation`, `spanish-beta`, `spanish-ga`, `rtl-ready`
  anchored at `turtlesedge/turtletracks`; beta depends on foundation, GA on
  beta, RTL on foundation; a cycle is rejected.
- `resolve("spanish-beta", context=turtlesedge/turtletracks)` returns the
  canonical address; a typo'd ref hard-fails with a near-miss suggestion and
  **nothing is minted**; a bare name with no context hard-fails even with a
  unique candidate (suggested, not resolved); with both `org/x` and
  `org/repo/x` registered, a bare `x` in repo context resolves to the repo
  anchor; an initiative-scoped context resolves via its repo.
- A mixed-case ref (`TurtlesEdge/turtletracks/V1-Launch`) resolves to the
  canonical lowercase address; `create` differing only by case from an
  existing name (or tombstone) fails as a duplicate.
- Governance: revising a spec with a planned-milestone stamp leaves the old
  version canonical and the new one pending; a subsequent `revise_artifact`
  with no `supersedes` targets the **canonical** version, not the pending
  leaf; an unstamped revision explicitly superseding a pending version is
  rejected; `get_artifact(milestone=…)` returns the per-milestone version;
  activating the milestone flips canonical **with no governance write**;
  eligible-subgraph competition (two eligible leaves) is returned with a
  `competing_leaves` warning, never a silent pick; cancelling a *planned*
  milestone leaves canonical untouched; cancelling an **active** one demotes
  its stamped versions with the verb-level warning.
- `merge(a, b)`: reads via either address agree (alias-set matching);
  resolution of `a` returns `b` with the alias noted; `create` on the
  tombstoned name fails; a merge violating state compatibility
  (cancelled→active, achieved→planned) is rejected; no plugin rows were
  rewritten.
- `achieve` is explicit: all-items-terminal alone never achieves; `achieve` on
  a planned milestone is rejected; activating with an unachieved dependency
  succeeds with a warning; cancelling a milestone cancels no initiative and no
  work items (asserted PM-side at adoption).
- With the platform milestone read unavailable, governance's canonical read
  fails loudly — a version is never treated as unstamped because its stamp
  couldn't be resolved.
