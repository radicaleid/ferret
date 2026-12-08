"""The user examples (examples/) keep working: every script parses, every `adopt` example renders its
GlobusIRI bundle against the test site profiles (MODE=render, nothing submitted), and the README lists
every example. When an option changes, these fail instead of the examples going stale."""
import os
import py_compile
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


SCRIPTS = sorted(EXAMPLES.glob("*/*.sh"))


ADOPT = [s for s in SCRIPTS if "ferret_adopt" in s.read_text()]


def test_every_example_parses_and_is_in_the_readme(tmp_path):
    readme = (EXAMPLES / "README.md").read_text()
    for script in [EXAMPLES / "env.sh", *SCRIPTS]:
        subprocess.run(["bash", "-n", str(script)], check=True)
    assert SCRIPTS and all(f"({s.parent.name}/{s.name})" in readme for s in SCRIPTS)
    py_compile.compile(str(EXAMPLES / "pytorch" / "train_fake_fashion_mnist.py"), doraise=True,
                       cfile=str(tmp_path / "train.pyc"))



@pytest.mark.parametrize("script", ADOPT, ids=lambda s: f"{s.parent.name}/{s.stem}")
def test_adopt_examples_render(script, tmp_path):
    stub = tmp_path / "stub_test.sh"                  # stands in for the /cvmfs and /lcrc test scripts
    stub.write_text("#!/bin/bash\necho test\n")
    src = Path(__file__).resolve().parents[1] / "src"
    env = {**os.environ, "MODE": "render", "FERRET": f"{sys.executable} -m ferret.cli",
           "PYTHONPATH": f"{src}{os.pathsep}{os.environ.get('PYTHONPATH', '')}",
           "ATHENA_TEST": str(stub), "FASTCHAIN_TEST": str(stub)}
    res = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=120)
    assert res.returncode == 0, res.stdout + res.stderr
    bundles = list(Path(os.environ["FERRET_BUNDLE_DIR"]).glob("*/*/globusiri_job.yaml"))
    assert len(bundles) == 1, res.stdout
    job = yaml.safe_load(bundles[0].read_text())
    shown = script.read_text()
    if "--setup" in shown:                            # the setup lines reach the job
        assert "FERRET_SETUP" in job["template_vars"]["command"] or "FERRET_SETUP" in str(job)
    if "N_TASK:-16" in shown:                         # the 16x8 layout reaches the job (one node, 16 tasks)
        assert job["resources"]["n_node"] == 1 and "16" in str(job)
    if "n_task_per_node=2" in shown:                  # Perlmutter: one leader per node asked of the IRI
        assert job["resources"]["n_process_per_node"] == 1 and job["resources"]["n_node"] == 2
