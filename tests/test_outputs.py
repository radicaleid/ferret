"""What Ferret writes for a run (configs/outputs/outputs.yaml, ferret.outputs): levels, single items,
user/config.yaml, --output, and what each switch changes in the job and on this machine."""
import json

import pytest
import yaml
from helpers import ended_run, record_entries, run_job, test_site, workflow

from ferret import adopt, cli
from ferret import outputs as O

PM = test_site("perlmutter")


def _job(tmp_path, script, *items):
    wf = workflow(tmp_path)
    (wf / "s.sh").write_text(script)
    jobs, _ = adopt.plan(wf / "s.sh", [], PM, presets=["none"], outputs=O.resolve(list(items)))
    return jobs[0]


def _run(tmp_path, job):
    return run_job(adopt.write(job, tmp_path / "b"), tmp_path, rank=0, extra_env={"HOME": str(tmp_path)})


def test_the_output_items(capsys):
    """standard is the default level; the older switches are output items; `config outputs` lists them."""
    # ---- standard is the default level
    out = O.resolve()
    assert out["_level"] == "standard" and out["scratch.keep"] == "on_failure"
    on = sorted(k for k, v in out.items() if v is True)
    assert on == ["local.iri_report", "local.job_logs", "local.run_json", "local.unpack", "local.watch_log", "log.ferret",
                  "log.stamp", "record.timeline", "record.usage", "results"]
    assert O.record_parts(out) == ["timeline", "usage"]
    # ---- older switches are output items
    assert O.shortcuts(record=True, no_label=True, no_results=True) == ["level=full", "log.stamp=off", "results=off"]
    # ---- config outputs command
    assert cli.main(["config", "outputs", "--output", "level=minimal", "--output", "results=on"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("level minimal")
    assert "results           on" in out and "from --output results=on" in out
    assert "log.stamp         off" in out and "local.run_json    on" in out


def test_levels_items_and_the_order_they_apply_in(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("FERRET_HOME", str(home))
    (home / "user").mkdir(parents=True)
    (home / "user" / "config.yaml").write_text(yaml.safe_dump({"outputs": {"level": "minimal",
                                                                           "items": {"record.nodes": "on"}}}))
    out = O.resolve()
    assert out["_level"] == "minimal" and out["record.nodes"] is True and out["log.ferret"] is False
    assert out["scratch.keep"] == "never" and "user" in out["_source"]["record.nodes"]
    out = O.resolve(["log.ferret=on"])                                     # an item on top
    assert out["log.ferret"] is True and out["record.nodes"] is True
    out = O.resolve(["level=full"])                                        # a level alone: no config items
    assert all(out[k] is True for k in O.catalog() if k not in O.WORD_ITEMS) and out["_source"]["record.nodes"] == "--output level=full"
    out = O.resolve(["level=full", "record.env=off"])
    assert out["record.env"] is False and "env" not in O.record_parts(out)


@pytest.mark.parametrize("item, message", [
    ("record.cpu=on", "unknown item 'record.cpu'"), ("log.stamp=maybe", "log.stamp is on or off, not 'maybe'"),
    ("level=huge", "unknown level 'huge'"), ("log.stamp", "--output wants NAME=VALUE")])
def test_bad_items_are_refused(item, message):
    with pytest.raises(ValueError, match=message):
        O.resolve([item])


def test_what_a_job_carries_per_level(tmp_path):
    """What a job carries per level: minimal has no Ferret extras (errors still show), standard records
        only the timeline and usage, full probes the memory cgroup."""
    base = tmp_path
    # ---- a minimal job carries no ferret extras
    tmp_path = base / "1"
    tmp_path.mkdir()
    job = _job(tmp_path, "#!/bin/bash\necho out > made.txt\nexit 4\n", "level=minimal")
    assert set(job.job["inputs"]) == {"s.sh", "ferret_perlmutter.sbatch"}               # no stamping, no record
    assert job.job["staging"]["https_stageout"]["files"] == []                          # no results.tgz, no record
    res = _run(tmp_path, job)
    assert res.returncode == 4
    assert "[ferret task" not in res.stderr and "[ferret batch" not in res.stderr       # Ferret's lines: off
    left = sorted(p.name for p in (tmp_path / "run0").iterdir())
    assert ".ferret" not in left and (tmp_path / "run0" / "task_0" / "work" / "made.txt").exists()   # scratch.keep: never
    # ---- errors still show with ferret lines off
    tmp_path = base / "2"
    tmp_path.mkdir()
    job = _job(tmp_path, "#!/bin/bash\necho hi\n", "level=minimal", "results=on")
    cmd = job.job["template_vars"]["command"]
    assert "outputs: log.ferret off" in cmd and "ERROR*) ;;" in cmd
    # ---- a standard job records only the timeline and usage
    tmp_path = base / "3"
    tmp_path.mkdir()
    job = _job(tmp_path, "#!/bin/bash\nhead -c 20000000 /dev/zero | md5sum >/dev/null\nexit 3\n")
    assert "ferret_record.sh" in job.job["inputs"] and "jobrecord.tgz" in job.job["staging"]["https_stageout"]["files"]
    assert _run(tmp_path, job).returncode == 3                              # the measuring parent keeps it
    entries = record_entries(tmp_path / "run0" / "jobrecord.tgz")
    assert sorted(entries) == ["timeline/job.tsv", "usage.tsv"]             # nothing else
    from ferret import record
    rec = record.from_archive(tmp_path / "run0" / "jobrecord.tgz")
    assert 0 <= rec["durations_s"]["record_before_script"] < 5 and 0 <= rec["durations_s"]["record_after_script"] < 5
    assert "ferret's record: " in "\n".join(record.summary(rec))
    row = entries["usage.tsv"].strip().split("\t")
    assert len(row) == 9 and row[0] == "0" and row[2] == "3"                # task 0, exit code 3
    assert float(row[4]) + float(row[5]) > 0 and int(row[6]) > 0            # some CPU, some memory
    # ---- a full job probes the memory cgroup
    # Job format 21: record.nodes writes each node's memory cgroup (this test host's, whatever its
    # version), and the record reads it.
    tmp_path = base / "4"
    tmp_path.mkdir()
    job = _job(tmp_path, "#!/bin/bash\nexit 0\n", "level=full")
    assert _run(tmp_path, job).returncode == 0
    entries = record_entries(tmp_path / "run0" / "jobrecord.tgz")
    node_file = next(k for k in entries if k.startswith("nodes/") and k.endswith("/cgroup.txt"))
    assert entries[node_file].startswith("fs_type ") and "--- /sys/fs/cgroup" in entries[node_file]
    rec = record.from_archive(tmp_path / "run0" / "jobrecord.tgz")
    cg = next(n["cgroup"] for n in rec["nodes"] if n.get("cgroup"))
    assert cg["version"] in ("v1", "v2") and cg["path"].startswith("/sys/fs/cgroup")


def test_parts_one_by_one(tmp_path):
    """Parts switch one by one (usage off runs the task unmeasured); the bundle keeps the outputs it was
        written with."""
    base = tmp_path
    # ---- usage off runs the task unmeasured
    tmp_path = base / "1"
    tmp_path.mkdir()
    job = _job(tmp_path, "#!/bin/bash\nexit 0\n", "record.usage=off")
    bundle = adopt.write(job, tmp_path / "b")
    assert not any("FERRET_MEASURED" in f.read_text(errors="replace") for f in bundle.iterdir() if f.is_file())
    assert _run(tmp_path, job).returncode == 0
    assert list(record_entries(tmp_path / "run0" / "jobrecord.tgz")) == ["timeline/job.tsv"]
    # ---- parts switch one by one
    tmp_path = base / "2"
    tmp_path.mkdir()
    job = _job(tmp_path, "#!/bin/bash\nexit 0\n", "level=full", "record.nodes=off", "record.storage=off")
    assert _run(tmp_path, job).returncode == 0
    names = list(record_entries(tmp_path / "run0" / "jobrecord.tgz"))
    assert "env_full.txt" in names and "timeline/job.tsv" in names and "host/apptainer.txt" in names  # (empty outputs: no section)
    assert not [n for n in names if n.startswith(("nodes/", "storage/"))]
    # ---- the bundle keeps the outputs it was written with
    tmp_path = base / "3"
    tmp_path.mkdir()
    job = _job(tmp_path, "#!/bin/bash\n", "log.stamp=off")
    summary = json.loads((adopt.write(job, tmp_path / "b") / "workflow_summary.json").read_text())
    assert summary["outputs"]["level"] == "standard" and summary["outputs"]["log.stamp"] is False
    assert "log.stamp=off" in "\n".join(adopt.describe(job))


def test_local_outputs(tmp_path, monkeypatch):
    """Local items; watch_log off writes no file unless the watch is silent."""
    base = tmp_path
    # ---- local items
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import submit as S
    view = ended_run(tmp_path, monkeypatch)
    monkeypatch.setattr(S.backends, "for_run", lambda run_id: None)
    monkeypatch.setattr("ferret.stopping.check", lambda v, backend: v)
    monkeypatch.setattr(O, "local", lambda name: name != "local.run_json")
    assert "run_info" not in S.finish(dict(view))                            # local.run_json off
    monkeypatch.setattr(O, "local", lambda name: True)
    assert S.finish(dict(view))["run_info"].endswith("run.json")
    # ---- watch log off writes no file unless silent
    tmp_path = base / "2"
    tmp_path.mkdir()
    from ferret import watchview
    monkeypatch.setenv("FERRET_HOME", str(tmp_path / "home"))
    assert watchview.Output(keep_log=False).path is None
    assert not (tmp_path / "home" / "logs").exists()
    assert watchview.Output(keep_log=False, silent=True).path is not None   # --silent: the log is all there is


