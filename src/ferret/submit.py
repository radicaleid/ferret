"""Submitting bundles and following runs, through the chosen backend (ferret.backends).

    submit(bundle)        checks the bundle (job format, --record wrapper), then backend.submit
    status(run_id)        one backend monitor pass for a run, plus Ferret's own work at the end of a
                          run (results.tgz unpacked into $FERRET_RESULTS_DIR/<run_id>/files)
    status_many(run_ids)  the same for several runs in one backend pass
    cancel(run_id)        backend.cancel

The backend is GlobusIRI unless --backend / $FERRET_BACKEND / the site's `backend:` says otherwise
(ferret.backends.get). GlobusIRI's token handling lives in ferret.backends.globusiri; the names
below are kept for the `ferret auth` commands and older callers.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from . import backends
from .backends import base
from .backends.base import BackendError
from .backends.globusiri import job_site_kinds as _job_site_kinds
# GlobusIRI-only helpers the `ferret auth` commands use (they are not part of the backend interface)
from .backends.globusiri import client as _globusiri, ensure_tokens  # noqa: F401
from .timeutil import utc_stamp


class StaleJobError(BackendError):
    """The bundle's job script was written by an older Ferret (see jobscript.JOB_FORMAT)."""


def _profile_for(globusiri_site: str | None) -> str | None:
    """The Ferret site profile whose GlobusIRI site is `globusiri_site` (site.profile_for_globusiri_site)."""
    from .site import profile_for_globusiri_site
    return profile_for_globusiri_site(globusiri_site)


def rerender_hint(bundle: Path) -> str:
    """The command that writes this bundle again with the Ferret installed here."""
    summary = _read_json(bundle / "workflow_summary.json")
    rendered = summary.get("rendered_by") or {}
    if rendered.get("argv"):                       # saved by `ferret adopt render|submit` since format 3
        import shlex
        cmd = f"cd {shlex.quote(rendered.get('cwd') or '.')} && ferret {shlex.join(rendered['argv'][1:])}"
        return cmd + (f"   then: ferret submit {bundle}" if " render " in f" {cmd} " else "")
    captured = _read_json(bundle / "captured.json")
    source = captured.get("source") or summary.get("source")
    if not source:
        return "render the job again with `ferret adopt render ...`"
    profile = _profile_for(summary.get("site"))
    return (f"ferret {'--site ' + profile + ' ' if profile else ''}adopt submit {source}   "
            "(with the --map/--upload/--preset/--set options you used the first time)")


def _read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def check_job_format(command: str, where: Path, bundle: Path | None) -> None:
    """Raise StaleJobError when a Ferret-written command is older than this Ferret's job format.
    Commands Ferret did not write (any other GlobusIRI job) are not checked."""
    from .jobscript import JOB_FORMAT, is_ferret_command, job_format
    if not is_ferret_command(command):
        return
    found = job_format(command)
    if found is not None and found >= JOB_FORMAT:
        return
    hint = rerender_hint(bundle) if bundle else "render the job again with `ferret adopt render ...`"
    raise StaleJobError(
        f"{where} was written by an older Ferret (job format {found if found is not None else 'unmarked'}; "
        f"this Ferret writes format {JOB_FORMAT}), so the facility would run the old job script "
        f"(e.g. look for its files in $PWD, log lines without timestamps). Write it again:\n    {hint}\n"
        "or add --allow-stale to submit it as it is.")


def _job_file(target: str | Path, record: bool = False, allow_stale: bool = False,
              out_dir: Path | None = None) -> tuple[Path, str]:
    """(job file, run name) for a bundle directory or a GlobusIRI job file.

    With `record`, a copy of the job with the job record around its command is written (only jobs on
    shell_job_template.sh): into out_dir when given (a dry run's scratch folder), else next to the job.
    A job Ferret wrote with an older job format is refused unless `allow_stale`."""
    import yaml
    target = Path(target).expanduser().resolve()
    if target.is_dir():
        job = target / "globusiri_job.yaml"
        summary = target / "workflow_summary.json"
        name = json.loads(summary.read_text()).get("run_name") if summary.exists() else None
    elif target.is_file():
        job, name = target, None
    else:
        raise BackendError(f"{target}: no such bundle or job file")
    if not job.is_file():
        raise BackendError(f"{target}: no globusiri_job.yaml")
    spec = yaml.safe_load(job.read_text()) or {}
    name = name or spec.get("name") or job.stem
    cmd = (spec.get("template_vars") or {}).get("command")
    if not allow_stale:
        check_job_format(cmd or "", job, target if target.is_dir() else None)
    if not record:
        return job, name
    from . import record as R
    from .jobscript import finish_lines, header_lines, job_start_lines
    from .site import load_site
    if not cmd or Path(str(spec.get("template_file", ""))).name != "shell_job_template.sh":
        raise BackendError("--record needs a job on GlobusIRI's shell_job_template.sh (template_vars.command); "
                           "for your own scripts use `ferret adopt submit --record`")
    if R.SCRIPT in cmd:
        return job, name                              # already recorded
    if out_dir is not None:
        out = Path(out_dir)
    else:
        out = job.parent if target.is_dir() else job.parent / f"{job.stem}.recorded"
    out.mkdir(parents=True, exist_ok=True)
    profile = _profile_for(spec.get("site"))
    (out / R.SCRIPT).write_text(R.collectors(load_site(profile) if profile else {"scheduler": "pbs"}, name))
    spec["template_vars"]["command"] = "\n".join(
        [*header_lines(), *job_start_lines([R.SCRIPT]), *R.before_lines(), "set +e", cmd.rstrip("\n"), "rc=$?",
         *finish_lines(record=True), "exit $rc"]) + "\n"
    spec.setdefault("inputs", {})[R.SCRIPT] = str(out / R.SCRIPT)
    files = spec.setdefault("staging", {}).setdefault("https_stageout", {}).setdefault("files", [])
    if R.ARCHIVE not in files:
        files.append(R.ARCHIVE)
    recorded = out / "globusiri_job.recorded.yaml"
    recorded.write_text(yaml.safe_dump(spec, sort_keys=False, width=200))
    return recorded, name


SUBMISSION_RECORD = "ferret_submission.json"     # in the backend's run directory: what was submitted


def submit(bundle: str | Path, run_id: str | None = None, validate: bool = True,
           dry_run: bool = False, record: bool = False, allow_stale: bool = False,
           sets: list[str] | None = None, keep_retrying: bool = False,
           max_attempts: int | None = None) -> dict:
    """Submit a bundle (a directory with globusiri_job.yaml, optionally workflow_summary.json for
    the run name) or a job file through the chosen backend. Non-blocking: follow with status() /
    monitor.watch_many(). `sets`: overrides ("resources.queue=regular") applied at submission.
    A submit the facility refuses for good (no allocation, wrong queue...) is stopped at once
    (ferret.stopping), unless `keep_retrying`. `max_attempts`: failed passes in a row before the
    backend gives up (1 = no retries); default $FERRET_MAX_ATTEMPTS, the site's max_attempts:,
    else the backend's own (GlobusIRI: 5).
    Raises StaleJobError for a bundle written by an older Ferret, unless allow_stale.
    dry_run: check_submission() in a temporary folder (removed afterwards); nothing is submitted."""
    if dry_run:
        import tempfile
        with tempfile.TemporaryDirectory(prefix="ferret-dry-run-") as scratch:
            return check_submission(bundle, Path(scratch), run_id=run_id, record=record,
                                    allow_stale=allow_stale, sets=sets, max_attempts=max_attempts)
    job_path, name = _job_file(bundle, record, allow_stale)
    # the backend keys the remote run dir and its local run state on run_id, so each submission
    # gets its own id unless one is given
    backend = backends.get()
    run_id = run_id or _new_run_id(backend, name)
    attempts = max_attempts_for(job_path, max_attempts)
    from .resources import translate_sets
    sets = translate_sets(sets)                  # --set resources.<Ferret name> -> GlobusIRI's key
    out = backend.submit(str(job_path), run_id, validate=validate, sets=sets, max_attempts=attempts)
    run_id = out.get("run_id", run_id)
    _write_submission_record(backend, run_id, bundle, str(job_path), sets)
    from . import stopping
    if keep_retrying:
        stopping.keep_retrying(backend.run_dir(run_id), "--keep-retrying at submit")
    elif out.get("status") == "active":              # the first attempt may already have been refused
        first = backend.peek([run_id]).get(run_id)
        if first:
            first = stopping.check(first, backend)
            if first.get("stopped"):
                out.update(status=first["status"], plugin_status=first.get("plugin_status"),
                           stopped=first["stopped"])
    return out


def check_submission(bundle: str | Path, scratch: Path, *, run_id: str | None = None, record: bool = False,
                     allow_stale: bool = False, sets: list[str] | None = None,
                     max_attempts: int | None = None) -> dict:
    """What submit() would send, without submitting: a dry run.

    Inputs: as submit(); `scratch` is a folder for files the check must render (the --record job
    file); the caller removes it. Returns the backend's dry-run answer (rendered job script, job
    spec, token and path checks) plus run_id, job_file, bundle, inputs, stageout, max_attempts and requested (the job file's resources).
    Side effects: none outside `scratch`; nothing is contacted that would change state.
    Raises NotSupported when the backend cannot check a submission, StaleJobError as submit()."""
    import yaml
    job_path, name = _job_file(bundle, record, allow_stale, out_dir=scratch if record else None)
    backend = backends.get()
    if not backend.has(base.DRY_RUN):
        raise base.NotSupported(f"the {backend.name} backend cannot check a submission without submitting")
    from .resources import translate_sets
    sets = translate_sets(sets)
    run_id = run_id or _new_run_id(backend, name)
    out = backend.submit(str(job_path), run_id, sets=sets, dry_run=True)
    spec = yaml.safe_load(job_path.read_text()) or {}
    stageout = ((spec.get("staging") or {}).get("https_stageout") or {}).get("files") or []
    out.update(run_id=run_id, job_file=str(job_path), bundle=str(Path(bundle).expanduser().resolve()),
               inputs=sorted((spec.get("inputs") or {}).keys()), stageout=list(stageout),
               command=(spec.get("template_vars") or {}).get("command"),
               max_attempts=max_attempts_for(job_path, max_attempts), sets=list(sets or []),
               requested=dict(spec.get("resources") or {}))
    return out


def max_attempts_for(job_path: Path, explicit: int | None = None) -> int | None:
    """How many failed passes end a run: --max-attempts / --no-retry, else $FERRET_MAX_ATTEMPTS, else
    the job's site profile's `max_attempts:`, else None (the backend's default)."""
    if explicit is not None:
        return max(1, int(explicit))
    from .env import get as setting
    env = setting("MAX_ATTEMPTS")
    if env:
        return max(1, int(env))
    site_name = _job_site_kinds(job_path)[0]
    profile = _profile_for(site_name)
    if profile:
        from .site import load_site
        value = load_site(profile).get("max_attempts")
        if value is not None:
            return max(1, int(value))
    return None


def _new_run_id(backend, name: str) -> str:
    """<run name>-<UTC stamp>, with -2, -3 ... when that run already exists here (the same script
    submitted to two sites in the same second)."""
    base = f"{name}-{datetime.now(timezone.utc):%Y%m%d-%H%M%S}"
    run_id, n = base, 1
    while backend.run_dir(run_id) is not None or backend.run_state(run_id):
        n += 1
        run_id = f"{base}-{n}"
    return run_id


def _write_submission_record(backend, run_id: str, bundle, job: str, sets: list[str] | None) -> None:
    """Remember which bundle and backend a run came from (for `ferret resubmit`). Best effort."""
    rd = backend.run_dir(run_id)
    target = Path(bundle).expanduser().resolve()
    record = {"run_id": run_id, "backend": backend.name,
              "bundle": str(target if target.is_dir() else target.parent),
              "job_file": job, "sets": list(sets or []),
              "submitted_at": utc_stamp()}
    try:                                     # the site as it is now, for run.json (ferret.runinfo)
        import yaml
        from .runinfo import site_snapshot
        record["site_profile"] = site_snapshot(yaml.safe_load(Path(job).read_text()) or {})
    except Exception:                        # noqa: BLE001  (best effort: never fails a submit)
        record["site_profile"] = None
    # the outputs this run was rendered with: the bundle folder is reused by the next render of the
    # same job on the same site, so run.json must not read them from there later
    from .runinfo import bundle_outputs
    record["outputs"] = bundle_outputs(record["bundle"])
    try:
        if rd and Path(rd).is_dir():
            Path(rd, SUBMISSION_RECORD).write_text(json.dumps(record, indent=2) + "\n")
    except OSError:
        pass


def cancel(run_id: str) -> dict:
    """Cancel a run's job (queued or running) and transfers. Returns {run_id, status, plugin_status, message}."""
    return backends.for_run(run_id).cancel(run_id)


def fetch(run_id: str, *, wait_s: float | None = None, log=print) -> dict:
    """Download a run's logs and archives after it ended without them (a cancel), then Ferret's
    usual end of a run (finish: results unpacked, run.json). wait_s: how long to let the job stop
    on the facility first (default: defaults.yaml cancel.wait_s)."""
    from .site import defaults
    cfg = defaults().get("cancel") or {}
    wait = float(cfg.get("wait_s", 300) if wait_s is None else wait_s)
    return finish(backends.for_run(run_id).fetch(run_id, wait_s=wait, poll_s=float(cfg.get("poll_s", 15)), log=log))


def finish(view: dict) -> dict:
    """Ferret's own work on a backend's view of a run: when the run is over, unpack results.tgz into
    $FERRET_RESULTS_DIR/<run_id>/files (as `ingest` did before 0.3.0) and write run.json beside it
    (ferret.runinfo: site, request, scheduler accounting, results, job record in one file)."""
    from . import results as RS
    from . import runinfo, stopping
    run_id = view["run_id"]
    try:                                     # a permanent refusal: stop the retries (ferret.stopping)
        view = stopping.check(view, backends.for_run(run_id))
    except BackendError as exc:
        view["stop_error"] = str(exc)
    tgz = RS.find_archive(view.get("local_run_dir"), view.get("files"))
    from .outputs import local
    if tgz and view.get("status") in ("finished", "failed", "cancelled") and "results" not in view \
            and local("local.unpack"):
        try:
            view["results"] = RS.unpack(run_id, tgz)
        except Exception as exc:             # a broken archive must not hide the run's status
            view["results_error"] = f"{type(exc).__name__}: {exc}"
    if view.get("results"):                  # the script's own exit codes (--payload-exit), when recorded
        from .payload_exit import from_results
        payload = from_results(RS.files_dir(run_id))
        if payload:
            view["payload"] = payload
    if view.get("status") in ("finished", "failed", "cancelled") and local("local.job_logs"):
        try:                                 # the scheduler's stdout and stderr beside the results
            view["job_logs"] = RS.copy_job_logs(run_id, view.get("local_run_dir")) or None
        except OSError as exc:
            view["job_logs_error"] = f"{type(exc).__name__}: {exc}"
    try:                                     # one file per run for other programs (ferret.runinfo)
        written = runinfo.write(view) if local("local.run_json") else None
        if written:
            view["run_info"] = str(written)
    except Exception as exc:                 # noqa: BLE001  (a summary must not hide the run's status)
        view["run_info_error"] = f"{type(exc).__name__}: {exc}"
    return view


def status_many(run_ids: list[str]) -> dict[str, dict]:
    """One backend monitor pass over several runs: {run_id: view}."""
    by_backend: dict[str, list[str]] = {}
    for r in run_ids:
        by_backend.setdefault(backends.for_run(r).name, []).append(r)
    out = {}
    for name, ids in by_backend.items():
        out.update({r: finish(v) for r, v in backends.get(name).monitor(ids).items()})
    return {r: out[r] for r in run_ids if r in out}


def retry(run_id: str) -> dict:
    """The person forces it: reopen a failed or stopped run and never stop its retries again."""
    from . import stopping
    backend = backends.for_run(run_id)
    stopping.keep_retrying(backend.run_dir(run_id), "ferret retry")
    return finish(backend.retry(run_id))


def status(run_id: str) -> dict:
    """One backend monitor pass for one run."""
    return status_many([run_id])[run_id]
