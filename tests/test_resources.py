"""Resource names (configs/resources/names.yaml, ferret.resources): Ferret's names where people type
and read them, GlobusIRI's in the job file, old names still read with a warning."""
import json

import yaml
from helpers import ended_run, test_site, workflow

from ferret import adopt
from ferret import resources as RN
from ferret.site import load_site

PM, CRUX = test_site("perlmutter"), test_site("crux")


def _plain(tmp_path, sets, **kw):
    payload = tmp_path / "test_MC16_ATLFAST3F_ACTSMT_ttbar.sh"
    payload.write_text("#!/bin/bash\necho payload\n")
    return adopt.plan(payload, [], PM, presets=["none"], sets=sets, **kw)[0][0]


PM = test_site("perlmutter")


def _plan(tmp_path, sets):
    tmp_path.mkdir(parents=True, exist_ok=True)
    wf = workflow(tmp_path)
    (wf / "s.sh").write_text("#!/bin/bash\n")
    jobs, _ = adopt.plan(wf / "s.sh", [], PM, presets=["none"], sets=sets)
    return jobs[0]


def test_shared_qos_gets_half_a_node_not_exclusive(tmp_path):
    """Perlmutter 2026-11-25: --set resources.queue=shared sent 256 CPUs, exclusive; sbatch refused it
    ("1.0 requested core-equivalents > 0.5") five times, after the upload."""
    a = _plain(tmp_path, ["resources.queue=shared"])
    r = a.job["resources"]
    assert (r["queue"], r["n_core_per_node"], r["exclusive_node_use"]) == ("shared", 128, False)
    assert not a.request.warnings
    assert any("queue shared: n_cpu_per_node=128" in n for n in a.request.notes)
    assert "exclusive_node_use=False" in "\n".join(adopt.describe(a))
    d = _plain(tmp_path, [])                                   # other queues keep the site defaults
    assert d.job["resources"]["n_core_per_node"] == 256 and "exclusive_node_use" not in d.job["resources"]


def test_queue_limits_are_checked_before_submitting(tmp_path):
    a = _plain(tmp_path, ["resources.queue=shared", "resources.n_cpu_per_node=256"])   # --set wins ...
    assert a.job["resources"]["n_core_per_node"] == 256
    assert any("0.5 of a node (128 of 256 CPUs); 256 CPUs requested" in w for w in a.request.warnings)
    a = _plain(tmp_path, ["resources.queue=shared", "resources.n_node=2"])
    assert any("not 2 nodes" in w for w in a.request.warnings)
    a = _plain(tmp_path, ["resources.walltime=2h"])                                       # debug: 30 min
    assert any("queue debug allows 30 min; 2h requested" in w for w in a.request.warnings)
    a = _plain(tmp_path, ["resources.queue=nosuch"])
    assert any("queue nosuch is not in the perlmutter profile" in w for w in a.request.warnings)



def test_queue_minimums_are_checked_too(tmp_path):
    """Crux's queues need at least 5 minutes (resources_min.walltime); debug at least 1 node."""
    wf = workflow(tmp_path)
    (wf / "plain.sh").write_text("#!/bin/bash\necho hi\n")
    jobs, _ = adopt.plan(wf / "plain.sh", [], test_site("crux"), sets=["resources.walltime=2m"])
    assert any("queue debug needs at least 5 min; 2m requested" in w for w in jobs[0].request.warnings)
    jobs, _ = adopt.plan(wf / "plain.sh", [], test_site("crux"), sets=["resources.walltime=10m"])
    assert not any("needs at least" in w for w in jobs[0].request.warnings)


def test_your_own_batch_script_sets_the_resources(tmp_path):
    """--batch FILE / a script with #SBATCH or #PBS lines: its resources are kept (Crux: select and
    walltime) and checked (Perlmutter: 256 CPUs on the shared QoS)."""
    qsub = tmp_path / "mine.qsub"
    qsub.write_text("#!/bin/bash\n#PBS -l select=2\n#PBS -l walltime=01:00:00\n\"$@\"\n")
    wf = workflow(tmp_path / "w")
    (wf / "plain.sh").write_text("#!/bin/bash\necho hi\n")
    jobs, _ = adopt.plan(wf / "plain.sh", [], test_site("crux"), batch_file=str(qsub))
    r = jobs[0].job["resources"]
    assert (r["n_node"], r["duration"]) == (2, "60m") and "mine.qsub" in jobs[0].job["inputs"]
    own = tmp_path / "mine.sbatch"
    own.write_text("#!/bin/bash\n#SBATCH -N 1\n#SBATCH -q shared\n#SBATCH -c 256\n#SBATCH -t 00:10:00\n"
                   "#SBATCH -C cpu\necho hi\n")
    jobs, _ = adopt.plan(own, [], PM, presets=["none"])
    r, req = jobs[0].job["resources"], jobs[0].request
    assert r["n_core_per_node"] == 256 and r["exclusive_node_use"] is False
    assert any("256 CPUs requested" in w for w in req.warnings)


def test_both_ways():
    gi = RN.to_globusiri({"n_node": 2, "n_task_per_node": 4, "n_cpu_per_node": 64, "walltime": "1h", "constraint": "cpu"})
    assert gi == {"n_node": 2, "n_process_per_node": 4, "n_core_per_node": 64, "duration": "1h", "constraint": "cpu"}
    assert RN.to_ferret(gi) == {"n_node": 2, "n_task_per_node": 4, "n_cpu_per_node": 64, "walltime": "1h", "constraint": "cpu"}


def test_ferret_resource_names(tmp_path, capsys, monkeypatch):
    """Ferret's resource names: --set lands in GlobusIRI's keys, n_cpu_per_task becomes CPUs per node,
        run.json shows Ferret's names."""
    base = tmp_path
    # ---- set with ferret names lands in globusiri keys
    tmp_path = base / "1"
    tmp_path.mkdir()
    a = _plan(tmp_path, ["resources.n_task_per_node=4", "resources.n_cpu_per_node=64", "resources.walltime=20m"])
    r = a.job["resources"]
    # a plain script on Perlmutter: the IRI starts one node leader, which starts the 4 tasks (job format 22)
    assert (r["n_process_per_node"], r["n_core_per_node"], r["duration"]) == (1, 64, "20m")
    assert a.request.tasks_per_node == 4
    assert "walltime" not in r and "n_task_per_node" not in r
    assert capsys.readouterr().err.count("old name") == 0
    shown = "\n".join(adopt.describe(a))
    assert "n_node=1 x n_task_per_node=4 (the IRI starts 1 leader per node), n_cpu_per_node=64, queue=debug, walltime=20m" in shown
    # ---- cpus per task becomes cpus per node
    tmp_path = base / "2"
    tmp_path.mkdir()
    r = _plan(tmp_path, ["resources.n_task_per_node=4", "resources.n_cpu_per_task=16"]).job["resources"]
    assert r["n_core_per_node"] == 64 and "n_cpu_per_task" not in r          # not a GlobusIRI key
    r = _plan(tmp_path / "2", ["resources.n_task_per_node=4", "resources.n_cpu_per_task=16",
                               "resources.n_cpu_per_node=128"]).job["resources"]
    assert r["n_core_per_node"] == 128                                       # given per node too: that wins
    # ---- run json shows ferret names
    tmp_path = base / "3"
    tmp_path.mkdir()
    from ferret import runinfo
    view = ended_run(tmp_path, monkeypatch)
    run = json.loads(runinfo.write(view).read_text())
    assert run["request"]["resources"]["walltime"] == "30m" and run["request"]["globusiri_resources"]["duration"] == "30m"


def test_old_resource_names(tmp_path, capsys, monkeypatch):
    """Old resource names still work with one warning; in a profile layer the warning names the file."""
    base = tmp_path
    # ---- old names still work with one warning
    tmp_path = base / "1"
    tmp_path.mkdir()
    a = _plan(tmp_path, ["resources.duration=25m", "resources.n_process_per_node=2"])
    assert (a.job["resources"]["duration"], a.request.tasks_per_node) == ("25m", 2)
    err = capsys.readouterr().err
    assert "resources.duration in --set is the old name; use resources.walltime" in err
    assert "resources.n_process_per_node in --set is the old name; use resources.n_task_per_node" in err
    # ---- old names in a profile layer name the file
    tmp_path = base / "2"
    tmp_path.mkdir()
    home = tmp_path / "home"
    monkeypatch.setenv("FERRET_HOME", str(home))
    (home / "user").mkdir(parents=True)
    (home / "user" / "config.yaml").write_text(yaml.safe_dump({"sites": {"perlmutter": {"batch": {"resources": {"n_core_per_node": 64}},
                                                                                        "queues": {"shared": {"resources": {"n_cpu_per_node": 32}}}}}}))
    site = load_site("perlmutter")
    assert site["batch"]["resources"]["n_core_per_node"] == 64 and site["queues"]["shared"]["resources"]["n_core_per_node"] == 32
    err = capsys.readouterr().err
    assert f"resources.n_core_per_node in {home / 'user' / 'config.yaml'} (sites.perlmutter) is the old name" in err
    assert err.count("old name") == 1                                       # the shipped profile uses the new names


