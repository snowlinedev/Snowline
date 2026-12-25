/** The v1 kind components (ui-shell.md §4) — the ONLY way anything renders a
 * stat, list, table, thread, or document in the shell. Platform-native views
 * consume these exactly as registered plugin contributions do (phase 2), so
 * density and accessibility hold everywhere by construction.
 *
 * `RegisteredKind` (bottom of file) is the phase-2 entry point: given a
 * plugin's declared `kind` + a `Loadable` of its `/ui-api` response, it maps
 * kind -> component, fails visible on an unknown kind / unsupported contract
 * version (§4.4), and renders an error card on a malformed response — the
 * ONLY code path registered widgets/pages render through. */

import {
  createElement,
  useEffect,
  useId,
  useRef,
  useState,
  type KeyboardEvent,
  type ReactNode,
} from "react";
import { Link, useLocation, useNavigate, useSearchParams } from "react-router-dom";

import {
  fetchScopeSlugs,
  fetchUiData,
  postUiApi,
  UiApiError,
  type PluginStatus,
  type UIAction,
  type UIComposer,
} from "../api";
import { useData, type DataResult, type Loadable } from "../useData";

export function Card(props: {
  title?: string;
  children: ReactNode;
  /** Heading level for the card's title. Default 2 — the level below Layout's
   * page h1. A card nested under a heading of its own (Today's band headings,
   * dashboard-ia.md §5) passes 3 so the document outline mirrors the nesting
   * instead of flattening it (and never skips a level, which axe's
   * heading-order rule flags). */
  headingLevel?: 2 | 3;
}) {
  return (
    <section className="card">
      {props.title &&
        createElement(
          `h${props.headingLevel ?? 2}`,
          { className: "card-title" },
          props.title,
        )}
      {props.children}
    </section>
  );
}

/* ---- kind: stat ---------------------------------------------------------- */

export function Stat(props: {
  value: string | number;
  label?: string;
  delta?: string | number;
  intent?: "good" | "bad" | "neutral" | string;
}) {
  return (
    <div className="stat">
      <div className="stat-value">{props.value}</div>
      {props.label && <div className="stat-label">{props.label}</div>}
      {props.delta != null && (
        <div className={`stat-delta intent-${props.intent ?? "neutral"}`}>
          {props.delta}
        </div>
      )}
    </div>
  );
}

/* ---- kind: list ---------------------------------------------------------- */

export type ListItem = {
  text: string;
  href?: string;
  meta?: ReactNode;
  intent?: "good" | "bad" | "neutral" | string;
};

export function KindList(props: { items: ListItem[]; empty?: string }) {
  if (props.items.length === 0) {
    return <p className="state-note">{props.empty ?? "Nothing here."}</p>;
  }
  return (
    <ul className="kind-list">
      {props.items.map((item, i) => (
        <li key={i}>
          {/* intent is a decoration alongside the text label, never a
           * color-only signal (ACCESSIBILITY.md 1.4.1). */}
          {item.intent && (
            <span className={`dot intent-${item.intent}`} aria-hidden="true" />
          )}
          {item.href ? <Link to={item.href}>{item.text}</Link> : item.text}
          {item.meta != null && <span className="meta">{item.meta}</span>}
        </li>
      ))}
    </ul>
  );
}

/* ---- kind: table --------------------------------------------------------- */

export type Column = { key: string; label: string };
export type Row = { cells: Record<string, ReactNode>; href?: string };

export function KindTable(props: {
  columns: Column[];
  rows: Row[];
  caption: string; // screen-reader table name; visually the card title serves
  empty?: string;
}) {
  if (props.rows.length === 0) {
    return <p className="state-note">{props.empty ?? "Nothing here."}</p>;
  }
  return (
    // Wide tables scroll inside their own container (reflow, 1.4.10): the
    // page never scrolls horizontally; the data table may. Below 640px the
    // rows stack instead (each cell a labeled line via data-label) — the
    // explicit table roles keep table semantics for AT when that display
    // change strips the implicit ones.
    <div className="table-scroll">
      <table className="kind-table" role="table">
        <caption className="sr-only">{props.caption}</caption>
        <thead role="rowgroup">
          <tr role="row">
            {props.columns.map((c) => (
              <th key={c.key} scope="col" role="columnheader">
                {c.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody role="rowgroup">
          {props.rows.map((row, i) => (
            <tr key={i} role="row">
              {props.columns.map((c, j) => (
                <td key={c.key} role="cell" data-label={c.label}>
                  {j === 0 && row.href ? (
                    <Link to={row.href}>{row.cells[c.key]}</Link>
                  ) : (
                    row.cells[c.key]
                  )}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/* ---- status chip: dot + label, never color alone ------------------------- */

export function StatusChip(props: { status: PluginStatus }) {
  return (
    <span className={`chip ${props.status}`}>
      <span className="dot" aria-hidden="true" />
      {props.status}
    </span>
  );
}

/** A plugin's status chip plus, while `degraded`, its self-reported reason as
 * visible text (issue #241) — the reason is the actionable part. */
export function PluginStatusCell(props: {
  status: PluginStatus;
  reason?: string | null;
}) {
  return (
    <span className="plugin-status">
      <StatusChip status={props.status} />
      {props.status === "degraded" && props.reason && (
        <span className="degraded-reason">{props.reason}</span>
      )}
    </span>
  );
}

/* ---- loading/error states ------------------------------------------------ */

export function StateNote(props: {
  children: ReactNode;
  error?: boolean;
  /** Optional element id so other controls can point at the note (e.g. the
   * thread composer's disabled reason via `aria-describedby`). */
  id?: string;
  /** Extra class(es) appended after the state-note base classes. */
  className?: string;
}) {
  // Both arms are STATUS MESSAGES (WCAG 4.1.3): announced without moving
  // focus — errors assertively, loading/empty politely.
  const base = props.error ? "state-note state-error" : "state-note";
  return (
    <p
      id={props.id}
      className={props.className ? `${base} ${props.className}` : base}
      role={props.error ? "alert" : "status"}
    >
      {props.children}
    </p>
  );
}

/** The shared renderer for a Loadable's non-ready states (null when ready —
 * the caller renders its kind component). */
export function PendingNote(props: { loadable: Loadable<unknown> }) {
  if (props.loadable.state === "ready") return null;
  return props.loadable.state === "loading" ? (
    <StateNote>Loading…</StateNote>
  ) : (
    <StateNote error>Failed to load: {props.loadable.message}</StateNote>
  );
}

/** A Card over a Loadable: the ready branch renders `children(data)`, any
 * other state renders the PendingNote — the guard-then-render shape
 * RegisteredKind already follows, extracted because the inline ternary was
 * being copied per card (four times in Section.tsx alone). One place to
 * change the loading treatment for every card-shaped fetch. */
export function LoadableCard<T>(props: {
  title?: string;
  headingLevel?: 2 | 3;
  loadable: Loadable<T>;
  children: (data: T) => ReactNode;
}) {
  return (
    <Card title={props.title} headingLevel={props.headingLevel}>
      {props.loadable.state === "ready" ? (
        props.children(props.loadable.data)
      ) : (
        <PendingNote loadable={props.loadable} />
      )}
    </Card>
  );
}

/* ---- markdown: a tiny SAFE subset renderer --------------------------------
 *
 * Plugin data is "trusted-ish" (§4.4 rationale) but the shell must not be an
 * XSS vector, so this NEVER uses dangerouslySetInnerHTML: every run of
 * plugin-supplied text becomes a React text child, and React always escapes
 * text children — a literal "<script>" in markdown source can only ever
 * render as the text "<script>", never as a DOM element. That property holds
 * regardless of how much of the tokenizer below is right or wrong, which is
 * the point: the sanitizer is "never build an element from a string", not
 * "get the tokenizer correct."
 *
 * Deliberately no markdown dependency: thread/document content (shadow
 * discussion turns, branch notes) is short-form authored text, not a document
 * editor's worth of syntax, so a ~60-line subset (paragraphs, #-headings,
 * bold/italic/code, [text](url) links, -/1. lists) covers it without adding a
 * bundle/security-surface for parsing full CommonMark. */

function safeHref(href: string): string | undefined {
  // Deliberately narrow: relative paths, in-page anchors, and http(s) links.
  // Everything else (javascript:, data:, mailto: oddities, etc.) is dropped —
  // the link text still renders, just not as a clickable href.
  if (href.startsWith("/") || href.startsWith("#") || /^https?:\/\//i.test(href)) {
    return href;
  }
  return undefined;
}

const INLINE_RE =
  /`([^`]+)`|\[([^\]]+)\]\(([^)\s]+)\)|\*\*([^*]+)\*\*|\*([^*]+)\*|_([^_]+)_/g;

function renderInline(text: string, keyPrefix: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  let last = 0;
  let i = 0;
  INLINE_RE.lastIndex = 0;
  let m: RegExpExecArray | null;
  while ((m = INLINE_RE.exec(text))) {
    if (m.index > last) nodes.push(text.slice(last, m.index));
    const key = `${keyPrefix}-${i++}`;
    if (m[1] !== undefined) {
      nodes.push(<code key={key}>{m[1]}</code>);
    } else if (m[2] !== undefined) {
      const href = safeHref(m[3]);
      nodes.push(
        href ? (
          <a key={key} href={href}>
            {m[2]}
          </a>
        ) : (
          m[2]
        ),
      );
    } else if (m[4] !== undefined) {
      nodes.push(<strong key={key}>{m[4]}</strong>);
    } else {
      nodes.push(<em key={key}>{m[5] ?? m[6]}</em>);
    }
    last = INLINE_RE.lastIndex;
  }
  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}

// Offset so a plugin's markdown heading can never outrank — or, just as
// importantly, SKIP a level below — the container's own heading: Layout's
// page title is h1, Thread/Document's own title (below) is h2, so the first
// markdown heading level starts at h3 (axe's heading-order rule flags any
// skipped level in rendered order, not just outranking).
const HEADING_TAGS = ["h3", "h4", "h5", "h6", "h6", "h6"] as const;

/** Renders a markdown STRING as safe React elements — see the file-level
 * comment above for the sanitization argument. Block grammar: blank-line
 * separated paragraphs; `#`..`######` headings (offset to h3..h6, see above);
 * `-`/`*` or `1.`/`1)` lists; everything else is a paragraph with inline
 * formatting. */
export function Markdown(props: { text: string }) {
  const lines = props.text.replace(/\r\n/g, "\n").split("\n");
  const blocks: ReactNode[] = [];
  let para: string[] = [];
  let list: { ordered: boolean; items: string[] } | null = null;
  let key = 0;

  const flushPara = () => {
    if (para.length === 0) return;
    const id = key++;
    blocks.push(<p key={`p-${id}`}>{renderInline(para.join(" "), `p-${id}`)}</p>);
    para = [];
  };
  const flushList = () => {
    if (!list) return;
    const id = key++;
    const items = list.items;
    blocks.push(
      list.ordered ? (
        <ol key={`l-${id}`}>
          {items.map((item, i) => (
            <li key={i}>{renderInline(item, `l-${id}-${i}`)}</li>
          ))}
        </ol>
      ) : (
        <ul key={`l-${id}`}>
          {items.map((item, i) => (
            <li key={i}>{renderInline(item, `l-${id}-${i}`)}</li>
          ))}
        </ul>
      ),
    );
    list = null;
  };

  for (const rawLine of lines) {
    const line = rawLine.trim();
    if (line === "") {
      flushPara();
      flushList();
      continue;
    }
    const heading = /^(#{1,6})\s+(.*)$/.exec(line);
    if (heading) {
      flushPara();
      flushList();
      const id = key++;
      const tag = HEADING_TAGS[heading[1].length - 1];
      blocks.push(createElement(tag, { key: `h-${id}` }, renderInline(heading[2], `h-${id}`)));
      continue;
    }
    const ordered = /^\d+[.)]\s+(.*)$/.exec(line);
    const unordered = /^[-*]\s+(.*)$/.exec(line);
    if (ordered || unordered) {
      flushPara();
      const isOrdered = !!ordered;
      const content = (ordered ?? unordered)![1];
      if (!list || list.ordered !== isOrdered) {
        flushList();
        list = { ordered: isOrdered, items: [] };
      }
      list.items.push(content);
      continue;
    }
    flushList();
    para.push(line);
  }
  flushPara();
  flushList();

  return <div className="markdown">{blocks}</div>;
}

/* ---- kind: thread ---------------------------------------------------------
 * The shadow discussion view (ui-shell.md §4.2): ordered authored markdown
 * nodes, each with an author/kind/timestamp header line and optional
 * citations. */

export type ThreadNode = {
  author: string;
  kind: string;
  markdown: string;
  at: string;
  citations?: unknown[];
};

/** The `thread` page's composer (shadow-conversations.md §4): the templated
 * plugin/path pair the shell POSTs to, plus the declaration's placeholder and
 * the `flags` value that greys it off. Assembled by `PluginPage`/
 * `RegisteredKind` from the registered `UIComposer` + the route params
 * already templated into `data`, exactly like the page's own data path. */
export type ThreadComposerConfig = {
  plugin: string;
  path: string;
  placeholder?: string;
  disabledWhen?: string;
};

/** Maps a composer POST failure to the spec's fixed user-facing copy
 * (shadow-conversations.md §4): 409 archived and 503 down-plugin get fixed,
 * reassuring copy; everything else (422/413 body-shape, network failure)
 * surfaces the server's own message verbatim — fail-visible, never a bare
 * status code. */
// ONE copy of the archived sentence: the pre-disabled reason note and the 409
// error path must say the same thing (two surfaces of one state).
const ARCHIVED_COPY = "This branch is archived — read-only.";

/** The greyed-composer reason. `disabled_when` is a MACHINE flag name
 * (manifest.py: "the plugin owns the semantics"), never display copy — the
 * known flag maps to its sentence and anything else gets neutral copy rather
 * than leaking the raw token into the UI. */
function composerDisabledReason(disabledWhen: string | undefined): string {
  if (disabledWhen === undefined || disabledWhen === "archived") {
    return ARCHIVED_COPY;
  }
  return "Read-only — this thread is not accepting new messages.";
}

function composerErrorMessage(err: unknown): string {
  if (err instanceof UiApiError) {
    if (err.status === 409) return ARCHIVED_COPY;
    if (err.status === 503) return "This plugin is currently down — try again shortly.";
    return err.message;
  }
  return err instanceof Error ? err.message : String(err);
}

/** The thread-foot composer (shadow-conversations.md §4): a labelled markdown
 * textarea + Send. Send POSTs `{ markdown }` through the `/ui-api` proxy,
 * disables while in flight, and on success clears the box and asks the
 * thread to refetch (no optimistic append — one source of truth). Errors
 * render as an inline, dismissible, assertive (`role="alert"`) note rather
 * than vanishing silently. `disabled` (the branch's `flags` matching
 * `disabledWhen`) greys the whole control off with a visible reason,
 * announced via the native `disabled` attribute + `aria-describedby`. */
function ThreadComposer(props: {
  composer: ThreadComposerConfig;
  disabled: boolean;
  onSent?: () => void;
}) {
  const [value, setValue] = useState("");
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const id = useId();
  const reasonId = `${id}-reason`;
  const controlsDisabled = props.disabled || sending;
  // Ref latch, not state: two events in one tick (keydown burst + click)
  // both read a stale `sending === false` before React commits, so the state
  // flag alone can double-POST. The ref flips synchronously.
  const inflight = useRef(false);
  // Liveness: a send resolving after unmount (or after the route re-bound
  // this composer to a DIFFERENT branch) must not clear the new branch's
  // draft or trigger its refetch.
  const boundPath = useRef(props.composer.path);
  boundPath.current = props.composer.path;
  useEffect(() => {
    return () => {
      boundPath.current = null as unknown as string;
    };
  }, []);

  const send = () => {
    const markdown = value.trim();
    if (!markdown || controlsDisabled || inflight.current) return;
    inflight.current = true;
    const sentFor = props.composer.path;
    setSending(true);
    const stillLive = () => boundPath.current === sentFor;
    postUiApi(props.composer.plugin, props.composer.path, { markdown }).then(
      () => {
        inflight.current = false;
        if (!stillLive()) return;
        setSending(false);
        setError(null);
        setValue("");
        props.onSent?.();
      },
      (err) => {
        inflight.current = false;
        if (!stillLive()) return;
        setSending(false);
        setError(composerErrorMessage(err));
      },
    );
  };

  const onKeyDown = (e: KeyboardEvent<HTMLTextAreaElement>) => {
    // Cmd/Ctrl+Enter submits; plain Enter falls through to the textarea's
    // native newline-insertion behavior (shadow-conversations.md §4).
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      e.preventDefault();
      send();
    }
  };

  return (
    <div className="thread-composer">
      {props.disabled && (
        <StateNote id={reasonId} className="thread-composer-reason">
          {composerDisabledReason(props.composer.disabledWhen)}
        </StateNote>
      )}
      {error != null && (
        <div className="thread-composer-error">
          <StateNote error>{error}</StateNote>
          <button type="button" onClick={() => setError(null)}>
            Dismiss
          </button>
        </div>
      )}
      <label className="thread-composer-label" htmlFor={id}>
        Reply
      </label>
      <textarea
        id={id}
        className="thread-composer-input"
        value={value}
        placeholder={props.composer.placeholder}
        disabled={controlsDisabled}
        aria-describedby={props.disabled ? reasonId : undefined}
        onChange={(e) => setValue(e.target.value)}
        onKeyDown={onKeyDown}
      />
      <div className="thread-composer-actions">
        <button
          type="button"
          disabled={controlsDisabled || value.trim() === ""}
          onClick={send}
        >
          {sending ? "Sending…" : "Send"}
        </button>
      </div>
    </div>
  );
}

export function Thread(props: {
  title: string;
  meta?: ReactNode;
  nodes: ThreadNode[];
  flags?: string[];
  composer?: ThreadComposerConfig;
  onComposerSent?: () => void;
}) {
  const archived =
    props.composer?.disabledWhen != null &&
    (props.flags ?? []).includes(props.composer.disabledWhen);
  return (
    <div className="thread">
      {/* h2: the next level below Layout's own page h1 (heading-order,
       * WCAG 1.3.1/axe) — the page never titles its wrapping Card, so this
       * is the first heading after the page title. */}
      <h2 className="thread-title">{props.title}</h2>
      {props.meta != null && <div className="thread-meta meta">{props.meta}</div>}
      {props.nodes.length === 0 ? (
        <p className="state-note">Nothing here.</p>
      ) : (
        <ol className="thread-nodes">
          {props.nodes.map((node, i) => (
            <li key={i} className="thread-node">
              <div className="thread-node-header">
                <span className="thread-node-author">{node.author}</span>
                <span className="thread-node-kind">{node.kind}</span>
                <time className="thread-node-at" dateTime={node.at}>
                  {node.at}
                </time>
              </div>
              <Markdown text={node.markdown} />
              {node.citations != null && node.citations.length > 0 && (
                <p className="thread-node-citations meta">
                  {node.citations.map((c) => String(c)).join(", ")}
                </p>
              )}
            </li>
          ))}
        </ol>
      )}
      {props.composer && (
        <ThreadComposer
          composer={props.composer}
          disabled={archived}
          onSent={props.onComposerSent}
        />
      )}
    </div>
  );
}

/* ---- kind: document -------------------------------------------------------
 * A rendered markdown document with a title and optional metadata (e.g.
 * branch narrative notes), plus an optional append-only `notes` list (e.g.
 * notes added to a pm work item after the fact, ui-shell.md §4.2).
 *
 * Note bodies are PLAIN TEXT, never markdown and never HTML: each body is one
 * React text child (escaped by construction) in a `white-space: pre-wrap`
 * block, so the author's line breaks and indentation survive and a `#` or a
 * `<b>` is shown literally. An absent or empty `notes` renders nothing, which
 * is what a plugin that predates the field gets. */

export type DocumentNote = { id?: string; author?: string | null; at: string; body: string };

function DocumentNotes(props: { notes: DocumentNote[]; total?: number }) {
  const headingId = useId();
  const shown = props.notes.length;
  const older = props.total != null && props.total > shown ? props.total : null;
  return (
    <section className="document-notes" aria-labelledby={headingId}>
      {/* h3: the Document title is the h2 (heading-order). */}
      <h3 id={headingId} className="document-notes-title">
        Notes
      </h3>
      {older != null && (
        <p className="document-notes-count meta">
          Showing the newest {shown} of {older} notes.
        </p>
      )}
      <ol className="document-notes-list">
        {props.notes.map((note, i) => (
          <li key={note.id ?? i} className="document-note">
            <div className="document-note-header">
              <span className="document-note-author">
                {note.author != null && note.author !== "" ? note.author : "No author given"}
              </span>
              <time className="document-note-at" dateTime={note.at}>
                {note.at}
              </time>
            </div>
            <p className="document-note-body">{note.body}</p>
          </li>
        ))}
      </ol>
    </section>
  );
}

export function Document(props: {
  title: string;
  markdown: string;
  meta?: ReactNode;
  notes?: DocumentNote[];
  notesTotal?: number;
}) {
  return (
    <div className="document">
      <h2 className="document-title">{props.title}</h2>
      {props.meta != null && <div className="document-meta meta">{props.meta}</div>}
      <Markdown text={props.markdown} />
      {props.notes != null && props.notes.length > 0 && (
        <DocumentNotes notes={props.notes} total={props.notesTotal} />
      )}
    </div>
  );
}

/* ---- kind: board ----------------------------------------------------------
 * A hierarchical, collapsible, read-only tree (ui-shell.md §4.2a): the pm
 * roadmap's initiative → phase → item nesting, per-node status badges + small
 * progress indicators, and a couple of client-side view toggles (group-by,
 * show/hide facets) that must NOT round-trip the network on every click.
 *
 * This is the ONE kind where the shell keeps a small amount of client-side
 * view state (which facets are hidden, flat vs grouped) over one
 * already-fetched payload — a deliberate, narrow exception (§4.2a), not a
 * precedent for shell-side business logic. That view state lives in the
 * ROUTE'S QUERY STRING (see BOARD_*_PARAM below), so it survives a refresh and
 * deep-links. The shell does not know what "org"
 * or "stale" MEAN: it groups nodes by a `group_by.key` the plugin names and
 * hides nodes an already-plugin-stamped `facets` boolean flags, the same
 * "plugin computes meaning, shell only renders" split every other kind holds. */

export type BoardBadge = { text: string; intent?: "good" | "bad" | "neutral" | string };
export type BoardProgress = {
  segments?: { status: string }[];
  complete?: number;
  total?: number;
};
export type BoardNode = {
  id: string;
  label: string;
  href?: string;
  kind?: string;
  meta?: ReactNode;
  chip?: string;
  badges?: BoardBadge[];
  annotation?: string;
  progress?: BoardProgress;
  group_key?: string;
  facets?: Record<string, boolean>;
  collapsed_by_default?: boolean;
  children?: BoardNode[];
};
export type BoardGroupBy = { key: string; label: string; flat_label: string };
export type BoardFacet = { key: string; label: string; hidden_by_default?: boolean };
/** The optional dockable side list beside the tree (§4.2a "The drawer"):
 * work that legitimately sits OUTSIDE the hierarchy (the pm roadmap's
 * placement queue), which a tree section would misrepresent as placed.
 * Same `BoardNode` shape, same renderer — just flat, unnumbered, and
 * elsewhere on screen. */
export type BoardDrawer = {
  title: string;
  nodes: BoardNode[];
  empty?: string;
  count_label?: string;
};

// The known progress-segment states; anything else renders in `upcoming`'s
// neutral style rather than erroring (§4.2a: an OPEN string set).
const PROGRESS_STATES = new Set(["complete", "active", "upcoming"]);
function progressClass(status: unknown): string {
  return typeof status === "string" && PROGRESS_STATES.has(status)
    ? status
    : "upcoming";
}

/** A node's `progress` (§4.2a): a small dot row of per-phase-like segment
 * statuses PLUS a `complete`/`total` count. The dots are decoration
 * (aria-hidden — an unknown status is neutral, not an error); the count text
 * is the real signal, the same "never color-only" rule badges follow. The
 * count text always renders when progress is present so the dots are never the
 * only thing shown. */
function BoardProgressRow(props: { progress: BoardProgress }) {
  const segments = Array.isArray(props.progress.segments)
    ? props.progress.segments
    : [];
  const total =
    typeof props.progress.total === "number" ? props.progress.total : segments.length;
  const complete =
    typeof props.progress.complete === "number"
      ? props.progress.complete
      : segments.filter((s) => progressClass(s?.status) === "complete").length;
  return (
    <div className="board-progress">
      {segments.length > 0 && (
        <span className="board-progress-dots" aria-hidden="true">
          {segments.map((s, i) => (
            <span key={i} className={`board-seg board-seg-${progressClass(s?.status)}`} />
          ))}
        </span>
      )}
      <span className="board-progress-text meta">
        {complete}/{total}
      </span>
    </div>
  );
}

/** One node in the tree, rendered recursively. Expand/collapse is LOCAL state
 * (per node, keyed by `node.id` so it survives filter toggles) — a real
 * `<button aria-expanded>` (keyboard-operable, matching PageAction's pattern),
 * never a div onClick. The subtree is always in the DOM and toggled with the
 * `hidden` attribute (§4.2a: "purely a CSS/DOM state change — no refetch"),
 * which keeps the button's `aria-controls` idref valid and drops collapsed
 * children from the a11y tree. Only TOP-LEVEL nodes are numbered (`index`);
 * children render in an unnumbered nested list. */
function BoardNodeRow(props: { plugin: string; node: BoardNode; index?: number }) {
  const { node } = props;
  const children = Array.isArray(node.children) ? node.children : [];
  const hasChildren = children.length > 0;
  const [expanded, setExpanded] = useState(!node.collapsed_by_default);
  const childrenId = useId();
  const href = prefixHref(props.plugin, node.href);
  return (
    <li className="board-node">
      <div className="board-row">
        {props.index != null && (
          <span className="board-index meta" aria-hidden="true">
            {props.index}.
          </span>
        )}
        {hasChildren && (
          <button
            type="button"
            className="board-toggle"
            aria-expanded={expanded}
            aria-controls={childrenId}
            aria-label={`${expanded ? "Collapse" : "Expand"} ${node.label}`}
            onClick={() => setExpanded((v) => !v)}
          >
            <span className="board-toggle-icon" aria-hidden="true">
              {expanded ? "▾" : "▸"}
            </span>
          </button>
        )}
        <div className="board-main">
          <div className="board-label-line">
            {node.chip && <span className="board-chip">{node.chip}</span>}
            {href ? (
              <Link to={href} className="board-label">
                {node.label}
              </Link>
            ) : (
              <span className="board-label">{node.label}</span>
            )}
            {/* Badges: intent is a decoration on the badge's own visible text,
             * never a color-only signal (ACCESSIBILITY.md 1.4.1). Guarded with
             * Array.isArray (not just a null check) — a plugin's `badges` can
             * be present but malformed, and validateBoardNodes only checks
             * `id`/`label` per node, same loose posture as every other
             * validator, so a non-array value must degrade here rather than
             * throw. */}
            {(Array.isArray(node.badges) ? node.badges : []).map((b, i) => (
              <span key={i} className={`board-badge intent-${b.intent ?? "neutral"}`}>
                {b.text}
              </span>
            ))}
            {node.meta != null && <span className="meta board-meta">{node.meta}</span>}
          </div>
          {node.annotation && <div className="board-annotation">{node.annotation}</div>}
          {node.progress && <BoardProgressRow progress={node.progress} />}
        </div>
      </div>
      {hasChildren && (
        <ul id={childrenId} className="board-children" hidden={!expanded}>
          {children.map((child) => (
            <BoardNodeRow key={child.id} plugin={props.plugin} node={child} />
          ))}
        </ul>
      )}
    </li>
  );
}

/** Filter nodes RECURSIVELY (§4.2a): drop any node whose OWN facets satisfy a
 * currently-hidden facet key, but keep surviving parents even when every child
 * is filtered out (they render with 0 visible children, never vanish, so the
 * tree's shape stays legible). Never changes which nodes exist server-side —
 * just what's shown. */
function facetFilter(nodes: BoardNode[], hidden: Set<string>): BoardNode[] {
  if (hidden.size === 0) return nodes;
  const kept: BoardNode[] = [];
  for (const n of nodes) {
    const nodeHidden =
      n.facets != null && [...hidden].some((k) => n.facets![k] === true);
    if (nodeHidden) continue;
    kept.push(
      Array.isArray(n.children)
        ? { ...n, children: facetFilter(n.children, hidden) }
        : n,
    );
  }
  return kept;
}

/** Bucket TOP-LEVEL nodes by `node[key]` (§4.2a), preserving first-seen order;
 * a node with no string value for the key falls into "Ungrouped" (so an
 * undeclared `group_by.key` degrades every node into one bucket, never an
 * error). Same node objects, same hrefs — grouping only changes the top-level
 * arrangement. */
function groupNodes(
  nodes: BoardNode[],
  key: string,
): { label: string; nodes: BoardNode[] }[] {
  const order: string[] = [];
  const buckets = new Map<string, BoardNode[]>();
  for (const n of nodes) {
    const raw = (n as Record<string, unknown>)[key];
    const label = typeof raw === "string" && raw !== "" ? raw : "Ungrouped";
    let bucket = buckets.get(label);
    if (!bucket) {
      bucket = [];
      buckets.set(label, bucket);
      order.push(label);
    }
    bucket.push(n);
  }
  return order.map((label) => ({ label, nodes: buckets.get(label)! }));
}

/* Board view state lives in the ROUTE'S QUERY STRING (ui-shell.md §4.2a), not
 * in local component state: the filters survive a refresh, a board URL
 * deep-links a particular view, and back/forward stay sane. The scheme is
 * NON-DEFAULTS ONLY — a facet sitting at its `hidden_by_default` state
 * contributes nothing — so a bare URL stays bare and a plugin later changing a
 * default never silently re-reads an old link as something else:
 *
 *   ?show=stale              facet keys forced VISIBLE (their default is hidden)
 *   ?hide=initiative_only    facet keys forced HIDDEN  (their default is visible)
 *   ?group=1                 the grouped view (Flat is the default, so never written)
 *
 * `show`/`hide` REPEAT for several keys (`?show=a&show=b`) rather than packing
 * a delimited list, which would come back out of `URLSearchParams` percent-
 * encoded (`show=a%2Cb`) and stop being readable. A key naming an UNDECLARED
 * facet matches no toggle and filters nothing — the same silently-degrade
 * posture §4.2a gives an undeclared `group_by.key` — and is left in the URL
 * untouched, since the shell rewrites only the params it owns; the first
 * toggle after that recomputes `show`/`hide` from the declared facets and so
 * normalizes the stray key away. Toggling REPLACES the history entry: view
 * toggles must not fill the back button, while navigation BETWEEN routes still
 * pushes normally. `board` is a PAGE kind (widget kinds are `stat`/`list`
 * only, §4.1), so at most one board owns a route's query string — no
 * namespacing, deliberately. */
const BOARD_SHOW_PARAM = "show";
const BOARD_HIDE_PARAM = "hide";
const BOARD_GROUP_PARAM = "group";
/* The drawer rides the same scheme: `?drawer=open` (overlay) /
 * `?drawer=docked` (side column), and CLOSED — the default — writes nothing,
 * so a bare URL is a closed drawer and a deep link can hand someone the
 * docked layout. Any other value (or a `?drawer=` on a board whose payload
 * declares no drawer) degrades to closed, the same silently-degrade posture
 * an undeclared facet key gets, and the next toggle normalizes it away
 * because `drawer` is a param the shell owns. */
const BOARD_DRAWER_PARAM = "drawer";

/** Closed (default) / overlay / pinned side column. Overlay and docked are
 * both "expanded" as far as the toggle's `aria-expanded` is concerned; they
 * differ only in layout, and the difference is spelled out in the dock
 * button's own visible label (never color or position alone). */
type DrawerState = "closed" | "open" | "docked";

function readDrawerState(params: URLSearchParams): DrawerState {
  const raw = params.get(BOARD_DRAWER_PARAM);
  return raw === "docked" ? "docked" : raw === "open" ? "open" : "closed";
}

function readKeys(params: URLSearchParams, name: string): Set<string> {
  return new Set(params.getAll(name).filter((v) => v !== ""));
}

/** Rewrite one repeated param to exactly `keys` — which for an EMPTY list means
 * the param disappears, the non-defaults-only rule that keeps a default view's
 * URL bare. */
function writeKeys(params: URLSearchParams, name: string, keys: string[]) {
  params.delete(name);
  for (const k of keys) params.append(name, k);
}

/** The `board` kind (ui-shell.md §4.2a). Group-by (Flat / grouped) and
 * per-facet toggles are DERIVED FROM THE URL (see above) and applied to the
 * ALREADY-fetched `nodes` array — no refetch, no `useUiData` change. There is
 * no duplicate copy in `useState`, so a re-render at the same URL (a refresh,
 * a back/forward, a shared link) reproduces exactly the same view. Flat is
 * selected by default; a facet whose `hidden_by_default` is true starts
 * filtering. This is view state in a shareable, stateless URL — NOT a stored
 * per-user preference, which §9 still excludes.
 *
 * The optional `drawer` (§4.2a) rides the same scheme: unplaced work shows
 * BESIDE the tree, as an overlay (`?drawer=open`) or a pinned side column
 * (`?drawer=docked`), closed being the default that writes nothing. */
export function Board(props: {
  plugin: string;
  nodes: BoardNode[];
  groupBy?: BoardGroupBy;
  facets?: BoardFacet[];
  /** §4.2a's optional dockable side list. Absent (the pre-drawer payload every
   * plugin ships until it opts in) renders the board exactly as before, with
   * no toggle and no extra wrapper. */
  drawer?: BoardDrawer;
  empty?: string;
}) {
  // A malformed `facets` (present but not an array — validateBoardData only
  // checks `nodes`, same loose posture as every other kind's validator)
  // degrades to "no facets" here rather than crashing every `.map`/iteration
  // below — the same fail-visible-by-degradation rule `badges` follows.
  const facets = Array.isArray(props.facets) ? props.facets : [];
  const [searchParams, setSearchParams] = useSearchParams();

  // Only DECLARED facets can be toggled, so a `show`/`hide` key naming an
  // undeclared one lands nowhere and filters nothing.
  const forcedShown = readKeys(searchParams, BOARD_SHOW_PARAM);
  const forcedHidden = readKeys(searchParams, BOARD_HIDE_PARAM);
  const hidden = new Set(
    facets
      .filter((f) =>
        f.hidden_by_default ? !forcedShown.has(f.key) : forcedHidden.has(f.key),
      )
      .map((f) => f.key),
  );
  const grouped = searchParams.get(BOARD_GROUP_PARAM) === "1";
  // A `?drawer=` on a board that declares none names nothing, so it reads as
  // closed (and the next toggle drops the stray param).
  const drawer = props.drawer;
  const drawerState: DrawerState = drawer ? readDrawerState(searchParams) : "closed";
  const drawerOpen = drawerState !== "closed";
  const drawerDocked = drawerState === "docked";

  /** Serialize a whole next view onto the current route, keeping every param
   * we don't own. `replace` (never push): a filter toggle is a view change on
   * the page you're already on, not a place to come back to. */
  const writeView = (
    nextHidden: Set<string>,
    nextGrouped: boolean,
    nextDrawer: DrawerState,
  ) => {
    const next = new URLSearchParams(searchParams);
    writeKeys(
      next,
      BOARD_SHOW_PARAM,
      facets.filter((f) => f.hidden_by_default && !nextHidden.has(f.key)).map((f) => f.key),
    );
    writeKeys(
      next,
      BOARD_HIDE_PARAM,
      facets.filter((f) => !f.hidden_by_default && nextHidden.has(f.key)).map((f) => f.key),
    );
    if (nextGrouped) next.set(BOARD_GROUP_PARAM, "1");
    else next.delete(BOARD_GROUP_PARAM);
    // Closed is the default, so it writes NOTHING — the same non-defaults-only
    // rule that keeps a default view's URL bare.
    if (nextDrawer === "closed") next.delete(BOARD_DRAWER_PARAM);
    else next.set(BOARD_DRAWER_PARAM, nextDrawer);
    setSearchParams(next, { replace: true });
  };
  const toggleFacet = (key: string) => {
    const next = new Set(hidden);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    writeView(next, grouped, drawerState);
  };
  const setGrouped = (g: boolean) => writeView(hidden, g, drawerState);
  const setDrawerState = (s: DrawerState) => writeView(hidden, grouped, s);
  const visible = facetFilter(props.nodes, hidden);

  /* The drawer's own nodes run through the SAME facet filter as the tree
   * (§4.2a: "the declared facets[] toggles apply to drawer nodes EXACTLY as to
   * tree nodes"), so `?hide=…` filters both and the toggle's count moves with
   * the toggles. `group_by` deliberately does NOT apply: the drawer is flat by
   * construction — it is the list of things that have no place in the
   * hierarchy yet. `nodes` is Array.isArray-guarded even though
   * validateBoardData already rejects a non-array, because `Board` is exported
   * and a platform-native caller doesn't go through that validator. */
  const drawerNodes = Array.isArray(drawer?.nodes) ? drawer!.nodes : [];
  const visibleDrawerNodes = facetFilter(drawerNodes, hidden);

  const panelRef = useRef<HTMLElement | null>(null);
  const toggleRef = useRef<HTMLButtonElement | null>(null);
  const panelId = useId();
  const drawerHeadingId = useId();

  /* Focus follows the OPEN⇄CLOSED transition and nothing else: into the panel
   * when it opens, back to the toggle when it closes. Initialized to the
   * CURRENT state so a deep-linked `?drawer=docked` renders docked WITHOUT
   * stealing focus on first paint (focus on load is a defect, not a feature),
   * and dock/undock moves no focus — it is already on the button whose label
   * just flipped, which must stay put so the change is the only thing that
   * happened. */
  const wasOpen = useRef(drawerOpen);
  useEffect(() => {
    if (wasOpen.current === drawerOpen) return;
    wasOpen.current = drawerOpen;
    if (drawerOpen) panelRef.current?.focus();
    else toggleRef.current?.focus();
  }, [drawerOpen]);

  /* Escape closes the OVERLAY only — docked is a layout the user chose, not a
   * transient thing covering their content, so dismissing it on a stray
   * Escape would be surprising. A document-level listener (rather than the
   * panel's own onKeyDown) so Escape still works after tabbing out of the
   * panel into the tree the overlay sits over. The handler goes through a ref
   * so the listener is registered once per open/closed transition instead of
   * on every render that rebuilds the closure. */
  const closeDrawer = () => setDrawerState("closed");
  const closeRef = useRef(closeDrawer);
  closeRef.current = closeDrawer;
  useEffect(() => {
    if (drawerState !== "open") return;
    const onKeyDown = (e: DocumentEventMap["keydown"]) => {
      if (e.key === "Escape") closeRef.current();
    };
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, [drawerState]);

  const tree =
    props.groupBy && grouped ? (
      <div className="board-groups">
        {groupNodes(visible, props.groupBy.key).map((g) => (
          <section key={g.label} className="board-group">
            {/* h2: the first heading below Layout's page h1 (the page's Card is
             * untitled), so no heading level is skipped (axe heading-order). */}
            <h2 className="board-group-heading">{g.label}</h2>
            <ol className="board-top">
              {g.nodes.map((n, i) => (
                <BoardNodeRow key={n.id} plugin={props.plugin} node={n} index={i + 1} />
              ))}
            </ol>
          </section>
        ))}
      </div>
    ) : (
      <ol className="board-top">
        {visible.map((n, i) => (
          <BoardNodeRow key={n.id} plugin={props.plugin} node={n} index={i + 1} />
        ))}
      </ol>
    );

  const content =
    props.nodes.length === 0 ? (
      <p className="state-note">{props.empty ?? "Nothing here."}</p>
    ) : visible.length === 0 ? (
      // Distinct from the true-empty case above: nodes exist, but the
      // active facet toggles filtered every one of them out — a blank
      // render here (checking props.nodes.length alone) would be
      // indistinguishable from a broken page.
      <p className="state-note">Nothing matches the current filters.</p>
    ) : (
      tree
    );

  /* The drawer panel stays MOUNTED and is toggled with the `hidden` attribute,
   * exactly as a collapsed subtree is: that keeps the toggle's `aria-controls`
   * idref pointing at a real element in every state, and `hidden` drops the
   * closed panel out of layout AND the a11y tree. A `<section>` with
   * `aria-labelledby` its own heading is the labelled region §4.2a asks for;
   * `tabIndex={-1}` makes it a programmatic focus target without putting it in
   * the tab order. Deliberately NOT a modal dialog — the board behind it stays
   * readable and operable, which is the whole point of a dockable side list. */
  const panel = drawer && (
    <section
      id={panelId}
      ref={panelRef}
      className={`board-drawer board-drawer-${drawerDocked ? "docked" : "overlay"}`}
      aria-labelledby={drawerHeadingId}
      tabIndex={-1}
      hidden={!drawerOpen}
    >
      <div className="board-drawer-head">
        {/* h2: same level as a group heading — the first level below Layout's
         * page h1, so no level is skipped (axe heading-order). */}
        <h2 id={drawerHeadingId} className="board-drawer-title">
          {drawer.title}
        </h2>
        <div className="board-drawer-head-controls">
          {/* Dock/undock: the LABEL carries the state (never color or position
           * alone), so pressing it says what will happen and reading it says
           * where you are. */}
          <button
            type="button"
            className="board-drawer-btn"
            onClick={() => setDrawerState(drawerDocked ? "open" : "docked")}
          >
            {drawerDocked ? "Undock" : "Dock"}
          </button>
          <button type="button" className="board-drawer-btn" onClick={closeDrawer}>
            Close
          </button>
        </div>
      </div>
      {drawerNodes.length === 0 ? (
        <p className="state-note">{drawer.empty ?? "Nothing here."}</p>
      ) : visibleDrawerNodes.length === 0 ? (
        <p className="state-note">Nothing matches the current filters.</p>
      ) : (
        // A plain <ul>, NOT the tree's numbered <ol>: the tree's 1-based index
        // means "the plugin's roadmap order" and drawer order is not roadmap
        // order, so numbering here would assert an ordering the payload never
        // claimed (§4.2a).
        <ul className="board-drawer-nodes">
          {visibleDrawerNodes.map((n) => (
            <BoardNodeRow key={n.id} plugin={props.plugin} node={n} />
          ))}
        </ul>
      )}
    </section>
  );

  return (
    <div className={drawerDocked ? "board board-docked" : "board"}>
      {(props.groupBy || facets.length > 0 || drawer) && (
        <div className="board-controls">
          {props.groupBy && (
            <div className="board-control-group" role="group" aria-label="Grouping">
              {/* Radio-style: aria-pressed carries the selection, the label
               * carries the meaning — never color-only. Flat is default. */}
              <button
                type="button"
                className="board-view-btn"
                aria-pressed={!grouped}
                onClick={() => setGrouped(false)}
              >
                {props.groupBy.flat_label}
              </button>
              <button
                type="button"
                className="board-view-btn"
                aria-pressed={grouped}
                onClick={() => setGrouped(true)}
              >
                {props.groupBy.label}
              </button>
            </div>
          )}
          {facets.length > 0 && (
            <div className="board-control-group" role="group" aria-label="Filters">
              {facets.map((f) => (
                <button
                  key={f.key}
                  type="button"
                  className="board-facet-btn"
                  aria-pressed={hidden.has(f.key)}
                  onClick={() => toggleFacet(f.key)}
                >
                  {f.label}
                </button>
              ))}
            </div>
          )}
          {drawer && (
            /* The drawer toggle sits in the SAME control row as group-by and
             * the facets (§4.2a: "beside the group-by/facet controls"). Its
             * whole label is ONE template-literal text child — title, count,
             * and the plugin's `count_label` — so the accessible name is
             * exactly the visible text with no JSX whitespace surprises
             * between sibling spans (the same reason UnsupportedKindCard
             * builds its copy that way). The count is of VISIBLE drawer nodes,
             * so it tracks the facet toggles. */
            <button
              type="button"
              ref={toggleRef}
              className="board-drawer-toggle"
              aria-expanded={drawerOpen}
              aria-controls={panelId}
              onClick={() => setDrawerState(drawerOpen ? "closed" : "open")}
            >
              {`${drawer.title} · ${visibleDrawerNodes.length}${
                drawer.count_label ? ` ${drawer.count_label}` : ""
              }`}
            </button>
          )}
        </div>
      )}
      {drawer ? (
        <div className="board-body">
          <div className="board-tree">{content}</div>
          {panel}
        </div>
      ) : (
        // No drawer declared: no wrapper, no toggle — byte-for-byte the
        // pre-drawer render.
        content
      )}
    </div>
  );
}

/* ---- registered-contribution dispatch (ui-shell.md §4.4 fail-visible) ----- */

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === "object" && v !== null && !Array.isArray(v);
}

const KNOWN_KINDS = new Set(["stat", "list", "table", "thread", "document", "board"]);

/** The kinds a WIDGET slot may render (§4.1: widget kinds are stat/list —
 * everything else is a page kind). Enforced at dispatch, not just documented:
 * a widget declaring a page kind (e.g. "board") fails visible via
 * UnsupportedKindCard instead of silently rendering — which for "board"
 * would also mint a second owner of the route's query string (§4.2a's
 * one-board-per-route premise). */
export const WIDGET_ONLY_KINDS: ReadonlySet<string> = new Set(["stat", "list"]);

function validateStat(d: unknown) {
  if (!isRecord(d)) return null;
  if (typeof d.value !== "string" && typeof d.value !== "number") return null;
  if (d.label !== undefined && typeof d.label !== "string") return null;
  return d as {
    value: string | number;
    label?: string;
    delta?: string | number;
    intent?: string;
  };
}

function validateListData(d: unknown) {
  if (!isRecord(d) || !Array.isArray(d.items)) return null;
  for (const item of d.items) {
    if (!isRecord(item) || typeof item.text !== "string") return null;
  }
  return d as { items: ListItem[]; empty?: string };
}

function validateTableData(d: unknown) {
  if (!isRecord(d) || !Array.isArray(d.columns) || !Array.isArray(d.rows)) return null;
  for (const c of d.columns) {
    if (!isRecord(c) || typeof c.key !== "string" || typeof c.label !== "string") {
      return null;
    }
  }
  for (const r of d.rows) {
    if (!isRecord(r) || !isRecord(r.cells)) return null;
  }
  return d as { columns: Column[]; rows: Row[]; empty?: string };
}

function validateThreadData(d: unknown) {
  if (!isRecord(d) || typeof d.title !== "string" || !Array.isArray(d.nodes)) {
    return null;
  }
  for (const n of d.nodes) {
    if (
      !isRecord(n) ||
      typeof n.author !== "string" ||
      typeof n.kind !== "string" ||
      typeof n.markdown !== "string" ||
      typeof n.at !== "string"
    ) {
      return null;
    }
  }
  // `flags` is optional (shadow-conversations.md §5: present only when the
  // branch carries a status flag the composer's `disabled_when` keys on) but
  // malformed content still fails visible rather than being coerced.
  if (
    d.flags !== undefined &&
    (!Array.isArray(d.flags) || d.flags.some((f) => typeof f !== "string"))
  ) {
    return null;
  }
  return d as { title: string; meta?: ReactNode; nodes: ThreadNode[]; flags?: string[] };
}

function validateDocumentData(d: unknown) {
  if (!isRecord(d) || typeof d.title !== "string" || typeof d.markdown !== "string") {
    return null;
  }
  // `notes` / `notes_total` are optional (ui-shell.md §4.2): ABSENT means no
  // notes — what a plugin that predates them sends. PRESENT but wrong-shaped
  // fails visible, like every other kind's optional fields, rather than being
  // coerced into something the renderer would crash on.
  if (d.notes !== undefined) {
    if (!Array.isArray(d.notes)) return null;
    for (const n of d.notes) {
      if (
        !isRecord(n) ||
        typeof n.body !== "string" ||
        typeof n.at !== "string" ||
        (n.author !== undefined && n.author !== null && typeof n.author !== "string") ||
        (n.id !== undefined && typeof n.id !== "string")
      ) {
        return null;
      }
    }
  }
  if (d.notes_total !== undefined && typeof d.notes_total !== "number") return null;
  return d as {
    title: string;
    markdown: string;
    meta?: ReactNode;
    notes?: DocumentNote[];
    notes_total?: number;
  };
}

/** Minimal, recursive shape check (§4.2a fail-visible): `nodes` must be an
 * array, and every node — including nested `children` — must carry a string
 * `id` and `label`. Most other fields are untyped beyond "don't crash" (the
 * shell renders what it gets), but `badges`/`facets`, when PRESENT, are
 * type-checked and REJECTED (not silently coerced) on a bad shape — same
 * "malformed content fails visible rather than being coerced" rule
 * `validateThreadData` already applies to `flags`, because a `.map`/lookup
 * over a wrong-shaped `badges`/`facets` value would otherwise crash the
 * render tree instead of showing the malformed-data card. `children`, when
 * present, must itself be a valid node array. */
function validateBoardNodes(nodes: unknown): boolean {
  if (!Array.isArray(nodes)) return false;
  for (const n of nodes) {
    if (!isRecord(n) || typeof n.id !== "string" || typeof n.label !== "string") {
      return false;
    }
    if (
      n.badges !== undefined &&
      (!Array.isArray(n.badges) ||
        n.badges.some((b) => !isRecord(b) || typeof b.text !== "string"))
    ) {
      return false;
    }
    if (
      n.facets !== undefined &&
      (!isRecord(n.facets) ||
        Object.values(n.facets).some((v) => typeof v !== "boolean"))
    ) {
      return false;
    }
    if (n.children !== undefined && !validateBoardNodes(n.children)) return false;
  }
  return true;
}

function validateBoardData(d: unknown) {
  if (!isRecord(d) || !validateBoardNodes(d.nodes)) return null;
  if (
    d.group_by !== undefined &&
    (!isRecord(d.group_by) ||
      typeof d.group_by.key !== "string" ||
      typeof d.group_by.label !== "string" ||
      typeof d.group_by.flat_label !== "string")
  ) {
    return null;
  }
  if (
    d.facets !== undefined &&
    (!Array.isArray(d.facets) ||
      d.facets.some(
        // An empty key is rejected as malformed (fail-visible): it would
        // round-trip through ?show=/?hide= as a bare param that the read
        // side strips, leaving a toggle permanently stuck instead of loud.
        (f) =>
          !isRecord(f) ||
          typeof f.key !== "string" ||
          f.key === "" ||
          typeof f.label !== "string",
      ))
  ) {
    return null;
  }
  /* The drawer (§4.2a) is held to the SAME bar as the tree by the SAME
   * validator — deliberately extended here rather than given a validator of
   * its own, so a drawer can never be checked by a looser second rule. A
   * malformed drawer fails the WHOLE board visible (§4.4): a board rendered
   * beside a silently-dropped placement queue is precisely the invisible
   * failure the fail-visible posture exists to prevent, and the queue is the
   * half a reader would never know was missing. `title` is required because it
   * is the toggle's only label; `empty`/`count_label` are rejected rather than
   * coerced when present-but-wrong-shaped, the same rule `badges`/`facets`
   * follow. */
  if (d.drawer !== undefined) {
    if (!isRecord(d.drawer)) return null;
    const dr = d.drawer;
    if (typeof dr.title !== "string") return null;
    if (!validateBoardNodes(dr.nodes)) return null;
    if (dr.empty !== undefined && typeof dr.empty !== "string") return null;
    if (dr.count_label !== undefined && typeof dr.count_label !== "string") return null;
  }
  return d as {
    nodes: BoardNode[];
    group_by?: BoardGroupBy;
    facets?: BoardFacet[];
    drawer?: BoardDrawer;
    empty?: string;
  };
}

/** Row/item `href` values are SHELL routes, and a plugin only knows its OWN
 * page namespace (ui-shell.md §3) — so a leading-'/' href from a plugin's
 * data response is treated as plugin-relative and re-prefixed with
 * `/<plugin>` here, mirroring the same `/<plugin>/<route>` namespacing
 * App.tsx applies to registered page routes. A non-'/' href (shouldn't
 * happen; nothing plugin data could legitimately produce) passes through
 * unchanged rather than guessing. */
function prefixHref(plugin: string, href: string | undefined): string | undefined {
  if (href == null) return undefined;
  return href.startsWith("/") ? `/${plugin}${href}` : href;
}

export function UnsupportedKindCard(props: { plugin: string; kind: string }) {
  // A single template-literal child (rather than text/expression children
  // spanning multiple JSX source lines) so the rendered text is exactly the
  // spec's wording (ui-shell.md §4.4) with no JSX whitespace-collapsing
  // surprises.
  return (
    <StateNote>
      {`${props.plugin} offers a view this platform version can't render (kind '${props.kind}')`}
    </StateNote>
  );
}

export function MalformedDataCard(props: { plugin: string; path: string }) {
  return (
    <StateNote error>
      {props.plugin} returned malformed data for {props.path}
    </StateNote>
  );
}

/** Additive `sections` (ui-shell.md §4.2): extra `table` sections rendered
 * under a page's main content, in payload order, with the same table
 * component and validation as the page-level `table` kind. Absent, non-array
 * or empty renders nothing, so pages without it are unchanged. Each section
 * is a labelled region whose title is an h2 (the level below Layout's h1). A
 * malformed section fails visibly in place; the rest still render. */
export function PageSections(props: { plugin: string; path: string; payload: unknown }) {
  const baseId = useId();
  const raw = isRecord(props.payload) ? props.payload.sections : undefined;
  if (!Array.isArray(raw) || raw.length === 0) return null;
  return (
    <>
      {raw.map((sec, i) => {
        const v = isRecord(sec) ? validateTableData(sec) : null;
        if (
          !isRecord(sec) ||
          sec.kind !== "table" ||
          typeof sec.key !== "string" ||
          typeof sec.title !== "string" ||
          !v
        ) {
          return <MalformedDataCard key={i} plugin={props.plugin} path={props.path} />;
        }
        const headingId = `${baseId}-sec-${i}`;
        return (
          <section key={`${sec.key}-${i}`} className="card" aria-labelledby={headingId}>
            <h2 id={headingId} className="card-title">
              {sec.title}
            </h2>
            <KindTable
              caption={sec.title}
              columns={v.columns}
              rows={v.rows.map((row) => ({
                ...row,
                href: prefixHref(props.plugin, row.href),
              }))}
              empty={v.empty}
            />
          </section>
        );
      })}
    </>
  );
}

/** The ONE place a registered widget/page's `kind` becomes a rendered
 * component (ui-shell.md §4). Fails visible (§4.4) rather than dropping
 * silently: an unsupported `contract_version` or unknown `kind` renders the
 * placeholder card BEFORE ever looking at `loadable` (no need to wait on a
 * fetch we can't do anything with); a fetch that succeeded but doesn't match
 * the kind's minimal shape renders the malformed-data error card, named with
 * the plugin + the exact path that was fetched. */
export function RegisteredKind(props: {
  plugin: string;
  path: string;
  kind: string;
  contractOk: boolean;
  loadable: Loadable<unknown>;
  /** `thread` pages only (ui-shell.md §4.2/shadow-conversations.md §4): the
   * registered composer declaration, its route-templated POST path (already
   * resolved by the caller the same way the page's own `data` path is), and
   * a refetch callback wired to the page's own data hook. Absent for
   * composer-less threads and every other kind. */
  composer?: UIComposer | null;
  composerPath?: string;
  onComposerSent?: () => void;
  /** The kind vocabulary valid for THIS slot — widgets pass WIDGET_ONLY_KINDS
   * (§4.1); pages default to the full set. */
  allowedKinds?: ReadonlySet<string>;
}) {
  if (!props.contractOk || !(props.allowedKinds ?? KNOWN_KINDS).has(props.kind)) {
    return <UnsupportedKindCard plugin={props.plugin} kind={props.kind} />;
  }
  if (props.loadable.state !== "ready") {
    return <PendingNote loadable={props.loadable} />;
  }
  const data = props.loadable.data;
  const malformed = <MalformedDataCard plugin={props.plugin} path={props.path} />;

  switch (props.kind) {
    case "stat": {
      const v = validateStat(data);
      if (!v) return malformed;
      return <Stat value={v.value} label={v.label} delta={v.delta} intent={v.intent} />;
    }
    case "list": {
      const v = validateListData(data);
      if (!v) return malformed;
      return (
        <KindList
          items={v.items.map((item) => ({
            ...item,
            href: prefixHref(props.plugin, item.href),
          }))}
          empty={v.empty}
        />
      );
    }
    case "table": {
      const v = validateTableData(data);
      if (!v) return malformed;
      return (
        <KindTable
          caption={`Data from ${props.plugin}`}
          columns={v.columns}
          rows={v.rows.map((row) => ({ ...row, href: prefixHref(props.plugin, row.href) }))}
          empty={v.empty}
        />
      );
    }
    case "thread": {
      const v = validateThreadData(data);
      if (!v) return malformed;
      return (
        <Thread
          title={v.title}
          meta={v.meta}
          nodes={v.nodes}
          flags={v.flags}
          composer={
            props.composer && props.composerPath
              ? {
                  plugin: props.plugin,
                  path: props.composerPath,
                  placeholder: props.composer.placeholder,
                  disabledWhen: props.composer.disabled_when,
                }
              : undefined
          }
          onComposerSent={props.onComposerSent}
        />
      );
    }
    case "document": {
      const v = validateDocumentData(data);
      if (!v) return malformed;
      return (
        <Document
          title={v.title}
          markdown={v.markdown}
          meta={v.meta}
          notes={v.notes}
          notesTotal={v.notes_total}
        />
      );
    }
    case "board": {
      const v = validateBoardData(data);
      if (!v) return malformed;
      return (
        <Board
          plugin={props.plugin}
          nodes={v.nodes}
          groupBy={v.group_by}
          facets={v.facets}
          drawer={v.drawer}
          empty={v.empty}
        />
      );
    }
    default:
      return <UnsupportedKindCard plugin={props.plugin} kind={props.kind} />;
  }
}

/* ---- page actions (ui-shell.md §5 actions[]) ------------------------------
 * The button/form-shaped write seam a page declares (issue #123), rendered
 * GENERICALLY: the shell knows only the declared label, endpoint, and field
 * list — never anything plugin-specific. A button toggles a minimal form of
 * the declared fields; submit POSTs the field values through the same
 * `/ui-api` proxy the composer uses; on a 2xx the shell follows an optional
 * plugin-relative `navigate` href in the response. */

/** Maps a page-action POST failure to user copy: a 503 down-plugin gets fixed,
 * reassuring text; everything else (422 validation, 409 conflict, network)
 * surfaces the server's own message verbatim — fail-visible, never a bare
 * status code. */
function actionErrorMessage(err: unknown): string {
  if (err instanceof UiApiError) {
    if (err.status === 503) return "This plugin is currently down — try again shortly.";
    return err.message;
  }
  return err instanceof Error ? err.message : String(err);
}

/** The action response's `navigate` href, CONFINED explicitly (same posture as
 * the markdown renderer's `safeHref` above, but stricter — a navigate target is
 * always an in-shell route, never an external link): it must start with a
 * SINGLE `/`. Everything else is DROPPED — treated as absent, so the form just
 * closes and no navigation happens. That rejects absolute URLs
 * (`https://evil.com`), scheme-looking values (`javascript:`, `data:`),
 * protocol-relative `//host`, and ANY backslash form (browsers treat `/\host`
 * and `\/host` like `//host`) — explicit here rather than an implicit reliance
 * on react-router v6 string-`to` semantics and pushState same-origin behavior
 * staying that way. */
function safeNavigateHref(nav: string | undefined): string | undefined {
  if (nav == null) return undefined;
  if (!nav.startsWith("/") || nav.startsWith("//") || nav.includes("\\")) {
    return undefined;
  }
  return nav;
}

/** The scope slugs backing a `scope`-kind field's `<datalist>` (ui-shell.md
 * §5.1). Fetched LAZILY and once per `enabled` transition — the caller only
 * enables it while the form is open AND actually declares a scope field, so a
 * form with no scope field (the common case) never hits `/scopes/tree`.
 *
 * Built ON `useData` rather than a hand-rolled fetch effect, so the ONE fetch
 * lifecycle in this codebase (generation counter — a slow response can't
 * resolve out of order and overwrite newer data — plus unmount liveness)
 * covers this path too. No `refreshSeconds`: one fetch per `enabled` flip.
 *
 * The datalist is ASSISTANCE, not validation: loading and error both degrade
 * to an empty list — the field stays a plain text input, free text is always
 * accepted, and a failed scope fetch never surfaces a UI error or blocks the
 * form (a phone on a flaky tailnet still gets a working input). The degrade
 * is silent in the UI only: a `console.warn` keeps a fetch/shape failure
 * diagnosable for a developer. */
function useScopeSlugs(enabled: boolean): string[] {
  const result = useData(
    () => (enabled ? fetchScopeSlugs() : Promise.resolve<string[]>([])),
    undefined,
    [enabled],
  );
  const failure = result.state === "error" ? result.message : null;
  useEffect(() => {
    if (failure != null) {
      console.warn(
        "scope typeahead disabled: /scopes/tree fetch/shape error —",
        failure,
      );
    }
  }, [failure]);
  return result.state === "ready" ? result.data : [];
}

function PageAction(props: { plugin: string; action: UIAction }) {
  const navigate = useNavigate();
  const location = useLocation();
  const fields = props.action.fields ?? [];
  const [open, setOpen] = useState(false);
  const [values, setValues] = useState<Record<string, string>>({});
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Ref latch (same rationale as the composer's): a keydown burst + click in
  // one tick both read a stale `submitting === false` before React commits, so
  // the state flag alone could double-POST. The ref flips synchronously.
  const inflight = useRef(false);
  const id = useId();

  // Scope-typeahead source: fetched only while the form is open AND a scope
  // field exists (ui-shell.md §5.1) — once per form open, degrading silently.
  // ONE form-level datalist serves every scope-kind field, and its id comes
  // from its OWN useId() call, never derived from field names — a
  // name-derived id (`${id}-${name}-scopes`) could collide with a sibling
  // field's input id (`${id}-${name2}` where name2 = name + "-scopes"),
  // breaking label IDREF wiring (first-in-DOM wins).
  const hasScopeField = fields.some((f) => f.kind === "scope");
  const scopeSlugs = useScopeSlugs(open && hasScopeField);
  const scopeListId = useId();

  const setField = (name: string, v: string) =>
    setValues((prev) => ({ ...prev, [name]: v }));

  const missingRequired = fields.some(
    (f) => f.required && (values[f.name] ?? "").trim() === "",
  );

  const close = () => {
    setOpen(false);
    setError(null);
    setValues({});
  };

  const submit = () => {
    if (submitting || inflight.current || missingRequired) return;
    inflight.current = true;
    setSubmitting(true);
    // Every declared field is sent (an empty optional field as "" — the plugin
    // owns what that means). The shell never invents fields the manifest
    // didn't declare.
    const body: Record<string, string> = {};
    for (const f of fields) body[f.name] = values[f.name] ?? "";
    postUiApi(props.plugin, props.action.endpoint, body).then(
      (resp) => {
        inflight.current = false;
        setSubmitting(false);
        setError(null);
        const nav =
          resp && typeof resp === "object" &&
          typeof (resp as { navigate?: unknown }).navigate === "string"
            ? (resp as { navigate: string }).navigate
            : undefined;
        // `navigate` is plugin-relative (§5) — CONFINED first
        // (safeNavigateHref: a non-in-shell value is dropped, never
        // followed), then re-prefixed with `/<plugin>`, same treatment as a
        // table row `href`. Absent/dropped = nothing to land on, so just
        // close the form.
        const to = prefixHref(props.plugin, safeNavigateHref(nav));
        // A same-route navigate ("refresh this view") must not wipe the
        // user's URL view state (board filters, §4.2a): when the target is
        // exactly this pathname with no query of its own, carry the current
        // query along. A different route, or a target that names its own
        // query, is followed verbatim.
        if (to && !to.includes("?") && to === location.pathname && location.search) {
          navigate({ pathname: to, search: location.search });
        } else if (to) navigate(to);
        else close();
      },
      (err) => {
        inflight.current = false;
        setSubmitting(false);
        setError(actionErrorMessage(err));
      },
    );
  };

  if (!open) {
    return (
      <button
        type="button"
        className="page-action-open"
        aria-expanded={false}
        onClick={() => setOpen(true)}
      >
        {props.action.label}
      </button>
    );
  }

  return (
    <form
      className="page-action-form"
      onSubmit={(e) => {
        e.preventDefault();
        submit();
      }}
    >
      {error != null && (
        <div className="page-action-error">
          <StateNote error>{error}</StateNote>
          <button type="button" onClick={() => setError(null)}>
            Dismiss
          </button>
        </div>
      )}
      {fields.map((f) => {
        const fieldId = `${id}-${f.name}`;
        const label = f.label ?? f.name;
        return (
          <div key={f.name} className="page-action-field">
            <label htmlFor={fieldId}>
              {label}
              {!f.required && <span className="page-action-optional"> (optional)</span>}
            </label>
            {f.kind === "multiline" ? (
              <textarea
                id={fieldId}
                className="page-action-input"
                value={values[f.name] ?? ""}
                required={f.required}
                disabled={submitting}
                onChange={(e) => setField(f.name, e.target.value)}
              />
            ) : (
              // Everything else is a text input; a `scope`-kind field (ui-
              // shell.md §5.1) additionally points `list` at the form-level
              // scope datalist below — iOS Safari renders it as native
              // suggestions and it's the lightest fully-accessible typeahead.
              // Free text stays allowed — the datalist is assistance, never a
              // restriction (PM-style scopes may not be registered yet). When
              // the fetch is loading or failed, the datalist is empty and this
              // is indistinguishable from a plain text input.
              <input
                id={fieldId}
                type="text"
                className="page-action-input"
                list={f.kind === "scope" ? scopeListId : undefined}
                value={values[f.name] ?? ""}
                required={f.required}
                disabled={submitting}
                onChange={(e) => setField(f.name, e.target.value)}
              />
            )}
          </div>
        );
      })}
      {/* The ONE datalist every scope-kind input's `list` points at — see the
       * id-collision rationale where `scopeListId` is minted above. */}
      {hasScopeField && (
        <datalist id={scopeListId}>
          {scopeSlugs.map((slug) => (
            <option key={slug} value={slug} />
          ))}
        </datalist>
      )}
      <div className="page-action-actions">
        <button
          type="button"
          className="page-action-cancel"
          disabled={submitting}
          onClick={close}
        >
          Cancel
        </button>
        <button type="submit" disabled={submitting || missingRequired}>
          {submitting ? "Submitting…" : props.action.label}
        </button>
      </div>
    </form>
  );
}

/** All of a page's declared actions (ui-shell.md §5), rendered above the
 * page's kind content. Null when the page declares none — the read-only case,
 * unchanged. */
export function PageActions(props: { plugin: string; actions: UIAction[] }) {
  if (props.actions.length === 0) return null;
  return (
    <div className="page-actions">
      {props.actions.map((a) => (
        <PageAction key={a.id} plugin={props.plugin} action={a} />
      ))}
    </div>
  );
}

/** Fetch-and-poll hook for a registered contribution's `/ui-api` data. Skips
 * the network call entirely when the contribution isn't renderable (unknown
 * kind / unsupported contract version) — `RegisteredKind` shows the §4.4
 * placeholder immediately rather than waiting on a fetch whose result it
 * would just discard. */
export function useUiData(
  plugin: string,
  path: string,
  kind: string,
  contractOk: boolean,
  refreshSeconds?: number,
  pauseWhenHidden?: boolean,
  allowedKinds?: ReadonlySet<string>,
): DataResult<unknown> {
  const renderable = contractOk && (allowedKinds ?? KNOWN_KINDS).has(kind);
  return useData(
    () => (renderable ? fetchUiData(plugin, path) : Promise.resolve(undefined)),
    refreshSeconds,
    [plugin, path, renderable],
    pauseWhenHidden ? { pauseWhenHidden: true } : undefined,
  );
}
