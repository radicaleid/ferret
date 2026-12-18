"""Submitting and following runs: submit, status/watch and its display, cancel and fetch,
resubmit, retries and permanent refusals, backends and GlobusIRI's loops, tokens."""
import json
import shutil
from pathlib import Path

import pytest
import yaml
from helpers import gi_runs, test_site, use_fake_backend

from ferret import adopt, record

PM, CRUX = test_site("perlmutter"), test_site("crux")


class _G:
    """A stand-in GlobusIRI: states in files under its WORK_DIR, as the real one keeps them."""

    def __init__(self, root, script):
        self.root, self.script, self.monitor_calls, self.passes = root, script, [], 0

    def _set(self, run_id, **state):
        (self.root / run_id).mkdir(parents=True, exist_ok=True)
        (self.root / run_id / "state.json").write_text(json.dumps({"created_at": run_id, **state}))

    def run_state(self, run_id):
        return json.loads((self.root / run_id / "state.json").read_text())

    def monitor(self, run_ids):
        self.monitor_calls.append(list(run_ids))
        self.passes += 1
        for run_id, state in self.script(self.passes).items():
            self._set(run_id, **state)
        return {r: self.run_state(r) for r in run_ids}

    def paths_info(self):
        return [("runs", str(self.root), "")]


def _use_g(monkeypatch, tmp_path, g_cls, script, initial):
    from ferret.backends import globusiri as GI
    monkeypatch.delenv("FERRET_BACKEND", raising=False)
    monkeypatch.setenv("GLOBUSIRI_WORK_DIR", str(tmp_path / "gi"))
    g = g_cls(tmp_path / "gi" / "runs", script)
    for run_id, state in initial.items():
        g._set(run_id, **state)
    tokens = []
    monkeypatch.setattr(GI, "client", lambda: g)
    monkeypatch.setattr(GI, "ensure_tokens", lambda g_, site, kinds, min_lifetime=None: tokens.append(site) or [])
    return g, tokens


class _GDaemon(_G):
    """GlobusIRI's daemon as its code does it: stop() before each pass and while waiting, the pass
    over every active run, "[time] pass N: ..." echoed after a pass with runs."""

    def daemon(self, interval=60, echo=None, stop=None, max_passes=None):
        while not stop():
            self.passes += 1
            for run_id, state in self.script(self.passes).items():
                self._set(run_id, **state)
            echo(f"[2026-11-26 12:00:0{self.passes}] pass {self.passes}: active=1")
            for _ in range(2):                                     # the wait: stop() about once a second
                if stop():
                    return
            assert self.passes < 10, "the daemon was never stopped"


BALANCE_ERROR = ("IRI submit job: HTTP 400: {'type': 'https://api.iri.nersc.gov/problems/generic-error', 'status': 400, "
                 "'detail': 'sbatch: error: Job cost estimated at 0.33 node hours, your balance is 0.00 node hours "
                 "(Repo: 0.00 node hours). Cannot proceed, please see https://docs.nersc.gov/jobs/policy/ for your "
                 "options to run this job.\\nsbatch: error: Batch job submission failed: Unspecified error\\n'}")


def _refused(run_id, rd, error=None, **kw):
    return {"run_id": run_id, "status": "active", "plugin_status": "submitted", "local_run_dir": str(rd),
            "retrying": {"step": "submit", "attempt": 1, "max_attempts": 5, "error": error or BALANCE_ERROR}, **kw}


def _gi_backend_with_cancel(tmp_path, monkeypatch, run_id):
    """The GlobusIRI backend over a fake WORK_DIR, its cancel recorded instead of called."""
    from ferret import backends
    from ferret.backends.globusiri import GlobusIRIBackend
    rd = tmp_path / "gi" / "runs" / run_id
    rd.mkdir(parents=True)
    (rd / "state.json").write_text(json.dumps({"status": "active"}))
    (rd / "job.yaml").write_text(yaml.safe_dump({"site": "NERSC_Perlmutter", "resources": {"project": "m2845"}}))
    monkeypatch.setenv("GLOBUSIRI_WORK_DIR", str(tmp_path / "gi"))
    cancelled = []

    class B(GlobusIRIBackend):
        def cancel(self, r):
            cancelled.append(r)
            return {"run_id": r, "status": "cancelled", "plugin_status": "cancelled"}
    b = B()
    monkeypatch.setitem(backends._cache, "globusiri", b)
    monkeypatch.delenv("FERRET_BACKEND", raising=False)
    return b, rd, cancelled


def _display(tmp_path, **kw):
    import io

    from ferret import watchview
    stream = io.StringIO()
    out = watchview.Output(tmp_path / "w.log", stream=stream, silent=kw.pop("silent", False),
                           show_backend=kw.pop("show_backend", False))
    site_of = lambda v: {"ALCF_CRUX": "crux", "NERSC_Perlmutter": "perlmutter"}.get(v.get("site"), "?")
    return watchview.WatchDisplay(out, 60, "test", site_of=site_of, **kw), out, stream


def _v(run_id, site, plugin="running", status="active", **kw):
    return {"run_id": run_id, "site": site, "status": status, "plugin_status": plugin, **kw}


class _GFetch:
    """GlobusIRI after `cancel`: the run is marked cancelled (no downloads); the IRI job is still
    stopping for one poll, then cancelled. The files are "on the facility" in `remote`."""

    def __init__(self, root, remote, written):
        self.root, self.remote, self.written, self.polls = root, remote, written, 0

    def job_status(self, site, job_id):
        self.polls += 1
        return ("running" if self.polls == 1 else "cancelled"), {"status": {"state": "canceled"}, "id": job_id}

    def https_stageout_job_logs(self, site, job_id, to, run_id=None, overwrite=False):
        out = {}
        for name in (f"{run_id}_stdout.txt", f"{run_id}_stderr.txt"):
            Path(to, name).write_text("log\n")
            out[f"/logs/{name}"] = str(Path(to, name))
        return out

    def https_stageout(self, site, files, to, overwrite=False):
        name = Path(files[0]).name
        if name not in self.written:
            raise RuntimeError("404 not found")
        shutil.copy(self.remote / name, Path(to, name))
        return {files[0]: str(Path(to, name))}

    def run_state(self, run_id):
        return json.loads((self.root / run_id / "state.json").read_text())

    def paths_info(self):
        return [("runs", str(self.root), "")]


def test_a_token_the_facility_rejects_is_renewed_and_the_run_reopened(tmp_path, monkeypatch):
    """ALCF_CRUX 2026-11-26: validate got 401 for an unexpired IRI token; nothing was sent. Ferret
    refreshes it and reopens the same run once; if it still fails, the submit says which login."""
    from ferret.backends import globusiri as GI
    failed = {"status": "failed", "plugin_status": "failed", "message": "validate: token validation failed",
              "steps": {"validate": {"status": "failed", "failures": [
                  {"site": "ALCF_CRUX", "kind": "iri", "check": "api", "status": "FAIL",
                   "detail": "GET /api/v1/filesystem/ls/... -> 401 (token rejected)",
                   "fix": "globusiri iri login ALCF_CRUX --force"}]}}}
    calls = []

    class G:
        def __init__(self, fixed):
            self.fixed = fixed

        def submit(self, job, run_id=None, validate=True):
            return dict(failed, run_id=run_id)

        def refresh(self, kind, site, min_lifetime=None, raise_errors=False):
            calls.append(("refresh", kind, site, min_lifetime))
            return []

        def monitor(self, ids, resume=False):
            calls.append(("reopen", ids, resume))
            return {ids[0]: {"status": "active", "plugin_status": "submitted"} if self.fixed else failed}

        def paths_info(self):
            return [("runs", str(tmp_path / "runs"), "")]
    monkeypatch.setattr(GI, "ensure_tokens", lambda *a, **k: [])
    job = tmp_path / "job.yaml"
    job.write_text("site: ALCF_CRUX\nname: x\n")
    monkeypatch.setattr(GI, "client", lambda: G(fixed=True))
    out = GI.GlobusIRIBackend().submit(str(job), "x-1")
    assert out["status"] == "active" and "failed_steps" not in out
    assert calls == [("refresh", "iri", "ALCF_CRUX", "3650d"), ("reopen", ["x-1"], True)]
    calls.clear()
    monkeypatch.setattr(GI, "client", lambda: G(fixed=False))
    out = GI.GlobusIRIBackend().submit(str(job), "x-2")
    assert out["status"] == "failed" and out["fix"] == ["globusiri iri login ALCF_CRUX --force"]


def test_submit_job_file_with_record(tmp_path, monkeypatch):
    from ferret import submit as S
    seen = {}

    class G:
        def token_status(self, *a, **k):
            return []

        def submit(self, job, run_id=None, validate=True):
            seen["job"], seen["run_id"] = yaml.safe_load(Path(job).read_text()), run_id
            return {"run_id": run_id, "status": "active", "plugin_status": "submitted"}
    from ferret.backends import globusiri as GI
    monkeypatch.setattr(GI, "client", lambda: G())
    monkeypatch.setattr(GI, "ensure_tokens", lambda g, site, kinds, min_lifetime=None: [])
    job = tmp_path / "hello.yaml"
    job.write_text(yaml.safe_dump({"site": "NERSC_Perlmutter", "name": "hello", "template_file": "shell_job_template.sh",
                                   "template_vars": {"command": "echo hi\n"}, "resources": {"n_node": 1},
                                   "staging": {"https_stageout": {"files": []}}}))
    out = S.submit(job, record=True)
    assert out["run_id"].startswith("hello-") and record.ARCHIVE in seen["job"]["staging"]["https_stageout"]["files"]
    assert "ferret_record start" in seen["job"]["template_vars"]["command"]
    assert seen["job"]["inputs"][record.SCRIPT].endswith(record.SCRIPT)
    job.write_text(yaml.safe_dump({"site": "X", "script_file": "my.sh"}))
    with pytest.raises(S.BackendError, match="shell_job_template"):
        S.submit(job, record=True)


def test_watch_follows_globusiri_retries(monkeypatch):
    """The watch waits while GlobusIRI retries the download, and says when it retries the submit."""
    # ---- watch waits while globusiri retries the download
    # Perlmutter 2026-11-25: the job finished but its download failed once (download_failed). That is
    # not the end: GlobusIRI retries the download, so keep watching until a final run status.
    from ferret import monitor
    replies = iter([{"status": "active", "plugin_status": "running"},
                    {"status": "download_failed", "plugin_status": "finished", "transfer_error": "HTTP 503"},
                    {"status": "finished", "plugin_status": "finished", "job_record": "/x/jobrecord.tgz"}])
    use_fake_backend(monkeypatch, lambda run_id: next(replies))
    logs = []
    st = monitor.watch("r", poll_s=0, log=logs.append)
    assert st["status"] == "finished" and len(logs) == 3 and "retries: HTTP 503" in logs[1]
    assert monitor.done({"status": "final_download_failed", "plugin_status": "finished"})
    assert not monitor.done({"status": "download_failed", "plugin_status": "finished"})
    # ---- watch says when globusiri retries the submit
    # The same run showed 'active / submitted' for three minutes while every submit got HTTP 400.
    monkeypatch.delenv("FERRET_BACKEND")                              # the real GlobusIRI backend again
    from ferret import submit as S
    from ferret.backends import globusiri as GI
    err = "RemoteError: IRI submit job: HTTP 400: sbatch: error: More resources requested than allowed"
    state = {"status": "active", "plugin_status": "submitted", "site": "NERSC_Perlmutter",
             "options": {"max_attempts": 5}, "steps": {"submit": {"status": "failed"}},
             "last_error": {"step": "submit", "error": err, "attempt": 2, "at": "2026-11-25T12:57:38+00:00"}}

    class FakeG:
        def monitor(self, ids):
            return {ids[0]: state}
    monkeypatch.setattr(GI, "client", lambda: FakeG())
    monkeypatch.setattr(GI, "local_run_dir", lambda g, run_id: None)
    monkeypatch.setattr(GI, "ensure_tokens", lambda *a, **k: [])
    st = S.status("r")
    assert st["retrying"]["step"] == "submit" and st["retrying"]["attempt"] == 2
    replies = iter([st, {"status": "failed", "plugin_status": "failed"}])
    use_fake_backend(monkeypatch, lambda run_id: next(replies))
    logs = []
    monitor.watch("r", poll_s=0, log=logs.append)
    # the scheduler's own line, not the whole HTTP error
    assert "GlobusIRI retrying submit, attempt 2/5: sbatch: error: More resources requested than allowed" in logs[0]
    import re
    assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC r: active / submitted", logs[0])


def test_status_watches_several_runs_and_ends_with_a_table(tmp_path, monkeypatch, capsys):
    """--all --watch: a start block per site, only changes per pass, results when a run ends, and a
    final table of the runs that ended during the watch; everything also in the log file."""
    from ferret import cli
    monkeypatch.setenv("FERRET_HOME", str(tmp_path / "home"))
    gi_runs(tmp_path, monkeypatch, {"a-20261126-000000": {"status": "active", "site": "ALCF_CRUX"},
                                     "b-20261126-000001": {"status": "active", "site": "NERSC_Perlmutter"},
                                     "old-20261125-000000": {"status": "finished", "site": "ALCF_CRUX"}})
    replies = {"a-20261126-000000": iter([{"status": "active", "plugin_status": "running", "site": "ALCF_CRUX"},
                                          {"status": "finished", "plugin_status": "finished", "iri_exit_code": 0,
                                           "site": "ALCF_CRUX",
                                           "results": {"files": 3, "bytes": 10, "dir": "/r/a/files", "left_out": []}}]),
               "b-20261126-000001": iter([{"status": "failed", "plugin_status": "failed", "iri_exit_code": 2,
                                           "site": "NERSC_Perlmutter"}])}
    use_fake_backend(monkeypatch, lambda run_id: next(replies[run_id]))
    rc = cli.main(["status", "--all", "--watch", "--poll", "0", "--log", str(tmp_path / "w.log")])
    err = capsys.readouterr().err
    assert rc == 1                                                   # b failed
    assert "fake monitor pass for 2 run(s)" in err or "fake daemon" in err
    assert "  crux         1 watched: 1 running" in err             # the start block, per site
    assert "already over, not watched: 1 runs" in err                # 'old' is history: counted once
    assert "a-20261126-000000" in err and "running -> finished  (exit 0" in err
    assert "results: 3 file(s), 0.0 MB in /r/a/files" in err
    assert "ended during this watch (2)" in err
    assert err.count("a-20261126-000000") <= 3                       # not repeated every pass
    log = (tmp_path / "w.log").read_text()
    assert "ended during this watch (2)" in log and " UTC " in log.splitlines()[0]

    replies["a-20261126-000000"] = iter([{"status": "active", "plugin_status": "submitted", "site": "ALCF_CRUX"}])
    assert cli.main(["status", "a-*"]) == 0                          # a glob: one pass, sections
    out = capsys.readouterr().out
    assert out.splitlines()[0] == "active now (1)" and "a-20261126-000000" in out and "submitted" in out


def test_watch_stops_when_the_facility_needs_a_login(monkeypatch):
    from ferret import monitor
    from ferret import submit as S

    def needs_login(run_id):
        raise S.BackendError("token rejected: globusiri iri login NERSC_Perlmutter --force")
    use_fake_backend(monkeypatch, needs_login)
    with pytest.raises(S.BackendError):
        monitor.watch("r", poll_s=0, log=lambda line: None)


def test_cancel_and_fetch(tmp_path, monkeypatch, capsys):
    """cancel asks before cancelling many and skips runs already over; it fetches the logs and archives
        of runs whose job had started (GlobusIRI's cancel downloads nothing), as `ferret fetch` does."""
    base = tmp_path
    # ---- cancel asks before cancelling many and skips runs already over
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import cli
    gi_runs(tmp_path, monkeypatch, {"a-1": {"status": "active"}, "b-1": {"status": "active"},
                                     "c-1": {"status": "finished"}})
    cancelled = []
    use_fake_backend(monkeypatch, lambda r: {}, lambda r: cancelled.append(r) or
                     {"status": "cancelled", "plugin_status": "cancelled"})
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert cli.main(["cancel", "--all"]) == 2 and cancelled == []    # not a terminal, no --yes: nothing
    assert "add --yes" in capsys.readouterr().err
    assert cli.main(["cancel", "--all", "--yes"]) == 0 and cancelled == ["a-1", "b-1"]
    cancelled.clear()
    assert cli.main(["cancel", "c-1"]) == 1 and cancelled == []      # already over
    assert cli.main(["cancel", "a-1"]) == 0 and cancelled == ["a-1"] # one named run: no question
    # ---- cancel fetches only runs whose job had started
    tmp_path = base / "2"
    tmp_path.mkdir()
    from ferret.cli import runs_cmd
    gi_runs(tmp_path, monkeypatch, {"q-1": {"status": "active", "steps": {"monitor": {"state": "submitted"}}},
                                     "r-1": {"status": "active", "steps": {"monitor": {"state": "running"}}}})
    use_fake_backend(monkeypatch, lambda r: {}, lambda r: {"status": "cancelled", "plugin_status": "cancelled"})
    fetched = []
    with monkeypatch.context() as m:                                 # the real fetch is the next part
        m.setattr(runs_cmd, "_fetch_runs", lambda runs, wait: fetched.extend(runs) or 0)
        assert cli.main(["cancel", "q-1", "r-1"]) == 0 and fetched == ["r-1"]
        assert "q-1: the job had not started; nothing to fetch" in capsys.readouterr().err
        fetched.clear()
        assert cli.main(["cancel", "r-1", "--no-fetch"]) == 0 and fetched == []
    # ---- a cancelled run gets its logs and archives
    # GlobusIRI's cancel downloads nothing. After `ferret cancel` (or with `ferret fetch`) Ferret waits
    # for the job to stop (task 0 packs when told to), then downloads the logs and the archives.
    tmp_path = base / "3"
    tmp_path.mkdir()
    import tarfile

    from ferret.backends import globusiri as GI
    monkeypatch.setenv("FERRET_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("FERRET_RESULTS_DIR", str(tmp_path / "results"))
    root = gi_runs(tmp_path, monkeypatch, {"r-1": {
        "status": "cancelled", "site": "NERSC_Perlmutter",
        "steps": {"submit": {"job_id": "123"}, "upload": {"submission": {"remote_dir": "/remote/r-1"}},
                  "monitor": {"status": "failed", "state": "cancelled"}}}})
    (root / "r-1" / "job.yaml").write_text(yaml.safe_dump({"staging": {"https_stageout": {
        "stdout_stderr": True, "files": ["results.tgz", "jobrecord.tgz"]}}}))
    remote = tmp_path / "remote"
    (remote / "files").mkdir(parents=True)
    (remote / "files" / "out.txt").write_text("partial output\n")
    with tarfile.open(remote / "results.tgz", "w:gz") as tar:
        tar.add(remote / "files" / "out.txt", arcname="out.txt")
    g = _GFetch(root, remote, written={"results.tgz"})              # no jobrecord.tgz: never written
    monkeypatch.setattr(GI, "client", lambda: g)
    monkeypatch.setattr(GI.GlobusIRIBackend, "_tokens_for", lambda self, g_, ids: {})
    monkeypatch.setattr("time.sleep", lambda s: None)
    monkeypatch.delenv("FERRET_BACKEND", raising=False)
    assert cli.main(["fetch", "r-1", "--wait", "60"]) == 0
    err = capsys.readouterr().err
    assert "job cancelled; downloaded r-1_stderr.txt, r-1_stdout.txt, results.tgz; not there: jobrecord.tgz" in err
    assert g.polls == 2                                          # waited for the job to stop
    assert (root / "r-1" / "results.tgz").exists() and (root / "r-1" / "iri_job_report.json").exists()
    assert json.loads((root / "r-1" / "ferret_fetch.json").read_text())["job_state"] == "cancelled"
    assert (tmp_path / "results" / "r-1" / "files" / "out.txt").read_text() == "partial output\n"


def test_resubmit(tmp_path, monkeypatch):
    """resubmit: the new settings go last, it renders again, cancels the queued run and submits; it finds
        a bundle in its site folder."""
    base = tmp_path
    # ---- resubmit command line gets the new settings last
    from ferret.resubmit import with_sets
    argv = ["--site", "perlmutter", "adopt", "render", "--set", "resources.queue=shared", "--set=resources.duration=30m",
            "--setup", "asetup X", "/w/run.sh", "--set", "resources.queue=x"]           # the last two: script args
    out = with_sets(argv, ["resources.queue=regular"], "/w/run.sh")
    assert out == ["--site", "perlmutter", "adopt", "submit", "--set=resources.duration=30m", "--setup", "asetup X",
                   "--set", "resources.queue=regular", "/w/run.sh", "--set", "resources.queue=x"]
    # an old name and its new one are the same key: the new value replaces the old one
    argv = ["adopt", "render", "--set", "resources.duration=30m", "/w/run.sh"]
    assert with_sets(argv, ["resources.walltime=2h"], "/w/run.sh") == \
        ["adopt", "submit", "--set", "resources.walltime=2h", "/w/run.sh"]
    # ---- resubmit renders again cancels the queued run and submits
    tmp_path = base / "2"
    tmp_path.mkdir()
    from ferret import resubmit as RS
    from ferret import submit as S
    monkeypatch.setenv("FERRET_BUNDLE_DIR", str(tmp_path / "bundles"))
    script = tmp_path / "wf" / "test_MC16.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/bash\necho hi\n")
    argv = ["ferret", "--site", "perlmutter", "adopt", "submit", "--preset", "none",
            "--set", "resources.queue=shared", str(script)]
    jobs, _ = adopt.plan(script, [], PM, presets=["none"], sets=["resources.queue=shared"])
    bundle = adopt.write(jobs[0], tmp_path / "bundles" / jobs[0].run_name, {"argv": argv, "cwd": str(tmp_path)})
    run_id = f"{jobs[0].run_name}-20261126-010203"
    root = gi_runs(tmp_path, monkeypatch, {run_id: {"status": "active", "plugin_status": "submitted"}})
    (root / run_id / S.SUBMISSION_RECORD).write_text(json.dumps({"bundle": str(bundle)}))
    calls = []
    monkeypatch.setattr(S, "cancel", lambda r: calls.append(("cancel", r)) or {"status": "cancelled"})
    monkeypatch.setattr(S, "submit", lambda b, sets=None, max_attempts=None:
                        calls.append(("submit", str(b), sets)) or {"run_id": "new-1"})

    res = RS.resubmit(run_id, ["resources.queue=regular", "resources.walltime=2h"], log=lambda line: None)
    assert res["run_id"] == "new-1" and res["replaces"] == run_id
    assert calls == [("cancel", run_id), ("submit", str(bundle), None)]
    r = yaml.safe_load((bundle / "globusiri_job.yaml").read_text())["resources"]
    assert (r["queue"], r["duration"], r["n_core_per_node"]) == ("regular", "2h", 256)   # shared's 128 gone
    assert "exclusive_node_use" not in r
    saved = json.loads((bundle / "workflow_summary.json").read_text())["rendered_by"]["argv"]
    assert saved[-5:] == ["--set", "resources.queue=regular", "--set", "resources.walltime=2h", str(script)]

    calls.clear()                                                    # warnings: stop before cancelling
    with pytest.raises(RS.ResubmitError, match="nothing was cancelled"):
        RS.resubmit(run_id, ["resources.queue=debug", "resources.walltime=2h"], log=lambda line: None)
    assert calls == []
    (root / run_id / "state.json").write_text(json.dumps({"status": "active", "plugin_status": "running"}))
    with pytest.raises(RS.ResubmitError, match="already running"):
        RS.resubmit(run_id, ["resources.queue=regular"], log=lambda line: None)
    # ---- resubmit finds a bundle in its site folder
    tmp_path = base / "3"
    tmp_path.mkdir()
    monkeypatch.setenv("FERRET_BUNDLE_DIR", str(tmp_path / "bundles"))
    gi_runs(tmp_path, monkeypatch, {"job-20261126-120000": {"status": "active", "site": "NERSC_Perlmutter"}})
    for site in ("crux", "perlmutter"):
        d = tmp_path / "bundles" / site / "job"
        d.mkdir(parents=True)
        (d / "globusiri_job.yaml").write_text(f"site: {site}\n")
    assert RS.find_bundle("job-20261126-120000") == tmp_path / "bundles" / "perlmutter" / "job"


def test_backend_is_chosen_by_option_env_site_else_globusiri(monkeypatch, capsys):
    from ferret import backends, cli
    from ferret.backends.base import BackendUnavailable
    monkeypatch.delenv("FERRET_BACKEND", raising=False)
    assert backends.get().name == "globusiri"
    assert backends.get(site={"backend": "globuscompute"}).name == "globuscompute"
    monkeypatch.setenv("FERRET_BACKEND", "globuscompute")
    gc = backends.get()
    assert gc.name == "globuscompute" and not gc.available()[0] and not gc.capabilities
    with pytest.raises(BackendUnavailable, match="not implemented yet: use --backend globusiri"):
        gc.submit("job.yaml", "r-1")
    with pytest.raises(backends.BackendError, match="unknown backend 'nope'.*globuscompute, globusiri"):
        backends.get("nope")
    monkeypatch.delenv("FERRET_BACKEND")
    assert cli.main(["--backend", "globuscompute", "backends"]) == 0
    out = capsys.readouterr().out
    assert "* globuscompute  not usable: not implemented yet" in out
    assert "  globusiri" in out and "can: cancel, dry_run, fetch, list_runs, monitor, retry, submit, watch, watch_all" in out


def test_watching_with_globusiri(tmp_path, monkeypatch):
    """GlobusIRI's own loops: one monitor call per pass for chosen runs, its daemon for every active run,
        state read when another daemon runs, index rows without saved state dropped first."""
    base = tmp_path
    # ---- globusiri watches chosen runs with one monitor call per pass
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import monitor
    script = lambda n: {1: {"a": {"status": "active", "plugin_status": "running"},
                            "b": {"status": "finished", "plugin_status": "finished"}},
                        2: {"a": {"status": "finished", "plugin_status": "finished"}}}.get(n, {})
    g, _ = _use_g(monkeypatch, tmp_path, _G, script, {"a": {"status": "active"}, "b": {"status": "active"}})
    final = monitor.watch_many(["a", "b"], poll_s=0, log=lambda line: None)
    assert set(final) == {"a", "b"}
    assert g.monitor_calls == [["a", "b"], ["a"]]                 # GlobusIRI's pass, all runs at once
    # ---- globusiri watches every active run with its daemon
    # --all: GlobusIRI's daemon makes the passes (and finds runs submitted meanwhile); Ferret reads the
    # state it saves after each pass, renews tokens, and stops it when every run is over.
    tmp_path = base / "2"
    tmp_path.mkdir()
    script = lambda n: {1: {"a": {"status": "active", "plugin_status": "running"},
                            "new": {"status": "active", "plugin_status": "submitted", "created_at": "z"}},
                        2: {"a": {"status": "finished", "plugin_status": "finished"}},
                        3: {"new": {"status": "failed", "plugin_status": "failed"}}}.get(n, {})
    g, tokens = _use_g(monkeypatch, tmp_path, _GDaemon, script,
                       {"a": {"status": "active"}, "old": {"status": "finished"}})
    logs = []
    final = monitor.watch_many(None, poll_s=0, log=logs.append)
    assert set(final) == {"a", "new"} and final["new"]["status"] == "failed"      # "new" came mid-watch
    assert g.monitor_calls == [] and g.passes == 3                 # every pass was the daemon's
    assert any("[globusiri] [2026-11-26 12:00:01] pass 1: active=1" == line for line in logs)
    assert len(tokens) >= 3                                        # renewed between passes
    # ---- watch reads state when another globusiri daemon runs
    tmp_path = base / "3"
    tmp_path.mkdir()

    class Busy(_G):
        def daemon(self, **kw):
            raise RuntimeError("another globusiri daemon is running for /gi/runs (pid 4242)")

        def run_state(self, run_id):                               # the other daemon moves the run on
            self.passes += 1
            if self.passes >= 2:
                self._set(run_id, status="finished", plugin_status="finished")
            return super().run_state(run_id)
    g, _ = _use_g(monkeypatch, tmp_path, Busy, lambda n: {}, {"a": {"status": "active"}})
    logs = []
    final = monitor.watch_many(None, poll_s=0, log=logs.append)
    assert final["a"]["status"] == "finished" and g.monitor_calls == []
    assert any("it advances the runs, Ferret reads their state" in line for line in logs)
    # ---- daemon watch first drops index rows without saved state
    tmp_path = base / "4"
    tmp_path.mkdir()

    class Indexed(_GDaemon):
        reindexed = 0

        def runs(self, summary=False, reindex=False, status=None):
            if reindex:
                Indexed.reindexed += 1
                return []
            return [{"run_id": "a", "status": "active"}, {"run_id": "20261117-232630-4e590c", "status": "active"},
                    {"run_id": "old", "status": "finished"}]
    script = lambda n: {1: {"a": {"status": "finished", "plugin_status": "finished"}}}.get(n, {})
    g, _ = _use_g(monkeypatch, tmp_path, Indexed, script, {"a": {"status": "active"}})
    logs = []
    monitor.watch_many(None, poll_s=0, log=logs.append)
    assert Indexed.reindexed == 1
    assert any("index listed 1 run(s) with no saved state (20261117-232630-4e590c)" in line for line in logs)


def test_globusiri_failures_are_one_line_not_tracebacks():
    """GlobusIRI logs a run it cannot load with log.exception: with nothing configured, a traceback per
    run and pass (ferret status --all --watch, 2026-11-26). During Ferret's calls: one line each."""
    import logging

    from ferret.backends.globusiri import globusiri_logging
    lines = []
    logger = logging.getLogger("globusiri.workflow")
    with globusiri_logging(lines.append):
        try:
            raise RuntimeError("no run state at /gi/runs/20261117-232630-4e590c/state.json")
        except RuntimeError:
            logger.exception("monitor %s", "20261117-232630-4e590c")
    assert lines == ["[globusiri] monitor 20261117-232630-4e590c: RuntimeError: "
                     "no run state at /gi/runs/20261117-232630-4e590c/state.json"]
    assert logging.getLogger("globusiri").propagate and not logging.getLogger("globusiri").handlers


def test_failed_runs_say_why_with_a_hint(tmp_path):
    from ferret.monitor import short_error, status_line
    rd = tmp_path / "run"
    rd.mkdir()
    (rd / "job.yaml").write_text(yaml.safe_dump({"site": "NERSC_Perlmutter",
                                                "resources": {"project": "m2845", "queue": "shared"}}))
    line = status_line("discovery-perlmutter-20261125-021727", {
        "status": "failed", "plugin_status": "failed", "local_run_dir": str(rd),
        "last_error": {"step": "submit", "error": BALANCE_ERROR}})
    first, hint = line.split("\n")
    assert first.endswith("failed / failed (sbatch: error: Job cost estimated at 0.33 node hours, your balance is "
                          "0.00 node hours (Repo: 0.00 node hours). Cannot proceed, please see "
                          "https://docs.nersc.gov/jobs/policy/ for your options to run this job.)")
    assert hint.startswith("    hint: project m2845 has no NERSC hours left") and "overrun" in hint
    retrying = status_line("r", {"status": "active", "plugin_status": "submitted", "local_run_dir": str(rd),
                                 "retrying": {"step": "submit", "attempt": 2, "max_attempts": 5,
                                              "error": "sbatch: error: More resources requested than allowed for "
                                                       "logical queue shared_milan_ss11 (1.0 requested core-equivalents > 0.5)"}})
    assert "hint: more CPUs or nodes than the shared queue allows" in retrying
    assert "[the retries will not help]" in retrying
    assert short_error("x" * 400).endswith("...") and len(short_error("x" * 400)) == 300
    assert "\n" not in status_line("ok", {"status": "finished", "plugin_status": "finished"})


def test_permanent_refusals_are_stopped_once(tmp_path, monkeypatch):
    """A permanent refusal (no allocation, bad project) is stopped once and remembered, a refused first
        submit at once; what is never stopped (transient errors)."""
    base = tmp_path
    # ---- a permanent refusal is stopped once and remembered
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import stopping
    from ferret.monitor import status_line
    b, rd, cancelled = _gi_backend_with_cancel(tmp_path, monkeypatch, "r-1")
    v = stopping.check(_refused("r-1", rd), b)
    assert cancelled == ["r-1"] and v["status"] == "cancelled"
    rec = json.loads((rd / stopping.STOPPED).read_text())
    assert rec["step"] == "submit" and "project m2845 has no NERSC hours left" in rec["hint"]
    line = status_line("r-1", v)
    assert "stopped by Ferret at submit attempt 1: sbatch: error: Job cost estimated" in line
    assert "retry anyway: ferret retry r-1" in line
    v2 = stopping.check({"run_id": "r-1", "status": "cancelled", "plugin_status": "cancelled"}, b)
    assert cancelled == ["r-1"] and v2["stopped"]["step"] == "submit"           # remembered, not cancelled again
    # ---- what is never stopped
    tmp_path = base / "2"
    tmp_path.mkdir()
    b, rd, cancelled = _gi_backend_with_cancel(tmp_path, monkeypatch, "r-2")
    transient = "IRI submit job: HTTP 500: Compute query response could not be parsed"
    for view in (_refused("r-2", rd, transient),                                 # not a known permanent error
                 {**_refused("r-2", rd), "retrying": {"step": "monitor", "attempt": 3, "error": BALANCE_ERROR}},
                 {**_refused("r-2", rd), "plugin_status": "running"},            # a job exists: never cancelled
                 {**_refused("r-2", rd), "retrying": None}):
        stopping.check(view, b)
    assert cancelled == []
    monkeypatch.setenv("FERRET_STOP_PERMANENT_ERRORS", "0")
    stopping.check(_refused("r-2", rd), b)
    assert cancelled == []
    monkeypatch.delenv("FERRET_STOP_PERMANENT_ERRORS")
    stopping.keep_retrying(rd, "test")                                            # the person asked for retries
    stopping.check(_refused("r-2", rd), b)
    assert cancelled == []
    # ---- submit stops a refused first attempt at once
    tmp_path = base / "3"
    tmp_path.mkdir()
    from ferret import submit as S
    from ferret.backends import globusiri as GI
    b, rd, cancelled = _gi_backend_with_cancel(tmp_path, monkeypatch, "hello-1")

    class G:
        def submit(self, job, run_id=None, validate=True):
            (rd / "state.json").write_text(json.dumps({
                "status": "active", "plugin_status": "submitted", "options": {"max_attempts": 5},
                "steps": {"submit": {"status": "pending", "attempts": 1}},
                "last_error": {"step": "submit", "attempt": 1, "error": BALANCE_ERROR}}))
            return {"run_id": run_id, "status": "active", "plugin_status": "submitted"}

        def paths_info(self):
            return [("runs", str(rd.parent), "")]
    monkeypatch.setattr(GI, "client", lambda: G())
    monkeypatch.setattr(GI, "ensure_tokens", lambda *a, **k: [])
    job = tmp_path / "hello.yaml"
    job.write_text(yaml.safe_dump({"site": "NERSC_Perlmutter", "name": "hello"}))
    out = S.submit(job, run_id="hello-1")
    assert cancelled == ["hello-1"] and out["status"] == "cancelled" and out["stopped"]["step"] == "submit"

    cancelled.clear()
    (rd / "ferret_stopped.json").unlink()
    out = S.submit(job, run_id="hello-1", keep_retrying=True)                    # forced: GlobusIRI retries
    assert cancelled == [] and out["status"] == "active" and (rd / "ferret_keep_retrying.json").exists()


def test_watch_ends_when_ferret_stops_a_refused_run_and_retry_reopens_it(tmp_path, monkeypatch):
    from ferret import monitor, stopping
    from ferret import submit as S
    b, rd, cancelled = _gi_backend_with_cancel(tmp_path, monkeypatch, "r-3")
    b.monitor = lambda run_ids, log=print: {r: _refused(r, rd) for r in run_ids}
    logs = []
    final = monitor.watch_many(["r-3"], poll_s=0, log=logs.append)
    assert cancelled == ["r-3"] and final["r-3"]["stopped"]
    assert any("stopped by Ferret" in line for line in logs)
    from ferret import watchview
    assert watchview.label(final["r-3"]) == "stopped"                  # what the watch shows

    b.retry = lambda r: {"run_id": r, "status": "active", "plugin_status": "submitted", "local_run_dir": str(rd)}
    st = S.retry("r-3")
    assert st["status"] == "active" and "stopped" not in st
    assert not (rd / stopping.STOPPED).exists() and (rd / stopping.KEEP_RETRYING).exists()


def test_bundles_and_run_ids(tmp_path, monkeypatch, capsys):
    """One bundle per site for the same script; run ids stay unique within a second."""
    base = tmp_path
    # ---- the same script for two sites gets two bundles
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import cli
    monkeypatch.setenv("FERRET_BUNDLE_DIR", str(tmp_path / "bundles"))
    script = tmp_path / "test_MC16.sh"
    script.write_text("#!/bin/bash\necho hi\n")
    for site in ("crux", "perlmutter"):
        assert cli.main(["--site", site, "adopt", "render", "--preset", "none",
                         str(script)]) == 0
    out = capsys.readouterr().out
    crux, pm = tmp_path / "bundles" / "crux" / "test_MC16", tmp_path / "bundles" / "perlmutter" / "test_MC16"
    assert f"bundle  : {crux}" in out and f"bundle  : {pm}" in out
    assert yaml.safe_load((crux / "globusiri_job.yaml").read_text())["site"] == "ALCF_CRUX"
    assert yaml.safe_load((pm / "globusiri_job.yaml").read_text())["site"] == "NERSC_Perlmutter"
    assert (crux / "ferret_crux.qsub").exists() and (pm / "ferret_perlmutter.sbatch").exists()
    # ---- run ids stay unique within a second
    tmp_path = base / "2"
    tmp_path.mkdir()
    import datetime as dt

    from ferret import submit as S
    from ferret.backends.globusiri import GlobusIRIBackend
    monkeypatch.setenv("GLOBUSIRI_WORK_DIR", str(tmp_path / "gi"))

    class Frozen(dt.datetime):                   # one second for both calls (it flaked on a tick)
        @classmethod
        def now(cls, tz=None):
            return dt.datetime(2026, 12, 1, 12, 0, 0, tzinfo=tz)
    monkeypatch.setattr(S, "datetime", Frozen)
    b = GlobusIRIBackend()
    first = S._new_run_id(b, "job")
    (tmp_path / "gi" / "runs" / first).mkdir(parents=True)
    assert S._new_run_id(b, "job") in (f"{first}-2", )                     # same second: -2
    from ferret.resubmit import run_name
    assert run_name(f"{first}-2") == "job"


def test_no_retry(tmp_path, monkeypatch):
    """--no-retry / --max-attempts reach GlobusIRI; the default comes from the environment or the site."""
    base = tmp_path
    # ---- no retry reaches globusiri and the default comes from env or site
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import submit as S
    from ferret.backends import globusiri as GI
    seen = []

    class G:
        def submit(self, job, run_id=None, validate=True, max_attempts=None, **kw):
            seen.append(max_attempts)
            return {"run_id": run_id, "status": "active", "plugin_status": "submitted",
                    "options": {"max_attempts": max_attempts or 5}}

        def paths_info(self):
            return [("runs", str(tmp_path / "runs"), "")]
    monkeypatch.setattr(GI, "client", lambda: G())
    monkeypatch.setattr(GI, "ensure_tokens", lambda *a, **k: [])
    monkeypatch.setenv("GLOBUSIRI_WORK_DIR", str(tmp_path))
    monkeypatch.delenv("FERRET_MAX_ATTEMPTS", raising=False)
    job = tmp_path / "job.yaml"
    job.write_text("site: NERSC_Perlmutter\nname: t\n")
    assert S.submit(job, run_id="t-1", max_attempts=1)["max_attempts"] == 1        # --no-retry
    monkeypatch.setenv("FERRET_MAX_ATTEMPTS", "1")                                  # for all jobs
    S.submit(job, run_id="t-2")
    monkeypatch.delenv("FERRET_MAX_ATTEMPTS")
    out = S.submit(job, run_id="t-3")                                               # GlobusIRI's default
    assert seen == [1, 1, None] and out["max_attempts"] == 5
    # ---- no retry and max attempts options
    from ferret.cli import build_parser
    p = build_parser()
    assert p.parse_args(["submit", "b", "--no-retry"]).max_attempts == 1
    assert p.parse_args(["adopt", "submit", "--max-attempts", "2", "x.sh"]).max_attempts == 2
    assert p.parse_args(["resubmit", "r", "--no-retry"]).max_attempts == 1
    assert p.parse_args(["submit", "b"]).max_attempts is None


def test_the_watch_display(tmp_path, monkeypatch):
    """The watch display: one line for the same error on many runs of a site, one reason and hint for
        ended runs failing the same way, a heartbeat after quiet passes with the measured pass gap."""
    base = tmp_path
    # ---- same error on many runs of a site is one line
    tmp_path = base / "1"
    tmp_path.mkdir()
    err = ("IRI submit job: HTTP 500: {'detail': 'Compute query response could not be parsed'}")
    retry = {"step": "submit", "attempt": 2, "max_attempts": 5, "error": err}
    views = {f"r{i}": _v(f"r{i}", "ALCF_CRUX", "submitted", retrying=retry) for i in range(3)}
    views["p1"] = _v("p1", "NERSC_Perlmutter")
    d, out, stream = _display(tmp_path)
    d.on_pass(views)
    text = stream.getvalue()
    assert "  crux         3 watched: 3 submitted" in text and "  perlmutter   1 watched: 1 running" in text
    assert text.count("3 runs retrying: IRI submit job: HTTP 500") == 1
    d.on_pass(views)                                            # the same again: nothing new to say
    assert stream.getvalue() == text
    d2, _, stream2 = _display(tmp_path, detail=True)
    d2.on_pass(views)
    assert stream2.getvalue().count("retrying: IRI submit job: HTTP 500") == 3
    # ---- ended runs failing the same way share one reason and hint
    tmp_path = base / "2"
    tmp_path.mkdir()
    d, out, stream = _display(tmp_path)
    d.on_pass({r: _v(r, "NERSC_Perlmutter", "submitted") for r in ("a", "b")})
    failed = {r: _v(r, "NERSC_Perlmutter", "failed", "failed", last_error={"step": "submit", "error": BALANCE_ERROR},
                    created_at="2026-11-26T17:00:00+00:00", finished_at="2026-11-26T17:03:00+00:00")
              for r in ("a", "b")}
    d.on_pass(failed)
    text = stream.getvalue()
    assert "submitted -> failed  (3 m)" in text
    assert text.count("why (2 runs): sbatch: error: Job cost estimated at 0.33 node hours") == 1
    assert text.count("hint: project ? has no NERSC hours left") == 1
    rows = d.finish()
    assert rows[0] == "ended during this watch (2)" and rows[1].startswith("perlmutter   2 failed")
    # ---- heartbeat after quiet passes
    tmp_path = base / "3"
    tmp_path.mkdir()
    d, out, stream = _display(tmp_path, heartbeat=3)
    views = {"a": _v("a", "ALCF_CRUX", "submitted", job_id="7", created_at="2026-11-26T17:00:00+00:00"),
             "b": _v("b", "ALCF_CRUX"), "c": _v("c", "ALCF_CRUX", "queued")}     # c: no scheduler job yet
    for _ in range(4):
        d.on_pass(views)
    beats = [line for line in stream.getvalue().splitlines() if "passes every" in line]
    assert len(beats) == 1 and "crux 1 running · 1 queued (oldest waiting" in beats[0], beats
    assert "· 1 submitting" in beats[0] and "0 ended so far" in beats[0]
    # ---- watch heartbeat shows the measured pass gap
    # GlobusIRI's daemon waits --poll after a pass ends; a pass over many runs (results downloads,
    # ALCF's 5 requests/s) can take minutes. The heartbeat said "next pass 60 s" while passes came
    # every ~5 min (Crux, 2026-11-29); it now shows the measured gap.
    from ferret import watchview
    clock = iter([0, 300, 610, 900, 1205])
    monkeypatch.setattr(watchview.time, "monotonic", lambda: next(clock))
    lines = []

    class Out:
        path, job_runs = None, {}

        def say(self, line):
            lines.append(line)
    display = watchview.WatchDisplay(Out(), 60, "all", heartbeat=2)
    assert display.cadence() == "passes every 60 s"
    view = {"r1": {"site": "crux", "status": "running", "state": "running", "created_at": "2026-11-29T00:00:00Z"}}
    for _ in range(5):
        display.on_pass(view)
    assert lines[-1].endswith("passes every ~5 m (poll 60 s)")
    display.pass_times.clear()
    display.pass_times.extend([0, 61, 120])
    assert display.cadence() == "passes every ~60 s"


def test_the_watch_log(tmp_path, monkeypatch, capsys):
    """GlobusIRI's lines go to the watch log with their run id; a silent watch writes only the log."""
    base = tmp_path
    # ---- globusiri lines go to the log with the run id
    tmp_path = base / "1"
    tmp_path.mkdir()
    d, out, stream = _display(tmp_path)
    d.on_pass({"pyTorch_training-1": _v("pyTorch_training-1", "NERSC_Perlmutter", job_id="62046239")})
    out.backend("[globusiri]   job 62046239: running")
    out.backend("[globusiri] [2026-11-26T17:39:02+00:00] pass 132: 1 active")
    out.backend("[ferret] GlobusIRI's run index listed 1 run(s) with no saved state")
    assert "[globusiri]" not in stream.getvalue() and "index listed" in stream.getvalue()
    out.close()
    log = (tmp_path / "w.log").read_text()
    assert "[globusiri]   job 62046239 (pyTorch_training-1): running" in log and "pass 132" in log
    # ---- silent watch writes only the log
    tmp_path = base / "2"
    tmp_path.mkdir()
    from ferret import cli
    monkeypatch.setenv("FERRET_HOME", str(tmp_path / "home"))
    gi_runs(tmp_path, monkeypatch, {"a-1": {"status": "active", "site": "ALCF_CRUX"},
                                     "b-1": {"status": "active", "site": "NERSC_Perlmutter"}})
    use_fake_backend(monkeypatch, lambda r: {"status": "finished", "plugin_status": "finished",
                                             "site": {"a-1": "ALCF_CRUX", "b-1": "NERSC_Perlmutter"}[r]})
    assert cli.main(["status", "a-1", "b-1", "--watch", "--poll", "0", "--silent", "--site", "crux"]) == 0
    err = capsys.readouterr().err
    assert err.count("\n") == 1 and "watching silently; log:" in err
    log_path = err.split("log: ")[1].strip()
    log = Path(log_path).read_text()
    assert "a-1" in log and "b-1" not in log                       # --site crux
    assert log_path.startswith(str(tmp_path / "home" / "logs" / "watch"))


def test_status_all_lists_active_and_recently_ended_by_site(tmp_path, monkeypatch, capsys):
    from datetime import datetime, timedelta, timezone

    from ferret import cli
    now = datetime.now(timezone.utc)
    recent, old = (now - timedelta(hours=2)).isoformat(), (now - timedelta(days=3)).isoformat()
    gi_runs(tmp_path, monkeypatch, {
        "run-a": {"status": "active", "site": "ALCF_CRUX"},
        "done-recent": {"status": "finished", "site": "NERSC_Perlmutter", "finished_at": recent,
                        "steps": {"monitor": {"exit_code": 0}}},
        "done-old": {"status": "failed", "site": "ALCF_CRUX", "finished_at": old}})
    use_fake_backend(monkeypatch, lambda r: {"status": "active", "plugin_status": "running", "site": "ALCF_CRUX",
                                             "job_id": "381022"})
    assert cli.main(["status", "--all"]) == 0
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "active now (1)" and out[1].startswith("crux") and "job 381022" in out[2]
    assert "ended in the last 24h (1)" in out and any("done-recent" in line and "exit 0" in line for line in out)
    assert not any("done-old" in line for line in out)


def test_globusiri_job_site_and_token_lifetime(tmp_path, monkeypatch):
    from ferret.backends import globusiri as GI
    job = tmp_path / "job.yaml"
    job.write_text("name: x\nstaging:\n    e2e:\n        enabled: true\n")      # other indentation, no site
    monkeypatch.setenv("FERRET_GLOBUSIRI_SITE", "NERSC_Perlmutter")            # read when needed, not at import
    assert GI.job_site_kinds(job) == ("NERSC_Perlmutter", ["iri", "https", "e2e"])
    job.write_text("site: 'ALCF_CRUX'\nname: x\n")
    assert GI.job_site_kinds(job) == ("ALCF_CRUX", ["iri", "https"])
    assert GI._seconds("90m") == 5400
    with pytest.raises(ValueError, match="token lifetime 'two hours' not understood"):
        GI._seconds("two hours")




def test_the_watch_says_how_long_each_job_has_been_running(tmp_path):
    """`status --watch` (2026-12-06): every --running-every minutes (default 30), one block of the jobs
    still running and how long they have run, by site. A job seen starting is timed from the pass that
    first saw it running; one already running when the watch began is "at least", with its time since
    submission. 0 turns it off."""
    import re
    display, out, stream = _display(tmp_path, running_every_s=1800)
    display.on_pass({"a": _v("a", "ALCF_CRUX", plugin="queued", job_id="101", created_at="2026-12-06T10:00:00Z"),
                     "b": _v("b", "ALCF_CRUX", job_id="102", created_at="2026-12-06T09:00:00Z")})
    display.on_pass({"a": _v("a", "ALCF_CRUX", job_id="101", created_at="2026-12-06T10:00:00Z"),
                     "b": _v("b", "ALCF_CRUX", job_id="102", created_at="2026-12-06T09:00:00Z")})
    assert "running (" not in stream.getvalue()                    # not yet 30 minutes
    display.last_running_report -= 1800                            # 30 minutes later
    display.on_pass({"a": _v("a", "ALCF_CRUX", job_id="101", created_at="2026-12-06T10:00:00Z"),
                     "b": _v("b", "ALCF_CRUX", job_id="102", created_at="2026-12-06T09:00:00Z"),
                     "c": _v("c", "ALCF_CRUX", status="finished", plugin=None)})
    text = stream.getvalue()
    assert "running (2):" in text and "      crux" in text
    assert re.search(r"\n\s+a\s+running \S+ \S+  \(job 101\)", text), text
    assert re.search(r"\n\s+b\s+running at least \S+ \S+ \(already running when the watch began; "
                     r"submitted \S+ \S+ ago\)  \(job 102\)", text), text
    assert "\n        c " not in text                              # ended runs aren't listed
    # off with 0
    display, out, stream = _display(tmp_path / "off", running_every_s=0)
    display.on_pass({"b": _v("b", "ALCF_CRUX", job_id="102")})
    display.last_running_report -= 10 ** 6
    display.on_pass({"b": _v("b", "ALCF_CRUX", job_id="102")})
    assert "running (" not in stream.getvalue()


def test_the_watch_counts_by_queue_against_the_per_user_limits(tmp_path):
    """With queues (cli/runs_cmd.queue_namer): the heartbeat counts each queue's running, queued and
    submitting runs, as n/limit where the site profile sets a per-user limit, and says when the queued
    count is at it; the running list adds queued jobs with how long they have waited; a change line
    names the queue, and queued -> running says how long the job waited."""
    from ferret import watchview
    queue_of = {"a": "debug", "b": "debug", "c": "workq-route", "d": "workq-route", "e": "workq-route"}
    limits = {"debug": {"max_running_user": 1, "max_queued_user": 1}}
    d, out, stream = _display(tmp_path, heartbeat=2, running_every_s=1,
                              queue_of=lambda v: queue_of[v["run_id"]],
                              queue_limits=lambda site, q: limits.get(q, {}))
    t0 = "2026-12-15T12:00:00+00:00"
    views = {"a": _v("a", "ALCF_CRUX", job_id="1", created_at=t0),
             "b": _v("b", "ALCF_CRUX", "submitted", job_id="2", created_at=t0),
             "c": _v("c", "ALCF_CRUX", job_id="3", created_at=t0),
             "d": _v("d", "ALCF_CRUX", "submitted", job_id="4", created_at=t0),
             "e": _v("e", "ALCF_CRUX", "queued", created_at=t0)}                   # no scheduler job yet
    d.on_pass(views)
    d.on_pass(views)
    beat = [line for line in stream.getvalue().splitlines() if "passes every" in line][0]
    assert ("crux debug 1/1 running · 1/1 queued (oldest waiting" in beat
            and ", at the per-user limit · workq-route 1 running · 1 queued (oldest waiting" in beat
            and "· 1 submitting │ 0 ended so far" in beat), beat
    d.running_since["b"] = d.running_since["a"]
    lines = d.running_lines()
    assert lines[0].endswith("running (2), queued (2):")
    assert "      crux debug: 1/1 running · 1/1 queued, at the per-user limit" in lines
    assert "      crux workq-route: 1 running · 1 queued" in lines
    assert any(line.strip().startswith("b ") and "queued " in line and "(job 2)" in line for line in lines)
    assert not any(line.strip().startswith("e ") for line in lines)                 # submitting: not listed
    views["b"] = _v("b", "ALCF_CRUX", job_id="2", created_at=t0)
    d.on_pass(views)
    change = [line for line in stream.getvalue().splitlines() if "submitted -> running" in line][0]
    assert "debug      b" in change and "(job 2, waited " in change


def test_queue_namer_reads_the_job_file_then_the_site_default(tmp_path):
    from ferret.cli.runs_cmd import queue_namer
    (tmp_path / "r1").mkdir()
    (tmp_path / "r1" / "job.yaml").write_text("resources: {queue: workq-route, n_node: 2}\n")
    (tmp_path / "r2").mkdir()                                                    # no job file

    class B:
        def run_dir(self, run_id):
            return tmp_path / run_id
    queue_of, limits = queue_namer(B(), lambda v: "crux")
    assert queue_of({"run_id": "r1"}) == "workq-route"
    assert queue_of({"run_id": "r2"}) == "debug"                                  # crux's default_queue
    assert limits("crux", "debug") == {"max_running_user": 1, "max_queued_user": 1}
    assert limits("crux", "workq-route") == {} and limits("nosuchsite", "debug") == {}



def test_the_watch_shows_a_project_limit_when_there_is_no_users(tmp_path):
    """Crux workq: 10 running per project, no per-user limit: shown as n/10, marked as the project's."""
    d, out, stream = _display(tmp_path, heartbeat=2, queue_of=lambda v: "workq",
                              queue_limits=lambda site, q: {"max_running_project": 10})
    views = {"a": _v("a", "ALCF_CRUX", job_id="1"), "b": _v("b", "ALCF_CRUX", job_id="2")}
    d.on_pass(views)
    d.on_pass(views)
    beat = [line for line in stream.getvalue().splitlines() if "passes every" in line][0]
    assert "crux workq 2/10 running (project limit)" in beat, beat


def test_the_watch_says_when_the_facility_goes_down_and_comes_back(tmp_path):
    """Crux went offline on 12-18 and the watch only showed the jobs queued. Now it asks the facility
    status API every facility_every_s: a change is said at once, the heartbeat and the running block
    say it first while the site is not up, and an unreadable API is said once."""
    from ferret.facility import FacilityStatus
    states = iter([
        FacilityStatus(api="x", verdict="up"),
        FacilityStatus(api="x", verdict="down", active=[{"name": "Crux outage", "type": "unplanned", "status": "down",
                                                         "start": "2026-12-18T14:55:00+00:00", "end": None,
                                                         "resolution": "unresolved", "resources": ["Crux"]}]),
        FacilityStatus(api="x", verdict="down", active=[{"name": "Crux outage", "type": "unplanned", "status": "down",
                                                         "start": "2026-12-18T14:55:00+00:00", "end": None,
                                                         "resolution": "unresolved", "resources": ["Crux"]}]),
        FacilityStatus(api="x", error="URLError: timed out"),
        FacilityStatus(api="x", error="URLError: timed out"),
        FacilityStatus(api="x", verdict="up"),
    ])
    d, out, stream = _display(tmp_path, heartbeat=1, running_every_s=1, queue_of=lambda v: "workq-route",
                              facility_of=lambda site: next(states), facility_every_s=1)
    views = {"a": _v("a", "ALCF_CRUX", "submitted", job_id="1", created_at="2026-12-18T12:00:00+00:00")}
    d.on_pass(views)                                                        # up: nothing said
    assert "facility" not in stream.getvalue()
    d.facility["crux"]["checked"] -= 5
    d.on_pass(views)
    text = stream.getvalue()
    assert "crux         facility DOWN: Crux outage since 14:55 UTC, end not announced" in text
    d.facility["crux"]["checked"] -= 5
    d.on_pass(views)                                                        # still down: not said again
    assert stream.getvalue().count("facility DOWN:") == 1
    beat = [line for line in stream.getvalue().splitlines() if "passes every" in line][-1]
    assert "crux facility DOWN since" in beat and "(Crux outage since 14:55 UTC" in beat and "workq-route" in beat
    assert any("crux facility DOWN since" in line for line in d.running_lines())
    for _ in range(2):                                                      # unreadable twice: said once
        d.facility["crux"]["checked"] -= 5
        d.on_pass(views)
    assert stream.getvalue().count("facility status unknown: URLError: timed out") == 1
    d.facility["crux"]["checked"] -= 5
    d.on_pass(views)
    assert "crux         facility UP again" in stream.getvalue()
    assert stream.getvalue().count("(details in the watch log)") == 3            # down, unknown, up
    log = out.path.read_text()
    assert "crux facility status    = DOWN" in log and "NOW  [unplanned] Crux outage" in log


def test_no_facility_check_when_off(tmp_path):
    called = []
    d, out, stream = _display(tmp_path, facility_of=lambda s: called.append(s), facility_every_s=0)
    d.on_pass({"a": _v("a", "ALCF_CRUX", job_id="1")})
    assert called == []


def test_the_watch_says_briefly_when_no_job_states_come_from_a_site(tmp_path):
    """GlobusIRI's monitor calls failing for a site's runs (its 'monitor <run>: <error>' lines, error
    views, or Ferret's whole pass failing) for contact_after_s: one brief line pointing to the log,
    a note in the heartbeat, and one line when states come in again. The failing lines stay in the log."""
    d, out, stream = _display(tmp_path, heartbeat=1, contact_after_s=0)
    views = {"a": _v("a", "ALCF_CRUX", "submitted", job_id="1"), "b": _v("b", "NERSC_Perlmutter", job_id="2")}
    d.on_pass(views)
    out.backend("[globusiri] monitor a: ConnectionError: HTTPSConnectionPool(host='api.alcf.anl.gov'): timed out")
    text = stream.getvalue()
    assert "crux         no job states from GlobusIRI since" in text and "(1 failed call(s); last: ConnectionError" in text
    assert "(details in the watch log)" in text and "[globusiri] monitor a" not in text      # the detail: log only
    assert "[globusiri] monitor a: ConnectionError" in out.path.read_text()
    d.on_pass({"a": _v("a", "ALCF_CRUX", status="error: ConnectionError"), "b": views["b"]})   # still failing
    assert "coming in again" not in stream.getvalue()
    assert stream.getvalue().count("no job states from GlobusIRI") == 1                       # said once
    beat = [line for line in stream.getvalue().splitlines() if "passes every" in line][-1]
    assert "crux no job states since" in beat and "perlmutter" in beat
    assert d.views["a"]["status"] == "active"                                                 # the last state kept
    d.on_pass(views)                                                                          # states again
    assert "crux         job states coming in again (none for" in stream.getvalue()
    # Ferret's whole monitor pass failing: every site with runs going, the line itself to the log only
    out.backend("[ferret] monitor pass failed (OSError: Network is unreachable); again in 60 s")
    text = stream.getvalue()
    assert "perlmutter   no job states from GlobusIRI" in text and "[ferret] monitor pass failed" not in text
    assert "[ferret] monitor pass failed (OSError" in out.path.read_text()


def test_a_short_hiccup_is_not_said(tmp_path):
    d, out, stream = _display(tmp_path, contact_after_s=300)
    views = {"a": _v("a", "ALCF_CRUX", job_id="1")}
    d.on_pass(views)
    out.backend("[globusiri] monitor a: ReadTimeout: read timed out")
    d.on_pass(views)                                            # the pass it failed in
    d.on_pass(views)                                            # the next: fine
    assert "no job states" not in stream.getvalue() and "coming in again" not in stream.getvalue()
    assert d.contact == {}
