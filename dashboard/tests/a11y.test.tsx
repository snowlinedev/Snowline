/** axe-core over every native page (ACCESSIBILITY.md "what each check
 * actually proves"): this audits SEMANTICS — roles, names, labels, structure.
 * It runs once per page: theme/density are CSS-only token swaps that jsdom
 * (no layout, no styling) cannot surface to axe, so a matrix over them would
 * be theater. Contrast is enforced by scripts/validate-tokens.mjs; layout
 * concerns (focus visibility, reflow) are verified by construction + browser
 * eyeball per ACCESSIBILITY.md. */
import { render, screen, waitFor } from "@testing-library/react";
import axe from "axe-core";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";

import { App } from "../src/App";

// "/governance/shadow" (table) and "/governance/shadow/main-plan-x" (thread)
// are REGISTERED pages (ui-shell.md §3, fixture in tests/setup.ts) — they
// render through the exact same kind components as the native pages, so
// they're audited the same way, not treated as a special case. "/" also
// covers Today's banded composition (dashboard-ia.md §5) — the band headings
// and labelled regions, plus the widget kinds inside them (stat, and the
// fail-visible placeholder/error cards) via the same fixture. "/system"
// covers the native health cards Today handed over.
const PAGES = [
  "/",
  // The demand-side sections (dashboard-ia.md §3): audits the section pages'
  // tenant lists and — with the shared fixture declaring no intents yet —
  // their empty states, which are the state they'll be in most often until
  // the adoption steps land.
  "/roadmap",
  "/features",
  "/review",
  "/system",
  "/plugins",
  "/surfaces",
  "/scopes",
  "/governance/shadow",
  "/governance/shadow/main-plan-x",
  // ui-shell.md §4.2 `sections`: two extra table sections (one empty-state).
  "/governance/sectioned",
  // ui-shell.md §4.2 `document` with append-only `notes`: the labelled
  // notes region, its h3 under the document's h2, and the <time> stamps.
  "/governance/item-notes",
  // The registered `board` page (ui-shell.md §4.2a): audits the collapse
  // controls (real aria-expanded buttons), the group-by / facet toggles
  // (aria-pressed, labelled), and the badges (never color-only) — all through
  // the same kind dispatch as the native pages.
  "/governance/roadmap",
];

describe("axe: native pages", () => {
  for (const path of PAGES) {
    it(`${path} is violation-free`, async () => {
      const { container } = render(
        <MemoryRouter initialEntries={[path]}>
          <App />
        </MemoryRouter>,
      );
      // Fully rendered = no pending loading notes and no error notes — every
      // fixture-backed card has landed before axe runs (a violation in a
      // late-arriving widget must not slip past the audit).
      await waitFor(() => {
        expect(screen.queryAllByText(/Loading…/)).toHaveLength(0);
        expect(screen.queryAllByText(/Failed to load/)).toHaveLength(0);
      });
      const results = await axe.run(container, {
        rules: { "color-contrast": { enabled: false } },
      });
      expect(results.violations.map((v) => `${v.id}: ${v.nodes[0]?.html}`)).toEqual(
        [],
      );
    });
  }
});
