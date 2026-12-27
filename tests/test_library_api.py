"""Ferret's library API (docs/reference.md, "Library use"): the names other tools may import, and what they do.

The two lists below are the contract. A test fails when a name is added, renamed or removed, so a
change to the API is always deliberate: update the list, docs/reference.md and the version together.
"""
import warnings
from pathlib import Path

import pytest

from ferret import parsers, timeutil

TIMEUTIL_API = {
    "now", "utc_stamp", "run_stamp",
    "parse_iso", "iso_epoch", "epoch_iso", "pbs_epoch", "slurm_epoch",
    "seconds_between", "parse_duration", "pbs_seconds", "slurm_seconds", "slurm_minutes",
    "span_hms", "span_rough",
}


PARSERS_API = {
    "SECTION_MARK", "sections", "read_entry", "entries", "has_entry",
    "load_timeline", "first_event", "last_event",
    "SCHEDULERS", "scheduler_block", "pbs_block", "slurm_block", "parse_qstat_text", "parse_qstat_json",
    "parse_scontrol",
    "QUOTA_TOOLS", "parse_quota", "parse_lfs_quota", "parse_usage", "parse_size_kb", "storage_block",
    "USAGE_COLUMNS", "usage_block", "TASK_CGROUP_COLUMNS", "task_cgroups_block", "STOP_COLUMNS", "stop_block",
    "hardware_block", "container_block", "parse_cgroup",
    "globusiri_block",
}


LFS = """Disk quotas for prj 12345 (pid 12345):
     Filesystem  kbytes   quota   limit   grace   files   quota   limit   grace
  /lus/flare  1000  2000  3000  -  40  50  60  -
"""


CGROUP_V2 = """fs_type cgroup2fs
kernel 5.14.0-427.el9.x86_64
self 0::/pbs_jobs.service/jobid/1234.crux/task
--- /sys/fs/cgroup/pbs_jobs.service/jobid/1234.crux/task
memory.current 1048576
memory.max max
memory.events low 0 high 0 max 0 oom 0 oom_kill 0
--- /sys/fs/cgroup/pbs_jobs.service/jobid/1234.crux
memory.current 4194304
memory.max 268435456000
memory.events low 0 high 0 max 0 oom 1 oom_kill 1
--- /sys/fs/cgroup/pbs_jobs.service/jobid
memory.max max
--- /sys/fs/cgroup
"""


CGROUP_V1 = """fs_type tmpfs
kernel 5.14.21-150500.55.cray_shasta_c
self 4:memory:/slurm/uid_1/job_62/step_0/task_0
--- /sys/fs/cgroup/memory/slurm/uid_1/job_62/step_0/task_0
memory.usage_in_bytes 2097152
memory.limit_in_bytes 9223372036854771712
memory.max_usage_in_bytes 3145728
memory.oom_control oom_kill_disable 0 under_oom 0 oom_kill 0
--- /sys/fs/cgroup/memory/slurm/uid_1/job_62
memory.limit_in_bytes 515396075520
memory.oom_control oom_kill_disable 0 under_oom 0 oom_kill 2
--- /sys/fs/cgroup/memory
"""


@pytest.mark.parametrize("module, names", [(timeutil, TIMEUTIL_API), (parsers, PARSERS_API)])
def test_the_api_is_exactly_the_documented_list(module, names):
    assert set(module.__all__) == names
    for name in names:
        assert hasattr(module, name), name


def test_the_readme_documents_every_name():
    readme = (Path(__file__).resolve().parents[1] / "docs" / "reference.md").read_text()
    section = readme.split("## Library use", 1)[1].split("\n## ", 1)[0]
    missing = [n for n in TIMEUTIL_API | PARSERS_API if f"`{n}" not in section]
    assert not missing, f"not in docs/reference.md 'Library use': {missing}"


@pytest.mark.parametrize("text, seconds", [
    ("2026-11-28T12:00:00Z", 1795867200.0), ("2026-11-28T12:00:00+00:00", 1795867200.0),
    ("2026-11-28T12:00:00", 1795867200.0),            # no zone: UTC
    ("", None), (None, None), ("yesterday", None),
])
def test_iso_times(text, seconds):
    assert timeutil.iso_epoch(text) == seconds


def test_times_round_trip():
    """timeutil: times round-trip and scheduler times parse; minutes round up and PBS durations read;
        spans; each stamp has its format."""
    # ---- round trip and scheduler times
    assert timeutil.epoch_iso(1795867200.0) == "2026-11-28T12:00:00.000Z"
    assert timeutil.pbs_epoch("Sat Nov 28 12:00:00 2026") == 1795867200.0
    assert timeutil.slurm_epoch("2026-11-28T12:00:00") == 1795867200.0
    assert timeutil.slurm_epoch("Unknown") is None and timeutil.pbs_epoch("garbage") is None
    assert timeutil.seconds_between(10.0, 12.5) == 2.5 and timeutil.seconds_between(None, 1) is None
    # ---- minutes round up and pbs durations
    assert timeutil.slurm_minutes("05:30") == 6 and timeutil.slurm_minutes("1:00:01") == 61
    assert timeutil.pbs_seconds("100:00:00") == 360000 and timeutil.pbs_seconds("120") == 120
    assert timeutil.pbs_seconds("1:2") is None
    # ---- spans
    assert timeutil.span_hms(3725) == "1h2m5s" and timeutil.span_hms(59) == "59s" and timeutil.span_hms(None) == "?"
    assert [timeutil.span_rough(s) for s in (35, 840, 7560)] == ["35 s", "14 m", "2.1 h"]
    # ---- stamps have their formats
    import re
    assert re.fullmatch(r"\d{8}-\d{6}", timeutil.run_stamp())
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC", timeutil.utc_stamp())
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d UTC", timeutil.utc_stamp(seconds=False))


@pytest.mark.parametrize("text, bare, seconds", [
    ("90s", "s", 90), ("30m", "s", 1800), ("2h", "s", 7200), ("1d", "s", 86400), ("1.5h", "s", 5400),
    ("45", "s", 45), ("45", "m", 2700),               # a plain number is in the caller's unit
    ("01:30:00", "m", 5400), ("1-00:00:00", "m", 86400),
    ("soon", "s", None), ("", "s", None),
])
def test_parse_duration(text, bare, seconds):
    assert timeutil.parse_duration(text, bare=bare) == seconds


@pytest.mark.parametrize("text, seconds", [
    ("30", 1800), ("05:30", 330), ("01:02:03", 3723), ("2-12", 216000), ("1-02:03", 93780),
    ("1-02:03:04", 93784), ("UNLIMITED", None), ("Partition_Limit", None), ("x:y", None), (None, None),
])
def test_slurm_durations(text, seconds):
    assert timeutil.slurm_seconds(text) == seconds


def test_entries_read_both_layouts(tmp_path):
    old = tmp_path / "old" / "nodes" / "n1"                     # before job format 17: one file each
    old.mkdir(parents=True)
    (old / "nproc.txt").write_text("128\n")
    new = tmp_path / "new" / "nodes"                            # since: sections of n1.txt
    new.mkdir(parents=True)
    (new / "n1.txt").write_text("=== nproc.txt ===\n128\n=== uname.txt ===\nLinux n1 6.4\n")
    for root in (tmp_path / "old", tmp_path / "new"):
        assert parsers.read_entry(root / "nodes" / "n1" / "nproc.txt") == "128\n"
        assert parsers.has_entry(root / "nodes" / "n1")
    assert parsers.entries(new / "n1") == ["nproc.txt", "uname.txt"]
    assert parsers.read_entry(new / "n1" / "missing.txt") is None


def test_timeline_events(tmp_path):
    (tmp_path / "timeline").mkdir()
    (tmp_path / "timeline" / "job.tsv").write_text("20\th\tscript_end\trc=0\n10\th\tscript_start\t\nbad line\n")
    events = parsers.load_timeline(tmp_path)
    assert [e["event"] for e in events] == ["script_start", "script_end"]
    assert parsers.first_event(events, "script_end", "job", "rc=") == 20.0
    assert parsers.last_event(events, "script_start") == 10.0 and parsers.first_event(events, "nope") is None


def test_the_scheduler_table(tmp_path, monkeypatch):
    """parsers: a new scheduler is one table entry (PBS names its scheduler, quota reports go through the
        table); a record without a scheduler view still reads."""
    base = tmp_path
    # ---- a record without a scheduler view
    tmp_path = base / "1"
    tmp_path.mkdir()
    assert parsers.scheduler_block(tmp_path) == {"source": None, "scheduler": None}
    # ---- a new scheduler is one table entry
    # Adding a scheduler means adding to SCHEDULERS, not editing scheduler_block.
    tmp_path = base / "2"
    tmp_path.mkdir()
    (tmp_path / "flux.txt").write_text("=== jobid ===\nf123\n")
    monkeypatch.setitem(parsers.SCHEDULERS, "flux",
                        ("flux", lambda d: {"source": "flux jobs", "scheduler": "flux",
                                            "job_id": parsers.read_entry(d / "jobid").strip()}))
    assert parsers.scheduler_block(tmp_path)["job_id"] == "f123"
    # ---- pbs block names its scheduler
    tmp_path = base / "3"
    tmp_path.mkdir()
    (tmp_path / "pbs.txt").write_text("=== qstat_start.txt ===\nJob Id: 1.server\n    queue = debug\n"
                                      "    Resource_List.walltime = 00:30:00\n")
    blk = parsers.scheduler_block(tmp_path)
    assert blk["scheduler"] == "pbs" and blk["queue"] == "debug" and blk["requested"]["walltime_s"] == 1800
    # ---- quota reports go through the table
    assert parsers.parse_quota(LFS)["prj"]["files_limit"] == 60
    assert parsers.parse_quota("something else") == {} and parsers.parse_quota(None) == {}
    monkeypatch.setitem(parsers.QUOTA_TOOLS, "mmlsquota",
                        (lambda t: t.startswith("mmlsquota"), lambda t: {"usr": {"files": 7}}))
    assert parsers.parse_quota("mmlsquota ...") == {"usr": {"files": 7}}


def test_storage_and_usage_blocks(tmp_path):
    """parsers: the storage block's inodes, the usage block's totals, the usage line at any size, size_kb."""
    base = tmp_path
    # ---- storage block inodes
    tmp_path = base / "1"
    tmp_path.mkdir()
    (tmp_path / "storage.txt").write_text(
        "=== usage_end.txt ===\nrun_dir files=10 dirs=2 links=0 bytes=99\nferret_scratch files=3 dirs=1\n"
        f"=== quota_start.txt ===\n{LFS.replace('  40  ', '  30  ')}=== quota_end.txt ===\n{LFS}")
    inodes = parsers.storage_block(tmp_path)["inodes"]
    assert inodes["run_dir"] == 12 and inodes["ferret_scratch"] == 4 and inodes["run_dir_bytes"] == 99
    assert inodes["quota_prj_files_end"] == 40 and inodes["quota_prj_files_delta"] == 10
    assert inodes["quota_prj_files_fraction"] == round(40 / 60, 4)
    # ---- usage block totals
    tmp_path = base / "2"
    tmp_path.mkdir()
    (tmp_path / "usage.tsv").write_text("1\tn2\t0\t10.0\t30.5\t1.5\t2048\t8\t16\n"
                                        "0\tn1\t0\t10.2\t40.0\t2.0\t4096\t0\t0\nbroken line\n")
    blk = parsers.usage_block(tmp_path)
    assert [t["task"] for t in blk["tasks"]] == [0, 1] and blk["tasks"][1]["host"] == "n2"
    job = blk["job"]
    assert job == {"tasks_reported": 2, "cpu_user_s": 70.5, "cpu_sys_s": 3.5, "cpu_time_s": 74.0,
                   "max_process_rss_kb": 4096, "read_bytes": 8 * 512, "write_bytes": 16 * 512}
    assert parsers.usage_block(tmp_path / "none") is None
    # ---- the usage line reads well at any size
    from ferret.record import usage_line
    crux = {"tasks_reported": 4, "cpu_user_s": 0.177, "cpu_time_s": 0.585, "max_process_rss_kb": 4884,
            "read_bytes": 456704, "write_bytes": 28672}                  # Crux 2026-11-28, run 223414
    assert usage_line(crux) == "used: 0.6s CPU (30% user) over 4 task(s), largest process 4.8 MB, read 446 KB, wrote 28.0 KB"
    torch = {"tasks_reported": 1, "cpu_user_s": 1430.987, "cpu_time_s": 1443.117, "max_process_rss_kb": 447024,
             "read_bytes": 445440, "write_bytes": 85876736}               # Perlmutter, pyTorch_training
    assert usage_line(torch) == ("used: 24m3s CPU (99% user) over 1 task(s), largest process 437 MB, read 435 KB, "
                                 "wrote 81.9 MB")
    # ---- size kb
    assert parsers.parse_size_kb("2gb") == 2 * 1024 ** 2 and parsers.parse_size_kb("512b") == 0.5
    assert parsers.parse_size_kb("lots") is None


def test_old_jobrecord_names_still_work_with_a_warning():
    from ferret import jobrecord
    with pytest.warns(DeprecationWarning, match="moved to ferret.parsers.storage_block"):
        assert jobrecord.storage_block is parsers.storage_block
    with pytest.warns(DeprecationWarning, match="ferret.timeutil.iso_epoch"):
        assert jobrecord._epoch_iso("2026-11-28T12:00:00Z") == 1795867200.0
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        with pytest.raises(AttributeError):
            jobrecord.not_a_name  # noqa: B018


def test_cgroup_limits():
    """The memory limit: cgroup v2 found up the tree; cgroup v1 with an unlimited task and a job limit."""
    # ---- cgroup v2 limit is found up the tree
    cg = parsers.parse_cgroup(CGROUP_V2)
    assert cg["version"] == "v2" and cg["path"].endswith("/1234.crux/task")
    assert cg["limit_bytes"] == 268435456000 and cg["limit_level"].endswith("/jobid/1234.crux")
    assert cg["use_bytes"] == 1048576 and cg["peak_bytes"] is None and cg["peak_file"] is False   # kernel 5.14
    assert cg["oom_kill"] == 1                                       # read where the limit is set
    # ---- cgroup v1 unlimited task and job limit
    cg = parsers.parse_cgroup(CGROUP_V1)
    assert cg["version"] == "v1" and cg["peak_file"] is True and cg["peak_bytes"] == 3145728
    assert cg["limit_bytes"] == 515396075520 and cg["limit_level"].endswith("/job_62")          # not the task's
    assert cg["oom_kill"] == 2 and parsers.parse_cgroup(None) is None


