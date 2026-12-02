"""Stop the backend retrying a step that cannot succeed (no allocation, wrong queue, too many CPUs...).

GlobusIRI ends a run at once only for its own fatal errors (configuration, validation, failed job);
everything else, including a scheduler that rejects the job with HTTP 400, is retried up to
max_attempts times, one monitor pass apart. Ferret knows which rejections are permanent: the error
hints marked `final: true` (configs/errors/error_hints.yaml, a site's `error_hints:`). When a run is being retried
with one of those, Ferret stops it through the backend's cancel and records why; retrying again is
then the person's decision:

    ferret retry RUN       reopen the same run and let the backend retry it (its usual limit applies)
    ferret resubmit RUN    a new run, usually with new settings (--set ...)
    --keep-retrying        at submit: never stop this run for a permanent error

Only steps before the job exists are stopped (FERRET_STOP_STEPS, default "submit"): Ferret never
cancels a queued or running job because of an error message. FERRET_STOP_PERMANENT_ERRORS=0 turns
this off.
"""
from __future__ import annotations

import json
from pathlib import Path

from .env import flag, get as setting
from .runstates import RUN_RETRYING, error_text
from .timeutil import utc_stamp

STOPPED = "ferret_stopped.json"            # in the run's directory: Ferret stopped it, and why
KEEP_RETRYING = "ferret_keep_retrying.json"  # in the run's directory: the person wants the retries


def enabled() -> bool:
    return setting("STOP_PERMANENT_ERRORS") is None or flag("STOP_PERMANENT_ERRORS")


def stop_steps() -> set[str]:
    return {s.strip() for s in (setting("STOP_STEPS", "submit") or "").split(",") if s.strip()}


def _read(path: Path | None) -> dict | None:
    try:
        return json.loads(path.read_text()) if path and path.exists() else None
    except (OSError, ValueError):
        return None


def _write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n")


def _now() -> str:
    return utc_stamp()


def permanent(view: dict) -> dict | None:
    """{step, error, hint} when the run is retrying a stoppable step with an error known to be final."""
    from .hints import context_for, hint_for
    retry = view.get("retrying") or {}
    step = retry.get("step")
    if not step or step not in stop_steps() or view.get("status") in RUN_RETRYING:
        return None
    if view.get("plugin_status") in ("running", "finished"):      # a job exists: never stopped here
        return None
    err = error_text(view)
    found = hint_for(err, context_for(view)) if err else None
    if not found or not found[1]:
        return None
    return {"step": step, "attempt": retry.get("attempt"), "error": err, "hint": found[0]}


def check(view: dict, backend) -> dict:
    """Stop the run if it is retrying a permanent error (unless the person asked for the retries);
    either way, put Ferret's record of a stop into the view (view["stopped"])."""
    run_dir = backend.run_dir(view["run_id"])
    marker = Path(run_dir, STOPPED) if run_dir else None
    if (rec := _read(marker)) is not None:
        view["stopped"] = rec
        return view
    found = permanent(view) if enabled() else None
    if not found or (run_dir and Path(run_dir, KEEP_RETRYING).exists()):
        return view
    from .backends.base import CANCEL
    if not backend.has(CANCEL):
        view["stop_needed"] = found                     # cannot stop it: say so in the status line
        return view
    res = backend.cancel(view["run_id"])
    rec = {**found, "stopped_at": _now(), "by": "ferret (permanent error)",
           "backend_status": res.get("status"),
           "retry": f"ferret retry {view['run_id']}  (or: ferret resubmit {view['run_id']} --set ...)"}
    if marker:
        _write(marker, rec)
    view.update(status=res.get("status") or view.get("status"),
                plugin_status=res.get("plugin_status") or view.get("plugin_status"), stopped=rec)
    return view


def keep_retrying(run_dir: Path | None, why: str) -> None:
    """The person wants the backend's retries for this run: never stop it, forget an earlier stop."""
    if not run_dir or not Path(run_dir).is_dir():
        return
    _write(Path(run_dir, KEEP_RETRYING), {"at": _now(), "why": why})
    Path(run_dir, STOPPED).unlink(missing_ok=True)
