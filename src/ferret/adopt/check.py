"""`ferret adopt check`: the options of `adopt submit`, parsed and resolved, without submitting.

The options go through the same parser as `adopt submit` (cli/adopt_cmd.py registers both from one
list) and are merged with the site profile, `user/config.yaml`, --site-set and GlobusIRI's local
sites.yaml in the same order. The result is one JSON report (REPORT_FORMAT). Nothing is written, no
bundle is rendered, and GlobusIRI is not contacted.

  without SCRIPT   the settings the options decide: outputs, results.tgz limits, walltime stop,
                   setup steps, container, CVMFS, and the --set items as GlobusIRI keys
  with SCRIPT      also each job as `adopt submit` would build it (resources after --set and the
                   queue's defaults, tasks, stop, notes and warnings), for plain scripts (payload)
                   and batch scripts (direct). A script that calls sbatch/qsub itself (capture) is
                   not run: its jobs are not resolved, and the report says so.

hpcb calls it at review time for a scan's Ferret options block (`ferret adopt check ... SCRIPT`).
"""
from __future__ import annotations

import dataclasses
import re
from pathlib import Path

REPORT_FORMAT = 1      # raise when a key of the report changes meaning or goes away

# the parser's bookkeeping, not options (cli/__init__.py and cli/adopt_cmd.py set these)
NOT_OPTIONS = {"fn", "argv", "ferret_options", "cmd", "adopt_cmd", "site_set_after"}
# job environment values that are never shown (as in the job script's mount context)
SECRET_NAME = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|KEY|CREDENTIAL|COOKIE", re.IGNORECASE)


def empty_report() -> dict:
    """The report's keys, all present from the start, so a reader never meets a missing one."""
    return {"report_format": REPORT_FORMAT, "command": "adopt check", "ok": True,
            "submit_would_stop": False, "errors": [], "warnings": [], "notes": [],
            "options": {}, "site": None, "outputs": None, "results": None, "walltime_stop": None,
            "setup": None, "container": None, "sets": [], "cvmfs": None, "script": None, "jobs": []}


def error_report(message: str) -> dict:
    """The report for options that do not parse (main() calls this for `adopt check`)."""
    report = empty_report()
    add_error(report, message)
    return report


def add_error(report: dict, message: str) -> None:
    report["errors"].append(str(message))
    report["ok"] = False


def check(args, load_site) -> dict:
    """Resolve the options in `args` (the namespace of `adopt check`). `load_site()` returns the
    site profile with --site-set and GlobusIRI's sites.yaml applied (cli.common.site_for)."""
    report = empty_report()
    report["options"] = options_as_given(args)
    try:
        site = load_site()
    except (ValueError, SystemExit) as exc:       # an unknown site; a --site-set key the profile lacks
        add_error(report, _message(exc))
        return report
    report["site"] = site_summary(site)
    # each part on its own, so one bad option does not hide what the others resolve to
    for name, part in (("outputs", _outputs), ("results", _results), ("walltime_stop", _walltime_stop),
                       ("setup", _setup), ("container", _container), ("sets", _sets), ("cvmfs", _cvmfs)):
        try:
            report[name] = part(args, site)
        except (ValueError, SystemExit) as exc:
            add_error(report, _message(exc))
    _script_and_jobs(args, site, report)
    return report


def _message(exc: BaseException) -> str:
    """The text of an error; SystemExit carries it as its code."""
    text = exc.code if isinstance(exc, SystemExit) else str(exc)
    return str(text).removeprefix("ferret: ")


# ======================================================================== the parts without a script

def options_as_given(args) -> dict:
    """Every option of the namespace, as parsed (before any merging), in JSON-friendly form."""
    out = {}
    for key, value in sorted(vars(args).items()):
        if key in NOT_OPTIONS or key.startswith("_"):
            continue
        out[key] = _plain(value)
    return out


def _plain(value):
    """Dataclasses (SetupStep), paths and tuples -> dicts, strings and lists."""
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return dataclasses.asdict(value)
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    return value


def site_summary(site: dict) -> dict:
    """Which profile, what changed it for this command, and what GlobusIRI's sites.yaml applied."""
    g = site.get("_globusiri") or {}
    return {"profile": site.get("profile"), "name": site.get("name"), "globusiri_site": site.get("globusiri_site"),
            "scheduler": site.get("scheduler"), "default_queue": site.get("default_queue"),
            "site_sets": list(site.get("_site_sets") or []),
            "globusiri_sites": {"file": g.get("sites_yaml"), "applied": list(g.get("applied") or []),
                                "error": g.get("error")} if g else None}


def _outputs(args, site) -> dict:
    from .. import outputs as O
    from .from_args import outputs_from_args
    resolved = outputs_from_args(args)
    return {"items": O.public(resolved), "source": dict(resolved.get("_source") or {})}


def _results(args, site) -> dict:
    from .. import outputs as O
    from ..jobscript import results_settings
    from .from_args import outputs_from_args
    return results_settings(site, {"enabled": bool(O.public(outputs_from_args(args)).get("results")),
                                   "max_file_mb": args.results_max_file_mb,
                                   "max_total_mb": args.results_max_total_mb,
                                   "exclude": args.results_exclude or None})


def _walltime_stop(args, site) -> dict:
    """defaults.yaml walltime_stop with --stop-before/--stop-signal on top; the values are checked
    here (the seconds themselves need the walltime, which only a job has: see jobs[].stop)."""
    from .. import early_stop
    from ..timeutil import parse_duration
    from .from_args import stop_from_args
    cfg = early_stop.settings(stop_from_args(args))
    cfg["signal"] = early_stop.signal_name(cfg["signal"])
    for key in ("before", "at_most", "grace"):
        text = str(cfg[key]).strip()
        ok = _is_percent(text) if text.endswith("%") else parse_duration(text, bare="s") is not None
        if not ok:
            raise ValueError(f"walltime_stop.{key}: cannot read {cfg[key]!r} as a duration or a percentage "
                             f"({'--stop-before' if key == 'before' else 'defaults.yaml walltime_stop'})")
    return cfg


def _is_percent(text: str) -> bool:
    try:
        return 0 <= float(text[:-1]) <= 100
    except ValueError:
        return False


def _setup(args, site) -> dict:
    """--setup / --setup-script steps, in order, and the shell lines they become; a missing
    --setup-script file is an error, as for submit."""
    from .setup import missing_scripts, setup_lines
    steps = list(args.setup or [])
    missing = missing_scripts(steps)
    if missing:
        raise ValueError(f"--setup-script: no such file: {', '.join(missing)}")
    lines, _files = setup_lines(steps)
    return {"steps": [{"kind": s.kind, "text": s.text} for s in steps], "lines": lines}


def _container(args, site) -> dict | None:
    from .from_args import container_from_args
    c = container_from_args(args)
    if c is None:
        return None
    return {"image": c.image or None, "binds": list(c.binds or []), "exe": c.exe,
            "swtype": c.swtype, "interpreter": c.interpreter}


def _sets(args, site) -> list[dict]:
    """--set items: each as typed, as the GlobusIRI key it becomes, and its value as YAML reads it."""
    import yaml

    from .. import resources as RN
    out = []
    for typed, item in zip(args.set or [], RN.translate_sets(args.set), strict=True):
        key, eq, text = item.partition("=")
        if not eq or not key.strip():
            raise ValueError(f"--set needs key=value, got '{typed}'")
        out.append({"given": typed, "key": key.strip(), "value": yaml.safe_load(text) if text.strip() else ""})
    return out


def _cvmfs(args, site) -> dict:
    """The site's CVMFS settings as a job would use them (cvmfs_config.resolve), and their summary."""
    from ..cvmfs_config import describe, resolve
    cfg = resolve(site)
    return {"settings": cfg, "summary": describe(cfg) if cfg["exe"] else []}


# ======================================================================== with a script: the jobs

def _script_and_jobs(args, site, report: dict) -> None:
    """With SCRIPT: how it would be submitted and, unless it would have to run here, its jobs."""
    if not args.script:
        report["notes"].append("no SCRIPT given: the jobs (resources, tasks, stop) are not resolved")
        return
    from . import batch as site_batch
    source = Path(args.script).expanduser().resolve()
    report["script"] = {"path": str(source), "args": list(args.script_args or []), "exists": source.is_file()}
    if not source.is_file():
        add_error(report, f"{source}: no such script")
        return
    mode = site_batch.classify(source) if args.mode == "auto" else args.mode
    report["script"]["mode"] = mode
    if mode == "capture":
        report["notes"].append("the script calls sbatch/qsub itself (capture): `adopt submit` runs it on this "
                               "machine to see its jobs; check does not run it, so its jobs are not resolved")
        return
    try:
        from .from_args import plan_from_args
        jobs, _output = plan_from_args(args, site)
    except (ValueError, SystemExit) as exc:        # AdoptError, CaptureError, a missing project, ...
        add_error(report, _message(exc))
        return
    for a in jobs:
        job = job_summary(a)
        report["jobs"].append(job)
        report["warnings"] += [f"job {a.run_name}: {w}" for w in job["warnings"]]
    report["submit_would_stop"] = bool(report["warnings"]) and not getattr(args, "yes", False)


def job_summary(a) -> dict:
    """One job as `adopt submit` would send it: GlobusIRI's resources under Ferret's names too."""
    from ..resources import to_ferret
    req, job = a.request, a.job
    staging = (job.get("staging") or {}).get("https_stageout") or {}
    return {"index": a.call.index, "run_name": a.run_name, "tool": a.call.tool,
            "resources": to_ferret(job["resources"]), "globusiri_resources": dict(job["resources"]),
            "tasks_per_node": req.tasks_per_node, "stop": req.stop,
            "container": req.container, "interpreter": req.interpreter,
            "env": {k: ("<hidden>" if SECRET_NAME.search(k) else v) for k, v in sorted(req.env.items())},
            "inputs": sorted(job.get("inputs") or {}), "stageout": list(staging.get("files") or []),
            "notes": list(req.notes), "warnings": list(req.warnings)}


def exit_code(report: dict) -> int:
    """USAGE when something does not resolve, WARNINGS when `adopt submit` would stop for warnings
    (without --yes), else OK: the same codes `adopt submit` uses."""
    from ..exitcodes import CLI
    if not report["ok"]:
        return CLI.USAGE
    return CLI.WARNINGS if report["submit_would_stop"] else CLI.OK
