"""Registering the governance plugin with the platform.

A plugin joins the platform by POSTing its manifest to `POST /plugins` (the
platform registry, architecture §2). Governance declares: its name (`governance`),
its `base_url`, its `mcp_path` (`/mcp`), its `health_path` (`/health`), and its
SURFACE MAPPING — `/mcp -> main` (the real-write decision + artifact tools + the
reads land on the platform's composed `main` surface) AND `/shadow/mcp -> shadow`
(the speculation write tools + read-real grounding, NO real-write — the isolation
property, decision 8a7f0a11).

Registration is BEST-EFFORT and RETRYABLE (architecture §3: hot-pluggable, no
platform restart). The platform may be briefly down when this plugin boots; that
must NOT crash the plugin. `register_with_platform` swallows transport errors and
returns False (logging), so the app starts regardless. The caller IS a loop:
`registration_heartbeat` re-POSTs the manifest every beat for the app's whole
lifespan (issue #39) — the platform's registry is in-memory, so a platform
restart empties it and only a re-assert from this side heals the composed
surfaces. The platform's `POST /plugins` is an idempotent upsert (200 on
re-register); a 409 from an older platform is also treated as success.

The heartbeat MECHANISM — the POST, the lazy per-loop client, the #51 hardening
(non-finite interval guard, per-beat backstop, one boot-confirmation INFO then
silent steady state, scoped httpx log filter) — lives ONCE in
`snowline_plugin_sdk.registration` (issue #50); this module is just governance's
manifest builder plus thin, plugin-labelled calls into it.
"""

from __future__ import annotations

import logging

from snowline_plugin_sdk import registration as sdk_registration

from snowline_governance import config
from snowline_governance.contract import CONTRACT_VERSION, EVENT_TYPES
from snowline_governance.replication_stream import INGEST_PATH

log = logging.getLogger("snowline_governance.registration")

PLUGIN_NAME = "governance"


def build_manifest(base_url: str | None = None) -> dict:
    """The manifest governance hands the platform. `base_url` defaults to
    `config.base_url()` (where this plugin advertises itself).

    `ui` (ui-shell.md §3, issue #55): governance is the FIRST plugin with a
    registered UI contribution — the shadow-discussions views, read-only (§8
    step 3), over the `/ui-api` routes in `ui_api.py`. One `stat` widget (open
    shadow branches, home grid) and two pages: `shadow-branches` (`table`,
    every branch across scopes) and `shadow-branch` (`thread`, one branch's
    narrative notes + nodes, reached by the table's row links — `nav: False`
    since it's not a nav destination on its own). The `shadow-branch` page's
    route/data both key on the branch's stable `id` (see `ui_api.py`'s
    module docstring for why: branch names are only unique WITHIN a scope, so
    a `<scope>:<name>` route would need a two-segment or percent-encoded
    param; `id` round-trips in one).

    Placement intents (dashboard-ia.md §4/§8 step 5, snowline-pm#97):
    `shadow-branches` → `review-queue` (Review's "what's waiting on my
    judgment" tenant); `shadow-branch` → `detail` (a `{branch_id}`-routed
    page the shell would refuse a nav entry for anyway). Of the two widgets,
    only `unreconciled-decisions` carries an intent (`attention` — an
    unreconciled pair awaits a human, dashboard-ia.md §5 "Needs you" band);
    `shadow-activity`'s open-branch count is status, not a to-do, so it stays
    intent-less in Today's fallback band.
    """
    return {
        "name": PLUGIN_NAME,
        "base_url": (base_url or config.base_url()),
        "mcp_path": "/mcp",
        "health_path": "/health",
        # Plugin-path -> platform named-surface (gateway.md §2): the real-write
        # decision + artifact tools on `/mcp` compose onto the platform's `main`
        # surface; the speculation surface on `/shadow/mcp` (shadow writes +
        # read-real grounding, NO real-write) composes onto `shadow` — the
        # isolation mirrors the MCP isolation (decision 8a7f0a11).
        # `/remote/mcp` (reads only) composes onto `remote`, the surface the
        # public remote front reaches; a native mapping wins over the gateway's
        # projection of `main` (gateway.md §2a), so listing governance in the
        # `remote` allowlist exposes exactly these reads.
        "surfaces": {
            "/mcp": "main",
            "/shadow/mcp": "shadow",
            "/remote/mcp": "remote",
        },
        # Replication opt-in (replication-continuity §4, #79): ADVISORY
        # metadata the §5 pairing step reads — the platform never routes
        # events. The block is additive; a platform predating #78's registry
        # storage simply drops it. The event vocabulary is the full
        # drift-guarded registry (write-surface coverage).
        "replication": {
            "contract_version": CONTRACT_VERSION,
            "ingest_path": INGEST_PATH,
            "events": sorted(EVENT_TYPES),
        },
        "ui": {
            "contract_version": 1,
            "widgets": [
                {
                    "id": "shadow-activity",
                    "slot": "home",
                    "kind": "stat",
                    "title": "Open shadow branches",
                    "data": "/ui-api/widgets/shadow-activity",
                    "refresh_seconds": 30,
                },
                # §6.1 surfacing (replication-continuity, #79): the open
                # concurrent-sibling pair count — first-class state on the
                # home grid, not a log line. Zero is the standing invariant.
                {
                    "id": "unreconciled-decisions",
                    "slot": "home",
                    "kind": "stat",
                    "intent": "attention",
                    "title": "Unreconciled decisions",
                    "data": "/ui-api/widgets/unreconciled-decisions",
                    "refresh_seconds": 30,
                },
            ],
            "pages": [
                {
                    "id": "shadow-branches",
                    "route": "/shadow",
                    "title": "Shadow discussions",
                    "nav": True,
                    "kind": "table",
                    "data": "/ui-api/pages/branches",
                    "intent": "review-queue",
                    # The page-level WRITE seam (ui-shell.md §5 actions[], issue
                    # #123): a "New branch" affordance so a speculation line can
                    # be born from the dashboard (phone/MBP over tailnet) without
                    # opening a Claude Code session. The shell renders the button
                    # + a minimal form of the DECLARED fields, POSTs the field
                    # values through the /ui-api proxy to `endpoint` (allowlisted
                    # exactly like the composer — platform `_declared_write_
                    # templates`), and on success follows the response's
                    # `navigate` href to the new branch's thread page. `scope`
                    # is a required `scope`-kind field (ui-shell.md §5.1: a text
                    # input backed by a native <datalist> typeahead over the
                    # platform's scope slugs — so a phone user picks a slug
                    # instead of typo-ing `snowlinedev/snowline-pm`; free text
                    # still allowed for not-yet-registered scopes); `name` is
                    # required text; `opening_message` is an optional multiline
                    # note that becomes the branch's first
                    # conversation message (ui_api.create_branch_action). The
                    # route carries no params, so the endpoint carries none.
                    "actions": [
                        {
                            "id": "new-branch",
                            "label": "New branch",
                            "endpoint": "/ui-api/pages/branches",
                            "fields": [
                                {
                                    "name": "scope",
                                    "label": "Scope",
                                    "kind": "scope",
                                    "required": True,
                                },
                                {
                                    "name": "name",
                                    "label": "Branch name",
                                    "kind": "text",
                                    "required": True,
                                },
                                {
                                    "name": "opening_message",
                                    "label": "Opening note",
                                    "kind": "multiline",
                                    "required": False,
                                },
                            ],
                        },
                    ],
                },
                {
                    "id": "shadow-branch",
                    "route": "/shadow/{branch_id}",
                    "nav": False,
                    "kind": "thread",
                    "data": "/ui-api/pages/branches/{branch_id}",
                    "intent": "detail",
                    # The composer write seam (shadow-conversations §4/§5): the
                    # shell renders a markdown textarea + send button at the thread
                    # foot that POSTs `{ "markdown": ... }` through the /ui-api
                    # proxy to this endpoint. The endpoint's `{branch_id}` param
                    # MUST match this page's route param name (`branch_id`, not the
                    # spec §4 example's `{branch}`) — platform validation (PR #72,
                    # UIPage._valid_composer_for_kind) enforces endpoint-params ⊆
                    # route-params. `disabled_when: "archived"` is the literal
                    # string the shell (#69) checks for in the thread response's
                    # top-level `flags` list to grey the composer out.
                    "composer": {
                        "endpoint": "/ui-api/pages/branches/{branch_id}/messages",
                        "placeholder": "Reply in this branch…",
                        "disabled_when": "archived",
                    },
                },
            ],
        },
    }


def register_with_platform(
    platform_url: str | None = None,
    base_url: str | None = None,
    *,
    client=None,
    timeout: float = 10.0,
) -> bool:
    """POST governance's manifest to the platform's `POST /plugins` — a thin,
    plugin-labelled call into the shared SDK client. Best-effort (never raises);
    see `snowline_plugin_sdk.registration.register_with_platform` for the
    idempotent-upsert / 409-as-success / transport-error semantics."""
    return sdk_registration.register_with_platform(
        build_manifest(base_url),
        platform_url or config.platform_url(),
        plugin_name=PLUGIN_NAME,
        log=log,
        client=client,
        timeout=timeout,
    )


async def registration_heartbeat(
    platform_url: str | None = None,
    base_url: str | None = None,
    *,
    interval: float | None = None,
    client=None,
) -> None:
    """Re-assert governance's registration on the shared heartbeat (issue #39) —
    a thin call into `snowline_plugin_sdk.registration.registration_heartbeat`,
    which owns the beat-on-boot / lazy per-loop client / #51 hardening. `interval`
    defaults inside the SDK to the shared lenient env parse
    (`SNOWLINE_REGISTRATION_HEARTBEAT_SECONDS`), with the fallback warnings
    attributed to governance's own logger; the manifest is rebuilt each beat so
    a config change is picked up."""
    await sdk_registration.registration_heartbeat(
        lambda: build_manifest(base_url),
        platform_url or config.platform_url(),
        plugin_name=PLUGIN_NAME,
        log=log,
        interval=interval,
        client=client,
    )
