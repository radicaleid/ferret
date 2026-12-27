"""The cvmfs: block (job format 32): old names still read, settings checked, the lines Ferret adds to
cvmfsexec's default.local for each cache mode, and jobs run here with a stand-in cvmfsexec in each
mode: where the work areas go and that they go away, the alien cache check, one mount per task with
its retries, the sweep of a killed job's areas on a shared root, --site-set and upkeep --cache.
Plan: claude/cvmfs-cache-modes-plan.md (project docs)."""
import copy
import os
import shutil
import time

import pytest
from helpers import (
    HOST_PATH,
    IMAGE,
    crux_site,
    fake_cvmfsexec,
    run_job,
    tar_names,
    test_site,
    workflow,
)

from ferret import adopt, cvmfs_alien
from ferret import cvmfs_config as C


def _run(tmp_path, site, script="#!/bin/bash\necho payload ran\n", *, env=None, **plan):
    """Plan and run one job here (presets none, the el9 stand-in image); returns (result, run dir)."""
    wf = workflow(tmp_path)
    (wf / "plain.sh").write_text(script)
    jobs, _ = adopt.plan(wf / "plain.sh", [], site, presets=["none"], container=adopt.Container(IMAGE), **plan)
    res = run_job(adopt.write(jobs[0], tmp_path / "b"), tmp_path, rank=0,
                  extra_env={"HOME": str(tmp_path), "PBS_JOBID": "1234.crux", **(env or {})})
    return res, tmp_path / "run0"


def _alien_cache(path):
    """A folder laid out as an alien cache (what `ferret cvmfs alien setup` makes)."""
    (path / "txn").mkdir(parents=True)
    for i in range(256):
        (path / f"{i:02x}").mkdir()
    return path


# ---- settings -----------------------------------------------------------------------------------------

def test_old_software_names_still_work_with_one_warning(tmp_path, capsys):
    """software.cvmfsexec_exe & co in user/config.yaml land in cvmfs.*, with one warning naming the file."""
    from ferret import configs
    (configs.user_dir() / "config.yaml").write_text(
        "sites:\n  crux:\n    software:\n      image: /i.sif\n      cvmfsexec_exe: /old/cvmfsexec\n"
        "      cvmfs_repos: [atlas.cern.ch]\n      cvmfs_cache: /lus/x/cache\n      cvmfs_cache_follow_globusiri: false\n")
    site = test_site("crux")
    err = capsys.readouterr().err
    assert site["cvmfs"]["exe"] == "/old/cvmfsexec" and site["cvmfs"]["repos"] == ["atlas.cern.ch"]
    assert site["cvmfs"]["cache"]["lustre_root"] == "/lus/x/cache" and "cvmfsexec_exe" not in site["software"]
    assert "software.cvmfsexec_exe in " in err and "config.yaml" in err and "is now cvmfs.exe" in err
    test_site("crux")
    assert "is now cvmfs.exe" not in capsys.readouterr().err                # once per file


def test_settings_are_checked_and_name_the_key():
    site = copy.deepcopy(test_site("crux"))
    cfg = C.resolve(site)
    assert (cfg["cache"]["mode"], cfg["cache"]["base"], cfg["cache"]["quota_mb"]) == ("node", "job_tmp", None)
    # no CVMFS server named in the shipped profile (servers change; the user config sets one)
    assert cfg["server_url"] is None and cfg["http_proxy"] == "http://proxy.alcf.anl.gov:3128"
    bad = [({"cache": {"mode": "disk"}}, "cvmfs.cache.mode is one of node, task, alien"),
           ({"cache": {"base": "scratch"}}, "cvmfs.cache.base is one of"),
           ({"cache": {"quota_mb": "4GB"}}, "quota_mb is a number of MB"),
           ({"client": {"CVMFS_QUOTA_LIMIT": 9}}, "set by Ferret for the cache mode"),
           ({"client": {"timeout": 9}}, "look like CVMFS_"),
           ({"cache": {"mode": "alien"}}, "needs cvmfs.cache.alien.caches"),
           ({"cache": {"mode": "alien", "alien": {"caches": {"a": "/x"}, "use": "b"}}}, "set it to one of a"),
           ({"cache": {"mode": "alien", "alien": {"caches": {"a": "/x"}, "use": "a", "lower": "a", "write": True}}},
            "names another cache"),
           ({"cache": {"mode": "alien", "alien": {"caches": {"a": "/x", "b": "/y"}, "use": "a", "lower": "b"}}},
            "lower needs write: true"),
           ({"cache": {"mode": "alien", "alien": {"caches": {"a": "rel"}, "use": "a"}}}, "must be an absolute path"),
           ({"task_mount_retries": -1}, "0 or more"),
           # in a shared work-area root (base lustre or a path), the alien cache can't be the root itself
           # (a trailing slash doesn't hide it) nor inside a job-number folder, which the sweep removes
           ({"cache": {"mode": "alien", "base": "lustre", "lustre_root": "/lus/w/cvmfsexec_cache",
                       "alien": {"caches": {"t": "/lus/w/cvmfsexec_cache/"}, "use": "t"}}},
            r"is the shared work-area root .* /lus/w/cvmfsexec_cache/cvmfs_alien_t or /lus/w/cvmfs_alien_t, "
            r"then run `ferret cvmfs alien setup --cache t`"),
           ({"cache": {"mode": "alien", "base": "/lus/w/areas",
                       "alien": {"caches": {"t": "/lus/w/areas/12345/a"}, "use": "t"}}}, "inside a job-number folder")]
    for change, msg in bad:
        s = copy.deepcopy(site)
        for k, v in change.items():
            s["cvmfs"][k] = {**s["cvmfs"].get(k, {}), **v} if isinstance(v, dict) else v
        with pytest.raises(C.CvmfsSettingError, match=msg):
            C.resolve(s)
    ok = copy.deepcopy(site)                                       # a folder beside the root is fine
    ok["cvmfs"]["cache"].update(mode="alien", base="lustre", lustre_root="/lus/w/cvmfsexec_cache",
                                alien={"caches": {"t": "/lus/w/cvmfs_alien_t/"}, "use": "t"})
    assert C.resolve(ok)["alien"]["dir"] == "/lus/w/cvmfs_alien_t"
    # ... and so is a named folder inside the root (the sweep takes only numbered ones), or any folder
    # when the work areas are per job (job_tmp) or nothing is mounted
    ok["cvmfs"]["cache"]["alien"]["caches"]["t"] = "/lus/w/cvmfsexec_cache/cvmfs_alien_t"
    assert C.resolve(ok)["alien"]["dir"].startswith("/lus/w/cvmfsexec_cache/")
    ok["cvmfs"]["cache"]["alien"]["caches"]["t"] = "/lus/w/cvmfsexec_cache"
    ok["cvmfs"]["cache"]["base"] = "job_tmp"
    assert C.resolve(ok)["alien"]["dir"] == "/lus/w/cvmfsexec_cache"
    ok["cvmfs"]["cache"]["base"] = "lustre"
    ok["cvmfs"]["mount"] = "none"
    assert not C.resolve(ok)["mounting"]
    # the per-user default root is shell text (expanded on the node): the check compares it with
    # this user's name in it, so an alien cache at the default root is still caught
    import getpass
    at_default = copy.deepcopy(site)
    at_default["cvmfs"]["cache"].update(mode="alien", base="lustre", lustre_root=C.DEFAULT_LUSTRE_ROOT,
                                        alien={"caches": {"t": f"/tmp/ferret_cvmfsexec-{getpass.getuser()}"},
                                               "use": "t"})
    with pytest.raises(C.CvmfsSettingError, match="is the shared work-area root"):
        C.resolve(at_default)


def test_the_default_local_lines_for_each_mode():
    """Server and proxy first, then the cache mode's lines, then cvmfs.client; ${area_cfg} stays for the shell."""
    site = copy.deepcopy(test_site("crux"))
    site["cvmfs"]["client"] = {"CVMFS_TIMEOUT": 10, "CVMFS_DEBUGLOG": "$HOME/x"}
    site["cvmfs"]["server_url"] = "http://cvmfs-s1goc.opensciencegrid.org:8000/cvmfs/@fqrn@"
    node = C.local_lines(C.resolve(site))
    assert node[1:4] == ["CVMFS_SERVER_URL='http://cvmfs-s1goc.opensciencegrid.org:8000/cvmfs/@fqrn@'",
                         "CVMFS_HTTP_PROXY='http://proxy.alcf.anl.gov:3128'", 'CVMFS_CACHE_BASE="${area_cfg}/cache"']
    # ... and for each repository (config.d/<repo>.local, read last); without a server, the proxy only
    assert C.repo_lines(C.resolve(site))[1:] == ["CVMFS_SERVER_URL='http://cvmfs-s1goc.opensciencegrid.org:8000/cvmfs/@fqrn@'", "CVMFS_HTTP_PROXY='http://proxy.alcf.anl.gov:3128'"]
    assert C.repo_lines(C.resolve({**site, "cvmfs": {**site["cvmfs"], "server_url": None}}))[1:] == \
        ["CVMFS_HTTP_PROXY='http://proxy.alcf.anl.gov:3128'"]
    assert C.repo_lines(C.resolve({**site, "cvmfs": {**site["cvmfs"], "server_url": None, "http_proxy": None}})) == []
    assert not any(line.startswith("CVMFS_QUOTA_LIMIT") for line in node)       # CVMFS's default size
    assert node[-2:] == ["CVMFS_TIMEOUT='10'", "CVMFS_DEBUGLOG='\\$HOME/x'"]       # $ stays literal
    site["cvmfs"]["cache"]["quota_mb"] = 8000
    assert "CVMFS_QUOTA_LIMIT='8000'" in C.local_lines(C.resolve(site))
    alien = site["cvmfs"]["cache"]["alien"]
    site["cvmfs"]["cache"]["mode"] = "alien"
    alien.update(caches={"production": "/lus/p/alien", "test": "/lus/me/alien"}, use="test", write=True)
    lines = C.local_lines(C.resolve(site))
    assert {"CVMFS_ALIEN_CACHE='/lus/me/alien'", "CVMFS_QUOTA_LIMIT='-1'", "CVMFS_SHARED_CACHE='no'",
            'CVMFS_WORKSPACE="${area_cfg}/workspace"'} <= set(lines)
    alien["lower"] = "production"                                 # the test cache over production's, read-only
    lines = C.local_lines(C.resolve(site))
    assert {"CVMFS_CACHE_ferret_TYPE='tiered'", "CVMFS_CACHE_ferret_LOWER_READONLY='yes'",
            "CVMFS_CACHE_use_ALIEN='/lus/me/alien'", "CVMFS_CACHE_lower_ALIEN='/lus/p/alien'"} <= set(lines)
    alien.update(lower=None, write=False, use="production", upper_quota_mb=4000)   # read-only, a node cache in front
    lines = C.local_lines(C.resolve(site))
    assert {"CVMFS_CACHE_ferret_UPPER='upper'", 'CVMFS_CACHE_upper_BASE="${area_cfg}/upper"',
            "CVMFS_CACHE_upper_QUOTA_LIMIT='4000'", "CVMFS_CACHE_alien_ALIEN='/lus/p/alien'",
            "CVMFS_CACHE_ferret_LOWER_READONLY='yes'"} <= set(lines)
    assert not any(line.startswith("CVMFS_ALIEN_CACHE") for line in lines)        # never written



def test_memory_settings_and_lines():
    """cvmfs.cache.memory (job format 34): MB or a share of RAM, checked; the RAM plugin alone, in front
    of the node/task disk cache, or in front of the alien cache (written or read-only)."""
    site = copy.deepcopy(test_site("crux"))
    cache = site["cvmfs"]["cache"]
    assert C.resolve(site)["cache"]["memory"] is None                            # off by default
    for size, msg in ((50, "at least 100"), ("4GB", "MB"), ("0%", "1% to 80%"), ("95%", "1% to 80%")):
        cache["memory"] = {"size": size}
        with pytest.raises(C.CvmfsSettingError, match=msg):
            C.resolve(site)
    cache["memory"] = {"size": "10%"}
    assert C.resolve(site)["cache"]["memory"] == {"size": "10%", "over_disk": False}
    ram = {"CVMFS_CACHE_ram_TYPE='external'",
           'CVMFS_CACHE_ram_CMDLINE="${area_cfg}/cache_ram.sh,${area_cfg}/cache_ram.conf"',
           'CVMFS_CACHE_ram_LOCATOR="unix=${sock}"'}
    lines = set(C.local_lines(C.resolve(site)))                                 # RAM only
    assert ram | {"CVMFS_CACHE_PRIMARY='ram'", 'CVMFS_WORKSPACE="${area_cfg}/workspace"'} <= lines
    assert 'CVMFS_CACHE_BASE="${area_cfg}/cache"' not in lines
    cache.update(memory={"size": 4000, "over_disk": True}, quota_mb=8000)       # RAM over the disk cache
    lines = set(C.local_lines(C.resolve(site)))
    assert ram | {"CVMFS_CACHE_ferret_UPPER='ram'", "CVMFS_CACHE_ferret_LOWER='disk'",
                  "CVMFS_CACHE_ferret_LOWER_READONLY='no'", 'CVMFS_CACHE_disk_BASE="${area_cfg}/cache"',
                  "CVMFS_CACHE_disk_QUOTA_LIMIT='8000'"} <= lines
    cache.update(mode="alien", memory={"size": 4000})                          # RAM over the alien cache
    cache["alien"].update(caches={"p": "/lus/p/alien", "t": "/lus/t/alien"}, use="t", write=True)
    lines = set(C.local_lines(C.resolve(site)))
    assert ram | {"CVMFS_CACHE_ferret_LOWER='alien'", "CVMFS_CACHE_alien_ALIEN='/lus/t/alien'",
                  "CVMFS_CACHE_ferret_LOWER_READONLY='no'"} <= lines              # write: true fills it
    assert not any(line.startswith(("CVMFS_ALIEN_CACHE", "CVMFS_CACHE_upper")) for line in lines)
    cache["alien"]["write"] = False
    assert "CVMFS_CACHE_ferret_LOWER_READONLY='yes'" in C.local_lines(C.resolve(site))
    assert any("memory: 4000 MB per node" in line for line in C.describe(C.resolve(site)))
    cache["alien"].update(write=True, lower="p")
    with pytest.raises(C.CvmfsSettingError, match="one tiered layer"):
        C.resolve(site)
    cache["alien"]["lower"] = None
    cache["memory"]["over_disk"] = True
    with pytest.raises(C.CvmfsSettingError, match="over_disk is for modes node and task"):
        C.resolve(site)


# ---- jobs ------------------------------------------------------------------------------------------------

def test_node_mode_in_the_scheduler_job_folder_and_it_goes_away(tmp_path):
    """Default: one cache per node, its work area in the scheduler's job folder
    (<job_tmp>/ferret_cvmfs/<job number>/node0-first); the default.local it used comes back; nothing stays."""
    site = crux_site(tmp_path)
    job_tmp = tmp_path / "pbs_job_tmp"
    job_tmp.mkdir()
    site["cvmfs"]["cache"].update(base="job_tmp", job_tmp_paths=[str(job_tmp)])
    res, run_dir = _run(tmp_path, site, '#!/bin/bash\necho "cache=$FERRET_CVMFS_CACHE_DIR"\n')
    assert res.returncode == 0, res.stderr
    assert f"cache={job_tmp}/ferret_cvmfs/1234/node0-first/cache" in res.stdout
    used = (run_dir / "cvmfsexec_logs" / "node0-first" / "default.local").read_text()
    assert used.startswith('CVMFS_HTTP_PROXY="auto;DIRECT"')                  # makedist's line, then Ferret's
    assert f'CVMFS_CACHE_BASE="{job_tmp}/ferret_cvmfs/1234/node0-first/cache"' in used
    assert "CVMFS_HTTP_PROXY='http://proxy.alcf.anl.gov:3128'" in used.split("added by Ferret")[1]
    assert "cvmfsexec_logs/node0-first/default.local" in tar_names(run_dir / "results.tgz")
    assert not (job_tmp / "ferret_cvmfs" / "1234").exists()                    # the work area is gone
    # no scheduler job folder on the node: the site's tmpdir instead, said in the log
    site["cvmfs"]["cache"]["job_tmp_paths"] = [str(tmp_path / "missing")]
    site["software"]["tmpdir"] = str(tmp_path / "node_tmp")
    res, _ = _run(tmp_path / "2", site, '#!/bin/bash\necho "cache=$FERRET_CVMFS_CACHE_DIR"\n')
    assert res.returncode == 0 and f"cache={tmp_path}/node_tmp/ferret_cvmfs/1234/node0-first/cache" in res.stdout
    assert "cvmfs: no scheduler job folder" in res.stderr


def test_alien_mode_checks_the_cache_and_writes_it_group_writable(tmp_path):
    """Mode alien: the cache in use must exist (txn/) and be writable with write: true, or the job stops
    (exit 89) before mounting; when it is, the mount uses it (alien<N>-<try>) with umask 002."""
    site = crux_site(tmp_path)
    site["cvmfs"]["cache"].update(mode="alien")
    site["cvmfs"]["cache"]["alien"].update(caches={"test": str(tmp_path / "alien_test")}, use="test", write=True)
    res, _ = _run(tmp_path, site)
    assert res.returncode == 89, res.stderr
    assert f"the alien cache 'test' ({tmp_path}/alien_test) does not exist; run: ferret cvmfs alien setup --cache test" \
        in res.stderr and "payload ran" not in res.stdout
    (tmp_path / "alien_test").mkdir()                                          # a plain folder, never set up
    res, _ = _run(tmp_path / "1", site)
    assert res.returncode == 89 and "is not set up as an alien cache (no txn/ or 00..ff/)" in res.stderr
    (tmp_path / "alien_test").rmdir()
    _alien_cache(tmp_path / "alien_test")
    res, run_dir = _run(tmp_path / "2", site, '#!/bin/bash\necho "umask=$(umask) cache=[$FERRET_CVMFS_CACHE_DIR]"\n')
    assert res.returncode == 0, res.stderr
    assert "umask=0002 cache=[]" in res.stdout                                 # the shared cache isn't measured
    used = (run_dir / "cvmfsexec_logs" / "alien0-first" / "default.local").read_text()
    assert f"CVMFS_ALIEN_CACHE='{tmp_path}/alien_test'" in used and "CVMFS_SHARED_CACHE='no'" in used
    assert f"cvmfs: alien cache 'test' {tmp_path}/alien_test (write)" in res.stderr


def test_alien_mode_leaves_a_lease_on_each_cache_while_it_mounts(tmp_path):
    """Mode alien (job format 39): while the node mounts, it keeps a lease in each alien cache it uses
    (<cache>/.ferret/users/<run>.node<N>, the lower one too), refreshed every refresh_min; the lease
    goes when the mount ends. A cache where no lease can be left is a WARNING, not a failure."""
    site = crux_site(tmp_path)
    site["cvmfs"]["cache"].update(mode="alien")
    site["cvmfs"]["cache"]["alien"].update(caches={"test": str(tmp_path / "alien_test"), "prod": str(tmp_path / "alien_prod")},
                                           use="test", lower="prod", write=True,
                                           lease={"refresh_min": 1 / 60, "missed": 3})   # 1 s, for the test
    test, prod = _alien_cache(tmp_path / "alien_test"), _alien_cache(tmp_path / "alien_prod")
    payload = (f"#!/bin/bash\nls {test}/.ferret/users {prod}/.ferret/users\ncat {test}/.ferret/users/*\n"
               f"a=$(stat -c %Y {test}/.ferret/users/*); sleep 3; b=$(stat -c %Y {test}/.ferret/users/*)\n"
               'echo "refreshed=$(( b > a ))"\n')
    res, run_dir = _run(tmp_path, site, payload)
    assert res.returncode == 0, res.stderr
    name = f"{run_dir.name}.node0"
    assert res.stdout.count(name) >= 2                                          # in both caches
    assert "job=1234\n" in res.stdout and "access=write\n" in res.stdout and "stale_after_s=3\n" in res.stdout
    assert "refreshed=1" in res.stdout
    assert f"cvmfs: lease on the alien cache 'test': {test}/.ferret/users/{name}" in res.stderr
    assert not list((test / ".ferret" / "users").iterdir()) and not list((prod / ".ferret" / "users").iterdir())
    # no lease possible (here .ferret is a file): said, and the job runs as before
    for f in (test / ".ferret", prod / ".ferret"):
        shutil.rmtree(f)
        f.write_text("not a folder")
    res, _ = _run(tmp_path / "2", site)
    assert res.returncode == 0 and "payload ran" in res.stdout
    assert "WARNING: cannot leave a lease" in res.stderr and "its upkeep will not see this job" in res.stderr
    # leases off: none written
    (test / ".ferret").unlink()
    site["cvmfs"]["cache"]["alien"]["lease"] = {"refresh_min": 0}
    res, _ = _run(tmp_path / "3", site)
    assert res.returncode == 0 and not (test / ".ferret").exists() and "cvmfs: lease" not in res.stderr


def test_lease_settings():
    assert C.lease_settings({}) == {"refresh_s": 300, "stale_after_s": 900}
    assert C.lease_settings({"lease": {"refresh_min": 2, "missed": 2}}) == {"refresh_s": 120, "stale_after_s": 240}
    assert C.lease_settings({"lease": {"refresh_min": 0}}) is None and C.lease_settings({"lease": False}) is None
    with pytest.raises(C.CvmfsSettingError, match="missed"):
        C.lease_settings({"lease": {"missed": 0}})
    with pytest.raises(C.CvmfsSettingError, match="refresh_min"):
        C.lease_settings({"lease": {"refresh_min": "often"}})


def test_task_mode_gives_each_task_its_own_mount_and_retries_only_when_set(tmp_path):
    """Mode task: each task mounts /cvmfs itself in <root>/<job>/task<T>-<try>, removed when it ends. A
    mount that fails is retried inside the container only with task_mount_retries > 0; else the task
    ends with 90 and the others carry on."""
    site = crux_site(tmp_path)
    site["cvmfs"]["cache"].update(mode="task", base=str(tmp_path / "areas"))
    script = '#!/bin/bash\necho "task $FERRET_TASK cache=$FERRET_CVMFS_CACHE_DIR"\n'
    res, run_dir = _run(tmp_path, site, script, sets=["resources.n_task_per_node=2"])
    assert res.returncode == 0, res.stderr
    log0, log1 = ((run_dir / f"task_{t}" / "script.log").read_text() for t in (0, 1))
    assert f"task 0 cache={tmp_path}/areas/1234/task0-0/cache" in log0
    assert f"task 1 cache={tmp_path}/areas/1234/task1-0/cache" in log1
    assert not (tmp_path / "areas" / "1234").exists() or not list((tmp_path / "areas" / "1234").iterdir())
    # a cvmfsexec whose first mount on each task fails (exit 16), the second works
    flaky = tmp_path / "flaky_cvmfsexec"
    flaky.write_text('#!/bin/bash\nHERE=$(cd "$(dirname "$0")" && pwd)\n'
                     '[ "$1" = -v ] && { mkdir -p "$HERE/.cvmfsexec/dist/etc/cvmfs"; touch "$HERE/.cvmfsexec/dist/etc/cvmfs/default.local"; echo 4.51; exit 0; }\n'
                     'mark="$(dirname "$HERE")/failed.$FERRET_TASK"\n'
                     '[ -e "$mark" ] || { touch "$mark"; exit 16; }\n'
                     'while [ $# -gt 0 ] && [ "$1" != "--" ]; do shift; done; shift; exec "$@"\n')
    flaky.chmod(0o755)
    site["cvmfs"]["exe"] = str(flaky)
    res, run_dir = _run(tmp_path / "2", site, script, sets=["resources.n_task_per_node=2"])
    assert res.returncode == 90, res.stderr                                    # no retries: both tasks end with 90
    assert "task 0: its own /cvmfs did not mount (try 1 of 1, exit 16)" in (run_dir / "task_0" / "script.log").read_text()
    for marks in (tmp_path / "areas" / "1234").glob("failed.*"):
        marks.unlink()
    site["cvmfs"]["task_mount_retries"] = 1
    res, run_dir = _run(tmp_path / "3", site, script, sets=["resources.n_task_per_node=2"])
    assert res.returncode == 0, res.stderr
    log1 = (run_dir / "task_1" / "script.log").read_text()
    assert "try 1 of 2" in log1 and "task 1 cache=" in log1                    # failed once, then ran


def test_a_shared_root_is_swept_of_ended_jobs_areas(tmp_path):
    """base lustre or a path: node 0 removes your own job folders there whose job the scheduler no longer
    knows (an hour old at least), only when it can ask the scheduler (its own job is known)."""
    site = crux_site(tmp_path)
    root = tmp_path / "shared_root"
    site["cvmfs"]["cache"]["base"] = str(root)
    for job in ("555", "777"):
        (root / job / "node0-first").mkdir(parents=True)
        old = time.time() - 7200
        os.utime(root / job, (old, old))
    (root / "888").mkdir()                                                    # recent: kept whatever
    qstat = tmp_path / "fakebin" / "qstat"                                     # 1234 (this job) and 777 are known
    qstat.write_text('#!/bin/bash\ncase "$1" in 1234|777) exit 0 ;; *) echo "Unknown Job Id $1" >&2; exit 1 ;; esac\n')
    qstat.chmod(0o755)
    res, _ = _run(tmp_path, site, env={"PATH": f"{tmp_path / 'fakebin'}:{HOST_PATH}"})
    assert res.returncode == 0, res.stderr
    assert not (root / "555").exists() and (root / "777").exists() and (root / "888").exists()
    assert f"cvmfs: removed the work areas of ended job 555 in {root}" in res.stderr


def test_site_set_changes_a_setting_for_one_command(tmp_path, capsys):
    """--site-set KEY=VALUE (YAML value) changes the site profile for that command; adopt show says how
    /cvmfs will be mounted; an unknown key is refused."""
    from ferret import cli
    wf = workflow(tmp_path)
    (wf / "plain.sh").write_text("#!/bin/bash\necho hi\n")
    assert cli.main(["--site", "crux", "--site-set", "cvmfs.cache.mode=task", "--site-set", "cvmfs.cache.quota_mb=8000",
                     "adopt", "show", "--set", "resources.n_task_per_node=4", str(wf / "plain.sh")]) == 0
    out = capsys.readouterr()
    assert "site settings for this command: cvmfs.cache.mode=task, cvmfs.cache.quota_mb=8000" in out.err
    assert "cvmfs: cache: one per task in job_tmp, quota 8000 MB; up to 4 x 8000 MB per node" in out.out + out.err
    with pytest.raises(SystemExit, match="no such setting"):
        cli.main(["--site", "crux", "--site-set", "cvmfs.cache.mood=task", "adopt", "show", str(wf / "plain.sh")])
    # also after the command, as typed on Crux (2026-12-05), joined to the ones before it in order
    assert cli.main(["--site", "crux", "--site-set", "cvmfs.cache.mode=task", "adopt", "show",
                     "--site-set", "cvmfs.cache.quota_mb=6000", str(wf / "plain.sh")]) == 0
    assert "site settings for this command: cvmfs.cache.mode=task, cvmfs.cache.quota_mb=6000" in capsys.readouterr().err
    from ferret.cli.parser import (  # nested commands take it too
        build_parser,
        merge_after,
    )
    args = merge_after(build_parser().parse_args(["--site-set", "a.b=1", "cvmfs", "alien", "check",
                                                  "--site-set", "c.d=2"]))
    assert args.site_set == ["a.b=1", "c.d=2"]


def test_upkeep_works_on_a_named_cache(tmp_path):
    """`cvmfs alien ... --cache NAME` picks caches[NAME]; without it, the one in use; an unknown name is refused."""
    site = copy.deepcopy(test_site("crux"))
    site["cvmfs"]["cache"]["alien"].update(caches={"production": "/lus/p/alien", "test": "/lus/me/alien"}, use="production")
    assert cvmfs_alien.resolve(site, "check").dir == "/lus/p/alien"
    up = cvmfs_alien.resolve(site, "check", cache="test")
    assert up.dir == "/lus/me/alien" and "(cache test)" in up.sources["dir"]
    with pytest.raises(cvmfs_alien.AlienError, match="no alien cache named 'prod' .*have: production, test"):
        cvmfs_alien.resolve(site, "check", cache="prod")


def test_discovery_times_the_configured_server_first():
    from ferret import record
    facts = record._cvmfs_facts(test_site("crux"))                      # none named: the probe URLs only
    assert len(facts["probe_urls"]) == 3 and facts["count_root"] is None       # base job_tmp: nothing shared to count
    site = copy.deepcopy(test_site("crux"))
    site["cvmfs"]["server_url"] = "http://cvmfs-s1goc.opensciencegrid.org:8000/cvmfs/@fqrn@;http://other:8000/cvmfs/@fqrn@"   # a list: its first server
    facts = record._cvmfs_facts(site)
    assert facts["probe_urls"][0] == "http://cvmfs-s1goc.opensciencegrid.org:8000/cvmfs/atlas.cern.ch/.cvmfspublished"
    assert len(facts["probe_urls"]) == 4


def test_memory_mode_jobs_start_the_plugin_from_cvmfsexecs_dist(tmp_path):
    """Mode node in memory: the plugin's command line and socket point into the unpacked cvmfsexec and
    the work area; a long work-area path moves the socket to /tmp/ferret_cvmfs.<uid>.<job>/, which goes
    when the job ends; a cvmfsexec without the plugin stops the mount with a message naming the fix."""
    site = crux_site(tmp_path)
    site["cvmfs"]["cache"]["memory"] = {"size": "10%"}
    # the payload runs the launcher as CVMFS would: the plugin starts (here: prints its usage) with
    # dist's libraries, and its start is logged in cache_ram.stderr.log
    res, run_dir = _run(tmp_path, site, '#!/bin/bash\necho "cache=[$FERRET_CVMFS_CACHE_DIR]"\n'
                        '"$FERRET_CVMFS_WORK/cache_ram.sh"; cat "$FERRET_CVMFS_WORK/cache_ram.stderr.log"\n')
    assert res.returncode == 0, res.stderr
    assert "cache=[]" in res.stdout                                           # in RAM: no folder to measure
    assert "cvmfs_cache_ram <config file>" in res.stdout and " start: " in res.stdout
    used = (run_dir / "cvmfsexec_logs" / "node0-first" / "default.local").read_text()
    area = f"{tmp_path}/cache/1234/node0-first"
    assert f'CVMFS_CACHE_ram_CMDLINE="{area}/cache_ram.sh,' \
           f'{area}/cache_ram.conf"' in used
    # the socket is always under /tmp (job format 36), short or long work-area path alike
    assert f'CVMFS_CACHE_ram_LOCATOR="unix=/tmp/ferret_cvmfs.{os.getuid()}.1234/node0-first.sock"' in used
    # a long path: the socket goes to /tmp, and away with the job
    long_base = tmp_path / ("x" * 90)
    site["cvmfs"]["cache"]["base"] = str(long_base)
    res, run_dir = _run(tmp_path / "2", site, env={"PBS_JOBID": "98765.crux"})
    assert res.returncode == 0, res.stderr
    used = (run_dir / "cvmfsexec_logs" / "node0-first" / "default.local").read_text()
    assert f'CVMFS_CACHE_ram_LOCATOR="unix=/tmp/ferret_cvmfs.{os.getuid()}.98765/node0-first.sock"' in used
    assert not os.path.exists(f"/tmp/ferret_cvmfs.{os.getuid()}.98765")
    # a work area under /var (job_tmp on Crux: /var/tmp/pbs.<job>) is written /./var/... so that
    # cvmfsexec's mountrepo doesn't move it into its dist/ (Crux, 2026-12-05: the plugin never started)
    import tempfile
    var_base = tempfile.mkdtemp(prefix="ferret_test_", dir="/var/tmp")
    try:
        site["cvmfs"]["cache"]["base"] = var_base
        res, run_dir = _run(tmp_path / "var", site, env={"PBS_JOBID": "4242.crux"})
        assert res.returncode == 0, res.stderr
        used = (run_dir / "cvmfsexec_logs" / "node0-first" / "default.local").read_text()
        area = f"{var_base}/4242/node0-first"
        # a short work area under /var (Crux node mode, 2026-12-05: exactly 100 bytes): the socket isn't
        # there, where mountrepo would have moved the client's side of it into <dist>/var
        assert f'CVMFS_CACHE_ram_LOCATOR="unix=/tmp/ferret_cvmfs.{os.getuid()}.4242/node0-first.sock"' in used
        assert "unix=/var" not in used and "unix=/./var" not in used
        assert f'CVMFS_CACHE_ram_CMDLINE="/.{area}/cache_ram.sh,' \
               f'/.{area}/cache_ram.conf"' in used and f'CVMFS_WORKSPACE="/.{area}/workspace"' in used
    finally:
        shutil.rmtree(var_base, ignore_errors=True)
        site["cvmfs"]["cache"]["base"] = str(long_base)
    # a plugin that can't run in the image (Crux, 2026-12-05: error 9 at every mount) is named before mounting
    fake_cvmfsexec(site["cvmfs"]["exe"], ram_plugin="broken")
    res, _ = _run(tmp_path / "4", site)
    assert res.returncode != 0 and "CVMFS's in-memory cache plugin does not run in this image" in res.stderr
    assert "error while loading shared libraries: libfoo.so.1" in res.stderr and "payload ran" not in res.stdout
    # no plugin in this cvmfsexec
    fake_cvmfsexec(site["cvmfs"]["exe"], ram_plugin=False)
    res, _ = _run(tmp_path / "3", site)
    assert res.returncode != 0 and "this cvmfsexec has no in-memory cache plugin" in res.stderr
    assert "payload ran" not in res.stdout


def test_mount_none_runs_in_the_image_without_cvmfs(tmp_path):
    """cvmfs.mount: none (--site-set cvmfs.mount=none): the job runs in its image with no cvmfsexec at
    all, e.g. the job that builds a new cvmfsexec; required settings stay as they are."""
    site = crux_site(tmp_path)
    site["cvmfs"]["mount"] = "none"
    cv = C.resolve(site)
    assert cv["exe"] is None and cv["mount"] is None and not cv["mounting"]
    assert C.resolve(test_site("perlmutter"))["mounting"]                     # null: as before
    res, run_dir = _run(tmp_path, site, '#!/bin/bash\necho "payload ran; cvmfs=[$(ls /cvmfs 2>/dev/null)]"\n')
    assert res.returncode == 0, res.stderr
    assert "payload ran" in res.stdout
    assert "no /cvmfs in the image (cvmfs.mount: none)" in res.stderr
    assert "with cvmfsexec" not in res.stderr
    assert not (tmp_path / "cache" / "1234").exists() or not any((tmp_path / "cache" / "1234").iterdir())


def test_a_mount_that_never_starts_the_script_is_stopped(tmp_path):
    """cvmfs.mount_timeout_s (job format 36; Crux, 2026-12-05: a client retried a socket it could never
    reach for 50 minutes, until the walltime): a try that hasn't started the script after the limit is
    stopped, and the job ends with 88 when no try started it."""
    import time
    site = crux_site(tmp_path)
    site["cvmfs"].update(mount_timeout_s=5, mount_retries=[])
    fake_cvmfsexec(site["cvmfs"]["exe"], mount_hang="FERRET_TEST_HANG")
    start = time.time()
    res, _ = _run(tmp_path, site, env={"FERRET_TEST_HANG": "1"})
    assert time.time() - start < 60, "the try was not stopped"
    assert res.returncode == 88, res.stderr
    assert "/cvmfs had not started the script after 5 s (cvmfs.mount_timeout_s): this try is stopped" in res.stderr
    assert "payload ran" not in res.stdout
    with pytest.raises(C.CvmfsSettingError, match="0 \\(no limit\\) or more"):
        C.resolve({**site, "cvmfs": {**site["cvmfs"], "mount_timeout_s": -1}})
    # a mount that works is not affected by the limit
    fake_cvmfsexec(site["cvmfs"]["exe"])
    res, _ = _run(tmp_path / "ok", site, '#!/bin/bash\nsleep 8; echo payload ran\n')
    assert res.returncode == 0 and "payload ran" in res.stdout, res.stderr



def test_the_configured_server_is_written_for_every_repository(tmp_path):
    """cvmfs.server_url from the config (job format 38; Crux, 2026-12-05: the OSG config files set
    CVMFS_SERVER_URL again after default.local, so the server there was never used): each repository
    gets config.d/<repo>.local with the server and proxy, which CVMFS reads last. Kept in cvmfsexec_logs/."""
    site = crux_site(tmp_path)
    site["cvmfs"]["server_url"] = "http://cvmfs-s1goc.opensciencegrid.org:8000/cvmfs/@fqrn@"
    res, run_dir = _run(tmp_path, site)
    assert res.returncode == 0, res.stderr
    kept = run_dir / "cvmfsexec_logs" / "node0-first" / "config.d"
    for repo in site["cvmfs"]["repos"]:
        text = (kept / f"{repo}.local").read_text()
        assert "CVMFS_SERVER_URL='http://cvmfs-s1goc.opensciencegrid.org:8000/cvmfs/@fqrn@'" in text and "CVMFS_HTTP_PROXY='http://proxy.alcf.anl.gov:3128'" in text
