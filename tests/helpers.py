"""Helpers the test modules share: site profiles as a run sees them, a job run as the facility
runs it, a submit script's folder, archives, stand-ins for backends and cvmfsexec, ended runs."""
import atexit
import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import yaml


# ---------------------------------------------------------------- a PATH sealed off from the host

# Commands a job under test must never find on the machine running the tests: a test that wants one
# puts its own stand-in first (FAKE_SLURM, the apptainer stand-ins below). On lxplus apptainer is in
# /usr/bin, and on a facility's login node the scheduler's commands are, so with a plain
# PATH=/usr/bin:/bin the jobs found the host's own tools there instead of the stand-ins.
HOST_TOOLS_HIDDEN = frozenset({
    "apptainer", "singularity", "run-singularity",                             # container runtimes
    "sbatch", "srun", "salloc", "squeue", "sacct", "scontrol", "scancel",     # Slurm
    "qsub", "qstat", "qdel", "qalter", "pbsnodes",                            # PBS
    "mpiexec", "mpirun", "aprun",                                             # launchers
})


def _sealed_host_path() -> str:
    """A folder of links to every command in /usr/bin and /bin except HOST_TOOLS_HIDDEN, made once
    per test run (removed at exit): use HOST_PATH where a job needs the system's ordinary tools."""
    folder = Path(tempfile.mkdtemp(prefix="ferret-test-host-path-"))
    atexit.register(shutil.rmtree, folder, True)
    for system_dir in ("/usr/bin", "/bin"):
        try:
            entries = list(os.scandir(system_dir))
        except OSError:
            continue
        for entry in entries:
            link = folder / entry.name
            if entry.name in HOST_TOOLS_HIDDEN or link.exists() or link.is_symlink():
                continue                                   # hidden, or already linked (merged /usr)
            os.symlink(entry.path, link)
    return str(folder)


HOST_PATH = _sealed_host_path()

FIXTURES = Path(__file__).with_name("fixtures")
# The tests' GlobusIRI sites.yaml: the settings Ferret takes only from GlobusIRI (site.SHARED_KEYS).
GLOBUSIRI_SITES = FIXTURES / "globusiri_sites.yaml"
# A whole GlobusIRI sites.yaml (both sites, endpoints, e2e), as `globusiri init` writes it
GLOBUSIRI_SITES_FULL = FIXTURES / "globusiri_sites_full.yaml"
# Stand-ins for the facilities' commands (qstat, lfs; sacct, scontrol, sinfo, hostname; crontab)
FAKE_PBS, FAKE_SLURM, FAKE_CRON = (FIXTURES / "fake_env" / d for d in ("pbs", "slurm", "cron"))

# a batch script like fastchian_wf_perlmutter's submit_container_job.sh: #SBATCH defaults, then srun
BATCH = """#!/bin/bash
#SBATCH -N 1
#SBATCH -C cpu
#SBATCH -A m0000
#SBATCH -q regular
#SBATCH --time 05:59:00
#SBATCH --mail-type=ALL
echo "host setup"
srun -u --label "$@" &
wait
"""
# a driver like run_FastChain_test.sh: exports, loops, sbatch with flags that override #SBATCH
DRIVER = """#!/bin/bash
localdir="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
export release=Athena,25.0.50
export START_RUN=231
for nevt in 3 5; do
    sbatch -c 4 -q debug -t 00:10:00 -N 2 --ntasks 4 --ntasks-per-node 2 --job-name fc_$nevt \\
        --output=/tmp/x.out --export ALL ./batch.sh $localdir/payload.sh $nevt
done
"""
PAYLOAD = '#!/bin/bash\necho "run $(($START_RUN + $SLURM_PROCID)) release=$release nevt=$1 pwd=$PWD"\n'


# What a person sets in user/config.yaml for the profiles' required_settings (made-up paths; the
# tests that run a Crux job put their own stand-ins there, see crux_site).
USER_SITE_SETTINGS = """\
sites:
  crux:
    software:
      image: /images/el9.sif
    cvmfs:
      exe: /images/cvmfsexec_4.51_el9
"""


def test_site(name: str) -> dict:
    """A site profile as a real run sees it: Ferret's layers plus the tests' GlobusIRI sites.yaml."""
    from ferret.site import load
    return load(name, globusiri_sites=str(GLOBUSIRI_SITES))


test_site.__test__ = False                 # a helper, not a test



def record_entries(tgz) -> dict:
    """{entry: text} of a jobrecord.tgz in Ferret's record layout ("host/container.txt",
    "nodes/<host>/lscpu.json", "storage/usage_end.txt", ...), whichever layout it was written in:
    one file per entry (before job format 17) or sections of <folder>.txt."""
    import tarfile
    import tempfile
    from pathlib import Path

    from ferret.parsers import sections as read_sections
    out = {}
    with tempfile.TemporaryDirectory() as tmp, tarfile.open(tgz) as tf:
        tf.extractall(tmp, filter="data")
        info = Path(tmp) / "jobinfo"
        for f in sorted(p for p in info.rglob("*") if p.is_file()):
            rel = f.relative_to(info)
            sections = read_sections(f) if f.suffix == ".txt" and str(rel) not in ("env_full.txt",) else {}
            if sections:
                for name, text in sections.items():
                    out[f"{rel.with_suffix('')}/{name}"] = text
            else:
                out[str(rel)] = f.read_text(errors="replace")
    return out



def fake_cvmfsexec(path, mount_fail: str = "", ram_plugin: bool | str = True, mount_hang: str = "") -> None:
    """A self-extracting cvmfsexec stand-in laid out like the real one (Crux cvmfsexec_4.51_el9): a
    shell header, then a tar.gz after __TAR_BELOW__ whose cvmfsexec skips the repository names up
    to "--" and runs the command (exits 16, as a failed mount, when the variable named by
    `mount_fail` is set; never mounts, as a client waiting for a socket, when `mount_hang` is). It
    writes a CVMFS client log line to .cvmfsexec/log/atlas.cern.ch.log.
    ram_plugin: dist/ has CVMFS's in-memory cache plugin (a stand-in printing its usage; "broken": it
    cannot run, as with a missing library)."""
    import io
    import tarfile
    from pathlib import Path
    inner = ('#!/bin/bash\nHERE=$(cd "$(dirname "$0")" && pwd)\n'
             '[ "${1:-}" = -v ] && { echo 4.51; exit 0; }\n'          # cvmfsexec -v: its version, no mount
             # what the client would read: the server, proxy and cache lines of default.local
             'grep -E "^CVMFS_(SERVER_URL|HTTP_PROXY|CACHE_BASE|ALIEN_CACHE|CACHE_PRIMARY)" "$HERE/dist/etc/cvmfs/default.local"'
             ' > "$HERE/log/config_seen.txt" 2>/dev/null || mkdir -p "$HERE/log"\n'
             'mkdir -p "$HERE/log" && echo "(atlas.cern.ch) CernVM-FS: using HTTP proxy server(s) $http_proxy from'
             ' http_proxy environment" > "$HERE/log/atlas.cern.ch.log"\n'
             + (f'[ -n "${{{mount_fail}:-}}" ] && {{ echo "Failed to initialize root file catalog (16)" >&2; exit 16; }}\n'
                if mount_fail else "")
             + (f'[ -n "${{{mount_hang}:-}}" ] && {{ echo "Failed to connect to socket: No such file or directory" >&2; sleep 600; }}\n'
                if mount_hang else "")
             + 'while [ $# -gt 0 ] && [ "$1" != "--" ]; do shift; done; shift\nexec "$@"\n').encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("cvmfsexec")
        info.size, info.mode = len(inner), 0o755
        tar.addfile(info, io.BytesIO(inner))
        d = tarfile.TarInfo("dist/etc/cvmfs")
        d.type, d.mode = tarfile.DIRTYPE, 0o755
        tar.addfile(d)
        local = b'CVMFS_HTTP_PROXY="auto;DIRECT"\n'                # what makedist writes there
        f = tarfile.TarInfo("dist/etc/cvmfs/default.local")
        f.size, f.mode = len(local), 0o644
        tar.addfile(f, io.BytesIO(local))
        if ram_plugin:     # True: prints its usage, as the real one does without arguments; "broken": can't run
            body = (b'#!/bin/sh\necho "$0: error while loading shared libraries: libfoo.so.1" >&2; exit 127\n'
                    if ram_plugin == "broken" else b'#!/bin/sh\necho "$0 <config file>"; exit 1\n')
            plug = tarfile.TarInfo("dist/usr/libexec/cvmfs/cache/cvmfs_cache_ram")
            plug.size, plug.mode = len(body), 0o755
            tar.addfile(plug, io.BytesIO(body))
    header = ('#!/bin/bash\nBASEDIR="$(cd `dirname $0` && pwd)"\nBASE="$BASEDIR/.cvmfsexec"\n'
              'if [ $0 -nt $BASE ]; then\nrm -rf $BASE\nmkdir $BASE\n'
              'TAR_START="`awk \'/^__TAR_BELOW__/ {print NR + 1; exit 0; }\' $0`"\n'
              'tail -n+$TAR_START $0 | tar -xzf - -C $BASE\nfi\nexec $BASE/cvmfsexec "$@"\n__TAR_BELOW__\n').encode()
    Path(path).write_bytes(header + buf.getvalue())
    Path(path).chmod(0o755)



def workflow(tmp: Path) -> Path:
    """tmp/wf/: a submit script's folder (a batch script, a driver that sbatches it, a payload)."""
    wf = tmp / "wf"
    wf.mkdir(parents=True)
    for name, text in (("batch.sh", BATCH), ("driver.sh", DRIVER), ("payload.sh", PAYLOAD)):
        (wf / name).write_text(text)
        (wf / name).chmod(0o755)
    return wf



def run_job(bundle: Path, tmp: Path, rank: int, extra_env=None) -> subprocess.CompletedProcess:
    """What the facility does: GlobusIRI puts the inputs in the run dir and runs shell_job_template.sh
    (set -euo pipefail; cd run dir; <command>) once per task."""
    job = yaml.safe_load((bundle / "globusiri_job.yaml").read_text())
    run_dir = tmp / f"run{rank}"
    run_dir.mkdir()
    for name, path in job["inputs"].items():
        shutil.copy(path, run_dir / name)
    script = run_dir / ".globusiri_job.sh"
    script.write_text(f"#!/bin/bash\nset -euo pipefail\ncd {run_dir}\n" + job["template_vars"]["command"])
    env = {"PATH": HOST_PATH, "SLURM_PROCID": str(rank), **(extra_env or {})}
    return subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=30)



def run_nodes(tmp_path, job, nodes, timeout=60, **env):
    """Perlmutter: the IRI runs the command once per node, all in one run directory (tmp/run0). The
    other nodes first (they note their tasks' ends and are done), then node 0 (it waits, then packs).
    env adds to (or replaces) the job's environment; returns {node: CompletedProcess}."""
    from ferret import adopt
    bundle = adopt.write(job, tmp_path / "b")
    spec = yaml.safe_load((bundle / "globusiri_job.yaml").read_text())
    run_dir = tmp_path / "run0"
    run_dir.mkdir()
    for name, path in spec["inputs"].items():
        shutil.copy(path, run_dir / name)
    script = run_dir / ".globusiri_job.sh"
    script.write_text(f"#!/bin/bash\nset -euo pipefail\ncd {run_dir}\n" + spec["template_vars"]["command"])
    out = {}
    for node in [*range(1, nodes), 0]:
        out[node] = subprocess.run(["bash", str(script)], capture_output=True, text=True, timeout=timeout,
                                   env={"PATH": HOST_PATH, "HOME": str(tmp_path), "SLURM_PROCID": str(node),
                                        "SLURM_NODEID": str(node), "SLURM_NTASKS": str(nodes), **env})
    return out



def tar_names(tgz):
    import tarfile
    with tarfile.open(tgz) as tf:
        return sorted(m.name for m in tf.getmembers() if m.isfile())



def tar_text(tgz, name):
    import tarfile
    with tarfile.open(tgz) as tf:
        return tf.extractfile(name).read().decode()



def run_command(job: dict, tmp: Path, env: dict, name: str = "run") -> tuple[subprocess.CompletedProcess, Path]:
    """GlobusIRI on the facility: inputs in the run dir, shell_job_template.sh runs the command there."""
    run_dir = tmp / name
    run_dir.mkdir()
    for n, path in job["inputs"].items():
        shutil.copy(path, run_dir / n)
    script = run_dir / ".globusiri_job.sh"          # not a name a job input could have
    script.write_text(f"#!/bin/bash\nset -euo pipefail\ncd {run_dir}\n" + job["template_vars"]["command"])
    res = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=120)
    return res, run_dir



def run_job_env(bundle, tmp, env):
    job = yaml.safe_load((bundle / "globusiri_job.yaml").read_text())
    run_dir = tmp / "run-env"
    run_dir.mkdir()
    for name, path in job["inputs"].items():
        shutil.copy(path, run_dir / name)
    script = run_dir / ".globusiri_job.sh"
    script.write_text(f"#!/bin/bash\nset -euo pipefail\ncd {run_dir}\n" + job["template_vars"]["command"])
    return subprocess.run(["bash", str(script)], env={"PATH": HOST_PATH, **env},
                          capture_output=True, text=True, timeout=30)



def use_fake_backend(monkeypatch, monitor_fn, cancel_fn=None):
    """Make a backend that answers monitor(run_ids) with monitor_fn(run_id) per run (and lists runs
    from GlobusIRI's state files, as the real one does) the chosen one for this test. Its watch is the
    generic loop of monitor passes, so no GlobusIRI daemon is involved."""
    from ferret import backends
    from ferret.backends.base import Backend
    from ferret.backends.globusiri import GlobusIRIBackend

    class Fake(GlobusIRIBackend):
        name = "fake"
        watch = Backend.watch

        def monitor(self, run_ids):
            return {r: {"run_id": r, **monitor_fn(r)} for r in run_ids}

        def cancel(self, run_id):
            return cancel_fn(run_id)
    monkeypatch.setitem(backends._cache, "fake", Fake())
    monkeypatch.setenv("FERRET_BACKEND", "fake")



def gi_runs(tmp_path, monkeypatch, states: dict) -> Path:
    """A GlobusIRI WORK_DIR with one state.json per run (run id -> state)."""
    root = tmp_path / "gi" / "runs"
    for i, (run_id, st) in enumerate(states.items()):
        (root / run_id).mkdir(parents=True)
        (root / run_id / "state.json").write_text(json.dumps({"created_at": f"2026-11-26T0{i}:00:00", **st}))
    monkeypatch.setenv("GLOBUSIRI_WORK_DIR", str(tmp_path / "gi"))
    return root



def ended_run(tmp_path, monkeypatch):
    """A GlobusIRI run directory as a Perlmutter run leaves it (trimmed from a real one, 2026-11-25)."""
    from ferret import runinfo
    monkeypatch.setenv("FERRET_RESULTS_DIR", str(tmp_path / "results"))
    rd = tmp_path / "runs" / "ttbar-1"
    rd.mkdir(parents=True)
    job = {"name": "ttbar", "site": "NERSC_Perlmutter", "inputs": {"ttbar.sh": "/x/ttbar.sh"},
           "resources": {"queue": "debug", "n_node": 1, "duration": "30m", "project": "m2845"},
           "staging": {"https_stageout": {"files": ["results.tgz"]}}}
    (rd / "job.yaml").write_text(yaml.safe_dump(job))
    (rd / "state.json").write_text(json.dumps({
        "status": "failed", "message": "IRI job 61978276 ended failed", "created_at": "2026-11-25T11:52:38+00:00",
        "finished_at": "2026-11-25T11:53:35+00:00", "options": {"max_attempts": 5}, "remote_work_dir": "/pscratch/r/ttbar-1",
        "steps": {"upload": {"status": "done", "submission": {"remote_log_dir": "/pscratch/logs/ttbar-1"}}}}))
    (rd / "iri_job_report.json").write_text(json.dumps({"id": "61978276", "_ferret_saved_at": "2026-11-25T11:53:40+00:00",
        "status": {"state": "failed", "exit_code": 127, "meta_data": {
            "jobid": "61978276", "qos": "debug", "partition": "regular_milan_ss11", "nodelist": "nid004489",
            "nnodes": "1", "alloccpus": "256", "submit": "2026-11-25T11:53:11", "elapsedraw": "8", "account": "m2845"}}}))
    (rd / "ferret_submission.json").write_text(json.dumps({"backend": "globusiri", "bundle": "/b/ttbar", "sets": [],
                                                          "site_profile": runinfo.site_snapshot(job)}))
    files = tmp_path / "results" / "ttbar-1" / "files"
    files.mkdir(parents=True)
    (files / "results_manifest.txt").write_text("# files\n1200         log.txt\n")
    return {"run_id": "ttbar-1", "status": "failed", "plugin_status": "failed", "local_run_dir": str(rd)}


# The apptainer stand-ins: `apptainer exec [opts] <image> <cmd...>` runs <cmd...> here. For a Crux job
# that is `bash .ferret/mount_cvmfs.<n>.sh <work area> <payload>`: the stand-in cvmfsexec then "mounts"
# and runs the payload. APPTAINER_ARGS: the stand-in also writes its arguments to $APPTAINER_ARGS.
IMAGE = "/images/el9.sif"
RUN_AFTER_IMAGE = ('[ -n "${APPTAINER_ARGS:-}" ] && echo "$@" > "$APPTAINER_ARGS"\n'
                   f'while [ "$1" != {IMAGE} ]; do shift; done; shift\n'
                   'FERRET_INSIDE=el9 exec "$@"\n')


def crux_site(tmp_path, apptainer: str = RUN_AFTER_IMAGE, *, by_module: bool = False, **software) -> dict:
    """The Crux profile with stand-ins for apptainer (`apptainer`: the body of its bash script) and the
    self-extracting cvmfsexec, so a job takes the cvmfsexec way here. by_module: apptainer is found
    only through `module load apptainer` (the job's environment must define `module`)."""
    import copy
    site = copy.deepcopy(test_site("crux"))
    fake = tmp_path / ("modbin" if by_module else "fakebin")
    fake.mkdir(parents=True, exist_ok=True)
    (fake / "apptainer").write_text("#!/bin/bash\n" + apptainer)
    (fake / "apptainer").chmod(0o755)
    fake_cvmfsexec(tmp_path / "cvmfsexec_4.51_el9")
    site["software"].update(apptainer_paths=[] if by_module else [str(fake)],
                            **({"host_module_sets": [["load apptainer"]]} if by_module else {}), **software)
    cvmfs = site.setdefault("cvmfs", {})
    cvmfs.update(exe=str(tmp_path / "cvmfsexec_4.51_el9"), probe=str(tmp_path / "no-cvmfs"))
    # the work areas under tmp_path (base: a folder), not the scheduler's job folder
    cvmfs.setdefault("cache", {}).update(base=str(tmp_path / "cache"))
    return site
