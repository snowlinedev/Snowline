# Scope namespace

> **Status: draft.** The platform-owned shared spine: the `Scope` identity +
> `parent_id` tree + `isolated` flag, plus the read/resolve surface plugins
> consume. The functional contract for issue #6. Read `architecture.md` first.

## 1. Purpose

Scopes are the namespace every capability hangs off — a decision, a work item, an
artifact, a repo all live "at a scope." The **platform owns scopes** so all
plugins share one tree, and **isolation + inheritance are properties of that
tree**. Plugins reference scopes by **slug** (soft references) and read the tree
from the platform; they never own it.

## 2. The Scope model (schema-compatible with the monolith)

- `slug` — unique, the namespace key; **hierarchical** (`org`, `org/repo`,
  `org/repo/initiative`). Canonical form is **lowercase**; slug INPUT is
  case-insensitive at every surface (resolve, create/update, filters — #134):
  GitHub-style casing like `TurtlesEdge/turtletracks` folds to the canonical
  slug before validation, lookup, and storage. Two slugs differing only by
  case are the SAME scope.
- `name` — display name.
- `kind` — `org` | `project` | `initiative` | `component` | … . **Invariant:** a
  bare slug (no `/`) ⇔ `kind == org`.
- `parent_id` — self-FK; the **authoritative** tree edge (not the slug prefix);
  kept consistent with the slug hierarchy.
- `isolated` — bool; the **inheritance boundary** (governance/artifacts do not
  inherit *across* an isolated node).
- `status` — `active` | `stub` | … .
- `created_at` / `updated_at`.

Schema stays **compatible with the monolith's `scopes` table** so existing scopes
migrate into the running instance later (a straight import).

## 3. Operations (the scope service)

- `resolve(slug) -> Scope | None` — non-mutating lookup.
- `ancestors(scope) -> [scope, parent, …]` — nearest-first, **HALTING at the
  first `isolated` node and the forest root**. This is the applicability walk
  governance needs; a visited-guard makes a malformed `parent_id` cycle terminate.
  The climb that finds a capability's provider is a different walk and does not
  halt at an isolated node (§3a).
- `tree(root=None) -> nested forest` — `parent_id`-edged, slug-ordered, exposing
  `isolated` on each node. A `root` slug returns that subtree; omitted → the whole
  forest (dangling/None parents are forest roots, so nothing is dropped).
- `list(org=None) -> flat rows`.
- `create(slug, name, kind, parent=None, isolated=False)` / `update(...)` —
  enforces the bare-slug⇔org invariant and derives/validates `parent_id` from the
  slug hierarchy on create.

**Auto-vivify:** `resolve` is **non-mutating** (returns `None` for unknown) — no
implicit stub creation in the public read path; creation is explicit via
`create`. (The monolith's `resolve_or_stub` convenience is intentionally *not*
carried into the platform's read surface.)

## 3a. A scope's capability providers (approved, not built)

From the capabilities spec (governance artifact `e3c55a17`, §6). **None of it
is built**; today the platform stores nothing about providers.

- **Each scope names its provider.** With each scope the platform keeps which
  plugin provides each capability, so one scope can keep its work items in PM
  and another in GitHub issues (decision `733466ed`). A scope that names none
  uses its parent's, up the tree.
- **The climb goes through an isolated scope** (decision `ba831880`).
  Isolation is about which decisions and documents apply, and `ancestors`
  (§3) still halts at the first isolated node. The climb for a provider is a
  separate walk that follows `parent_id` to the forest root.
- **A sole provider needs no naming** (decision `49cff00d`). When no scope on
  the way up names a provider and exactly one registered plugin provides the
  capability, that plugin is used. When two or more provide it and none is
  named, there is no provider.
- The naming is platform data and replicates with the scopes. How it is
  stored and changed is the capabilities spec's proposed detail, not restated
  here.

## 4. Surfaces

- **Read/resolve HTTP API** (for out-of-process plugins like governance — they
  fetch the tree over HTTP, since a plugin can't import the platform): `GET
  /scopes`, `GET /scopes/{slug}`, `GET /scopes/tree` (`?root=`), `GET
  /scopes/{slug}/ancestors`. Behind the platform trust gate.
- **Scope MCP tools on the platform's `main` surface** (for the agent):
  `list_scopes`, `resolve_scope`, `scope_tree`, `scope_ancestors`, `create_scope`
  / `update_scope`. Thin wrappers over the service. These reach `main` by the
  platform **registering itself as an upstream** (decision `0503fff0`;
  `gateway.md` §2): a FastMCP tool app mounted at `/platform/mcp`, composed onto
  `main` through the ordinary gateway path, surfacing namespaced
  `platform__<tool>`. *(First cut landed the read API + service; the full tool set
  — reads + `create_scope`/`update_scope` write verbs — followed via
  self-registration.)*

## 5. Behaviors (carried from the monolith, functionality-first)

- The **isolation-aware ancestor walk** — mirror `graph.ancestor_scopes_until_isolated`:
  own scope first, climb `parent_id`, stop at the first `isolated` node (it is
  included; its parent is not) and at the root.
- The **nested tree builder** — mirror `graph.scope_tree`: forest of `parent_id`
  children, slug-ordered, `isolated` on every node, cycle-safe.
- `parent_id` is authoritative; the slug hierarchy and `parent_id` are kept
  consistent on create (parent derived from the slug's prefix unless given).

## 6. Out of scope

- Plugin data that *references* scopes (decisions, work items, artifacts) — those
  live in their plugins.
- Migrating existing monolith scope data — a later step once the platform runs;
  the schema is kept compatible so it's a straight import.

## 7. Implementation note (carve from the frozen monolith)

Carve the model + walk + tree from the monolith (read-only reference at
`/Users/seanlynch/Projects/Snowline/snowline`): `models_core.Scope` (minus PM
freight), and `graph.py`'s `get_scope` / `ancestor_scopes_until_isolated` /
`scope_tree`. Stand up the platform's **DB layer** — Postgres + SQLAlchemy +
Alembic, mirroring the monolith's `substrate/db.py` + alembic setup — since
scopes are the platform's first persisted data. Import-pure (no PM code).

## 8. Acceptance criteria

- `Scope` model + an Alembic migration; the `scopes` schema is compatible with
  the monolith's (an existing dump's `scopes` rows import cleanly).
- `resolve` / `list` / `tree` / `ancestors` work; the ancestor walk halts at the
  first `isolated` node (verified with a multi-level tree incl. an isolated
  middle node); `tree` exposes `isolated`.
- A read/resolve HTTP API behind the trust gate; a test fetches a scope's
  ancestor chain over it.
- `create` enforces bare-slug⇔org and keeps `parent_id` consistent with the slug
  hierarchy.
- Tests pass against a Postgres test DB; the package imports no PM code.
