"""Discovering a site: the native discovery job (PBS, Slurm parsing), overrides merged into
the profile, `site discover` keeping the GlobusIRI overlay."""
import copy
import http.server
import json
import os
import subprocess
import urllib.parse

import pytest
import yaml
from helpers import (
    FAKE_PBS,
    FAKE_SLURM,
    RUN_AFTER_IMAGE,
    crux_site,
    run_command,
    test_site,
)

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


class _CvmfsServer(http.server.BaseHTTPRequestHandler):
    """A CVMFS server and an HTTP proxy in one: answers /cvmfs/<repo>/.cvmfspublished and the root
    catalog it names, whether asked directly or through it as a proxy (absolute URL); counts each."""
    CATALOG = "ab12cd34ef"
    seen: list = []

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path                  # absolute (proxy) or plain path
        self.seen.append(("proxy" if self.path.startswith("http") else "direct", path))
        if path.endswith("/.cvmfspublished"):
            body = f"C{self.CATALOG}\nRd41d8cd98f00b204e9800998ecf8427e\nSatlas.cern.ch\n".encode()
        elif path.endswith(f"/data/{self.CATALOG[:2]}/{self.CATALOG[2:]}C"):
            body = b"x" * 200_000
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def test_discovery_measures_local_storage_apptainer_and_the_cvmfs_download_path(tmp_path):
    """For tuning the CVMFS cache and the container (Crux, 2026-12-02: job start slow reading CVMFS):
    discovery records each node's own storage (type, size), the apptainer the jobs use (version,
    apptainer.conf, image start time) and how a CVMFS download goes through the proxy, without it,
    on the host and inside the image; discovery.json and the record's nodes summarize them."""
    import threading

    from ferret import record as R
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CvmfsServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        etc = tmp_path / "etc" / "apptainer"
        etc.mkdir(parents=True)
        (etc / "apptainer.conf").write_text("# comment\nallow net networks = bridge\n\nsessiondir max size = 64\n")
        stand_in = ('case "$1" in --version) echo "apptainer version 1.4.0";; '
                    f'buildcfg) echo "SYSCONFDIR={tmp_path}/etc";; *) {RUN_AFTER_IMAGE.replace(chr(10), "; ")} ;; esac\n')
        site = crux_site(tmp_path, stand_in, tmpdir=str(tmp_path / "node_tmp"),
                         cvmfs_probe_urls=[f"{base}/cvmfs/atlas.cern.ch/.cvmfspublished"])
        site["network"]["proxy"] = base
        site["cvmfs"]["server_url"] = f"{base}/cvmfs/@fqrn@"          # the pinned server: timed first
        info = tmp_path / "run" / ".ferret" / "jobinfo"
        (tmp_path / "run").mkdir()
        (tmp_path / "run" / R.SCRIPT).write_text(R.collectors(site, "discovery-crux"))
        res = subprocess.run(["bash", "-c", f'. ./{R.SCRIPT} && collect_node && collect_discovery'],
                             cwd=tmp_path / "run", capture_output=True, text=True, timeout=120,
                             env={"PATH": f"{tmp_path / 'fakebin'}:/usr/bin:/bin", "FERRET_RUN_DIR": str(tmp_path / "run"),
                                  "HOME": str(tmp_path), "USER": "auser", "FERRET_DISCOVERY_TIMEOUT": "60"})
    finally:
        server.shutdown()
    assert res.returncode == 0, res.stderr
    d = info / "discovery"
    # the node's own storage: one line per place, the tmpdir measured at its nearest existing parent
    storage = (d / "local_storage.txt").read_text()
    assert "path=/tmp type=" in storage and "path=/dev/shm type=" in storage
    assert f"path={tmp_path / 'node_tmp'} type=" in storage and "avail_kb=" in storage
    # the apptainer the jobs use, its settings, and the image starting twice
    apptainer = (d / "apptainer.txt").read_text()
    assert f"apptainer: {tmp_path / 'fakebin'}/apptainer" in apptainer and "version: apptainer version 1.4.0" in apptainer
    assert "  allow net networks = bridge\n  sessiondir max size = 64\n" in apptainer and "# comment" not in apptainer
    assert "start_image_1: " in apptainer and "start_image_2: " in apptainer and "(exit 0)" in apptainer
    # the download path: manifest and catalog, through the proxy and directly, on the host and in the image
    lines = (d / "cvmfs_download.txt").read_text().splitlines()
    tries = {(w, v, what): ln for ln in lines for w, v, what in
             [tuple(ln.split()[i].split("=")[1] for i in range(3))]}
    assert set(tries) == {(w, v, what) for w in ("host", "image") for v in ("proxy", "direct")
                          for what in ("manifest", "catalog")}, lines
    assert all(" code=200 " in ln for ln in lines), lines
    assert " bytes=200000 " in tries[("image", "proxy", "catalog")]
    assert ("proxy", "/cvmfs/atlas.cern.ch/data/ab/12cd34efC") in _CvmfsServer.seen   # it went through the proxy
    # summarized: discovery.json and the record's nodes
    facts = discovery.parse(tmp_path / "run" / ".ferret", site)
    assert facts["apptainer"]["version"] == "apptainer version 1.4.0"
    assert facts["apptainer"]["conf"]["allow net networks"] == "bridge"
    assert [s["exit"] for s in facts["apptainer"]["start_image_s"]] == [0, 0]
    assert facts["cvmfs_download"][0]["where"] == "host" and facts["cvmfs_download"][0]["code"] == 200
    assert any(p["path"] == "/tmp" and p["type"] for p in facts["local_storage"])
    md = discovery.to_markdown(facts)
    assert "## CVMFS download path" in md and "| image | proxy | catalog | 200 | 200000 |" in md
    assert "## The node's own storage" in md and "allow net networks = bridge" in md
    node = facts["hardware"]["local_storage"]
    assert any(p["path"] == "/dev/shm" and p["avail_kb"] is not None for p in node)
