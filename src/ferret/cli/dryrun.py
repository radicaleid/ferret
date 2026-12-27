"""--dry-run: one flag, one output format, on every command that writes, deletes or submits.

A dry run does the read-only checks the command would do (settings, site profile, bundle, tokens,
paths) and prints what the command would do: files and folders it would write, the facility and
project, the job it would submit. It writes, changes and submits nothing, and exits 0 once those
checks pass.

    add_args(sp, keep_temp=True)      add --dry-run (and --keep-temp) to a command's parser
    wanted(args)                      whether this command runs as a dry run
    Report("submit")                  collect "label: value" lines, then .print() -> exit code 0
    scratch_dir(args)                 where a dry run renders files it must not leave behind

Files a dry run has to render to check them (a bundle, a --record job file) go into a temporary
folder that is removed when the dry run ends, also when a check fails. --keep-temp keeps that
folder, under $FERRET_HOME/tmp/dry-run/<UTC time>/, for debugging.
"""
from __future__ import annotations

import contextlib
import tempfile
from pathlib import Path

from ..exitcodes import CLI
from .common import note

HELP = "check, then print what would happen; write, change or submit nothing (exit 0 when the checks pass)"
KEEP_TEMP_HELP = ("with --dry-run: keep the files the dry run renders (in $FERRET_HOME/tmp/dry-run/<time>/) "
                  "instead of removing them")
KEEP_TEMP_SUBDIR = Path("tmp") / "dry-run"


def add_args(sp, keep_temp: bool = False) -> None:
    """Add --dry-run (and, for commands that render files, --keep-temp) to a parser."""
    sp.add_argument("--dry-run", action="store_true", help=HELP)
    if keep_temp:
        sp.add_argument("--keep-temp", action="store_true", help=KEEP_TEMP_HELP)


def wanted(args) -> bool:
    """True when this command was given --dry-run."""
    return bool(getattr(args, "dry_run", False))


class Report:
    """What a dry run would do, printed on stdout as aligned "label  value" lines.

    Usage:
        report = Report("submit")
        report.add("would submit", bundle_path)
        report.warn("the queue is not in the site profile")
        report.fail("the iri token cannot be refreshed", CLI.BACKEND)   # a check that did not pass
        return report.print()                                    # 0, or the failed check's code
    """

    def __init__(self, command: str):
        self.command = command
        self.rows: list[tuple[str, str]] = []
        self.warnings: list[str] = []
        self.problems: list[str] = []
        self.exit_code = CLI.OK

    def add(self, label: str, value) -> None:
        """One line; a list or tuple value gives one line per item under the same label."""
        items = value if isinstance(value, (list, tuple)) else [value]
        for i, item in enumerate(items or ["(none)"]):
            self.rows.append((label if i == 0 else "", str(item)))

    def warn(self, text: str) -> None:
        """Something to read; the dry run still passes."""
        self.warnings.append(text)

    def fail(self, text: str, exit_code: int = CLI.FAILED) -> None:
        """A check that did not pass: the dry run ends with exit_code instead of 0."""
        self.problems.append(text)
        self.exit_code = self.exit_code or exit_code

    def lines(self) -> list[str]:
        width = max((len(label) for label, _ in self.rows), default=0)
        out = [f"DRY RUN: ferret {self.command} (nothing was written, changed or submitted)"]
        out += [f"  {label:<{width}}  {value}" for label, value in self.rows]
        out += [f"  WARNING: {w}" for w in self.warnings]
        out += [f"  NOT READY: {p}" for p in self.problems]
        return out

    def print(self, exit_code: int = CLI.OK) -> int:
        """Print the report; returns the first failed check's code, else exit_code (0 by default)."""
        print("\n".join(self.lines()))
        return self.exit_code or exit_code


COMMAND_LINES_SHOWN = 20         # longer job commands are cut in the report (the full script is kept with --keep-temp)


def add_submission(report: Report, res: dict, scratch: Path | None = None) -> None:
    """Add what a checked submission would send (submit.check_submission's answer) to a report.

    With a scratch folder, the rendered job script is saved there as job_script.sh, so --keep-temp
    keeps it for reading.
    """
    result = res.get("result") or {}
    spec = result.get("job_spec") or {}
    attributes = spec.get("attributes") or {}
    resources = spec.get("resources") or {}
    report.add("backend", res.get("backend") or "?")
    report.add("site", res.get("site") or "?")
    report.add("run id", result.get("run_id") or res.get("run_id"))
    job_file = res.get("job_file") or "?"
    if scratch is not None and Path(job_file).is_relative_to(Path(scratch)):
        job_file += " (a temporary copy; --keep-temp keeps it)"
    report.add("job file", job_file)
    report.add("project", attributes.get("account") or "(none set: the job would rely on the facility's default)")
    report.add("queue", attributes.get("queue_name") or "(the facility's default)")
    report.add("walltime", _duration_text(attributes.get("duration")))
    report.add("resources", _resources_text(resources, res.get("requested") or {}))
    if attributes.get("custom_attributes"):
        report.add("scheduler extras", ", ".join(f"{k}={v}" for k, v in attributes["custom_attributes"].items()))
    report.add("remote run dir", spec.get("directory") or "?")
    report.add("uploads", res.get("inputs") or ["(none)"])
    report.add("downloads", res.get("stageout") or ["(none)"])
    if res.get("sets"):
        report.add("--set", res["sets"])
    if res.get("max_attempts") is not None:
        report.add("max attempts", res["max_attempts"])
    report.add("command", _command_lines(res.get("command")))
    for token in res.get("tokens") or []:
        report.add(f"token {token['kind']}", token["text"])
        if not token.get("ready", token["valid"]):    # expired but refreshable is fine: submit renews it
            from ..backends.globus_common import login_command
            report.fail(f"the {token['kind']} token is expired and cannot be refreshed: log in first "
                        f"(`{login_command(token['kind'], token['site'])}`)", CLI.BACKEND)
    created = [f"{p['what']}: {p['path']}" for p in res.get("local_paths") or [] if p.get("status") == "would create"]
    if created:
        report.add("would create", created)
    for skipped in result.get("skipped_inputs") or []:
        report.warn(f"input skipped by GlobusIRI: {skipped}")
    if scratch is not None and result.get("script"):
        script = Path(scratch) / "job_script.sh"
        script.write_text(result["script"])
        report.add("job script", f"{len(result['script'].splitlines())} lines, rendered by GlobusIRI")


def check_rendered_job(args, report: Report, real_bundle: Path, render) -> None:
    """Dry run of a command that writes a job bundle and submits it (site discover, cvmfs alien).

    render(folder) must write the bundle into `folder` and return its path. The bundle is rendered
    in a scratch folder, checked like `submit --dry-run`, and described in the report under the
    path the real command would write it to.
    """
    from ..submit import check_submission
    with scratch_dir(args) as scratch:
        bundle = render(scratch / real_bundle.name)
        res = check_submission(bundle, scratch)
        report.add("would write", f"{real_bundle}/")
        add_submission(report, res, bundle)


def _duration_text(seconds) -> str:
    if not seconds:
        return "(the queue's default)"
    from ..timeutil import span_hms
    return span_hms(float(seconds))


def _resources_text(resources: dict, requested: dict | None = None) -> str:
    """The job spec's resources in words. A count the facility's IRI does not take (GlobusIRI leaves it
    out of the job spec, e.g. ALCF's tasks per node) comes from the job file's own resources instead,
    and one known in neither place is left out rather than shown as "?"."""
    requested = requested or {}
    if not resources and not requested:
        return "(defaults)"
    nodes = resources.get("node_count", requested.get("n_node", "?"))
    per_node = resources.get("processes_per_node", requested.get("n_process_per_node"))
    text = f"{nodes} node(s)" + (f" x {per_node} task(s)" if per_node is not None else "")
    cores = resources.get("cpu_cores_per_process")
    if cores is not None:
        text += f", {cores} core(s) per task"
    if resources.get("exclusive_node_use"):
        text += ", whole nodes"
    if resources.get("memory"):
        text += f", memory {resources['memory']}"
    return text


def _command_lines(command: str | None) -> list[str]:
    """The job's command for the report: for a job Ferret wrote, the part that differs per job;
    otherwise the command itself, cut after COMMAND_LINES_SHOWN lines."""
    if not command:
        return ["(the job file's own executable)"]
    lines = command.rstrip("\n").splitlines()
    if lines[0].startswith("# ferret-job-format"):
        return _ferret_job_lines(lines)
    if len(lines) <= COMMAND_LINES_SHOWN:
        return lines
    return lines[:COMMAND_LINES_SHOWN] + [f"... ({len(lines) - COMMAND_LINES_SHOWN} more lines)"]


def _ferret_job_lines(lines: list[str]) -> list[str]:
    """A Ferret job's layout, the environment it exports and the line that starts the script; the
    rest of its command is Ferret's own fixed job script (in full with --keep-temp)."""
    keep, in_exported = [], False
    for line in lines:
        if line.startswith("# ---- "):
            in_exported = line.startswith("# ---- environment the submission exported")
            continue
        if in_exported or line.startswith("export FERRET_N_"):
            keep.append(line)
        elif line.startswith('ferret_log "start: '):
            started = line[len('ferret_log "start: '):].rstrip('"')
            keep.append("runs: " + started.replace('\\"', '"').replace("\\$", "$"))
    header = [line for line in lines if line.startswith("# ferret ")]   # e.g. "# ferret cvmfs alien check: DIR"
    return keep or header or lines[:COMMAND_LINES_SHOWN]


@contextlib.contextmanager
def scratch_dir(args, prefix: str = "ferret-dry-run-"):
    """A folder for files a dry run renders.

    Yields a Path. Without --keep-temp it is a tempfile.TemporaryDirectory, removed when the block
    ends, whether the checks passed or raised. With --keep-temp it is
    $FERRET_HOME/tmp/dry-run/<UTC time>/ and is kept; its path is printed on stderr.
    """
    if not getattr(args, "keep_temp", False):
        with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
            yield Path(tmp)
        return
    from ..configs import home
    from ..timeutil import run_stamp
    kept = home() / KEEP_TEMP_SUBDIR / run_stamp()
    kept.mkdir(parents=True, exist_ok=True)
    try:
        yield kept
    finally:
        note(f"[ferret] --keep-temp: the dry run's files are in {kept}")
