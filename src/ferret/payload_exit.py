"""The job script's own exit code: fail the Ferret job with it, or only record it.

    adopt --payload-exit propagate|log      (site profile: payload.exit; default propagate)
    adopt --payload-exit-file FILE          (site profile: payload.exit_file; default none)

propagate (the default, as before): the script's exit code is the task's and the job's.
log: the script's code is recorded and the task ends with 0, so only Ferret's own steps (setup,
     container, /cvmfs: exitcodes.JOB, 87-99) can fail the job. For test jobs whose failure is a
     result to look at (an ART test, a SPOT job), not a reason to fail the run. A task Ferret
     stopped (walltime_stop's signal) still ends with the script's code: the stop is Ferret's.

--payload-exit-file FILE: for scripts that write their real code to a file and exit 0 themselves
(SPOT's jobs end with `echo $? > __exitcode`). FILE is relative to the task's folder
($FERRET_TASK_DIR) and is removed before the script starts, so a file from an earlier attempt is
never read. The recorded code is then the file's first line, except that a file saying 0 does not
hide the script's own failure. When the file is missing or unreadable (the script crashed or was
killed before writing it), the code recorded is the script's own when it is not 0, else "missing".
In propagate mode a missing file ends the task with exitcodes.JOB.PAYLOAD_EXIT_MISSING (87), and a
code outside 0-255 with 1 (the real number stays in the record).

How it works on the facility: Ferret's batch script (adopt_batch.sh.j2) runs the script through a
small runner when either option is set. The runner tells the script's code apart from Ferret's by
when it happens, not by its number: a script that exits 98 is still the script's. Per task it writes
    task_<N>/work/ferret_payload_exit.<N>   the recorded code: in the folder the task runs in
                                            ($FERRET_TASK_DIR; the job's folder with tasks.dir=shared),
                                            one name per task; comes back in results.tgz
    jobinfo/payload_exit/<N>.tsv            one line (in the job record), a file per task so tasks on
                                            several nodes never append to one shared file:
                                            task  host  code  source  script_rc  mode  exit_file
(the .tsv only with a job record on) and one line in the task's log. A task killed together with
its runner (SIGKILL) records nothing.

Where to read it: run.json `payload` (and job_record.payload with a job record), a `payload:` line
in `ferret status` and `ferret record`:
    {"mode": "log", "exit_file": "__exitcode",
     "exit_codes": {"0": 65, "1": 137, "2": "missing"},   # task id -> int, or "missing"
     "script_exit_codes": {"0": 0, "1": 137, "2": 0},     # what the script itself returned
     "sources": {"0": "exit_file", "1": "script, exit_file missing", "2": "missing"}}
Sources: exit_file (read from it), script (no exit file set), "script, exit_file missing" (the file
was not there; the script's non-zero code is recorded), "script, exit_file said 0" (the script
failed after writing 0), missing (no file and the script returned 0).
"""
from __future__ import annotations

from pathlib import Path

MODES = ("propagate", "log")
DEFAULT_MODE = "propagate"
MISSING = "missing"                       # the exit file was not there and the script returned 0
TSV_DIR = "payload_exit"                  # jobinfo/payload_exit/<task>.tsv (the job record)
TSV_COLUMNS = ("task", "host", "code", "source", "script_rc", "mode", "exit_file")
TASK_FILE = "ferret_payload_exit"         # <TASK_FILE>.<task> in each task's folder (results.tgz)
ENV_MODE, ENV_FILE = "FERRET_PAYLOAD_EXIT", "FERRET_PAYLOAD_EXIT_FILE"
SHOWN_TASKS = 8                           # summary_line lists at most this many tasks' codes


class PayloadExitError(ValueError):
    """A bad --payload-exit / payload.exit value."""


def resolve(mode: str | None = None, exit_file: str | None = None, site: dict | None = None) -> dict:
    """The settings for one job: command-line values win over the site profile's `payload:` block.

    Returns {"mode": "propagate"|"log", "exit_file": str|None}. Raises PayloadExitError for a mode
    that is not one of MODES.
    """
    profile = (site or {}).get("payload") or {}
    # str(): YAML reads `exit: on` / `exit: yes` as a bool, which must give the message below
    chosen = str(mode or profile.get("exit") or DEFAULT_MODE).strip().lower()
    if chosen not in MODES:
        raise PayloadExitError(f"--payload-exit / payload.exit is one of {', '.join(MODES)} (got {chosen!r})")
    return {"mode": chosen, "exit_file": exit_file or profile.get("exit_file") or None}


def is_default(settings: dict | None) -> bool:
    """True when nothing changes for the job: propagate, and no exit file."""
    return not settings or (settings.get("mode", DEFAULT_MODE) == DEFAULT_MODE and not settings.get("exit_file"))


def env(settings: dict | None) -> dict[str, str]:
    """The job's environment variables for Ferret's batch script ({} when nothing changes)."""
    if is_default(settings):
        return {}
    out = {ENV_MODE: settings["mode"]}
    if settings.get("exit_file"):
        out[ENV_FILE] = settings["exit_file"]
    return out


def describe(settings: dict | None) -> str:
    """One line for `adopt show`."""
    if is_default(settings):
        return "the script's exit code is the job's (--payload-exit propagate)"
    source = f"{settings['exit_file']} (else the script's code)" if settings.get("exit_file") else "the script's code"
    if settings["mode"] == "log":
        return f"{source}: recorded only; the job fails only on Ferret's own steps (--payload-exit log)"
    return f"{source}: recorded, and the job's exit code (--payload-exit propagate)"


# ---------------------------------------------------------------- reading what the job recorded

def _code(text: str) -> int | str:
    """A recorded code: an int when it is a number, else the text ("missing")."""
    text = text.strip()
    return int(text) if text.lstrip("-").isdigit() else (text or MISSING)


def parse_tsv(text: str) -> dict | None:
    """The lines of jobinfo/payload_exit/*.tsv -> the payload block (see the module docstring); None when empty."""
    rows = [line.split("\t") for line in (text or "").splitlines() if line.strip()]
    rows = sorted((dict(zip(TSV_COLUMNS, r, strict=True)) for r in rows if len(r) == len(TSV_COLUMNS)),
                  key=lambda r: r["task"].zfill(8))
    if not rows:
        return None
    return {"mode": rows[0]["mode"] or None, "exit_file": rows[0]["exit_file"] or None,
            "exit_codes": {r["task"]: _code(r["code"]) for r in rows},
            "script_exit_codes": {r["task"]: _code(r["script_rc"]) for r in rows},
            "sources": {r["task"]: r["source"] for r in rows}}


def record_block(info: Path) -> dict | None:
    """The payload block from a job record's jobinfo/ folder (None when the job set neither option)."""
    lines = []
    for path in sorted((Path(info) / TSV_DIR).glob("*.tsv")):
        try:
            lines.append(path.read_text(errors="replace"))
        except OSError:
            continue
    return parse_tsv("".join(lines))


def from_results(files: Path) -> dict | None:
    """The payload block from the unpacked results (the ferret_payload_exit.<task> file in each
    task's folder): for runs without a job record. The task id is the file name's suffix."""
    files = Path(files)
    if not files.is_dir():
        return None
    codes = {}
    for marker in files.rglob(TASK_FILE + ".*"):
        task = marker.name[len(TASK_FILE) + 1:]
        if task.isdigit():
            codes[str(int(task))] = _code(marker.read_text(errors="replace"))
    if not codes:
        return None
    codes = dict(sorted(codes.items(), key=lambda item: int(item[0])))
    return {"mode": None, "exit_file": None, "exit_codes": codes, "script_exit_codes": {}, "sources": {}}


def summary_line(block: dict | None) -> str | None:
    """One line for `ferret status` / `ferret record`: 'payload: exit 0 (all 4 tasks)' or the codes
    per task. None without a payload block."""
    if not block or not block.get("exit_codes"):
        return None
    codes = block["exit_codes"]
    mode = f" ({block['mode']})" if block.get("mode") else ""
    distinct = {str(c) for c in codes.values()}
    if len(distinct) == 1:                                   # every task the same: one code
        which = f"task {next(iter(codes))}" if len(codes) == 1 else f"all {len(codes)} tasks"
        return f"payload: exit {distinct.pop()} ({which}){mode}"
    shown = ", ".join(f"task {task}: {code}" for task, code in list(codes.items())[:SHOWN_TASKS])
    more = f", ... ({len(codes) - SHOWN_TASKS} more)" if len(codes) > SHOWN_TASKS else ""
    return f"payload: {shown}{more}{mode}"
