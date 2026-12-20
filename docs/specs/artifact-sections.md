# Artifact sections — outline, per-section read, section metadata, section search

> **Status:** draft (2026-12-19). Work item `fe75ccb0` (Snowline#371).
> Extends `governance-plugin.md` §5 (read tools) and §6. Delivery is in two
> increments (§9); nothing here changes a write path or the schema.

## 1. Problem

A large inline artifact cannot be read in one call. The Last Vigil Character
Compendium is 125,764 characters with 115 headings; a `get_artifact` from a
remote client was cut off partway through, and the rest could not be reviewed.
Eleven current artifacts are over 30,000 characters. `governance_corpus_search`
also points at a whole artifact, so a hit in a 125k document still means
reading all of it.

Agents need to see what a document contains, pull only the parts they need,
and ask for only the parts that are safe for a purpose (first use: which story
canon may be used or published before a reveal).

## 2. Design in one paragraph

A **section** is a heading and the text under it. Sections are a **derived view
of a version's body**: a pure function of `body_snapshot`, exactly like the
derived title (`artifacts.derive_title`). Nothing is stored, so there is no
migration, no replication change, and every version (current, competing or
superseded) is addressable by section the moment it exists. The whole
governance corpus is about 7 MB across 600 versions, so parsing on read costs
nothing that matters. Section metadata is written in the body, so it is
versioned with the text it describes.

## 3. Sections

### 3.1 Parsing

`sections.parse(body) -> list[Section]`, in document order.

- A section starts at a markdown ATX heading (`#` through `######`, followed by
  a space) and runs to the next heading of any level. That text, heading line
  included, is the section's **own text**.
- Headings inside fenced code blocks are not headings. Fences follow
  CommonMark: an opener is three or more backticks or tildes, indented at
  most three spaces (a backtick opener's info string may not contain a
  backtick, so a line that starts with inline code is text); the closer uses
  the same character, is at least as long, and has nothing after it. A
  shorter or different marker inside an open fence is code, so a fenced
  example can contain fences. An unclosed fence runs to the end of the body,
  and the section it opened in is marked `meta_invalid` (§4.2), because it
  has swallowed whatever followed.
- Headings are matched on the stripped line (indentation ignored) and the
  heading text is derived as `derive_title` derives it.
- `derive_title` is deliberately NOT changed. The title is a stored value
  that replication apply re-derives, so its rule must not move. It is looser:
  any line starting with a fence marker toggles code, and `#tag` (no space)
  or 7+ `#` count as a title. The two agree on every well-formed body; on all
  361 live bodies (2026-12-19) the first section heading equals the derived
  title.
- Setext headings (underlined with `===` / `---`) are not recognised. No
  current artifact uses them.
- Text before the first heading is the **preamble**: a section with id
  `_preamble`, level 0 and no heading. It exists only when that text is
  non-blank. Blank text before the first heading is kept at the start of the
  first section's own text, so the round-trip invariant still holds.
- A section's **parent** is the nearest earlier heading section with a lower
  level. The preamble is never a parent (its subtree is itself).
  Skipped levels are tolerated (an `h4` directly under an `h2` is its child).
- A section's **subtree** is itself plus all descendants, in document order.
  Concatenating every section's own text reproduces the body exactly
  (round-trip invariant; tested).
- A body with no headings and no text (empty or whitespace only) has no
  sections; the round-trip invariant applies to bodies with at least one
  section. A body with text and no headings has only the preamble.

### 3.2 Section ids

The id is a path of slugs from the top-level section down, joined by `/`:

    the-last-vigil-character-compendium/lysara-the-woman-at-the-other-end-of-the-line/six-months-later

- **Slug:** Unicode NFKD with combining marks dropped (`é` becomes `e`),
  lowercased, every run of characters that is not a letter or digit becomes
  one `-`, leading and trailing `-` stripped. An empty result becomes
  `section`.
- **Why a path:** headings repeat. "Six months later" appears five times in
  the Compendium. A path keeps each one distinct and does not change when an
  unrelated section is inserted earlier in the document.
- **Duplicate siblings:** when two sections under the same parent produce the
  same slug, the second and later get `-2`, `-3` in document order (the next
  free suffix: a later literal `x-2` sibling becomes `x-2-2`).
- **Explicit ids:** a section may declare `id=<token>` in its metadata line
  (§4). An explicit id replaces that section's slug in its own path and in its
  descendants' paths, and survives a heading rename. This is how a document
  keeps addresses stable across versions; without it, renaming a heading
  changes the ids of that section and everything under it. The token must
  match `[A-Za-z0-9][A-Za-z0-9_-]*` (one path segment) and is lowercased; an
  invalid one is reported in `meta_errors` and the slug is used. An explicit id
  already used by a sibling gets the numeric suffix and a `meta_errors` entry.
- **Lookup** (`sections.resolve`): a reference matches a section when it equals
  the full id, or equals a trailing run of whole path segments
  (`six-months-later`, or `lysara-…/six-months-later`). One match resolves. No
  match, or more than one, is an error that lists the candidates, so the caller
  can pick. References are compared case-insensitively after trimming `/`.
  An exact full-id match wins over trailing-segment matches (otherwise a
  top-level `a` could not be addressed when some `x/a` exists).

Ids are stable for a given body. Across versions they are stable as long as
the heading path is unchanged or the section has an explicit id. Carrying a
pinned note forward when a paragraph moves is the reader view's problem (work
item `f5d1873e`), not this spec's.

## 4. Section metadata

Metadata is one HTML comment on the first non-blank line after the heading:

    ## Lysara • the woman at the other end of the line
    <!-- snowline: id=lysara reveal=second-half status=canon -->

- The comment must start with `snowline:`. Anything else is ordinary text.
- It holds space-separated `key=value` pairs. Keys match `[a-z][a-z0-9_-]*`.
  Values are tokens matching `[A-Za-z0-9._:/-]+` (no spaces, no quotes). A
  malformed pair or a key given twice is reported in the section's
  `meta_errors` and makes the section's metadata invalid (§4.2); it never
  fails the read. The comment must be on one line. The preamble has no
  metadata line.
- `id` is reserved (§3.2) and is not returned as metadata.
- Keys are free-form. Governance does not interpret them. Conventions so far:
  `reveal` (story: when a fact may be used or published), `status`, `audience`.
- **Inheritance:** a section's **effective metadata** is its parent's effective
  metadata overlaid with its own pairs. Marking a character's top section
  `reveal=second-half` covers every subsection unless one overrides it. The
  preamble inherits nothing.
- The comment stays in the section's own text. HTML comments do not render in
  markdown, and returning the body unmodified keeps the round-trip invariant.

**Why in the body:** the metadata is versioned with the text, replicates with
it, and needs no new write tool or table. The cost is that adding metadata is
an artifact revision. That is acceptable: marking a section's reveal level is
an editorial change to the document.

### 4.1 Filtering

Read tools take `meta`: an object of `key -> value` or `key -> [values]`.
A section matches when, for every key given, its effective value equals the
value (or is one of the listed values). **A section with no effective value
for a requested key does not match.** Filtering fails closed: "give me what is
safe to post" must never return an unlabelled section.

Callers that need to find unlabelled sections read the outline without a
filter; every row carries its effective metadata.

An empty object means no filter. Numbers are compared as their text. Filtering
on `id` is refused (an explicit id is an address, not metadata).

### 4.2 Invalid metadata

A typo in a restriction must never fall back to a parent's more permissive
value. So when an author evidently tried to write metadata and it cannot be
trusted, the section is marked **`meta_invalid`**, and so is every section
under it. An invalid section **never matches a `meta` filter**, whatever
values it appears to carry. Without a filter it reads normally.

A section is invalid when:

- its metadata line has a malformed pair (`reveal="x"`, `Reveal=x`,
  `reveal = x`, a trailing comma) or repeats a key;
- the first line under the heading is a comment that mentions `snowline` but
  is not the one-line `<!-- snowline: ... -->` form (missing colon, closed on
  a later line);
- a `snowline` comment appears anywhere else in the section's own text
  instead of on the first line under the heading;
- a code fence opened in it is never closed (§3.1).

A `snowline` comment inside a fence, or indented four or more spaces, is an
example and is ignored. A bad explicit `id=` is reported in `meta_errors` but
does not invalidate the metadata: it affects the address, not what is safe.

Outline and section rows carry `meta_invalid: true` and the reasons in
`meta_errors`, so an unfiltered read shows the author what to fix.

## 5. Tools

Both are registered in `_register_read_tools`, so they appear on `main`,
`shadow` and `remote`. Both are read-only.

### 5.1 `get_artifact_outline`

    get_artifact_outline(artifact_id, version_id=None, max_level=None, meta=None)

Returns the section tree without bodies:

    {
      "artifact_id", "version_id", "title", "is_current": bool | null,
      "body_chars": int, "sections_total": int,
      "sections": [
        {"id", "heading", "level", "parent_id",
         "chars": own text, "subtree_chars": own + descendants,
         "children": count of direct children,
         "meta": effective metadata (omitted when empty),
         "meta_errors": [...] (omitted when empty)}
      ]
    }

- `version_id` omitted reads the version `get_artifact` would serve (the
  milestone-aware canonical version). Given, it must belong to the artifact.
  On a named read `is_current` says whether that version is the served one;
  it is null when the milestone service cannot be reached (the read itself
  does not depend on it).
- `max_level` keeps sections at that heading level or shallower. Their
  `subtree_chars` still count the hidden descendants. The preamble (level 0)
  always passes.
- `meta` keeps matching sections only (§4.1). `sections_total` is the count
  before either filter; `sections_returned` is added when a filter applied.
- A version with no snapshot (a git-backed artifact whose content was never
  captured) returns `has_snapshot: false` and an empty list, not an error.
  `has_snapshot` is present on every outline. `max_level` must be 0-6.

### 5.2 `get_artifact_section`

    get_artifact_section(artifact_id, section, version_id=None,
                         include_subsections=True, meta=None, max_chars=None)

`section` is one reference or a list of references (§3.2 lookup).

    {
      "artifact_id", "version_id", "title", "is_current",
      "sections": [
        {"id", "heading", "level", "parent_id", "meta", "body", "chars"}
      ],
      "chars_returned": int,
      "truncated": bool,
      "remaining": [ids not returned, in order]   # only when truncated
    }

- With `include_subsections=True` (default) each requested section is expanded
  to its subtree, returned as separate rows in document order, each carrying
  its own text. Rows are de-duplicated when requests overlap. With `False`,
  only the requested sections' own text is returned.
- `meta` drops non-matching rows from the expansion (§4.1). A section named
  explicitly but excluded by the filter is listed in `filtered_out`, so the
  caller can tell "not allowed" from "not found".
- **Size budget.** `max_chars` defaults to 40,000 and is capped at 120,000.
  Rows are added whole, in order, until the next one would exceed the budget.
  The response then sets `truncated: true` and lists the ids not returned in
  `remaining`; passing that list back as `section` with
  `include_subsections=False` continues the read. A section is never cut in
  the middle, with one exception: when the first row alone exceeds the budget
  it is returned whole and `over_budget: true` is set, so a call always makes
  progress.
- An unresolvable or ambiguous reference fails the whole call, naming the
  reference and its candidates. Nothing is returned for the others.
- Rows are in document order across all requested sections. The response also
  carries `max_chars` (the budget applied, after the cap), and a row carries
  `meta_errors` when its metadata line had malformed pairs. Reading sections of
  a version with no snapshot is an error.

### 5.3 Changes to existing reads

- Every version row (`_version_dict`) gains `body_chars` and `section_count`
  (both null without a snapshot), so a lean `get_artifact(include_body=False)`
  tells the caller whether to reach for the outline.
- `get_artifact`'s docstring points at the outline for large documents. Its
  behaviour does not change: `include_body=True` still returns the whole body.

## 6. Section-level search (increment 2)

`governance_corpus_search` artifact hits gain a `section` field naming the
best-matching section.

- The artifact match is unchanged: Postgres full-text over title + body picks
  and ranks artifacts exactly as today. Result order and `results_total` do
  not change.
- For each artifact hit on the returned page, the service parses the matched
  version's body and ranks its sections against the same `tsquery` in one
  statement per page (the section texts as bound arrays through `unnest`,
  then `to_tsvector` / `ts_rank`, and `ts_headline` for the winner only). The
  best section that matches is attached (ties go to document order):

      "section": {"id", "heading", "level", "meta", "snippet", "rank",
                  "matched_on"},
      "sections_matched": int

- When the query's terms are spread across sections so that no single section
  matches, `section` is null and the artifact-level snippet stands.
- `governance_corpus_search` gains `meta` (§4.1). With it, an artifact hit is
  kept only when at least one **matching** section passes the filter, and
  `section` is the best such one. Decision hits are unaffected by `meta`.
  Because the filter decides which artifacts are hits, it is applied to every
  artifact-level match before `limit`, and `results_total` counts the
  artifacts kept (plus decisions). `sections_matched` then counts only the
  matching sections that pass the filter, and the result echoes the
  normalized filter as `meta`. A section whose metadata is invalid (§4.2)
  never passes.
- Under a filter, nothing from a section that does not pass is served. The
  hit's `snippet` is the passing section's snippet, not the whole-artifact
  headline. `title` is null unless the body's first heading is in a passing
  section. The heading path used for ranking holds only the headings of
  ancestors that pass, so a hidden heading cannot be probed through a visible
  child. A section `id` is an address and still spells its ancestors' heading
  slugs, as in the filtered outline (§4.1).
- The filtered read is bounded at 500 artifact-level matches, best-ranked
  first. Past that the result carries `meta_scan_truncated: true` and
  `results_total` is a floor.
- A section is ranked on its own text (not its subtree) plus its heading
  path: the headings above it and its own. Heading-path words carry
  full-text weight A. So a hit lands on the most specific section, "Vaelor
  voice" lands on the `Voice` section under `Vaelor` (which never repeats the
  name), and that section outranks one that only mentions both words in
  passing. On a tie the earlier section wins, so a parent precedes its
  children.
- `matched_on` is `"text"` when the section's own text matches by itself,
  else `"heading_path"`. `sections_matched` counts matches of the same kind
  as the winner.

Embeddings are out of scope. `pgvector` is not installed in the governance
database, and full-text over sections answers the need that prompted this.
Revisit when a real query fails on wording rather than on granularity.

## 7. What this does not do

- No stored section index, no migration, no replication event.
- No write tool for metadata. It is edited by revising the artifact.
- No dashboard UI. The reader view (`f5d1873e`) builds on these reads.
- No change to `get_artifact`'s body behaviour or to any output cap in the
  gateway or the remote front.
- Decisions are not sectioned.

## 8. Decisions taken here

The work item left three questions open. This spec answers them:

1. **Id stability across versions:** heading-path ids, plus an optional
   explicit `id=` that survives renames (§3.2).
2. **Where metadata is authored:** in the document body, as a `snowline:`
   comment under the heading (§4).
3. **Whether superseded versions are indexed:** there is no index. Any version
   can be read by section; search covers current versions only, as it does
   today (§2, §6).

## 9. Delivery

1. **Increment 1:** `sections.py` (parse, ids, metadata, resolve, filter),
   `get_artifact_outline`, `get_artifact_section`, the `_version_dict`
   additions, tests, this spec and the `governance-plugin.md` §5 entry.
2. **Increment 2:** section-level search (§6).

## 10. Acceptance

Increment 1:

- Round-trip: for every fixture body, concatenated own texts equal the body.
- Fences: a `#` line inside a fenced block is not a section, including in
  nested and mixed fences; a line starting with inline triple backticks does
  not open a fence; the first section's heading equals `derive_title(body)`
  for well-formed bodies.
- Invalid metadata (§4.2): each listed case is excluded by a filter that its
  parent's value would have passed, along with its subsections.
- A read that names `version_id` succeeds when the milestone service is
  unreachable, with `is_current: null`.
- Ids: repeated headings under different parents get distinct path ids;
  duplicate siblings get `-2`; an explicit `id=` replaces the slug for the
  section and its descendants; inserting an unrelated earlier section changes
  no existing id.
- Lookup: full id and unique trailing segments resolve; an ambiguous or
  unknown reference raises with candidates.
- Metadata: parsed only from the first non-blank line after the heading;
  inherited and overridable; malformed pairs reported, never raised; a filter
  on a key excludes sections with no effective value for it.
- Outline and section reads work for the current version and for a named
  superseded version; a version of another artifact is refused.
- Budget: a multi-section read over `max_chars` returns whole sections,
  `truncated: true` and a `remaining` list that, read back, yields the rest
  with nothing lost or repeated; a single over-budget section is returned
  whole with `over_budget: true`.
- Both tools are present on the `main`, `shadow` and `remote` surfaces, and
  the remote surface still has `record_decision` as its only write.
- Against the live Character Compendium (artifact `6f73d3a4`): the outline
  lists 115 sections, and reading every section back by id reproduces the
  body.

Increment 2:

- A query matching one section returns that section's id and a snippet from
  it; artifact order and totals equal the pre-change result for the same
  query.
- Terms split across sections return the artifact with `section: null`.
- With `meta`, an artifact whose only matching section fails the filter is
  not returned.
