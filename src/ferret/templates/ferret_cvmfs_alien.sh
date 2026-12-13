#!/bin/bash
# Ferret's upkeep of a CVMFS alien cache: setup | check | clean (`ferret cvmfs alien --help`).
#
# An alien cache is one folder on a shared file system that every job's CVMFS client reads from and
# adds to (production jobs too). CVMFS keeps each object under its content hash in 256 folders
# 00..ff, writes new objects into txn/ first and renames them into place, and moves bad ones to
# quarantaine/. It never cleans the folder; that's this script's `clean`, which only unlinks files
# (CVMFS: safe at any time, also while jobs use the cache) and never edits one.
#
# Settings come from the environment (Ferret writes them into the job):
#   ALIEN_ACTION       setup | check | clean
#   ALIEN_DIR          the alien cache folder (absolute)
#   ALIEN_GROUP        setup: the folder's group (default: the parent folder's group)
#   ALIEN_FIX_PERMS    setup: 1 = add group write + setgid to the folder and layout folders you own
#   ALIEN_COUNT        check: 1 = count every object, with size and ages (slow on a large cache)
#   ALIEN_WRITE_TEST   check: 1 (default) = create and remove one file in txn/, and test access times
#   ALIEN_TXN_AGE_MIN  clean: files in txn/ and quarantaine/ older than this many minutes (default 120)
#   ALIEN_MAX_AGE_DAYS clean: also objects older than this many days (empty: off)
#   ALIEN_AGE_BY       clean: atime (last use) | mtime (when cached); default atime
#   ALIEN_APPLY        clean: 1 = delete; otherwise only list what would be deleted
#   ALIEN_LOCK_STALE_S setup, clean --apply: a lock older than this is taken over (default 3600)
#   ALIEN_LEASE_STALE_S a job's lease (.ferret/users/<run>.node<N>) not refreshed for this long is
#                      stale; used when the lease file does not say (default 900)
#   ALIEN_WAIT         setup, clean --apply: 1 = wait for live leases to end instead of refusing
#   ALIEN_WAIT_S       ... for at most this many seconds (default 0), checking every ALIEN_WAIT_POLL_S (60)
#   ALIEN_REPORT       where the key=value report goes (default ./alien_report.txt)
#   ALIEN_LIST         clean: the list of files (size<TAB>path), gzipped (default ./alien_clean_list.txt.gz)
# Exit codes: 0 done, 2 refused (unsafe or not an alien cache; nothing changed), 3 another upkeep job
# holds the lock, 4 check found problems, 5 busy (jobs hold live leases; nothing changed), 1 other errors.
#
# Jobs that use the cache leave a lease each (one per node, cvmfs.cache.alien.lease in the site
# profile), touched every few minutes and removed when they end. `setup` and `clean --apply` refuse
# while a live one is there (or wait, ALIEN_WAIT), `check` and `clean` list them, and `clean --apply`
# removes stale ones (left by killed jobs).
set -u
umask 002                                   # files and folders it makes stay usable by the group

ACTION=${ALIEN_ACTION:-check}
DIR=${ALIEN_DIR:-}
REPORT=${ALIEN_REPORT:-$PWD/alien_report.txt}
LIST=${ALIEN_LIST:-$PWD/alien_clean_list.txt.gz}
HEX_DIRS=256                                # 00..ff
: > "$REPORT"
[ "$ACTION" = clean ] && : > "$LIST"           # always there for the job's stage-out, even when refused

# ---- output -------------------------------------------------------------------------------------
report() { printf '%s=%s\n' "$1" "$2" >> "$REPORT"; }          # report <key> <value>
say() { echo "[ferret alien] $*" >&2; }
finish() {                                                       # finish <status> <exit code> [reason]
    report status "$1"
    [ -n "${3:-}" ] && { report reason "$3"; say "$1: $3"; }
    exit "$2"
}

# ---- safety --------------------------------------------------------------------------------------
# The folder must be absolute, at least three folders deep, not a home folder and not the root of
# a file system: a typo must never point clean at something else.
check_safe_path() {
    case "$DIR" in /*) ;; *) finish refused 2 "ALIEN_DIR must be an absolute path (got '${DIR}')" ;; esac
    DIR=$(realpath -m "$DIR")
    local depth
    depth=$(awk -F/ '{n = 0; for (i = 2; i <= NF; i++) if ($i != "") n++; print n}' <<< "$DIR")
    [ "$depth" -ge 3 ] || finish refused 2 "$DIR is less than three folders deep"
    local home
    home=$(realpath -m "${HOME:-/nonexistent}")
    if [ "$DIR" = "$home" ] || [ "$(dirname "$DIR")" = /home ]; then
        finish refused 2 "$DIR is a home folder"
    fi
    if [ -d "$DIR" ]; then
        local mount
        mount=$(df -P "$DIR" 2>/dev/null | awk 'NR == 2 {print $6}')
        [ "$mount" != "$DIR" ] || finish refused 2 "$DIR is the root of a file system"
    fi
    report dir "$DIR"
}

hex_dirs_present() {                         # how many of 00..ff exist
    local n=0 i
    for i in $(seq 0 255); do [ -d "$DIR/$(printf '%02x' "$i")" ] && n=$((n + 1)); done
    echo "$n"
}

is_alien_cache() { [ -d "$DIR/txn" ] && [ "$(hex_dirs_present)" = "$HEX_DIRS" ]; }

# ---- one upkeep job at a time ---------------------------------------------------------------------
# A lock folder (mkdir is atomic, also on Lustre): job id, host, start time. A lock older than
# ALIEN_LOCK_STALE_S (the walltime) was left by a killed job and is taken over.
LOCK=""
take_lock() {
    local lock="$DIR/.ferret/lock" started now
    mkdir -p "$DIR/.ferret" || finish error 1 "cannot create $DIR/.ferret"
    if ! mkdir "$lock" 2>/dev/null; then
        started=$(sed -n 's/^started_epoch=//p' "$lock/info" 2>/dev/null)
        now=$(date +%s)
        if [ -n "$started" ] && [ $((now - started)) -gt "${ALIEN_LOCK_STALE_S:-3600}" ]; then
            report lock_taken_over "$(tr '\n' ' ' < "$lock/info")"
            say "taking over a stale lock: $(tr '\n' ' ' < "$lock/info")"
            rm -rf "$lock" && mkdir "$lock" || finish locked 3 "cannot take over $lock"
        else
            finish locked 3 "another upkeep job holds $lock: $(tr '\n' ' ' < "$lock/info" 2>/dev/null)"
        fi
    fi
    printf 'job=%s\nhost=%s\nuser=%s\nstarted_epoch=%s\naction=%s\n' "${PBS_JOBID:-${SLURM_JOB_ID:-local}}" \
        "$(hostname -s)" "$(id -un)" "$(date +%s)" "$ACTION" > "$lock/info"
    LOCK=$lock
    trap 'rm -rf "$LOCK"' EXIT
}

# ---- leases: the jobs using the cache ---------------------------------------------------------------
# A job's node writes <cache>/.ferret/users/<run>.node<N> (key=value: run, job, node, host, user,
# cache, access, started_epoch, refresh_s, stale_after_s) and touches it every refresh_s: the file's
# time is its last refresh. Older than its stale_after_s, it was left by a job that was killed.
LEASES_DIR="$DIR/.ferret/users"
LIVE_LEASES=(); STALE_LEASES=()

lease_value() { sed -n "s/^$2=//p" "$1" 2>/dev/null | head -n 1; }    # lease_value <file> <key>

scan_leases() {                              # fill LIVE_LEASES and STALE_LEASES (file paths)
    LIVE_LEASES=(); STALE_LEASES=()
    [ -d "$LEASES_DIR" ] || return 0
    local f now stale_after mtime
    now=$(date +%s)
    for f in "$LEASES_DIR"/*; do
        [ -f "$f" ] || continue
        mtime=$(stat -c %Y "$f" 2>/dev/null) || continue          # removed meanwhile: its job ended
        stale_after=$(lease_value "$f" stale_after_s)
        [[ "$stale_after" =~ ^[0-9]+$ ]] || stale_after=${ALIEN_LEASE_STALE_S:-900}
        if [ $((now - mtime)) -le "$stale_after" ]; then LIVE_LEASES+=("$f"); else STALE_LEASES+=("$f"); fi
    done
}

report_leases() {                            # the leases in the report: counts, then one line each
    local f now state
    now=$(date +%s)
    report leases_live "${#LIVE_LEASES[@]}"; report leases_stale "${#STALE_LEASES[@]}"
    for f in "${LIVE_LEASES[@]}" "${STALE_LEASES[@]}"; do
        state=live
        for g in "${STALE_LEASES[@]}"; do [ "$g" = "$f" ] && state=stale; done
        report "lease.${f##*/}" "$state, refreshed $((now - $(stat -c %Y "$f" 2>/dev/null || echo "$now"))) s ago; job $(lease_value "$f" job), host $(lease_value "$f" host), user $(lease_value "$f" user), $(lease_value "$f" access)"
    done
}

lease_names() { local f; for f in "$@"; do printf '%s ' "${f##*/}"; done; }

# setup and clean --apply: no live lease, or wait for them to end (ALIEN_WAIT), else refuse (busy)
need_no_live_leases() {
    scan_leases
    if [ "${#LIVE_LEASES[@]}" -gt 0 ] && [ "${ALIEN_WAIT:-0}" = 1 ]; then
        local start deadline
        start=$(date +%s); deadline=$((start + ${ALIEN_WAIT_S:-0}))
        say "waiting up to ${ALIEN_WAIT_S:-0} s for ${#LIVE_LEASES[@]} live lease(s): $(lease_names "${LIVE_LEASES[@]}")"
        while [ "${#LIVE_LEASES[@]}" -gt 0 ] && [ "$(date +%s)" -lt "$deadline" ]; do
            sleep "${ALIEN_WAIT_POLL_S:-60}"
            scan_leases
        done
        report waited_s $(($(date +%s) - start))
    fi
    report_leases
    if [ "${#LIVE_LEASES[@]}" -gt 0 ]; then
        finish busy 5 "${#LIVE_LEASES[@]} job node(s) use the cache: $(lease_names "${LIVE_LEASES[@]}")(nothing changed; --wait waits for them)"
    fi
}

# ---- space and inodes -----------------------------------------------------------------------------
# Every cached object is one file, so a cache can run out of inodes (the file system's, or the Lustre
# group's or user's file quota) before it runs out of space.

# lfs_quota <g|u> <name> <mount> <who>: one `lfs quota` line, raw and as numbers. Its last 8 fields
# are: kbytes quota limit grace files quota limit grace (a '*' marks a value over its quota; a long
# file system name may be on a line of its own, so the fields are counted from the end). A hard limit
# reached is a problem; 0 means no limit.
lfs_quota() {
    local raw t n used hard
    raw=$(timeout 60 lfs quota -q -"$1" "$2" "$3" 2>/dev/null | tr -s ' \n' ' ' | sed 's/^ //; s/ $//')
    report "lfs_quota_$4" "$raw"
    read -r -a t <<< "$raw"
    n=${#t[@]}
    [ "$n" -ge 8 ] || return 0
    report "lfs_${4}_kb_used" "${t[n-8]%\*}";    report "lfs_${4}_kb_soft" "${t[n-7]}";    report "lfs_${4}_kb_hard" "${t[n-6]}"
    report "lfs_${4}_files_used" "${t[n-4]%\*}"; report "lfs_${4}_files_soft" "${t[n-3]}"; report "lfs_${4}_files_hard" "${t[n-2]}"
    used=${t[n-4]%\*}; hard=${t[n-2]}
    if [[ "$used" =~ ^[0-9]+$ && "$hard" =~ ^[0-9]+$ ]] && [ "$hard" -gt 0 ] && [ "$used" -ge "$hard" ]; then
        problems+=("the $4 file quota is full ($used of $hard files): no new object can be cached")
    fi
    used=${t[n-8]%\*}; hard=${t[n-6]}
    if [[ "$used" =~ ^[0-9]+$ && "$hard" =~ ^[0-9]+$ ]] && [ "$hard" -gt 0 ] && [ "$used" -ge "$hard" ]; then
        problems+=("the $4 space quota is full ($used of $hard kB)")
    fi
}

# space_and_inodes: the file system's space and inodes, and the Lustre quotas (adds to `problems`)
space_and_inodes() {
    local size used avail inodes iused ifree
    read -r size used avail < <(df -Pk "$DIR" | awk 'NR == 2 {print $2, $3, $4}')
    report fs_size_kb "$size"; report fs_avail_kb "$avail"
    report fs_type "$(df -PT "$DIR" | awk 'NR == 2 {print $2}')"
    read -r inodes iused ifree < <(df -Pi "$DIR" | awk 'NR == 2 {print $2, $3, $4}')
    report fs_inodes "$inodes"; report fs_inodes_used "$iused"; report fs_inodes_free "$ifree"
    [ "$ifree" = 0 ] && [ "$inodes" != 0 ] && problems+=("no free inodes on the file system")
    if command -v lfs >/dev/null 2>&1; then
        local mnt
        mnt=$(df -P "$DIR" | awk 'NR == 2 {print $6}')
        lfs_quota g "$group" "$mnt" group
        lfs_quota u "$(id -un)" "$mnt" user
    fi
}

# ---- check ----------------------------------------------------------------------------------------
oldest_minutes() {                           # oldest_minutes <folder>: age of its oldest file, or empty
    local t
    t=$(find "$1" -type f -printf '%T@\n' 2>/dev/null | sort -n | head -n 1)
    [ -n "$t" ] && awk -v t="$t" -v now="$(date +%s)" 'BEGIN {printf "%d", (now - t) / 60}'
}

do_check() {
    local problems=()
    if [ ! -d "$DIR" ]; then report exists no; finish problems 4 "$DIR does not exist (ferret cvmfs alien setup)"; fi
    report exists yes
    read -r owner group mode < <(stat -c '%U %G %a' "$DIR")
    report owner "$owner"; report group "$group"; report mode "$mode"
    local setgid=no group_write=no
    [ $(( 8#$mode & 8#2000 )) -ne 0 ] && setgid=yes
    [ $(( 8#$mode & 8#0020 )) -ne 0 ] && group_write=yes
    report setgid "$setgid"; report group_writable "$group_write"
    [ "$group_write" = yes ] || problems+=("the folder is not group-writable")
    local hex
    hex=$(hex_dirs_present)
    report layout_hex_dirs "$hex/$HEX_DIRS"
    report layout_txn "$([ -d "$DIR/txn" ] && echo yes || echo no)"
    report layout_quarantaine "$([ -d "$DIR/quarantaine" ] && echo yes || echo no)"
    [ "$hex" = "$HEX_DIRS" ] && [ -d "$DIR/txn" ] || problems+=("the layout is incomplete ($hex/$HEX_DIRS hash folders)")
    # layout folders someone else owns that the group can't write to (CVMFS adds files to them)
    local stuck
    stuck=$(find "$DIR" -mindepth 1 -maxdepth 1 -type d ! -user "$(id -un)" ! -perm -g+w -printf '%f ' 2>/dev/null)
    report layout_not_group_writable "${stuck:-none}"
    [ -z "$stuck" ] || problems+=("folders not group-writable: $stuck")
    # leftovers of killed downloads
    for d in txn quarantaine; do
        [ -d "$DIR/$d" ] || continue
        report "${d}_files" "$(find "$DIR/$d" -type f 2>/dev/null | wc -l)"
        report "${d}_oldest_min" "$(oldest_minutes "$DIR/$d")"
    done
    # the jobs using it now (live leases) and leases left by killed jobs (stale)
    scan_leases
    report_leases
    # can we write, and does the file system record access times (clean --age-by atime needs it)
    if [ "${ALIEN_WRITE_TEST:-1}" = 1 ] && [ -d "$DIR/txn" ]; then
        local probe
        if probe=$(mktemp "$DIR/txn/.ferret_write_test.XXXXXX" 2>/dev/null); then
            report write yes
            echo x > "$probe"
            touch -a -d '2 days ago' "$probe"
            local before after
            before=$(stat -c %X "$probe"); cat "$probe" > /dev/null; after=$(stat -c %X "$probe")
            report atime_updates "$([ "$after" -gt "$before" ] && echo yes || echo no)"
            rm -f "$probe"
        else
            report write no
            problems+=("cannot write into txn/")
        fi
    fi
    # space and inodes: the file system and its quotas
    space_and_inodes
    # everything counted (slow): objects, bytes, ages by last use and by when cached
    if [ "${ALIEN_COUNT:-0}" = 1 ]; then
        find "$DIR" -mindepth 2 -maxdepth 2 -path "$DIR/[0-9a-f][0-9a-f]/*" -type f -printf '%s %A@ %T@ %u\n' 2>/dev/null |
            awk -v now="$(date +%s)" -v me="$(id -un)" '
                function bucket(t,  d) { d = (now - t) / 86400; return d < 1 ? "1d" : d < 7 ? "7d" : d < 30 ? "30d" : d < 90 ? "90d" : "older" }
                { n++; b += $1; a[bucket($2)]++; m[bucket($3)]++; if ($4 != me) other++ }
                END {
                    printf "objects=%d\nobjects_bytes=%d\nobjects_not_mine=%d\n", n, b, other
                    split("1d 7d 30d 90d older", k, " ")
                    for (i = 1; i <= 5; i++) printf "objects_used_within_%s=%d\nobjects_cached_within_%s=%d\n", k[i], a[k[i]], k[i], m[k[i]]
                }' >> "$REPORT"
    fi
    if [ "${#problems[@]}" -gt 0 ]; then
        finish problems 4 "$(IFS='; '; echo "${problems[*]}")"
    fi
    finish ok 0
}

# ---- setup ----------------------------------------------------------------------------------------
make_dir() {                                 # make_dir <path>: create it group-writable with setgid
    [ -d "$1" ] && return 0
    mkdir "$1" && chmod 2775 "$1" && { [ -z "$GROUP" ] || chgrp "$GROUP" "$1"; } && CREATED=$((CREATED + 1))
}

do_setup() {
    local parent
    parent=$(dirname "$DIR")
    [ -d "$parent" ] || finish refused 2 "the parent folder $parent does not exist (create it first)"
    GROUP=${ALIEN_GROUP:-$(stat -c %G "$parent")}
    getent group "$GROUP" > /dev/null 2>&1 || id -Gn | tr ' ' '\n' | grep -qx "$GROUP" ||
        finish refused 2 "group $GROUP is not one of yours"
    report setup_group "$GROUP"
    if [ -e "$DIR" ] && [ ! -d "$DIR" ]; then finish refused 2 "$DIR exists and is not a folder"; fi
    # an existing folder with other content is not ours to turn into a cache
    if [ -d "$DIR" ] && ! is_alien_cache; then
        local other
        other=$(find "$DIR" -mindepth 1 -maxdepth 1 ! -name txn ! -name quarantaine ! -name .ferret \
                ! -regex '.*/[0-9a-f][0-9a-f]' -printf '%f ' 2>/dev/null)
        [ -z "$other" ] || finish refused 2 "$DIR holds other files ($other); use an empty or new folder"
    fi
    CREATED=0
    make_dir "$DIR" || finish error 1 "cannot create $DIR"
    take_lock
    need_no_live_leases                       # an existing cache in use: refuse (or wait)
    local i
    for i in $(seq 0 255); do make_dir "$DIR/$(printf '%02x' "$i")" || finish error 1 "cannot create the layout"; done
    make_dir "$DIR/txn" && make_dir "$DIR/quarantaine" || finish error 1 "cannot create txn/ or quarantaine/"
    # where jobs leave their leases: writable for the group, like the cache
    make_dir "$DIR/.ferret" && make_dir "$LEASES_DIR" || finish error 1 "cannot create $LEASES_DIR"
    chmod g+rwxs "$DIR/.ferret" "$LEASES_DIR" 2>/dev/null
    report setup_created_folders "$CREATED"
    if [ "${ALIEN_FIX_PERMS:-0}" = 1 ]; then         # only what is yours; production's files stay as they are
        local fixed
        fixed=$(find "$DIR" -maxdepth 1 -type d -user "$(id -un)" \( ! -perm -g+w -o ! -perm -g+s -o ! -group "$GROUP" \) \
                -print -exec chmod g+rwxs {} + -exec chgrp "$GROUP" {} + 2>/dev/null | wc -l)
        report setup_fixed_folders "$fixed"
    fi
    say "setup: $DIR ready ($CREATED folders created, group $GROUP)"
    do_check
}

# ---- clean ----------------------------------------------------------------------------------------
# list_or_delete <category> <find arguments...>: files only, never folders, never .ferret/
list_or_delete() {
    local cat=$1; shift
    local n bytes
    read -r n bytes < <(find "$@" -type f ! -path "$DIR/.ferret/*" -printf '%s\t%p\n' 2>/dev/null |
                        tee >(gzip -c >> "$LIST") | awk -F'\t' '{n++; b += $1} END {print n + 0, b + 0}')
    report "clean_${cat}_files" "$n"; report "clean_${cat}_bytes" "$bytes"
    if [ "${ALIEN_APPLY:-0}" = 1 ] && [ "$n" -gt 0 ]; then
        find "$@" -type f ! -path "$DIR/.ferret/*" -delete 2>/dev/null
    fi
    TOTAL_FILES=$((TOTAL_FILES + n)); TOTAL_BYTES=$((TOTAL_BYTES + bytes))
}

do_clean() {
    is_alien_cache || finish refused 2 "$DIR does not look like an alien cache (txn/ and 00..ff); nothing changed"
    local apply=${ALIEN_APPLY:-0} txn_age=${ALIEN_TXN_AGE_MIN:-120} max_age=${ALIEN_MAX_AGE_DAYS:-} by=${ALIEN_AGE_BY:-atime}
    case "$by" in atime|mtime) ;; *) finish refused 2 "ALIEN_AGE_BY is atime or mtime (got $by)" ;; esac
    if [ "$apply" = 1 ]; then
        take_lock
        need_no_live_leases                   # jobs use the cache: refuse (or wait)
        # leases left by killed jobs: removed with the rest
        report clean_stale_leases_removed "${#STALE_LEASES[@]}"
        [ "${#STALE_LEASES[@]}" -gt 0 ] && rm -f "${STALE_LEASES[@]}"
    else
        scan_leases; report_leases            # list only: who uses it now
    fi
    report clean_apply "$([ "$apply" = 1 ] && echo yes || echo 'no (list only)')"
    report clean_txn_age_min "$txn_age"; report clean_max_age_days "${max_age:-off}"; report clean_age_by "$by"
    : > "$LIST"
    TOTAL_FILES=0; TOTAL_BYTES=0
    # partial downloads of killed jobs, and objects CVMFS set aside as bad
    list_or_delete txn "$DIR/txn" "$DIR/quarantaine" -mmin "+$txn_age"
    # objects not used (atime) or not changed (mtime) for max_age days
    if [ -n "$max_age" ]; then
        local hex=()
        mapfile -t hex < <(for i in $(seq 0 255); do printf '%s/%02x\n' "$DIR" "$i"; done)
        list_or_delete objects "${hex[@]}" "-$by" "+$max_age"
    fi
    report clean_total_files "$TOTAL_FILES"; report clean_total_bytes "$TOTAL_BYTES"
    if [ "$apply" = 1 ]; then
        { echo "when=$(date -u '+%Y-%m-%d %H:%M:%S UTC')"; echo "by=$(id -un) job=${PBS_JOBID:-${SLURM_JOB_ID:-local}}"
          grep '^clean_' "$REPORT"; } > "$DIR/.ferret/last_clean.txt"
        say "clean: removed $TOTAL_FILES files ($TOTAL_BYTES bytes)"
    else
        say "clean (list only): $TOTAL_FILES files ($TOTAL_BYTES bytes) would be removed; --apply to remove them"
    fi
    finish ok 0
}

# ---- main -----------------------------------------------------------------------------------------
report action "$ACTION"
report host "$(hostname -s)"
report when "$(date -u '+%Y-%m-%d %H:%M:%S UTC')"
[ -n "$DIR" ] || finish refused 2 "no ALIEN_DIR (cvmfs.cache.alien.dir or --dir)"
check_safe_path
case "$ACTION" in
    setup) do_setup ;;
    check) do_check ;;
    clean) do_clean ;;
    *) finish refused 2 "unknown action '$ACTION' (setup, check, clean)" ;;
esac
