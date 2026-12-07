#!/bin/bash
# Hourly backup of every live Snowline Postgres store. Run by the per-user
# LaunchAgent ops/hub/launchagents/dev.snowline.backup.plist (installed by
# ops/hub/install-backup-agent.sh). One-shot: it dumps, prunes and exits; a
# failed run is a skipped hour, and the next fire takes a fresh dump.
#
# The stores (one database per service) are the only copy of scopes,
# milestones, work items, decisions, artifacts and memory: none of it is in
# git. Decision 7deeb616 governs: hourly, off-machine, secrets NOT backed up.
#
# Off-machine means a Tigris (S3-compatible) bucket: each dump is uploaded as
# soon as it is written, and a store counts as backed up only when its upload
# was confirmed. The local folder is a plain folder on this disk, not a
# synced one. The bucket name, endpoint and keys come from
# ~/.config/snowline/backup.env (AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY,
# AWS_ENDPOINT_URL_S3, AWS_REGION, BUCKET_NAME); they are never logged.
#
# Retention, the same locally and in the bucket: every dump for
# SNOWLINE_BACKUP_HOURLY_DAYS (default 2), then each day's earliest dump up
# to SNOWLINE_BACKUP_RETENTION_DAYS (default 30). A store's newest three
# dumps are kept whatever their age.
#
# Fetch a dump from the bucket (then restore it as below):
#   set -a; . ~/.config/snowline/backup.env; set +a
#   printf 'user = "%s:%s"\n' "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" \
#     | curl -fsS -K - --aws-sigv4 "aws:amz:$AWS_REGION:s3" -o <dump> \
#         "$AWS_ENDPOINT_URL_S3/$BUCKET_NAME/db-backups/<store>-<stamp>Z.dump"
# (list what is there with the same command and the URL
#  "$AWS_ENDPOINT_URL_S3/$BUCKET_NAME?list-type=2&prefix=db-backups/")
# Restore one store (destructive, to the live DB):
#   pg_restore --clean --if-exists --no-owner -d snowline_pm <dump>
# Restore to a scratch DB to inspect first:
#   createdb snowline_restore && pg_restore --no-owner -d snowline_restore <dump>
#
# Overrides (environment): SNOWLINE_BACKUP_DIR (local folder),
# SNOWLINE_BACKUP_RETENTION_DAYS, SNOWLINE_BACKUP_HOURLY_DAYS,
# SNOWLINE_BACKUP_DBS (space-separated store list, replacing the catalog
# lookup), SNOWLINE_BACKUP_ENV (the bucket env file), SNOWLINE_BACKUP_PREFIX
# (key prefix in the bucket, default "db-backups/").
# Exit: 0 all stores dumped and uploaded; 1 a store failed to dump or upload;
# 75 another run holds the lock.
set -uo pipefail
export PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin"

log() { echo "$(date -u +%FT%TZ) $*"; }
# Every run ends with one "run exit <code>" line, whatever the path; the
# installer reads it.
trap 'log "run exit $?"' EXIT

# One run at a time: a kernel flock on fd 9, which this shell keeps open for
# its whole life (perl only takes the lock on it). The kernel drops the lock
# when the process dies, however it dies: no stale lock, no takeover race.
LOCK="$HOME/Library/Application Support/Snowline/backup.lock"
mkdir -p "$(dirname "$LOCK")" && exec 9>>"$LOCK" || { log "cannot open the lock $LOCK" >&2; exit 2; }
/usr/bin/perl -e 'use Fcntl ":flock"; open(my $fh, ">&=", 9) or exit 2; exit(flock($fh, LOCK_EX | LOCK_NB) ? 0 : 1)'
case $? in
    0) ;;
    1) log "another backup run holds the lock; stepping aside"; exit 75 ;;
    *) log "cannot take the lock $LOCK" >&2; exit 2 ;;
esac
# bash runs a trap only when the foreground command returns, so each dump runs
# in the background and is waited for; a TERM (bootout, logout) then removes
# the partial at once.
OUT=""; CHILD=""
trap 'log "interrupted"; [ -z "$CHILD" ] || kill "$CHILD" 2>/dev/null; [ -z "$OUT" ] || rm -f "$OUT.partial"; exit 143' TERM INT HUP
log "run start"

DEST="${SNOWLINE_BACKUP_DIR:-$HOME/Library/Application Support/Snowline/db-backups}"
RETENTION_DAYS="${SNOWLINE_BACKUP_RETENTION_DAYS:-30}"
HOURLY_DAYS="${SNOWLINE_BACKUP_HOURLY_DAYS:-2}"
case "$RETENTION_DAYS" in ''|*[!0-9]*|0) log "bad SNOWLINE_BACKUP_RETENTION_DAYS: '$RETENTION_DAYS'" >&2; exit 2 ;; esac
case "$HOURLY_DAYS" in ''|*[!0-9]*|0) log "bad SNOWLINE_BACKUP_HOURLY_DAYS: '$HOURLY_DAYS'" >&2; exit 2 ;; esac
PREFIX="${SNOWLINE_BACKUP_PREFIX:-db-backups/}"

# The bucket. A missing or incomplete env file does not stop the local dumps,
# but every store then counts as failed: a dump that never left this disk is
# not a backup.
BUCKET_ENV="${SNOWLINE_BACKUP_ENV:-$HOME/.config/snowline/backup.env}"
BUCKET_URL=""
if [ -r "$BUCKET_ENV" ]; then
    set -a; . "$BUCKET_ENV"; set +a
    if [ -n "${AWS_ACCESS_KEY_ID:-}" ] && [ -n "${AWS_SECRET_ACCESS_KEY:-}" ] && [ -n "${AWS_ENDPOINT_URL_S3:-}" ] && [ -n "${BUCKET_NAME:-}" ]; then
        BUCKET_URL="${AWS_ENDPOINT_URL_S3%/}/${BUCKET_NAME}"
    else
        log "$BUCKET_ENV is missing a bucket setting; dumps will not be uploaded" >&2
    fi
else
    log "cannot read $BUCKET_ENV; dumps will not be uploaded" >&2
fi
# One signed request to the bucket. The keys go to curl on stdin, so they are
# never in a process listing or the log. (curl does not inherit the lock fd.)
# No overall time cap, so a large dump is not cut off: a request is dropped
# only when it moves under 1 KB/s for a minute.
s3() {
    printf 'user = "%s:%s"\n' "$AWS_ACCESS_KEY_ID" "$AWS_SECRET_ACCESS_KEY" \
        | curl -sS --fail --connect-timeout 20 --speed-limit 1024 --speed-time 60 -K - \
            --aws-sigv4 "aws:amz:${AWS_REGION:-auto}:s3" "$@" 9>&-
}
# A dropped connection is retried: about one request in a hundred to the
# bucket is reset while connecting, and curl's plain --retry does not cover
# that. Only for requests that are safe to repeat and write nothing to stdout.
RETRY="--retry 3 --retry-all-errors --retry-delay 3"
# Upload one dump and confirm the bucket holds all of it.
upload() {   # <local file> <key>
    local size remote
    size="$(stat -f %z "$1")" || return 1
    s3 $RETRY -o /dev/null -T "$1" "$BUCKET_URL/$2" || return 1
    remote="$(s3 $RETRY -o /dev/null -I -w '%header{content-length}' "$BUCKET_URL/$2")" || return 1
    [ "$remote" = "$size" ]
}
# Which of a store's dumps have aged out. stdin: file or key names, one per
# line; stdout: the names to delete. Other names are ignored.
expired() {   # <store>
    sed -nE "s/^(${1}-([0-9]{8}-[0-9]{6})Z?\.dump)$/\2 \1/p" \
        | sort -r | tail -n +$((KEEP + 1)) | sort \
        | awk -v hourly="$HOURLY_CUTOFF" -v oldest="$CUTOFF" '
            $1 < oldest { print $2; next }
            $1 >= hourly { next }
            seen[substr($1, 1, 8)]++ { print $2 }'
}
mkdir -p "$DEST" || { log "cannot create $DEST" >&2; exit 2; }
umask 077   # dumps hold every store's data: owner-only

# At boot launchd can fire this before Postgres (the owner's agent) is up.
waited=0
until pg_isready -q; do
    [ "$waited" -ge 120 ] && { log "postgres not ready after 120s; trying anyway"; break; }
    sleep 5; waited=$((waited + 5))
done

# The store list: every snowline_* database the server has, minus scratch ones,
# so a new service's store is covered from its first hour. If the catalog
# cannot be read, the known stores are tried (and fail loudly if absent).
FALLBACK="snowline_governance snowline_marketing snowline_memory snowline_musher snowline_platform snowline_pm"
SCRATCH='(_(test|dryrun|e2e|restore)(_|$)|^snowline_dev$)'
if [ -n "${SNOWLINE_BACKUP_DBS:-}" ]; then
    DBS="$SNOWLINE_BACKUP_DBS"
elif CATALOG="$(psql -X -At -d postgres -c "select datname from pg_database where datname like 'snowline\_%' and datallowconn and not datistemplate order by 1")"; then
    DBS="$(printf '%s\n' "$CATALOG" | grep -Ev "$SCRATCH" | tr '\n' ' ')"
    [ -n "${DBS// /}" ] || { log "no snowline_* stores in the catalog (wrong cluster?); trying the known list" >&2; DBS="$FALLBACK"; }
else
    log "could not read the catalog; trying the known list" >&2
    DBS="$FALLBACK"
fi

STAMP="$(date -u +%Y%m%d-%H%M%S)Z"
CUTOFF="$(date -u -v-"${RETENTION_DAYS}"d +%Y%m%d-%H%M%S)"
HOURLY_CUTOFF="$(date -u -v-"${HOURLY_DAYS}"d +%Y%m%d-%H%M%S)"
KEEP=3   # a store's newest three dumps are kept whatever their age
FAILED=""
for DB in $DBS; do
    OUT="$DEST/${DB}-${STAMP}.dump"
    # Dump to .partial, check the archive reads back, then rename: an
    # interrupted or truncated dump never looks like a complete backup.
    # --lock-wait-timeout: a migration holding ACCESS EXCLUSIVE must not be
    # blocked by the dump; better a failed store this hour.
    pg_dump -Fc --lock-wait-timeout=60000 "$DB" > "$OUT.partial" 9>&- &   # (the dump does not inherit the lock fd)
    CHILD=$!; wait "$CHILD"; rc=$?; CHILD=""
    FILE="${DB}-${STAMP}.dump"
    if [ "$rc" -eq 0 ] && pg_restore -l "$OUT.partial" > /dev/null && mv "$OUT.partial" "$OUT"; then
        OUT=""
        log "dumped ${DB} ($(stat -f %z "$DEST/$FILE" 2>/dev/null || echo '?') bytes)"
        # The dump stays on disk if the upload fails, but the store is failed.
        # The upload is waited for like the dump, so a TERM is handled at once.
        if [ -z "$BUCKET_URL" ]; then
            log "FAILED to upload ${DB}: no bucket configured" >&2
            FAILED="$FAILED $DB"
        elif upload "$DEST/$FILE" "${PREFIX}${FILE}" & CHILD=$!; wait "$CHILD"; rc=$?; CHILD=""; [ "$rc" -eq 0 ]; then
            log "uploaded ${DB} to ${BUCKET_NAME}/${PREFIX}${FILE}"
        else
            log "FAILED to upload ${DB} to ${BUCKET_NAME}/${PREFIX}${FILE}" >&2
            FAILED="$FAILED $DB"
        fi
    else
        rm -f "$OUT.partial"; OUT=""
        log "FAILED to dump ${DB}" >&2
        FAILED="$FAILED $DB"
    fi

    # Prune this store's aged-out dumps, by the stamp in the name: here, then
    # in the bucket. Never fatal: the dump above already succeeded or failed.
    ls -1A "$DEST" | expired "$DB" | while read -r name; do rm -f "$DEST/$name"; done
    if [ -n "$BUCKET_URL" ]; then
        # One listing page (1000 keys) is far more than a store ever holds.
        if KEYS="$(s3 "$BUCKET_URL?list-type=2&prefix=${PREFIX}${DB}-")"; then
            printf '%s' "$KEYS" | grep -o '<Key>[^<]*</Key>' | sed -E "s|^<Key>${PREFIX}||; s|</Key>$||" \
                | expired "$DB" | while read -r name; do
                    s3 $RETRY -o /dev/null -X DELETE "$BUCKET_URL/${PREFIX}${name}" || log "could not prune ${name} from the bucket" >&2
                done
        else
            log "could not list ${DB} in the bucket; nothing pruned there" >&2
        fi
    fi
done

# Staging files left by a run that died without its trap (SIGKILL, power loss).
find "$DEST" -maxdepth 1 -type f -name 'snowline_*.dump.partial' -mmin +120 -delete 2>/dev/null

if [ -n "$FAILED" ]; then
    log "run incomplete; failed:${FAILED}" >&2
    exit 1
fi
log "run complete"
