#!/usr/bin/env bash
#
# globusiri_cron.sh - generic cron runner for GlobusIRI token upkeep (single-host mode).
#
# The SAME script runs on every host; everything
# that differs between hosts (paths, PanDA upload, alerting, retention) lives in
# a small bash env file, so the crontab lines stay short and identical in shape.
#
# Usage:
#   globusiri_cron.sh refresh <iri|https|e2e>   # refresh tokens (+ optional PanDA upload)
#   globusiri_cron.sh validate                  # live check, appends JSON to validate.jsonl
#   globusiri_cron.sh --dry-run <task> ...      # print the log, lock and globusiri command; run and write nothing
#   globusiri_cron.sh --help
#
# Env file lookup (first match wins):
#   1. $GLOBUSIRI_CRON_ENV
#   2. <directory of this script>/cron.env
#
# Outputs (all under $GLOBUSIRI_WORK_DIR unless overridden in the env file):
#   logs/cron/<task>.<YYYY-MM>.log   one log per task per month (stdout+stderr of each run)
#   logs/validate.jsonl              one JSON record per validate run (same as upstream docs)
#
# Exit codes: 0 ok / skipped (previous run still active), 2 usage or config error,
#             anything else = exit code of the failing globusiri command.

# No `set -e`: failures must be caught, logged and alerted, not silently abort the run.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
readonly SCRIPT_DIR
readonly EXIT_USAGE=2
DRY_RUN=0                 # --dry-run: say what would run; no log redirect, lock, folders or globusiri call

# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #

timestamp() { date '+%Y-%m-%dT%H:%M:%S%z'; }

# All diagnostics go to stderr so that a command's stdout can be redirected on
# its own (validate --json must write clean JSON to validate.jsonl).
log() { echo "[$(timestamp)] [$(hostname -s)] $*" >&2; }

die() {
    log "ERROR: $*"
    exit "$EXIT_USAGE"
}

usage() {
    cat <<'EOF'
Usage:
  globusiri_cron.sh [--dry-run] refresh <iri|https|e2e>
  globusiri_cron.sh [--dry-run] validate

Config is read from $GLOBUSIRI_CRON_ENV, or cron.env next to this script.
EOF
}

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

# Load the host profile, apply defaults, and prepare the environment that cron
# does not give us (PATH, GLOBUSIRI_WORK_DIR, optional module setup).
load_config() {
    local env_file="${GLOBUSIRI_CRON_ENV:-${SCRIPT_DIR}/cron.env}"
    [[ -r "$env_file" ]] || die "env file not readable: $env_file"

    # shellcheck source=/dev/null
    source "$env_file"

    # Required settings.
    : "${GLOBUSIRI_WORK_DIR:?must be set in ${env_file}}"
    : "${GLOBUSIRI_VENV:?must be set in ${env_file}}"

    # Optional settings, with defaults matching the upstream cron example.
    MIN_LIFETIME="${MIN_LIFETIME:-6h}"
    UPLOAD_TO_PANDA="${UPLOAD_TO_PANDA:-false}"
    GLOBUSIRI_CONFIG="${GLOBUSIRI_CONFIG:-}"
    GLOBUSIRI_DEBUG="${GLOBUSIRI_DEBUG:-false}"
    SETUP_SCRIPT="${SETUP_SCRIPT:-}"
    ALERT_CMD="${ALERT_CMD:-}"
    CRON_LOG_DIR="${CRON_LOG_DIR:-${GLOBUSIRI_WORK_DIR}/logs/cron}"
    VALIDATE_LOG="${VALIDATE_LOG:-${GLOBUSIRI_WORK_DIR}/logs/validate.jsonl}"
    LOG_RETENTION_DAYS="${LOG_RETENTION_DAYS:-90}"
    LOCK_DIR="${LOCK_DIR:-${TMPDIR:-/tmp}/globusiri_cron_${USER:-$(id -un)}}"
    # VALIDATE_EXTRA_ARGS is an optional bash array; leave unset for none.

    export GLOBUSIRI_WORK_DIR
    export PATH="${GLOBUSIRI_VENV}/bin:${PATH:-/usr/bin:/bin}"

    if ((DRY_RUN)); then
        # A dry run sources no setup script (it could do anything) and creates no folders.
        [[ -n "$SETUP_SCRIPT" ]] && log "dry run: would source SETUP_SCRIPT ${SETUP_SCRIPT}"
        command -v globusiri >/dev/null 2>&1 \
            || log "dry run: globusiri is not on PATH yet (${GLOBUSIRI_VENV}/bin; SETUP_SCRIPT may add it)"
        log "dry run: would create (if missing) ${CRON_LOG_DIR} ${LOCK_DIR} $(dirname "$VALIDATE_LOG")"
        return 0
    fi

    # Site-specific setup (module load, PanDA client env, ...), if any.
    if [[ -n "$SETUP_SCRIPT" ]]; then
        # shellcheck source=/dev/null
        source "$SETUP_SCRIPT" || die "SETUP_SCRIPT failed: $SETUP_SCRIPT"
    fi

    command -v globusiri >/dev/null 2>&1 \
        || die "globusiri not found (looked in ${GLOBUSIRI_VENV}/bin and PATH)"

    mkdir -p "$CRON_LOG_DIR" "$LOCK_DIR" "$(dirname "$VALIDATE_LOG")" \
        || die "cannot create log/lock directories"
}

# --------------------------------------------------------------------------- #
# Run-time plumbing: logging, locking, alerting
# --------------------------------------------------------------------------- #

# Send everything this run prints to a per-task, per-month log file.
redirect_output() {
    local task_id="$1"
    local log_file
    log_file="${CRON_LOG_DIR}/${task_id}.$(date +%Y-%m).log"
    exec >>"$log_file" 2>&1
}

# Prevent overlapping runs of the same task on this node. A run that finds
# the lock taken exits 0: the previous run is still doing the job.
acquire_lock() {
    local task_id="$1"
    command -v flock >/dev/null 2>&1 || { log "flock not available; running unlocked"; return 0; }

    exec {LOCK_FD}>"${LOCK_DIR}/${task_id}.lock"
    if ! flock -n "$LOCK_FD"; then
        log "skip: previous '${task_id}' run still active"
        exit 0
    fi
}

# Pipe a one-line message into ALERT_CMD (mail, Slack webhook, ...), if set.
send_alert() {
    local message="$1"
    log "ALERT: ${message}"
    [[ -z "$ALERT_CMD" ]] && return 0
    printf '%s\n' "$message" | bash -c "$ALERT_CMD" || log "WARNING: ALERT_CMD failed"
}

# Delete monthly task logs older than LOG_RETENTION_DAYS (0 = keep forever).
prune_old_logs() {
    [[ "$LOG_RETENTION_DAYS" -gt 0 ]] || return 0
    find "$CRON_LOG_DIR" -maxdepth 1 -type f -name '*.log' \
        -mtime +"$LOG_RETENTION_DAYS" -delete 2>/dev/null || true
}

# Run `globusiri [global options] <args...>`, logging the exact command line
# and its exit code. The caller decides where stdout goes.
run_globusiri() {
    local -a cmd=(globusiri)
    [[ -n "$GLOBUSIRI_CONFIG" ]] && cmd+=(--config "$GLOBUSIRI_CONFIG")
    [[ "$GLOBUSIRI_DEBUG" == "true" ]] && cmd+=(--debug)
    cmd+=("$@")

    if ((DRY_RUN)); then
        log "dry run: would run: ${cmd[*]}"
        return 0
    fi
    log "run: ${cmd[*]}"
    "${cmd[@]}"
    local rc=$?
    log "rc=${rc}: ${cmd[*]}"
    return "$rc"
}

# --------------------------------------------------------------------------- #
# Tasks
# --------------------------------------------------------------------------- #

# Refresh one token kind. iri/https are per-site (--all); the E2E token is
# shared across sites, so it takes no --all (as in the upstream cron example).
task_refresh() {
    local kind="${1:-}"
    local -a args=("$kind" refresh)

    case "$kind" in
        iri | https) args+=(--all) ;;
        e2e) ;;
        *) die "refresh needs one of: iri, https, e2e (got '${kind}')" ;;
    esac

    args+=(--min-lifetime "$MIN_LIFETIME")
    [[ "$UPLOAD_TO_PANDA" == "true" ]] && args+=(--upload-to-panda)

    run_globusiri "${args[@]}"
    local rc=$?
    ((rc == 0)) || send_alert "[$(hostname -s)] globusiri ${kind} refresh failed (rc=${rc}); see ${CRON_LOG_DIR}"
    return "$rc"
}

# Live validation; clean JSON goes to VALIDATE_LOG, diagnostics to the task log.
task_validate() {
    local -a args=(validate --json)
    # Expand the optional array safely under `set -u` (works on bash < 4.4 too).
    args+=(${VALIDATE_EXTRA_ARGS[@]+"${VALIDATE_EXTRA_ARGS[@]}"})

    if ((DRY_RUN)); then
        log "dry run: its JSON would be appended to ${VALIDATE_LOG}"
        run_globusiri "${args[@]}"
        return 0
    fi
    run_globusiri "${args[@]}" >>"$VALIDATE_LOG"
    local rc=$?
    ((rc == 0)) || send_alert "[$(hostname -s)] globusiri validate failed (rc=${rc}); see ${VALIDATE_LOG}"
    return "$rc"
}

# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

main() {
    if [[ "${1:-}" == "--dry-run" ]]; then
        DRY_RUN=1
        shift
    fi
    [[ $# -ge 1 ]] || { usage >&2; exit "$EXIT_USAGE"; }

    local task="$1"
    shift
    case "$task" in
        -h | --help) usage; exit 0 ;;
        validate) ;;
        refresh)
            # Reject a bad kind up front, before any log file or lock is created.
            [[ "${1:-}" =~ ^(iri|https|e2e)$ ]] \
                || die "refresh needs one of: iri, https, e2e (got '${1:-}')" ;;
        *) usage >&2; die "unknown task: ${task}" ;;
    esac

    # Config errors are printed before redirection, so cron/acron mails them to you.
    load_config

    local task_id="${task}${1:+_$1}"   # e.g. refresh_iri, validate
    if ((DRY_RUN)); then
        log "dry run: output would go to ${CRON_LOG_DIR}/${task_id}.$(date +%Y-%m).log, lock ${LOCK_DIR}/${task_id}.lock"
        case "$task" in
            refresh) task_refresh "$@" ;;
            validate) task_validate "$@" ;;
        esac
        exit 0
    fi
    redirect_output "$task_id"
    acquire_lock "$task_id"

    log "start: ${task} $* (work_dir=${GLOBUSIRI_WORK_DIR}, upload_to_panda=${UPLOAD_TO_PANDA})"
    local rc=0
    case "$task" in
        refresh) task_refresh "$@" || rc=$? ;;
        validate) task_validate "$@" || rc=$? ;;
    esac

    prune_old_logs
    log "end: ${task_id} rc=${rc}"
    exit "$rc"
}

main "$@"
