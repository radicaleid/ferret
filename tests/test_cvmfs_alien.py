"""The alien cache upkeep job (`ferret cvmfs alien setup | check | clean | report`): the job script
run here on a stand-in folder, its safety rules and lock, and the settings, bundle and report around it.
Plan: claude/cvmfs-cache-modes-plan.md, section 10."""
import gzip
import os
import subprocess
import time

import pytest
import yaml
from helpers import test_site

from ferret import configs, cvmfs_alien
from ferret.exitcodes import ALIEN

SCRIPT = configs.package_dir() / "templates" / cvmfs_alien.SCRIPT


def run_script(tmp_path, action, folder, bin_dir=None, **env):
    """Run the job script as the job does (ALIEN_* variables, in a run directory); returns
    (exit code, report dict, stderr). bin_dir: stand-in commands put first on PATH (e.g. lfs)."""
    rundir = tmp_path / "run"
    rundir.mkdir(exist_ok=True)
    path = f"{bin_dir}:{os.environ['PATH']}" if bin_dir else os.environ["PATH"]
    variables = {"PATH": path, "HOME": str(tmp_path / "home"), "ALIEN_ACTION": action,
                 "ALIEN_DIR": str(folder), **{f"ALIEN_{k.upper()}": str(v) for k, v in env.items()}}
    res = subprocess.run(["bash", str(SCRIPT)], cwd=rundir, env=variables, capture_output=True, text=True, timeout=120)
    return res.returncode, cvmfs_alien.parse_report((rundir / cvmfs_alien.REPORT).read_text()), res.stderr


def aged(path, *, minutes=0, days=0, atime_only=False):
    """Make a file look old: its mtime (and atime), or only its atime."""
    t = time.time() - minutes * 60 - days * 86400
    st = path.stat()
    os.utime(path, (t, st.st_mtime if atime_only else t))
    return path


@pytest.fixture
def area(tmp_path):
    """A project folder three levels deep, where the cache goes."""
    (tmp_path / "home").mkdir()
    a = tmp_path / "lus" / "proj" / "area"
    a.mkdir(parents=True)
    return a


def test_setup_makes_the_layout_group_writable_and_is_safe_to_repeat(tmp_path, area):
    """setup creates the folder and CVMFS's layout (00..ff, txn, quarantaine), group-writable with
    setgid, then checks it; a second setup changes nothing; an existing folder with other files, or
    a missing parent, is refused."""
    folder = area / "alien"
    code, rep, _ = run_script(tmp_path, "setup", folder)
    assert code == ALIEN.OK and rep["status"] == "ok", rep
    assert rep["setup_created_folders"] == 260 and rep["layout_hex_dirs"] == "256/256"   # + .ferret/users
    assert rep["mode"] == 2775 and rep["setgid"] == "yes" and rep["group_writable"] == "yes" and rep["write"] == "yes"
    assert (folder / "ff").is_dir() and (folder / "txn").is_dir() and (folder / "quarantaine").is_dir()
    assert not (folder / ".ferret" / "lock").exists()                         # the lock goes with the job
    code, rep, _ = run_script(tmp_path, "setup", folder)
    assert code == ALIEN.OK and rep["setup_created_folders"] == 0
    other = area / "data"
    other.mkdir()
    (other / "events.root").write_text("x")
    code, rep, _ = run_script(tmp_path, "setup", other)
    assert code == ALIEN.REFUSED and "holds other files (events.root" in rep["reason"]
    assert not (other / "00").exists()                                        # nothing changed
    code, rep, _ = run_script(tmp_path, "setup", area / "missing" / "alien")
    assert code == ALIEN.REFUSED and "parent folder" in rep["reason"]


def test_check_reports_what_matters_and_counts_on_request(tmp_path, area):
    """check: a missing folder is a problem (exit 4); for a cache it reports leftovers in txn/ and
    quarantaine/, the write test, whether access times are recorded, space; --count adds every object."""
    folder = area / "alien"
    code, rep, _ = run_script(tmp_path, "check", folder)
    assert code == ALIEN.PROBLEMS and rep["exists"] == "no" and "ferret cvmfs alien setup" in rep["reason"]
    run_script(tmp_path, "setup", folder)
    (folder / "txn" / "partial").write_text("p")                             # a killed job's partial download
    aged(folder / "txn" / "partial", minutes=300)
    (folder / "ab" / "cdef01").write_text("object")
    code, rep, _ = run_script(tmp_path, "check", folder, count=1)
    assert code == ALIEN.OK, rep
    assert rep["txn_files"] == 1 and rep["txn_oldest_min"] >= 299 and rep["quarantaine_files"] == 0
    assert rep["write"] == "yes" and rep["atime_updates"] in ("yes", "no") and rep["fs_avail_kb"] > 0
    assert rep["objects"] == 1 and rep["objects_bytes"] == 6 and rep["objects_used_within_1d"] == 1
    assert not list((folder / "txn").glob(".ferret_write_test.*"))           # the test file is gone
    code, rep, _ = run_script(tmp_path, "check", folder, write_test=0)
    assert "write" not in rep and "objects" not in rep


def test_clean_lists_by_default_and_removes_only_old_files_with_apply(tmp_path, area):
    """clean lists without --apply (nothing removed); with it, unlinks txn/ and quarantaine/ files
    older than --txn-age and, with --max-age, objects by atime (or mtime); never folders, never
    fresh files; writes .ferret/last_clean.txt and the list of what it removed."""
    folder = area / "alien"
    run_script(tmp_path, "setup", folder)
    for name, minutes in (("txn/old", 300), ("txn/new", 5), ("quarantaine/bad", 600)):
        (folder / name).write_text("12345")
        aged(folder / name, minutes=minutes)
    (folder / "ab" / "unused").write_text("x" * 10)
    aged(folder / "ab" / "unused", days=40, atime_only=True)                  # cached long ago, not used since
    (folder / "ab" / "used").write_text("y" * 10)
    aged(folder / "ab" / "used", days=40)
    os.utime(folder / "ab" / "used", (time.time(), (folder / "ab" / "used").stat().st_mtime))   # used just now
    code, rep, _ = run_script(tmp_path, "clean", folder, max_age_days=30)
    assert code == ALIEN.OK and rep["clean_apply"] == "no (list only)"
    assert (rep["clean_txn_files"], rep["clean_objects_files"], rep["clean_total_bytes"]) == (2, 1, 20)
    assert (folder / "txn" / "old").exists() and (folder / "ab" / "unused").exists()   # nothing removed
    listed = gzip.decompress((tmp_path / "run" / cvmfs_alien.CLEAN_LIST).read_bytes()).decode()
    assert "txn/old" in listed and "quarantaine/bad" in listed and "ab/unused" in listed and "txn/new" not in listed
    code, rep, _ = run_script(tmp_path, "clean", folder, max_age_days=30, apply=1)
    assert code == ALIEN.OK and rep["clean_apply"] == "yes" and rep["clean_total_files"] == 3
    assert sorted(p.name for p in (folder / "txn").iterdir()) == ["new"]
    assert not (folder / "quarantaine" / "bad").exists() and (folder / "quarantaine").is_dir()
    assert sorted(p.name for p in (folder / "ab").iterdir()) == ["used"]      # used recently: kept
    assert len([p for p in folder.iterdir() if len(p.name) == 2]) == 256      # layout untouched
    assert "clean_total_files=3" in (folder / ".ferret" / "last_clean.txt").read_text()
    # by mtime instead: 'used' was cached 40 days ago, so it goes
    code, rep, _ = run_script(tmp_path, "clean", folder, max_age_days=30, age_by="mtime", apply=1)
    assert rep["clean_objects_files"] == 1 and not (folder / "ab" / "used").exists()


def test_safety_rules_refuse_and_change_nothing(tmp_path, area):
    """Relative, shallow and home folders, and folders that are not alien caches, are refused (exit 2)
    before anything happens; a bad age setting too."""
    (area / "keep.txt").write_text("precious")
    for folder, why in (("relative/alien", "absolute path"), ("/lus", "less than three folders deep"),
                        (str(tmp_path / "home"), "home folder"), (str(area), "does not look like an alien cache")):
        code, rep, _ = run_script(tmp_path, "clean", folder, apply=1)
        assert code == ALIEN.REFUSED and why in rep["reason"], (folder, rep)
    assert (area / "keep.txt").read_text() == "precious"
    run_script(tmp_path, "setup", area / "alien")
    code, rep, _ = run_script(tmp_path, "clean", area / "alien", age_by="ctime")
    assert code == ALIEN.REFUSED and "atime or mtime" in rep["reason"]


def test_one_upkeep_job_at_a_time_and_a_stale_lock_is_taken_over(tmp_path, area):
    """A lock held by a running job stops setup and clean --apply (exit 3, nothing changed); one older
    than the walltime (a killed job's) is taken over and noted. Listing and check need no lock."""
    folder = area / "alien"
    run_script(tmp_path, "setup", folder)
    (folder / "txn" / "old").write_text("x")
    aged(folder / "txn" / "old", minutes=300)
    lock = folder / ".ferret" / "lock"
    lock.mkdir(parents=True)
    (lock / "info").write_text(f"job=1.crux\nhost=x\nuser=other\nstarted_epoch={int(time.time())}\naction=clean\n")
    code, rep, _ = run_script(tmp_path, "clean", folder, apply=1)
    assert code == ALIEN.LOCKED and "job=1.crux" in rep["reason"] and (folder / "txn" / "old").exists()
    assert run_script(tmp_path, "clean", folder)[0] == ALIEN.OK               # listing only: no lock needed
    assert run_script(tmp_path, "check", folder)[0] == ALIEN.OK
    (lock / "info").write_text(f"job=1.crux\nstarted_epoch={int(time.time()) - 7200}\n")
    code, rep, _ = run_script(tmp_path, "clean", folder, apply=1, lock_stale_s=3600)
    assert code == ALIEN.OK and "job=1.crux" in rep["lock_taken_over"] and not (folder / "txn" / "old").exists()
    assert not lock.exists()


def lease(folder, name, *, age_s=0, stale_after_s=900, job="7.crux", host="x1"):
    """A job's lease, as the job script writes it (time = last refresh)."""
    users = folder / ".ferret" / "users"
    users.mkdir(parents=True, exist_ok=True)
    f = users / name
    f.write_text(f"run=r\njob={job}\nnode=0\nhost={host}\nuser=other\ncache=test\naccess=write\n"
                 f"started_epoch={int(time.time())}\nrefresh_s=300\nstale_after_s={stale_after_s}\n")
    t = time.time() - age_s
    os.utime(f, (t, t))
    return f


def test_jobs_leases_stop_clean_apply_and_setup_but_not_listing(tmp_path, area):
    """A live lease (a job's node using the cache) makes clean --apply and setup refuse (exit 5, busy,
    nothing changed) and names it; list-only clean and check report it; a stale lease (a killed job)
    does not count and clean --apply removes it."""
    folder = area / "alien"
    run_script(tmp_path, "setup", folder)
    assert (folder / ".ferret" / "users").is_dir()
    (folder / "txn" / "old").write_text("x")
    aged(folder / "txn" / "old", minutes=300)
    live = lease(folder, "run1.node0", age_s=60)
    stale = lease(folder, "run0.node1", age_s=3600)
    code, rep, _ = run_script(tmp_path, "clean", folder, apply=1)
    assert code == ALIEN.BUSY and rep["status"] == "busy" and "run1.node0" in rep["reason"]
    assert (folder / "txn" / "old").exists() and stale.exists()               # nothing changed
    assert not (folder / ".ferret" / "lock").exists()                         # and the lock is given back
    assert run_script(tmp_path, "setup", folder, fix_perms=1)[0] == ALIEN.BUSY
    code, rep, _ = run_script(tmp_path, "check", folder)
    assert code == ALIEN.OK and rep["leases_live"] == 1 and rep["leases_stale"] == 1
    assert rep["lease.run1.node0"].startswith("live") and "job 7.crux" in rep["lease.run1.node0"]
    assert rep["lease.run0.node1"].startswith("stale")
    code, rep, _ = run_script(tmp_path, "clean", folder)                      # list only: never refused
    assert code == ALIEN.OK and rep["leases_live"] == 1
    live.unlink()                                                             # the job ended
    code, rep, _ = run_script(tmp_path, "clean", folder, apply=1)
    assert code == ALIEN.OK and rep["clean_stale_leases_removed"] == 1 and not stale.exists()
    assert not (folder / "txn" / "old").exists()


def test_wait_for_leases_to_end(tmp_path, area):
    """With ALIEN_WAIT the job waits (polling) for live leases to end, then cleans; still busy when
    they outlast the wait. A lease file without stale_after_s is judged by ALIEN_LEASE_STALE_S."""
    folder = area / "alien"
    run_script(tmp_path, "setup", folder)
    live = lease(folder, "run1.node0")
    gone = subprocess.Popen(["bash", "-c", f"sleep 2; rm -f {live}"])
    code, rep, _ = run_script(tmp_path, "clean", folder, apply=1, wait=1, wait_s=30, wait_poll_s=1)
    gone.wait()
    assert code == ALIEN.OK and rep["leases_live"] == 0 and 1 <= rep["waited_s"] <= 30
    lease(folder, "run2.node0")
    code, rep, _ = run_script(tmp_path, "clean", folder, apply=1, wait=1, wait_s=2, wait_poll_s=1)
    assert code == ALIEN.BUSY and rep["waited_s"] >= 2
    f = lease(folder, "run2.node0", age_s=120)
    f.write_text("run=r\n")                                                  # an older lease: no stale_after_s
    os.utime(f, (time.time() - 120, time.time() - 120))
    assert run_script(tmp_path, "clean", folder, apply=1, lease_stale_s=60)[0] == ALIEN.OK


def test_wait_settings_and_the_busy_verdict(tmp_path):
    """--wait [MIN] (default half the walltime) and the profile's lease settings reach the job; check
    takes no --wait; a busy report is exit 1 for the command."""
    site = test_site("crux")
    site["cvmfs"]["cache"]["alien"].update({"dir": "/lus/eagle/projects/p/alien", "lease": {"refresh_min": 2, "missed": 4}})
    up = cvmfs_alien.resolve(site, "clean", apply=True, wait=True, walltime="40m")
    env = up.env()
    assert env["ALIEN_WAIT"] == "1" and env["ALIEN_WAIT_S"] == "1200" and env["ALIEN_LEASE_STALE_S"] == "480"
    assert cvmfs_alien.resolve(site, "setup", wait=True, wait_min=5.0).env()["ALIEN_WAIT_S"] == "300"
    assert cvmfs_alien.resolve(site, "clean").env()["ALIEN_WAIT"] == "0"
    with pytest.raises(cvmfs_alien.AlienError, match="--wait"):
        cvmfs_alien.resolve(site, "check", wait=True)
    assert cvmfs_alien.exit_code({"status": "busy"}) == ALIEN.BUSY
    from ferret.cli.cvmfs_cmd import VERDICT_EXIT
    from ferret.exitcodes import CLI
    assert VERDICT_EXIT[ALIEN.BUSY] == CLI.FAILED
    md = cvmfs_alien.to_markdown({"action": "clean", "status": "busy", "leases_live": 1, "leases_stale": 0,
                                  "lease.r.node0": "live, refreshed 5 s ago; job 7, host x1, user u, write"})
    assert "1 live lease(s)" in md and "`r.node0`" in md


def fake_lfs(tmp_path, group_line: str, user_line: str):
    """A stand-in `lfs` that answers `lfs quota -q -g|-u NAME MNT` with the given output."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    lfs = bin_dir / "lfs"
    lfs.write_text("#!/bin/bash\n[ \"$1\" = quota ] || exit 1\n"
                   f"case \"$3\" in -g) printf '%s\\n' {group_line!r};; -u) printf '%s\\n' {user_line!r};; esac\n"
                   .replace("'", "'"))
    lfs.chmod(0o755)
    return bin_dir


def test_check_reports_inodes_and_the_quotas_files(tmp_path, area):
    """check reports the file system's inodes and, from `lfs quota`, the group's and user's space and
    file counts (each cached object is a file); a full hard file quota is a problem; a long file
    system name on a line of its own and '*' (over quota) are read right."""
    folder = area / "alien"
    run_script(tmp_path, "setup", folder)
    bin_dir = fake_lfs(tmp_path, "/lus/eagle 1048576 0 2097152 - 5000 9000 10000 -",
                       "/lus/eagle\n 2048 0 0 - 12 0 0 -")
    code, rep, err = run_script(tmp_path, "check", folder, bin_dir=bin_dir, write_test=0)
    assert code == ALIEN.OK, (rep, err)
    assert isinstance(rep["fs_inodes"], int) and isinstance(rep["fs_inodes_free"], int)
    assert (rep["lfs_group_files_used"], rep["lfs_group_files_soft"], rep["lfs_group_files_hard"]) == (5000, 9000, 10000)
    assert (rep["lfs_group_kb_used"], rep["lfs_group_kb_hard"]) == (1048576, 2097152)
    assert (rep["lfs_user_files_used"], rep["lfs_user_files_hard"], rep["lfs_user_kb_used"]) == (12, 0, 2048)
    md = cvmfs_alien.to_markdown(rep)
    assert "inodes:" in md and "- group quota: space 1.0 GB of 2.0 GB (50 %); files 5000 of 10000 (50 %)" in md
    assert "- user quota: space 0.0 GB of no limit; files 12 of no limit" in md
    # the group's file quota full: a problem (exit 4), named
    bin_dir = fake_lfs(tmp_path, "/lus/eagle 1048576 0 2097152 - 10000* 9000 10000 6d", "/lus/eagle 1 0 0 - 1 0 0 -")
    code, rep, _ = run_script(tmp_path, "check", folder, bin_dir=bin_dir, write_test=0)
    assert code == ALIEN.PROBLEMS and "the group file quota is full (10000 of 10000 files)" in rep["reason"]
    assert rep["lfs_group_files_used"] == 10000


def test_the_script_and_exitcodes_agree():
    """The script's exit codes are ALIEN's (its header lists them; Python reads the verdict by name)."""
    text = SCRIPT.read_text()
    assert "Exit codes: 0 done, 2 refused" in text and "3 another upkeep job" in text and "4 check found problems" in text
    assert "5 busy" in text
    assert (ALIEN.REFUSED, ALIEN.LOCKED, ALIEN.PROBLEMS, ALIEN.BUSY) == (2, 3, 4, 5)
    assert cvmfs_alien.exit_code({"status": "locked"}) == ALIEN.LOCKED and cvmfs_alien.exit_code({}) == ALIEN.ERROR


def test_settings_command_line_and_the_job_bundle(tmp_path):
    """Settings come from cvmfs.cache.alien (and upkeep), the command line wins; no folder, a relative
    one, or a bad age is refused. The bundle sends the script, sets ALIEN_* and brings the report back."""
    import copy
    site = copy.deepcopy(test_site("crux"))
    with pytest.raises(cvmfs_alien.AlienError, match="set cvmfs.cache.alien.caches .and use. or .dir for site crux"):
        cvmfs_alien.resolve(site, "check")
    site["cvmfs"]["cache"]["alien"].update(dir="/lus/eagle/projects/p/alien", group="atlasgrp")
    site["cvmfs"]["cache"]["alien"]["upkeep"].update(max_age_days=60, walltime="45m")
    up = cvmfs_alien.resolve(site, "clean", apply=True, txn_age_min=30)
    assert (up.dir, up.max_age_days, up.txn_age_min, up.apply, up.walltime, up.queue) == \
        ("/lus/eagle/projects/p/alien", 60.0, 30, True, "45m", "debug")
    assert up.sources["txn_age_min"] == "command line" and "cvmfs.cache.alien" in up.sources["max_age_days"]
    env = up.env()
    assert env["ALIEN_APPLY"] == "1" and env["ALIEN_MAX_AGE_DAYS"] == "60" and env["ALIEN_LOCK_STALE_S"] == "2700"
    for bad, msg in (({"dir": "alien"}, "absolute path"), ({"age_by": "ctime"}, "atime, mtime"),
                     ({"max_age_days": 0}, "more than 0"), ({"walltime": "soon"}, "not a duration")):
        with pytest.raises(cvmfs_alien.AlienError, match=msg):
            cvmfs_alien.resolve(site, "clean", **bad)
    with pytest.raises(cvmfs_alien.AlienError, match="unknown action"):
        cvmfs_alien.resolve(site, "wipe")
    bundle = cvmfs_alien.job_bundle(site, up, tmp_path / "b")
    job = yaml.safe_load((bundle / "globusiri_job.yaml").read_text())
    cmd = job["template_vars"]["command"]
    assert "export ALIEN_ACTION=clean" in cmd and "export ALIEN_DIR=/lus/eagle/projects/p/alien" in cmd
    assert 'bash "$FERRET_RUN_DIR/ferret_cvmfs_alien.sh"; rc=$?' in cmd and cmd.rstrip().endswith("exit $rc")
    assert job["staging"]["https_stageout"]["files"] == ["alien_report.txt", "alien_clean_list.txt.gz"]
    assert job["resources"]["duration"] == "45m" and job["resources"]["queue"] == "debug"
    assert (bundle / cvmfs_alien.SCRIPT).read_text() == SCRIPT.read_text()
    check = cvmfs_alien.job_bundle(site, cvmfs_alien.resolve(site, "check"), tmp_path / "c")
    assert yaml.safe_load((check / "globusiri_job.yaml").read_text())["staging"]["https_stageout"]["files"] == ["alien_report.txt"]


def test_the_report_comes_back_and_the_cli_maps_its_verdict(tmp_path, area, capsys, monkeypatch):
    """The job's report is read from the run directory, saved as alien.json and alien.md under
    $FERRET_HOME/cvmfs/<run>, and `report RUN` exits by its verdict; --render-only submits nothing."""
    import json

    from ferret import cli
    rundir = tmp_path / "runs" / "cvmfs-alien-check-20261202-150000"
    rundir.mkdir(parents=True)
    run_script(tmp_path, "setup", area / "alien")
    code, _, _ = run_script(tmp_path, "check", area / "alien")
    (rundir / cvmfs_alien.REPORT).write_text((tmp_path / "run" / cvmfs_alien.REPORT).read_text())
    assert cli.main(["cvmfs", "alien", "report", str(rundir)]) == 0
    md = capsys.readouterr().out
    assert md.startswith("# Alien cache check: ok") and "layout 256/256" in md
    saved = configs.home() / "cvmfs" / rundir.name
    assert json.loads((saved / "alien.json").read_text())["status"] == "ok" and (saved / "alien.md").exists()
    (rundir / cvmfs_alien.REPORT).write_text("action=clean\nstatus=refused\nreason=not an alien cache\n")
    assert cli.main(["cvmfs", "alien", "report", str(rundir)]) == 2
    assert cli.main(["cvmfs", "alien", "report", str(tmp_path / "nowhere")]) == 1
    # --render-only writes the bundle and submits nothing; a missing folder setting is a usage error
    monkeypatch.setattr(cvmfs_alien, "run", lambda *a, **k: pytest.fail("submitted"))
    assert cli.main(["--site", "crux", "cvmfs", "alien", "check"]) == 2
    assert "set cvmfs.cache.alien.caches (and use) or .dir" in capsys.readouterr().err
    assert cli.main(["--site", "crux", "cvmfs", "alien", "clean", "--dir", "/lus/eagle/projects/p/alien",
                     "--render-only"]) == 0
    out = capsys.readouterr()
    assert out.out.strip().endswith("globusiri_job.yaml") and "clean lists only; add --apply" in out.err
