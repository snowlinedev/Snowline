/** ui-shell.md §4.2 `document` kind's optional append-only `notes` list (the
 * pm work-item page: notes added after the fact, snowline-pm#261). Fixtures
 * (item-notes / item-no-notes / item-bad-notes) live in tests/setup.ts; the
 * axe pass over /governance/item-notes is in a11y.test.tsx. */
import { render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";

import { App } from "../src/App";

function renderAt(path: string) {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <App />
    </MemoryRouter>,
  );
}

describe("document notes", () => {
  it("lists notes oldest first under an h3, with author and time", async () => {
    renderAt("/governance/item-notes");
    const region = await screen.findByRole("region", { name: "Notes" });
    expect(within(region).getByRole("heading", { level: 3, name: "Notes" })).toBeTruthy();
    const items = within(region).getAllByRole("listitem");
    expect(items).toHaveLength(2);
    expect(within(items[0]).getByText("session-7")).toBeTruthy();
    expect(within(items[1]).getByText("No author given")).toBeTruthy();
    const times = region.querySelectorAll("time");
    expect(Array.from(times).map((t) => t.getAttribute("datetime"))).toEqual([
      "2026-12-20T10:00:00+00:00",
      "2026-12-21T09:30:00+00:00",
    ]);
    // The body still renders above the notes.
    expect(screen.getByText("The original body.")).toBeTruthy();
  });

  it("renders bodies as plain text with line breaks kept, never markdown or HTML", async () => {
    renderAt("/governance/item-notes");
    const region = await screen.findByRole("region", { name: "Notes" });
    const bodies = region.querySelectorAll(".document-note-body");
    expect(bodies[0].textContent).toBe(
      "Delivered in #12.\n  - validated on device\n# not a heading",
    );
    expect(bodies[1].textContent).toBe("<b>not html</b>");
    expect(region.querySelector("b")).toBeNull();
    expect(region.querySelector("ul")).toBeNull();
    expect(within(region).queryByRole("heading", { name: "not a heading" })).toBeNull();
  });

  it("says when older notes were left off", async () => {
    renderAt("/governance/item-notes");
    expect(await screen.findByText("Showing the newest 2 of 3 notes.")).toBeTruthy();
  });

  it("renders no notes section when the plugin sends no notes field", async () => {
    renderAt("/governance/item-no-notes");
    await screen.findByText("The original body.");
    expect(screen.queryByRole("region", { name: "Notes" })).toBeNull();
    expect(screen.queryByText(/malformed/i)).toBeNull();
  });

  it("fails visible on a malformed note instead of crashing", async () => {
    renderAt("/governance/item-bad-notes");
    expect(await screen.findByText(/malformed/i)).toBeTruthy();
    expect(screen.queryByRole("region", { name: "Notes" })).toBeNull();
  });
});
