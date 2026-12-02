"""Change a submitted job: cancel it and submit it again with new settings.

GlobusIRI cannot change a job once it is submitted (its --set applies at submission only), and the
IRI API's "Update Job" call accepts only the attributes each facility allows, which GlobusIRI does not
expose. So `ferret resubmit RUN --set resources.queue=regular ...`:

  1. reads which bundle the run came from (ferret_submission.json in GlobusIRI's run directory, else
     bundles/<run name>) and the `ferret adopt` command that wrote it (workflow_summary.json),
  2. renders the bundle again with that command plus the new --set values (yours win over the old
     ones), so the queue checks run again; with warnings it stops here and nothing is cancelled,
  3. cancels the old run if it is still going (only while its job waits in the queue, unless --force),
  4. submits the new bundle as a new run.

A bundle Ferret did not render (no saved command) is submitted as it is with GlobusIRI's --set
overrides instead, without Ferret's checks.
"""
from __future__ import annotations

import contextlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .env import bundle_dir, bundles_root
from .runstates import RUN_DONE
from .runs import run_dir, run_state

STAMP_RE = re.compile(r"-\d{8}-\d{6}(-\d+)?$")   # run id = <run name>-YYYYMMDD-HHMMSS[-N]


class ResubmitError(Exception):
    """Nothing was cancelled or submitted; the message says why and what to do."""


@dataclass
class Plan:
    run_id: str
    state: dict
    bundle: Path
    argv: list[str] | None = None                  # `ferret ...` that renders the bundle again (new sets)
    cwd: str | None = None
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------- finding the bundle

def run_name(run_id: str) -> str:
    return STAMP_RE.sub("", run_id)


def submission_record(run_id: str) -> dict:
    from .submit import SUBMISSION_RECORD
    d = run_dir(run_id)
    try:
        return json.loads((d / SUBMISSION_RECORD).read_text()) if d else {}
    except (OSError, ValueError):
        return {}


def find_bundle(run_id: str) -> Path | None:
    """The bundle a run was submitted from: the submission record, else bundles/<site>/<run name>
    (the site from the run's state), else bundles/<run name> (bundles written before site folders)."""
    from .site import profile_for_globusiri_site
    rec = submission_record(run_id).get("bundle")
    candidates = [Path(rec)] if rec else []
    profile = profile_for_globusiri_site(run_state(run_id).get("site"))
    if profile:
        candidates.append(bundle_dir(profile, run_name(run_id)))
    candidates.append(bundles_root() / run_name(run_id))
    return next((c for c in candidates if (c / "globusiri_job.yaml").is_file()), None)


# ---------------------------------------------------------------------------- the new command line

def set_key(item: str) -> str:
    """The key a --set item sets, by Ferret's current name (resources.duration and resources.walltime
    are the same key), so a new value replaces an old one written either way."""
    from .resources import current_name
    key = item.partition("=")[0].strip()
    if key.startswith("resources."):
        return "resources." + current_name(key[len("resources."):])
    return key


def with_sets(argv: list[str], sets: list[str], script: str) -> list[str]:
    """`argv` (ferret's arguments, without the program) as an `adopt submit` with `sets` added as the
    last options, before the script (everything after the script is the script's own arguments).
    Old --set values for the same keys are dropped; render/show become submit."""
    argv = list(argv)
    i = argv.index("adopt")
    if argv[i + 1] in ("render", "show", "submit"):
        argv[i + 1] = "submit"
    else:
        argv.insert(i + 1, "submit")
    start = i + 2
    end = next(k for k in range(start, len(argv)) if argv[k] == script)
    new_keys = {set_key(s) for s in sets}
    options, k = [], start
    while k < end:
        tok = argv[k]
        if tok == "--set" and k + 1 < end and set_key(argv[k + 1]) in new_keys:
            k += 2
            continue
        if tok.startswith("--set=") and set_key(tok[len("--set="):]) in new_keys:
            k += 1
            continue
        options.append(tok)
        k += 1
    for s in sets:
        options += ["--set", s]
    return argv[:start] + options + argv[end:]


def parse(argv: list[str]):
    """Ferret's own parser on a saved command line; ResubmitError instead of an argparse exit."""
    from .cli.parser import build_parser       # a saved command line is the CLI's syntax: only its parser
    try:
        with open(os.devnull, "w") as quiet, contextlib.redirect_stderr(quiet):
            return build_parser().parse_args(argv)
    except SystemExit:
        raise ResubmitError(f"the saved command no longer parses: ferret {' '.join(argv)}") from None


@contextlib.contextmanager
def working_dir(path: str | None):
    """Run in the directory the bundle was rendered from (its paths may be relative to it)."""
    old = os.getcwd()
    if path and Path(path).is_dir():
        os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


# ---------------------------------------------------------------------------- plan and run

def prepare(run_id: str, sets: list[str], force: bool = False) -> Plan:
    state = run_state(run_id)
    if not state:
        raise ResubmitError(f"no GlobusIRI run {run_id} on this machine (`ferret runs` lists them)")
    if state.get("plugin_status") == "running" and state.get("status") not in RUN_DONE and not force:
        raise ResubmitError(f"{run_id} is already running on the facility: its settings can no longer change. "
                            "--force cancels it and starts it again from the beginning")
    bundle = find_bundle(run_id)
    if not bundle:
        raise ResubmitError(f"cannot find the bundle of {run_id} (looked in its {run_name(run_id)!r} "
                            f"submission record and {bundles_root()}); render it again with `ferret adopt submit`")
    summary = {}
    with contextlib.suppress(OSError, ValueError):
        summary = json.loads((bundle / "workflow_summary.json").read_text())
    rendered = summary.get("rendered_by") or {}
    plan = Plan(run_id, state, bundle, cwd=rendered.get("cwd"))
    if rendered.get("argv") and "adopt" in rendered["argv"]:
        old = parse(rendered["argv"][1:])
        plan.argv = with_sets(rendered["argv"][1:], sets, old.script)
    else:
        plan.notes.append("the bundle has no saved `ferret adopt` command: submitting it as it is with "
                          "GlobusIRI --set overrides (Ferret's queue checks do not run)")
    return plan


def resubmit(run_id: str, sets: list[str], force: bool = False, yes: bool = False, log=print,
             max_attempts: int | None = None) -> dict:
    """Render again (or reuse the bundle), cancel the old run if it is still going, submit the new one.
    Returns submit()'s result plus {"replaces": run_id, "cancelled": ...}."""
    from .submit import cancel, submit
    plan = prepare(run_id, sets, force)
    for n in plan.notes:
        log(f"[ferret] {n}")
    bundle, extra_sets = plan.bundle, list(sets)
    if plan.argv:
        args = parse(plan.argv)
        args.yes = args.yes or yes
        with working_dir(plan.cwd):
            from . import adopt
            from .adopt.from_args import plan_from_args
            from .site import default_site_name, load as load_site
            site = load_site(args.site or default_site_name(), path=args.site_file,
                             globusiri_sites=args.globusiri_sites, use_globusiri=not args.no_globusiri_sites)
            jobs, _ = plan_from_args(args, site)
            job = next((j for j in jobs if j.run_name == run_name(run_id)), jobs[0] if len(jobs) == 1 else None)
            if job is None:
                raise ResubmitError(f"the saved command renders {len(jobs)} jobs, none named {run_name(run_id)}")
            for w in job.request.warnings:
                log(f"[ferret] WARNING: {w}")
            if job.request.warnings and not args.yes:
                raise ResubmitError("warnings above: nothing was cancelled; fix the settings, or add --yes")
            invocation = {"argv": ["ferret", *plan.argv], "cwd": plan.cwd or os.getcwd()}
            bundle = adopt.write(job, plan.bundle.parent / job.run_name, invocation)
        extra_sets = []                                   # already in the bundle
        log(f"[ferret] rendered again: ferret {' '.join(plan.argv)}")
    cancelled = None
    if plan.state.get("status") not in RUN_DONE:
        cancelled = cancel(run_id)
        log(f"[ferret] cancelled {run_id}: {cancelled.get('status')} / {cancelled.get('plugin_status')}")
    res = submit(bundle, sets=extra_sets or None, max_attempts=max_attempts)
    res.update(replaces=run_id, cancelled=cancelled)
    return res
