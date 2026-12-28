"""examples/atlas/nested_alrb.sh with a stand-in ALRB: the stand-in runs the payload in a clean
environment, as ALRB's `apptainer -e` does, so only what the wrapper writes into the payload arrives."""
import subprocess
from pathlib import Path

import pytest
from helpers import HOST_PATH

WRAPPER = Path(__file__).resolve().parents[1] / "examples" / "atlas" / "nested_alrb.sh"

FAKE_ALRB = """echo "fake setupATLAS: $*"
[ "$1" = "-q" ] && return 0
env -i PATH="$PATH" HOME="$HOME" ATLAS_LOCAL_ROOT_BASE="$ATLAS_LOCAL_ROOT_BASE" bash -c "$ALRB_CONT_RUNPAYLOAD"
"""

JOB = """echo "args=[$*] run_dir=$FERRET_RUN_DIR MYVAR=$MYVAR py=$PYTHONPATH"
echo 3 > __exitcode
exit 5
"""


@pytest.fixture
def area(tmp_path):
    (tmp_path / "alrb" / "user").mkdir(parents=True)
    (tmp_path / "alrb" / "user" / "atlasLocalSetup.sh").write_text(FAKE_ALRB)
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / "job.sh").write_text(JOB)
    (tmp_path / "work").mkdir()
    return tmp_path


def run(area, *args, alrb="alrb", how=("bash",)):
    env = {"PATH": HOST_PATH, "HOME": str(area), "FERRET_RUN_DIR": str(area / "run"), "FERRET_TASK": "0",
           "MYVAR": "a b", "ATLAS_LOCAL_ROOT_BASE": str(area / alrb)}
    return subprocess.run([*how, str(WRAPPER), *args], cwd=area / "work", env=env,
                          capture_output=True, text=True, timeout=60, check=False)


def test_carries_variables_and_arguments_and_returns_the_scripts_code(area):
    res = run(area, "--env", "MYVAR", "--setup", "export PYTHONPATH=$FERRET_RUN_DIR",
              "--", "job.sh", "two words", "$HOME")
    assert res.returncode == 5, res.stderr
    assert f"args=[two words $HOME] run_dir={area / 'run'} MYVAR=a b py={area / 'run'}" in res.stdout
    assert "fake setupATLAS: -c el9" in res.stdout
    assert (area / "work" / "__exitcode").read_text().strip() == "3"     # written in the task folder


def test_alrb_options_reach_setupatlas(area):
    res = run(area, "--alrb-opt", "-e", "--alrb-opt", "-C", "--mount", "/data", "--", "job.sh")
    assert "fake setupATLAS: -c el9 -e -C -m /data" in res.stdout


def test_a_variable_not_carried_is_left_behind(area):
    res = run(area, "--", "job.sh")
    assert "MYVAR= " in res.stdout


def test_failing_setup_step_ends_with_98_and_skips_the_script(area):
    res = run(area, "--setup", "true", "--setup", "false", "--", "job.sh")
    assert res.returncode == 98 and "setup step 2 failed" in res.stderr and "args=" not in res.stdout


def test_dry_run_prints_the_payload_and_starts_nothing(area):
    res = run(area, "--dry-run", "--env", "MYVAR", "--", "job.sh", "x y")
    assert res.returncode == 0 and "export MYVAR=a\\ b" in res.stdout and "fake setupATLAS" not in res.stdout
    assert not list((area / "work").glob("nested_alrb_payload.*"))


@pytest.mark.parametrize(("args", "alrb", "code", "text"), [
    (("--what",), "alrb", 2, "unknown option"),
    (("--setup",), "alrb", 2, "--setup needs a command"),
    ((), "alrb", 2, "no script given"),
    (("--", "nope.sh"), "alrb", 3, "script not found"),
    (("--", "job.sh"), "missing", 3, "no ALRB"),
])
def test_failures_say_why_with_their_own_code(area, args, alrb, code, text):
    res = run(area, *args, alrb=alrb)
    assert res.returncode == code and text in res.stderr


def test_container_that_never_runs_the_script_is_4(area):
    (area / "alrb" / "user" / "atlasLocalSetup.sh").write_text('[ "$1" = "-q" ] && return 0\nreturn 0\n')
    res = run(area, "--", "job.sh")
    assert res.returncode == 4 and "never finished the script" in res.stderr


def test_sourced_from_bash_leaves_the_shell_alone(area):
    script = (f'source {WRAPPER} --what; rc=$?; echo "alive rc=$rc IMAGE=[${{IMAGE:-}}]"')
    res = run(area, how=("bash", "-c", script, "x"))
    assert "alive rc=2 IMAGE=[]" in res.stdout


def test_run_by_sh_reruns_itself_in_bash(area):
    res = run(area, "--", "job.sh", how=("sh",))
    assert res.returncode == 5, res.stderr
