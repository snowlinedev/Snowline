/** Test setup: a deterministic fetch stub for the platform's JSON routes, so
 * page tests render real data shapes without a platform. */
import { vi } from "vitest";

// Node 22+'s experimental `localStorage` global (undefined without
// --localstorage-file) shadows jsdom's implementation under vitest — stub a
// real Storage so prefs.ts behaves as in a browser.
const store = new Map<string, string>();
vi.stubGlobal("localStorage", {
  getItem: (k: string) => store.get(k) ?? null,
  setItem: (k: string, v: string) => void store.set(k, String(v)),
  removeItem: (k: string) => void store.delete(k),
  clear: () => store.clear(),
  key: (i: number) => [...store.keys()][i] ?? null,
  get length() {
    return store.size;
  },
});

export const FIXTURES: Record<string, unknown> = {
  "/plugins": {
    plugins: [
      {
        name: "governance",
        status: "up",
        manifest: {
          name: "governance",
          base_url: "http://127.0.0.1:8801",
          mcp_path: "/mcp",
          health_path: "/health",
          ui_path: null,
          surfaces: { "/mcp": "main", "/shadow/mcp": "shadow" },
          // ui-shell.md §3: one home widget + a table page (nav) + a thread
          // page (row-linked, not nav) — plus a deliberately-broken widget
          // and a deliberately-unknown kind, for the fail-visible tests.
          ui: {
            contract_version: 1,
            widgets: [
              {
                id: "shadow-activity",
                slot: "home",
                kind: "stat",
                title: "Open shadow branches",
                data: "/ui-api/widgets/shadow-activity",
                refresh_seconds: 30,
              },
              {
                id: "broken-stat",
                slot: "home",
                kind: "stat",
                title: "Broken stat",
                data: "/ui-api/widgets/broken-stat",
              },
              {
                id: "chart-widget",
                slot: "home",
                kind: "chart",
                title: "Unsupported widget",
                data: "/ui-api/widgets/chart",
              },
            ],
            pages: [
              {
                id: "shadow-branches",
                route: "/shadow",
                title: "Shadow discussions",
                nav: true,
                kind: "table",
                data: "/ui-api/pages/branches",
                // ui-shell.md §5 actions[]: the "New branch" write affordance
                // (issue #123) — the shell renders the button + a minimal form
                // of these declared fields; closed by default, so the axe
                // matrix audits the button and the registered-ui/actions
                // suites drive the form open. No `flags`, so it renders live.
                actions: [
                  {
                    id: "new-branch",
                    label: "New branch",
                    endpoint: "/ui-api/pages/branches",
                    fields: [
                      { name: "scope", label: "Scope", kind: "scope", required: true },
                      { name: "name", label: "Branch name", kind: "text", required: true },
                      {
                        name: "opening_message",
                        label: "Opening note",
                        kind: "multiline",
                        required: false,
                      },
                    ],
                  },
                ],
              },
              // ui-shell.md §4.2 additive `sections`: extra table sections under
              // the main content. `sectioned` has two (one empty-state); the
              // other two share a title/data so byte-identity can be asserted
              // for `sections: []` vs absent.
              {
                id: "sectioned",
                route: "/sectioned",
                title: "Sectioned",
                nav: false,
                kind: "table",
                data: "/ui-api/pages/sectioned",
              },
              {
                id: "sections-empty",
                route: "/sections-empty",
                title: "Same title",
                nav: false,
                kind: "table",
                data: "/ui-api/pages/sections-empty",
              },
              {
                id: "sections-absent",
                route: "/sections-absent",
                title: "Same title",
                nav: false,
                kind: "table",
                data: "/ui-api/pages/sections-absent",
              },
              // ui-shell.md §4.2 `document` with the optional append-only
              // `notes` list (the pm work-item page shape): one with notes and
              // a `notes_total` above what is shown, one WITHOUT the field (a
              // plugin that predates it), one with a malformed note.
              {
                id: "item-notes",
                route: "/item-notes",
                title: "Item with notes",
                nav: false,
                kind: "document",
                data: "/ui-api/pages/item-notes",
              },
              {
                id: "item-no-notes",
                route: "/item-no-notes",
                title: "Item without notes",
                nav: false,
                kind: "document",
                data: "/ui-api/pages/item-no-notes",
              },
              {
                id: "item-bad-notes",
                route: "/item-bad-notes",
                title: "Item with a bad note",
                nav: false,
                kind: "document",
                data: "/ui-api/pages/item-bad-notes",
              },
              {
                id: "shadow-branch",
                route: "/shadow/{branch}",
                title: "Shadow branch",
                nav: false,
                kind: "thread",
                data: "/ui-api/pages/branches/{branch}",
                // shadow-conversations.md §4: the composer declaration — the
                // shared thread fixture below carries no `flags`, so this
                // renders enabled. Also exercises the axe matrix (a11y.test)
                // and the fail-visible/refetch tests (registered-ui.test,
                // composer.test) through the SAME registered page, not a
                // one-off fixture.
                composer: {
                  endpoint: "/ui-api/pages/branches/{branch}/messages",
                  placeholder: "Reply in this branch…",
                  disabled_when: "archived",
                },
              },
              // ui-shell.md §4.2a: the `board` kind — a hierarchical read tree
              // (the pm roadmap shape). >=2 levels of nesting so recursion +
              // the collapse control get exercised; declares group_by + facets
              // so the client-side view toggles render. nav:false but routable
              // at /governance/roadmap, like shadow-branch.
              {
                id: "roadmap",
                route: "/roadmap",
                title: "Roadmap",
                nav: false,
                kind: "board",
                data: "/ui-api/pages/roadmap",
              },
              // Deliberately malformed (a node missing `id`/`label`) — exercises
              // the §4.4 malformed-data card, the board-kind analogue of the
              // broken-stat widget above.
              {
                id: "roadmap-broken",
                route: "/roadmap-broken",
                title: "Broken roadmap",
                nav: false,
                kind: "board",
                data: "/ui-api/pages/roadmap-broken",
              },
              // Malformed `badges`/`facets` (present but wrong-shaped) —
              // validateBoardData must REJECT these, not silently coerce
              // them and crash on a downstream `.map`.
              {
                id: "roadmap-bad-badges",
                route: "/roadmap-bad-badges",
                title: "Roadmap with bad badges",
                nav: false,
                kind: "board",
                data: "/ui-api/pages/roadmap-bad-badges",
              },
              {
                id: "roadmap-bad-facets",
                route: "/roadmap-bad-facets",
                title: "Roadmap with bad facets",
                nav: false,
                kind: "board",
                data: "/ui-api/pages/roadmap-bad-facets",
              },
              // Every top-level node is filtered out by a hidden_by_default
              // facet — the "nothing matches the filters" state, distinct
              // from a truly empty board (props.empty).
              {
                id: "roadmap-all-filtered",
                route: "/roadmap-all-filtered",
                title: "Roadmap, all filtered",
                nav: false,
                kind: "board",
                data: "/ui-api/pages/roadmap-all-filtered",
              },
              // No `drawer` field at all — the pre-drawer payload every
              // plugin ships until it opts in: renders exactly as before,
              // with no toggle (§4.2a).
              {
                id: "roadmap-no-drawer",
                route: "/roadmap-no-drawer",
                title: "Roadmap without a drawer",
                nav: false,
                kind: "board",
                data: "/ui-api/pages/roadmap-no-drawer",
              },
              // ui-shell.md §4.2a "The drawer": a declared drawer whose
              // `nodes` is EMPTY — the toggle still renders (count 0) and the
              // panel shows the plugin's `empty` copy.
              {
                id: "roadmap-drawer-empty",
                route: "/roadmap-drawer-empty",
                title: "Roadmap, drained queue",
                nav: false,
                kind: "board",
                data: "/ui-api/pages/roadmap-drawer-empty",
              },
              // A malformed drawer (a drawer node missing `id`) — the SAME
              // board validator must fail the WHOLE board visible (§4.4),
              // never render the tree beside a silently-dropped queue.
              {
                id: "roadmap-bad-drawer",
                route: "/roadmap-bad-drawer",
                title: "Roadmap with a bad drawer",
                nav: false,
                kind: "board",
                data: "/ui-api/pages/roadmap-bad-drawer",
              },
            ],
          },
        },
      },
      {
        name: "pm",
        status: "down",
        manifest: {
          name: "pm",
          base_url: "http://127.0.0.1:8802",
          mcp_path: "/mcp",
          health_path: "/health",
          ui_path: null,
          surfaces: { "/mcp": "main" },
        },
      },
    ],
  },
  "/ui-api/governance/widgets/shadow-activity": {
    value: 3,
    label: "open branches",
  },
  // Deliberately malformed (missing required `value`) — exercises the §4.4
  // malformed-data error card.
  "/ui-api/governance/widgets/broken-stat": { nope: true },
  "/ui-api/governance/pages/sectioned": {
    columns: [{ key: "branch", label: "Branch" }],
    rows: [{ cells: { branch: "main-plan-x" } }],
    sections: [
      {
        key: "channels",
        title: "Channels",
        kind: "table",
        columns: [
          { key: "name", label: "Channel" },
          { key: "state", label: "State" },
        ],
        rows: [
          { cells: { name: "alpha", state: "open" }, href: "/shadow/alpha" },
          { cells: { name: "beta", state: "closed" } },
        ],
      },
      {
        key: "scope_growth",
        title: "Scope growth",
        kind: "table",
        columns: [{ key: "scope", label: "Scope" }],
        rows: [],
        empty: "No scope growth yet.",
      },
    ],
  },
  "/ui-api/governance/pages/sections-empty": {
    columns: [{ key: "branch", label: "Branch" }],
    rows: [{ cells: { branch: "main-plan-x" } }],
    sections: [],
  },
  "/ui-api/governance/pages/sections-absent": {
    columns: [{ key: "branch", label: "Branch" }],
    rows: [{ cells: { branch: "main-plan-x" } }],
  },
  "/ui-api/governance/pages/item-notes": {
    title: "Ship the widget",
    markdown: "The original body.",
    meta: "acme/widget · done",
    notes: [
      {
        id: "n1",
        author: "session-7",
        at: "2026-12-20T10:00:00+00:00",
        body: "Delivered in #12.\n  - validated on device\n# not a heading",
      },
      { id: "n2", author: null, at: "2026-12-21T09:30:00+00:00", body: "<b>not html</b>" },
    ],
    notes_total: 3,
  },
  "/ui-api/governance/pages/item-no-notes": {
    title: "Ship the widget",
    markdown: "The original body.",
    meta: "acme/widget · done",
  },
  "/ui-api/governance/pages/item-bad-notes": {
    title: "Ship the widget",
    markdown: "The original body.",
    notes: [{ author: "x", at: "2026-12-20T10:00:00+00:00" }],
  },
  "/ui-api/governance/pages/branches": {
    columns: [
      { key: "branch", label: "Branch" },
      { key: "status", label: "Status" },
    ],
    rows: [
      {
        cells: { branch: "main-plan-x", status: "open" },
        href: "/shadow/main-plan-x",
      },
    ],
    empty: "No branches.",
  },
  "/ui-api/governance/pages/branches/main-plan-x": {
    // §4.2 additive page_title: the payload names the concrete entity, so
    // the header shows it instead of the manifest's generic "Shadow branch".
    page_title: "Branch main-plan-x",
    title: "main-plan-x",
    meta: "Status: open",
    nodes: [
      {
        author: "sean",
        kind: "comment",
        markdown:
          "Discussion about **main-plan-x**.\n\n<script>alert(1)</script> should stay text.",
        at: "2026-07-01T12:00:00Z",
        citations: ["decision-abc"],
      },
    ],
  },
  // ui-shell.md §4.2a board payload: two top-level initiatives (one grouped
  // under snowlinedev, one under acme and flagged `stale`), initiative → phase
  // → item nesting (3 levels), per-node badges/chip/annotation/progress/meta,
  // a collapsed-by-default phase, and a linked leaf item.
  "/ui-api/governance/pages/roadmap": {
    nodes: [
      {
        id: "init-replication",
        label: "Replication continuity",
        kind: "initiative",
        group_key: "snowlinedev",
        chip: "snowlinedev/snowline",
        meta: "3d",
        badges: [{ text: "ACTIVE", intent: "good" }],
        progress: {
          segments: [{ status: "complete" }, { status: "active" }, { status: "upcoming" }],
          complete: 1,
          total: 3,
        },
        facets: { stale: false },
        children: [
          {
            id: "phase-pairing",
            label: "Pairing",
            kind: "phase",
            badges: [{ text: "STUCK", intent: "bad" }],
            annotation: "waiting on the Downgrade flow PR",
            children: [
              {
                id: "item-sign",
                label: "Sign envelopes",
                kind: "item",
                href: "/roadmap/item-sign",
                facets: { initiative_only: false },
              },
              {
                id: "item-verify",
                label: "Verify peer",
                kind: "item",
                // The one node the (default-VISIBLE) `initiative_only` facet
                // hides, so the `?hide=` direction of the URL scheme has
                // something observable to filter.
                facets: { initiative_only: true },
              },
            ],
          },
          {
            id: "phase-ingest",
            label: "Ingest",
            kind: "phase",
            collapsed_by_default: true,
            children: [{ id: "item-requeue", label: "Requeue by stream", kind: "item" }],
          },
        ],
      },
      {
        id: "init-stale",
        label: "Stale exploration",
        kind: "initiative",
        group_key: "acme",
        badges: [{ text: "STALE", intent: "neutral" }],
        facets: { stale: true },
        children: [{ id: "phase-idea", label: "Idea", kind: "phase" }],
      },
    ],
    group_by: { key: "group_key", label: "By org", flat_label: "Flat" },
    facets: [
      { key: "stale", label: "Hide stale scopes", hidden_by_default: true },
      { key: "initiative_only", label: "Initiative work only", hidden_by_default: false },
    ],
    // ui-shell.md §4.2a "The drawer": the placement queue — work with no place
    // in the hierarchy yet. Three nodes, one of them carrying the
    // hidden_by_default `stale` facet, so the drawer's facet filtering (and
    // the toggle's count moving with it) has something observable; one carries
    // an `href` so the drill-down goes through the same node renderer as the
    // tree's.
    drawer: {
      title: "Placement queue",
      count_label: "waiting",
      nodes: [
        {
          id: "q-triage",
          label: "Triage inbound",
          kind: "item",
          // A DIFFERENT chip slug from the tree's: the suite queries chips by
          // exact text and a hidden drawer node still answers getByText.
          chip: "snowlinedev/snowline-pm",
          badges: [{ text: "NEW", intent: "neutral" }],
          facets: { stale: false },
        },
        {
          id: "q-dusty",
          label: "Dusty idea",
          kind: "item",
          facets: { stale: true },
        },
        {
          id: "q-linked",
          label: "Queued with a link",
          kind: "item",
          href: "/roadmap/item-queued",
        },
      ],
      empty: "Nothing waiting for placement.",
    },
    empty: "Nothing on the roadmap.",
  },
  // A node missing required `id`/`label` — malformed, fails visible (§4.4).
  "/ui-api/governance/pages/roadmap-broken": {
    nodes: [{ label: "orphan with no id" }],
  },
  // `badges` present but not an array of {text} objects — malformed, fails
  // visible rather than crashing `.map`/being silently dropped.
  "/ui-api/governance/pages/roadmap-bad-badges": {
    nodes: [{ id: "n1", label: "Node", badges: "not-an-array" }],
  },
  // Top-level `facets` present but not an array of {key,label} objects —
  // malformed, fails visible.
  "/ui-api/governance/pages/roadmap-bad-facets": {
    nodes: [{ id: "n1", label: "Node" }],
    facets: "not-an-array",
  },
  // Every top-level node carries a facet a hidden_by_default toggle hides —
  // renders the "nothing matches the filters" state, not a blank page.
  "/ui-api/governance/pages/roadmap-all-filtered": {
    nodes: [{ id: "n1", label: "Filtered node", facets: { stale: true } }],
    facets: [{ key: "stale", label: "Hide stale scopes", hidden_by_default: true }],
    empty: "Nothing on the roadmap.",
  },
  // No drawer declared — the board renders exactly as it did before §4.2a's
  // drawer existed.
  "/ui-api/governance/pages/roadmap-no-drawer": {
    nodes: [{ id: "n1", label: "Placed node" }],
    facets: [{ key: "stale", label: "Hide stale scopes", hidden_by_default: true }],
  },
  // A drained queue: the toggle still renders (count 0) and the panel carries
  // the plugin's `empty` copy — a queue that has drained is information.
  "/ui-api/governance/pages/roadmap-drawer-empty": {
    nodes: [{ id: "n1", label: "Placed node" }],
    drawer: {
      title: "Placement queue",
      nodes: [],
      empty: "Nothing waiting for placement.",
    },
  },
  // A drawer node missing `id` — malformed, so the WHOLE board fails visible.
  "/ui-api/governance/pages/roadmap-bad-drawer": {
    nodes: [{ id: "n1", label: "Placed node" }],
    drawer: { title: "Placement queue", nodes: [{ label: "no id here" }] },
  },
  "/surfaces": {
    surfaces: [
      { name: "main", route: "/mcp", allowlist: "*", plugins: ["governance", "pm"] },
      { name: "core", route: "/core/mcp", allowlist: ["governance"], plugins: ["governance"] },
    ],
  },
  "/health": { status: "ok", milestones: { conflicts: 0 } },
  // The standby readiness block (#259) the System panel renders.
  "/standby": {
    rollup: "READY",
    reasons: [],
    hub: { latest_cut: { version: "v0.5.1" }, autocut: { last_outcome: "noop", at: null } },
    peers: [
      {
        peer: "MBP",
        platform_url: "http://mbp.tail:8850",
        reachable: true,
        code: { peer_train: "v0.5.1", hub_train: "v0.5.1", behind_by_trains: 0, behind_by_minor: 0, flag: "current" },
        data: { streams: [] },
        sync: { last_outcome: "ok", at: "2026-10-18T10:00:00Z", version: "v0.5.1" },
        front: null,
        rollup: "READY",
        reasons: [],
      },
    ],
  },
  "/scopes/tree": {
    tree: [
      {
        slug: "snowlinedev",
        name: "SnowlineDev",
        kind: "org",
        status: "active",
        isolated: false,
        children: [
          {
            slug: "snowlinedev/snowline",
            name: "Snowline",
            kind: "project",
            status: "active",
            isolated: false,
            children: [],
          },
        ],
      },
    ],
  },
};

vi.stubGlobal(
  "fetch",
  vi.fn(async (path: string) => {
    const body = FIXTURES[path];
    if (!body) return new Response("not found", { status: 404 });
    return new Response(JSON.stringify(body), {
      status: 200,
      headers: { "content-type": "application/json" },
    });
  }),
);
