"""Discovering a site: the native discovery job (PBS, Slurm parsing), overrides merged into
the profile, `site discover` keeping the GlobusIRI overlay."""
import copy
import http.server
import json
import os
import subprocess
import urllib.parse
from pathlib import Path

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
                                  "storage": {"inode_quota": 1000000}, "node": {"smt": 2},
                                  "cvmfs": {"cvmfsexec_ram_plugin": False, "cvmfsexec_checked": "/x/cvmfsexec",
                                            "exe": "/not/a/discovered/setting"}}))
    s = load_site("crux")
    assert s["queues"]["debug"]["max_walltime_min"] == 60 and "nosuch" not in s["queues"]
    assert s["storage"]["inode_quota"] == 1000000 and s["node"]["smt"] == 2
    assert s["cvmfs"]["cvmfsexec_ram_plugin"] is False and s["cvmfs"]["cvmfsexec_checked"] == "/x/cvmfsexec"
    assert s["cvmfs"]["exe"] != "/not/a/discovered/setting"                 # only discovery's own facts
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


@pytest.mark.parametrize("ram_plugin", [True, False])
def test_discovery_records_smt_and_the_cvmfsexec_ram_plugin(tmp_path, ram_plugin):
    """Two facts discovery recorded nowhere before: the hardware threads per core (node.smt in the
    overrides) and whether the site's cvmfsexec has CVMFS's in-memory cache plugin (unpacked in a
    scratch folder with `cvmfsexec -v`, then removed); with memory on, adopt warns when it has none."""
    from helpers import fake_cvmfsexec

    from ferret import cvmfs_config as C
    from ferret import record as R
    site = crux_site(tmp_path, tmpdir=str(tmp_path / "node_tmp"))
    fake_cvmfsexec(site["cvmfs"]["exe"], ram_plugin=ram_plugin)
    (tmp_path / "scratch").mkdir()
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / R.SCRIPT).write_text(R.collectors(site, "discovery-crux"))
    res = subprocess.run(["bash", "-c", f". ./{R.SCRIPT} && cvmfsexec_plugins"], cwd=tmp_path / "run",
                         capture_output=True, text=True, timeout=60,
                         env={"PATH": "/usr/bin:/bin", "TMPDIR": str(tmp_path / "scratch"), "HOME": str(tmp_path),
                              "FERRET_RUN_DIR": str(tmp_path / "run")})
    assert res.returncode == 0, res.stderr
    assert not list((tmp_path / "scratch").iterdir())                      # the unpacked copy is gone
    cx = discovery.cvmfsexec_facts(res.stdout)
    assert cx["exe"] == site["cvmfs"]["exe"] and cx["exists"] and cx["unpack"] == "ok" and cx["version"] == "4.51"
    assert cx["ram_plugin"] is ram_plugin and cx["plugins"] == (["cvmfs_cache_ram"] if ram_plugin else [])
    # parsed with the node's lscpu and SMT setting, and into the overrides
    info = tmp_path / "rec" / "jobinfo"
    (info / "discovery").mkdir(parents=True)
    (info / "discovery" / "cvmfsexec.txt").write_text(res.stdout)
    (info / "discovery" / "cpu_settings.txt").write_text("smt=1\n")
    (info / "nodes").mkdir()
    (info / "nodes" / "x1000c0s0b0n0.txt").write_text(
        "=== lscpu.txt ===\nSocket(s): 2\nCore(s) per socket: 64\nThread(s) per core: 2\nCPU(s): 256\n")
    facts = discovery.parse(tmp_path / "rec", site)
    assert facts["smt_threads_per_core"] == 2 and facts["cvmfsexec_ram_plugin"] is ram_plugin
    o = facts["site_overrides"]
    assert o["node"]["smt"] == 2 and o["node"]["cores"] == 128
    assert o["cvmfs"] == {"cvmfsexec_ram_plugin": ram_plugin, "cvmfsexec_checked": site["cvmfs"]["exe"]}
    md = discovery.to_markdown(facts)
    assert "- SMT: 2 hardware thread(s) per core" in md and "## cvmfsexec" in md
    assert ("in-memory cache plugin (cvmfs_cache_ram): yes" in md) is ram_plugin
    # what the profile then says: a warning only when memory is on, the plugin is missing, same file
    merged = copy.deepcopy(site)
    merged["cvmfs"].update(o["cvmfs"])
    merged["cvmfs"]["cache"]["memory"] = {"size": 4000}
    lines = C.describe(C.resolve(merged))
    assert any(line.startswith("WARNING: site discovery found no in-memory cache plugin") for line in lines) \
        is (not ram_plugin)
    merged["cvmfs"]["exe"] = str(tmp_path / "a_newer_cvmfsexec")            # since replaced: not known
    assert C.resolve(merged)["ram_plugin_found"] is None


def test_a_site_without_cvmfsexec(tmp_path):
    """Perlmutter (the node's own /cvmfs, no cvmfs.exe): the collector says so, the fact stays null,
    no cvmfs override is written; SMT comes from lscpu as anywhere."""
    from ferret import record as R
    site = copy.deepcopy(PM)
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / R.SCRIPT).write_text(R.collectors(site, "discovery-perlmutter"))
    res = subprocess.run(["bash", "-c", f". ./{R.SCRIPT} && cvmfsexec_plugins"], cwd=tmp_path / "run",
                         capture_output=True, text=True, timeout=60, check=False,
                         env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "FERRET_RUN_DIR": str(tmp_path / "run")})
    assert res.returncode == 0 and res.stdout.strip() == "configured=no", res.stdout + res.stderr
    info = tmp_path / "rec" / "jobinfo"
    (info / "discovery").mkdir(parents=True)
    (info / "discovery" / "cvmfsexec.txt").write_text(res.stdout)
    (info / "discovery" / "cpu_settings.txt").write_text("smt=1\n")
    (info / "nodes").mkdir()
    (info / "nodes" / "nid001.txt").write_text("=== lscpu.txt ===\nSocket(s): 2\nCore(s) per socket: 64\n"
                                               "Thread(s) per core: 2\n")
    facts = discovery.parse(tmp_path / "rec", site)
    assert facts["cvmfsexec"]["configured"] is False and facts["cvmfsexec"]["exe"] is None
    assert facts["cvmfsexec_ram_plugin"] is None and "cvmfs" not in facts["site_overrides"]
    assert facts["smt_threads_per_core"] == 2 and facts["site_overrides"]["node"]["smt"] == 2
    assert "the node's own /cvmfs" in discovery.to_markdown(facts)


def test_smt_off_and_unknown():
    assert discovery.smt_threads_per_core({"threads_per_core": 1}, {"smt": "0"}) == 1
    assert discovery.smt_threads_per_core({"threads_per_core": 2}, {"smt": "0"}) == 1     # forced off
    assert discovery.smt_threads_per_core({}, {"smt": "n/a"}) is None
    assert discovery.cvmfsexec_facts("exe=/x/cvmfsexec\nexists=yes size=10\nunpack=failed (tar:_bad_data)\n") \
        ["ram_plugin"] is None
    assert discovery.cvmfsexec_facts("") is None


def test_network_targets_come_from_the_sites_settings():
    """The Frontier server and proxy (first serverurl / proxyurl) and the CVMFS proxy (cvmfs.http_proxy,
    else network.proxy), as host and port; a missing setting is left out."""
    from ferret import record as R
    site = copy.deepcopy(load_site("crux"))
    site["network"]["frontier_server"] = ("(serverurl=http://v4f.example.org:6082/atlr)(serverurl=http://b.example.org/x)"
                                          "(proxyurl=http://proxy.example.org:3128)(failovertoserver=no)")
    site["network"]["proxy"] = "http://proxy.example.org:3128"
    t = {x["name"]: (x["host"], x["port"]) for x in R.network_targets(site)}
    assert t["frontier_server"] == ("v4f.example.org", 6082) and t["frontier_proxy"] == ("proxy.example.org", 3128)
    assert t["cvmfs_proxy"] == ("proxy.example.org", 3128)
    site["network"]["frontier_server"] = None
    site["cvmfs"]["http_proxy"] = "http://squid.example.org:8000|http://other:1;DIRECT"
    t = {x["name"]: (x["host"], x["port"]) for x in R.network_targets(site)}
    assert t == {"cvmfs_proxy": ("squid.example.org", 8000)}
    assert R.host_port("http://h/x") == ("h", 80) and R.host_port("not a url") is None


def test_network_ip_collector_measures_families_and_probes(tmp_path):
    """On the node: an address and a default route per family, then each service resolved per family
    and connected to (here a listener on this machine, and a port nobody listens on)."""
    import socket

    from ferret import record as R
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    open_port = listener.getsockname()[1]
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    closed_port = closed.getsockname()[1]
    closed.close()
    site = copy.deepcopy(load_site("crux"))
    site["network"]["frontier_server"] = (f"(serverurl=http://localhost:{open_port}/atlr)"
                                          f"(proxyurl=http://localhost:{closed_port})")
    (tmp_path / "run").mkdir()
    (tmp_path / "run" / R.SCRIPT).write_text(R.collectors(site, "discovery-crux"))
    try:
        res = subprocess.run(["bash", "-c", f". ./{R.SCRIPT} && network_ip"], cwd=tmp_path / "run", check=False,
                             capture_output=True, text=True, timeout=120,
                             env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "FERRET_RUN_DIR": str(tmp_path / "run")})
    finally:
        listener.close()
    assert res.returncode == 0, res.stderr
    n = discovery.network_ip_facts(res.stdout)
    if "ip_command=missing" not in res.stdout:
        assert isinstance(n["ipv4"], bool) and isinstance(n["ipv6_route"], bool)
    probes = {(p["name"], p["family"]): p for p in n["probes"]}
    server4, proxy4 = probes[("frontier_server", 4)], probes[("frontier_proxy", 4)]
    assert server4["resolves"] and server4["address"] == "127.0.0.1" and server4["connects"] is True
    assert proxy4["resolves"] and proxy4["connects"] is False
    assert {p["family"] for p in n["probes"]} == {4, 6}


def test_network_ip_facts_and_summary():
    text = ("family=4 address=yes route=yes\nfamily=6 address=no route=no\n"
            "probe name=frontier_server host=v4f.example.org port=6082 family=4 resolves=yes address=1.2.3.4 connects=no\n"
            "probe name=frontier_server host=v4f.example.org port=6082 family=6 resolves=yes address=2605:9a00::1 connects=no\n"
            "probe name=cvmfs_proxy host=p port=3128 family=6 resolves=no address=- connects=n/a\n")
    n = discovery.network_ip_facts(text)
    assert (n["ipv4"], n["ipv4_route"], n["ipv6"], n["ipv6_route"]) == (True, True, False, False)
    assert n["probes"][1] == {"name": "frontier_server", "host": "v4f.example.org", "port": 6082, "family": 6,
                              "resolves": True, "address": "2605:9a00::1", "connects": False}
    assert n["probes"][2]["address"] is None and n["probes"][2]["connects"] is None
    assert discovery.network_ip_facts("") is None
    md = "\n".join(discovery._network_ip_markdown({"network_ip": n}))
    assert "- IPv6: address **no**, default route **no**" in md and "no IPv6 here" in md
    assert "| frontier_server | v4f.example.org:6082 | IPv6 | yes | 2605:9a00::1 | **no** |" in md


def test_crux_queue_limits_from_qstat_Qf(tmp_path):
    """Crux's `qstat -Qf` (2026-12-16): per-user, per-project and all-users limits, the waiting-only
    limit of debug (queued_jobs_threshold), and a routing queue limited by its execution queue
    (workq-route says 184 nodes; its jobs run in workq, 176)."""
    from ferret import discovery as D
    d = tmp_path / "run" / "jobinfo" / "discovery"
    d.mkdir(parents=True)
    (d / "queues.txt").write_text((Path(__file__).parent / "fixtures" / "crux" / "qstat_Qf_2026-12-16.txt").read_text())
    q = D.queues(tmp_path / "run" / "jobinfo")
    debug, route, workq, pre = q["debug"], q["workq-route"], q["workq"], q["preemptable"]
    assert (debug["max_running_user"], debug["max_queued_user"], debug["max_nodes_all"]) == (1, 1, 8)
    assert (debug["min_walltime_min"], debug["max_walltime_min"], debug["min_nodes"], debug["max_nodes"]) == (5, 120, 1, 4)
    assert debug["max_running_project"] is None and debug["max_jobs_user"] is None
    assert (route["max_nodes"], route["route_own"]["max_nodes"], route["max_jobs_project"]) == (176, 184, 100)
    assert (route["max_walltime_min"], route["min_walltime_min"]) == (1440, 5)
    assert (workq["max_running_project"], workq["max_jobs_project"], workq["max_nodes"]) == (10, 20, 176)
    assert (pre["max_running_project"], pre["max_jobs_project"], pre["max_walltime_min"]) == (10, 20, 4320)
    assert all(q[n]["max_running_all"] is None for n in q)            # [o:...] only on debug's nodes
    o = D.overrides({"queues": q})["queues"]
    assert o["workq-route"]["max_nodes"] == 176 and o["workq-route"]["max_jobs_project"] == 100
    assert o["debug"]["max_nodes_all"] == 8 and o["debug"]["min_walltime_min"] == 5
    md = "\n".join(D.to_markdown({"queues": q}).splitlines()[:12])
    assert "| workq-route | True | 5-1440 | ≤176 (own: 184) | -/-/- | -/-/100 | - | workq | 0 |" in md
    assert "| debug | True | 5-120 | 1-4 | 1/1/- | -/-/- | 8 | - | 3 |" in md
    # a personal queue's [u:...] max_queued counts waiting AND running: all jobs, not waiting only
    assert D._limit("[u:PBS_GENERIC=100]", "u") == 100 and D._limit("10", "p") is None
