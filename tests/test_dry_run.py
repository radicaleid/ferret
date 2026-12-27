"""--dry-run: every command that writes, deletes or submits checks and says what it would do, and
writes, changes and submits nothing; exit 0 when the checks pass. Files a dry run renders go to a
temporary folder that is removed, also when a check fails (--keep-temp keeps it)."""
import os
from pathlib import Path

import pytest
from helpers import test_site

import ferret.cli as cli
from ferret.backends import base
from ferret.cli import dryrun


def _tree(path: Path) -> set[str]:
    """Every path under `path` (to compare before and after a dry run)."""
    return {str(p) for p in path.rglob("*")} if path.exists() else set()


class DryBackend(base.Backend):
    """A backend that checks submissions offline, like GlobusIRI's job_submit dry run."""
    name = "globusiri"
    capabilities = frozenset({base.SUBMIT, base.DRY_RUN})

    def __init__(self, tokens_valid=True):
        self.tokens_valid, self.submitted = tokens_valid, []

    def submit(self, job_file, run_id, *, validate=True, sets=None, dry_run=False, max_attempts=None):
        if not dry_run:
            self.submitted.append(run_id)
            return {"run_id": run_id, "status": "active"}
        spec = {"directory": f"/remote/{run_id}", "attributes": {"account": "m0000", "queue_name": "debug",
                                                                 "duration": 600},
                "resources": {"node_count": 1, "processes_per_node": 1, "cpu_cores_per_process": 8}}
        return {"dry_run": True, "backend": self.name, "site": "NERSC_Perlmutter",
                "result": {"run_id": run_id, "script": "#!/bin/bash\necho job\n", "job_spec": spec,
                           "skipped_inputs": []},
                "tokens": [{"kind": "iri", "site": "NERSC_Perlmutter", "valid": self.tokens_valid,
                            "refreshable": False, "ready": self.tokens_valid,
                            "text": "valid for 9.0 h" if self.tokens_valid else "expired or missing"}],
                "local_paths": []}

    def monitor(self, run_ids):
        return {}


@pytest.fixture
def dry_backend(monkeypatch):
    from ferret import backends
    backend = DryBackend()
    monkeypatch.setattr(backends, "get", lambda name=None, site=None: backend)
    return backend


def _bundle(tmp_path) -> Path:
    from ferret import adopt
    (tmp_path / "hello.sh").write_text("#!/bin/bash\necho hello\n")
    jobs, _ = adopt.plan(tmp_path / "hello.sh", [], test_site("perlmutter"), presets=["none"],
                         container=adopt.Container("none"))
    return adopt.write(jobs[0], tmp_path / "bundle")


def test_submit_dry_run_reports_and_submits_nothing(tmp_path, dry_backend, capsys):
    bundle = _bundle(tmp_path)
    work = Path(os.environ["GLOBUSIRI_WORK_DIR"])
    before = _tree(work) | _tree(bundle)
    assert cli.main(["submit", "--dry-run", str(bundle)]) == 0
    out = capsys.readouterr().out
    assert out.startswith("DRY RUN: ferret submit (nothing was written, changed or submitted)")
    rows = {line.split()[0]: line.split()[-1] for line in out.splitlines()[1:] if line.strip()}
    assert rows["project"] == "m0000" and rows["queue"] == "debug" and "/remote/" in out and "token iri" in out
    assert dry_backend.submitted == [] and _tree(work) | _tree(bundle) == before


def test_an_invalid_token_fails_the_dry_run(tmp_path, monkeypatch, capsys):
    from ferret import backends
    monkeypatch.setattr(backends, "get", lambda name=None, site=None: DryBackend(tokens_valid=False))
    assert cli.main(["submit", "--dry-run", str(_bundle(tmp_path))]) == cli.CLI.BACKEND
    assert "NOT READY: the iri token is expired and cannot be refreshed" in capsys.readouterr().out


def test_an_expired_but_refreshable_token_passes_the_dry_run():
    """The real submit renews an expired access token from its refresh token, so the dry run says
    so and passes; it fails only when there is nothing to refresh from."""
    import time
    from types import SimpleNamespace as NS

    from ferret.backends.globus_common import token_summary

    class FakeGlobusIRI:
        def __init__(self, expires_at, refresh_exists):
            self.status = NS(expires_at=expires_at, refresh_exists=refresh_exists)

        def token_status(self, kind, site, raise_errors=False):
            return [NS(error=None, result=self.status)]

    hour_ago = time.time() - 3600
    refreshable = token_summary(FakeGlobusIRI(hour_ago, True), "NERSC_Perlmutter", ["iri"])[0]
    assert refreshable["ready"] and not refreshable["valid"] and "would refresh" in refreshable["text"]
    dead = token_summary(FakeGlobusIRI(hour_ago, False), "NERSC_Perlmutter", ["iri"])[0]
    assert not dead["ready"] and "globusiri iri login NERSC_Perlmutter" in dead["text"]
    report = dryrun.Report("submit")
    dryrun.add_submission(report, {"tokens": [refreshable]})
    assert report.exit_code == 0
    dryrun.add_submission(report, {"tokens": [dead]})
    assert report.exit_code == cli.CLI.BACKEND


def test_submit_record_dry_run_leaves_no_recorded_job(tmp_path, dry_backend):
    """--record writes a recorded copy of the job: in a dry run only into the scratch folder."""
    job = tmp_path / "job.yaml"
    job.write_text("site: NERSC_Perlmutter\nname: j\ntemplate_file: shell_job_template.sh\n"
                   "template_vars: {command: echo hi}\n")
    assert cli.main(["submit", "--dry-run", "--record", str(job)]) == 0
    assert not (tmp_path / "job.recorded").exists()


def test_the_scratch_folder_goes_even_when_a_check_fails(tmp_path):
    class Args:
        keep_temp = False
    with pytest.raises(RuntimeError), dryrun.scratch_dir(Args()) as scratch:
        (scratch / "f").write_text("x")
        seen = scratch
        raise RuntimeError("a check failed")
    assert not seen.exists()


def test_keep_temp_keeps_the_scratch_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("FERRET_HOME", str(tmp_path / "home"))

    class Args:
        keep_temp = True
    with dryrun.scratch_dir(Args()) as scratch:
        (scratch / "f").write_text("x")
    assert (scratch / "f").exists() and scratch.is_relative_to(tmp_path / "home" / "tmp" / "dry-run")


def test_adopt_submit_dry_run_never_runs_the_persons_script(tmp_path, capsys):
    """A driver that calls sbatch would be run here to capture its jobs: a dry run refuses that."""
    ran = tmp_path / "it_ran"
    driver = tmp_path / "driver.sh"
    driver.write_text(f"#!/bin/bash\ntouch {ran}\nsbatch job.sh\n")
    rc = cli.main(["--site", "perlmutter", "adopt", "submit", "--dry-run", str(driver)])
    assert rc == cli.CLI.FAILED and not ran.exists()
    assert "A dry run never runs your script" in capsys.readouterr().out


def test_adopt_submit_dry_run_writes_no_bundle(tmp_path, dry_backend, capsys):
    script = tmp_path / "hello.sh"
    script.write_text("#!/bin/bash\necho hello\n")
    bundles = Path(os.environ["FERRET_BUNDLE_DIR"])
    rc = cli.main(["--site", "perlmutter", "adopt", "submit", "--dry-run", "--preset", "none",
                   "--container", "none", str(script)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert f"{bundles}/perlmutter/hello/" in out
    assert not bundles.exists() and dry_backend.submitted == []


def test_init_and_config_update_dry_runs_copy_nothing(tmp_path, monkeypatch, capsys):
    home = tmp_path / "fresh_home"
    monkeypatch.setenv("FERRET_HOME", str(home))
    assert cli.main(["init", "--dry-run"]) == 0
    assert "would copy the package's configs/" in capsys.readouterr().out and not home.exists()
    assert cli.main(["config", "update", "--dry-run"]) == 0
    assert not home.exists()


def test_site_paths_dry_run_creates_nothing(tmp_path):
    work = Path(os.environ["GLOBUSIRI_WORK_DIR"])
    assert cli.main(["--site", "perlmutter", "site", "paths", "--dry-run", "--offline"]) == 0
    assert not (work / "runs").exists()


def test_every_writing_command_takes_dry_run():
    """The same flag on each command that writes, deletes or submits."""
    p = cli.build_parser()
    commands = [["submit", "x"], ["adopt", "submit", "x"], ["adopt", "render", "x"], ["adopt", "batch"],
                ["init"], ["config", "update"], ["site", "discover"], ["site", "paths"], ["vet"],
                ["status"], ["cancel"], ["fetch", "r"], ["retry", "r"], ["resubmit", "r"], ["results", "r"],
                ["runs"], ["record", "r"], ["auth", "refresh"], ["auth", "cron", "install"],
                ["auth", "cron", "remove"], ["auth", "cron", "run", "validate"],
                ["cvmfs", "alien", "setup"], ["cvmfs", "alien", "check"], ["cvmfs", "alien", "clean"]]
    for words in commands:
        at = len(words) - (1 if words[-1] in ("x", "r", "validate") else 0)
        args = p.parse_args(words[:at] + ["--dry-run"] + words[at:])
        assert args.dry_run, words


def test_setup_sh_dry_run_is_an_environment_variable(tmp_path):
    """A sourced file sees its caller's arguments: a script run as `run.sh --dry-run` that sources
    setup.sh must still get a real setup; FERRET_SETUP_DRY_RUN=1 asks for the dry one."""
    import subprocess
    setup = Path(__file__).resolve().parents[1] / "setup.sh"
    caller = tmp_path / "run.sh"
    caller.write_text(f'source {setup}\necho "FERRET_HOME=$FERRET_HOME"\n')
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    real = subprocess.run(["bash", str(caller), "--dry-run"], capture_output=True, text=True, env=env)
    assert f"FERRET_HOME={setup.parent}/ferret_local" in real.stdout
    dry = subprocess.run(["bash", str(caller)], capture_output=True, text=True,
                         env={**env, "FERRET_SETUP_DRY_RUN": "1"})
    assert "FERRET_HOME=\n" in dry.stdout and "would export FERRET_HOME=" in dry.stdout


def test_resources_the_facility_does_not_take_come_from_the_job_file():
    """ALCF's IRI takes no tasks per node, so GlobusIRI leaves them out of the job spec."""
    assert dryrun._resources_text({"node_count": 1, "exclusive_node_use": True},
                                  {"n_node": 1, "n_process_per_node": 4}) == "1 node(s) x 4 task(s), whole nodes"
    assert dryrun._resources_text({"node_count": 2}, {}) == "2 node(s)"
    assert dryrun._resources_text({}, {}) == "(defaults)"


def test_a_ferret_job_without_exports_is_shown_by_its_own_header():
    command = "\n".join(["# ferret-job-format: 40 (written by ferret)", "# ferret cvmfs alien check: /lus/x/cache",
                         "set +eu", "ferret_log() { echo; }"])
    assert dryrun._command_lines(command) == ["# ferret cvmfs alien check: /lus/x/cache"]


def test_cancel_dry_run_says_the_state_is_the_saved_one():
    from ferret.cli.runs_cmd import _cancel_dry_line
    line = _cancel_dry_line({"status": "active", "steps": {"submit": {"job_id": "399875.crux"}}}, "then fetch")
    assert line == "would cancel job 399875.crux (active, saved state); then fetch"
