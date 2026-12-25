"""The script's own exit code (adopt --payload-exit, --payload-exit-file; ferret.payload_exit):
propagate keeps today's behaviour; log records the code and the job goes on, while Ferret's own
failures (setup: 98) still fail it; an exit file (SPOT's __exitcode) is read, and its absence is
recorded with the script's own code."""
import pytest
from helpers import run_job, test_site, workflow

from ferret import adopt
from ferret import payload_exit as PE

CRUX = test_site("crux")


def _run(tmp_path, script: str, payload_exit: dict | None, setup: list[str] | None = None, **plan_options):
    """Plan, write and run a plain script locally; returns (result, task 0's folder)."""
    wf = workflow(tmp_path)
    (wf / "t.sh").write_text(script)
    container = adopt.Container("none", setup=setup or [])
    jobs, _ = adopt.plan(wf / "t.sh", [], CRUX, presets=["none"], container=container, payload_exit=payload_exit,
                         **plan_options)
    job = jobs[0]
    command = job.job["template_vars"]["command"]
    job.job["template_vars"]["command"] = command.replace("FERRET_STOP_GRACE_S=60", "FERRET_STOP_GRACE_S=2")
    task = tmp_path / "run0" / "task_0" / "work"
    res = run_job(adopt.write(job, tmp_path / "b"), tmp_path, rank=0, extra_env={"HOME": str(tmp_path)})
    return res, task


def _recorded(task_dir, task=0):
    marker = task_dir / f"{PE.TASK_FILE}.{task}"
    return marker.read_text().strip() if marker.exists() else None


def test_propagate_is_unchanged(tmp_path):
    """No option: no runner, and the script's code is the job's, as before."""
    res, task = _run(tmp_path, "#!/bin/bash\nexit 7\n", None)
    assert res.returncode == 7
    assert _recorded(task) is None and "payload exit" not in res.stderr


def test_log_records_the_code_and_the_job_goes_on(tmp_path):
    res, task = _run(tmp_path, "#!/bin/bash\necho working\nexit 7\n", PE.resolve("log"))
    assert res.returncode == 0, res.stderr
    assert _recorded(task) == "7"
    assert "task 0: payload exit 7 (script); logged only" in res.stdout + res.stderr


def test_a_script_exiting_98_is_still_the_scripts(tmp_path):
    """Told apart by when it happens, not by the number: 98 from the script is the payload's."""
    res, task = _run(tmp_path, "#!/bin/bash\nexit 98\n", PE.resolve("log"))
    assert res.returncode == 0 and _recorded(task) == "98"


def test_a_failing_setup_still_fails_the_job(tmp_path):
    """Ferret's own step (--setup) fails outside the runner: exit 98, and no payload code."""
    res, task = _run(tmp_path, "#!/bin/bash\nexit 0\n", PE.resolve("log"), setup=["false"])
    assert res.returncode == 98
    assert _recorded(task) is None


def test_the_exit_file_is_read(tmp_path):
    """SPOT's pattern: the real code goes to __exitcode and the script itself exits 0."""
    script = "#!/bin/bash\n(exit 65); echo $? > __exitcode\n"
    res, task = _run(tmp_path, script, PE.resolve("log", "__exitcode"))
    assert res.returncode == 0, res.stderr
    assert _recorded(task) == "65" and "payload exit 65 (exit_file)" in res.stdout + res.stderr


def test_a_missing_exit_file_records_the_scripts_own_code(tmp_path):
    """Killed or crashed before writing __exitcode: the script's non-zero code is recorded."""
    res, task = _run(tmp_path, "#!/bin/bash\nkill -9 $$\n", PE.resolve("log", "__exitcode"))
    assert res.returncode == 0
    assert _recorded(task) == "137" and "(script, exit_file missing)" in res.stdout + res.stderr


def test_a_missing_exit_file_with_exit_0_is_missing(tmp_path):
    res, task = _run(tmp_path, "#!/bin/bash\ntrue\n", PE.resolve("log", "__exitcode"))
    assert res.returncode == 0 and _recorded(task) == PE.MISSING


def test_propagate_with_an_exit_file_fails_with_the_files_code(tmp_path):
    res, task = _run(tmp_path, "#!/bin/bash\necho 3 > __exitcode\n", PE.resolve("propagate", "__exitcode"))
    assert res.returncode == 3 and _recorded(task) == "3"


def test_propagate_with_a_missing_exit_file_fails_the_job(tmp_path):
    """A SPOT-style script that always exits 0 but crashed before writing its file is not a green job."""
    from ferret.exitcodes import JOB
    res, task = _run(tmp_path, "#!/bin/bash\ntrue\n", PE.resolve("propagate", "__exitcode"))
    assert res.returncode == JOB.PAYLOAD_EXIT_MISSING == 87
    assert _recorded(task) == PE.MISSING


def test_an_exit_file_from_an_earlier_attempt_is_not_read(tmp_path):
    """The file is removed before the script starts: a leftover 0 cannot pass a failing script."""
    leftover = tmp_path / "earlier_attempt_exitcode"           # an absolute FILE, already there
    leftover.write_text("0\n")
    res, task = _run(tmp_path, "#!/bin/bash\nexit 3\n", PE.resolve("propagate", str(leftover)))
    assert res.returncode == 3 and _recorded(task) == "3" and not leftover.exists()
    assert "(script, exit_file missing)" in res.stdout + res.stderr


def test_an_exit_file_saying_0_does_not_hide_the_scripts_failure(tmp_path):
    res, task = _run(tmp_path, "#!/bin/bash\necho 0 > __exitcode\nexit 4\n", PE.resolve("propagate", "__exitcode"))
    assert res.returncode == 4 and _recorded(task) == "4"
    assert "(script, exit_file said 0)" in res.stdout + res.stderr


@pytest.mark.parametrize("written", ["256", "-1", "300"])
def test_codes_outside_0_to_255_fail_with_1_and_keep_the_number(tmp_path, written):
    res, task = _run(tmp_path, f"#!/bin/bash\necho {written} > __exitcode\n", PE.resolve("propagate", "__exitcode"))
    assert res.returncode == 1 and _recorded(task) == written
    assert "outside 0-255, so the task ends with 1" in res.stdout + res.stderr


def test_a_walltime_stop_in_log_mode_is_not_a_success(tmp_path):
    """The stop is Ferret's: the task ends with the script's code (143 for SIGTERM), not 0."""
    script = "#!/bin/bash\nwhile :; do sleep 0.2; done\n"
    res, task = _run(tmp_path, script, PE.resolve("log"), sets=["resources.walltime=1m"],
                     stop={"before": "57s", "at_most": "100%", "signal": "TERM"})
    assert res.returncode == 143, res.stderr
    assert _recorded(task) == "143"
    assert "Ferret stopped the task, so it ends with the script's 143" in res.stdout + res.stderr


def test_tasks_sharing_a_folder_keep_their_own_codes(tmp_path):
    """tasks.dir=shared: one file per task, and one record line per task."""
    from ferret import outputs as O
    from ferret import record
    script = '#!/bin/bash\nexit $(( FERRET_TASK + 2 ))\n'
    res, _ = _run(tmp_path, script, PE.resolve("log"), sets=["resources.n_task_per_node=2"],
                  outputs=O.resolve(["level=full", "tasks.dir=shared"]))
    assert res.returncode == 0, res.stderr
    run = tmp_path / "run0"
    assert _recorded(run, 0) == "2" and _recorded(run, 1) == "3"
    assert PE.from_results(run)["exit_codes"] == {"0": 2, "1": 3}
    assert record.from_archive(run / record.ARCHIVE, run)["payload"]["exit_codes"] == {"0": 2, "1": 3}


def test_without_a_record_no_jobinfo_folder_is_made(tmp_path):
    """The record line is written only when the job record is on (jobinfo/ is the sign of it)."""
    res, task = _run(tmp_path, "#!/bin/bash\nexit 5\n", PE.resolve("log"))
    assert res.returncode == 0 and _recorded(task) == "5"
    assert not list((tmp_path / "run0").rglob(PE.TSV_DIR))


# ---------------------------------------------------------------- settings and reading the record

def test_settings_come_from_the_flags_then_the_site_profile():
    site = {"payload": {"exit": "log", "exit_file": "__exitcode"}}
    assert PE.resolve(site=site) == {"mode": "log", "exit_file": "__exitcode"}
    assert PE.resolve("propagate", site=site)["mode"] == "propagate"            # the flag wins
    assert PE.resolve() == {"mode": "propagate", "exit_file": None}
    assert PE.env(PE.resolve()) == {}                                           # default: nothing passed
    with pytest.raises(PE.PayloadExitError):
        PE.resolve("ignore")
    with pytest.raises(PE.PayloadExitError):          # YAML `exit: on` is a bool: a clear error, no traceback
        PE.resolve(site={"payload": {"exit": True}})


def test_the_record_is_keyed_by_task_id():
    text = ("1\tnid1\t137\tscript, exit_file missing\t137\tlog\t__exitcode\n"
            "0\tnid0\t65\texit_file\t0\tlog\t__exitcode\n"
            "10\tnid2\tmissing\tmissing\t0\tlog\t__exitcode\n")
    block = PE.parse_tsv(text)
    assert block["exit_codes"] == {"0": 65, "1": 137, "10": "missing"}
    assert list(block["exit_codes"]) == ["0", "1", "10"]                        # in task order
    assert block["script_exit_codes"] == {"0": 0, "1": 137, "10": 0}
    assert block["mode"] == "log" and block["exit_file"] == "__exitcode"
    assert PE.summary_line(block) == "payload: task 0: 65, task 1: 137, task 10: missing (log)"
    assert PE.parse_tsv("") is None


def test_without_a_record_the_codes_come_from_the_results(tmp_path):
    for folder, task, code in (("task_0", 0, "0"), ("task_3", 3, "2"), ("task_10", 10, "1")):
        (tmp_path / folder / "work").mkdir(parents=True)
        (tmp_path / folder / "work" / f"{PE.TASK_FILE}.{task}").write_text(code + "\n")
    block = PE.from_results(tmp_path)
    assert block["exit_codes"] == {"0": 0, "3": 2, "10": 1}                    # in task order
    assert PE.summary_line({"exit_codes": {"0": 0, "1": 0}}) == "payload: exit 0 (all 2 tasks)"


def test_the_summary_line_lists_at_most_8_tasks():
    codes = {str(task): task for task in range(11)}
    line = PE.summary_line({"exit_codes": codes, "mode": "log"})
    assert line.startswith("payload: task 0: 0, task 1: 1") and "task 7: 7, ... (3 more) (log)" in line
    assert "task 8" not in line


def test_only_plain_scripts_take_it(tmp_path):
    """A batch script with its own directives is submitted as it is: the option is refused with a warning."""
    (tmp_path / "b.sh").write_text("#!/bin/bash\n#PBS -l walltime=00:10:00\necho hi\n")
    jobs, _ = adopt.plan(tmp_path / "b.sh", [], CRUX, payload_exit=PE.resolve("log"))
    assert any("--payload-exit" in w for w in jobs[0].request.warnings)
    assert "FERRET_PAYLOAD_EXIT" not in jobs[0].request.env


def test_the_job_record_carries_the_codes(tmp_path):
    """With a job record on, jobinfo/payload_exit/<task>.tsv goes into jobrecord.tgz and job_record.payload."""
    from ferret import outputs as O
    from ferret import record
    wf = workflow(tmp_path)
    (wf / "t.sh").write_text("#!/bin/bash\nexit 4\n")
    jobs, _ = adopt.plan(wf / "t.sh", [], CRUX, presets=["none"], container=adopt.Container("none"),
                         payload_exit=PE.resolve("log"), outputs=O.resolve(["level=full"]))
    res = run_job(adopt.write(jobs[0], tmp_path / "b"), tmp_path, rank=0, extra_env={"HOME": str(tmp_path)})
    assert res.returncode == 0, res.stderr
    run = tmp_path / "run0"
    rec = record.from_archive(run / record.ARCHIVE, run)
    assert rec["payload"]["exit_codes"] == {"0": 4} and rec["payload"]["mode"] == "log"
    assert "payload: exit 4 (task 0) (log)" in record.summary(rec)


def test_each_task_has_its_own_record_file(tmp_path):
    """Two tasks on a node write two files, never one shared append (Lustre/GPFS across nodes)."""
    from ferret import outputs as O
    script = '#!/bin/bash\nexit $(( FERRET_TASK + 2 ))\n'
    res, _ = _run(tmp_path, script, PE.resolve("log"), sets=["resources.n_task_per_node=2"],
                  outputs=O.resolve(["level=full"]))
    assert res.returncode == 0, res.stderr
    import tarfile
    from ferret import record
    with tarfile.open(tmp_path / "run0" / record.ARCHIVE) as tar:
        names = sorted(n.split("/", 1)[-1] for n in tar.getnames() if f"/{PE.TSV_DIR}/" in n or n.startswith(PE.TSV_DIR))
    assert any(n.endswith(f"{PE.TSV_DIR}/0.tsv") for n in names) and any(n.endswith(f"{PE.TSV_DIR}/1.tsv") for n in names), names


def test_ensure_tokens_names_the_right_login_for_each_failed_token(monkeypatch):
    """e2e tokens take no site; only the tokens that failed are named."""
    from types import SimpleNamespace as NS

    from ferret.backends import globus_common as GC
    from ferret.backends.base import BackendError
    monkeypatch.setattr(GC, "_expiry", lambda g, kind, site: None)                 # every token expired
    monkeypatch.setattr(GC, "_cli_refresh", lambda kind, site: "refresh token expired")
    g = NS(refresh=lambda *a, **k: [])
    with pytest.raises(BackendError) as failed:
        GC.ensure_tokens(g, "ALCF_CRUX", kinds=("iri", "e2e"))
    assert "globusiri iri login ALCF_CRUX && globusiri e2e login" in str(failed.value)
    assert "https login" not in str(failed.value)
    assert GC.login_command("e2e", "ALCF_CRUX") == "globusiri e2e login"
