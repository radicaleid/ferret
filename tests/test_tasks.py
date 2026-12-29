"""Several tasks of a plain script: one node leader per node enters the container once and
starts the node's tasks side by side (Crux: mpiexec --ppn 1; Perlmutter: one process per
node from the IRI); task folders and logs, pinning, TMPDIR, exit codes, the walltime stop."""
import copy
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from helpers import (
    HOST_PATH,
    record_entries,
    run_job,
    run_job_env,
    run_nodes,
    test_site,
    workflow,
)

from ferret import adopt, record
from ferret.jobscript import TASK_LABEL_RE

CRUX, PM = test_site("crux"), test_site("perlmutter")


# A stand-in for PALS mpiexec: -n N --ppn K CMD... runs CMD once per rank with PALS_RANKID set (one
# after another, so the test output is in order), each "node" but the first with its own host name
# (FAKE_HOST, read by the stand-in hostname), and exits with the highest exit code. Its arguments go to a file.
MPIEXEC = r'''#!/bin/bash
echo "$*" > "$MPIEXEC_ARGS"
n=1; ppn=1
while [ $# -gt 0 ]; do
    case "$1" in
        -n) n=$2; shift 2 ;; --ppn) ppn=$2; shift 2 ;; *) break ;;
    esac
done
rc=0
for ((r = 0; r < n; r++)); do
    node=$(( r / ppn )); [ "$node" = 0 ] && unset FAKE_HOST || export FAKE_HOST="nid-node$node"   # node 0: the real host
    PALS_RANKID=$r "$@"; c=$?
    [ $c -gt $rc ] && rc=$c
done
exit $rc
'''


SCRIPT = '''#!/bin/bash
cd "$FERRET_RUN_DIR"     # all tasks write to one out/ (each runs in its own task_<N>/ otherwise)
mkdir -p out && echo "task $FERRET_TASK on $(hostname -s)" > "out/$FERRET_TASK.txt"
echo "hello from $FERRET_TASK"
[ "$FERRET_TASK" = "${FAIL_TASK:-none}" ] && exit 7
exit 0
'''


def _crux_job(tmp_path, sets, script=SCRIPT, site=CRUX):
    wf = workflow(tmp_path)
    (wf / "t.sh").write_text(script)
    jobs, _ = adopt.plan(wf / "t.sh", [], site, presets=["none"], container=adopt.Container("none"), sets=sets)
    return jobs[0]


def _run(tmp_path, job, **env):
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    (tools / "mpiexec").write_text(MPIEXEC)
    (tools / "mpiexec").chmod(0o755)
    args = tmp_path / "mpiexec_args.txt"
    import os
    res = run_job(adopt.write(job, tmp_path / "b"), tmp_path, rank=0,
                  extra_env={"HOME": str(tmp_path), "PATH": f"{tools}:{os.environ['PATH']}",
                             "MPIEXEC_ARGS": str(args), **env})
    return res, (args.read_text().strip() if args.exists() else None)


def _crux_with_launch_paths(paths):
    site = copy.deepcopy(CRUX)
    site["software"].update(launch_paths=paths, launch_module_sets=[])
    return site


OWN_DIR_SCRIPT = '''#!/bin/bash
cat input.txt > copy.txt                 # an input of the working directory, read through a link
echo "task $FERRET_TASK" > log.EVNTtoHITS   # the same name in every task: no clash in its own folder
pwd > where.txt
'''


def _own_dir_run(tmp_path, outputs):
    wf = workflow(tmp_path)
    (wf / "t.sh").write_text(OWN_DIR_SCRIPT)
    (wf / "input.txt").write_text("shared input\n")
    jobs, _ = adopt.plan(wf / "t.sh", [], CRUX, presets=["none"], container=adopt.Container("none"),
                         sets=["resources.n_task_per_node=2"], placement=adopt.Placement(upload_dir=wf),
                         outputs=outputs)
    return _run(tmp_path, jobs[0])


def test_a_launched_leader_takes_its_node_from_the_launcher(tmp_path):
    """A node leader started by mpiexec (FERRET_LAUNCHED) is node PALS_RANKID, and its tasks are
    numbered from node x tasks per node (here 1 per node: task 3)."""
    (tmp_path / "plain.sh").write_text('#!/bin/bash\necho "task $FERRET_TASK node $FERRET_NODE"\n')
    jobs, _ = adopt.plan(tmp_path / "plain.sh", [], CRUX, presets=["none"], container=adopt.Container("none"))
    bundle = adopt.write(jobs[0], tmp_path / "b")
    res = run_job_env(bundle, tmp_path, {"HOME": str(tmp_path), "PALS_RANKID": "3", "FERRET_LAUNCHED": "1"})
    assert res.returncode == 0, res.stderr                                 # a launched leader ends with 0
    assert "[ferret batch] node 3:" in res.stderr and "task 3 node 3" in res.stdout


def test_crux_starts_one_leader_per_node_and_each_starts_its_tasks(tmp_path):
    job = _crux_job(tmp_path, ["resources.n_node=2", "resources.n_task_per_node=2"])
    assert any(n.startswith("tasks: 4 copies of the script (2 per node on 2 node(s)): one node leader per "
                            "node, started by the site batch script (mpiexec") for n in job.request.notes)
    res, args = _run(tmp_path, job)
    assert res.returncode == 0, res.stderr
    assert args.startswith("-n 2 --ppn 1 env FERRET_LAUNCHED=1 bash")
    run = tmp_path / "run0"
    assert sorted(p.name for p in (run / "out").iterdir()) == ["0.txt", "1.txt", "2.txt", "3.txt"]
    for t in range(4):                                     # each line stamped with its own task
        assert f"[task {t}] hello from {t}" in res.stdout
    assert "| hello" not in res.stdout                     # the task prefix is taken off
    assert "starting 2 node leaders (4 tasks, 2 per node)" in res.stderr
    assert "node 1: tasks 2..3 side by side" in res.stderr
    assert "all 2 node leaders ended: exit code 0" in res.stderr


def test_without_a_launcher(tmp_path):
    """One node needs no launcher for several tasks, and a single task does not use it."""
    base = tmp_path
    # ---- one node needs no launcher for several tasks
    tmp_path = base / "1"
    tmp_path.mkdir()
    job = _crux_job(tmp_path, ["resources.n_task_per_node=3"])
    res, args = _run(tmp_path, job)
    assert res.returncode == 0, res.stderr
    assert args is None                                    # the leader starts all three itself
    assert sorted(p.name for p in (tmp_path / "run0" / "out").iterdir()) == ["0.txt", "1.txt", "2.txt"]
    # ---- a single task does not use the launcher
    tmp_path = base / "2"
    tmp_path.mkdir()
    job = _crux_job(tmp_path, [])
    assert not any(n.startswith("tasks:") for n in job.request.notes)
    assert "export FERRET_LABEL_RANK_RE" not in job.job["template_vars"]["command"]
    res, args = _run(tmp_path, job)
    assert res.returncode == 0 and args is None and "[task 0] hello from 0" in res.stdout
    assert "0| " not in res.stdout                         # no prefix for a single task


def test_cpus_per_task(tmp_path):
    """n_cpu_per_task sizes the request and pins each task to its own CPUs; a task that cannot be pinned still runs."""
    base = tmp_path
    # ---- cpus per task sizes the request
    tmp_path = base / "1"
    tmp_path.mkdir()
    job = _crux_job(tmp_path, ["resources.n_task_per_node=4", "resources.n_cpu_per_task=8"])
    assert job.job["resources"]["n_core_per_node"] == 32                    # 4 tasks x 8 CPUs
    assert "FERRET_N_NODE=1 FERRET_N_TASK_PER_NODE=4 FERRET_N_TASK=4 FERRET_N_CPU_PER_TASK=8" in job.job["template_vars"]["command"]
    # ---- each task runs on its own cpus
    tmp_path = base / "2"
    tmp_path.mkdir()
    cpus = sorted(os.sched_getaffinity(0))
    script = '#!/bin/bash\ncd "$FERRET_RUN_DIR"; mkdir -p out; awk \'/^Cpus_allowed_list:/ {print $2}\' /proc/self/status > "out/$FERRET_TASK.cpus"\n'
    if len(cpus) < 2 or not shutil.which("taskset"):
        return
    job = _crux_job(tmp_path, ["resources.n_task_per_node=2", "resources.n_cpu_per_task=1"], script=script)
    res, _ = _run(tmp_path, job)
    assert res.returncode == 0, res.stderr
    out = tmp_path / "run0" / "out"
    assert [(out / f"{t}.cpus").read_text().strip() for t in (0, 1)] == [str(cpus[0]), str(cpus[1])]
    # ---- a task that cannot be pinned still runs
    tmp_path = base / "3"
    tmp_path.mkdir()
    job = _crux_job(tmp_path, ["resources.n_task_per_node=2", "resources.n_cpu_per_task=100000"])
    res, _ = _run(tmp_path, job)
    assert res.returncode == 0, res.stderr
    assert "tasks not pinned" in res.stderr and "[task 1] hello from 1" in res.stdout


def test_task_failures(tmp_path):
    """One failing task fails the job (its code) and keeps the scratch; on another node it does not stop
        the rest (Crux 2026-11-30, job 382015: 143)."""
    base = tmp_path
    # ---- one failing task fails the job and keeps the scratch
    tmp_path = base / "1"
    tmp_path.mkdir()
    job = _crux_job(tmp_path, ["resources.n_task_per_node=3"])
    res, _ = _run(tmp_path, job, FAIL_TASK="1")
    assert res.returncode == 7 and "end: task 1 failed (exit 7)" in res.stderr
    assert (tmp_path / "run0" / ".ferret").is_dir()                         # scratch.keep: on_failure
    assert sorted((tmp_path / "run0" / ".ferret" / "done.txt").read_text().split("\n")) == ["", "0 0", "1 7", "2 0"]
    # ---- a failing task on another node does not stop the rest
    # Crux 2026-11-30 (job 382015): one rank failing made mpiexec kill the others (143). Leaders
    # end with 0; every task finishes, and the job ends with the failed task's code.
    tmp_path = base / "2"
    tmp_path.mkdir()
    job = _crux_job(tmp_path, ["resources.n_node=2", "resources.n_task_per_node=2"])
    res, _ = _run(tmp_path, job, FAIL_TASK="2")
    assert res.returncode == 7, res.stderr
    assert sorted(p.name for p in (tmp_path / "run0" / "out").iterdir()) == ["0.txt", "1.txt", "2.txt", "3.txt"]
    assert "all 2 node leaders ended: exit code 7" in res.stderr


def test_perlmutter_asks_the_iri_for_one_leader_per_node(tmp_path):
    job = _crux_job(tmp_path, ["resources.n_node=2", "resources.n_task_per_node=4"], site=PM)
    assert job.job["resources"]["n_process_per_node"] == 1                    # the leader
    assert any("one node leader per node, started by the facility's IRI (srun)" in n
               and "FERRET_TASK 0..7" in n for n in job.request.notes)
    cmd = job.job["template_vars"]["command"]
    assert "FERRET_N_NODE=2 FERRET_N_TASK_PER_NODE=4 FERRET_N_TASK=8" in cmd and "export FERRET_LABEL_RANK_RE" in cmd
    assert "launch=(" not in (job.extra_files.get("ferret_perlmutter.sbatch") or "")


def test_perlmutter_a_failed_task_ends_its_copy_with_0_and_task_0_packs(tmp_path):
    """Perlmutter 2026-11-30 (job 62317827): a failed task's copy ended non-zero, Slurm cancelled the
    step, task 0 was killed and no jobrecord.tgz came back. Now only task 0 ends non-zero."""
    wf = workflow(tmp_path)
    (wf / "t.sh").write_text(SCRIPT)
    jobs, _ = adopt.plan(wf / "t.sh", [], PM, presets=["none"], container=adopt.Container("none"),
                         sets=["resources.n_node=2", "resources.n_task_per_node=2"], record=True)
    out = run_nodes(tmp_path, jobs[0], 2, FAIL_TASK="3")
    assert out[1].returncode == 0, out[1].stderr                             # node 1 held the failed task
    assert out[0].returncode == 7 and "end: task 3 failed (exit 7)" in out[0].stderr
    assert (tmp_path / "run0" / "jobrecord.tgz").exists()
    assert sorted(p.name for p in (tmp_path / "run0" / "out").iterdir()) == ["0.txt", "1.txt", "2.txt", "3.txt"]


def test_task_stamping(tmp_path):
    """The task starter's prefix (<task>| ) is read by the stamping, perl or bash."""
    # ---- the bash stamping reads the task prefix too
    # Without perl the bash filter stamps; it takes the task starter's prefix off the same way.
    from ferret.jobscript import log_lines
    script = "\n".join(log_lines(label=True)) + "\nprintf '2| from two\\nplain\\n' | FERRET_LABEL_HOW=bash ferret_label\n"
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                         env={"PATH": HOST_PATH, "FERRET_LABEL_RANK_RE": TASK_LABEL_RE}).stdout
    assert "[task 2] from two" in out and "[task 0] plain" in out
    # ---- the task label pattern reads a starter line
    import re
    m = re.match(TASK_LABEL_RE, "12| FERRET_TASK=12 on x1000c5s7b0n0")
    assert m and m.group(1) == "12"


def test_the_launcher(tmp_path):
    """Crux 2026-11-28 (job 381545): mpiexec was not on the job's PATH. The profile's launch_paths
        (wildcards allowed) are tried; none anywhere stops with a clear error (exit 95); a site without
        software.launch_nodes says only the first node runs."""
    base = tmp_path
    # ---- the launcher is found in the profiles launch paths
    # Crux 2026-11-28 (job 381545): mpiexec was not on the job's PATH. The profile's launch_paths
    # (wildcards allowed) are tried before the job gives up.
    tmp_path = base / "1"
    tmp_path.mkdir()
    pals = tmp_path / "opt" / "pals" / "1.4" / "bin"
    pals.mkdir(parents=True)
    (pals / "mpiexec").write_text(MPIEXEC)
    (pals / "mpiexec").chmod(0o755)
    site = _crux_with_launch_paths([str(tmp_path / "opt" / "pals" / "*" / "bin")])
    job = _crux_job(tmp_path, ["resources.n_node=2"], site=site)
    args = tmp_path / "mpiexec_args.txt"
    res = run_job(adopt.write(job, tmp_path / "b"), tmp_path, rank=0,
                  extra_env={"HOME": str(tmp_path), "PATH": os.environ["PATH"], "MPIEXEC_ARGS": str(args)})
    assert res.returncode == 0, res.stderr
    assert f"launcher: {pals}/mpiexec" in res.stderr and "[task 1] hello from 1" in res.stdout
    # ---- no launcher anywhere stops with a clear error
    tmp_path = base / "2"
    tmp_path.mkdir()
    site = _crux_with_launch_paths([str(tmp_path / "nowhere")])
    job = _crux_job(tmp_path, ["resources.n_node=2"], site=site)
    res = run_job(adopt.write(job, tmp_path / "b"), tmp_path, rank=0,
                  extra_env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]})
    assert res.returncode == 95                       # exitcodes.JOB.NO_LAUNCHER
    assert f"ERROR: mpiexec not found (PATH, {tmp_path / 'nowhere'}); cannot start 2 tasks on 2 nodes" in res.stderr
    assert "command not found" not in res.stderr
    assert "going on after" not in res.stderr         # both tasks noted (95): task 0 does not wait
    # ---- a site without a launcher says only the first node runs
    tmp_path = base / "3"
    tmp_path.mkdir()
    site = copy.deepcopy(CRUX)
    site["software"].pop("launch_nodes")
    job = _crux_job(tmp_path, ["resources.n_node=2"], site=site)
    assert any("has no software.launch_nodes: only the first node's tasks run" in n for n in job.request.notes)


def test_a_tmpdir_the_container_cannot_see_is_replaced(tmp_path):
    """Crux 2026-11-30 (job 382015): PALS set TMPDIR=/var/run/palsd/<id>/tmp, invisible in the
    container; cvmfsexec then wrote to / (read-only). Each task gets a TMPDIR of its own."""
    site = copy.deepcopy(CRUX)
    site["software"]["tmpdir"] = str(tmp_path / "node_tmp")
    script = '#!/bin/bash\ncd "$FERRET_RUN_DIR"; mkdir -p out; echo "$TMPDIR" > "out/$FERRET_TASK.tmp"; [ -d "$TMPDIR" ]\n'
    job = _crux_job(tmp_path, ["resources.n_task_per_node=2"], script=script, site=site)
    res, _ = _run(tmp_path, job, TMPDIR="/var/run/palsd/abc/tmp")
    assert res.returncode == 0, res.stderr
    assert "TMPDIR: /var/run/palsd/abc/tmp is not usable here" in res.stderr
    out = tmp_path / "run0" / "out"
    assert [(out / f"{t}.tmp").read_text().strip() for t in (0, 1)] == \
        [str(tmp_path / "node_tmp" / f"ferret_task{t}") for t in (0, 1)]
    assert not (tmp_path / "node_tmp" / "ferret_task0").exists()        # removed after the task


def test_the_record_of_a_job_with_several_tasks(tmp_path):
    """The record of several tasks: every node, the run directory without Ferret's folder, what each task
        used, each task's cgroup."""
    base = tmp_path
    # ---- every node is in the record when the batch script starts the copies
    # Crux 2026-11-28: the job script ran on the first node only, so the record had one node of two.
    # Each other node's leader records its own hardware (a stand-in `hostname` per node).
    tmp_path = base / "1"
    tmp_path.mkdir()
    import tarfile
    wf = workflow(tmp_path)
    (wf / "t.sh").write_text(SCRIPT)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "hostname").write_text('#!/bin/bash\n[ -n "$FAKE_HOST" ] && { echo "$FAKE_HOST"; exit 0; }\nexec /bin/hostname "$@"\n')
    (tools / "hostname").chmod(0o755)
    jobs, _ = adopt.plan(wf / "t.sh", [], CRUX, presets=["none"], container=adopt.Container("none"),
                         sets=["resources.n_node=2", "resources.n_task_per_node=2"], record=True)
    res, _ = _run(tmp_path, jobs[0])
    assert res.returncode == 0, res.stderr
    with tarfile.open(tmp_path / "run0" / "jobrecord.tgz") as tf:
        node_files = [n for n in tf.getnames() if n.startswith("jobinfo/nodes/") and n.endswith(".txt")]
    hosts = sorted(Path(n).stem for n in node_files)
    assert len(hosts) == 2 and "nid-node1" in hosts                      # both nodes, the first not twice
    assert len(node_files) == 2                                          # one file per node
    # ---- the run directory count leaves out ferrets own folder
    # Crux 2026-11-28 (job 381548): "59 files" counted .ferret/ (helper scripts, marks, the record
    # itself) and directories. The job's own files are counted apart from Ferret's folder.
    tmp_path = base / "2"
    tmp_path.mkdir()
    job = _crux_job(tmp_path, ["resources.n_task_per_node=2"])
    jobs, _ = adopt.plan(Path(job.source), [], CRUX, presets=["none"], container=adopt.Container("none"),
                         sets=["resources.n_task_per_node=2"], record=True)
    res, _ = _run(tmp_path, jobs[0])
    assert res.returncode == 0, res.stderr
    run = tmp_path / "run0"
    rec = record.from_archive(run / "jobrecord.tgz")
    st = rec["storage"]
    usage = record_entries(run / "jobrecord.tgz")["storage/usage_end.txt"]
    assert "ferret_scratch files=" in usage
    job_files = [p for p in run.rglob("*") if p.is_file() and not p.is_symlink() and ".ferret" not in p.parts]   # task_<N>/ links are not files
    # at the end of the job: everything but .ferret/ and the two archives packed after the count
    assert st["run_dir_files"] == len([p for p in job_files if p.name not in ("results.tgz", "jobrecord.tgz")])
    assert st["ferret_scratch_inodes"] > 0
    assert "files," in "\n".join(record.summary(rec)) and "in Ferret's .ferret/, removed at the end" in "\n".join(record.summary(rec))
    # ---- every task reports what it used
    # record.usage: one usage line per task, each with its own task number and exit code, and the
    # job totals in the record (MetricLex 9.3: Perlmutter's IRI report has no per-step accounting).
    tmp_path = base / "3"
    tmp_path.mkdir()
    job = _crux_job(tmp_path, ["resources.n_node=2", "resources.n_task_per_node=2"])
    res, _ = _run(tmp_path, job, FAIL_TASK="2")
    assert res.returncode == 7
    rec = record.from_archive(tmp_path / "run0" / "jobrecord.tgz")
    tasks = rec["usage"]["tasks"]
    assert [t["task"] for t in tasks] == [0, 1, 2, 3]
    assert [t["exit_code"] for t in tasks] == [0, 0, 7, 0]
    assert rec["usage"]["job"]["tasks_reported"] == 4 and rec["usage"]["job"]["max_process_rss_kb"] > 0
    assert "over 4 task(s)" in "\n".join(record.summary(rec))
    # ---- each task notes its cgroup in the record
    tmp_path = base / "4"
    tmp_path.mkdir()
    site = copy.deepcopy(CRUX)
    site["software"]["job_cgroup"] = str(tmp_path / "no_such_cgroup")
    wf = workflow(tmp_path)
    (wf / "t.sh").write_text(SCRIPT)
    jobs, _ = adopt.plan(wf / "t.sh", [], site, presets=["none"], container=adopt.Container("none"),
                         sets=["resources.n_task_per_node=2"], record=True)
    res, _ = _run(tmp_path, jobs[0])
    assert res.returncode == 0, res.stderr
    rec = record.from_archive(tmp_path / "run0" / "jobrecord.tgz")
    tasks = rec["task_cgroups"]
    assert [t["task"] for t in tasks] == [0, 1] and all(t["job_cgroup_seen"] == "no" for t in tasks)
    assert "not in the job's cgroup" in "\n".join(record.summary(rec))


def test_walltime_signals(tmp_path):
    """A walltime signal (SIGTERM to the whole job): the measured task still gets it, every task notes its
        code (no SIGPIPE), and task 0 packs at once instead of waiting for the others."""
    base = tmp_path
    # ---- the measured task still gets the walltime signal
    # At walltime the scheduler sends SIGTERM to the job's processes (the process group); the
    # measuring parent must not get in the way: the script still gets it, its exit code still counts.
    tmp_path = base / "1"
    tmp_path.mkdir()
    import os
    import signal
    import subprocess
    import time
    script = tmp_path / "w.sh"
    script.write_text('#!/bin/bash\ntrap \'echo got-term > "$OUT"; exit 143\' TERM\n'
                      'echo ready > "$OUT.ready"\nwhile :; do sleep 0.1; done\n')
    job = _crux_job(tmp_path, [], script=script.read_text())
    bundle = adopt.write(job, tmp_path / "b")
    batch = next(f for f in bundle.iterdir() if f.is_file() and "MEASURE_PY" in f.read_text(errors="replace"))
    out = tmp_path / "sig.txt"
    env = {**os.environ, "OUT": str(out), "FERRET_RUN_DIR": str(tmp_path), "FERRET_SCRATCH": str(tmp_path / ".f"),
           "FERRET_CONTAINER": ""}                         # on the node, as Container("none") exports
    payload = tmp_path / "p.sh"
    payload.write_text(script.read_text())
    p = subprocess.Popen(["bash", str(batch), str(payload)], env=env, cwd=tmp_path,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    for _ in range(100):
        if Path(f"{out}.ready").exists():
            break
        time.sleep(0.05)
    os.killpg(p.pid, signal.SIGTERM)                    # the whole group, as the scheduler does
    assert p.wait(timeout=10) == 143
    assert out.read_text().strip() == "got-term"
    assert (tmp_path / ".f" / "jobinfo" / "usage.tsv").read_text().split("\t")[2] == "143"
    # ---- a walltime signal reaches every task and each notes its code
    # Two tasks on one node, SIGTERM to the whole job (as the scheduler does at walltime): both tasks
    # get it, both note 143 in done.txt, and their last lines still come out (no SIGPIPE, 141).
    tmp_path = base / "2"
    tmp_path.mkdir()
    script = ('#!/bin/bash\ntrap \'echo "task $FERRET_TASK stopping"; exit 143\' TERM\n'
              'mkdir -p "$OUT"; : > "$OUT/ready.$FERRET_TASK"\nwhile :; do sleep 0.1; done\n')
    job = _crux_job(tmp_path, ["resources.n_task_per_node=2"], script=script)
    bundle = adopt.write(job, tmp_path / "b")
    batch = next(f for f in bundle.iterdir() if f.is_file() and "MEASURE_PY" in f.read_text(errors="replace"))
    out, scratch = tmp_path / "out", tmp_path / ".f"
    payload = tmp_path / "p.sh"
    payload.write_text(script)
    env = {**os.environ, "OUT": str(out), "FERRET_RUN_DIR": str(tmp_path), "FERRET_SCRATCH": str(scratch),
           "FERRET_CONTAINER": "", "FERRET_N_TASK_PER_NODE": "2", "FERRET_N_NODE": "1"}
    p = subprocess.Popen(["bash", str(batch), str(payload)], env=env, cwd=tmp_path, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, text=True, start_new_session=True)
    for _ in range(200):
        if (out / "ready.0").exists() and (out / "ready.1").exists():
            break
        time.sleep(0.05)
    os.killpg(p.pid, signal.SIGTERM)
    stdout, _ = p.communicate(timeout=20)
    assert p.returncode == 143
    assert sorted((scratch / "done.txt").read_text().split("\n")) == ["", "0 143", "1 143"]
    assert "0| task 0 stopping" in stdout and "1| task 1 stopping" in stdout
    # ---- a walltime signal makes task 0 pack without waiting
    # The job script notes SIGTERM; task 0 then packs the record at once instead of waiting up to
    # node_wait_s for tasks that are being stopped as well.
    tmp_path = base / "3"
    tmp_path.mkdir()
    site = copy.deepcopy(CRUX)
    site["batch"]["node_wait_s"] = 600
    script = '#!/bin/bash\ntrap "exit 143" TERM\n: > "$FERRET_RUN_DIR/ready"\nwhile :; do sleep 0.1; done\n'
    wf = workflow(tmp_path)
    (wf / "t.sh").write_text(script)
    jobs, _ = adopt.plan(wf / "t.sh", [], site, presets=["none"], container=adopt.Container("none"),
                         sets=["resources.n_node=2"], record=True)
    bundle = adopt.write(jobs[0], tmp_path / "b")
    spec = yaml.safe_load((bundle / "globusiri_job.yaml").read_text())
    run_dir = tmp_path / "run0"
    run_dir.mkdir()
    for name, path in spec["inputs"].items():
        shutil.copy(path, run_dir / name)
    js = run_dir / ".globusiri_job.sh"
    js.write_text(f"#!/bin/bash\nset -euo pipefail\ncd {run_dir}\n" + spec["template_vars"]["command"])
    # no launcher on the PATH would stop the job; give the stand-in that runs node 0 only
    tools = tmp_path / "tools"
    tools.mkdir()
    # a launcher that ends normally though node 1 never reported (still stuck, say): task 0 would wait
    (tools / "mpiexec").write_text('#!/bin/bash\ntrap true TERM\nshift 4\nPALS_RANKID=0 "$@"\nexit 0\n')
    (tools / "mpiexec").chmod(0o755)
    p = subprocess.Popen(["bash", str(js)], env={"PATH": f"{tools}:{HOST_PATH}", "HOME": str(tmp_path)},
                         stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, start_new_session=True)
    for _ in range(200):
        if (run_dir / "ready").exists():
            break
        time.sleep(0.05)
    os.killpg(p.pid, signal.SIGTERM)
    _, err = p.communicate(timeout=30)
    assert p.returncode == 143, err
    assert "the job was told to stop (SIGTERM)" in err and "(the job was told to stop)" in err
    assert (run_dir / "jobrecord.tgz").exists()


def test_task_folders_and_logs(tmp_path, monkeypatch):
    """Perlmutter 2026-12-01: four copies of an ATLAS test in one directory overwrote each other's files.
        Each task runs in task_<N>/work/ (links to the starting files) and logs to task_<N>/script.log;
        tasks.dir=shared keeps one directory; the names come from the settings."""
    base = tmp_path
    # ---- each task runs in a folder of its own
    # Perlmutter 2026-12-01: four copies of an ATLAS test in one directory overwrote each other's
    # runwrapper ("Text file busy"), logs and HITS file. Each task now runs in task_<N>/.
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import outputs as O
    res, _ = _own_dir_run(tmp_path, O.resolve())
    assert res.returncode == 0, res.stderr
    run = tmp_path / "run0"
    for t in (0, 1):
        d = run / f"task_{t}" / "work"
        assert (d / "log.EVNTtoHITS").read_text() == f"task {t}\n"
        assert (d / "copy.txt").read_text() == "shared input\n" and (d / "input.txt").is_symlink()
        assert (d / "where.txt").read_text().strip() == str(d)
        assert (d / "t.sh").is_file() and not (d / "t.sh").is_symlink()    # the script: a copy (12-15)
        for name in ("task_0", ".ferret", "ferret_label.pl", "ferret_record.sh"):   # not linked (no_links)
            assert not (d / name).exists()
    assert not (run / "log.EVNTtoHITS").exists()
    # ---- tasks can share the working directory
    tmp_path = base / "2"
    tmp_path.mkdir()
    res, _ = _own_dir_run(tmp_path, O.resolve(["tasks.dir=shared"]))
    assert res.returncode == 0, res.stderr
    run = tmp_path / "run0"
    assert (run / "log.EVNTtoHITS").exists() and not (run / "task_0" / "work").exists()
    assert (run / "task_0" / "script.log").exists()                          # the log has its folder still
    # ---- the task folder names come from the settings
    tmp_path = base / "3"
    tmp_path.mkdir()
    real = O.settings
    monkeypatch.setattr(O, "settings", lambda: {**real(), "tasks": {"folder": "copy", "work_dir": "run", "log": "out.txt"}})
    script = '#!/bin/bash\npwd\n'
    job = _crux_job(tmp_path, ["resources.n_task_per_node=2"], script=script)
    res, _ = _run(tmp_path, job)
    assert res.returncode == 0, res.stderr
    run = tmp_path / "run0"
    assert (run / "copy1" / "out.txt").read_text().strip() == str(run / "copy1" / "run")



def test_a_job_names_its_task_folders_and_logs(tmp_path):
    """hpcb (2026-12-03): one folder per instance, inst_NNN/payload.log, in an order that sorts right
    (inst_010 after inst_002): --output tasks.folder, tasks.width and tasks.log set them per job, as
    tasks.dir already could; bad values stop at planning."""
    from ferret import outputs as O
    out = O.resolve(["tasks.folder=inst_", "tasks.width=3", "tasks.log=payload.log"])
    assert (out["tasks.folder"], out["tasks.width"], out["tasks.log"]) == ("inst_", 3, "payload.log")
    assert O.task_folder(O.task_settings(out=out), 7) == "inst_007"
    assert O.task_folder(O.task_settings(), 7) == "task_7"                    # default: no padding
    res, _ = _own_dir_run(tmp_path, out)
    assert res.returncode == 0, res.stderr
    run = tmp_path / "run0"
    for t in (0, 1):
        assert (run / f"inst_00{t}" / "payload.log").exists()
        assert (run / f"inst_00{t}" / "work" / "log.EVNTtoHITS").read_text() == f"task {t}\n"
    assert not list(run.glob("task_*"))
    for bad, msg in (("tasks.width=x", "a number of digits"), ("tasks.width=12", "0 \\(no padding\\) to 9"),
                     ("tasks.folder=a/b", "a plain name"), ("tasks.log=..", "a plain name")):
        with pytest.raises(ValueError, match=msg):
            O.resolve([bad])

def test_each_task_has_a_log_and_its_leftovers_cannot_hold_the_job(tmp_path):
    """Crux 2026-12-01 (job 382150): the job did not end after the tasks did. A task that leaves a
    process behind holding its output must not keep the job open: the task writes to its log in a
    session of its own, and what it leaves running is stopped when it ends."""
    import time
    script = ('#!/bin/bash\necho "task $FERRET_TASK says hi"; echo "to stderr" >&2\n'
              '( sleep 300; echo late ) &        # a leftover holding the output\nexit 3\n')
    job = _crux_job(tmp_path, ["resources.n_task_per_node=2"], script=script)
    start = time.time()
    res, _ = _run(tmp_path, job)
    assert time.time() - start < 60 and res.returncode == 3, res.stderr
    run = tmp_path / "run0"
    for t in (0, 1):
        log = (run / f"task_{t}" / "script.log").read_text()
        assert f"task {t} says hi" in log and "to stderr" in log
        assert f"[task {t}] task {t} says hi" in res.stdout
    assert "stopping what it left running" in res.stderr


def test_the_walltime_stop(tmp_path):
    """walltime_stop: the plan follows the settings (5 min, at most 10 %, SIGTERM, REACHEDMAXTIME 1213);
        the job script says when; the tasks are stopped, the ones that ignore it killed, and the record says so."""
    base = tmp_path
    # ---- the walltime stop plan follows the settings
    from ferret import early_stop as E
    p = E.plan(1800)                                         # 30 m: 5 m capped at 10 % = 180 s
    assert (p["before_s"], p["signal"], p["grace_s"]) == (180, "TERM", 60)
    assert (p["reason"]["code"], p["reason"]["name"], p["signal_code"]) == (1213, "REACHEDMAXTIME", 1201)
    assert E.plan(7200)["before_s"] == 300                   # 2 h: 5 m
    assert E.plan(1800, {"before": "10m", "at_most": "100%", "signal": "SIGUSR1"})["before_s"] == 600
    assert E.plan(1800, {"signal": "usr1"})["signal_code"] == 1207
    assert E.plan(1800, {"before": "0"}) is None and E.plan(None) is None
    with pytest.raises(ValueError):
        E.plan(600, {"before": "20m", "at_most": "100%"})
    with pytest.raises(ValueError):
        E.signal_name("NOPE")
    # ---- the job says when it stops the tasks
    tmp_path = base / "2"
    tmp_path.mkdir()
    job = _crux_job(tmp_path, ["resources.walltime=30m"])
    cmd = job.job["template_vars"]["command"]
    assert "export FERRET_STOP_AT=$(( $(date +%s) + 1620 )) FERRET_STOP_SIGNAL=TERM FERRET_STOP_GRACE_S=60" in cmd
    assert "FERRET_STOP_REASON='1213 REACHEDMAXTIME'" in cmd
    shown = "\n".join(adopt.describe(job))
    assert "stop    : walltime stop: SIGTERM to every task 180 s before the walltime ends" in shown
    # ---- tasks are stopped before the walltime and the record says so
    # The task starter stops every task at FERRET_STOP_AT with the signal, SIGKILLs what ignores it
    # after the grace, and the job then ends by itself: codes noted, record packed.
    tmp_path = base / "3"
    tmp_path.mkdir()
    script = ('#!/bin/bash\n[ "$FERRET_TASK" = 1 ] && trap "" USR1   # task 1 ignores it: SIGKILL\n'
              'echo "task $FERRET_TASK running"; while :; do sleep 0.2; done\n')
    wf = workflow(tmp_path)
    (wf / "t.sh").write_text(script)
    jobs, _ = adopt.plan(wf / "t.sh", [], CRUX, presets=["none"], container=adopt.Container("none"),
                         sets=["resources.n_task_per_node=2", "resources.walltime=1m"], record=True,
                         stop={"before": "57s", "at_most": "100%", "signal": "USR1"})
    job = jobs[0]
    job.job["template_vars"]["command"] = job.job["template_vars"]["command"].replace(
        "FERRET_STOP_GRACE_S=60", "FERRET_STOP_GRACE_S=2")
    res, _ = _run(tmp_path, job)
    run = tmp_path / "run0"
    assert res.returncode == 138, res.stderr                 # task 0: 128 + SIGUSR1 (10)
    assert "the walltime ends soon: stopping them with SIGUSR1 (1213 REACHEDMAXTIME)" in res.stderr
    assert "task 1: still running 2 s after SIGUSR1: SIGKILL" in res.stderr
    rec = record.from_archive(run / "jobrecord.tgz")
    assert rec["stop"]["signal"] == "USR1" and rec["stop"]["reason_code"] == 1213 and rec["stop"]["signal_code"] == 1207
    assert any(line.startswith("stopped before the walltime: SIGUSR1") for line in record.summary(rec))
    codes = sorted((run / ".ferret" / "done.txt").read_text().split("\n"))
    assert codes == ["", "0 138", "1 137"]




SELF_DIR_SCRIPT = '''#!/bin/bash
cd "$(dirname "$(readlink -f "$0")")"     # as ATLAS test scripts do: go to the script's own folder
pwd -P > where.txt
cat input.txt > copy.txt
'''


def test_a_script_that_goes_to_its_own_folder_stays_in_the_tasks(tmp_path):
    """Each task runs its own copy of the script (12-10, 12-15: tasks of a script that went to its
    own folder, followed through the link, all ran in the job's folder: 'Text file busy'); the
    inputs stay links; the copy is not packed into results.tgz."""
    wf = workflow(tmp_path)
    (wf / "t.sh").write_text(SELF_DIR_SCRIPT)
    (wf / "input.txt").write_text("shared input\n")
    jobs, _ = adopt.plan(wf / "t.sh", [], CRUX, presets=["none"], container=adopt.Container("none"),
                         sets=["resources.n_task_per_node=2"], placement=adopt.Placement(upload_dir=wf))
    res, _ = _run(tmp_path, jobs[0])
    assert res.returncode == 0, res.stderr
    run = tmp_path / "run0"
    for t in (0, 1):
        work = run / f"task_{t}" / "work"
        assert (work / "where.txt").read_text().strip() == str(work.resolve())
        assert (work / "t.sh").is_file() and not (work / "t.sh").is_symlink()
        assert (work / "input.txt").is_symlink() and (work / "copy.txt").read_text() == "shared input\n"
    assert not (run / "where.txt").exists()
    assert "wrote nothing in its own folder" not in res.stderr
    import tarfile
    with tarfile.open(run / "results.tgz") as tgz:
        names = tgz.getnames()
    assert any(n.endswith("task_0/work/where.txt") for n in names)
    assert not any(n.endswith("work/t.sh") for n in names)                      # the copy is not packed


def test_a_task_that_wrote_nothing_in_its_folder_is_said_with_a_sign(tmp_path):
    """A task that left nothing in its own folder gets a WARNING only with a sign that its script went
    elsewhere: files appeared in the job's own folder (SCRIPT writes out/ there on purpose), or the
    task failed. A script that only prints (its output is in its log, outside work/) gets none."""
    res, _ = _run(tmp_path, _crux_job(tmp_path, ["resources.n_task_per_node=2"]))
    assert res.returncode == 0, res.stderr
    for t in (0, 1):
        assert f"WARNING: task {t} wrote nothing in its own folder" in res.stderr
    assert "and files appeared in the job's own folder (out/" in res.stderr and "$FERRET_TASK_DIR" in res.stderr
    printing = '#!/bin/bash\necho "hello from $FERRET_TASK"\n[ "$FERRET_TASK" = "${FAIL_TASK:-none}" ] && exit 7\nexit 0\n'
    res, _ = _run(tmp_path / "p", _crux_job(tmp_path / "p", ["resources.n_task_per_node=2"], script=printing))
    assert res.returncode == 0 and "hello from 1" in res.stdout
    assert "wrote nothing in its own folder" not in res.stderr
    res, _ = _run(tmp_path / "f", _crux_job(tmp_path / "f", ["resources.n_task_per_node=2"], script=printing),
                  FAIL_TASK="1")
    assert "WARNING: task 1 wrote nothing in its own folder" in res.stderr and "and it failed (exit 7)" in res.stderr
    assert "WARNING: task 0 wrote nothing" not in res.stderr


PYCACHE_SCRIPT = '''#!/bin/bash
mkdir -p "$FERRET_RUN_DIR/__pycache__" __pycache__
echo cache > "$FERRET_RUN_DIR/__pycache__/sitecustomize.cpython-313.pyc"
echo cache > __pycache__/mod.cpython-313.pyc
echo result > out.txt
'''


def test_python_byte_code_caches_are_not_packed(tmp_path):
    """2026-12-29: the SPOT shim on PYTHONPATH left $FERRET_RUN_DIR/__pycache__ in the results.
    Byte-code caches are never packed, nor listed as left out."""
    wf = workflow(tmp_path)
    (wf / "t.sh").write_text(PYCACHE_SCRIPT)
    jobs, _ = adopt.plan(wf / "t.sh", [], CRUX, presets=["none"], container=adopt.Container("none"),
                         placement=adopt.Placement(upload_dir=wf))
    res, _ = _run(tmp_path, jobs[0])
    assert res.returncode == 0, res.stderr
    import tarfile
    with tarfile.open(tmp_path / "run0" / "results.tgz") as tgz:
        names = tgz.getnames()
        manifest = next((tgz.extractfile(n).read().decode() for n in names if n.endswith("results_manifest.txt")), "")
    assert any(n.endswith("work/out.txt") for n in names)
    assert not any(n.endswith(".pyc") for n in names), names
    assert ".pyc" not in manifest
