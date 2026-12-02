"""Discovering a site: the native discovery job (PBS, Slurm parsing), overrides merged into
the profile, `site discover` keeping the GlobusIRI overlay."""
import copy
import json
import os
import subprocess

import pytest
import yaml
from helpers import FAKE_PBS, FAKE_SLURM, run_command, test_site

from ferret import discovery
from ferret.site import load_site

PM, CRUX = test_site("perlmutter"), test_site("crux")








PM = test_site("perlmutter")




def test_native_discovery_job_pbs(tmp_path):
    """Ferret's own discovery job (no planner): run its command under fake PBS, parse the result."""
    site = copy.deepcopy(CRUX)
    b = discovery.job_bundle(site, tmp_path / "disc")
    job = yaml.safe_load((b / "globusiri_job.yaml").read_text())
    assert job["resources"]["n_node"] == 1 and job["staging"]["https_stageout"]["files"] == ["jobrecord.tgz"]
    assert json.loads((b / "workflow_summary.json").read_text())["kind"] == "discovery"
    env = {"PATH": f"{FAKE_PBS}:/usr/bin:/bin", "PBS_JOBID": "380999.crux", "HOME": str(tmp_path),
           "USER": "auser", "FAKE_PBS_STIME": "1795000000"}
    res, run_dir = run_command(job, tmp_path, env)
    assert res.returncode == 0, res.stderr
    f = discovery.from_tgz(run_dir / "jobrecord.tgz", site)
    q = f["queues"]["debug"]
    assert (q["max_walltime_min"], q["max_nodes"], q["max_running_user"]) == (120, 4, 1)
    assert f["nodes"]["total"] == 7 and f["site_overrides"]["queues"]["debug"]["max_running_user"] == 1



def test_discovery_overrides_merge_into_the_profile(tmp_path, monkeypatch):
    from ferret.site import discovered_site_path
    dp = discovered_site_path("crux")
    dp.parent.mkdir(parents=True, exist_ok=True)
    dp.write_text(yaml.safe_dump({"queues": {"debug": {"max_walltime_min": 60}, "nosuch": {"max_nodes": 1}},
                                  "storage": {"inode_quota": 1000000}}))
    s = load_site("crux")
    assert s["queues"]["debug"]["max_walltime_min"] == 60 and "nosuch" not in s["queues"]
    assert s["storage"]["inode_quota"] == 1000000
    monkeypatch.setenv("FERRET_NO_DISCOVERED", "1")
    assert load_site("crux")["queues"]["debug"]["max_walltime_min"] != 60



def test_a_refused_discovery_submit_is_one_line_not_a_traceback(tmp_path, monkeypatch, capsys):
    from ferret import cli, discovery
    from ferret import submit as S
    monkeypatch.setattr(S, "submit", lambda bundle, **kw: {"run_id": "d-1", "failed_steps": {"submit": {}},
                                                            "message": "submit: HTTP 400"})
    monkeypatch.setenv("FERRET_BUNDLE_DIR", str(tmp_path / "bundles"))
    with pytest.raises(discovery.DiscoveryError, match="discovery job not submitted: submit: HTTP 400"):
        discovery.run(PM, tmp_path / "out")
    assert cli.main(["--site", "perlmutter", "site", "discover",
                     "--out", str(tmp_path / "out")]) == 1
    assert "discovery job not submitted" in capsys.readouterr().err



def test_site_discover_keeps_the_globusiri_overlay(monkeypatch, tmp_path):
    from ferret import cli, discovery
    from ferret.cli import site_cmd
    used = {}
    monkeypatch.setenv("FERRET_NO_DISCOVERED", "1")
    monkeypatch.setattr(site_cmd, "site_for", lambda args, **kw: used.setdefault("site", {"profile": "crux", "via": "_site"}))
    monkeypatch.setattr(discovery, "run", lambda site, out, **kw: used.setdefault("ran_with", site) and {})
    monkeypatch.setattr(discovery, "to_markdown", lambda facts: "")
    cli.main(["site", "discover", "--out", str(tmp_path)])
    assert used["ran_with"]["via"] == "_site"



def test_slurm_discovery_parsing(tmp_path):
    from ferret import discovery as D
    root = tmp_path / "run"
    d = root / "jobinfo" / "discovery"
    d.mkdir(parents=True)
    env = dict(os.environ, PATH=f"{FAKE_SLURM}:{os.environ['PATH']}")
    sh = lambda *a: subprocess.run(list(a), env=env, capture_output=True, text=True).stdout
    (d / "qos.txt").write_text(sh("sacctmgr", "-nP", "show", "qos", "format=Name,MaxWall,MaxJobsPU,MaxSubmitPU"))
    import gzip
    with gzip.open(d / "sinfo_nodes.gz", "wt") as f:
        f.write(sh("sinfo", "-N", "-h"))
    (d / "lustre_quota.txt").write_text("## lfs quota -u auser\nDisk quotas for usr auser (uid 1):\n"
                                        "     Filesystem  kbytes   quota   limit   grace   files   quota   limit   grace\n"
                                        "      /pscratch 1048576 21474836480 21474836480 - 123456 10000000 10000000 -\n")
    f = D.parse(root, PM)
    q = f["queues"]
    assert f["scheduler"] == "slurm"
    assert (q["debug"]["max_walltime_min"], q["debug"]["max_running_user"], q["debug"]["max_queued_user"]) == (30, 2, 3)
    assert q["regular"]["max_walltime_min"] == 2880 and q["preempt"]["max_nodes"] == 128
    assert f["nodes"]["total"] == 3 and f["nodes"]["ncpus"] == [256] and f["nodes"]["by_state"]["down"] == 1
    o = f["site_overrides"]
    assert o["queues"]["debug"]["max_running_user"] == 2 and o["storage"]["inode_quota"] == 10000000
