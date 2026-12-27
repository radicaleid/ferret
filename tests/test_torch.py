"""The PyTorch example payload (examples/pytorch/train_fake_fashion_mnist.py) as a real Ferret job:
2 nodes x 2 tasks, each task training on an input file of its own.

It needs PyTorch in the Python that runs pytest, and is skipped without it. On Perlmutter:

    module load pytorch && pytest tests/test_torch.py

The nodes are run one after another here, as tests/helpers.run_nodes does for the other Perlmutter
tests; the job is the one Ferret would submit (no container, the site's own PyTorch)."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from helpers import HOST_PATH, run_nodes, test_site, workflow

from ferret import adopt

pytest.importorskip("torch", reason="needs PyTorch (on Perlmutter: module load pytorch)")

PAYLOAD = Path(__file__).resolve().parents[1] / "examples" / "pytorch" / "train_fake_fashion_mnist.py"
N_NODE, N_TASK_PER_NODE = 2, 2
N_TASK = N_NODE * N_TASK_PER_NODE

# A different input per task: its size and noise grow with the task number; its seed is 1234 + task.
INPUTS = {task: {"train_samples": 128 * (task + 1), "test_samples": 64, "noise": 0.5 + 0.25 * task}
          for task in range(N_TASK)}
TRAIN_ARGS = ["--data", "data_{task}.pt", "--epochs", "1", "--threads", "1", "--batch-size", "32"]


def _python_env() -> dict:
    """The job's environment, finding this Python (and its PyTorch) first, as `module load pytorch` would."""
    env = {"PATH": f"{Path(sys.executable).parent}:{HOST_PATH}"}
    for name in ("LD_LIBRARY_PATH", "PYTHONPATH", "PYTHONHOME"):     # what a module may have set
        if os.environ.get(name):
            env[name] = os.environ[name]
    return env


def _write_inputs(folder: Path) -> None:
    """data_<task>.pt for every task, written by the payload itself (--write-data)."""
    for task, made in INPUTS.items():
        subprocess.run([sys.executable, str(folder / PAYLOAD.name), "--write-data", str(folder / "data_{task}.pt"),
                        "--train-samples", str(made["train_samples"]), "--test-samples", str(made["test_samples"]),
                        "--noise", str(made["noise"])],
                       env={**os.environ, "FERRET_TASK": str(task)}, check=True, capture_output=True, timeout=120)


def test_torch_2x2_with_an_input_per_task(tmp_path):
    wf = workflow(tmp_path)
    shutil.copy(PAYLOAD, wf / PAYLOAD.name)
    (wf / PAYLOAD.name).chmod(0o755)
    _write_inputs(wf)
    jobs, _ = adopt.plan(wf / PAYLOAD.name, TRAIN_ARGS, test_site("perlmutter"), presets=["none"],
                         container=adopt.Container("none"), placement=adopt.Placement(upload_dir=wf),
                         sets=[f"resources.n_node={N_NODE}", f"resources.n_task_per_node={N_TASK_PER_NODE}",
                               "resources.n_cpu_per_task=1"])
    assert len(jobs) == 1

    out = run_nodes(tmp_path, jobs[0], N_NODE, timeout=900, **_python_env())
    for node, res in out.items():
        assert res.returncode == 0, f"node {node}:\n{res.stdout[-3000:]}\n{res.stderr[-3000:]}"

    import json
    run_dir = tmp_path / "run0"
    for task, made in INPUTS.items():
        task_dir = run_dir / f"task_{task}"
        log = (task_dir / "script.log").read_text()
        assert f"Input: data_{task}.pt, {made['train_samples']} training" in log and "Done!" in log, log[-2000:]
        metrics = json.loads((task_dir / "work" / "metrics.json").read_text())
        # where it ran: node = task // tasks per node, its place on the node = task % tasks per node
        assert (metrics["task"], metrics["node"], metrics["local_task"]) == \
            (task, str(task // N_TASK_PER_NODE), str(task % N_TASK_PER_NODE))
        # what it read: its own file, as written for it
        assert metrics["input"]["path"] == f"data_{task}.pt"
        assert (metrics["input"]["train_samples"], metrics["input"]["test_samples"]) == \
            (made["train_samples"], made["test_samples"])
        assert metrics["input"]["made_with"] == {"seed": 1234 + task, "noise": made["noise"]}
        assert len(metrics["epochs"]) == 1 and 0.0 <= metrics["epochs"][0]["accuracy"] <= 1.0
        assert (task_dir / "work" / "model.pt").stat().st_size > 0
