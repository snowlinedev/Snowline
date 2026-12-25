# Staging instance — test a build on a copy of real data before it reaches the hub

> **Status: draft (spec only, no code).** Work item 6d74ce56
> (http://100.81.176.75:8850/ui/pm/roadmap/item/6d74ce56), issue #383.
> Owner decisions of 2026-12-24 are treated as fixed and marked **Decided**.
> Everything marked **Proposal** is a choice this spec made; the alternative
> and the reason are given next to it, and every open question is collected
> in §1 with a recommended answer. Companion specs: `deploy-continuity.md`
> (restart visibility; layer 4, expand/contract migrations, is deferred
> there), `macos-distribution.md` (the spoke's packaged channel and its
> rollback rules), `replication-continuity.md` (pairing, outbox, re-seed),
> `health.md`; operations docs `docs/ops/hub-daemons.md` (hub services,
> auto-cut, backups).

## 0. Summary

Musher is about to drive work items forward unattended, some of them
Snowline's own. Today a merged change reaches the hub by an agent session
running `git pull` in each checkout and restarting the services. Nothing
runs the new code against the hub's real data first, and nothing undoes a
bad deploy by itself. A change that fails on real data, or a migration that
breaks on real rows, takes down the hub that Musher itself runs from.

The proposal, in one paragraph: a new `snowline deploy` command on the mini
**stages** a *build* (one commit id for each of the four hub repos), then
**promotes** it. Staging restores the newest hourly backup into a second set
of databases (`snowline_<store>_staging`) and starts all six services from
separate checkouts and virtual environments, on loopback ports 8901–8905
and 8950. It switches off everything that could reach the outside world, at
two levels: environment kill switches, and a pass over the restored data
that disables pairing subscriptions and cancels queued Musher runs before
anything boots. It then runs a smoke test through the real MCP surface:
create a scope and a work item, list it, pull a briefing, read governance
and memory, load the dashboard, and start a small Musher run against a
throwaway local git repository. If staging passes, promotion pauses Musher
dispatch and waits for in-flight runs to finish (up to a limit). It then
moves each hub checkout to exactly the staged commits, swaps in the
dashboard bundle staging built, restarts the services and runs a health
check. If that check fails, the hub rolls back by itself: code only when no
migration ran, or code plus a restore of the affected stores from a dump
taken at the start of the deploy when one did. The result is written to a
report file, shown on the Standby panel, and filed as a PM work item when
something fails.

### Decisions needed from you

All are in §1 with a recommended answer. The two that shape the build most:

1. **Rollback across a migration** (§8.5): restore the affected stores from
   the pre-deploy dump, holding replication during the deploy so the spoke
   never sees events the restore would erase. Recommended. The other options
   are roll-forward only (the hub stays down until you act) and requiring
   backward-compatible migrations (a lasting discipline, plus a boot change
   to stop old code refusing a newer schema).
2. **Long Musher runs** (§8.1): pause new dispatch, wait up to 2 hours,
   then defer the deploy and say so. Never cancel a run automatically.

## 1. Open questions (answer in one pass)

Each has a recommended answer. Reply with the number and "yes" or your
alternative.

1. **Rollback when a migration has run on the hub.** Recommended: take a
   fresh dump of only the stores whose migration revision changes,
   immediately before the restart, under a replication hold (§8.5). On a
   failed health check, restore those stores and the previous code. The cost
   is writes made to the hub during the few minutes of the deploy, which are
   lost on rollback (the held outbox rows are saved to a file first). The
   alternatives are roll-forward only, or backward-compatible migrations
   (§8.5).
2. **Musher runs still going when promotion is ready.** Recommended: pause
   new dispatch (queued runs stay queued), wait up to 2 hours for running
   runs, then resume Musher, record the deploy as `deferred`, and retry at
   the next trigger. Never cancel a run on its own. Only a human flag
   (`--cancel-runs`) may.
3. **Ephemeral or always-on staging.** Recommended: ephemeral. The deploy
   command starts the staging services as its own child processes and stops
   them when the smoke test ends. `--keep` leaves them up for inspection
   until `snowline deploy down`. The staging databases stay until the next
   run so you can inspect them. The alternative, six more launchd agents
   running all the time, adds load and configuration drift for no test
   benefit.
4. **Trigger.** Recommended: manual first (`snowline deploy`, run by you or
   by an agent session on the mini). After about five clean runs, turn on a
   timer: a per-user LaunchAgent `dev.snowline.deploy`, every 15 minutes,
   behind an enable marker, that deploys when `origin/main` of any of the
   four repos is ahead of what the hub runs (§9).
5. **How stale a copy is acceptable.** Recommended: the newest backup run
   whose dumps cover all six stores, refused when older than 3 hours.
   Backups run hourly, so a refusal means the backup job is broken, and that
   is reported as its own failure.
6. **What a build contains.** Recommended: all four repos (Snowline,
   snowline-pm, snowline-musher, snowline-marketing) and all six services,
   staged and promoted together every time, even when only one repo moved.
   Staging one service on its own would leave the combination untested.
7. **The Musher test run.** Recommended: model `haiku`, timeout 300
   seconds, a fresh local bare repository, and an objective that needs one
   Snowline MCP read plus one commit and push (§7, step 8). This spends a
   small amount on every deploy. I could not measure the amount without
   running it.
8. **Where results go.** Recommended: a report file
   (`deploy-report.json` plus history, like auto-cut). It feeds a new
   `hub.deploy` block on `GET /standby` and a row on the dashboard's Standby
   panel. Every failed staging run, failed promotion, rollback or deferral
   also files a PM bug on `snowlinedev/snowline` (one item per build,
   updated rather than duplicated).
9. **Bypass.** Recommended: `snowline deploy --skip-staging` exists for
   you only. Its use is recorded in the report and filed as a PM item. The
   timer and Musher never pass it.
10. **PM's mode in staging.** Recommended: role `primary` (the default, so
    the code the hub runs is what is tested), with no GitHub tokens and with
    the reconcile and scheduler loops disabled. The alternative,
    `SNOWLINE_PM_ROLE=spoke`, also blocks GitHub, but it changes PM's code
    paths (dispatch, mirror hooks, the provider surface) away from what the
    hub runs.

## 2. What exists today (verified by reading)

### 2.1 How the hub is deployed

- platform, governance, memory and pm run as **system LaunchDaemons** that
  run as `seanlynch` (`ops/hub/launchdaemons/dev.snowline.<svc>.plist`,
  installed to `/Library/LaunchDaemons`). Each one runs
  `ops/hub/launchdaemons/run-service.sh <svc>`. That script hard-codes the
  checkouts `~/Projects/snowline-platform` and `~/Projects/snowline-pm`,
  sources `~/.config/snowline/<svc>.env`, waits for Postgres (and for the
  tailnet address, for the platform), then runs that checkout's
  `.venv/bin/uvicorn`. Ports: platform `100.81.176.75:8850`, governance
  `127.0.0.1:8801`, pm `8802`, memory `8803`.
- musher and marketing run as **per-user LaunchAgents** in `gui/501`
  (`~/Library/LaunchAgents/dev.snowline.{musher,marketing}.plist`) from
  `~/Projects/snowline-musher` and `~/Projects/snowline-marketing`, ports
  8804 and 8805. Musher's plist explains why it is per-user: runs inherit
  the login keychain (`claude`, `gh`). Both run only while the owner has a
  GUI login session.
- Deploy is `git pull` (with `uv sync` when dependencies change) in each
  checkout, then a restart. `~/.local/bin/snowline-restart <svc>...` does the
  restart without sudo. It sends SIGTERM to the daemon processes (KeepAlive
  brings them back) or runs `launchctl kickstart -k` for the two agents,
  then waits up to 30 seconds for `/health`. `docs/ops/hub-daemons.md` says
  to check for an auto-cut in flight before restarting the platform.
- Every service migrates its own database to the newest Alembic revision as
  it boots (for example `_migrate_to_head` in `snowline_pm/app.py`, which is
  `command.upgrade(cfg, "head")`). There is no separate migration step, so
  the first boot of new code on the hub *is* the migration.
- The dashboard is a static bundle served from the platform checkout's
  `dashboard/dist` (`config.dashboard_dist()`; the hub's `platform.env` does
  not set `SNOWLINE_DASHBOARD_DIST`). It is rebuilt by `npm run build`,
  which builds into `dashboard/dist.staging` and renames it into place
  (`dashboard/scripts/promote-dist.mjs`). That directory name has nothing
  to do with this spec's staging instance.

### 2.2 Stack sync and its automatic revert (spoke only)

`snowline stack sync` (`src/snowline_platform/stack/sync.py`, design in
`macos-distribution.md` §5) installs and updates the **packaged spoke** (the
MacBook) from release trains published on GitHub. It refuses to run on the
hub: `check_not_source_hub` stops when unmanaged `dev.snowline.*` plists
exist and there is no `stack.json`. For each service it builds a virtual
environment per train, compares the Alembic heads of the old and new train
(`probe_heads`, `model.migration_crossed`), swaps a `current` symlink, and
restarts. It then polls the gateway for up to 120 seconds
(`UPGRADE_HEALTH_BUDGET_S`) while also probing each service's own
`/health`. If health fails **and no migration crossed**, it swaps the
symlinks back, restarts, and parks the failed virtual environment as
`<train>.reverted-<stamp>` (outcome `reverted`). If a migration crossed, it
does **not** revert: the outcome is `needs_attention`, because
"boot-migrate is forward-only", and the documented recovery is the re-seed
protocol. It writes `sync-report.json`, and an hourly timer runs it with
`--auto`.

### 2.3 Standby readiness

`src/snowline_platform/standby.py` (issue #259) answers "can I fail over to
the MacBook right now?" for each paired peer. It reports code currency (the
peer's train against the hub's latest cut) and data currency (replication
stream backlog in both directions), and rolls them up to `READY`,
`DEGRADED` or `UNKNOWN`. It is served at `GET /standby` and embedded in
`/health`; the dashboard's Standby page shows it. It finds peers from the
platform database's **active outbound replication subscriptions**
(`discover_peers`) and fetches each peer's `/standby/local`,
`/stack/report` and `/replication/manifest`. It also reads the auto-cut
and sync reports from disk.

### 2.4 Auto-cut

The hub's platform process runs an hourly auto-cut
(`release/autocut_host.py`, documented in `docs/ops/hub-daemons.md`). It is
enabled by `~/.config/snowline/autocut.enabled`, which exists on the mini.
When `origin/main` has moved past `release/train.json` in the platform or pm
checkout, it checks its gates (checkouts on `main`, clean, at `origin/main`;
hub healthy; milestone gate). It then cuts the next patch train (tests in
scratch databases, wheel builds, a wheel boot smoke test against an
**empty** database, tags, GitHub releases) and commits the record. The
latest cut (v0.5.22) took about 5 minutes (23:32:06 to 23:37:10 UTC in
`autocut-report.json`). A cut holds `~/Library/Application
Support/Snowline/autocut.lock`. Trains cover only platform, governance,
memory, sdk and pm (`release/components.json`). Musher and marketing are not
train components.

### 2.5 Backups

`dev.snowline.backup` (`ops/hub/snowline-backup.sh`, a per-user LaunchAgent
with `StartInterval` 3600) dumps every `snowline_*` database with
`pg_dump -Fc`, checks each dump with `pg_restore -l`, stores it in
`~/Library/Application Support/Snowline/db-backups/<store>-<UTC stamp>Z.dump`
and uploads it to a private Tigris bucket under `db-backups/`. Verified on
disk and in `~/Library/Logs/snowline-backup.log`. The latest run (00:08 UTC
on 25 December) dumped all six stores and logged an `uploaded ... to
snowline-hub-backups/db-backups/...` line for each, then `run exit 0`.
Every run in a 24-hour window has a dump. Retention is every dump for 2
days, then one a day for 30 days. Scratch databases are skipped by name:
`_test`, `_dryrun`, `_e2e`, `_restore`, `snowline_dev`. **A database named
`snowline_pm_staging` would currently be backed up and uploaded every
hour.** §13 item 1 fixes that.

### 2.6 What staging reuses, and what it adds

| Existing piece | Staging's relation to it |
|---|---|
| `release.runner.Runner` (the subprocess seam with `read` vs `run` and dry-run) | Reused by the deploy package, as `stack/` already does. |
| Stack sync's migration-crossed rule and health-then-revert shape | Reused as the model for hub promotion. The hub gets the same "code-only revert when no migration crossed" rule, plus a database restore when one did (§8.5), which sync does not have. |
| Stack sync itself | Not used on the hub (it is spoke-only by design, decision 54447516) and not replaced. The spoke keeps updating from trains as now. |
| `snowline-restart` | Reused for the hub restart, with a longer health budget for services that migrate (stack sync found 30 seconds too short for boot migrations, hence its 120-second budget). |
| Auto-cut | Unchanged. Promotion holds `autocut.lock` so no cut starts mid-deploy. Because promotion moves the hub to `origin/main` commits, it also clears auto-cut's "behind origin/main" gate sooner. |
| Wheel boot smoke test in the cutter | Kept. It proves a wheel migrates an **empty** database. Staging adds the missing case: **real** data. |
| Standby readiness | Unchanged in meaning. It gains a `hub.deploy` block next to `hub.autocut` (§10). The staging instance never appears as a peer. |
| Hourly backups | The restore source (§6). |
| MacBook standby | Untouched. It is never the test target (**Decided**). |

## 3. What "the build" is

**Proposal.** A build is a JSON manifest, `build.json`:

```json
{"id": "b-20261224T2100Z-92fc62e",
 "repos": {
   "Snowline":           {"checkout": "~/Projects/snowline-platform",  "sha": "<40 hex>"},
   "snowline-pm":        {"checkout": "~/Projects/snowline-pm",        "sha": "<40 hex>"},
   "snowline-musher":    {"checkout": "~/Projects/snowline-musher",    "sha": "<40 hex>"},
   "snowline-marketing": {"checkout": "~/Projects/snowline-marketing", "sha": "<40 hex>"}},
 "locks": {"<repo>/uv.lock": "<sha256>", "Snowline/dashboard/package-lock.json": "<sha256>"},
 "dashboard_dist": "<sha256 over the built tree>",
 "hub_before": {"<repo>": "<sha the hub ran when staging started>"},
 "migrations": {"<store>": {"before": "<alembic rev>", "after": "<alembic rev>"}},
 "staged": {"outcome": "passed", "at": "..."}}
```

- By default the commits are each repo's `origin/main` at the moment
  staging starts. `--sha repo=<sha>` overrides one, for staging a branch
  by hand. A build with an override is never promoted by the timer.
- The four repos cover all six services: Snowline builds platform,
  governance, memory and the SDK in one uv workspace; pm pins the SDK by git
  commit in its own `pyproject.toml`; musher and marketing are standalone.
- `migrations` is measured, not inferred. It holds each staging store's
  `alembic_version` right after the restore and after the staged services
  have booted. A store whose revision changed is **migration-crossing** for
  this build (§8.5).

**How promotion guarantees the hub gets exactly what was tested.**

1. Each hub checkout must be on `main`, with no changes to tracked files,
   and its HEAD must be an ancestor of the staged commit. Otherwise
   promotion refuses: someone changed the hub by hand.
2. `git merge --ff-only <sha>` moves `main` to exactly the staged commit,
   and a check confirms that HEAD equals it.
3. `uv sync --frozen` in each checkout installs from the same `uv.lock`
   that staging used (same commit), from the shared uv cache.
4. The dashboard is **not rebuilt** on the hub. The tree staging built is
   copied in with the same two-rename swap as `promote-dist.mjs`, and its
   checksum is compared with `dashboard_dist`. The previous tree is kept as
   `dashboard/dist.previous` for rollback.
5. After the restart, each service must be running under a new process id
   (`snowline-restart` already checks this).

What this does not prove: that the Python packages installed from the
cache are byte-identical. A frozen lockfile pins the versions and hashes,
and that is the same guarantee the hub has today.

## 4. The staging instance on the mini

**Decided:** on the Mac mini, on its own ports, with its own databases
restored from the last backup.

**Proposal: layout.** Everything lives under one root,
`~/Library/Application Support/Snowline/staging/`, never inside the hub
checkouts. That keeps auto-cut's clean-checkout gate and agents' worktrees
out of the way.

| Item | Hub | Staging |
|---|---|---|
| Code | `~/Projects/<repo>` on `main` | `staging/checkouts/<repo>`: a `git worktree` of each hub checkout, detached at the staged commit (shares the object store, so it is cheap) |
| Python environments | `<checkout>/.venv` | `staging/checkouts/<repo>/.venv`, built by `uv sync --frozen` |
| Dashboard | `snowline-platform/dashboard/dist` | built in the staging worktree (`npm ci && npm run build`), served by setting `SNOWLINE_DASHBOARD_DIST` |
| Databases | `snowline_{platform,governance,memory,pm,musher,marketing}` | `snowline_<store>_staging`. The deploy code refuses any target database name that does not end in `_staging`. |
| Ports | platform `100.81.176.75:8850` (+ door 8851), plugins `127.0.0.1:8801`–`8805` | platform `127.0.0.1:8950`, plugins `127.0.0.1:8901`–`8905`, all loopback. Verified free today with `lsof`. |
| Environment | `~/.config/snowline/<svc>.env`, plist variables | `staging/env/<svc>.env`, written fresh on each run from templates in the deploy package (§5). Nothing from the hub's env files is copied, so no token can leak in by accident. |
| Processes | launchd labels `dev.snowline.<svc>` | child processes of the `snowline deploy` process. No launchd label. Stopped at the end unless `--keep`. |
| Platform state file | `~/Library/Application Support/Snowline/platform/registered-plugins.json` | `SNOWLINE_PLATFORM_STATE_FILE=staging/state/registered-plugins.json` (without it, staging would overwrite the hub's file) |
| Musher run workspaces | `~/.snowline/musher/runs` | `MUSHER_RUNS_ROOT=staging/musher-runs` |
| Logs | `~/Library/Logs/snowline-<svc>.log` | `staging/logs/<run id>/<svc>.log` |

The deploy process must run in the owner's login session (`gui/501`). The
reason is the same as for Musher: the test run's `claude` needs the login
keychain. A manual run from a terminal or an agent session on the mini
satisfies this. The timer is therefore a per-user LaunchAgent, not a system
daemon (§9).

## 5. Keeping staging from acting on the outside world

The restored databases contain everything the hub had an hour ago: pairing
subscriptions with live shared secrets, outbox rows not yet delivered,
pending GitHub mirror rows, webhook deliveries, queued Musher runs, and
store-watch filings. Staging is protected at three levels:

1. **Environment.** Every kill switch is set and every credential is
   absent (table below).
2. **Data.** A neutralisation pass runs on the restored databases before
   any staging service boots (§5.2).
3. **Checks.** The rendered configuration is checked before boot, and the
   hub is checked after boot (§5.3).

### 5.1 Every outbound actor found in the code, and how staging turns it off

Sources: each service's app lifespan and every module that imports `httpx`
or runs subprocesses, across `snowline-platform` (platform, governance,
memory, sdk), `snowline-pm`, `snowline-musher` and `snowline-marketing`.

| Service | Actor | What it reaches | Off in staging by | Restored state that could resume it |
|---|---|---|---|---|
| all six | Registration heartbeat (SDK `registration`) | `POST <SNOWLINE_PLATFORM_URL>/plugins`, advertising `*_BASE_URL` | Must point at **staging**: `SNOWLINE_PLATFORM_URL=http://127.0.0.1:8950` and staging base URLs. It cannot be disabled (pm's `create_app` docstring), so it is checked instead (§5.3). One wrong URL would register a staging service with the hub's gateway and route real calls to it. | none |
| platform, governance, memory, pm | Replication delivery loop (SDK `replication_delivery_loop`) | each **active** row in `replication_subscriptions`: the MacBook's ingest, signed with the real per-stream secret and the hub's stream identity | `SNOWLINE_REPLICATION_DISABLED=1`, **and** subscriptions deactivated in the data (§5.2) | Active subscriptions plus pending `replication_outbox` rows. This is the most dangerous actor. The stream's `source_id` and secret are stamped on the subscription row when the pair is set up, not read from the environment, so staging's deliveries would be valid hub events. The MacBook would apply staging's sequence numbers and then drop the real hub's events with the same numbers as duplicates, and the two would silently diverge. |
| platform | Standby readiness refresh | `GET` on each peer's `/standby/local`, `/stack/report`, `/replication/manifest` | Peers come from active subscriptions, so the deactivation in §5.2 leaves it with no peers. `SNOWLINE_STANDBY_HOME=staging/` stops it reading the hub's reports. | active subscriptions |
| platform | Auto-cut host | runs `snowline release autocut`: pushes tags, creates GitHub releases, commits to `main` | `SNOWLINE_AUTOCUT_HOME=staging/home`, which contains no `autocut.enabled` marker. Without this, the shared `~/.config/snowline/autocut.enabled` would apply, because staging also runs from a git checkout. | none (marker files, not data) |
| platform | Surface doors | an extra tailnet listener (the hub's is `remote` on 8851, which the public remote front on Fly reaches) | `SNOWLINE_SURFACE_DOORS` unset. The platform binds `127.0.0.1:8950` only, and `SNOWLINE_TRUSTED_CIDRS=127.0.0.1/32`. Not added to `tailscale serve`. | none |
| platform | Health poller, gateway, `/ui-api` proxy | registered plugins' URLs (local) | Only reaches what registered with staging (§5.3). | none |
| governance | Webhook delivery loop | `webhook_subscriptions` targets | `SNOWLINE_WEBHOOK_DISABLED=1`; pending `webhook_deliveries` marked failed in §5.2 | pending deliveries |
| governance | Shadow turn runner | runs the `codex` CLI (paid inference) for unanswered shadow-branch messages | `SNOWLINE_SHADOW_TURNS_ENABLED` unset (it is off by default; the hub's `governance.env` sets it) | unanswered messages in `shadow_conversation_events` |
| pm | GitHub reconcile and mirror sweep loop | GitHub REST: imports issues, closes issues, files pending mirror rows | `SNOWLINE_PM_RECONCILE_DISABLED=1` **and** no `SNOWLINE_PM_GITHUB_TOKEN*` / `SNOWLINE_PM_BOT_GITHUB_TOKEN*` variables (`gh_config.py`: no token means the mirror stays pending, and a no-token org is skipped) | pending mirror rows, reconcile watermarks |
| pm | Inline mirror hooks and label sync (after create, update, complete) | GitHub REST | No token. The smoke test's item also goes on a scope with no repo link (§7). | none |
| pm | Recurring-work scheduler | mints items locally, then mirrors them | `SNOWLINE_PM_SCHEDULER_DISABLED=1` (keeps runs deterministic; see §1 question 10) | due schedules |
| pm | Provider surface for Musher's watcher | inbound only | Nothing polls it: staging Musher has no provider URL. | dispatch marks |
| musher | Drain loop | runs `claude` on each queued run: clones the repo, pushes a branch, `gh pr create` | Queued runs cancelled in §5.2. `MUSHER_ENABLED=1` stays on, because the smoke test needs one run. | **queued runs**: the restored copy would otherwise start real work against real repos |
| musher | Work-item watcher | polls `MUSHER_PROVIDER_URL` and creates runs | `MUSHER_PROVIDER_URL` unset (it is also unset in the hub's plist today) | none |
| musher | A run's own tools (`git push`, `gh`) | GitHub, with the host's credentials | `GH_CONFIG_DIR` pointing at an empty directory, and `GIT_CONFIG_GLOBAL` pointing at a config with no credential helper. The carrier inherits the service environment (`carrier.py`), so a test run cannot authenticate to GitHub. The run's MCP set is fixed to staging's gateway by `--strict-mcp-config`. | none |
| musher | After-run branch and PR lookup | `git ls-remote` on the run's repo, `gh` only for GitHub slugs | The test repo is a local path, so there is no `gh` call (`engine.py`: "a repo with no derivable GitHub slug ... gets no PR lookup at all"). | none |
| marketing | Store watch | App Store Connect, then files PM items through the gateway | `MARKETING_STORE_WATCH` unset (its own switch; it does not depend on `MARKETING_ENABLED`) and `MARKETING_ASC_CREDENTIALS` unset (adapter dormant) | outbox rows in store-watch state, drained only by a poll |
| marketing | Publish verbs | App Store Connect | Only on an explicit call, which the smoke test never makes. They fail without credentials. | none |
| marketing | Policy engine, intake | none wired yet | `MARKETING_ENABLED` unset (the default) | intake cursor |

Searched for and **not found** in any of the four repos: email, push
notification, Slack, Todoist or macOS notification senders.
`SNOWLINE_TODOIST_TOKEN` exists in `~/.config/snowline/snowline.env`, but
no service code reads it. Staging copies nothing from that file.

The spoke cannot reach staging either. Staging listens on loopback only,
at ports no pairing knows, so the MacBook's deliveries and its failover
front's probes keep going to `100.81.176.75:8850`.

### 5.2 Neutralising the restored data

Run by the deploy code after `pg_restore` and before any staging service
starts. Each statement is scoped to a `_staging` database (guarded in
code):

- In every store that has replication tables (platform, governance,
  memory, pm): `UPDATE replication_subscriptions SET active = false`.
- governance: `UPDATE webhook_subscriptions SET active = false`, and mark
  pending `webhook_deliveries` (`status`) failed with the reason "staging
  copy".
- musher: queued runs become `cancelled` with the error "staging copy:
  restored from backup". Running runs are left for musher's own
  `sweep_orphans`, which fails them at boot. That sweep only touches the
  database. Process kills only target processes the staging musher started
  itself, by its own run ids.
- pm, marketing: nothing beyond the environment switches. Their pending rows
  can only be acted on by loops or credentials that are absent.

The pass also records each store's `alembic_version`, which is the
"before" in `build.json`. It adds no marker table or column: the copy is
identified by its database name alone, so the schema under test is
exactly the hub's.

### 5.3 Checks

- **Before boot**, a guard over the rendered environment files refuses to
  start when:
  - any URL names the tailnet address or a hub port (8801–8805, 8850,
    8851);
  - any database URL names a database without `_staging`;
  - any variable name matches `TOKEN`, `SECRET` or `CREDENTIALS`;
  - `SNOWLINE_AUTOCUT_HOME` or `SNOWLINE_PLATFORM_STATE_FILE` is missing.
- **After boot**, the deploy reads the **hub's** `GET /plugins`
  (read-only) and fails the run if any registered `base_url` names a
  staging port. It also confirms that the staging platform's `/plugins`
  lists all six services.

## 6. Restore source and staleness

- **Decided:** restore from the last backup.
- **Source: the local hourly dumps** in `~/Library/Application
  Support/Snowline/db-backups/`. They are verified to exist hourly for all
  six stores, and each was checked with `pg_restore -l` when written. The
  offsite Tigris copy is the same bytes and is kept for losing the disk;
  staging does not download from it.
- **Proposal: choosing the dump.** Use the newest timestamp for which all
  six stores have a dump. One backup run writes every store under the same
  timestamp, about 15 seconds apart (log of the 00:08 UTC run). Refuse when
  that timestamp is older than **3 hours**: this is outcome `backup_stale`,
  reported as its own failure because it means backups are broken. Any copy
  under 3 hours old is fine. Staging tests whether code and migrations work
  on the real shapes and volumes of data, and an hour of new rows does not
  change that.
- **Restore:** `dropdb --if-exists snowline_<store>_staging`, then
  `createdb`, then `pg_restore --no-owner -d snowline_<store>_staging
  <dump>`. This is the scratch restore the backup docs already describe,
  under a different name. The backup job must skip these databases (§13
  item 1).

## 7. The smoke test

All steps go through the staging gateway's MCP endpoint
(`http://127.0.0.1:8950/mcp`), using a real MCP client, except where
noted. Each step records pass or fail, how long it took, and the error.
The first failure stops the run, and later steps are marked `not run`.

1. **Boot.** Start the six services, then wait up to 180 seconds for each
   `/health` to return 200. The budget is longer than stack sync's 120
   seconds because the boot runs real migrations on real data. Then wait
   until the platform's `/plugins` lists all six as `up`. Run the after-boot
   isolation check (§5.3).
2. **Migrations.** Read every store's `alembic_version` again. Record
   before and after in `build.json`. Fail if any store is not at the staged
   code's head.
3. **Write a scope.** `platform__create_scope` creates
   `staging-smoke/run-<run id>`. The scope has no repo link, so nothing
   could mirror even if a token were present.
4. **Write a work item.** `pm__create_work_item` on that scope with title
   `staging smoke <nonce>`, `origin=ai_generated`.
5. **List it.** `pm__list_work_items` on the scope must return the item
   with the nonce. `pm__get_work_item` by id must also return it.
6. **Briefing.** `pm__briefing` (portfolio-wide, so it runs over all the
   restored data) and `pm__whats_next` must return without an error and
   with a non-empty body.
7. **Other plugins, read-only.** `governance__list_decisions` (limit 1),
   `memory__memory_digest`, `marketing__store_status` (it must say
   dormant), and `musher__list_runs` (no queued runs may remain). The
   dashboard: `GET /ui` must return 200, and one hashed asset it references
   must also return 200.
8. **A small Musher run.**
   - Create a fresh bare repository under the staging root, seeded with one
     commit holding a README.
   - Call `musher__start_run` with:
     - `repo` set to the bare repository's absolute path;
     - `model="haiku"`, `timeout_s=300`;
     - this objective: *"Use the snowline MCP server to read work item
       `<id>`, write its title into `SMOKE.md`, commit it to your run
       branch and push it."*
   - Poll `musher__get_run` until a terminal state.
   - **Pass:** state `succeeded`, and `git -C <bare repo> show
     <branch>:SMOKE.md` contains the nonce.
   - This one step proves several links: Musher's drain loop, the carrier,
     the run's MCP configuration resolving to the **staging** gateway, pm's
     read path, and a push.
   - It costs a few turns on the smallest model, once per deploy. I could
     not measure the amount read-only.
9. **Teardown.** Stop the services unless `--keep` was given. The
   databases and logs stay until the next run.

**A staging run passes** when every step passes. The result is
`passed`, or `failed` with the step that failed.

## 8. Promotion and automatic rollback

### 8.1 Waiting for Musher

**Decided:** a deploy waits until no Musher run is in flight on the hub.

The reason to wait even when musher's own code has not changed: restarting
the platform or pm breaks a running run's Snowline MCP calls, and
restarting musher kills its runs.

**Proposal.**

- **Pause.** Promotion first writes a pause marker,
  `~/.config/snowline/musher.paused`. It holds the deploy's process id and
  an expiry time: the waiting limit plus 30 minutes, so a deploy that
  crashes cannot pause Musher forever. While the marker is valid, musher's
  drain loop starts no queued run and its watcher dispatches nothing new.
  Runs already going continue. Musher's `/health` reports `paused` and the
  number of running runs. This is new musher code (§13 item 2); musher has
  no pause today.
- **Wait.** Poll the hub's `GET /runs?state=running` until it is empty.
- **Limit: 2 hours.** A run's default timeout is 3600 seconds
  (`DEFAULT_TIMEOUT_S`), so with dispatch paused a normal queue empties
  within the limit. A run started with a longer timeout (up to a week is
  allowed) hits the limit. Then promotion removes the marker, records
  outcome `deferred` with the run id, files it (§10), and tries again at
  the next trigger with the same staged build, provided `origin/main` has
  not moved. If it has moved, the next trigger stages a new build.
- **Never cancel.** Promotion never cancels a run on its own. Only
  `snowline deploy --cancel-runs`, typed by you, cancels the running runs
  and proceeds.
- The alternative, waiting without pausing for a natural gap between runs,
  may never find one when the watcher keeps the queue full.

### 8.2 Promotion steps

1. Write the pause marker and wait for idle (§8.1).
2. Take `autocut.lock` (the same `flock` auto-cut uses). A cut in flight
   (about 5 minutes) is waited for. Holding the lock means no cut starts
   during the restart. That matters because a platform restart during a
   cut leaves the train half-published (`docs/ops/hub-daemons.md`).
3. If the build is migration-crossing (§3), set the replication hold and
   take the pre-deploy dump (§8.5).
4. For each repo: fast-forward to the staged commit and run
   `uv sync --frozen` (§3). Swap the dashboard bundle.
5. Restart the services with `snowline-restart`, all six, platform last,
   using a 180-second health budget for any service in `migrations`.
6. Run the hub health check (§8.3).
7. **Pass:**
   - clear the replication hold;
   - delete `dashboard/dist.previous` at the next successful deploy, not
     now;
   - release the locks and remove the pause marker;
   - write the report.
8. **Fail:** roll back (§8.4, §8.5), run the health check again, release,
   report and file.

### 8.3 Hub health check

**Proposal.** The hub is healthy when, within 180 seconds of the last
restart, all of the following hold:

- each service's own `/health` returns 200;
- the platform's `/health` returns 200;
- the platform's `GET /plugins` lists all six services, each `up`.
  `degraded` is accepted only when every reason is `peer X not delivering
  for …`, which is the same rule auto-cut's health gate uses: the MacBook
  being asleep must not roll back a deploy;
- two read-only gateway calls succeed: `pm__list_work_items` (limit 1) and
  `pm__briefing`;
- **all of the above still hold 60 seconds later.** KeepAlive restarts a
  crashing service within seconds, so a crash loop can pass one check;
  checking twice catches it.

The hub check makes no writes.

### 8.4 Rollback of code

Used when no store in the build is migration-crossing. This matches stack
sync's `reverted` rule.

- For each repo, run `git reset --hard <hub_before sha>` on `main`. The
  checkout has no changes to tracked files (checked in §3), so nothing is
  lost. `main` is left behind `origin/main`, which is true: the hub is not
  running main's head. Auto-cut stays gated until the next good deploy, as
  it should.
- `uv sync --frozen`, swap `dist.previous` back, restart all six, then run
  the health check again.
- If the rollback's health check also fails, the outcome is
  `needs_attention` and you are needed (§10).

### 8.5 Rollback when migrations have already run on the hub (the hard part)

When the new code booted on the hub, it migrated the hub's databases. Two
facts, both verified by reading, rule out plain code rollback:

- **Old code cannot boot on a newer schema.** Boot runs
  `alembic command.upgrade(cfg, "head")`. When the database is at a
  revision the old code's migration directory does not contain, Alembic
  fails with "Can't locate revision", so the rolled-back service cannot
  start. (Read, not run.)
- **Restoring the hub's database rewinds its replication outbox.** Stream
  sequence counters and outbox rows go back to their state at dump time.
  - If the MacBook received any event in between, the hub would re-issue
    those sequence numbers for different events, and the MacBook would drop
    them as duplicates.
  - If the hub applied events from the MacBook in between, the restored
    watermark would sit behind what the MacBook believes was delivered, and
    the contiguous-apply gate would hold on the gap.
  - Fixing either needs the fresh-epoch re-seed
    (`replication-continuity.md` §7), which is a human job.

The options:

| Option | What happens on a failed health check after a migration | Cost |
|---|---|---|
| A. Roll forward only (stack sync's posture) | The hub stays as it is. You are paged and fix it forward. | The hub can stay down for hours, which is the outcome this item exists to prevent. Musher cannot fix it, because Musher runs from the broken hub. |
| **B. Restore from a pre-deploy dump, under a replication hold (recommended)** | Promotion dumps only the migration-crossing stores just before the restart. On failure: stop the services, restore those stores, roll the code back (§8.4), restart, and check again. | New code: a hold switch in the SDK and pm (below). About 15 seconds of `pg_dump` per deploy at today's sizes. Replication lags by the length of the deploy, a few minutes. **Writes made to the hub between the dump and the rollback are lost.** The window is bounded by the health budget, a few minutes, and Musher is paused during it. Held outbox rows are saved to a file before the restore, so those writes can be replayed by hand. |
| C. Backward-compatible migrations only (expand/contract, `deploy-continuity.md` §5, issue #60) | Code rollback without touching the database. The old code tolerates the newer schema. | A lasting discipline on every migration. Boot must also be changed so that old code does not refuse an unknown newer revision, which weakens a safety check. Staging could test it by booting the previous code against the migrated copy, but today that test would always fail (first fact above). |

**Recommendation: B now, and keep C as the later goal it already is in
`deploy-continuity.md`.**

**The replication hold.** A marker file,
`~/.config/snowline/replication.hold`, holding the deploy's process id and
an expiry time. While it is valid:

- the SDK delivery loop skips its ticks, so outbox rows stay pending;
- the SDK ingest route answers 503 with `Retry-After`, so the MacBook keeps
  its events pending. A 503 is retryable for its delivery loop, and the
  MacBook only reports degraded after 900 seconds;
- pm's GitHub mirror hooks and reconcile loop skip, so mirror rows stay
  pending for the sweep. Without this, a GitHub issue filed during the
  window could be orphaned by the restore.

Promotion sets the hold, then dumps. On success it clears the hold, and
everything held flows normally. On rollback it first copies the outbox rows
created after the dump into `staging/rollback/<build id>/held-outbox.jsonl`,
then restores, and clears the hold once the old code is healthy. Because
nothing left the hub and nothing was applied during the window, the
restored outbox and watermarks agree with the MacBook again, and no re-seed
is needed.

Builds that are not migration-crossing skip the hold and the dump
entirely, so most deploys pay nothing.

## 9. Who triggers it, and what changes for unattended work

**Commands (proposal).** These live in the platform CLI, as a `deploy`
package split the same way as `release/` and `stack/`: a pure `model`, plus
orchestration through `Runner`.

- `snowline deploy` stages the build and promotes it if staging passes.
- `snowline deploy stage [--sha repo=<sha>] [--keep]` stages only.
- `snowline deploy promote <build id>` promotes a build that has already
  passed staging. It refuses one that did not pass, or one older than the
  newest restored copy plus 24 hours.
- `snowline deploy status` is read-only: last report, locks, pause and hold
  markers.
- `snowline deploy down` stops a kept staging instance.
- Flags for you only: `--skip-staging`, `--cancel-runs`.

**Automatic (proposal, after about five clean manual runs).** A per-user
LaunchAgent, `dev.snowline.deploy`, runs `snowline deploy --auto` every 15
minutes, installed like the backup agent (no sudo). `--auto` runs only when
`~/.config/snowline/deploy.enabled` exists and `deploy.disabled` does not
(the same two-marker convention as auto-cut). It does nothing unless some
repo's `origin/main` is ahead of the hub. It takes its own `deploy.lock`.

It must run in `gui/501` because of the Musher test run (§4). It cannot
run inside the platform process as auto-cut does, because promotion
restarts the platform and would kill itself.

**Musher never deploys from inside a run.** A run that triggered a deploy
would itself be "in flight", so the deploy would wait on it forever. If the
wait were skipped, the musher restart would kill the run.

**Today**, by `musher.md` §3 and §6: a Musher build run opens a pull
request and never merges; a review run follows; the pull request waits for
you. After you merge, an agent session deploys by hand (decision 9ce14c69:
agents deploy the hub continuously).

**Once staging exists:**

- The hand deploy after a merge becomes the timer: merge, then within 15
  minutes the build is staged, promoted when Musher is idle, and rolled back
  by itself if the hub fails its check.
- An agent session that would have run `git pull` plus `snowline-restart`
  runs `snowline deploy` instead. That should be recorded as the deploy
  rule, superseding the raw pull-and-restart in `docs/ops/hub-daemons.md`.

**What still needs you:**

- Merging Snowline's own pull requests. Staging proves a change does not
  brick the hub; it does not prove the change is right. Letting Musher
  merge is a separate decision and out of scope here.
- Any `needs_attention` outcome: a rollback whose health check also failed.
- A deferral caused by a run longer than 2 hours, if you want it cleared
  sooner.
- Using `--skip-staging` or `--cancel-runs`.
- Changes to the deploy machinery itself. The deploy runs from the hub's
  current, known-good platform code, so a broken change to `deploy/` is
  promoted by the old code and only shows at the next deploy. The failure
  is visible, but it is worth knowing.

## 10. Failure reporting

**Proposal.**

- **Report files.**
  - `~/Library/Application Support/Snowline/deploy-report.json` holds the
    latest run: build id, commits, outcome, failed step, error, durations,
    migrations, and log paths.
  - `deploy-history/` gets an entry for each run whose outcome differs from
    the previous run's, the same pattern as `autocut-history/`.
  - Outcomes: `noop`, `passed_promoted`, `staging_failed`, `backup_stale`,
    `deferred`, `rolled_back`, `needs_attention`, `skipped_staging`,
    `locked`.
- **Standby panel.** The hub platform reads the report from disk into a new
  `hub.deploy` block on `GET /standby` and `health.standby`, beside
  `hub.autocut`. The dashboard's Standby page shows it as a row: last
  deploy, outcome, build, and a link to the PM item. You see it where you
  already look for hub readiness.
- **A PM work item.** Every outcome except `noop`, `passed_promoted` and
  `locked` files a bug on `snowlinedev/snowline` through the **hub's**
  gateway (`origin=ai_generated`). The title is
  `Deploy <build id>: <outcome> at <step>`. The body holds the error, the
  log path and the commits.
  - It is one item per build: a later failure of the same build adds a note
    rather than a new item. A later success of the same build completes it.
  - It shows in `pm__briefing` and `whats_next` like any bug.
  - If the hub is unreachable (a `needs_attention` rollback), filing is
    retried at each trigger. Meanwhile the hub being down is already
    visible on the MacBook: its failover front switches to the spoke, and
    its Standby panel shows the hub unreachable.

Staging itself never sends anything outward (§5). Reporting is done by the
deploy process against the hub.

## 11. Resource cost on the mini (measured read-only where possible)

| Resource | Measurement | Staging cost |
|---|---|---|
| Disk, databases | Newest dumps of all six stores: 15.3 MB compressed (pm 8.7 MB, governance 5.9 MB, memory 0.6 MB, the rest under 0.1 MB each). The whole Postgres data directory: 271 MB, of which `base/` (every database in the cluster) is 189 MB. | One more copy of the six stores: under 189 MB. I could not measure the size of each store without querying the live server. |
| Disk, code | Hub virtual environments: platform 82 MB, pm 83 MB, musher 104 MB, marketing 105 MB. Dashboard `node_modules`: 126 MB. | About 0.5 GB for the staging worktrees, virtual environments and `node_modules`, kept between runs so later runs are incremental. |
| Disk, free | 29 GiB free on the system volume (`df`). The existing local backup folder is 1.6 GB. | Under 1 GB in total. |
| Memory | The mini has 8 GiB. The hub's six service processes use about 50–115 MB each (`ps`). | About 0.5 GB more while staging runs, plus the dashboard build (`tsc` and `vite`). It is worth watching on an 8 GiB machine. |
| Time | Backup dumps of all six stores: about 15 seconds. An auto-cut (tests, builds, smoke test, publish): about 5 minutes. | Estimated, not measured: restore under a minute; `uv sync` with a warm cache, tens of seconds per repo; `npm ci` and build, 1–2 minutes; boot and migrate, under 3 minutes; API steps, seconds; Musher test run, 1–3 minutes. **About 5–10 minutes per staging run.** Promotion adds the Musher wait (0 to 2 hours), about 15 seconds of dumps when migrations cross, and the restart plus two health checks (2–4 minutes). |
| Money | — | One small `haiku` Musher run per deploy. Not measured. |

## 12. Out of scope

- Staging the **spoke**. It keeps its own train-based sync and revert
  (§2.2). Nothing here changes `stack sync`.
- Moving the hub onto packaged trains or symlink-swapped build directories
  (`macos-distribution.md` keeps the hub source-run). A symlink swap would
  make rollback faster, but it needs a sudo change to the system daemon
  plists and changes auto-cut's assumptions.
- Zero-downtime deploys (`deploy-continuity.md` layers 3 and 4).
- Letting Musher merge pull requests, or any rule for which items may be
  merged automatically.
- Scrubbing the copied data (**Decided**: same machine, same owner).
- Exposing staging on the tailnet or the dashboard to other machines. Use
  `--keep` and look at it locally, or use an SSH tunnel.
- Performance or load testing. The smoke test proves the build boots,
  migrates and serves on real data, not that it is fast.
- A staging instance for repos outside the hub's four (walkthrough, for
  example).

## 13. Build plan (ordered, one item per agent hand-off)

1. **Backups skip staging databases.** Add `_staging` to the scratch
   pattern in `ops/hub/snowline-backup.sh` and to the docs. This is tiny,
   and it must land before item 4.
2. **Musher dispatch pause.** A marker file with an owner process id and
   an expiry. While it is valid, the drain loop starts no queued run and the
   watcher dispatches nothing. `/health` reports `paused` and the number of
   running runs. Tests cover expiry, so a stale marker is ignored. Repo:
   snowline-musher.
3. **Deploy package, model only.** The `build.json` model; resolving
   commits from `origin/main`; the staging layout; env templates for the
   six staging services; the pre-boot isolation guard (§5.3);
   `snowline deploy stage --dry-run` printing the plan. Pure and unit
   tested, with no subprocesses. Repo: Snowline.
4. **Restore and neutralise.** Pick the newest complete backup timestamp,
   apply the staleness rule, drop and create the `_staging` databases,
   `pg_restore`, run the §5.2 pass, and record each store's
   `alembic_version`. Integration tests use scratch databases.
5. **Build and boot staging.** Worktrees at the staged commits,
   `uv sync --frozen`, the dashboard build, starting the six services as
   supervised child processes, waiting for health, the after-boot check
   (§5.3), teardown, `--keep`, `deploy down`.
6. **Smoke test driver.** An MCP client against the staging gateway runs
   steps 2–8 of §7, including the throwaway bare repository and the Musher
   run, and computes migration-crossing. First live run by hand,
   stage-only.
7. **Reports and failure filing.** `deploy-report.json` and history; the
   `hub.deploy` block on `/standby` and the Standby panel row (dashboard);
   PM item filing, one item per build.
8. **Promotion, code-only path.** Pause and wait (§8.1), `autocut.lock`,
   fast-forward, `uv sync`, dashboard swap, `snowline-restart` with the
   longer budget, the health check (§8.3), automatic code rollback (§8.4).
   This path refuses migration-crossing builds until item 10 lands, with
   outcome `needs_attention` and a message saying so.
9. **Replication hold.** The marker, read by the SDK delivery loop (skip)
   and the ingest route (503 with `Retry-After`), and by pm's mirror hooks
   and reconcile loop (skip). Includes the expiry. Repos: Snowline (SDK)
   and snowline-pm. An SDK pin bump in pm follows.
10. **Promotion across migrations.** The pre-deploy dump of crossing stores
    under the hold; rollback by saving the held outbox rows, restoring, and
    rolling the code back; clearing the hold after the old code is healthy.
11. **Rollback drill.** A `--drill-fail-health` flag, for you only, forces
    the §8.3 check to fail after promotion. Run it once for a code-only
    build and once for a migration-crossing build on the real hub, at a
    quiet time, and record the results. Also stage a build with a
    deliberately broken migration on a branch (`--sha`) and confirm that
    staging stops it.
12. **Timer and runbook.** The `dev.snowline.deploy` LaunchAgent with its
    install script (like `install-backup-agent.sh`), the
    `deploy.enabled`/`deploy.disabled` markers, and a section in
    `docs/ops/hub-daemons.md` replacing "pull and restart" with
    `snowline deploy`. Turn the timer on only after item 11 and about five
    clean manual runs.

## 14. What I could not verify

- **The size of each live database.** I did not query the live Postgres
  server. I only measured the data directory (189 MB for all databases) and
  the dump sizes.
- **Whether the MacBook is paired right now** (active subscriptions in the
  hub's stores). I did not read the live databases. The design does not
  depend on it: §5.2 deactivates whatever is there.
- **Environment values.** I read only the *names* of variables in
  `~/.config/snowline/*.env`, not their values. I could not see whether the
  hub sets `SNOWLINE_SHADOW_TURNS_ENABLED` to a true value (it is listed in
  `governance.env`), and I found no `SNOWLINE_REPLICATION_SOURCE_ID` in
  those files. The table in §5.1 does not rely on either value.
- **The offsite copy.** Confirmed only through the backup log's `uploaded`
  lines. I did not list the bucket.
- **The GitHub block for the test run.** That `GH_CONFIG_DIR` and
  `GIT_CONFIG_GLOBAL` overrides leave a Musher test run with no GitHub
  credentials is the intended effect. Item 6 must test it.
- **Timings and cost.** How long a restore, a dashboard build and a `haiku`
  Musher run take, and what the run costs. Measuring them would have meant
  running them.
- **Old code against a newer schema.** That it fails to boot is inferred
  from reading `command.upgrade(cfg, "head")`, not tested.
- **Musher's watcher plans.** The hub's musher plist sets no
  `MUSHER_PROVIDER_URL`, so its watcher is dark today. I do not know when it
  will be turned on. §8.1 assumes it will be.
