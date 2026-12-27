"""Containers: the ATLAS el9 container through ALRB (Perlmutter), and apptainer with /cvmfs mounted by
cvmfsexec (Crux): the mount and its retries and logs, the proxy and Frontier, the server/proxy check,
--setup lines inside, the run directory."""
import copy
import os
import re
import subprocess
from pathlib import Path

import pytest
from helpers import (
    HOST_PATH,
    IMAGE,
    crux_site,
    record_entries,
    run_job,
    tar_names,
    test_site,
    workflow,
)

from ferret import adopt, record
from ferret import outputs as O
from ferret.adopt import batch
from ferret.adopt.setup import SetupStep

PM, CRUX = test_site("perlmutter"), test_site("crux")

PLAIN = """#!/bin/bash
touch "$(dirname "$0")/RAN_HERE"
setupATLAS
asetup Athena,main,latest
echo "payload args: $*"
"""


def _alrb_site(tmp_path):
    """Perlmutter profile with a stand-in for NERSC's setupATLAS.sh. Like a login it defines
    setupATLAS as an alias; its `setupATLAS -c` records its options and runs the container payload
    with an empty environment (as podman and shifter do), so only what Ferret passes arrives."""
    site = copy.deepcopy(PM)
    (tmp_path / "cvmfs").mkdir()
    alrb = tmp_path / "alrb" / "user"
    alrb.mkdir(parents=True)
    (alrb / "atlasLocalSetup.sh").write_text('echo "ALRB set up"\nalias asetup="echo asetup-ran-with"\n')
    log = tmp_path / "setupATLAS.log"
    nersc = tmp_path / "setupATLAS.sh"
    nersc.write_text(
        "alias setupATLAS=fake_setupatlas\n"
        "fake_setupatlas() {\n"
        f'    echo "args: $*" >> {log}; echo "TMPDIR=$TMPDIR" >> {log}\n'
        f'    env -i PATH={HOST_PATH} bash -c "$ALRB_CONT_RUNPAYLOAD"\n'
        "    return 0      # what the container itself returns; the script's code comes from Ferret's rc file\n"
        "}\n")
    site["software"].update(cvmfs_probe=str(tmp_path / "cvmfs"))
    site["software"]["alrb_container"].update(setup_script=str(nersc), tmpdir=str(tmp_path / "tmp-$(id -un)"))
    return site, alrb.parent, log


def _run(tmp_path, site, script, *, name="plain.sh", args=(), env=None, run="", **plan):
    """Plan and run one job of `script` here; returns (result, run directory)."""
    where = tmp_path / run if run else tmp_path
    wf = workflow(where)
    (wf / name).write_text(script)
    jobs, _ = adopt.plan(wf / name, list(args), site, **plan)
    res = run_job(adopt.write(jobs[0], tmp_path / f"b{run}"), where, rank=0,
                  extra_env={"HOME": str(tmp_path), **(env or {})})
    return res, where / "run0", jobs[0]


# ======================================================================== Perlmutter: ALRB
def test_alrb_runs_the_script_in_the_container_and_records_how(tmp_path):
    """The atlas preset always uses a container; on Perlmutter it is entered with NERSC's setupATLAS -c.
    The script gets setupATLAS/asetup, its arguments, its directory and a TMPDIR, its own exit code
    comes back, and --record keeps how the container was entered and what the payload saw inside."""
    site, alrb, log = _alrb_site(tmp_path)
    res, run_dir, job = _run(tmp_path, site, PLAIN + 'echo "TMPDIR in the container: $TMPDIR"\nexit 3\n',
                             args=["a", "b"], env={"ATLAS_LOCAL_ROOT_BASE": str(alrb)}, record=True)
    assert any("container: via ALRB: setupATLAS -c el9 --swtype apptainer (it mounts /global, /pscratch itself)"
               in line and "preset atlas needs a container" in line for line in adopt.describe(job))
    assert res.returncode == 3, res.stderr                                    # the script's exit code
    assert "ALRB set up" in res.stdout and "asetup-ran-with Athena,main,latest" in res.stdout
    assert "payload args: a b" in res.stdout and f"TMPDIR in the container: {tmp_path}/tmp-" in res.stdout
    assert "through ALRB on" in res.stderr and "setupATLAS -c returned 0; the script itself 3" in res.stderr
    recorded = log.read_text()
    # /global and /pscratch are mounted by NERSC's setupATLAS itself; the run directory (not under them here) is added
    assert "args: -c el9 --swtype apptainer -m " in recorded and "-m /global" not in recorded
    assert f"TMPDIR={tmp_path}/tmp-" in recorded
    entries = record_entries(run_dir / "jobrecord.tgz")
    outside = entries["host/container.txt"]
    assert "host/container_inside.txt" in entries                            # the payload got that far
    assert "entered: alrb" in outside and "image: el9" in outside and "swtype: apptainer" in outside
    assert "command: setupATLAS -c el9 --swtype apptainer" in outside
    rec = record.from_archive(run_dir / "jobrecord.tgz")
    assert rec["container"]["entered"] == "alrb" and rec["container"]["swtype"] == "apptainer"


def test_the_container_can_be_chosen_per_job(tmp_path):
    site, alrb, log = _alrb_site(tmp_path)
    image = "docker://registry.cern.ch/atlas/athena:25.0.52"
    res, _, job = _run(tmp_path, site, PLAIN, env={"ATLAS_LOCAL_ROOT_BASE": str(alrb)},
                       container=adopt.Container(image, swtype="podman"))
    assert job.request.env["FERRET_CONTAINER"] == image
    assert f"setupATLAS -c {image} --swtype podman" in job.request.container
    assert res.returncode == 0, res.stderr
    assert f"args: -c {image} --swtype podman" in log.read_text()
    wf = workflow(tmp_path / "w")
    (wf / "plain.sh").write_text(PLAIN)
    jobs, _ = adopt.plan(wf / "plain.sh", [], site, container=adopt.Container("", swtype="shifter"))
    assert "FERRET_CONTAINER" not in jobs[0].request.env                       # --swtype alone: image el9
    assert "setupATLAS -c el9 --swtype shifter" in jobs[0].request.container
    jobs, _ = adopt.plan(wf / "plain.sh", [], PM, container=adopt.Container("el9", ["/global/cfs"]))
    assert jobs[0].request.env == {"FERRET_CONTAINER": "el9", "FERRET_CONTAINER_BINDS": "/global/cfs"}
    jobs, _ = adopt.plan(wf / "plain.sh", [], site, presets=["none"])          # no preset: no container
    assert jobs[0].request.container == "none (runs on the node)"
    res, _, job = _run(tmp_path, site, PLAIN, env={"ATLAS_LOCAL_ROOT_BASE": str(alrb)}, run="none",
                       container=adopt.Container("none"))
    assert job.request.container == "none (runs on the node)"
    assert res.returncode == 0 and "no container" in res.stderr and "ALRB set up" in res.stdout


def test_alrb_failure_before_the_script_is_reported(tmp_path):
    site, alrb, log = _alrb_site(tmp_path)
    Path(site["software"]["alrb_container"]["setup_script"]).write_text(
        "alias setupATLAS=broken\nbroken() { echo 'container runtime not found' >&2; return 64; }\n")
    res, _, _ = _run(tmp_path, site, PLAIN, env={"ATLAS_LOCAL_ROOT_BASE": str(alrb)})
    assert res.returncode == 64
    assert "container runtime not found" in res.stderr
    assert "the script did not run in the container (setupATLAS -c returned 64)" in res.stderr


def test_setup_commands_run_inside_before_the_script(tmp_path):
    """Perlmutter 2026-11-25 15:39: the script expects a release (python, Sim_tf.py) set up first.
    --setup commands run inside the container, one per line, so asetup (an alias setupATLAS defines)
    works; the script sees what they set up; a failing setup stops the job before the script."""
    site, alrb, log = _alrb_site(tmp_path)
    (alrb / "user" / "atlasLocalSetup.sh").write_text(
        'echo "ALRB set up"\nalias asetup="source ' + str(tmp_path / "asetup.sh") + '"\n')
    (tmp_path / "asetup.sh").write_text('echo "asetup $*"; export ATLAS_RELEASE_SET="$1"\n')
    script = '#!/bin/bash\necho "release in the script: $ATLAS_RELEASE_SET"\n'
    env = {"ATLAS_LOCAL_ROOT_BASE": str(alrb)}
    res, _, job = _run(tmp_path, site, script, env=env,
                       container=adopt.Container("", setup=["setupATLAS -q", "asetup Athena,25.0.52"]))
    assert job.request.env["FERRET_SETUP"] == "setupATLAS -q\nasetup Athena,25.0.52"
    shown = "\n".join(adopt.describe(job))
    assert "setup   : inside the container, before the script, one line each:" in shown
    assert "              asetup Athena,25.0.52" in shown and not job.request.warnings
    assert res.returncode == 0, res.stderr
    assert "asetup Athena,25.0.52" in res.stdout and "release in the script: Athena,25.0.52" in res.stdout
    assert "setup before the script: setupATLAS -q;asetup Athena,25.0.52" in res.stderr
    res, _, _ = _run(tmp_path, site, script, env=env, run="bad",
                     container=adopt.Container("", setup=["setupATLAS -q", "false"]))
    assert res.returncode == 98 and "setup command failed (exit 1): false" in res.stdout   # in task_0/script.log
    assert "release in the script" not in res.stdout
    # one --setup with ';': split into lines, so the alias setupATLAS defines works for asetup
    wf = workflow(tmp_path / "w")
    (wf / "plain.sh").write_text(script)
    jobs, _ = adopt.plan(wf / "plain.sh", [], site,
                         container=adopt.Container("", setup=["setupATLAS -q; asetup Athena,25.0.52"]))
    assert jobs[0].request.env["FERRET_SETUP"] == "setupATLAS -q\nasetup Athena,25.0.52"
    assert not jobs[0].request.warnings


# ======================================================================== Crux: apptainer + cvmfsexec
def test_crux_mounts_cvmfs_with_the_lines_of_mount_cvmfs_sh(tmp_path):
    """cvmfs.mount: ferret - the batch script runs the self-extracting cvmfsexec itself inside the image:
    copied in as `cvmfsexec`, it unpacks itself (-v), Ferret's lines go into its default.local (pinned
    server and proxy, the cache), then it mounts CVMFS_REPOS and runs the payload, with the profile's
    mount_env (none shipped; job format 32). Crux 2026-11-26: the mount script started
    the script in cvmfsexec's work area (removed afterwards); it now runs in the run directory, each
    directory is mounted once, and with log.mount_debug the CVMFS client logs come back too."""
    text = batch.render(CRUX)
    subprocess.run(["bash", "-n"], input=text, text=True, check=True)
    assert "#PBS -l select=1:system=crux" in text and "#PBS -l filesystems=home:eagle" in text
    assert "proxy.alcf.anl.gov" in text and "module load apptainer" in text
    mount = text[text.index("<<'MOUNT'\n") + 9:text.index("\nMOUNT\n")]
    assert '"$area/cvmfsexec" -v' in mount and 'touch "$area/.cvmfsexec"' in mount        # unpacks itself first
    assert "CVMFS_SERVER_URL=" not in mount                                 # no server named by default
    assert 'config.d/$repo.local' in mount                                  # the proxy, per repository
    assert "CVMFS_HTTP_PROXY='http://proxy.alcf.anl.gov:3128'" in mount and 'CVMFS_CACHE_BASE="${area_cfg}/cache"' in mount
    assert ('export CVMFS_REPOS="config-osg.opensciencegrid.org atlas.cern.ch atlas-condb.cern.ch '
            'atlas-nightlies.cern.ch sft.cern.ch sft-nightlies.cern.ch unpacked.cern.ch"') in mount
    assert mount.rstrip().endswith('exec "$area/cvmfsexec" $CVMFS_REPOS -- "${cmd[@]}"')
    assert "tar -xzf" not in text and "__TAR_BELOW__" not in text           # Ferret unpacks nothing
    # like the old mount script: go to cvmfsexec's work area first (bash <mount script> <work area> <payload>)
    site = crux_site(tmp_path, RUN_IN_WORK_AREA, mount_env={"MOUNT_EXAMPLE": "from the profile"})
    res, run_dir, _ = _run(tmp_path, site, '#!/bin/bash\necho "ran in $(pwd) MOUNT_EXAMPLE=$MOUNT_EXAMPLE"\n'
                           'echo log > athena.log\n', presets=["none"], container=adopt.Container(IMAGE),
                           env={"PBS_JOBID": "2.crux", "APPTAINER_ARGS": str(tmp_path / "args")},
                           outputs=O.resolve(["log.mount_debug=on"]))
    assert res.returncode == 0, res.stderr
    assert f"ran in {run_dir}/task_0/work MOUNT_EXAMPLE=from the profile" in res.stdout    # its task folder
    assert f"inside the container: working directory {run_dir}" in res.stderr
    names = tar_names(run_dir / "results.tgz")
    assert "task_0/work/athena.log" in names and "cvmfsexec_logs/node0-first/atlas.cern.ch.log" in names
    log = run_dir / "cvmfsexec_logs" / "node0-first" / "atlas.cern.ch.log"
    assert "using HTTP proxy server(s) http://proxy.alcf.anl.gov:3128 from http_proxy environment" in log.read_text()
    args = (tmp_path / "args").read_text()
    assert f"{IMAGE} bash " in args and "/.ferret/mount_cvmfs.0.sh " in args and "/node0-first " in args
    binds = re.findall(r"-B (\S+)", args)
    # each directory once; the run directory is under a mounted one (/tmp here, /lus/eagle on Crux): not again
    assert len(binds) == len(set(binds)) and str(run_dir) not in binds and "/tmp" in binds


# after the image: bash <mount script> <work area> <payload>; cd into the work area, then go on
RUN_IN_WORK_AREA = ('[ -n "${APPTAINER_ARGS:-}" ] && echo "$@" > "$APPTAINER_ARGS"\n'
                    f'while [ "$1" != {IMAGE} ]; do shift; done; shift\n'
                    'cd "$3" && FERRET_INSIDE=el9 exec "$@"\n')


def test_setup_script_and_commands_run_inside_the_crux_container(tmp_path):
    """Crux: the atlas preset needs the el9 image, entered with apptainer + cvmfsexec. --setup lines
    (one with ';' and an alias, as typed on 2026-11-26) and a --setup-script run inside it, in order,
    in the shell that starts the script."""
    site = crux_site(tmp_path)
    alrb = tmp_path / "ALRB"
    (alrb / "user").mkdir(parents=True)
    (alrb / "user" / "atlasLocalSetup.sh").write_text(
        'echo "atlasLocalSetup inside=$FERRET_INSIDE"\nalias asetup="echo asetup-ran-with"\n')
    setup_script = tmp_path / "my_env.sh"
    setup_script.write_text('export MY_SETTING=from-script\necho "setup script inside=$FERRET_INSIDE"\n')
    wf = workflow(tmp_path)
    (wf / "plain.sh").write_text('#!/bin/bash\necho "script inside=$FERRET_INSIDE MY_SETTING=$MY_SETTING"\n')
    typed = (f"export ATLAS_LOCAL_ROOT_BASE={alrb};"
             "alias setupATLAS='source ${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh';setupATLAS")
    steps = [SetupStep("command", typed), SetupStep("script", str(setup_script)),
             SetupStep("command", "asetup Athena,main,latest")]
    jobs, _ = adopt.plan(wf / "plain.sh", [], site, container=adopt.Container(IMAGE, setup=steps))
    assert jobs[0].request.env["FERRET_SETUP"].splitlines() == [
        f"export ATLAS_LOCAL_ROOT_BASE={alrb}",
        "alias setupATLAS='source ${ATLAS_LOCAL_ROOT_BASE}/user/atlasLocalSetup.sh'", "setupATLAS",
        'source "${FERRET_RUN_DIR}/ferret_setup_1_my_env.sh"', "asetup Athena,main,latest"]
    bundle = adopt.write(jobs[0], tmp_path / "b")
    assert (bundle / "ferret_setup_1_my_env.sh").read_text() == setup_script.read_text()
    res = run_job(bundle, tmp_path, rank=0, extra_env={"HOME": str(tmp_path), "PBS_JOBID": "1.crux"})
    assert res.returncode == 0, res.stderr
    out = res.stdout
    assert "atlasLocalSetup inside=el9" in out and "setup script inside=el9" in out
    assert "asetup-ran-with Athena,main,latest" in out and "script inside=el9 MY_SETTING=from-script" in out
    order = [out.index(s) for s in ("] atlasLocalSetup", "] setup script", "] asetup-ran", "] script inside")]
    assert order == sorted(order)                                     # setup in the order given, then the script


def test_the_proxy_and_frontier_are_set_again_wherever_they_get_lost(tmp_path):
    """Crux 2026-12-01 (job 382168): http_proxy/https_proxy were gone when cvmfsexec started (dropped by
    the host modules loaded to find apptainer); cvmfs went DIRECT and the first mount failed. The batch
    script sets them again after finding apptainer, for every task inside the container, and after the
    --setup lines (a setup that unsets or changes them is put right and said). FRONTIER_SERVER is the
    job's before the setup, and the setup's after it (asetup builds on it; job format 37): said, and a
    WARNING when the setup dropped one of the job's proxyurls."""
    site = crux_site(tmp_path, 'echo "${http_proxy:-unset}" > "$PROXY_AT_MOUNT"\n' + RUN_AFTER_IMAGE_BODY,
                     by_module=True)
    alrb = tmp_path / "alrb"
    (alrb / "user").mkdir(parents=True)
    (alrb / "user" / "atlasLocalSetup.sh").write_text(
        "unset http_proxy HTTPS_PROXY; export FRONTIER_SERVER='(serverurl=http://elsewhere)'\n")
    module = f'() {{ [ "$1" = load ] && export PATH="{tmp_path / "modbin"}:$PATH"; unset http_proxy https_proxy; }}'
    res, run_dir, _ = _run(tmp_path, site, '#!/bin/bash\nfor v in HTTP_PROXY HTTPS_PROXY http_proxy https_proxy '
                           'ftp_proxy FRONTIER_SERVER; do echo "$v=${!v:-unset}"; done\n', presets=["atlas"],
                           container=adopt.Container(IMAGE, setup=["setupATLAS"]),
                           env={"ATLAS_LOCAL_ROOT_BASE": str(alrb), "PBS_JOBID": "4.crux", "BASH_FUNC_module%%": module,
                                "PROXY_AT_MOUNT": str(tmp_path / "proxy_at_mount")})
    assert res.returncode == 0, res.stderr
    proxy, frontier = site["network"]["proxy"], site["network"]["frontier_server"]
    assert (tmp_path / "proxy_at_mount").read_text().strip() == proxy
    assert f"http_proxy=unset https_proxy=unset after finding apptainer (host modules); set again to {proxy}" in res.stderr
    log = (run_dir / "task_0" / "script.log").read_text()       # the task's own log
    for v in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ftp_proxy"):
        assert f"{v}={proxy}" in log
    assert f"http_proxy=unset after the setup; set again to {proxy}" in log
    # the setup's FRONTIER_SERVER is what the script sees; it dropped the site's proxy: warned
    assert "FRONTIER_SERVER=(serverurl=http://elsewhere)\n" in log
    assert f"FRONTIER_SERVER=(serverurl=http://elsewhere) after the setup (kept; the job started with {frontier})" in log
    assert "WARNING: the setup dropped (proxyurl=http://proxy.alcf.anl.gov:3128) from FRONTIER_SERVER" in log
    # a setup that adds to it (as asetup does): kept, no warning
    (alrb / "user" / "atlasLocalSetup.sh").write_text(
        'export FRONTIER_SERVER="${FRONTIER_SERVER}(proxyurl=http://v4f.hl-lhc.net:6082)"\n')
    res, run_dir, _ = _run(tmp_path / "add", site, '#!/bin/bash\necho "FRONTIER_SERVER=$FRONTIER_SERVER"\n',
                           presets=["atlas"], container=adopt.Container(IMAGE, setup=["setupATLAS"]),
                           env={"ATLAS_LOCAL_ROOT_BASE": str(alrb), "PBS_JOBID": "5.crux", "BASH_FUNC_module%%": module,
                                "PROXY_AT_MOUNT": str(tmp_path / "proxy_at_mount")})
    assert res.returncode == 0, res.stderr
    log = (run_dir / "task_0" / "script.log").read_text()
    assert f"FRONTIER_SERVER={frontier}(proxyurl=http://v4f.hl-lhc.net:6082)\n" in log
    assert "WARNING: the setup dropped" not in log and "(preferipfamily=4)" in frontier


RUN_AFTER_IMAGE_BODY = f'while [ "$1" != {IMAGE} ]; do shift; done; shift\nFERRET_INSIDE=el9 exec "$@"\n'


def _flaky_site(tmp_path, fail_times):
    """Crux profile whose `apptainer` fails the cvmfsexec mount `fail_times` times (as on 2026-11-26:
    "Failed to initialize root file catalog (16 - file catalog failure)", the script never started),
    then works. It counts its tries in tmp_path/mount_attempts."""
    count = tmp_path / "mount_attempts"
    apptainer = ('[ "$1" = --version ] && { echo "apptainer version 1.4.0 (stand-in)"; exit 0; }\n'
                 f"n=$(( $(cat {count} 2>/dev/null || echo 0) + 1 )); echo $n > {count}\n"
                 'tmp="${@: -2:1}"\n'
                 f"if [ $n -le {fail_times} ]; then\n"
                 '    mkdir -p "$tmp/cvmfs/logs"; echo "mount attempt $n: catalog download failed" > "$tmp/cvmfs/logs/atlas.log"\n'
                 '    echo "Failed to initialize root file catalog (16 - file catalog failure)" >&2; exit 16\n'
                 "fi\n" + RUN_AFTER_IMAGE_BODY)
    return crux_site(tmp_path, apptainer, cvmfs_probe_urls=["http://127.0.0.1:9/cvmfs/atlas.cern.ch/.cvmfspublished"])


def _run_flaky(tmp_path, fail_times, script="#!/bin/bash\necho payload ran\n", outputs=("log.mount_debug=on",), env=None):
    """A Crux job whose cvmfsexec mount fails `fail_times`; the diagnostics are on unless outputs=().
    Returns (result, mount tries, run directory)."""
    res, run_dir, _ = _run(tmp_path, _flaky_site(tmp_path, fail_times), script, presets=["none"],
                           container=adopt.Container(IMAGE), outputs=O.resolve(list(outputs)),
                           env={"PBS_JOBID": "3.crux", **(env or {})})
    return res, int((tmp_path / "mount_attempts").read_text()), run_dir


def test_a_failed_mount_is_tried_again_and_its_logs_and_context_come_back(tmp_path, monkeypatch):
    monkeypatch.setenv("GLOBUS_TOKEN_SECRET", "s3cr3t")
    res, attempts, run_dir = _run_flaky(tmp_path, fail_times=1, env={"MY_ACCESS_TOKEN": "abc123"})
    assert res.returncode == 0, res.stderr
    assert attempts == 2 and "payload ran" in res.stdout
    assert "the container did not start the script (exit 16): /cvmfs did not mount" in res.stderr
    assert "(again: login)" in res.stderr and "network: http_proxy=http://proxy.alcf.anl.gov:3128" in res.stderr
    assert "network: http://127.0.0.1:9/cvmfs/atlas.cern.ch/.cvmfspublished -> 000" in res.stderr
    names = tar_names(run_dir / "results.tgz")
    assert "cvmfsexec_logs/node0-first/cvmfs_logs_atlas.log" in names              # the mount's own log
    ctx = (run_dir / "cvmfsexec_logs" / "node0-first" / "context.txt").read_text()  # what it ran with
    assert "command:" in ctx and "mount_cvmfs.0.sh" in ctx and "node0-first" in ctx
    assert "fuse:" in ctx and "user namespaces:" in ctx and "http_proxy=http://proxy.alcf.anl.gov:3128" in ctx
    assert "MY_ACCESS_TOKEN=<hidden>" in ctx and "abc123" not in ctx


def test_mount_retries_stop_at_the_listed_ones_and_never_retry_the_script(tmp_path):
    res, attempts, _ = _run_flaky(tmp_path / "a", fail_times=99)
    assert res.returncode == 16 and attempts == 4                     # first, login, clean_proxy, clean_debug
    assert "/cvmfs could not be mounted (4 tries, first exit 16); the script did not run" in res.stderr
    # the bash -x try ran the mount script itself (Crux, 2026-12-05: `bash -x bash <script>` ended 126)
    debug_log = (tmp_path / "a" / "run0" / "cvmfs_mount_debug.0.log")
    assert debug_log.exists() and "cannot execute binary file" not in debug_log.read_text()
    text = batch.render(copy.deepcopy(CRUX), outputs=None)
    assert 'bash -x "${mount_script[@]}"' in text and '[ "${mount[0]}" = bash ] && mount_script=("${mount[@]:1}")' in text
    # outputs log.mount_debug is full-only: without it the working retries stay (login, clean_proxy), the
    # bash -x try, the logs and the server checks do not, and the error says how to get them
    res, attempts, run_dir = _run_flaky(tmp_path / "b", fail_times=99, outputs=())
    assert res.returncode == 16 and attempts == 3
    assert "submit again with --output log.mount_debug=on" in res.stderr and "network: http://" not in res.stderr
    assert not (run_dir / "cvmfsexec_logs").exists() and not list(run_dir.glob("cvmfs_mount_debug.*"))
    # the script's own failure is its exit code, not a mount failure
    res, attempts, _ = _run_flaky(tmp_path / "c", fail_times=0, script="#!/bin/bash\necho payload ran\nexit 3\n")
    assert res.returncode == 3 and attempts == 1 and "did not start the script" not in res.stderr


def test_the_cvmfs_check_names_each_repositorys_server_and_proxy_and_what_it_cost(tmp_path):
    """The inside check, run against a stand-in /cvmfs carrying the attributes cvmfs keeps: after the
    mount, the server and proxy of each repository (a warning for no proxy, DIRECT); after the mount
    and at the task's end, what each repository cost (downloads, kB, speed, hit rate, errors) and the
    size of cvmfsexec's cache (Crux, 2026-12-02: the job start was slow reading CVMFS)."""
    text = batch.render(copy.deepcopy(CRUX), outputs=None)
    (tmp_path / "check.sh").write_text(re.search(r"<<'CHECK'\n(.*?)\nCHECK\n", text, re.S).group(1))
    root = tmp_path / "cvmfs"
    repos = {"atlas.cern.ch": {"host": "http://v4cvmfs.atlas-ml.org:6081/cvmfs/atlas.cern.ch",
                               "proxy": "http://140.221.69.93:3128", "ndownload": "5210", "rx": "812345",
                               "speed": "2048", "hitrate": "12.5", "nioerr": "0", "timeout": "1", "nclg": "42",
                               "usedfd": "17"},
             "sft.cern.ch": {"host": "http://s1bnl-cvmfs.openhtc.io/cvmfs/sft.cern.ch", "proxy": "DIRECT"}}
    try:
        for repo, attrs in repos.items():
            (root / repo).mkdir(parents=True)
            for name, value in attrs.items():
                os.setxattr(root / repo, f"user.{name}", value.encode())
    except OSError as err:
        pytest.skip(f"no user.* attributes on this file system: {err}")
    work = tmp_path / "jobtmp"                                   # cvmfsexec's work area, with a cache
    (work / ".cvmfsexec" / "dist" / "var" / "lib" / "cvmfs").mkdir(parents=True)
    (work / ".cvmfsexec" / "dist" / "var" / "lib" / "cvmfs" / "chunk").write_bytes(b"x" * 300_000)

    def check(phase):
        return subprocess.run(["bash", str(tmp_path / "check.sh"), phase, str(root)], capture_output=True, text=True,
                              env={"PATH": os.environ["PATH"], "FERRET_CVMFS_WORK": str(work)}).stderr
    out = check("mount")
    assert "cvmfs atlas.cern.ch: http://v4cvmfs.atlas-ml.org:6081/cvmfs/atlas.cern.ch via http://140.221.69.93:3128\n" in out
    assert "cvmfs sft.cern.ch: http://s1bnl-cvmfs.openhtc.io/cvmfs/sft.cern.ch via DIRECT  WARNING: no proxy (DIRECT)\n" in out
    assert ("cvmfs atlas.cern.ch at mount: downloads=5210 rx_kb=812345 speed_kbs=2048 hitrate=12.5% io_errors=0 "
            "timeout_s=1 catalogs=42 open_files=17") in out
    assert re.search(r"cvmfs cache at mount: \d+ kB in .*/jobtmp/.cvmfsexec/dist/var/lib/cvmfs \(\w+, \d+ kB free\)", out), out
    # a pinned server (cvmfs.server_url): a repository mounted from another one is named
    pinned = subprocess.run(["bash", str(tmp_path / "check.sh"), "mount", str(root)], capture_output=True, text=True,
                            env={"PATH": os.environ["PATH"], "FERRET_CVMFS_WORK": str(work),
                                 "FERRET_CVMFS_PINNED": "http://v4cvmfs.atlas-ml.org:6081/cvmfs/@fqrn@"}).stderr
    assert "cvmfs atlas.cern.ch: http://v4cvmfs.atlas-ml.org:6081/cvmfs/atlas.cern.ch via http://140.221.69.93:3128\n" in pinned
    assert ("cvmfs sft.cern.ch: http://s1bnl-cvmfs.openhtc.io/cvmfs/sft.cern.ch via DIRECT  WARNING: no proxy (DIRECT)"
            "  WARNING: not the pinned server http://v4cvmfs.atlas-ml.org:6081/cvmfs/sft.cern.ch (cvmfs.server_url)") in pinned
    # DIRECT to the pinned server itself (a site cache reached directly on purpose): no warning
    direct_pin = subprocess.run(["bash", str(tmp_path / "check.sh"), "mount", str(root)], capture_output=True, text=True,
                                env={"PATH": os.environ["PATH"], "FERRET_CVMFS_WORK": str(work),
                                     "FERRET_CVMFS_PINNED": "http://s1bnl-cvmfs.openhtc.io/cvmfs/@fqrn@"}).stderr
    assert "cvmfs sft.cern.ch: http://s1bnl-cvmfs.openhtc.io/cvmfs/sft.cern.ch via DIRECT\n" in direct_pin
    out = check("end")                                            # no server lines again, only the cost
    assert " via " not in out and "cvmfs atlas.cern.ch at end: downloads=5210 " in out and "cvmfs cache at end: " in out
    # the job runs it after the mount and again when the script ends, keeping the script's exit code
    assert "printf 'bash %q mount\\n' \"$CVMFS_CHECK\"" in text and "printf 'bash %q end\\n' \"$CVMFS_CHECK\"" in text
    assert "export FERRET_CVMFS_WORK=$area" in text and "export FERRET_CVMFS_CACHE_DIR=$area/cache" in text



def _serve_manifests(root, repos):
    """A local HTTP server answering /cvmfs/<repo>/.cvmfspublished for `repos` (404 for others)."""
    import functools
    import http.server
    import threading
    for repo in repos:
        (root / "cvmfs" / repo).mkdir(parents=True)
        (root / "cvmfs" / repo / ".cvmfspublished").write_text("manifest\n")
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(root))
    handler.log_message = lambda *a: None
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_the_pinned_server_is_asked_for_each_repository_before_the_mount(tmp_path):
    """outputs log.cvmfs_server (level full; Crux, 2026-12-05: v4cvmfs.atlas-ml.org answered 503 for every
    repository while the jobs mounted from the OSG servers): node 0 asks the pinned cvmfs.server_url
    for each repository's manifest through the CVMFS proxy, logs the HTTP code and time, and warns for
    each one it does not serve. Off at the standard level and when no server is pinned."""
    import shutil
    if not shutil.which("curl"):
        pytest.skip("no curl here")
    server = _serve_manifests(tmp_path / "www", ["atlas.cern.ch"])
    try:
        site = crux_site(tmp_path)
        site["cvmfs"].update(server_url=f"http://127.0.0.1:{server.server_port}/cvmfs/@fqrn@", http_proxy=None,
                             repos=["atlas.cern.ch", "sft.cern.ch"])
        res, _, job = _run(tmp_path, site, "#!/bin/bash\necho payload ran\n", presets=["none"],
                           container=adopt.Container(IMAGE), outputs=O.resolve(["log.cvmfs_server=on"]),
                           env={"PBS_JOBID": "5.crux"})
        assert res.returncode == 0 and "payload ran" in res.stdout, res.stderr
        base = f"http://127.0.0.1:{server.server_port}/cvmfs"
        where = r"\(in the image on [\w.-]+\)"
        assert re.search(rf"cvmfs server check {where}: atlas.cern.ch: HTTP 200 in [\d.]+ s "
                         rf"\({base}/atlas.cern.ch/.cvmfspublished via DIRECT\)", res.stderr), res.stderr
        # a failed request keeps curl's exit code and message (here curl -f-less: HTTP 404 is exit 0)
        assert re.search(rf"WARNING: cvmfs server check {where}: sft.cern.ch: HTTP 404 in [\d.]+ s, curl exit 0 "
                         rf"\({base}/sft.cern.ch/.cvmfspublished via DIRECT\): the pinned server did not serve it here",
                         res.stderr), res.stderr
        assert "the pinned server (cvmfs.server_url) did not serve 1 of 2 repositories" in res.stderr
        assert res.stderr.count("cvmfs server check (") == 3                    # once per job, not per mount
        # nobody listening: curl's exit code and its message
        site["cvmfs"]["server_url"] = "http://127.0.0.1:9/cvmfs/@fqrn@"
        res, _, _ = _run(tmp_path, site, "#!/bin/bash\necho payload ran\n", run="refused", presets=["none"],
                         container=adopt.Container(IMAGE), outputs=O.resolve(["log.cvmfs_server=on"]),
                         env={"PBS_JOBID": "8.crux"})
        assert re.search(r"atlas.cern.ch: HTTP 000 in [\d.]+ s, curl exit 7: .*(refused|connect)", res.stderr), res.stderr
        site["cvmfs"]["server_url"] = f"http://127.0.0.1:{server.server_port}/cvmfs/@fqrn@"
        # standard level: not asked; no server pinned: nothing to ask
        assert "log.cvmfs_server" not in O.resolve([]) or not O.resolve([])["log.cvmfs_server"]
        assert O.resolve(["level=full"])["log.cvmfs_server"]
        res, _, _ = _run(tmp_path, site, "#!/bin/bash\necho payload ran\n", run="std", presets=["none"],
                         container=adopt.Container(IMAGE), outputs=O.resolve([]), env={"PBS_JOBID": "6.crux"})
        assert res.returncode == 0 and "cvmfs server check" not in res.stderr
        site["cvmfs"]["server_url"] = None
        res, _, _ = _run(tmp_path, site, "#!/bin/bash\necho payload ran\n", run="none", presets=["none"],
                         container=adopt.Container(IMAGE), outputs=O.resolve(["log.cvmfs_server=on"]),
                         env={"PBS_JOBID": "7.crux"})
        assert res.returncode == 0 and "cvmfs server check" not in res.stderr
    finally:
        server.shutdown()
