"""One file per run for programs that read Ferret's runs (HPC_benchmark): run.json.

When a run ends, `ferret status` / `ferret watch` writes it next to the job's files:

    $FERRET_RESULTS_DIR/<run_id>/
        run.json     this summary (schema ferret.run/v1)
        files/       the files the job wrote (results.tgz unpacked)

It gathers what is spread over this machine, so a reader opens one file per run:

    section     comes from                                   present
    site        ferret_submission.json: the site profile     runs submitted by Ferret >= job format 11
                as it was at submit time (scheduler, node,
                the requested queue's limits)
    request     job.yaml (GlobusIRI's copy of the job file)  always
    scheduler   iri_job_report.json: the facility's          when the IRI reported the job
                accounting, under neutral names
                (schedulers.ACCOUNTING_FIELDS) + verbatim
    globusiri   state.json: steps, times, remote paths       always
    results     files/results_manifest.txt                   when results.tgz came back
    job_record  jobrecord.tgz (record.build): measured       a job with any record.* output on
                timeline, hardware, storage, container
    payload     the script's own exit code per task          --payload-exit log / --payload-exit-file
                (ferret.payload_exit): job_record.payload,
                else ferret_payload_exit.<task> files in files/
    outputs     ferret_submission.json: what the job was     adopted jobs
                rendered to write (the bundle's, at submit time)

The first five files are in GlobusIRI's run directory (<GLOBUSIRI_WORK_DIR>/runs/<run_id>/).
run.json is written again whenever one of them is newer than it.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import yaml

SCHEMA = "ferret.run/v1"
FILE_NAME = "run.json"
SUBMISSION_FILE = "ferret_submission.json"      # written by submit.py at submit time
JOB_FILE = "job.yaml"                           # GlobusIRI's copy of the job file
STATE_FILE = "state.json"                       # GlobusIRI's run state
REPORT_FILE = "iri_job_report.json"             # the IRI job report, saved by the GlobusIRI backend
FINAL_STATUSES = ("finished", "failed", "cancelled")


# ======================================================================== at submit time

def site_snapshot(job: dict) -> dict | None:
    """The site profile facts a run depends on, as they are now (saved with the submission, so the
    run's record does not change when the profile is edited later). None for a site Ferret has no
    profile for."""
    from .site import load_site
    from .site import profile_for_globusiri_site
    profile = profile_for_globusiri_site(job.get("site"))
    if not profile:
        return None
    site = load_site(profile)
    queue = (job.get("resources") or {}).get("queue") or site.get("default_queue")
    return {"profile": profile, "globusiri_site": job.get("site"), "facility": site.get("facility"),
            "scheduler": site.get("scheduler"), "node": site.get("node"),
            "queue": {"name": queue, **((site.get("queues") or {}).get(queue) or {})}}


# ======================================================================== when the run has ended

def path(run_id: str) -> Path:
    from .results import results_root
    return results_root() / run_id / FILE_NAME


def write(view: dict) -> Path | None:
    """Write run.json for a run that has ended; again when a source changed since. Returns its path,
    or None while the run is still going (or the backend keeps no run directory here)."""
    run_dir = Path(view["local_run_dir"]) if view.get("local_run_dir") else None
    if view.get("status") not in FINAL_STATUSES or not run_dir or not run_dir.is_dir():
        return None
    from . import record
    from .results import files_dir
    target = path(view["run_id"])
    sources = [run_dir / n for n in (SUBMISSION_FILE, JOB_FILE, STATE_FILE, REPORT_FILE, record.ARCHIVE)]
    sources.append(files_dir(view["run_id"]) / "results_manifest.txt")
    newest = max((p.stat().st_mtime for p in sources if p.exists()), default=0)
    if target.exists() and target.stat().st_mtime >= newest:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")                # readers never see half a file
    tmp.write_text(json.dumps(build(view, run_dir), indent=2, default=str) + "\n")
    tmp.replace(target)
    return target


def build(view: dict, run_dir: Path) -> dict:
    """The run.json content (see the module docstring for the sections)."""
    from . import record
    from . import results as RS
    from .resources import to_ferret
    submission = _read_json(run_dir / SUBMISSION_FILE)
    job = _read_yaml(run_dir / JOB_FILE)
    state = _read_json(run_dir / STATE_FILE)
    report = _read_json(run_dir / REPORT_FILE)
    site = submission.get("site_profile") or site_snapshot(job)
    files = RS.files_dir(view["run_id"])
    archive = run_dir / record.ARCHIVE
    job_record = record.from_archive(archive, run_dir) if archive.exists() else None
    scheduler = (site or {}).get("scheduler") or (job_record or {}).get("scheduler")
    return {
        "schema": SCHEMA,
        "written_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "run_id": view["run_id"],
        "backend": submission.get("backend"),
        "status": view.get("status"),
        "job_state": view.get("plugin_status"),
        "site": site,
        "request": {"name": job.get("name"), "globusiri_site": job.get("site"),
                    "resources": to_ferret(job.get("resources")),
                    "globusiri_resources": job.get("resources"), "inputs": sorted(job.get("inputs") or {}),
                    "stageout": ((job.get("staging") or {}).get("https_stageout") or {}).get("files"),
                    "sets": submission.get("sets")},
        "scheduler": scheduler_view(report, scheduler, _submitted_job_id(state)),
        "globusiri": globusiri_view(state),
        "results": RS.summary(files) if files.is_dir() else None,
        "job_record": job_record,
        # the script's own exit code per task (--payload-exit / --payload-exit-file; None when unset):
        # from the job record, else from the ferret_payload_exit.<task> files in the results
        "payload": (job_record or {}).get("payload") or payload_from_results(files),
        # saved at submit time; read from the bundle only for runs submitted before that was done
        "outputs": submission["outputs"] if "outputs" in submission else bundle_outputs(submission.get("bundle")),
        "paths": {"globusiri_run_dir": str(run_dir), "bundle": submission.get("bundle"),
                  "results_files": str(files) if files.is_dir() else None,
                  "job_logs": str(RS.job_logs_dir(view["run_id"])) if RS.job_logs_dir(view["run_id"]).is_dir() else None,
                  "remote_run_dir": state.get("remote_work_dir")},
    }


def refresh(run_dir: str | Path) -> Path | None:
    """Write run.json again for a GlobusIRI run directory (e.g. after `ferret record`), whatever its
    age; None while the run is still going."""
    run_dir = Path(run_dir)
    state = _read_json(run_dir / STATE_FILE)
    target = path(run_dir.name)
    if target.exists():
        target.unlink()
    return write({"run_id": run_dir.name, "status": state.get("status"),
                  "plugin_status": ((state.get("steps") or {}).get("monitor") or {}).get("status"),
                  "local_run_dir": str(run_dir)})


def payload_from_results(files: Path) -> dict | None:
    """The payload block from the unpacked results (runs without a job record); see ferret.payload_exit."""
    from .payload_exit import from_results
    return from_results(files) if files.is_dir() else None


def bundle_outputs(bundle: str | None) -> dict | None:
    """The outputs a bundle was rendered with (its workflow_summary.json), as it is now."""
    return _read_json(Path(bundle) / "workflow_summary.json").get("outputs") if bundle else None


def scheduler_view(report: dict, scheduler: str | None, job_id: str | None = None) -> dict | None:
    """The IRI job report under Ferret's neutral names, plus the report itself (`iri`). The facility
    decides what the report holds; a name it does not provide is left out."""
    if not report:
        return None
    from .schedulers import ACCOUNTING_FIELDS, SCHEDULERS
    status = report.get("status") or {}
    meta = status.get("meta_data") or {}
    where = (SCHEDULERS.get(scheduler or "") or {}).get("accounting") or {}
    out = {"scheduler": scheduler, "job_id": report.get("id") or job_id}
    for name in ACCOUNTING_FIELDS:
        value = next((v for v in (_dotted(meta, key) for key in where.get(name, [])) if v not in (None, "")), None)
        if value is not None:
            out[name] = value
    if not meta:                          # ALCF Crux, 2026-11-28: the report is state + exit code only
        out["note"] = ("the facility's IRI job report has no accounting (meta_data is empty); "
                       "the job record (--output record.scheduler=on) is the source for this site")
    out["iri"] = {"state": status.get("state"), "exit_code": status.get("exit_code"),
                  "message": status.get("message"), "time": status.get("time"), "meta_data": meta,
                  "saved_at": report.get("_ferret_saved_at")}
    return out


def _submitted_job_id(state: dict) -> str | None:
    """The scheduler's job id as GlobusIRI recorded it at submit time."""
    steps = state.get("steps") or {}
    return ((steps.get("submit") or {}).get("job_id") or ((steps.get("upload") or {}).get("submission") or {}).get("job_id")
            or state.get("job_id"))


def globusiri_view(state: dict) -> dict | None:
    """GlobusIRI's run state: times, the step each part reached, where the run lives on the facility."""
    if not state:
        return None
    steps = state.get("steps") or {}
    upload = (steps.get("upload") or {}).get("submission") or {}
    return {"status": state.get("status"), "message": state.get("message"),
            "created_at": state.get("created_at"), "finished_at": state.get("finished_at"),
            "steps": {name: {k: v for k, v in step.items() if k in ("status", "updated_at", "reason", "error")}
                      for name, step in steps.items() if isinstance(step, dict)},
            "remote_log_dir": upload.get("remote_log_dir"),
            "max_attempts": (state.get("options") or {}).get("max_attempts")}


# ======================================================================== helpers

def _dotted(data: dict, key: str):
    """data["a"]["b"] for "a.b"; None when any part is missing."""
    for part in key.split("."):
        if not isinstance(data, dict) or part not in data:
            return None
        data = data[part]
    return data


def _read_json(p: Path) -> dict:
    try:
        value = json.loads(p.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _read_yaml(p: Path) -> dict:
    try:
        value = yaml.safe_load(p.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, yaml.YAMLError):
        return {}
