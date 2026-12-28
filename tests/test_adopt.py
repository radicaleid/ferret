"""ferret adopt: capturing what a submit script submits, plain scripts, options, the
interpreter, --setup, results.tgz, scratch and the run directory (ferret.adopt)."""
import copy

import pytest
from helpers import run_job, tar_names, tar_text, test_site, workflow

from ferret import adopt
from ferret import outputs as O
from ferret.adopt.job import AdoptError
from ferret.adopt.options import parse_pbs, parse_slurm, slurm_minutes

PM, CRUX = test_site("perlmutter"), test_site("crux")


PLAIN = """#!/bin/bash
touch "$(dirname "$0")/RAN_HERE"
setupATLAS
asetup Athena,main,latest
echo "payload args: $*"
"""


def test_options_parse_like_the_schedulers():
    o, rest = parse_slurm("-c50 -q premium --time=08:29:00 -N 46 --export ALL ./s.sh -x 1".split())
    assert (o["cpus_per_task"], o["qos"], o["time"], o["nodes"], o["export"]) == ("50", "premium", "08:29:00", "46", "ALL")
    assert rest == ["./s.sh", "-x", "1"]
    assert slurm_minutes("08:29:00") == 509 and slurm_minutes("1-00:00") == 1440 and slurm_minutes("30") == 30
    o, rest = parse_pbs("-l select=2:ncpus=64:system=crux -l walltime=01:00:00,filesystems=home:eagle -q debug job.sh".split())
    assert o["resources"] == {"select": "2:ncpus=64:system=crux", "walltime": "01:00:00", "filesystems": "home:eagle"}
    assert rest == ["job.sh"]


def test_capture_records_every_submission_with_its_environment(tmp_path):
    wf = workflow(tmp_path)
    jobs, _ = adopt.plan(wf / "driver.sh", [], PM, placement=adopt.Placement(maps=[(str(wf), "/global/fc")]))
    assert [j.run_name for j in jobs] == ["fc_3", "fc_5"]
    a = jobs[0]
    r = a.job["resources"]
    # command line over #SBATCH: -N 2 --ntasks-per-node 2 -c 4 -q debug -t 10 min; -A and -C from #SBATCH
    assert (r["n_node"], r["n_process_per_node"], r["n_core_per_node"]) == (2, 2, 8)
    assert (r["queue"], r["duration"], r["project"], r["constraint"]) == ("debug", "10m", "m0000", "cpu")
    assert a.request.env == {"release": "Athena,25.0.50", "START_RUN": "231"}    # exported only
    cmd = a.job["template_vars"]["command"]
    assert "/global/fc/payload.sh 3" in cmd and str(wf) not in cmd.split("# ---- the job ----")[1]
    assert a.job["template_file"] == "shell_job_template.sh"
    assert set(a.job["inputs"]) == {"batch.sh", "ferret_srun_standin.sh", "ferret_label.pl", "ferret_record.sh"}
    assert any("stdout file" in n for n in a.request.notes)


def test_job_runs_the_batch_script_unchanged_per_task(tmp_path):
    """Upload mode on a per-task site: the batch script's srun runs the payload once per task."""
    wf = workflow(tmp_path)
    jobs, _ = adopt.plan(wf / "driver.sh", [], PM, placement=adopt.Placement(upload_dir=wf), only=[2])
    b = adopt.write(jobs[0], tmp_path / "bundle")
    assert jobs[0].job["archive_inputs"] is True and "payload.sh" in jobs[0].job["inputs"]
    out = run_job(b, tmp_path, rank=3)
    assert out.returncode == 0, out.stderr
    assert "host setup" in out.stdout
    assert "[task 3] run 234 release=Athena,25.0.50 nevt=5" in out.stdout   # stamped once, not by srun too
    assert "3: run 234" not in out.stdout
    assert "batch script exit code 0" in out.stderr


def test_direct_batch_script_and_container(tmp_path):
    """A batch script given directly is not run here; --container wraps it, the srun stand-in stays on PATH."""
    wf = workflow(tmp_path)
    fake = tmp_path / "apptainer"
    fake.write_text('#!/bin/bash\necho "container: $*" >&2\nshift\nwhile [ "$1" = -B ]; do shift 2; done\n'
                    'shift\nexport PATH="$APPTAINERENV_PREPEND_PATH:$PATH"\nexec "$@"\n')
    fake.chmod(0o755)
    jobs, out = adopt.plan(wf / "batch.sh", [str(wf / "payload.sh"), "7"], PM, cwd=None,
                           container=adopt.Container("docker://almalinux:9", ["/data"], str(fake)))
    assert out == "" and len(jobs) == 1
    r = jobs[0].job["resources"]
    assert (r["n_node"], r["queue"], r["duration"]) == (1, "regular", "359m")
    b = adopt.write(jobs[0], tmp_path / "b")
    res = run_job(b, tmp_path, rank=0)
    assert res.returncode == 0, res.stderr
    assert "container: exec -B" in res.stderr and "docker://almalinux:9" in res.stderr
    assert "[task 0] run 0 release= nevt=7" in res.stdout    # direct mode: no driver, so no START_RUN


def test_no_container_unless_asked(tmp_path):
    wf = workflow(tmp_path)
    jobs, _ = adopt.plan(wf / "driver.sh", [], PM, placement=adopt.Placement(upload_dir=wf))
    assert "apptainer" not in jobs[0].job["template_vars"]["command"]


def test_pbs_capture_for_crux_and_scheduler_mismatch(tmp_path):
    wf = tmp_path / "pbs"
    wf.mkdir()
    (wf / "job.pbs").write_text("#!/bin/bash\n#PBS -l select=2:system=crux\n#PBS -A ATLAS_x\ncd $PBS_O_WORKDIR\n"
                                "mpiexec -n 2 hostname\n")
    (wf / "go.sh").write_text("#!/bin/bash\nqsub -q debug -l walltime=00:30:00 -l filesystems=home:eagle "
                              "-v A=1 job.pbs\n")
    jobs, _ = adopt.plan(wf / "go.sh", [], CRUX)
    r = jobs[0].job["resources"]
    assert (r["n_node"], r["queue"], r["duration"], r["project"]) == (2, "debug", "30m", "ATLAS_x")
    assert r["custom_attributes"]["filesystems"] == "home:eagle" and r["custom_attributes"]["place"] == "scatter"
    cmd = jobs[0].job["template_vars"]["command"]
    assert "export A=1" in cmd and "PBS_O_WORKDIR" in cmd and "srun" not in cmd
    with pytest.raises(AdoptError, match="uses slurm"):
        adopt.plan(wf / "go.sh", [], PM)


def test_set_overrides_and_nothing_submitted(tmp_path):
    wf = workflow(tmp_path)
    jobs, _ = adopt.plan(wf / "driver.sh", [], PM, placement=adopt.Placement(upload_dir=wf),
                         sets=["resources.queue=regular", "resources.walltime=45m"], only=[1])
    assert jobs[0].job["resources"]["queue"] == "regular" and jobs[0].job["resources"]["duration"] == "45m"
    (wf / "nothing.sh").write_text("#!/bin/bash\necho hi  # mentions sbatch only in a comment\n")
    with pytest.raises(adopt.CaptureError, match="submitted nothing"):
        adopt.plan(wf / "nothing.sh", [], PM, mode="capture")


def test_classify_and_plain_script_is_never_run_here(tmp_path):
    from ferret.adopt.batch import classify
    wf = workflow(tmp_path)
    (wf / "plain.sh").write_text(PLAIN)
    assert classify(wf / "driver.sh") == "capture" and classify(wf / "batch.sh") == "direct"
    assert classify(wf / "plain.sh") == "payload"
    jobs, out = adopt.plan(wf / "plain.sh", ["a"], PM)
    assert out == "" and not (wf / "RAN_HERE").exists()
    a = jobs[0]
    assert a.run_name == "plain" and set(a.job["inputs"]) == {"plain.sh", "ferret_perlmutter.sbatch", "ferret_label.pl",
                                                          "ferret_record.sh"}
    assert a.job["resources"]["n_node"] == 1 and a.job["resources"]["constraint"] == "cpu"


def test_files_the_job_writes_come_back_in_results_tgz(tmp_path):
    """Before Ferret 0.3.0 the job's files came back in results.tgz; adopted jobs brought back only
    stdout/stderr. Now task 0 packs what the job wrote; inputs and Ferret's own files stay out;
    big files are listed, not packed; the job's exit code is unchanged."""
    wf = workflow(tmp_path)
    (wf / "plain.sh").write_text(
        "#!/bin/bash\nmkdir -p out\necho log > out/run.log\necho x > skip.me\n"
        "head -c 2000000 /dev/zero > big.bin\necho done > summary.txt\nexit 5\n")
    jobs, _ = adopt.plan(wf / "plain.sh", [], PM, presets=["none"],
                         results={"max_file_mb": 1, "exclude": ["*.me"]})
    job = jobs[0].job
    assert "results.tgz" in job["staging"]["https_stageout"]["files"]
    assert any("results: files the job writes come back in results.tgz" in n for n in jobs[0].request.notes)
    res = run_job(adopt.write(jobs[0], tmp_path / "b"), tmp_path, rank=0, extra_env={"HOME": str(tmp_path)})
    assert res.returncode == 5, res.stderr
    run_dir = tmp_path / "run0"
    names = tar_names(run_dir / "results.tgz")
    # a single task runs in task_0/work/, as each of several does (job format 30)
    assert names == ["results_manifest.txt", "task_0/script.log", "task_0/work/out/run.log",
                     "task_0/work/summary.txt"], names
    manifest = tar_text(run_dir / "results.tgz", "results_manifest.txt")       # in the archive only
    assert not (run_dir / "results_manifest.txt").exists()
    assert "big.bin  [over 1 MB, left on the facility]" in manifest
    assert "skip.me  [excluded (*.me)]" in manifest
    assert "plain.sh" not in manifest and "ferret_label.pl" not in manifest and ".ferret" not in manifest
    assert "results: 3 file(s), 0 MB in results.tgz; 2 left out" in res.stderr   # + task_0/script.log
    # a task failed (exit 5): Ferret's scratch directory is kept for a look
    assert (run_dir / ".ferret").is_dir() and "kept" in res.stderr and "1 task(s) ended with an error" in res.stderr


def test_no_results_and_a_task_that_never_finishes(tmp_path):
    wf = workflow(tmp_path)
    (wf / "plain.sh").write_text("#!/bin/bash\necho hi > a.txt\n")
    jobs, _ = adopt.plan(wf / "plain.sh", [], PM, presets=["none"], results={"enabled": False})
    assert "results.tgz" not in jobs[0].job["staging"]["https_stageout"]["files"]
    assert "ferret_results_pack" not in jobs[0].job["template_vars"]["command"]

    site = copy.deepcopy(PM)
    site["batch"]["node_wait_s"] = 0                          # two nodes, only node 0 runs here
    jobs, _ = adopt.plan(wf / "plain.sh", [], site, presets=["none"], sets=["resources.n_node=2"])
    res = run_job(adopt.write(jobs[0], tmp_path / "b"), tmp_path, rank=0,
                  extra_env={"HOME": str(tmp_path), "SLURM_NTASKS": "2"})
    assert res.returncode == 0, res.stderr
    assert "end: going on after 0 s without all 2 tasks done" in res.stderr
    # two tasks (two nodes): task 0 runs in task_0/work/ and logs to task_0/script.log (outputs tasks:)
    assert tar_names(tmp_path / "run0" / "results.tgz") == ["results_manifest.txt", "task_0/script.log",
                                                             "task_0/work/a.txt"]
    # the other task may still be running from it: the scratch directory stays
    assert (tmp_path / "run0" / ".ferret").is_dir() and "not every task reported its end" in res.stderr


def test_status_unpacks_results_into_the_results_dir(tmp_path, monkeypatch):
    import tarfile
    from pathlib import Path

    from ferret import results as RS
    monkeypatch.setenv("FERRET_RESULTS_DIR", str(tmp_path / "results"))
    src = tmp_path / "src"
    (src / "out").mkdir(parents=True)
    (src / "out" / "run.log").write_text("log\n")
    (src / "results_manifest.txt").write_text(
        "# files the job wrote\n4            out/run.log\n2000000      big.bin  [over 1 MB, left on the facility]\n")
    tgz = tmp_path / "gi" / "run-1" / "results.tgz"
    tgz.parent.mkdir(parents=True)
    with tarfile.open(tgz, "w:gz") as tf:
        tf.add(src / "out" / "run.log", "out/run.log")
        tf.add(src / "results_manifest.txt", "results_manifest.txt")
    s = RS.unpack("run-1", tgz)
    assert (tmp_path / "results" / "run-1" / "files" / "out" / "run.log").read_text() == "log\n"
    assert s["files"] == 1 and len(s["left_out"]) == 1
    assert "1 left on the facility or excluded" in "\n".join(RS.describe(s))
    assert RS.unpack("run-1", tgz) == s                        # again: nothing changes
    assert RS.find_archive(str(tgz.parent)) == tgz
    # the scheduler's stdout and stderr (GlobusIRI's <name>_stdout.txt, _stderr.txt) go to job_logs/
    # beside files/ (2026-12-09), and again only when the download changed; unpacking keeps them
    (tgz.parent / "run-1_stdout.txt").write_text("out\n")
    (tgz.parent / "run-1_stderr.txt").write_text("[ferret batch] node 0: exit code 0\n")
    logs = RS.copy_job_logs("run-1", str(tgz.parent))
    assert [Path(p).name for p in logs] == ["run-1_stdout.txt", "run-1_stderr.txt"]
    kept = tmp_path / "results" / "run-1" / "job_logs"
    assert (kept / "run-1_stderr.txt").read_text() == "[ferret batch] node 0: exit code 0\n"
    (tgz.parent / "run-1_stderr.txt").write_text("[ferret batch] node 0: exit code 0\nmore\n")
    RS.copy_job_logs("run-1", str(tgz.parent))
    assert (kept / "run-1_stderr.txt").read_text().endswith("more\n")
    tgz.touch(); RS.unpack("run-1", tgz)
    assert (kept / "run-1_stdout.txt").exists()
    assert RS.copy_job_logs("run-1", str(tmp_path / "nowhere")) == []


def test_setup_scripts(tmp_path):
    """A --setup-script must exist, and does not rename the job."""
    base = tmp_path
    # ---- setup script must exist
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret.adopt.setup import SetupStep
    wf = workflow(tmp_path)
    (wf / "plain.sh").write_text("#!/bin/bash\n")
    with pytest.raises(adopt.AdoptError, match="--setup-script: no such file"):
        adopt.plan(wf / "plain.sh", [], PM, presets=["none"],
                   container=adopt.Container("", setup=[SetupStep("script", str(tmp_path / "nope.sh"))]))
    # ---- a setup script does not rename the job
    tmp_path = base / "2"
    tmp_path.mkdir()
    script = tmp_path / "test_MC16.sh"
    script.write_text("#!/bin/bash\necho hi\n")
    env_setup = tmp_path / "env_setup.sh"
    env_setup.write_text("export X=1\n")
    jobs, _ = adopt.plan(script, [], PM, presets=["none"],
                         container=adopt.Container("", setup=[SetupStep("script", str(env_setup))]))
    assert jobs[0].run_name == "test_MC16"                                   # not ferret_setup_1_env_setup.sh
    assert "ferret_setup_1_env_setup.sh" in jobs[0].extra_files


def test_the_interpreter(tmp_path):
    """2026-11-26: pyTorch_training.py (no #! line) would have been run by bash: it runs with python;
        --interpreter, and running without a container."""
    base = tmp_path
    # ---- a python script without a shebang runs with python
    # 2026-11-26: pyTorch_training.py (no #! line) would have been run by bash.
    tmp_path = base / "1"
    tmp_path.mkdir()
    wf = workflow(tmp_path)
    for name, text in (("train.py", "import sys\nprint('python', sys.version_info[0], sys.argv[1:])\n"),
                       ("commented.py", "# a comment first\nimport sys\nprint('python', sys.version_info[0])\n")):
        (wf / name).write_text(text)
        jobs, _ = adopt.plan(wf / name, ["--threads", "8"], PM, presets=["none"])
        assert "  starts  : python3 (no #! line; .py file)" in adopt.describe(jobs[0])
        (tmp_path / name).mkdir()
        res = run_job(adopt.write(jobs[0], tmp_path / f"b-{name}"), tmp_path / name, rank=0,
                      extra_env={"HOME": str(tmp_path)})
        assert res.returncode == 0, res.stderr
        assert "python 3" in res.stdout
        if name == "train.py":
            assert "python 3 ['--threads', '8']" in res.stdout              # its arguments too
    # ---- interpreter option and running without a container
    tmp_path = base / "2"
    tmp_path.mkdir()
    wf = workflow(tmp_path)
    (wf / "train.py").write_text(   # /proc, not sys.orig_argv (3.10+): the job's python3 is the system's (3.9 on EL9)
        "print('started with', open('/proc/self/cmdline').read().split(chr(0))[:2])\n")
    jobs, _ = adopt.plan(wf / "train.py", [], PM, presets=["none"], container=adopt.Container("", interpreter="python3 -u"))
    assert jobs[0].request.env["FERRET_INTERPRETER"] == "python3 -u"
    assert "  starts  : python3 -u (--interpreter)" in adopt.describe(jobs[0])
    res = run_job(adopt.write(jobs[0], tmp_path / "b"), tmp_path, rank=0, extra_env={"HOME": str(tmp_path)})
    assert res.returncode == 0 and "started with ['python3', '-u']" in res.stdout, res.stderr
    # no container: --preset none (no ATLAS environment), or --container none (keeps it)
    for kw in ({"presets": ["none"]}, {"container": adopt.Container("none")}):
        jobs, _ = adopt.plan(wf / "train.py", [], PM, **kw)
        assert jobs[0].request.container == "none (runs on the node)"


def test_run_directory_after_a_good_job_holds_only_the_job_and_two_archives(tmp_path):
    """Large scans multiply every file per job and per task: after a job that ended well the run
    directory holds the inputs, the job's own files and the two archives, nothing loose of Ferret's."""
    wf = workflow(tmp_path)
    (wf / "plain.sh").write_text("#!/bin/bash\necho out > result.txt\n")
    jobs, _ = adopt.plan(wf / "plain.sh", [], PM, presets=["none"], record=True)
    res = run_job(adopt.write(jobs[0], tmp_path / "b"), tmp_path, rank=0, extra_env={"HOME": str(tmp_path)})
    assert res.returncode == 0, res.stderr
    left = sorted(p.name for p in (tmp_path / "run0").iterdir())
    inputs = sorted(jobs[0].job["inputs"])
    assert left == sorted([*inputs, ".globusiri_job.sh", "results.tgz", "jobrecord.tgz", "task_0"]), left
    assert (tmp_path / "run0" / "task_0" / "work" / "result.txt").read_text() == "out\n"     # the task's own folder


def test_scratch_keep(tmp_path):
    """scratch.keep: never, on_failure, always decide whether the job's scratch stays; other values are refused."""
    for keep, code, kept in [("always", 0, True), ("never", 4, False), ("on_failure", 4, True)]:
        base = tmp_path / keep
        wf = workflow(base)
        (wf / "plain.sh").write_text(f"#!/bin/bash\nexit {code}\n")
        jobs, _ = adopt.plan(wf / "plain.sh", [], PM, presets=["none"])
        res = run_job(adopt.write(jobs[0], base / "b"), base, rank=0,
                      extra_env={"HOME": str(base), "FERRET_KEEP_SCRATCH": keep})
        assert res.returncode == code, keep
        assert (base / "run0" / ".ferret").is_dir() is kept, keep
    with pytest.raises(ValueError, match="outputs: scratch.keep is one of never, on_failure, always, not 'sometimes'"):
        O.resolve(["scratch.keep=sometimes"])




def test_a_plain_scripts_own_double_dash_is_an_argument_on_pbs(tmp_path):
    """Seen 2026-12-28 on Crux: a plain script given `-- ... -- SCRIPT 8 8` (a wrapper with its own
    `--`) was taken for `qsub -- COMMAND`: no batch script, so no #PBS walltime ("no time limit"
    warning) and the note "submitted through None". The words after the script are its arguments."""
    from ferret.adopt.options import pbs_runs_command
    wf = workflow(tmp_path)
    (wf / "wrap.sh").write_text("#!/bin/bash\necho \"$@\"\n")
    args = ["--setup", "asetup Athena,25.0.82", "--", "FullSim.sh", "8", "8"]
    jobs, _ = adopt.plan(wf / "wrap.sh", args, CRUX, presets=["none"], sets=["resources.walltime=30m"])
    req = jobs[0].request
    # the site's batch script runs the plain script with every word after it
    assert req.wrap is None and req.script_name == "ferret_crux.qsub"
    assert req.args == [str(wf / "wrap.sh"), *args]
    assert not any("no time limit" in w for w in req.warnings), req.warnings
    assert not any("submitted through None" in n for n in req.notes), req.notes
    # qsub's own `--` still means a command, never a `--` after the script name
    assert pbs_runs_command(["-l", "select=1", "--", "hostname"])
    assert not pbs_runs_command(["job.sh", "--", "x"]) and not pbs_runs_command(["job.sh"])


def test_set_walltime_silences_the_no_time_limit_warning(tmp_path):
    """--set resources.walltime gives the time limit even when the submission has none."""
    wf = workflow(tmp_path)
    (wf / "sub.sh").write_text("#!/bin/bash\nqsub -l select=1 -- /bin/hostname\n")
    plain, _ = adopt.plan(wf / "sub.sh", [], CRUX, presets=["none"], mode="capture")
    given, _ = adopt.plan(wf / "sub.sh", [], CRUX, presets=["none"], mode="capture",
                          sets=["resources.walltime=45m"])
    assert any("no time limit" in w for w in plain[0].request.warnings)
    assert not any("no time limit" in w for w in given[0].request.warnings)
    assert given[0].job["resources"]["duration"] == "45m"
