"""The job script around every Ferret job: job format and stale bundles, the 'written by'
line, line stamping (perl, bash, plain), the run directory, job exit codes."""
import json
import re
import shutil
import subprocess

import pytest
import yaml
from helpers import run_command, test_site

from ferret import adopt, configs, discovery, exitcodes, site
from ferret.adopt import batch

PM, CRUX = test_site("perlmutter"), test_site("crux")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FERRET_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("FERRET_SITE", raising=False)
    monkeypatch.delenv("FERRET_GLOBUSIRI_SITE", raising=False)
    configs.ensure_home(say=lambda _line: None)
    return tmp_path / "home"


def _old_format(command: str) -> str:
    """The command as Ferret wrote it before e6c43f3 (no format marker, run dir = $PWD)."""
    from ferret.jobscript import FORMAT_MARK
    lines = [ln for ln in command.splitlines() if not ln.startswith(FORMAT_MARK)]
    return "\n".join(lines).replace("FERRET_RUN_DIR=\n", 'export FERRET_RUN_DIR="$PWD"\n', 1) + "\n"


_STAMP = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}"


# what perl printed on Perlmutter (job 61978507) for the inlined filter
_BROKEN_PERL = ("#!/bin/bash\ncat >/dev/null\necho 'Unknown regexp modifier \"/r\" at -e line 1, at end of line' >&2\n"
                "echo 'Execution of -e aborted due to compilation errors.' >&2\nexit 255\n")


def _labelled_run(tmp_path, name, fake_bin=None):
    payload = tmp_path / f"{name}.sh"
    payload.write_text("#!/bin/bash\necho to-stdout\necho to-stderr >&2\nexit 4\n")
    jobs, _ = adopt.plan(payload, [], PM, presets=["none"])
    assert "ferret_label.pl" in jobs[0].job["inputs"]
    b = adopt.write(jobs[0], tmp_path / f"b-{name}")
    path = (f"{fake_bin}:" if fake_bin else "") + "/usr/bin:/bin"
    res, _ = run_command(yaml.safe_load((b / "globusiri_job.yaml").read_text()), tmp_path,
                         {"PATH": path, "HOME": str(tmp_path), "SLURM_PROCID": "2"}, name=f"run-{name}")
    return res


def test_job_exit_codes():
    """Every job exit code has one meaning and lives in exitcodes.JOB; rendered scripts carry the numbers."""
    # ---- job exit codes have one meaning and live in one place
    codes = [int(c) for c in exitcodes.JOB]
    assert len(codes) == len(set(codes))                                # 94 meant two things before
    assert exitcodes.JOB.NO_LAUNCHER == 95 and exitcodes.JOB.NO_ALRB_SETUP == 94
    template = (configs.package_dir() / "templates" / "adopt_batch.sh.j2").read_text()
    assert not re.search(r"\b(exit|return) 9\d\b", template)            # numbers only in exitcodes.py
    assert exitcodes.describe_job_exit(98) == "setup failed" and exitcodes.describe_job_exit(3) is None
    # ---- rendered job scripts carry the numbers
    text = batch.render(site.load_site("crux"))
    assert f"exit {exitcodes.JOB.NO_LAUNCHER}" in text and f"return {exitcodes.JOB.NO_APPTAINER}" in text


def test_run_dir_comes_from_the_job_script_not_pwd(tmp_path):
    """Perlmutter 2026-11-25: $PWD named the LCRC directory `adopt` ran in, so the job looked for its
    batch script there. The run dir must come from the job script's own location."""
    payload = tmp_path / "plain.sh"
    payload.write_text("#!/bin/bash\necho payload ran in $PWD\n")
    jobs, _ = adopt.plan(payload, [], PM, presets=["none"])
    cmd = jobs[0].job["template_vars"]["command"]
    assert 'FERRET_RUN_DIR="$PWD"' not in cmd and "starts in" not in cmd     # no submit dir for a plain script
    b = adopt.write(jobs[0], tmp_path / "b")
    job = yaml.safe_load((b / "globusiri_job.yaml").read_text())
    run_dir = tmp_path / "remote_run"
    run_dir.mkdir()
    for n, path in job["inputs"].items():
        shutil.copy(path, run_dir / n)
    script = run_dir / "executable_batch"                    # GlobusIRI's name for the job script
    script.write_text("#!/bin/bash\nset -euo pipefail\n" + job["template_vars"]["command"])   # no cd at all
    elsewhere = tmp_path / "home"
    elsewhere.mkdir()
    res = subprocess.run(["bash", str(script)], cwd=elsewhere, capture_output=True, text=True, timeout=60,
                         env={"PATH": "/usr/bin:/bin", "HOME": str(elsewhere), "PWD": "/lcrc/not/here"})
    assert res.returncode == 0, res.stderr
    assert f"payload ran in {run_dir}" in res.stdout


def test_output_lines_get_time_and_task_label_like_the_pilot_wrapper(tmp_path):
    """Every stdout/stderr line: 'YYYY-MM-DD HH:MM:SS,mmm [task N] ...' (UTC); --no-label leaves it as is."""
    import re
    payload = tmp_path / "plain.sh"
    payload.write_text("#!/bin/bash\necho to-stdout\necho to-stderr >&2\nexit 4\n")
    stamp = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}"
    for label in (True, False):
        jobs, _ = adopt.plan(payload, [], PM, presets=["none"], label=label)
        b = adopt.write(jobs[0], tmp_path / f"b{label}")
        res, _ = run_command(yaml.safe_load((b / "globusiri_job.yaml").read_text()), tmp_path,
                             {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "SLURM_PROCID": "5"}, name=f"run{label}")
        # task 5 is not task 0: its code goes to done.txt and its copy ends with 0 (job format 22)
        assert res.returncode == 0 and "node 0: exit code 4" in res.stderr
        if label:
            assert re.search(stamp + r" \[task 5\] to-stdout", res.stdout)
            # the task writes both streams to task_0/script.log; the job's output follows it (job format 25)
            assert re.search(stamp + r" \[task 5\] to-stderr", res.stdout)
            assert re.search(stamp + r" \[ferret task 5\] batch script exit code 4", res.stderr)
        else:
            assert "to-stdout" in res.stdout and "[task 5] to-stdout" not in res.stdout


def test_the_job_format(tmp_path, monkeypatch):
    """Which Ferret wrote a job: an older bundle is refused, the job logs it first, discovery and record
        jobs carry the job format too."""
    base = tmp_path
    # ---- submit refuses a bundle written by an older ferret
    # Perlmutter 2026-11-25 (job 61978276): a bundle rendered before the run-dir fix was submitted
    # again; the job looked for ferret_perlmutter.sbatch in the LCRC directory and printed no times.
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import cli
    from ferret import submit as S
    from ferret.jobscript import JOB_FORMAT, job_format
    payload = tmp_path / "test_MC16_ATLFAST3F_ACTSMT_ttbar.sh"
    payload.write_text("#!/bin/bash\necho payload\n")
    jobs, _ = adopt.plan(payload, [], PM, presets=["none"])
    fresh = adopt.write(jobs[0], tmp_path / "fresh", {"argv": ["/x/ferret", "--site", "perlmutter", "adopt",
                                                              "render", str(payload)], "cwd": str(tmp_path)})
    job = yaml.safe_load((fresh / "globusiri_job.yaml").read_text())
    assert job_format(job["template_vars"]["command"]) == JOB_FORMAT
    assert S._job_file(fresh)[1] == jobs[0].run_name                       # current bundles go through

    old = tmp_path / "old"                                                 # the same bundle, old job script
    shutil.copytree(fresh, old)
    summary = json.loads((old / "workflow_summary.json").read_text())
    summary.pop("rendered_by")                                             # old bundles did not save it
    (old / "workflow_summary.json").write_text(json.dumps(summary))
    job["template_vars"]["command"] = _old_format(job["template_vars"]["command"])
    (old / "globusiri_job.yaml").write_text(yaml.safe_dump(job))
    with pytest.raises(S.StaleJobError) as err:
        S._job_file(old)
    msg = str(err.value)
    assert "older Ferret" in msg and "unmarked" in msg and "--allow-stale" in msg
    assert f"ferret --site perlmutter adopt submit {payload}" in msg       # rebuilt from captured.json
    assert S._job_file(old, allow_stale=True)[0] == old / "globusiri_job.yaml"
    with pytest.raises(S.StaleJobError):                                   # --record wraps, but checks first
        S._job_file(old, record=True)

    # with rendered_by saved, the hint is the exact command that rendered it
    (old / "workflow_summary.json").write_text((fresh / "workflow_summary.json").read_text())
    msg = str(pytest.raises(S.StaleJobError, S._job_file, old).value)
    assert f"cd {tmp_path} && ferret --site perlmutter adopt render {payload}" in msg
    assert f"then: ferret submit {old}" in msg

    # the command line: one message, exit 7, nothing submitted (globusiri is never imported)
    monkeypatch.setattr(S, "_globusiri", lambda: pytest.fail("submitted a stale bundle"))
    assert cli.main(["submit", str(old)]) == cli.EXIT_STALE

    # a GlobusIRI job Ferret did not write is not checked
    other = tmp_path / "other.yaml"
    other.write_text(yaml.safe_dump({"site": "X", "name": "plain", "template_file": "shell_job_template.sh",
                                     "template_vars": {"command": "echo hi\n"}}))
    assert S._job_file(other)[1] == "plain"
    # ---- job logs which ferret wrote it first
    # The first line a job writes says which Ferret build wrote it, stamped like every other line.
    tmp_path = base / "2"
    tmp_path.mkdir()
    import re

    from ferret import __version__
    from ferret.provenance import build_id
    assert build_id().startswith(__version__)
    payload = tmp_path / "plain.sh"
    payload.write_text("#!/bin/bash\necho payload\n")
    jobs, _ = adopt.plan(payload, [], PM, presets=["none"])
    b = adopt.write(jobs[0], tmp_path / "b")
    assert f"adopted by ferret {build_id()}" in (b / "globusiri_job.yaml").read_text()
    res, run_dir = run_command(yaml.safe_load((b / "globusiri_job.yaml").read_text()), tmp_path,
                               {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "SLURM_PROCID": "0"})
    assert res.returncode == 0, res.stderr
    first = res.stderr.splitlines()[0]
    assert re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} \[ferret task 0\] job written by ferret "
                    + re.escape(build_id()) + r" at .* UTC \(job format \d+\); run directory "
                    + re.escape(str(run_dir)), first), first
    # ---- discovery and record jobs carry the job format
    tmp_path = base / "3"
    tmp_path.mkdir()
    b = discovery.job_bundle(PM, tmp_path / "disc")
    cmd = yaml.safe_load((b / "globusiri_job.yaml").read_text())["template_vars"]["command"]
    assert job_format(cmd) == JOB_FORMAT and "job written by ferret" in cmd
    S._job_file(b)                                                         # passes the check


def test_line_stamping(tmp_path):
    """Line stamping uses the perl filter sent with the job; a broken perl falls back to bash, then to plain output."""
    base = tmp_path
    # ---- stamping uses the perl filter sent with the job
    tmp_path = base / "1"
    tmp_path.mkdir()
    import re
    res = _labelled_run(tmp_path, "ok")
    assert res.returncode == 0 and "node 0: exit code 4" in res.stderr   # task 2: its code is in done.txt
    assert "line stamping with perl (" in res.stderr
    assert re.search(_STAMP + r" \[task 2\] to-stdout", res.stdout)
    assert re.search(_STAMP + r" \[task 2\] to-stderr", res.stdout)          # both streams go to the log
    # ---- a broken perl falls back to bash and then to plain output
    # Job 61978507 ended with exit 141 (SIGPIPE) because the stamping filter died. Now a filter that
    # does not work is never used: bash stamps instead, or the output stays as the job writes it.
    tmp_path = base / "2"
    tmp_path.mkdir()
    fake = tmp_path / "fakebin"
    fake.mkdir()
    (fake / "perl").write_text(_BROKEN_PERL)
    (fake / "perl").chmod(0o755)
    res = _labelled_run(tmp_path, "noperl", fake)
    assert res.returncode == 0 and "node 0: exit code 4" in res.stderr   # the job's own code, not 141
    assert 'line stamping with perl does not work: Unknown regexp modifier "/r"' in res.stderr
    assert "line stamping with bash" in res.stderr
    assert re.search(_STAMP + r" \[task 2\] to-stdout", res.stdout)

    (fake / "date").write_text("#!/bin/bash\necho 3N\n")         # a date without %N: bash cannot stamp
    (fake / "date").chmod(0o755)
    res = _labelled_run(tmp_path, "nothing", fake)
    assert res.returncode == 0 and "node 0: exit code 4" in res.stderr
    assert "line stamping off" in res.stderr
    assert res.stdout.splitlines() == ["to-stdout", "to-stderr"]               # the task's log, as it is


