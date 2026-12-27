"""The job record (--record, jobrecord.tgz) and run.json: end to end, the exit code untouched,
the container runtime, storage, accounting, one file per run."""
import copy
import json
import os
from pathlib import Path

import yaml
from helpers import (
    FAKE_SLURM,
    HOST_PATH,
    ended_run,
    record_entries,
    run_command,
    run_job_env,
    test_site,
)

from ferret import adopt, record

PM, CRUX = test_site("perlmutter"), test_site("crux")


def _record_files(run_dir):
    """The container entries of jobrecord.tgz (the only copy: the loose jobinfo/ is removed after packing)."""
    entries = record_entries(run_dir / "jobrecord.tgz")
    return {n: entries.get(f"host/{n}") for n in ("container.txt", "container_inside.txt", "apptainer.txt")}


def _clean_run_dir(run_dir):
    """After a job that ended well, only the job's files and the archives: no jobinfo/, no .ferret/."""
    return not (run_dir / "jobinfo").exists() and not (run_dir / ".ferret").exists()


LFS_REPORT = """# filesystem /lus/flare for /lus/flare/projects/x
## lfs quota -u alice
Disk quotas for usr alice (uid 1001):
     Filesystem  kbytes   quota   limit   grace   files   quota   limit   grace
     /lus/flare  {kb}  1000000  2000000  -  {files}  50000  100000  -
## lfs quota -p 777
Disk quotas for prj 777 (pid 777):
     Filesystem  kbytes   quota   limit   grace   files   quota   limit   grace
     /lus/flare  9000  0  0  -  300  0  0  -
"""


def test_the_record_and_the_exit_code(tmp_path):
    """--record end to end, and the record never changes the job's exit code."""
    base = tmp_path
    # ---- adopt record end to end
    # A plain script with --record under (fake) Slurm: job record in, jobrecord.tgz out, record built.
    tmp_path = base / "1"
    tmp_path.mkdir()
    payload = tmp_path / "job.sh"
    payload.write_text("#!/bin/bash\necho payload ran\nexit 3\n")
    jobs, _ = adopt.plan(payload, [], PM, presets=["none"], record=True)
    a = jobs[0]
    assert record.SCRIPT in a.job["inputs"] and record.ARCHIVE in a.job["staging"]["https_stageout"]["files"]
    b = adopt.write(a, tmp_path / "bundle")
    env = {"PATH": f"{FAKE_SLURM}:{HOST_PATH}", "SLURM_PROCID": "0", "SLURM_LOCALID": "0",
           "SLURM_JOB_ID": "61912345", "SLURM_JOB_NODELIST": "nid004123", "HOME": str(tmp_path)}
    res, run_dir = run_command(yaml.safe_load((b / "globusiri_job.yaml").read_text()), tmp_path, env)
    assert res.returncode == 3 and "payload ran" in res.stdout              # the job's own exit code
    assert (run_dir / record.ARCHIVE).exists()
    rec, _ = record.from_run(run_dir / record.ARCHIVE)
    assert rec["schema"] == "ferret.job_record/v1" and rec["job_id"] == "61912345"
    assert rec["scheduler"] == "slurm" and rec["exit"]["script"] == 3
    assert rec["durations_s"]["queue_wait"] == 420 and rec["request"]["walltime_s"] == 1800
    assert rec["nodes"] and rec["nodes"][0]["host"]
    assert not list(tmp_path.rglob("job_record.json"))                          # the record lives in run.json
    assert "queued 7m0s" in record.summary(rec)[0]
    # ---- record never changes the exit code
    # Collectors missing or failing: the job's exit code is still its own.
    tmp_path = base / "2"
    tmp_path.mkdir()
    payload = tmp_path / "ok.sh"
    payload.write_text("#!/bin/bash\necho fine\n")
    jobs, _ = adopt.plan(payload, [], PM, presets=["none"], record=True)
    b = adopt.write(jobs[0], tmp_path / "b")
    job = yaml.safe_load((b / "globusiri_job.yaml").read_text())
    (b / record.SCRIPT).write_text("exit 99\n")                              # broken collectors
    res, _ = run_command(job, tmp_path, {"PATH": HOST_PATH, "HOME": str(tmp_path)})
    assert res.returncode == 0 and "fine" in res.stdout


def test_the_record_names_the_container_runtime(tmp_path):
    """--record names the runtime the batch script used, says when no container was used, and without
        --record there are no container files."""
    base = tmp_path
    # ---- record names the runtime the batch script used
    # Crux finds apptainer only after the batch script looks for it, so jobinfo's own look at the
    # node finds nothing; the batch script writes the runtime it used, inside and outside the image.
    tmp_path = base / "1"
    tmp_path.mkdir()
    site = copy.deepcopy(CRUX)
    tools = tmp_path / "tools"                     # not on the job's PATH: found through apptainer_paths
    tools.mkdir()
    (tools / "apptainer").write_text('#!/bin/bash\n'
                                     '[ "$1" = --version ] && { echo "apptainer version 1.4.0"; exit 0; }\n'
                                     'export APPTAINER_CONTAINER=/images/el9.sif APPTAINER_NAME=el9.sif\n'
                                     'exec bash "${@: -1}"\n')              # exec ... IMAGE INNER: run INNER
    (tools / "apptainer").chmod(0o755)
    site["software"].update(apptainer_paths=[str(tools)], host_module_sets=[],
                            cvmfs_probe=str(tmp_path))                  # "CVMFS on the node": no cvmfsexec
    (tmp_path / "plain.sh").write_text("#!/bin/bash\necho hi\n")
    jobs, _ = adopt.plan(tmp_path / "plain.sh", [], site, presets=["none"], record=True,
                         container=adopt.Container("/images/el9.sif"))
    res = run_job_env(adopt.write(jobs[0], tmp_path / "b"), tmp_path, {"HOME": str(tmp_path)})
    assert res.returncode == 0, res.stderr
    files = _record_files(tmp_path / "run-env")
    assert "no apptainer on the PATH at job start" in files["apptainer.txt"]      # no longer empty
    assert "entered: apptainer" in files["container.txt"] and "image: /images/el9.sif" in files["container.txt"]
    assert f"runtime: {tools}/apptainer (apptainer version 1.4.0)" in files["container.txt"]
    assert "APPTAINER_NAME=el9.sif" in files["container_inside.txt"]
    assert _clean_run_dir(tmp_path / "run-env")
    rec = record.from_archive(tmp_path / "run-env" / "jobrecord.tgz")
    assert rec["container"]["entered"] == "apptainer" and rec["container"]["variables"]["APPTAINER_NAME"] == "el9.sif"
    # ---- record says when no container was used
    tmp_path = base / "2"
    tmp_path.mkdir()
    (tmp_path / "plain.sh").write_text("#!/bin/bash\necho hi\n")
    jobs, _ = adopt.plan(tmp_path / "plain.sh", [], CRUX, presets=["none"], record=True,
                         container=adopt.Container("none"))
    res = run_job_env(adopt.write(jobs[0], tmp_path / "b"), tmp_path, {"HOME": str(tmp_path)})
    assert res.returncode == 0, res.stderr
    files = _record_files(tmp_path / "run-env")
    assert files["container.txt"].startswith("entered: none") and files["container_inside.txt"] is None
    assert record.from_archive(tmp_path / "run-env" / "jobrecord.tgz")["container"] == {"entered": "none"}
    assert _clean_run_dir(tmp_path / "run-env")
    # ---- no record no container files
    tmp_path = base / "3"
    tmp_path.mkdir()
    (tmp_path / "plain.sh").write_text("#!/bin/bash\necho hi\n")
    jobs, _ = adopt.plan(tmp_path / "plain.sh", [], CRUX, presets=["none"], container=adopt.Container("none"))
    res = run_job_env(adopt.write(jobs[0], tmp_path / "b"), tmp_path, {"HOME": str(tmp_path)})
    assert res.returncode == 0 and _clean_run_dir(tmp_path / "run-env")


def test_run_json_gathers_site_request_scheduler_and_results(tmp_path, monkeypatch):
    from ferret import runinfo
    view = ended_run(tmp_path, monkeypatch)
    target = runinfo.write(view)
    assert target == tmp_path / "results" / "ttbar-1" / "run.json"
    run = json.loads(target.read_text())
    assert run["schema"] == "ferret.run/v1" and run["status"] == "failed" and run["backend"] == "globusiri"
    assert run["site"]["profile"] == "perlmutter" and run["site"]["scheduler"] == "slurm"
    assert run["site"]["queue"]["name"] == "debug" and run["site"]["queue"]["max_walltime_min"] == 30
    assert run["site"]["node"]["cores"] == 128
    assert run["request"]["resources"]["n_node"] == 1 and run["request"]["inputs"] == ["ttbar.sh"]
    sched = run["scheduler"]                                                  # neutral names from sacct's
    assert (sched["job_id"], sched["queue"], sched["partition"], sched["node_list"]) == \
        ("61978276", "debug", "regular_milan_ss11", "nid004489")
    assert sched["cpus"] == "256" and sched["iri"]["exit_code"] == 127 and "qos" in sched["iri"]["meta_data"]
    assert run["globusiri"]["steps"]["upload"] == {"status": "done"}
    assert run["globusiri"]["remote_log_dir"] == "/pscratch/logs/ttbar-1"
    assert run["results"]["files"] == 1 and run["job_record"] is None
    assert run["paths"]["remote_run_dir"] == "/pscratch/r/ttbar-1"


def test_run_json_maps_the_accounting(tmp_path, monkeypatch):
    """run.json maps the scheduler's accounting (memory, disk; PBS vmem), and a report without accounting."""
    base = tmp_path
    # ---- run json maps memory and disk accounting
    # MetricLex (spec 9.3) needs MaxVMSize and the disk counters from the completed accounting;
    # values stay verbatim, and names the report lacks stay out.
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import runinfo
    view = ended_run(tmp_path, monkeypatch)
    report_file = Path(view["local_run_dir"]) / "iri_job_report.json"
    report = json.loads(report_file.read_text())
    report["status"]["meta_data"].update({"maxrss": "2048K", "maxvmsize": "4096K", "avediskread": "1.5M",
                                          "avediskwrite": "0.5M", "maxdiskread": "3M", "maxdiskwrite": "",
                                          "cputimeraw": "2048", "totalcpu": "00:00:00", "reqmem": "487802M",
                                          "consumedenergyraw": "160190"})
    report_file.write_text(json.dumps(report))
    sched = json.loads(runinfo.write(view).read_text())["scheduler"]
    assert (sched["max_rss"], sched["max_vmem"]) == ("2048K", "4096K")
    assert (sched["ave_disk_read"], sched["ave_disk_write"], sched["max_disk_read"]) == ("1.5M", "0.5M", "3M")
    assert "max_disk_write" not in sched                                     # empty: left out
    # cputimeraw is allocated time (elapsed x CPUs), not CPU used (Perlmutter 2026-11-28, job 62162408)
    assert sched["cpu_alloc_s"] == "2048" and "cpu_time_s" not in sched
    assert (sched["requested_memory"], sched["energy_j"]) == ("487802M", "160190")
    # ---- pbs accounting maps vmem
    report = {"id": "9.pbs", "status": {"state": "completed", "meta_data": {
        "resources_used": {"mem": "1024kb", "vmem": "2048kb", "cput": "00:01:00"}}}}
    sched = runinfo.scheduler_view(report, "pbs")
    assert (sched["max_rss"], sched["max_vmem"], sched["cpu_time_s"]) == ("1024kb", "2048kb", "00:01:00")
    # ---- run json for a report without accounting
    # ALCF Crux's IRI job report is state + exit code only: run.json takes the job id from GlobusIRI
    # and says where the accounting is instead.
    tmp_path = base / "3"
    tmp_path.mkdir()
    view = ended_run(tmp_path, monkeypatch)
    rd = Path(view["local_run_dir"])
    (rd / "iri_job_report.json").write_text(json.dumps({"status": {"state": "failed", "exit_code": 127}}))
    state = json.loads((rd / "state.json").read_text())
    state["steps"]["submit"] = {"status": "done", "job_id": "381545.crux-pbs-0001"}
    (rd / "state.json").write_text(json.dumps(state))
    sched = json.loads(runinfo.write(view).read_text())["scheduler"]
    assert sched["job_id"] == "381545.crux-pbs-0001" and "has no accounting" in sched["note"]


def test_job_record_storage(tmp_path):
    """The record's storage: total inodes and the full quotas; a record without the storage part."""
    base = tmp_path
    # ---- job record storage has total inodes and full quotas
    # MetricLex (spec 3a): the job's total inodes and the whole quota snapshot (kbytes, soft and
    # hard limits), not only the file counts.
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import record
    info = tmp_path / "jobinfo"
    info.mkdir()
    (info / "storage.txt").write_text(
        "=== usage_start.txt ===\nrun_dir files=1 dirs=1 links=0 bytes=10\n"
        f"=== quota_start.txt ===\n{LFS_REPORT.format(kb=500, files=40)}"
        "=== usage_end.txt ===\nrun_dir files=10 dirs=2 links=1 bytes=4096\n"
        "cvmfs_cache files=100 dirs=20 links=0 bytes=1\nferret_scratch files=5 dirs=2\n"
        f"=== quota_end.txt ===\n{LFS_REPORT.format(kb=700, files=55)}")
    st = record.build(tmp_path)["storage"]
    assert st["run_dir_inodes"] == 13 and st["inodes_total"] == 133 and st["ferret_scratch_inodes"] == 7
    end = st["quotas"]["end"]["usr"]
    assert (end["kbytes"], end["kbytes_quota"], end["kbytes_limit"]) == (700, 1000000, 2000000)
    assert (end["files"], end["files_quota"], end["files_limit"]) == (55, 50000, 100000)
    assert st["quotas"]["start"]["usr"]["kbytes"] == 500 and st["quotas"]["end"]["prj"]["files_limit"] == 0
    assert st["quota"]["quota_usr_files_delta"] == 15 and st["quota"]["quota_prj_files_limit"] is None
    # ---- job record storage without storage part
    tmp_path = base / "2"
    tmp_path.mkdir()
    (tmp_path / "jobinfo").mkdir()
    st = record.build(tmp_path)["storage"]
    assert st["inodes_total"] is None and st["quotas"] is None and st["quota"] == {}


def test_run_json_is_written_when_the_run_is_over(tmp_path, monkeypatch):
    """run.json only when the run is over, rewritten when a source changes; status writes it at the end."""
    base = tmp_path
    # ---- run json only when over and rewritten when a source changes
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import runinfo
    view = ended_run(tmp_path, monkeypatch)
    assert runinfo.write(dict(view, status="active")) is None                # still going: nothing yet
    target = runinfo.write(view)
    os.utime(target, (1, 1))                                                  # older than its sources
    first = json.loads(target.read_text())["written_at"]
    assert runinfo.write(view) == target and target.stat().st_mtime > 1      # written again
    later = target.stat().st_mtime
    assert runinfo.write(view) == target and target.stat().st_mtime == later  # nothing changed: kept
    assert first
    # ---- status finish writes run json
    tmp_path = base / "2"
    tmp_path.mkdir()
    from ferret import submit as S
    view = ended_run(tmp_path, monkeypatch)
    monkeypatch.setattr(S.backends, "for_run", lambda run_id: None)
    monkeypatch.setattr("ferret.stopping.check", lambda v, backend: v)
    out = S.finish(dict(view))
    assert out["run_info"].endswith("results/ttbar-1/run.json") and "run_info_error" not in out


def test_run_json_embeds_the_job_record(tmp_path, monkeypatch):
    import tarfile

    from ferret import runinfo
    view = ended_run(tmp_path, monkeypatch)
    info = tmp_path / "pack" / "jobinfo"
    (info / "host").mkdir(parents=True)
    (info / "timeline").mkdir()
    (info / "timeline" / "job.tsv").write_text("1700000000.0\tnid1\tscript_end\trc=3\n")
    (info / "host" / "container.txt").write_text("entered: alrb\nimage: el9\nswtype: apptainer\n")
    with tarfile.open(Path(view["local_run_dir"]) / "jobrecord.tgz", "w:gz") as tar:
        tar.add(info, arcname="jobinfo")
    run = json.loads(runinfo.write(view).read_text())
    assert run["job_record"]["schema"] == "ferret.job_record/v1" and run["job_record"]["exit"]["script"] == 3
    assert run["job_record"]["container"] == {"entered": "alrb", "image": "el9", "swtype": "apptainer"}


def test_run_json_keeps_the_outputs_of_its_own_submission(tmp_path, monkeypatch):
    """Two submissions of one job on one site share a bundle folder: run.json takes the outputs saved
    with its own submission, not the bundle as the next render left it (Perlmutter, 2026-11-27)."""
    from ferret import runinfo
    view = ended_run(tmp_path, monkeypatch)
    rd = Path(view["local_run_dir"])
    sub = json.loads((rd / "ferret_submission.json").read_text())
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    (bundle / "workflow_summary.json").write_text(json.dumps({"outputs": {"level": "standard"}}))   # the later render
    sub.update(bundle=str(bundle), outputs={"level": "full"})
    (rd / "ferret_submission.json").write_text(json.dumps(sub))
    assert json.loads(runinfo.write(view).read_text())["outputs"] == {"level": "full"}


