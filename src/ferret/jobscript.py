"""Shell lines shared by the job commands Ferret writes (adopt, discovery, --record).

The run directory is where GlobusIRI uploaded the job: <remote.work_dir>/<run_id>/, holding the
job script (executable_batch) and its inputs. A job must not trust its start directory or $PWD for
it: Crux's IRI starts jobs in $HOME (2026-11-20, job 380020), and an inherited PWD can name a
directory of the submit host (Perlmutter, 2026-11-25: the run dir came out as the LCRC directory
`ferret adopt` ran in, so the job looked for its batch script there). So the run directory is taken
from the job script's own path, checked against a file the job knows was uploaded, and only then
from the current directory.

Log lines follow the PanDA pilot wrapper: "YYYY-MM-DD HH:MM:SS,mmm [label] message", in UTC. With
labelling on (the default), every line the job writes, on stdout and on stderr, gets the time and its
task's label ("[task 3]", the Slurm/PALS rank), so the output of all tasks can be merged and sorted.
The stamping filter is a file sent with the job (LABEL_SCRIPT, run with perl), with a pure-bash
fallback. Before the job runs, the filter is tried on one line; if neither way stamps it, the job runs
with its output as it is. Stamping must never break a job (Perlmutter 2026-11-25, job 61978507: an
inlined `perl -e` filter arrived altered, died, and the job ended with SIGPIPE, exit 141).

Job format: every command starts with "# ferret-job-format: N ..." and logs, as its first line on the
facility, which Ferret build wrote it. `ferret submit` refuses a bundle whose command is older than
JOB_FORMAT (Perlmutter, 2026-11-25: a bundle rendered before the run-dir fix was submitted again and
failed the same way, with nothing saying it was old code).
"""
from __future__ import annotations

import re
import shlex

from .timeutil import utc_stamp

RUN_DIR_VAR = "FERRET_RUN_DIR"

# Bump JOB_FORMAT whenever the shell lines below change how a job behaves on the facility.
#   (none) before e6c43f3: run dir = $PWD, unstamped "[ferret]" lines
#   2      e6c43f3: run dir from the job script's path
#   3      dd72b55 + this marker: every line stamped "YYYY-MM-DD HH:MM:SS,mmm [task N]" (UTC), build banner
#   4      stamping filter sent as a file (LABEL_SCRIPT), tried before use, bash fallback, never fatal
#   5      site batch script: atlas-preset jobs always in a container (ALRB setupATLAS -c where configured)
#   6      results.tgz: task 0 packs the files the job wrote (downloaded, unpacked by `ferret status`)
#   7      inside a container the script always runs in the run directory (Crux cvmfsexec started it
#          in its scratch directory); each directory mounted once
#   8      a cvmfsexec mount that never started the script is tried again (site cvmfs_mount_retries),
#          with a CVMFS server check and cvmfsexec's logs in results.tgz
#   9      a script without a #! line starts by its extension (.py -> python3), not always bash;
#          FERRET_INTERPRETER overrides
#   10     --record: the site batch script writes the container runtime it used to
#          jobinfo/host/container.txt and container_inside.txt (apptainer.txt was empty on
#          Crux and through ALRB: the runtime is not on the node's PATH at job start)
#   11     Ferret's files go in one scratch directory, .ferret/ (helper scripts per task, marks,
#          the record's jobinfo/, packing lists), removed at the end unless a task failed;
#          jobinfo/ and results_manifest.txt live only in their archives; task 0 waits for
#          all tasks before the record too
#   12     outputs (configs/outputs): line stamping, Ferret's lines, mount diagnostics, record
#          parts, results and scratch keeping per run; the record keeps no end-of-job
#          scheduler view or exit_code.txt (the IRI report has them; rc is in the timeline)
#   13     several tasks of a plain script: the job exports its final layout (FERRET_N_NODE,
#          FERRET_N_TASK_PER_NODE, FERRET_N_CPU_PER_TASK); where the IRI starts the batch script
#          once (Crux) it starts the copies itself (software.launch_tasks, launch_nodes since 22); line stamping reads
#          the launcher's rank prefix (FERRET_LABEL_RANK_RE)
#   14     the site batch script looks for the launcher before starting the tasks (PATH, then the
#          profile's launch_paths and launch_module_sets) and stops with a clear error (94; 95 since format 20)
#   15     where the batch script starts the copies (Crux), the first copy on each node records
#          that node's hardware too (record.nodes): the job script only runs on the first node
#   16     the record's run-directory count leaves out Ferret's .ferret/ (counted on its own line)
#   17     the job record writes one file per collection point (nodes/<host>.txt, host.txt,
#          pbs.txt/slurm.txt, storage.txt; sections '=== <name> ==='), and the end-of-job marks
#          are lines of one done.txt: ~1 file per node instead of ~10, 1 mark file instead of 1 per task
#   18     record.usage (standard and full): each task runs as the child of a python3 parent that
#          appends what the task used (CPU user/system, peak process memory, blocks) to
#          jobinfo/usage.tsv; run.json job_record.usage. Scheduler accounting has none per step
#          on Perlmutter and none at all on Crux
#   19     timeline marks record_start_done / record_end_done: what Ferret's own collection costs
#   20     exit codes from exitcodes.JOB (templates: job_exit.<name>); launcher not found is 95, not 94
#          (94 also meant no setupATLAS script); no queue directive when the site has no default queue
#   21     record.nodes adds a cgroup section per node (memory cgroup version, path, limits up the
#          tree): a probe before the node memory sampler
#   22     node leaders: the site batch script runs once per node (Crux: mpiexec --ppn 1; Perlmutter:
#          the IRI asks for one process per node) and enters the container once per node (one
#          /cvmfs mount, one cvmfsexec cache per node); inside it the node's tasks start side by
#          side (taskset with n_cpu_per_task, a TMPDIR each, usage measured with the image's
#          python3), their lines prefixed "<task>| " for the stamping. A TMPDIR under /var/run
#          (PALS) is replaced. Every task writes its code to done.txt; only task 0 ends non-zero
#          (the first failed task's code), so the scheduler never cuts the others short and the
#          record is always packed; a walltime signal skips the wait for the other tasks.
#          record.nodes adds jobinfo/task_cgroups.tsv (each task's cgroup). Exit 99: the
#          container ended without starting the script (was a bare 95)
#   23     several tasks: each has task_<N>/ in the working directory (names: outputs.yaml tasks:)
#          with its log (script.log) and, tasks.dir=own (the default), work/ where it runs, with
#          links to the files there at the start. Each task runs in a session of its own, writing
#          to its log (not a pipe); what it leaves running is stopped when it ends, so leftover
#          processes cannot keep the job from ending
#   24     walltime stop: the job script exports FERRET_STOP_* (defaults.yaml walltime_stop); each
#          node's task starter signals its tasks (SIGTERM, as the PanDA pilot) before the walltime
#          ends, SIGKILLs what is left after the grace, and notes it in jobinfo/stop.tsv. A single
#          task runs in a session of its own too
#   25     every task (one too) writes task_<N>/script.log as it runs, followed onto the job's output;
#          the site's proxy variables (network.proxy_vars) and FRONTIER_SERVER are set for every task
#          inside the container and again after the --setup lines (said when a setup changed them)
#   26     cvmfsexec: the site's CVMFS parameters (software.cvmfs_config: ALCF's server only) in
#          domain.d/*.local and config.d/*.local before each mount; inside, each repository's server
#          is logged, with a warning for one that is not the site's
#   27     software.mount_cvmfs: ferret - Ferret unpacks cvmfsexec itself, adds cvmfs_config and
#          starts the unpacked cvmfsexec with cvmfs_config.repos and mount_env (the self-extracting
#          copy removed its folder and the *.local files with it: job 382233)
#   28     Crux mounts the standard way (no CVMFS servers pinned: the stratum 1s through the ALCF proxy);
#          the inside check names each repository's server and proxy and warns when one goes DIRECT;
#          with log.mount_debug the CVMFS client logs of a mount that worked come back too
#   29     software.mount_cvmfs: ferret runs the lines of the usatlas mount_cvmfs.sh (written to
#          .ferret/mount_cvmfs.<node>.sh): the self-extracting cvmfsexec copied in as `cvmfsexec` and
#          run directly with CVMFS_SERVER_URL, CVMFS_REPOS and mount_env; Ferret unpacks nothing
#   30     a single task runs in task_0/work/ (tasks.dir=own) like each of several, not in the run
#          directory
#   31     the CVMFS check inside the container also runs when the script ends, and both times logs
#          each repository's downloads, kB, speed, hit rate, errors and cvmfsexec's cache size
#   32     cvmfs: block: the self-extracting cvmfsexec unpacks itself (-v), Ferret's lines go into its
#          default.local (pinned server and proxy, cache mode node | task | alien, client), work areas
#          in cvmfs.cache.base (default: the scheduler's per-job folder); exit 89 (alien cache not
#          usable) and 90 (a task's own mount failed)
#   33     task folders: tasks.folder, tasks.log and tasks.width (the number zero-padded) can be set per
#          job with --output, like tasks.dir (hpcb: inst_ and 3 digits, payload.log); an alien cache
#          can't overlap cvmfs.cache.lustre_root, and its check names the cause and the setup command
#   34     cvmfs.cache.memory: each mount's cache in RAM (CVMFS's cvmfs_cache_ram plugin from the
#          cvmfsexec's dist), alone, over the node/task disk cache, or in front of the alien cache;
#          cvmfs.mount: none runs the image without /cvmfs (e.g. the job that builds cvmfsexec)
#   35     log.cvmfs_server: the pinned cvmfs.server_url asked for each repository before the mount;
#          a WARNING at mount when a repository uses another server
#   36     the RAM cache's socket always in /tmp (a work-area socket under /var was rewritten by
#          mountrepo for the client only); cvmfs.mount_timeout_s stops a mount try that hasn't started
#          the script (exit 88); no more mount tries once the node is told to stop
#   37     after --setup, the proxy variables are the site's again but FRONTIER_SERVER is the setup's
#          (asetup builds on it): said when changed, WARNING when it dropped one of the job's proxyurls
#   38     cvmfs.server_url / http_proxy from the config also go to config.d/<repo>.local for each
#          repository (read last: the OSG config can't set them back); Crux names no server by default
#   39     cvmfs.cache.alien.lease: each node using an alien cache keeps a lease file in
#          <cache>/.ferret/users/<run>.node<N> (refreshed; removed at the end), seen by the upkeep
#   40     log.cvmfs_server: the pinned server is asked inside the container by the job's first mount
#          (was: on the host by node 0), with curl's exit code and message; no DIRECT warning for the pin
#   41     --payload-exit log / --payload-exit-file: the script runs through a small runner that records
#          its exit code per task (task folder ferret_payload_exit.<task>, jobinfo/payload_exit/<task>.tsv); in log
#          mode the task then ends with 0 (unless Ferret stopped it); propagate: 87 for a missing exit file. Default cvmfs.cache.lustre_root is per user
JOB_FORMAT = 41
# With several tasks in a job each line of their output starts with "<task>| " (written by the site
# batch script's task starter); the job script's stamping reads it (TASK_LABEL_RE) and writes
# "[task <task>]" instead. One place for both sides.
TASK_SEP = "| "
TASK_LABEL_RE = r"^([0-9]+)\| "
LABEL_SCRIPT = "ferret_label.pl"               # job input: the stamping filter (templates/ferret_label.pl)
# Ferret's own files while the job runs (helper scripts per task, marks, the job record's jobinfo/,
# packing lists) go in ONE directory under the run directory, not as loose files beside the job's: a
# large scan multiplies every file per task. Task 0 removes it at the end, unless a task failed or
# did not report (then it is kept for a look); outputs `scratch.keep` decides (never | on_failure |
# always), FERRET_KEEP_SCRATCH in the job's environment overrides it.
SCRATCH_DIR = ".ferret"
SCRATCH_VAR = "FERRET_SCRATCH"
KEEP_SCRATCH_DEFAULT = "on_failure"
KEEP_SCRATCH_CHOICES = ("on_failure", "always", "never")
NODE_WAIT_DEFAULT_S = 1800          # how long task 0 waits for the other tasks at the end (batch.node_wait_s)

FORMAT_MARK = "# ferret-job-format:"
_FORMAT_RE = re.compile(r"^" + re.escape(FORMAT_MARK) + r"\s*(\d+)", re.M)
# text only Ferret-written commands contain (old ones included), to tell them from other GlobusIRI jobs
_FERRET_SIGNS = (RUN_DIR_VAR, "# ferret adopt", FORMAT_MARK)


def label_script_text() -> str:
    """The stamping filter sent with jobs that label their output (templates/ferret_label.pl)."""
    from .configs import template_path
    return template_path(LABEL_SCRIPT).read_text()


def utc_now() -> str:
    return utc_stamp()


def header_lines(written_at: str | None = None) -> list[str]:
    """First line of every command Ferret writes: the job format and the build that wrote it."""
    from .provenance import build_id
    return [f"{FORMAT_MARK} {JOB_FORMAT} (written by ferret {build_id()} at {written_at or utc_now()})"]


def banner_lines(written_at: str | None = None) -> list[str]:
    """The job's first log line (needs log_lines and run_dir_lines first): who wrote it, where it runs."""
    from .provenance import build_id
    what = f"job written by ferret {build_id()} at {written_at or utc_now()} (job format {JOB_FORMAT})"
    return [f'ferret_log {shlex.quote(what)}"; run directory $' + RUN_DIR_VAR + ' on $(hostname 2>/dev/null)"']


def is_ferret_command(command: str) -> bool:
    return any(sign in (command or "") for sign in _FERRET_SIGNS)


def job_format(command: str) -> int | None:
    """The job format a command was written with; None when it has no marker (older than format 3)."""
    m = _FORMAT_RE.search(command or "")
    return int(m.group(1)) if m else None


def log_lines(label: bool = True, log_ferret: bool = True) -> list[str]:
    """ferret_log MESSAGE (Ferret's own lines; with log_ferret off only ERROR lines) and ferret_label
    (a filter that stamps every line)."""
    quiet = [] if log_ferret else ['ferret_log() { case "$*" in ERROR*) ;; *) return 0 ;; esac   # outputs: log.ferret off',
                                   "    echo \"$(date -u '+%Y-%m-%d %H:%M:%S,%3N') [ferret task $FERRET_TASK] $*\" >&2; }"]
    return [*_log_lines(label), *quiet]


def _log_lines(label: bool) -> list[str]:
    return [
        "# ---- log format, as the PanDA pilot wrapper: 'YYYY-MM-DD HH:MM:SS,mmm [label] message' (UTC) ----",
        'FERRET_TASK="${SLURM_PROCID:-${PMI_RANK:-${PALS_RANKID:-0}}}"',
        f'export FERRET_TASK FERRET_LABEL_OUTPUT="${{FERRET_LABEL_OUTPUT:-{1 if label else 0}}}"',
        "ferret_log() { echo \"$(date -u '+%Y-%m-%d %H:%M:%S,%3N') [ferret task $FERRET_TASK] $*\" >&2; }",
        "ferret_label() {   # stamp each line on stdin; FERRET_LABEL_HOW (set by ferret_label_choose) picks the way",
        '    if [ "${FERRET_LABEL_HOW:-}" = perl ]; then',
        f'        perl "${RUN_DIR_VAR}/{LABEL_SCRIPT}"           # milliseconds, fast; the code is a job input',
        "    else                                                # bash + date: slower, no perl needed",
        "        local line who",
        "        while IFS= read -r line || [ -n \"$line\" ]; do",
        "            who=$FERRET_TASK",
        '            if [ -n "${FERRET_LABEL_RANK_RE:-}" ] && [[ "$line" =~ $FERRET_LABEL_RANK_RE ]]; then   # "3: <line>"',
        '                who=${BASH_REMATCH[1]}; line=${line:${#BASH_REMATCH[0]}}',
        "            fi",
        "            printf '%s [task %s] %s\\n' \"$(date -u '+%Y-%m-%d %H:%M:%S,%3N')\" \"$who\" \"$line\"",
        "        done",
        "    fi",
        "}",
        "ferret_label_choose() {   # try each way on one line; keep the first that stamps it, else stamping off",
        "    local how out re='^[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2},[0-9]{3} \\[task [^]]*\\] ferret-label-check$'",
        "    for how in perl bash; do",
        f'        if [ \"$how\" = perl ] && ! {{ command -v perl >/dev/null 2>&1 && [ -f \"${RUN_DIR_VAR}/{LABEL_SCRIPT}\" ]; }}; then',
        f'            ferret_log "line stamping: no perl or no {LABEL_SCRIPT} in the run directory"; continue',
        "        fi",
        "        out=\"$(printf 'ferret-label-check\\n' | FERRET_LABEL_HOW=$how ferret_label 2>&1)\"",
        '        if [[ "$out" =~ $re ]]; then',
        '            export FERRET_LABEL_HOW=$how',
        '            ferret_log "line stamping with $how$([ "$how" = perl ] && echo " ($(command -v perl))")"',
        "            return 0",
        "        fi",
        "        ferret_log \"line stamping with $how does not work: $(printf '%s' \"$out\" | head -c 400 | tr '\\n' ' ')\"",
        "    done",
        '    export FERRET_LABEL_OUTPUT=0',
        '    ferret_log "line stamping off: the output below is left as the job writes it"',
        "}",
    ]


def run_labelled(command: str) -> list[str]:
    """Run `command`, stamping its stdout and stderr (kept apart) when labelling is on and a way to
    stamp works on this node (ferret_label_choose turns it off otherwise); sets $rc."""
    return [
        '[ "$FERRET_LABEL_OUTPUT" = 1 ] && ferret_label_choose',
        'if [ "$FERRET_LABEL_OUTPUT" = 1 ]; then',
        # the filters ignore the walltime signal and end when the job closes its output: a filter killed
        # first makes the job's next write fail (SIGPIPE) before it can note its end
        f"    {{ {command} ; }} 2> >(trap '' TERM INT HUP; ferret_label >&2) | (trap '' TERM INT HUP; ferret_label)",
        "    rc=${PIPESTATUS[0]}",
        "    sleep 0.2                                # let the stderr filter finish its last lines",
        "else",
        f"    {command}",
        "    rc=$?",
        "fi",
    ]


def job_start_lines(markers: list[str], work_root: str | None = None, label: bool = False,
                    written_at: str | None = None, log_ferret: bool = True) -> list[str]:
    """What every Ferret job does first: log functions, find and enter the run directory, then log
    which Ferret build wrote the job. (header_lines() goes at the very top of the command.)"""
    return [*log_lines(label, log_ferret), *run_dir_lines(markers, work_root), *banner_lines(written_at)]


def run_dir_lines(markers: list[str], work_root: str | None = None) -> list[str]:
    """Set and export $FERRET_RUN_DIR and cd there (needs log_lines() first, for ferret_log). Candidates, in order: the job script's directory,
    <work_root>/$GLOBUSIRI_RUN_ID (GlobusIRI's remote.work_dir; the shell template exports the run
    id), the current directory. `markers`: names of uploaded files; the first candidate holding one
    of them wins."""
    test = " || ".join(f'[ -e "$d/{m}" ]' for m in markers) or "true"
    names = " ".join(shlex.quote(m) for m in markers) or "(none)"
    return [
        "# ---- the run directory: where GlobusIRI uploaded this job (never trust $PWD for it) ----",
        f"{RUN_DIR_VAR}=",
        'for d in "$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]:-$0}")")" 2>/dev/null && pwd -P)" '
        + (f'"{work_root}/${{GLOBUSIRI_RUN_ID:-}}" ' if work_root else "")
        + '"$(pwd -P)"; do',
        f'    if [ -n "$d" ] && {{ {test}; }}; then {RUN_DIR_VAR}="$d"; break; fi',
        "done",
        f'[ -n "${RUN_DIR_VAR}" ] || {{ ferret_log "run directory not found (no {names} next to the job '
        f'script or in $(pwd -P))"; exit 2; }}',
        f'export {RUN_DIR_VAR}',
        f'cd "${RUN_DIR_VAR}" || exit 2',
        f'export {SCRATCH_VAR}="${RUN_DIR_VAR}/{SCRATCH_DIR}"          # Ferret\'s own files (see jobscript.SCRATCH_DIR)',
        f'mkdir -p "${SCRATCH_VAR}"',
    ]


# ======================================================================== results: what the job wrote
# Before the reorganisation into Ferret 0.3.0, the job packed its run directory into results.tgz and
# `ingest` unpacked it on this machine. Adopted jobs do the same: task 0 packs every file the job
# created or changed (newer than a mark set just before the job; inputs and Ferret's own files are
# older or excluded) and `ferret status` unpacks it into $FERRET_RESULTS_DIR/<run_id>/files/ when the
# run ends. Files over max_file_mb, or past max_total_mb, stay on the facility and are listed in
# results_manifest.txt (inside the archive) with their size and path.

RESULTS_ARCHIVE = "results.tgz"
RESULTS_MANIFEST = "results_manifest.txt"
RESULTS_DEFAULTS = {"enabled": True, "max_file_mb": 500, "max_total_mb": 5000, "exclude": []}
# never packed: Ferret's and GlobusIRI's own files (its job script, and the stdout/stderr it downloads
# anyway), the archives themselves, and Python's byte-code caches (__pycache__/*.pyc: written next
# to any .py the job imports from its folders, e.g. the SPOT proxy shim on PYTHONPATH, 2026-12-29)
RESULTS_ALWAYS_EXCLUDED = [SCRATCH_DIR + "/*", ".globusiri*", "executable_batch*", "*_stdout.txt", "*_stderr.txt",
                           RESULTS_ARCHIVE, "jobrecord.tgz", RESULTS_MANIFEST, "*.pyc"]


def results_settings(site: dict, overrides: dict | None = None) -> dict:
    """Defaults < the site profile's `results:` block < this job's options (None values ignored)."""
    out = dict(RESULTS_DEFAULTS)
    out.update({k: v for k, v in (site.get("results") or {}).items() if v is not None})
    out.update({k: v for k, v in (overrides or {}).items() if v is not None})
    out["node_wait_s"] = node_wait_s(site)
    return out


def node_wait_s(site: dict | None) -> int:
    """How long task 0 waits at the end for the other tasks: the site's batch.node_wait_s (0 = not)."""
    wait = ((site or {}).get("batch") or {}).get("node_wait_s")
    return int(NODE_WAIT_DEFAULT_S if wait is None else wait)





def results_before_lines() -> list[str]:
    """Just before the job: the mark that tells the job's files from what was there before (1 s back:
    on file systems with whole-second times a file written in the same second still counts), and
    where the job starts."""
    return ["# ---- results: mark the start (files newer than this are the job's) ----",
            f'[ "$FERRET_TASK" = 0 ] && touch -d "@$(( $(date +%s) - 1 ))" "${SCRATCH_VAR}/job_start"',
            'FERRET_JOB_DIR="$(pwd -P)"']


_RESULTS_SHELL = r"""
# ---- results: task 0 packs what the job wrote into @ARCHIVE@ (downloaded at the end) ----
ferret_results_collect() {   # <dir> <name prefix> <list file>: the job's files -> list + manifest
    local dir=$1 prefix=$2 list=$3 size rel pat why quiet
    while read -r size rel; do
        why="" quiet=""
        for pat in @QUIET@; do                                    # Ferret's own files and the inputs: silently
            [[ "$rel" == $pat ]] && { quiet=1; break; }
        done
        [ -n "$quiet" ] && continue
        for pat in @EXCLUDES@; do
            [[ "$rel" == $pat || "${rel##*/}" == $pat ]] && { why="excluded ($pat)"; break; }
        done
        if [ -z "$why" ] && [ "$size" -gt $(( @MAX_FILE_MB@ * 1000000 )) ]; then
            why="over @MAX_FILE_MB@ MB, left on the facility"
        elif [ -z "$why" ] && [ $(( FR_TOTAL + size )) -gt $(( @MAX_TOTAL_MB@ * 1000000 )) ]; then
            why="past the @MAX_TOTAL_MB@ MB total, left on the facility"
        fi
        if [ -n "$why" ]; then
            printf '%-12s %s%s  [%s]\n' "$size" "$prefix" "$rel" "$why" >> "$FR_MANIFEST"
            FR_LEFT=$(( FR_LEFT + 1 ))
        else
            printf '%s\n' "$rel" >> "$list"
            printf '%-12s %s%s\n' "$size" "$prefix" "$rel" >> "$FR_MANIFEST"
            FR_TOTAL=$(( FR_TOTAL + size )); FR_N=$(( FR_N + 1 ))
        fi
    done < <(cd "$dir" && find . -path ./@SCRATCH_DIR@ -prune -o -type f -newer "$FR_SCRATCH/job_start" \
                 -printf '%s %P\n' 2>/dev/null | sort -n)       # smallest first: logs before big outputs
}
ferret_results_pack() {      # task 0, after finish_lines waited for the other tasks
    FR_RUN="$@RUN_DIR_VAR@" FR_SCRATCH="$@SCRATCH_VAR@"
    local runlist="$FR_SCRATCH/results.run" joblist="$FR_SCRATCH/results.job" tarball="$FR_SCRATCH/results.tar"
    FR_MANIFEST="$FR_SCRATCH/@MANIFEST@" FR_TOTAL=0 FR_N=0 FR_LEFT=0     # the manifest goes in the archive only
    : > "$runlist"; : > "$joblist"
    { echo "# files the job wrote: size in bytes, path (job_dir/ = the directory it started in), why one was left out"
      echo "# run directory $FR_RUN on $(hostname), $(date -u '+%Y-%m-%d %H:%M:%S UTC')"; } > "$FR_MANIFEST"
    [ -e "$FR_SCRATCH/job_start" ] || touch -d @0 "$FR_SCRATCH/job_start"
    ferret_results_collect "$FR_RUN" "" "$runlist"
    case "$FERRET_JOB_DIR/" in
        "$FR_RUN"/*) ;;                                           # started in (or under) the run directory
        *) [ -d "$FERRET_JOB_DIR" ] && ferret_results_collect "$FERRET_JOB_DIR" job_dir/ "$joblist" ;;
    esac
    if tar -cf "$tarball" -C "$FR_SCRATCH" @MANIFEST@ && tar -rf "$tarball" -C "$FR_RUN" -T "$runlist" \
       && { [ ! -s "$joblist" ] || tar -rf "$tarball" -C "$FERRET_JOB_DIR" \
                                       --transform 's,^,job_dir/,' -T "$joblist"; } \
       && gzip -c "$tarball" > "$FR_RUN/@ARCHIVE@"; then
        ferret_log "results: $FR_N file(s), $(( FR_TOTAL / 1000000 )) MB in @ARCHIVE@$( [ "$FR_LEFT" -gt 0 ] \
            && echo "; $FR_LEFT left out (see @MANIFEST@ in it)")"
    else                                                          # the download expects the archive: keep one
        echo "# packing failed on $(hostname); the files are in $FR_RUN" >> "$FR_MANIFEST"
        tar -czf "$FR_RUN/@ARCHIVE@" -C "$FR_SCRATCH" @MANIFEST@
        ferret_log "results: packing failed; @ARCHIVE@ has only @MANIFEST@ (files stay in $FR_RUN)"
    fi
    rm -f "$tarball" "$runlist" "$joblist" "$FR_MANIFEST"
}
( ferret_results_pack ) || true
"""


def results_after_lines(cfg: dict, inputs: list[str] | None = None) -> list[str]:
    """Task 0, after the job (inside finish_lines): pack the run directory's new files (and the start
    directory's, as job_dir/, when the job ran elsewhere). Best effort: nothing here changes the job's
    exit code, and the archive always exists (at least with the manifest), so the download never fails
    for want of it. The job's `inputs` (names in the run directory) are left out: they came from this
    machine."""
    quiet = " ".join(shlex.quote(p) for p in RESULTS_ALWAYS_EXCLUDED + list(inputs or []))
    excludes = " ".join(shlex.quote(p) for p in cfg.get("exclude") or []) or "''"
    text = _RESULTS_SHELL
    for key, value in {"@ARCHIVE@": RESULTS_ARCHIVE, "@MANIFEST@": RESULTS_MANIFEST, "@EXCLUDES@": excludes,
                       "@QUIET@": quiet,
                       "@MAX_FILE_MB@": str(int(cfg["max_file_mb"])), "@MAX_TOTAL_MB@": str(int(cfg["max_total_mb"])),
                       "@RUN_DIR_VAR@": RUN_DIR_VAR, "@SCRATCH_VAR@": SCRATCH_VAR, "@SCRATCH_DIR@": SCRATCH_DIR}.items():
        text = text.replace(key, value)
    return text.strip("\n").splitlines()


# ======================================================================== the end of every Ferret job
_FINISH_SHELL = r"""
# ---- the end: each task notes its exit code; task 0 waits for the others, then writes the
# ---- archives (job record, results) and removes Ferret's scratch directory ($@SCRATCH_VAR@)
# One line per task in one file ("<task> <exit code>"), not a file per task: a short append is
# atomic on Lustre and NFS, and a large job does not leave thousands of marks. Ferret's site batch
# script writes the lines of its tasks itself (FERRET_N_TASK_PER_NODE set: one leader per node);
# here only the tasks of this node that wrote none get one.
FERRET_DONE="$@SCRATCH_VAR@/done.txt"
if [ -n "${FERRET_N_TASK_PER_NODE:-}" ]; then
    for (( t = ${FERRET_NODE:-0} * FERRET_N_TASK_PER_NODE; t < (${FERRET_NODE:-0} + 1) * FERRET_N_TASK_PER_NODE; t++ )); do
        grep -q "^$t " "$FERRET_DONE" 2>/dev/null || echo "$t $rc" >> "$FERRET_DONE"
    done
else
    echo "$FERRET_TASK $rc" >> "$FERRET_DONE"
fi
ferret_done_count() {  # tasks that noted their end (each once, should a line come twice)
    [ -f "$FERRET_DONE" ] && awk '{ print $1 }' "$FERRET_DONE" | sort -u | wc -l || echo 0; }
ferret_wait_all() {   # sets FERRET_ALL_DONE=1 once every task has noted its end (or 0 after the wait)
    local n="${FERRET_N_TASK:-${SLURM_NTASKS:-1}}" waited=0 most=@NODE_WAIT_S@
    [ -n "${FERRET_TERM:-}" ] && most=0               # walltime: pack what there is while there is time
    while [ "$(ferret_done_count)" -lt "$n" ] && [ "$waited" -lt "$most" ]; do
        sleep 10; waited=$(( waited + 10 ))
    done
    FERRET_ALL_DONE=1
    [ "$(ferret_done_count)" -ge "$n" ] || { FERRET_ALL_DONE=0
        ferret_log "end: going on after $waited s without all $n tasks done${FERRET_TERM:+ (the job was told to stop)}"; }
}
ferret_job_rc() {     # the job's exit code: the first task (in task order) that failed, else task 0's
    local first
    first=$(awk '$2 != 0' "$FERRET_DONE" 2>/dev/null | sort -n | head -n 1)
    if [ -n "$first" ]; then
        [ "${first%% *}" = "$FERRET_TASK" ] || ferret_log "end: task ${first%% *} failed (exit ${first##* })"
        rc=${first##* }
    fi
}
ferret_tidy() {       # remove $@SCRATCH_VAR@ unless kept: a task failed or did not report (on_failure), always
    local keep="${FERRET_KEEP_SCRATCH:-@KEEP@}" failed why=""
    failed=$(awk '$2 != 0' "$FERRET_DONE" 2>/dev/null | wc -l)
    if [ "$FERRET_ALL_DONE" != 1 ]; then why="not every task reported its end"   # may still be running
    elif [ "$keep" = always ]; then why="FERRET_KEEP_SCRATCH=always"
    elif [ "$keep" != never ] && [ "$failed" -gt 0 ]; then why="$failed task(s) ended with an error"
    fi
    if [ -n "$why" ]; then
        ferret_log "kept $@SCRATCH_VAR@ ($why): Ferret's helper scripts and marks, for a look"
    else
        rm -rf "$@SCRATCH_VAR@"
    fi
}
"""


def term_lines() -> list[str]:
    """Before the job: note a walltime signal (SIGTERM), so task 0 packs the record and results right
    away instead of waiting for tasks that are being stopped too."""
    return ["# ---- a walltime signal: note it; task 0 then packs without waiting for the others ----",
            "trap 'FERRET_TERM=1; ferret_log \"the job was told to stop (SIGTERM)\"' TERM"]


def finish_lines(site: dict | None = None, results: dict | None = None, inputs: list[str] | None = None,
                 record: bool = False, keep: str = KEEP_SCRATCH_DEFAULT) -> list[str]:
    """The end of a Ferret job, after `rc` holds the job's exit code: every task notes it; task 0
    waits for the others (the site's batch.node_wait_s; not after a walltime signal), writes
    jobrecord.tgz (`record`) and results.tgz (`results`: results_settings()), removes the scratch
    directory unless `keep` (outputs scratch.keep: never | on_failure | always) says otherwise, and
    sets rc to the first failed task's code. The other tasks set rc=0: their codes are in done.txt.
    Other tasks are done after noting their end: nothing they run can recreate what task 0 removes."""
    if keep not in KEEP_SCRATCH_CHOICES:
        raise ValueError(f"scratch.keep: {keep!r} is not one of {', '.join(KEEP_SCRATCH_CHOICES)}")
    text = _FINISH_SHELL
    for key, value in {"@SCRATCH_VAR@": SCRATCH_VAR, "@NODE_WAIT_S@": str(node_wait_s(site)),
                       "@KEEP@": keep}.items():
        text = text.replace(key, value)
    lines = text.strip("\n").splitlines()
    lines.append('if [ "$FERRET_TASK" = 0 ]; then')
    lines.append("ferret_wait_all")
    if record:
        from . import record as R
        lines += R.after_lines()
    if results:
        lines += results_after_lines(results, inputs)
    lines += ["ferret_tidy", "ferret_job_rc",
              # the other tasks end with 0: their codes are in done.txt, and a non-zero end makes the
              # scheduler stop the job's other tasks (Perlmutter 2026-11-30, job 62317827: no record)
              "else", "rc=0", "fi"]
    return lines
