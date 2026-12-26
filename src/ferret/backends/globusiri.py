"""The GlobusIRI backend: jobs go through the IRI API, files over Globus HTTPS (or Transfer).

    submit   GlobusIRI.submit(job, run_id, set=...)    non-blocking: upload, IRI submit, first pass
    monitor  GlobusIRI.monitor(run_ids)                one pass over several runs in one call
    watch    every active run: GlobusIRI.daemon        (its loop; Ferret's work runs between passes)
             chosen runs:      GlobusIRI.monitor       one call per pass for all of them (the daemon
                                                       cannot be limited to chosen runs)
    cancel   GlobusIRI.cancel(run_id)                  IRI job (queued or running) + transfers
    runs     <WORK_DIR>/runs/<run_id>/state.json       GlobusIRI's own run state on this machine

Tokens are renewed before every submit, cancel and monitor pass, and between daemon passes (the
daemon does not refresh them itself): the IRI and HTTPS access tokens of the job's site (and the e2e
token when the job stages with Globus Transfer) are refreshed from their refresh tokens when they
expire within FERRET_TOKEN_MIN_LIFETIME (default 2h), through GlobusIRI.refresh (never prompts),
with `globusiri <kind> refresh <site>` as fallback. Only an expired refresh token needs a person:
`globusiri iri login <site>` / `globusiri https login <site>`.

GlobusIRI cannot change a job after submission and does not expose the IRI API's "Update Job"
call, so `ferret resubmit` cancels the job and submits it again.
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from ..env import get as setting   # FERRET_<NAME>
from ..runstates import RUN_DONE
from ..timeutil import parse_duration
from . import base
from .base import Backend, BackendError, RunInfo

# GlobusIRI keeps token and run state in files: callers that follow several runs in threads take turns
LOCK = threading.Lock()
# the line GlobusIRI's daemon echoes after each pass that had runs: "[<time>] pass <N>: ..."
DAEMON_PASS_LINE = re.compile(r"\bpass \d+:")
DAEMON_BUSY = "another globusiri daemon"          # its error when one already runs for this WORK_DIR


def client():
    """A GlobusIRI API object (BackendUnavailable when the package is missing)."""
    try:
        from globusiri import GlobusIRI
    except ImportError as exc:
        raise base.BackendUnavailable("globusiri not installed: pip install globusiri, then `globusiri init`, "
                                      "`globusiri iri login` and `globusiri https login <GlobusIRI site>`") from exc
    return GlobusIRI()


# ============================================================================ tokens

def default_site() -> str:
    """The GlobusIRI site when a job file names none: $FERRET_GLOBUSIRI_SITE, else the default site
    profile's globusiri_site (configs/defaults)."""
    from ..site import default_globusiri_site
    return default_globusiri_site()


def job_site_kinds(job_yaml: str | Path | None) -> tuple[str, list[str]]:
    """Site and token kinds a GlobusIRI job file needs (iri + https; e2e when Transfer staging is on)."""
    import yaml
    try:
        job = yaml.safe_load(Path(job_yaml).read_text()) if job_yaml else {}
    except (OSError, yaml.YAMLError):
        job = {}
    job = job if isinstance(job, dict) else {}
    kinds = ["iri", "https"]
    e2e = (job.get("staging") or {}).get("e2e") or job.get("e2e") or {}
    if isinstance(e2e, dict) and e2e.get("enabled"):
        kinds.append("e2e")
    return str(job.get("site") or default_site()), kinds


def _expiry(g, kind: str, site: str) -> float | None:
    try:
        for tr in g.token_status(kind, None if kind == "e2e" else site, raise_errors=False):
            if getattr(tr, "error", None) is None and getattr(tr.result, "expires_at", None):
                return float(tr.result.expires_at)
    except Exception:
        pass
    return None


def _seconds(life: str) -> float:
    """A token lifetime ('90m', '2h', '1d'; a plain number is seconds); refuses what it cannot read."""
    seconds = parse_duration(life, bare="s")
    if seconds is None:
        raise ValueError(f"token lifetime {life!r} not understood (FERRET_TOKEN_MIN_LIFETIME): use e.g. 90m, 2h, 1d")
    return seconds


def _cli_refresh(kind: str, site: str) -> str | None:
    """Fallback: `globusiri <kind> refresh <site>` (the command GlobusIRI's own messages give)."""
    import shutil
    import subprocess
    import sys
    exe = shutil.which("globusiri") or str(Path(sys.executable).with_name("globusiri"))
    cmd = [exe, kind, "refresh"] + ([] if kind == "e2e" else [site])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{' '.join(cmd)}: {exc}"
    return None if r.returncode == 0 else f"{' '.join(cmd)}: rc={r.returncode} {(r.stderr or r.stdout).strip()[-300:]}"


def ensure_tokens(g, site: str, kinds=("iri", "https"), min_lifetime: str | None = None) -> list[dict]:
    """Refresh the access tokens that expire within min_lifetime (never prompts), then verify the
    new expiry. API first (GlobusIRI.refresh), `globusiri <kind> refresh <site>` as fallback.
    Raises BackendError when a token is still not valid afterwards (a login is needed)."""
    life = min_lifetime or setting("TOKEN_MIN_LIFETIME", "2h")
    need = _seconds(life)
    done, problems = [], []
    for kind in kinds:
        tgt = None if kind == "e2e" else site
        before = _expiry(g, kind, site)
        if before and before - time.time() > need:
            done.append({"kind": kind, "target": site, "refreshed": False, "expires_at": before,
                         "message": f"valid for {(before - time.time()) / 3600:.1f} h"})
            continue
        err = None
        try:
            for r in g.refresh(kind, tgt, min_lifetime=life, raise_errors=False):
                if getattr(r, "error", None) is not None:
                    err = f"{type(r.error).__name__}: {r.error}"
        except Exception as exc:                       # API mismatch etc.: try the CLI
            err = f"{type(exc).__name__}: {exc}"
        after = _expiry(g, kind, site)
        if not after or after - time.time() <= 60:
            cli_err = _cli_refresh(kind, site)
            after = _expiry(g, kind, site)
            if cli_err:
                err = f"{err}; {cli_err}" if err else cli_err
        if after and after - time.time() > 60:
            done.append({"kind": kind, "target": site, "refreshed": True, "expires_at": after,
                         "message": f"refreshed; valid for {(after - time.time()) / 3600:.1f} h"})
        else:
            problems.append(f"{kind} {site}: still expired after refresh ({err or 'no error reported'})")
    if problems:
        raise BackendError("token refresh failed: " + "; ".join(problems)
                           + f". If the refresh token expired, log in once: globusiri iri login {site} && "
                             f"globusiri https login {site}")
    return done


# ============================================================================ runs on this machine

def _rejected_tokens(state: dict) -> list[dict]:
    """Token checks of GlobusIRI's validate step that the facility answered with 401."""
    validate = (state.get("steps") or {}).get("validate") or {}
    if validate.get("status") != "failed":
        return []
    return [f for f in validate.get("failures") or [] if isinstance(f, dict) and f.get("kind")
            and ("401" in str(f.get("detail", "")) or "rejected" in str(f.get("detail", "")).lower())]


def runs_dir() -> Path:
    """GlobusIRI's local run directories: <WORK_DIR>/runs (gpaths.work_dir, the one WORK_DIR lookup)."""
    from ..gpaths import work_dir
    return work_dir()[0] / "runs"


def local_run_dir(g, run_id: str) -> str | None:
    """<WORK_DIR>/runs/<run_id> as GlobusIRI reports it (paths_info), else from runs_dir()."""
    try:
        for what, path, _ in g.paths_info():
            if "run" in str(what).lower() and str(path).rstrip("/").endswith("runs"):
                return f"{path}/{run_id}"
    except Exception:
        pass
    root = runs_dir()
    return str(root / run_id) if root else None


def _read_state(run_id: str) -> dict:
    root = runs_dir()
    try:
        return json.loads((root / run_id / "state.json").read_text()) if root else {}
    except (OSError, ValueError):
        return {}


# ============================================================================ GlobusIRI's own messages

class _OneLine(__import__("logging").Handler):
    """GlobusIRI logs per-run failures with log.exception (a full traceback each pass when nothing
    configures logging). During Ferret's calls they become one line: "[globusiri] <message>: <error>"."""

    def __init__(self, log):
        super().__init__(level=__import__("logging").WARNING)
        self.log = log

    def emit(self, record) -> None:
        text = record.getMessage()
        if record.exc_info and record.exc_info[1] is not None:
            text += f": {type(record.exc_info[1]).__name__}: {record.exc_info[1]}"
        self.log(f"[globusiri] {text}")


class globusiri_logging:
    """`with globusiri_logging(log):` GlobusIRI's warnings and errors as one line each through `log`."""

    def __init__(self, log=print):
        import logging
        self.logger, self.handler = logging.getLogger("globusiri"), _OneLine(log)

    def __enter__(self):
        self.propagate = self.logger.propagate
        self.logger.addHandler(self.handler)
        self.logger.propagate = False                 # no default handler printing tracebacks
        return self

    def __exit__(self, *exc):
        self.logger.removeHandler(self.handler)
        self.logger.propagate = self.propagate


def stale_index_runs(g) -> list[str]:
    """Runs GlobusIRI's index still lists as going whose state.json is gone. Its monitor without ids
    (and so its daemon) works from the index alone and fails on each of them every pass."""
    root = runs_dir()
    try:
        rows = g.runs(summary=True)
    except Exception:
        return []
    stale = []
    for row in rows or []:
        get = row.get if isinstance(row, dict) else (lambda k, _r=row: getattr(_r, k, None))
        run_id, status = get("run_id"), get("status")
        if run_id and status not in RUN_DONE and root and not (root / str(run_id) / "state.json").exists():
            stale.append(str(run_id))
    return stale


def repair_index(g, log=print) -> list[str]:
    """Rebuild GlobusIRI's run index from the saved states (`globusiri runs --reindex`) when it lists
    runs without one; GlobusIRI's rebuild drops those rows and leaves their directories alone."""
    stale = stale_index_runs(g)
    if stale:
        g.runs(reindex=True)
        log(f"[ferret] GlobusIRI's run index listed {len(stale)} run(s) with no saved state "
            f"({', '.join(stale[:5])}{' ...' if len(stale) > 5 else ''}); rebuilt it from the saved states "
            "(their directories are untouched; remove them if they are leftovers)")
    return stale


# ============================================================================ a run as Ferret sees it

def view(g, run_id: str, res: dict | str | None, rd: str | None = None, tokens: list[dict] | None = None) -> dict:
    """GlobusIRI's state of a run -> Ferret's view (see base): status, job state, downloaded files,
    retries, the IRI job report (saved next to state.json once the job ended), exit code."""
    if not isinstance(res, dict):              # busy, unreadable or unknown: try again next pass
        return {"run_id": run_id, "status": res if isinstance(res, str) else "unknown", "plugin_status": None}
    out = {"run_id": run_id, "status": res.get("status"), "plugin_status": res.get("plugin_status"),
           "local_run_dir": rd or local_run_dir(g, run_id), "site": res.get("site"),
           "job_id": ((res.get("steps") or {}).get("submit") or {}).get("job_id"),
           "created_at": res.get("created_at"), "finished_at": res.get("finished_at")}
    if tokens and any(t.get("refreshed") for t in tokens):
        out["tokens_refreshed"] = [t for t in tokens if t.get("refreshed")]
    steps = res.get("steps") or {}
    # the IRI job report (scheduler state, exit code, timestamps, meta_data) is not kept by
    # GlobusIRI: save it verbatim next to state.json once the job has ended, for the job record
    sub, mon = steps.get("submit") or {}, steps.get("monitor") or {}
    from ..outputs import local
    if out["local_run_dir"] and sub.get("job_id") and mon.get("status") == "done" and local("local.iri_report"):
        rep_path = Path(out["local_run_dir"], "iri_job_report.json")
        if not rep_path.exists():
            try:
                _, report = g.job_status(res.get("site"), sub["job_id"])
                report = dict(report, _ferret_saved_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
                rep_path.write_text(json.dumps(report, indent=2, default=str))
            except Exception as exc:           # report expired or IRI unreachable: keep going
                out["iri_report_error"] = f"{type(exc).__name__}: {exc}"
        out["iri_job_report"] = str(rep_path) if rep_path.exists() else None
    # https_stageout records remote -> local for every downloaded file
    files = (steps.get("https_stageout") or {}).get("files") or {}
    got = {Path(str(k)).name: v for k, v in files.items() if not str(v).startswith(("error", "skipped"))}
    if got:
        out["files"] = got
    # a job record (`--record`) or a project's telemetry archive, when the job staged one out
    for name, key in (("jobrecord.tgz", "job_record"), ("telemetry.tgz", "telemetry")):
        path = got.get(name)
        if not path and out["local_run_dir"] and Path(out["local_run_dir"], name).exists():
            path = str(Path(out["local_run_dir"], name))
        if path:
            out[key] = path
    # a step GlobusIRI is retrying (e.g. the IRI rejected the submit): say so while the run is active,
    # instead of only "active / submitted" until the retries run out
    err = res.get("last_error") or {}
    if res.get("status") == "active" and err.get("step") and (steps.get(err["step"]) or {}).get("status") != "done":
        out["retrying"] = {"step": err["step"], "attempt": err.get("attempt"),
                           "max_attempts": (res.get("options") or {}).get("max_attempts"),
                           "error": str(err.get("error", ""))[:400], "at": err.get("at")}
    if res.get("status") in ("upload_failed", "download_failed", "final_upload_failed", "final_download_failed"):
        step = steps.get("upload" if "upload" in res["status"] else "https_stageout") or {}
        out["transfer_error"] = step.get("error") or res.get("last_error") or res.get("message")
    if (res.get("plugin_status") == "failed" or str(res.get("status", "")).startswith("final_")) \
            and out["local_run_dir"] and Path(out["local_run_dir"]).is_dir():
        out["downloaded"] = sorted(p.name for p in Path(out["local_run_dir"]).iterdir()
                                   if p.name not in ("state.json", "job.yaml"))
        out["last_error"] = res.get("last_error")
        out["iri_exit_code"] = mon.get("exit_code")
    return out


# ============================================================================ the backend

class GlobusIRIBackend(Backend):
    name = "globusiri"
    capabilities = frozenset({base.SUBMIT, base.DRY_RUN, base.MONITOR, base.WATCH, base.WATCH_ALL,
                              base.CANCEL, base.LIST_RUNS, base.RETRY, base.FETCH})

    def available(self) -> tuple[bool, str]:
        try:
            import globusiri  # noqa: F401
        except ImportError:
            return False, "globusiri is not installed (pip install globusiri)"
        return True, ""

    # ------------------------------------------------------------------ tokens for runs
    def _tokens_for(self, g, run_ids) -> dict[str, list[dict]]:
        """Renew the tokens each run's site needs (once per site and kinds); {run_id: token results}."""
        per_site: dict[tuple, list[dict]] = {}
        out = {}
        for run_id in run_ids:
            rd = local_run_dir(g, run_id)
            site, kinds = job_site_kinds(Path(rd, "job.yaml") if rd else None)
            key = (site, tuple(kinds))
            if key not in per_site:
                per_site[key] = ensure_tokens(g, site, kinds)
            out[run_id] = per_site[key]
        return out

    # ------------------------------------------------------------------ the run's life
    def submit(self, job_file, run_id, *, validate=True, sets=None, dry_run=False, max_attempts=None) -> dict:
        g = client()
        from .. import gpaths              # local WORK_DIR layout (GlobusIRI creates the remote run dir)
        created = [r for r in gpaths.check_local(gpaths.create_enabled()) if r.status == gpaths.CREATED]
        if dry_run:
            return {"dry_run": True, "result": g.job_submit(job_file, run_id=run_id, dry_run=True, validate=False)}
        site, kinds = job_site_kinds(job_file)
        tokens = ensure_tokens(g, site, kinds)
        extra = {}
        if sets:
            extra["set"] = list(sets)
        if max_attempts is not None:             # GlobusIRI: that many failed passes in a row end the run
            extra["max_attempts"] = int(max_attempts)
        with LOCK, globusiri_logging():
            state = g.submit(job_file, run_id=run_id, validate=validate, **extra)
        out = {"run_id": state.get("run_id", run_id), "status": state.get("status"),
               "plugin_status": state.get("plugin_status"), "tokens": tokens, "backend": self.name,
               "max_attempts": max_attempts if max_attempts is not None
               else (state.get("options") or {}).get("max_attempts")}
        if created:
            out["created_paths"] = [r.path for r in created]
        if _rejected_tokens(state):                       # unexpired but refused by the facility
            state = self._renew_rejected_and_reopen(g, run_id, state, site)
            out.update(status=state.get("status"), plugin_status=state.get("plugin_status"))
        if state.get("status") not in ("active", "finished", "cancelled"):     # failed on the first pass
            steps = state.get("steps") or {}
            out["message"] = state.get("message")
            out["last_error"] = state.get("last_error")
            out["failed_steps"] = {n: {"error": st.get("error"), "failures": st.get("failures")}
                                   for n, st in steps.items() if st.get("status") == "failed"}
            fixes = [f.get("fix") for st in out["failed_steps"].values() for f in (st.get("failures") or [])
                     if isinstance(f, dict) and f.get("fix")]
            if fixes:                                      # what GlobusIRI says to do, in one place
                out["fix"] = list(dict.fromkeys(fixes))
        return out

    def _renew_rejected_and_reopen(self, g, run_id, state, site) -> dict:
        """GlobusIRI's validate found a token the facility rejects though it has not expired
        (2026-11-26, ALCF_CRUX: 401 at validate, a new login fixed it). Nothing was transferred or
        submitted, so: refresh those tokens now (a new access token from the refresh token) and
        reopen the same run once. When the facility still refuses, the run stays failed and the
        submit result says which login is needed."""
        kinds = sorted({f["kind"] for f in _rejected_tokens(state)})
        try:
            for kind in kinds:      # min_lifetime longer than any token: GlobusIRI refreshes it now
                list(g.refresh(kind, None if kind == "e2e" else site, min_lifetime="3650d", raise_errors=False))
            with LOCK, globusiri_logging():
                again = g.monitor([run_id], resume=True).get(run_id)
        except Exception:
            return state
        return again if isinstance(again, dict) else state

    def monitor(self, run_ids, log=print) -> dict[str, dict]:
        """One GlobusIRI monitor call for all the runs (it never raises for a single run)."""
        run_ids = list(dict.fromkeys(run_ids))
        if not run_ids:
            return {}
        g = client()
        tokens = self._tokens_for(g, run_ids)              # monitor + stage-out need valid tokens
        with LOCK, globusiri_logging(log):
            raw = g.monitor(run_ids)
        return {r: view(g, r, raw.get(r), tokens=tokens.get(r)) for r in run_ids}

    def cancel(self, run_id) -> dict:
        g = client()
        self._tokens_for(g, [run_id])                      # the cancel call needs a valid IRI token
        messages: list[str] = []
        with LOCK, globusiri_logging():
            state = g.cancel(run_id, echo=lambda *a, **k: messages.append(" ".join(str(x) for x in a)))
        return {"run_id": run_id, "status": state.get("status"), "plugin_status": state.get("plugin_status"),
                "message": state.get("message") or "; ".join(messages)}

    def fetch(self, run_id, *, wait_s: float = 0, poll_s: float = 15, log=print) -> dict:
        """After a cancel: GlobusIRI marks the run cancelled at once and downloads nothing. Wait for
        the IRI job to stop (task 0 packs results.tgz and jobrecord.tgz when it is told to stop),
        then download what the job file's staging.https_stageout lists, with stdout/stderr, into
        the local run directory, and save the IRI job report. Files the job did not get to write
        are reported, not retried. The outcome is kept in ferret_fetch.json."""
        import yaml
        g = client()
        state = _read_state(run_id)
        rd = local_run_dir(g, run_id)
        steps = state.get("steps") or {}
        site, job_id = state.get("site"), (steps.get("submit") or {}).get("job_id")
        remote_dir = ((steps.get("upload") or {}).get("submission") or {}).get("remote_dir")
        if not (rd and site and job_id and remote_dir):
            raise BackendError(f"{run_id}: never submitted to the facility; nothing to fetch")
        self._tokens_for(g, [run_id])
        job_state, report, waited = None, {}, 0.0
        with LOCK, globusiri_logging(log):
            while True:                                   # until the job has stopped, or wait_s
                job_state, report = g.job_status(site, job_id)
                if job_state in ("finished", "failed", "cancelled") or waited >= wait_s:
                    break
                time.sleep(poll_s)
                waited += poll_s
            if job_state not in ("finished", "failed", "cancelled"):
                log(f"[ferret] {run_id}: job {job_id} still {job_state} after {int(waited)} s; downloading what is there")
            try:
                job = yaml.safe_load(Path(rd, "job.yaml").read_text()) or {}
            except (OSError, ValueError):
                job = {}
            spec = ((job.get("staging") or {}).get("https_stageout")) or {}
            got: dict[str, str] = {}
            if spec.get("stdout_stderr", True):
                try:
                    got.update(g.https_stageout_job_logs(site, job_id, rd, run_id=run_id, overwrite=True))
                except Exception as exc:              # noqa: BLE001  (the archives may still come)
                    got["stdout/stderr"] = f"error: {type(exc).__name__}: {exc}"
            for name in spec.get("files") or []:
                remote = f"{remote_dir.rstrip('/')}/{name}"
                try:
                    got.update(g.https_stageout(site, [remote], rd, overwrite=True))
                except Exception as exc:              # noqa: BLE001  (not written: the job never ran)
                    got[remote] = f"error: {type(exc).__name__}: {exc}"
        rep = dict(report or {}, _ferret_saved_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        Path(rd, "iri_job_report.json").write_text(json.dumps(rep, indent=2, default=str))
        record = {"fetched_at": rep["_ferret_saved_at"], "job_state": job_state, "waited_s": int(waited),
                  "files": got}
        Path(rd, "ferret_fetch.json").write_text(json.dumps(record, indent=2, default=str))
        out = view(g, run_id, _read_state(run_id) or None, rd)
        out["iri_job_report"] = str(Path(rd, "iri_job_report.json"))
        out["fetched"] = record
        out.setdefault("files", {}).update({Path(str(k)).name: v for k, v in got.items()
                                            if not str(v).startswith(("error", "skipped"))})
        return out

    def retry(self, run_id) -> dict:
        """GlobusIRI's reopen (monitor --resume): the run is active again, its failed steps start
        over; the steps' attempt limit (options.max_attempts) is GlobusIRI's as before."""
        g = client()
        tokens = self._tokens_for(g, [run_id])
        with LOCK, globusiri_logging():
            raw = g.monitor([run_id], resume=True)
        return view(g, run_id, raw.get(run_id), tokens=tokens.get(run_id))

    def peek(self, run_ids) -> dict[str, dict]:
        return self.views_now(client(), list(run_ids))

    def list_runs(self) -> list[RunInfo]:
        root = runs_dir()
        out = []
        if root and root.is_dir():
            for d in root.iterdir():
                try:
                    s = json.loads((d / "state.json").read_text())
                except (OSError, ValueError):
                    continue
                out.append(RunInfo(d.name, s.get("created_at") or "", s.get("status"), s.get("plugin_status"),
                                   s.get("site"), {"record": (d / "jobrecord.tgz").exists()}))
        return sorted(out, key=lambda r: r.created)

    def run_state(self, run_id) -> dict:
        return _read_state(run_id)

    def reindex(self, log=print) -> None:
        """Rebuild GlobusIRI's run index from the saved states (`globusiri runs --reindex`)."""
        g = client()
        stale = stale_index_runs(g)
        with globusiri_logging(log):
            g.runs(reindex=True)
        log("[ferret] rebuilt GlobusIRI's run index from the saved states"
            + (f"; dropped {len(stale)} run(s) with none: {', '.join(stale)}" if stale else ""))

    def run_dir(self, run_id) -> Path | None:
        root = runs_dir()
        return root / run_id if root and (root / run_id).is_dir() else None

    # ------------------------------------------------------------------ following runs
    def watch(self, run_ids, on_pass, interval=60, log=print, finished=()) -> None:
        """Chosen runs: a GlobusIRI monitor pass for all of them every `interval` s (run_ids may shrink
        between passes: the caller drops runs that ended). Every active run: GlobusIRI's daemon."""
        if run_ids is not None:
            while True:
                try:
                    views = self.monitor([r for r in run_ids if r not in finished], log=log)
                except BackendError:                       # needs the person (e.g. a login): stop
                    raise
                except Exception as exc:                   # network etc.: try again next pass
                    log(f"[ferret] monitor pass failed ({type(exc).__name__}: {exc}); again in {interval} s")
                    views = None
                if views is not None and on_pass(views):
                    return
                time.sleep(interval)
        g = client()
        if not hasattr(g, "daemon"):                       # older GlobusIRI: monitor passes here
            log("[ferret] this GlobusIRI has no daemon; monitor passes every "
                f"{interval} s instead")
            return Backend.watch(self, None, on_pass, interval, log, finished)
        hook = _DaemonHook(self, g, on_pass, interval, log, finished)
        repair_index(g, log)                               # else the daemon fails on them every pass
        try:
            with globusiri_logging(log):
                g.daemon(interval=interval, echo=hook.echo, stop=hook.stop)
        except Exception as exc:
            if DAEMON_BUSY not in str(exc):
                raise
            # someone else's daemon is already advancing every run: only read the state it writes
            log(f"[ferret] {exc}; it advances the runs, Ferret reads their state every {interval} s")
            while not hook.check():
                time.sleep(interval)

    def views_now(self, g, run_ids) -> dict[str, dict]:
        """Views from the state GlobusIRI saved (no extra monitor pass)."""
        return {r: view(g, r, (g.run_state(r) if hasattr(g, "run_state") else _read_state(r)) or None)
                for r in run_ids}


class _DaemonHook:
    """Ferret's work between the passes of GlobusIRI's daemon.

    The daemon calls stop() before its first pass and about once a second while it waits, with no
    arguments, and echoes "[<time>] pass N: ..." after each pass that had runs. After each pass (or
    after `interval` + 30 s without that line, e.g. a pass with no runs) this renews the tokens,
    builds the views of the active runs from GlobusIRI's saved state, and asks on_pass whether to end.
    """

    def __init__(self, backend: GlobusIRIBackend, g, on_pass, interval: int, log, finished=()):
        self.backend, self.g, self.on_pass, self.interval, self.log = backend, g, on_pass, interval, log
        self.finished = finished                # runs the caller is done with: not viewed again
        self.started = False
        self.pass_seen = False
        self.last_check = 0.0
        self.watched: set[str] = set()          # every run seen active since the watch started

    def echo(self, *args, **kwargs) -> None:
        text = " ".join(str(a) for a in args)
        if DAEMON_PASS_LINE.search(text):
            self.pass_seen = True
        self.log(f"[globusiri] {text}")

    def stop(self) -> bool:
        if not self.started:                    # before the first pass: tokens first
            self.started = True
            self.last_check = time.time()
            active = self.backend.active_run_ids()
            self.watched.update(active)
            if active:
                self.backend._tokens_for(self.g, active)
            return False
        overdue = time.time() - self.last_check > self.interval + 30
        if not (self.pass_seen or overdue):
            return False
        return self.check()

    def check(self) -> bool:
        self.pass_seen = False
        self.last_check = time.time()
        active = self.backend.active_run_ids()   # new submissions are picked up too
        self.watched.update(active)
        if active:
            self.backend._tokens_for(self.g, active)
        return bool(self.on_pass(self.backend.views_now(self.g, sorted(self.watched - set(self.finished)))))
