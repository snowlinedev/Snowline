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
>
> **Revised 2026-12-25** after an independent review (7 blocking and 13
> non-blocking findings, each fixed here or raised as a question in §1) and
> to match three things that changed the day after it was written: the
> Musher watcher is now on for the hub runner; a provider-side dispatch
> pause exists (snowline-pm #278, snowline-musher #68); and the owner
> decided that a Musher pipeline may merge on a passing agentic review
> (decision 6f90a4fa on snowlinedev) and that specs get an agentic review
> and then his own (decision b863a6c1 on snowlinedev). The deploy step of
> Musher's pipelines is being specified in the Musher workflows spec, a
> draft at snowlinedev/snowline-musher#73, and depends on this spec.
> A second review round the same day (4 blocking, 10 non-blocking) is
> also folded in; it added question 17.

## Glossary

- **The mini, the hub.** The same machine: the Mac mini that runs the six
  live Snowline services. "Hub" names its role, "mini" the hardware.
- **The MacBook, the spoke.** The second machine. It runs a replicated copy
  of platform, governance, memory and pm from packaged release trains and
  is the warm standby.
- **Staging root.** `~/Library/Application Support/Snowline/staging/`. Every
  path written `staging/...` in this spec is under it (§4).
- **Build.** One commit id for each of the four hub repositories, staged and
  promoted together (§3).
- **Migration-crossing.** A build under which at least one store's database
  schema revision changes (§3).
- **Replication hold.** A marker that stops replication traffic in both
  directions for the length of a deploy (§8.5).
- **Service hold.** A marker that makes the hub's service wrappers wait
  instead of starting their service, so a database can be restored with
  nothing connected (§8.5).
- **Musher, run, watcher.** Musher starts headless agent runs against work
  items. Its watcher polls PM (the work-item provider) and claims flagged
  items by itself.
- **Dispatch pause.** PM's switch that stops every Musher runner from
  claiming new items (`pm__pause_dispatch`, `pm__resume_dispatch`,
  `pm__dispatch_status`).

## 0. Summary

Musher drives work items forward unattended, some of them Snowline's own
(its watcher has been on for the hub runner since 2026-12-25). Today a merged change reaches the hub by an agent session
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
three levels: an environment built from nothing with every kill switch set
and no credential; a pass over the restored data that disables pairing
subscriptions and cancels queued Musher runs before anything boots; and
checks before and after boot (§5). It then runs a smoke test through the real MCP surface:
create a scope and a work item, list it, pull a briefing, read governance
and memory, load the dashboard, and start a small Musher run against a
throwaway local git repository. If staging passes, promotion pauses Musher
dispatch and waits for in-flight runs to finish (up to a limit). It then
moves each hub checkout to exactly the staged commits, swaps in the
dashboard bundle staging built, restarts the services and runs a health
check. If that check fails, the hub rolls back by itself: code only when no
migration ran, or code plus a restore of all six stores from a dump
taken at the start of the deploy when one did. The result is written to a
report file, shown on the Standby panel, and filed as a PM work item when
something fails.

### Decisions needed from you

All are in §1 with a recommended answer; reply there by question number.
Questions 11 to 17 were added by the reviews of 2026-12-25. The ones that
shape the build most, by their numbers in §1:

- **Question 1, rollback across a migration** (§8.5): restore all six
  stores from a dump taken just before the restart, holding replication
  during the deploy so the spoke never sees events the restore would erase.
  Recommended. The other options are roll-forward only (the hub stays down
  until you act) and requiring backward-compatible migrations (a lasting
  discipline, plus a boot change to stop old code refusing a newer schema).
- **Question 2, long Musher runs** (§8.1): pause new dispatch, wait up to
  2 hours, then defer the deploy and say so. Never cancel a run
  automatically.
- **Question 11, a build that failed**: after a rollback on the hub,
  nothing is promoted automatically until you clear it.
- **Question 15, who protects the deploy machinery**: since Musher may now
  merge its own pull requests, a change to the deploy code or to staging's
  safety switches could reach the hub with no human step.
- **Question 17, the timer**: turning it on makes merge-to-deploy
  unattended, which no decision covers yet.

## 1. Open questions (answer in one pass)

Each has a recommended answer. Reply with the number and "yes" or your
alternative.

1. **Rollback when a migration has run on the hub.** Recommended: when any
   store's migration revision changes, take a fresh dump of **all six**
   stores immediately before the restart, under a replication hold (§8.5).
   On a failed health check, restore all six and the previous code. The
   cost is every write made to the hub during the few minutes of the
   deploy, lost on rollback (the held outbox rows are saved to a file
   first). Restoring all six from one instant is what keeps the stores
   consistent with each other; question 12 explains why restoring only the
   changed stores was dropped. The alternatives are roll-forward only, or
   backward-compatible migrations (§8.5).
2. **Musher runs still going when promotion is ready.** Recommended: pause
   new dispatch (queued runs stay queued), wait up to 2 hours for running
   runs, then resume Musher, record the deploy as `deferred`, and retry at
   the next trigger. Never cancel a run on its own. Only a human flag
   (`--cancel-runs`) may. The pause is PM's existing dispatch pause plus a
   small hold on Musher's own queue (§8.1), not a second pause switch.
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
   four repos is ahead of what the hub runs (§9). Answering yes here
   approves the manual command and the plan for a timer. It does **not**
   turn the timer on: that is question 17 and stays your own action. The
   timer also needs the answers to questions 11 and 14.
5. **How stale a copy is acceptable.** Recommended: the newest backup run
   whose dumps cover all six stores, refused when older than 3 hours.
   Backups run hourly, so a refusal means the backup job is broken, and that
   is reported as its own failure.
6. **What a build contains.** Recommended: all four repos (Snowline,
   snowline-pm, snowline-musher, snowline-marketing) and all six services,
   staged together every time, even when only one repo moved. Staging one
   service on its own would leave the combination untested. Which services
   are *restarted* on the hub is a separate choice, question 14.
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
   updated rather than duplicated). Question 13 asks whether those items
   are yours only.
9. **Bypass.** Recommended: `snowline deploy --skip-staging` exists for
   you only. Its use is recorded in the report and filed as a PM item. The
   timer and Musher never pass it. Nothing can enforce "you only": an agent
   session on the mini runs as the same user. So this is a convention with
   an audit record, unless you want the flag to demand a typed confirmation
   at a terminal (say so if you do).
10. **PM's mode in staging.** Recommended: role `primary` (the default, so
    the code the hub runs is what is tested), with no GitHub tokens and with
    the reconcile and scheduler loops disabled. The alternative,
    `SNOWLINE_PM_ROLE=spoke`, also blocks GitHub, but it changes PM's code
    paths (dispatch, mirror hooks, the provider surface) away from what the
    hub runs.
11. **A build that failed staging, was rolled back, or needs attention.**
    Recommended, two rules.
    (a) `staging_failed`: that set of four commits is not staged again by
    the timer until `origin/main` moves in at least one repo, or you clear
    it. Nothing reached the hub, and a new commit may be the fix.
    (b) `rolled_back` or `needs_attention`: the timer promotes **nothing**
    until you clear it (`snowline deploy clear`). Such a build passed
    staging and still failed on the hub, so staging cannot tell a fixed
    build from the same failure. With unattended merges `main` moves often;
    if a move lifted this, the failing change would be promoted again after
    every unrelated merge. The timer may still stage new builds and report
    whether they pass.
    Without any rule, the timer would repeat the stage, promote, fail and
    roll back cycle every 15 minutes.
12. **Keeping the stores consistent on a rollback.** Recommended: on a
    migration-crossing deploy, dump and restore **all six** stores from the
    same instant (about 15 seconds and 15 MB at today's sizes), not only
    the stores whose schema changed. A partial restore leaves writes that
    crossed two stores half there. Example: marketing's store watch files a
    PM item and records it as filed; pm alone is restored and the item is
    gone; marketing never files it again. Writes made during the window are
    still lost, but consistently, and only crossing deploys are affected.
    The alternative considered, having the gateway refuse writes during the
    window, cannot deliver "nothing is written": the gateway does not know
    which tools write, and writes also arrive by paths that are not gateway
    tool calls (the dashboard's `POST /ui-api/...` proxy, pm's
    recurring-work scheduler, governance's shadow runner, a service's own
    REST port such as Musher's `POST /runs`).
13. **Are deploy-failure items yours only?** Recommended: yes. They are
    filed `human_owned` and never flagged for Musher. With the watcher on,
    an ordinary bug on `snowlinedev/snowline` could be flagged and claimed,
    and an unattended run would then try to repair a failed deploy of the
    hub it is running on.
14. **Deploys that change nothing that runs, and which services restart.**
    Recommended, two rules. (a) When every changed path in a build is
    outside the code that runs (documentation, tests, this spec's own pull
    request), the timer fast-forwards the checkouts and records
    `no_runtime_change`: no staging, no Musher pause, no restart. The list
    of such paths lives in the deploy package and is short. (b) Otherwise
    staging still boots all six services, but promotion restarts only the
    services whose repository or locked dependencies changed. The
    alternative is to restart all six every time, which is simpler and costs
    a hub restart and a Musher pause of up to 2 hours for every merge.
15. **Protecting the deploy machinery from unattended merges.** When this
    spec was written, merging Snowline's own pull requests needed you. Since
    decision 6f90a4fa (snowlinedev, 2026-12-25) a Musher pipeline may merge
    on a passing agentic review. So a Musher change to the deploy package,
    to staging's environment templates and kill switches, to the data pass
    of §5.2, or to `ops/hub/` could merge and then be deployed with no human
    step. Recommended: a pull request that touches those paths always waits
    for you, the same way a spec does under decision b863a6c1. The rule
    belongs in the merge gate of the Musher workflows spec
    (snowlinedev/snowline-musher#73), with the path list owned by this spec
    (§9). Staging gives one further protection by itself: a deploy runs from
    the code the hub already had, so a broken deploy change is promoted by
    the old, working code and shows up at the deploy after.
16. **Does staging's Musher run its watcher?** The hub's does now.
    Recommended: yes, pointed at the staging gateway, with dispatch paused
    in the restored PM data before anything boots (§5.2). The watcher then
    polls staging's PM and claims nothing, which exercises the same code
    the hub runs, and the smoke test reads `musher__dispatch_status` to
    confirm it reports `paused`. The alternative, leaving the provider URL
    unset in staging, is safer by one step and leaves the watcher path
    untested by every deploy.
17. **Turning the timer on.** With the timer on and Musher merging, a
    change goes from merge to running on the hub with no human step.
    Decision 6f90a4fa allows the unattended merge and says nothing about
    deploy. Recommended: turning the timer on is your own explicit action
    (creating `~/.config/snowline/deploy.enabled`), taken after the
    rollback drills (§13 item 11) and about five clean manual runs, and
    recorded as a decision when you take it. No agent and no build item
    creates that marker.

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
  `127.0.0.1:8801`, pm `8802`, memory `8803`. Each daemon has `KeepAlive`
  true and `ThrottleInterval` 10: a stopped service is started again by
  launchd within about 10 seconds. Unloading a daemon (`launchctl bootout`)
  needs sudo. So the hub has no sudo-free way to keep one of these four
  services stopped (this matters in §8.5).
- musher and marketing run as **per-user LaunchAgents** in `gui/501`
  (`~/Library/LaunchAgents/dev.snowline.{musher,marketing}.plist`) from
  `~/Projects/snowline-musher` and `~/Projects/snowline-marketing`, ports
  8804 and 8805. Musher is per-user so that its runs inherit the login
  keychain (`claude`, `gh`); the installed plist carries no comment saying
  so, the reason is recorded in the project's working notes. Both run only
  while the owner has a GUI login session. A per-user agent can be unloaded
  and loaded again without sudo (`launchctl bootout` / `bootstrap` in
  `gui/501`; done on 2026-12-25 to change Musher's environment).
- Deploy is `git pull` (with `uv sync` when dependencies change) in each
  checkout, then a restart. `~/.local/bin/snowline-restart <svc>...` does the
  restart without sudo. It sends SIGTERM to the daemon processes (KeepAlive
  brings them back) or runs `launchctl kickstart -k` for the two agents,
  then waits up to 30 seconds for `/health` (the 30 is hard-coded) and
  checks for a new process id. It has no "stop" verb. The script exists
  only at that path on the mini; no repository holds it.
  `docs/ops/hub-daemons.md` says to check for an auto-cut in flight before
  restarting the platform.
- Every service migrates its own database to the newest Alembic revision as
  it boots (for example `_migrate_to_head` in `snowline_pm/app.py`, which is
  `command.upgrade(cfg, "head")`). There is no separate migration step, so
  the first boot of new code on the hub *is* the migration.
- The dashboard is a static bundle served from the platform checkout's
  `dashboard/dist` (`config.dashboard_dist()`; the hub's `platform.env` does
  not set `SNOWLINE_DASHBOARD_DIST`). It is rebuilt by `npm run build`,
  which builds into `dashboard/dist.staging` and renames it into place
  (`dashboard/scripts/promote-dist.mjs`, which moves the old tree to
  `dist.old` and then deletes it: no previous bundle is kept). That
  directory name has nothing to do with this spec's staging instance.
- The hub's gateway also has a seventh registered plugin, `walkthrough`,
  which runs on the MacBook and registers over the tailnet (seen in the
  hub's `GET /plugins` on 2026-12-25). It is not one of the hub's services.
  "The six services" in this spec means the six that run on the mini; the
  health checks require at least those six and ignore any other plugin.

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
hub healthy; milestone gate). "Clean" includes untracked files: the gate
reads `git status --porcelain`. On 2026-12-25 the report read `gated:
checkout:platform: working tree is dirty`, and the only entry was the
untracked `.worktrees/` directory that agent sessions create in the hub's
platform checkout (this spec's own worktree is in it). It then cuts the next patch train (tests in
scratch databases, wheel builds, a wheel boot smoke test against an
**empty** database, tags, GitHub releases) and commits the record. The
latest cut (v0.5.22) took about 5 minutes (23:32:06 to 23:37:10 UTC in
`autocut-report.json`); `docs/ops/hub-daemons.md` says about 6. A cut holds `~/Library/Application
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
| `snowline-restart` | Not reused as it is: its 30-second wait is hard-coded and no repository holds the script. The deploy package does the restart itself (SIGTERM for the four daemons, `launchctl kickstart -k` for the two agents, a new-process-id check) with its own health budget; stack sync found 30 seconds too short for boot migrations, hence its 120-second budget. The script stays for hand use. |
| PM's dispatch pause (`pm__pause_dispatch`, `pm__resume_dispatch`, `pm__dispatch_status`; snowline-pm #278, snowline-musher #68, merged 2026-12-24) | Reused to stop new watcher claims on every runner during promotion (§8.1). It lets started runs finish, and it does not stop Musher's own queue from starting runs that were queued by hand, so §8.1 adds a small hold for that. |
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
 "hub_before": {"<repo>": "<sha the hub's checkout was at when staging started>"},
 "hub_running": {"<service>": "<commit that service's /health reported when staging started, or null>"},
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

0. Promotion can start up to 24 hours after staging, and the hub can be
   changed in between (by hand, or with `--skip-staging`). So at its start,
   promotion reads the hub again and compares like with like:
   - each checkout's HEAD against `hub_before`;
   - each service's reported commit against `hub_running`;
   - each live store's `alembic_version` against the "before" of
     `migrations` (§6 makes that "before" the live revision).
   If any differs, promotion refuses with outcome `hub_changed` and the
   build must be staged again.
   A service's reported commit is **not** expected to equal its checkout's
   HEAD. It is the checkout's HEAD as cached when the process first
   answered `/health` (`sdk/.../train.py`), and HEAD moves without a
   restart in normal operation: auto-cut commits the train record
   (`release/cutter.py`), and question 14(a) fast-forwards without a
   restart. So a service running behind HEAD is accepted when the commits
   between the two touch only the non-runtime paths of question 14(a), and
   refused otherwise (someone pulled runtime code and did not restart).
   Musher (8804) and marketing (8805) report no commit on `/health` today;
   build item 3 adds it in both repos. Until then they are recorded as
   null and not compared, which is a stated gap.
1. Each hub checkout must be on `main`, with no changes to tracked files,
   and its HEAD must be an ancestor of the staged commit. Otherwise
   promotion refuses: someone changed the hub by hand.
2. `git merge --ff-only <sha>` moves `main` to exactly the staged commit,
   and a check confirms that HEAD equals it.
3. `uv sync --frozen` in each checkout installs from the same `uv.lock`
   that staging used (same commit), from the shared uv cache.
4. The dashboard is **not rebuilt** on the hub. The tree staging built is
   copied next to `dashboard/dist` and renamed into place, and its checksum
   is compared with `dashboard_dist`. Keeping the previous tree is new
   behaviour (`promote-dist.mjs` deletes it). The previous tree is moved to
   `staging/previous/dashboard-dist`, under the staging root and on the
   same volume, so the move is a rename. It is **not** kept inside the hub
   checkout: an untracked `dashboard/dist.previous` there would make the
   checkout dirty and gate every later auto-cut (§2.4;
   `dashboard/.gitignore` lists `dist/`, `dist.staging/` and `dist.old/`
   only).
5. After the restart, each service must be running under a new process id.

The deploy command rewrites the code it is running from: it runs from the
hub's platform virtual environment, and step 2 and 3 replace that code on
disk. So the deploy process imports its whole package, including the
rollback and reporting modules, before step 2, and nothing is imported
after. (`run-autocut.sh` avoids `uv run` for the same reason.)

What this does not prove: that the Python packages installed from the
cache are byte-identical. A frozen lockfile pins the versions and hashes,
and that is the same guarantee the hub has today.

## 4. The staging instance on the mini

**Decided:** on the Mac mini, on its own ports, with its own databases
restored from the last backup.

**Proposal: layout.** Everything lives under one root,
`~/Library/Application Support/Snowline/staging/` (the staging root),
never inside the hub checkouts. That keeps auto-cut's clean-checkout gate
and agents' worktrees out of the way. The same holds for everything
promotion keeps for rollback (§3 step 4, §8.5).

| Item | Hub | Staging |
|---|---|---|
| Code | `~/Projects/<repo>` on `main` | `staging/checkouts/<repo>`: a `git worktree` of each hub checkout, detached at the staged commit (shares the object store, so it is cheap) |
| Python environments | `<checkout>/.venv` | `staging/checkouts/<repo>/.venv`, built by `uv sync --frozen` |
| Dashboard | `snowline-platform/dashboard/dist` | built in the staging worktree (`npm ci && npm run build`), served by setting `SNOWLINE_DASHBOARD_DIST` |
| Databases | `snowline_{platform,governance,memory,pm,musher,marketing}` | `snowline_<store>_staging`. The deploy code refuses any target database name that does not end in `_staging`. |
| Ports | platform `100.81.176.75:8850` (+ door 8851), plugins `127.0.0.1:8801`–`8805` | platform `127.0.0.1:8950`, plugins `127.0.0.1:8901`–`8905`, all loopback. Verified free today with `lsof`. |
| Environment | `~/.config/snowline/<svc>.env`, plist variables | `staging/env/<svc>.env`, written fresh on each run from templates in the deploy package (§5). Nothing from the hub's env files is copied, so no token can leak in by accident. Each staging process is started with **only** that file's variables plus a short fixed list (`HOME`, `PATH`, `LANG`, `TMPDIR`); nothing is inherited from the shell that ran `snowline deploy` (§5.3). |
| Postgres role | `seanlynch` (the only role; local connections are `trust`) | `snowline_staging`, a role that can connect only to `_staging` databases (§5.3). Staging processes run with `PGUSER=snowline_staging`. |
| Processes | launchd labels `dev.snowline.<svc>` | child processes of the `snowline deploy` process. No launchd label, so nothing collides with the live labels. Stopped at the end unless `--keep`. |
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
| pm | Provider surface for Musher's watcher | inbound only | Polled only by staging's own Musher, and only if question 16 is answered yes; dispatch is paused in the restored data first (§5.2), so nothing can be claimed. The hub's Musher polls the hub's gateway and cannot reach a loopback port it was never given. | dispatch marks, dispatch flags on open items |
| musher | Drain loop | runs `claude` on each queued run: clones the repo, pushes a branch, `gh pr create` | Queued runs cancelled in §5.2. `MUSHER_ENABLED=1` stays on, because the smoke test needs one run. | **queued runs**: the restored copy would otherwise start real work against real repos |
| musher | Work-item watcher | polls `MUSHER_PROVIDER_URL` and creates runs | The hub's plist has set this to the hub gateway since 2026-12-25, so the watcher is live on the hub. In staging (question 16, recommended): set to the **staging** gateway `http://127.0.0.1:8950`, with dispatch paused in staging's PM data before boot, so the watcher polls and claims nothing. If question 16 is answered no: unset, and the watcher path is a stated coverage gap. Never the hub's URL: the pre-boot guard refuses it (§5.3). | none in Musher's store; the flags live in pm |
| musher | A run's own tools (`git push`, `gh`) | GitHub, with the host's credentials | Variables in staging Musher's environment, which the carrier passes to the run (`carrier.py`): `GH_CONFIG_DIR` pointing at an empty directory; `GIT_CONFIG_GLOBAL` pointing at an empty file; `GIT_CONFIG_NOSYSTEM=1`; `GIT_TERMINAL_PROMPT=0`; `GIT_SSH_COMMAND=/usr/bin/false`. With no global or system config the run has no git identity, so the same environment also sets `GIT_AUTHOR_NAME`, `GIT_AUTHOR_EMAIL`, `GIT_COMMITTER_NAME` and `GIT_COMMITTER_EMAIL` to a fixed staging identity; without them the smoke run's commit fails. Checked on the mini on 2026-12-25: with an empty `GH_CONFIG_DIR`, `gh auth status` reports not logged in; with only `GIT_CONFIG_GLOBAL` emptied, git still resolves `credential.helper=osxkeychain` from Xcode's system gitconfig and the login keychain holds a `github.com` entry, so an https push **would** authenticate; adding `GIT_CONFIG_NOSYSTEM=1` leaves no helper. A private key file exists in `~/.ssh`, which neither git override touches, hence `GIT_SSH_COMMAND`. Not checked: whether an ssh agent reachable from a run could be used some other way. The run's MCP set is fixed to staging's gateway by `--strict-mcp-config`. | none |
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
- pm: set the dispatch pause (`dispatch_controls`, `paused = true`, reason
  "staging copy"), so staging's own watcher claims nothing (question 16).
  This must be an upsert: the row is created lazily, so a hub that was
  never paused has none (`provider.py`). Otherwise nothing beyond the
  environment switches.
- marketing: nothing beyond the environment switches. Its pending rows can
  only be acted on by loops or credentials that are absent.

**Known coverage gap.** Because every replication subscription is
deactivated, the smoke test's writes do not travel the outbox path with an
active stream, which is what the hub runs. Staging proves a build boots,
migrates and serves on real data; it does not prove replication delivery
still works.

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
- **That guard is not enough by itself.** It screens only the values that
  were rendered. A variable that is not set falls back to the service's
  built-in default, and the defaults are the live ones: for example
  `DEFAULT_DATABASE_URL = "postgresql+psycopg:///snowline_musher"` and
  `DEFAULT_SNOWLINE_MCP_URL = "http://100.81.176.75:8850/mcp"` in
  `snowline_musher/config.py`. The templates ship with the deploy package
  the hub already runs, and the staged code is newer. A build that renames
  or adds a database or URL variable would therefore start a staging
  service against the **live** database and migrate it with untested code,
  which is the failure this spec exists to prevent. Further protections
  (all Proposal):
  - **Empty environment.** Staging processes start from nothing but their
    rendered file and the fixed list in §4, so a variable in the shell that
    ran the deploy cannot leak in.
  - **A database role that cannot reach live data (Proposal).** Staging
    processes connect as `snowline_staging` (`PGUSER`, which applies to any
    database URL that names no user, including a built-in default). That
    role owns the `_staging` databases, and `CONNECT` on the six live
    databases is revoked from `PUBLIC`, so a fallen-back default URL fails
    to connect and the service fails to boot. The live services connect as
    `seanlynch`, which owns the live databases and is unaffected. One-time
    setup: `CREATE ROLE`, six `REVOKE CONNECT ... FROM PUBLIC`. Read on
    2026-12-25: the cluster has one role (`seanlynch`) and `pg_hba.conf`
    trusts all local connections, so a new role needs no password.
    Confirmed by the second review, by reading: `PGUSER` reaches every
    service's connection, and the revoke harms no existing tool (the
    backup job runs as `seanlynch`). Build item 3 still tests both.
    The revoke is per database: it is lost when a live store is dropped and
    created again, and a new store starts without it. So before **every**
    staging boot the deploy asserts that
    `has_database_privilege('snowline_staging', <db>, 'CONNECT')` is false
    for every `snowline_*` database not ending in `_staging`, and refuses
    to boot otherwise.
  - **A check after boot.** The deploy reads `pg_stat_activity` and fails
    the run if any staging process id holds a connection to a database not
    ending in `_staging`. This only detects; the role is what prevents.
  - A non-database default (a URL) is caught the same way in spirit: the
    guard requires every URL and database variable named in a per-service
    required list to be present, and each repo carries one test that fails
    when a service's config module gains a URL or database default that the
    list does not name. The deploy **runs that one test** in each staging
    worktree before boot (it needs no database), because nothing else runs
    the staged code's tests and the hub's gateway trusts local callers.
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
- **Restore:** run by the deploy process as `seanlynch`:
  `dropdb --if-exists snowline_<store>_staging`, then
  `createdb -O snowline_staging snowline_<store>_staging`, then
  `pg_restore --no-owner --role=snowline_staging -d
  snowline_<store>_staging <dump>`, so the staging role owns the restored
  tables and can migrate them (the dumps contain no extensions).
- **A copy at the hub's schema revision.** The backup can be up to 3 hours
  old and the hub may have been deployed since. After the restore, each
  copy's `alembic_version` is compared with the live store's. Where they
  differ, the deploy takes a fresh `pg_dump` of that store and restores
  from it instead, so staging always migrates from the revision the hub is
  actually at, and the "before" in `build.json` is the live one.
- This is the scratch restore the backup docs already describe,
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
   could mirror even if a token were present. (Unverified: whether a
   `staging-smoke` org scope must exist first. If so the step creates it.)
4. **Write a work item.** `pm__create_work_item` on that scope with title
   `staging smoke <nonce>`, `origin=ai_generated`.
5. **List it.** `pm__list_work_items` on the scope must return the item
   with the nonce. `pm__get_work_item` by id must also return it.
6. **Briefing.** `pm__briefing` (portfolio-wide, so it runs over all the
   restored data) and `pm__whats_next` must return without an error and
   with a non-empty body.
7. **Other plugins, read-only.** `governance__list_decisions` (limit 1),
   `memory__memory_digest`, `marketing__store_status` (it must say
   dormant), `musher__list_runs` (no queued runs may remain) and, if
   question 16 is yes, `musher__dispatch_status` (the provider state must
   read `paused`; the step first waits for the watcher's first poll, shown
   by `seen_at`, since before it the state reads `unknown`). The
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
       branch and push it. Do not open a pull request: this repository
       has no GitHub remote."*
   - Musher's standing build prompt tells every run to open a pull request
     with `gh pr create` (`prompt.py`), and `gh` is blocked here. The pass
     rule below does not need a pull request, but it does depend on the run
     ending `succeeded` after that step cannot work. Build item 6 must
     confirm it on the first live run; if runs fail on it, the smoke run
     needs a run kind or prompt variant with no pull-request step.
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

- **Pause, in two parts.** A pause for watcher claims already exists and is
  reused; only the second part is new code.
  - *Watcher claims: PM's dispatch pause.* Promotion calls
    `pm__pause_dispatch` on the hub with a reason naming the build. From
    then on no runner, on any machine, claims a new item; runs already
    started finish. Promotion first reads `pm__dispatch_status`. If
    dispatch was already paused (by you, say), promotion leaves it paused
    at the end; it resumes only a pause it set itself, and it records which
    in the promotion journal (§8.2). PM's pause has no expiry, so a deploy
    that dies would leave dispatch paused: the journal is what lets the
    next `snowline deploy` see that and resume it.
  - *Runs already in Musher's queue: a drain hold (new, small).* PM's pause
    does not stop Musher's own queue from starting a run that was queued by
    hand through `start_run` or the REST surface (provider contract §3.4;
    `watcher.py` is the only reader of the pause). Promotion therefore also
    writes `~/.config/snowline/musher.hold`, holding the deploy's process id
    and an expiry (the waiting limit plus 30 minutes, so a dead deploy
    cannot hold Musher forever). While it is valid, the drain loop starts
    no queued run. Musher's `/health` and `dispatch_status` report the
    hold. This is the only new Musher code (§13 item 2).
- **Wait.** Poll the hub's `GET /runs?state=running` until it is empty.
- **Limit: 2 hours.** A run's default timeout is 3600 seconds
  (`DEFAULT_TIMEOUT_S`), so with dispatch paused a normal queue empties
  within the limit. A run started with a longer timeout (up to a week is
  allowed) hits the limit. Then promotion resumes dispatch (if it paused
  it), removes the drain hold, records
  outcome `deferred` with the run id, files it (§10), and tries again at
  the next trigger with the same staged build, provided `origin/main` has
  not moved. If it has moved, the next trigger stages a new build.
- **No pause that cannot succeed.** Before pausing, promotion reads the
  hub's running runs. If any run's remaining time (its timeout less its
  age) is longer than the limit, promotion records `deferred` without
  pausing at all. Otherwise a single long run would have the timer pause
  dispatch for 2 hours, defer, resume, and pause again at the next tick,
  leaving dispatch off for the whole run.
- **Never cancel.** Promotion never cancels a run on its own. Only
  `snowline deploy --cancel-runs`, typed by you, cancels the running runs
  and proceeds.
- The alternative, waiting without pausing for a natural gap between runs,
  may never find one when the watcher keeps the queue full. With the
  watcher on, that is today's behaviour, not a future one.
- **Runs on other machines.** PM's pause covers every runner. The wait in
  this section only watches the hub's own Musher. A run on another machine
  (none exists yet) would lose its Snowline calls during the restart; when
  a second runner exists, the wait must poll each registered runner.

### 8.2 Promotion steps

0. Read the hub again and refuse if it changed since staging (§3 step 0).
   Open the **promotion journal**,
   `staging/journal/<build id>.json`, and write to it before each step
   below: the step, what was set (pause, holds, locks) and what the hub
   looked like before. If the deploy process dies mid-promotion (a crash, a
   logout, a reboot), the markers expire but the new code may be up
   unchecked. The next `snowline deploy` of any kind reads an unfinished
   journal first and finishes it, by the last step written:
   - *before the restart (steps 1 to 4):* nothing new is running. Clear
     what the journal says was set (resume dispatch if this deploy paused
     it, remove the holds), record `deferred`.
   - *after the restart, before a verdict (steps 5 and 6):* run the hub
     health check and either complete the promotion or report
     `needs_attention`. It does not start a rollback after an unknown gap,
     because the replication hold may have expired and events flowed
     (§8.5).
   - *inside the rollback sequence (§8.5):* continue that sequence from
     the step after the last one written. Each step is written to be safe
     to repeat. If Musher and marketing were unloaded, load them again.
   Every `snowline deploy` that stages or promotes, manual ones included,
   takes `deploy.lock`, so recovery and a new deploy cannot overlap.
1. Pause dispatch, set the drain hold and wait for idle (§8.1).
2. Take `autocut.lock` (the same `flock` auto-cut uses). A cut in flight
   (about 5 to 6 minutes) is waited for. Holding the lock means no cut
   starts during the restart. That matters because a platform restart
   during a cut leaves the train half-published
   (`docs/ops/hub-daemons.md`). The **staging phase takes the same lock**
   for its build-and-boot steps and is skipped while a cut is running: a
   dashboard build, six more services and a model run on top of a cut's
   test run is too much for an 8 GiB machine.
3. If the build is migration-crossing (§3), set the replication hold and
   take the pre-deploy dump of all six stores (§8.5).
4. For each repo: fast-forward to the staged commit and run
   `uv sync --frozen` (§3). Swap the dashboard bundle.
5. Restart the services (the deploy package's own restart, §2.6), platform
   last, using a 180-second health budget for any service in `migrations`.
   Which services: all six, or only those whose repository or locked
   dependencies changed, per question 14.
6. Run the hub health check (§8.3).
7. **Pass:**
   - clear the replication hold;
   - keep `staging/previous/dashboard-dist` until the next successful
     deploy replaces it;
   - release the locks, remove the drain hold and resume dispatch if this
     deploy paused it;
   - close the journal and write the report.
8. **Fail:** roll back (§8.4, §8.5), run the health check again, release,
   quarantine the build (question 11), report and file.

### 8.3 Hub health check

**Proposal.** The hub is healthy when, within 180 seconds of the last
restart, all of the following hold:

- each service's own `/health` returns 200;
- the platform's `/health` returns 200;
- the platform's `GET /plugins` lists at least the six services of the
  mini, each `up` (another plugin, such as the MacBook's `walkthrough`, is
  ignored).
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
  it should. Because `origin/main` is still ahead, the timer would stage
  the same build again at its next tick; the quarantine of question 11 is
  what stops that.
- `uv sync --frozen`, move `staging/previous/dashboard-dist` back, restart
  the services that were restarted, then run the health check again.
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
| **B. Restore from a pre-deploy dump, under a replication hold (recommended)** | Promotion dumps all six stores just before the restart (question 12). On failure: hold the services, roll the code back, restore the stores, release the hold, and check again, in the order given under "The rollback sequence" below. | New code: a hold switch in the SDK and pm (below) and a service hold in the wrapper. About 15 seconds of `pg_dump` per crossing deploy at today's sizes. Replication lags by the length of the deploy, a few minutes. **Writes made to the hub between the dump and the rollback are lost.** The window is bounded by the health budget, a few minutes. Musher is paused during it, but the remote surface, agent sessions and marketing's loop are not, so their writes in the window are lost too. Because all six stores go back to the same instant, nothing is left half there (question 12). Held outbox rows are saved to a file before the restore, so those writes can be replayed by hand. |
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

**The MacBook during the window.** Its failover front switches to the
spoke after two failed 5-second probes of the hub (`front.py`), so a
session there can write to the spoke while the hub restarts or is held.
Those writes are not lost: the spoke keeps them pending while the hub
answers 503, and they are delivered and applied after the hold clears,
onto the new schema on success or the restored one on rollback.

**The rollback sequence (Proposal).** "Stop the services, restore, roll
back, restart" cannot be done as four plain steps on the hub. The four
daemons come back within about 10 seconds of being stopped and cannot be
unloaded without sudo (§2.1). In the naive order the new code would start
again during the restore and migrate the restored database a second time;
with the code rolled back first, the old code would crash-loop on the
newer schema and could connect in the middle of the restore. The sequence
that works:

1. **Set the service hold**, `~/.config/snowline/service.hold`: the
   deploy's process id, an expiry, and the list of held services. New code
   in `run-service.sh` (the wrapper the four daemons already run): while a
   valid hold names its service, the wrapper waits and logs instead of
   starting uvicorn. The daemon plists do not change, so no sudo is
   needed, and the wrapper is read fresh at every start. The expiry is 30
   minutes, renewed by the deploy while it is alive; an expired hold is
   ignored, so a dead deploy cannot keep the hub down.
2. **Stop every service.** SIGTERM the daemons; launchd starts their
   wrappers again, and the wrappers wait on the hold. For the two per-user
   agents (musher, marketing), `launchctl bootout` in `gui/501`, which
   needs no sudo.
3. **Confirm nothing is connected** to the six stores (`pg_stat_activity`),
   other than the deploy itself. The hourly backup's `pg_dump` is such a
   connection: wait for it (it takes about 15 seconds). If some other
   connection remains after a few minutes (an agent's `psql`, for
   example), stop here: clear the service hold so the services come back
   on the new code as they were, and report `needs_attention`. Never
   force-drop a connection.
4. **Save the held outbox rows** (as described under the replication
   hold above).
5. **Roll the code back** (§8.4: reset, `uv sync --frozen`, dashboard).
   Code goes back *before* the data on purpose. If the deploy dies after
   this step, the wrappers start the old code once the hold expires; on a
   database not yet restored the old code refuses to boot (first fact
   above), which is the safe failure. The other order would start the new,
   failing code on a restored database and migrate it again.
6. **Restore each store into a fresh database and swap by rename.**
   `pg_restore --clean` into the existing database is **not** used: it
   drops only objects named in the dump, so a table the failed migration
   added either survives the restore (and the next deploy's `create_table`
   fails) or, when it has a foreign key to an existing table, makes the
   drop of that table fail and aborts the whole restore. Instead, for each
   store:
   - `createdb snowline_<store>_restore`, then `pg_restore --no-owner` of
     the pre-deploy dump into it (`_restore` is already a scratch name the
     backup job skips);
   - `ALTER DATABASE snowline_<store> RENAME TO snowline_<store>_failed`;
   - `ALTER DATABASE snowline_<store>_restore RENAME TO snowline_<store>`;
   - `REVOKE CONNECT ON DATABASE snowline_<store> FROM PUBLIC` on the new
     database, and the same on `_failed` (§5.3: the revoke does not follow
     a rename onto a new database).
   A rename needs no connection to either database, which steps 2 and 3
   ensure. The `_failed` database is kept for inspection until the next
   successful deploy drops it; build item 1 adds `_failed` to the backup
   job's scratch names. If a restore fails before the renames, the live
   database is untouched and the outcome is `needs_attention`.
7. **Clear the service hold.** The waiting wrappers start the old code on
   the restored schema; `launchctl bootstrap` loads the two agents again.
8. Run the hub health check, then clear the replication hold.

Each step is written to the promotion journal first (§8.2), and each is
safe to repeat, so a later `snowline deploy` can continue from where a
dead one stopped.

There is no good alternative without the wrapper change: with the daemons
crash-looping on the old code, a connection can exist at the moment of the
rename and the rename then fails. If the wrapper change is not wanted, the
honest fallback is option A for crossing builds.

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
- `snowline deploy clear <build id>` lifts a quarantine (question 11).
- Flags for you only: `--skip-staging`, `--cancel-runs`. "For you only" is
  a convention plus an audit record (question 9): every use is written to
  the report and filed. Nothing technical stops an agent session on the
  mini from typing them.

**Automatic (proposal, after about five clean manual runs).** A per-user
LaunchAgent, `dev.snowline.deploy`, runs `snowline deploy --auto` every 15
minutes, installed like the backup agent (no sudo). `--auto` runs only when
`~/.config/snowline/deploy.enabled` exists and `deploy.disabled` does not
(the same two-marker convention as auto-cut). It does nothing unless some
repo's `origin/main` is ahead of the hub. It takes its own `deploy.lock`.
It also does nothing for a quarantined build, promotes nothing while a
rollback is uncleared (question 11), and only fast-forwards, with no
staging and no restart, when nothing that runs changed (question 14).

It must run in `gui/501` because of the Musher test run (§4). It cannot
run inside the platform process as auto-cut does, because promotion
restarts the platform and would kill itself.

**Musher never deploys from inside a run.** A run that triggered a deploy
would itself be "in flight", so the deploy would wait on it forever. If the
wait were skipped, the musher restart would kill the run.

**Today (2026-12-25).** Musher's watcher is on for the hub runner. A
Musher build run opens a pull request and a review run follows; Musher
itself does not merge (`musher.md` §3 and §6). On the first two
watcher-dispatched items an agent session did the rest: it fixed the
review's findings, ran the tests, merged, and deployed by hand (decision
9ce14c69: agents deploy the hub continuously).

**What the owner decided on 2026-12-25**, both on snowlinedev:

- Decision 6f90a4fa: a Musher pipeline may go through to the merge without
  him, on a passing agentic review. It does not cover deploying.
- Decision b863a6c1: specs get an agentic review and then his own, and are
  never merged unattended.

The pipeline that will do the merging, and later the deploying, is being
specified in the Musher workflows spec (draft, snowlinedev/snowline-musher#73).
Its deploy step is this spec's `snowline deploy`; that spec says its
deploy step is blocked until this one is built.

**Once staging exists:**

- The hand deploy after a merge becomes the timer: merge, then within 15
  minutes the build is staged, promoted when Musher is idle, and rolled back
  by itself if the hub fails its check.
- An agent session that would have run `git pull` plus `snowline-restart`
  runs `snowline deploy` instead. That should be recorded as the deploy
  rule, superseding the raw pull-and-restart in `docs/ops/hub-daemons.md`.

**What still needs you:**

- Merging is **no longer** on this list as a general rule (decision
  6f90a4fa). Staging proves a change does not brick the hub; it does not
  prove the change is right, and from now on the agentic review is what
  stands in for you there. The consequence for staging is question 15:
  once Musher merges and the timer deploys, a change to the deploy package,
  to staging's environment templates and kill switches, to the §5.2 data
  pass, or to `ops/hub/` could reach the hub with no human step.
  Recommended there: pull requests touching these paths always wait for
  you. The path list, owned by this spec:
  - `src/snowline_platform/deploy/**` (the package this spec adds),
    including its environment templates and required-variable lists;
  - `ops/hub/**` (service wrappers, backup script, daemon plists);
  - the replication hold and service hold readers in the SDK, pm and
    `run-service.sh`;
  - Musher's drain hold and its run guard and envelope.
- Specs, including this one (decision b863a6c1).
- Any `needs_attention` outcome: a rollback whose health check also failed.
- A deferral caused by a run longer than 2 hours, if you want it cleared
  sooner.
- Turning the timer on (question 17): creating `deploy.enabled` is your
  action alone, because it makes merge-to-deploy unattended and no
  decision covers that yet.
- Using `--skip-staging` or `--cancel-runs`, and clearing a quarantine or
  a stop after a rollback (question 11).
- Every deploy-failure item, if question 13 is answered yes.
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
  - Outcomes: `noop`, `no_runtime_change`, `passed_promoted`,
    `staging_failed`, `backup_stale`, `hub_changed`, `deferred`,
    `rolled_back`, `needs_attention`, `quarantined`, `skipped_staging`,
    `locked`.
- **Standby panel.** The hub platform reads the report from disk into a new
  `hub.deploy` block on `GET /standby` and `health.standby`, beside
  `hub.autocut`. The dashboard's Standby page shows it as a row: last
  deploy, outcome, build, and a link to the PM item. You see it where you
  already look for hub readiness.
- **A PM work item.** Every outcome except `noop`, `no_runtime_change`,
  `passed_promoted`, `quarantined` and `locked` files a bug on
  `snowlinedev/snowline` through the **hub's** gateway
  (`origin=ai_generated`). Recommended (question 13): the item is marked
  `human_owned` (`pm__set_human_owned`) and is never flagged for dispatch,
  so Musher's watcher cannot claim it and try to repair a failed deploy of
  the hub it runs on. The title is
  `Deploy <build id>: <outcome> at <step>`. The body holds the error, the
  log path and the commits.
  - It is one item per build. A failed build is quarantined, and after a
    rollback nothing is promoted until you clear it (question 11), so the
    timer does not fail it again; a later run of the same build
    happens only after you clear it, and then adds a note
    (`pm__add_work_item_note`) rather than a new item. A later success of
    the same build completes it.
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
| Memory | The mini has 8 GiB. The hub's six service processes use about 50–115 MB each (`ps`). | About 0.5 GB more while staging runs, plus the dashboard build (`tsc` and `vite`). It is worth watching on an 8 GiB machine, which is why staging takes `autocut.lock` and never overlaps a cut (§8.2). It can still overlap live Musher runs (up to 2 at once). |
| Time | Backup dumps of all six stores: about 15 seconds. An auto-cut (tests, builds, smoke test, publish): about 5 to 6 minutes. | Estimated, not measured: restore under a minute; `uv sync` with a warm cache, tens of seconds per repo; `npm ci` and build, 1–2 minutes; boot and migrate, under 3 minutes; API steps, seconds; Musher test run, 1–3 minutes. **About 5–10 minutes per staging run.** Promotion adds the Musher wait (0 to 2 hours), about 15 seconds of dumps when migrations cross, and the restart plus two health checks (2–4 minutes). |
| Money | — | One small `haiku` Musher run per deploy. Not measured. |

## 12. Out of scope

- Staging the **spoke**. It keeps its own train-based sync and revert
  (§2.2). Nothing here changes `stack sync`.
- Moving the hub onto packaged trains or symlink-swapped build directories
  (`macos-distribution.md` keeps the hub source-run). A symlink swap would
  make rollback faster, but it needs a sudo change to the system daemon
  plists and changes auto-cut's assumptions.
- Zero-downtime deploys (`deploy-continuity.md` layers 3 and 4).
- How Musher merges pull requests and which may merge unattended. That is
  decided (6f90a4fa, b863a6c1 on snowlinedev) and is specified in the
  Musher workflows spec (snowlinedev/snowline-musher#73). This spec only
  supplies the list of paths that should always wait for the owner
  (question 15, §9).
- Scrubbing the copied data (**Decided**: same machine, same owner).
- Exposing staging on the tailnet or the dashboard to other machines. Use
  `--keep` and look at it locally, or use an SSH tunnel.
- Performance or load testing. The smoke test proves the build boots,
  migrates and serves on real data, not that it is fast.
- A staging instance for repos outside the hub's four (walkthrough, for
  example).

## 13. Build plan (ordered, one item per agent hand-off)

1. **Backups skip staging databases.** Add `_staging` to the scratch
   pattern in `ops/hub/snowline-backup.sh` and to the docs, and `_failed`
   (§8.5 step 6). This is tiny, and it must land before item 4.
2. **Musher drain hold.** A marker file with an owner process id and an
   expiry. While it is valid, the drain loop starts no queued run.
   `/health` and `dispatch_status` report the hold and the number of
   running runs. Tests cover expiry, so a stale marker is ignored. Watcher
   claims need no new code: promotion uses PM's existing dispatch pause.
   Repo: snowline-musher.
3. **Deploy package, model only.** The `build.json` model; resolving
   commits from `origin/main`; the staging layout; env templates for the
   six staging services with their required-variable lists; the pre-boot
   isolation guard (§5.3); the empty-environment launch; the five git and
   `gh` variables for staging Musher; quarantine state and
   `deploy clear`; the "nothing that runs changed" path list;
   `snowline deploy stage --dry-run` printing the plan. Pure and unit
   tested, with no subprocesses. Also here: the one-time
   `snowline_staging` Postgres role and the revoke on the live databases,
   with a check that the live services and the backup job still connect,
   and the per-boot privilege assertion (§5.3). Also: the per-repo test
   for new URL or database defaults; the staging git identity; and
   `/health` reporting the running commit in **snowline-musher** and
   **snowline-marketing**, which do not report one today (§3 step 0).
   Repos: Snowline, snowline-musher, snowline-marketing, snowline-pm (its
   copy of the defaults test).
4. **Restore and neutralise.** Pick the newest complete backup timestamp,
   apply the staleness rule, drop and create the `_staging` databases,
   `pg_restore`, run the §5.2 pass, and record each store's
   `alembic_version`. Integration tests use scratch databases.
5. **Build and boot staging.** Worktrees at the staged commits,
   `uv sync --frozen`, the dashboard build, starting the six services as
   supervised child processes, waiting for health, the after-boot checks
   (§5.3, including the `pg_stat_activity` check), teardown, `--keep`,
   `deploy down`. Staging holds `autocut.lock` for this phase.
6. **Smoke test driver.** An MCP client against the staging gateway runs
   steps 2–8 of §7, including the throwaway bare repository and the Musher
   run, and computes migration-crossing. First live run by hand,
   stage-only. That run must confirm two things read but not tested: the
   test run cannot authenticate to GitHub by https or ssh, and it ends
   `succeeded` although `gh pr create` cannot work.
7. **Reports and failure filing.** `deploy-report.json` and history; the
   `hub.deploy` block on `/standby` and the Standby panel row (dashboard);
   PM item filing, one item per build, human-owned if question 13 is yes.
8. **Promotion, code-only path.** The re-read of the hub and the promotion
   journal with its recovery on the next run (§8.2 step 0); pause, drain
   hold and wait (§8.1); `autocut.lock`; fast-forward; `uv sync`; dashboard
   swap with the previous tree kept under the staging root; the deploy
   package's own restart with the longer budget; the health check (§8.3);
   automatic code rollback (§8.4); quarantine on failure.
   This path refuses migration-crossing builds until item 10 lands, with
   outcome `needs_attention` and a message saying so.
9. **Replication hold.** The marker, read by the SDK delivery loop (skip)
   and the ingest route (503 with `Retry-After`), and by pm's mirror hooks
   and reconcile loop (skip). Includes the expiry. Repos: Snowline (SDK)
   and snowline-pm. An SDK pin bump in pm follows.
10. **Promotion across migrations.** The service hold in `run-service.sh`
    (with its expiry and renewal); the pre-deploy dump of all six stores
    under the replication hold; the rollback sequence of §8.5 (hold, stop,
    confirm no connections, save the held outbox rows, code back, restore
    into fresh databases and swap by rename, release), each step journaled
    and safe to repeat; clearing the replication hold after the old code
    is healthy.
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
- **The GitHub block for the test run.** Checked by hand on the mini on
  2026-12-25 (§5.1): `gh` is logged out under an empty `GH_CONFIG_DIR`, and
  git resolves no credential helper only when `GIT_CONFIG_NOSYSTEM=1` is
  set as well. Not checked: the same from inside a real Musher run, ssh
  agent behaviour, and whether auto mode lets the test run push to a local
  bare repository. Item 6 must test them.
- **The staging database role.** That `PGUSER` reaches every service's
  connection, and that revoking `PUBLIC` connect on the live databases
  breaks nothing else on the mini: confirmed by reading in the second
  review, not run.
- **The service hold.** That a wrapper waiting on a hold is treated by
  launchd as a running job for as long as needed. It is how the wrapper's
  existing waits for Postgres and the tailnet address already behave, but
  those are bounded at minutes.
- **Each service's reported commit.** Checked in the second review and
  the first draft's assumption was false: platform, governance, memory and
  pm report the checkout HEAD cached at first `/health`; musher and
  marketing report none (§3 step 0, build item 3).
- **The rollback restore.** An earlier draft used
  `pg_restore --clean --single-transaction`, which does not return a
  database to its pre-deploy state (§8.5 step 6); that is from documented
  behaviour, not run. The rename swap that replaces it is also not run;
  the drill in build item 11 is its test.
- **The spoke's writes during a hold** (§8.5): that they stay pending and
  apply cleanly afterwards follows from the 503 rule and is not tested.
- **Timings and cost.** How long a restore, a dashboard build and a `haiku`
  Musher run take, and what the run costs. Measuring them would have meant
  running them.
- **Old code against a newer schema.** That it fails to boot is inferred
  from reading `command.upgrade(cfg, "head")`, not tested.
- **Staging Musher's watcher against a paused staging PM** (question 16).
  The hub's watcher has been on since 2026-12-25; that a staging watcher
  claims nothing when the restored data is paused follows from the
  provider code (nothing is served while paused) and is not tested.
- **Other plugins.** Only the six services on the mini are covered. The
  MacBook's `walkthrough` plugin registers with the hub and is neither
  staged nor restarted.
