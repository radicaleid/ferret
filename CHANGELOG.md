# Changelog

## Unreleased

### Added
- **`ferret e2e sync SRC DST`: copy a folder between two sites' storage with Globus Transfer** (`SITE:/folder`, mount paths). It lists the source on its endpoint, keeps the folder layout and submits one tracked GlobusIRI transfer run (a stage-in to DST's site from SRC's endpoint). `--dry-run` lists and plans without submitting; `--sync-level` (default `size`); `--no-wait`; `--max-files`. Never deletes at the destination; symlinks are skipped. When the transfer ends it prints Globus's counts (copied, skipped) and checks every file by its absolute destination path (`OK`, `MISSING`, `SIZE DIFFERS`); `ferret e2e check SRC DST` runs that check alone. docs/reference.md, "Copying folders between sites".
- **`ferret auth cron status` explains itself.** It now has five numbered parts, each OK or TO DO, and under TO DO the exact commands to run: the runner files; the schedule (on acron hosts it reads `acrontab -l` and prints the missing lines to paste with `acrontab -e`, never `acrontab < file`; `kinit` when acrontab can't be read); the token folder (the cron's `GLOBUSIRI_WORK_DIR` against the shell's, and whether refresh tokens are there); this month's runs (time and rc, or not run yet); and the last `globusiri validate` (a rejected token says to log in again with `--prompt-login`, in a private window, with the site's own identity). It reads the work dir from the installed `cron.env`, not the profile's default.
- **`examples/atlas/nested_alrb.sh`: run a job script in ALRB's container from inside Ferret's** (`setupATLAS -c el9 -r`), plain or pilot style (`--alrb-opt -e --alrb-opt -C`), as a PanDA pilot or a transform's container step does. Variables are written into the inner script (ALRB cleans the environment), and the script's own exit code comes back. SPOT's FullSim job ran this way on Crux and Perlmutter on 2026-12-28 (examples/README.md, "Nested containers").
- **The watch says what to do about a failed upload or download** (a `next:` line under the run). Once GlobusIRI has no automatic retries left (`final_download_failed`, `final_upload_failed`): `ferret retry RUN`, then `ferret status RUN --watch`. In `ferret status --all --watch` (GlobusIRI's daemon), while a transfer waits for its next automatic retry: when it is due (`automatic retry 2/3 due 02:39 UTC`) and that `ferret status RUN` retries it now. A watch of named runs retries at every pass, so it says nothing while retrying. The GlobusIRI view carries the timing as `transfer_retry` (`done`, `max`, `due_at`).

### Fixed
- **Results no longer include Python's byte-code caches** (`*.pyc`, i.e. `__pycache__/`). Seen with the SPOT proxy shim on `PYTHONPATH`, which left `files/__pycache__/` in the results. They are skipped silently, like Ferret's own files. Bundles made before this still pack them (no job-format change: nothing else differs); `--results-exclude '*.pyc'` does the same for those.
- **PBS sites (Crux): a plain script whose own arguments contain `--` was taken for `qsub -- COMMAND`.** The site's batch script was skipped, so the job lost its `#PBS` walltime (a "no time limit" warning that needed `--yes`) and the summary said "submitted through None". Only a `--` that ends qsub's own options means a command now (`options.pbs_runs_command`), and never for a plain script. Seen with `examples/atlas/nested_alrb.sh -- ... -- FullSim_ttbar_mt_SPOT.sh 8 8`.
- `--set resources.walltime=...` no longer leaves the "no time limit in the submission" warning behind when the submission itself has no walltime.

### Fixed
- **SPOT proxy shim (`examples/spot/sitecustomize.py`) no longer hides the release's own `sitecustomize.py`.** Python loads only the first one on `sys.path`, so with the shim's folder first on `PYTHONPATH` the release's never ran. Suspected cause of RDOtoRDOTrigger's `ModuleNotFoundError: No module named 'idna'` (pycrest → requests) on Crux, 2026-12-29. The shim now runs the next `sitecustomize.py` after its own folder, then patches `HTTPSConnection` as before.

## Unreleased: cleanup and Globus Compute preparation (branch chore/cleanup-and-globus-compute-prep)

Job format 41: bundles rendered before it are refused until rendered again (`ferret adopt render`), as for every format change.

### Added
- **`--dry-run` on every command that writes, deletes or submits** (`submit`, `adopt submit/render/batch`, `site discover`, `site paths`, `vet`, `init`, `config update`, `status`, `cancel`, `fetch`, `retry`, `resubmit`, `results`, `runs --reindex`, `record`, `auth refresh`, `auth cron install/remove/run`, `cvmfs alien setup/check/clean`), plus `FERRET_SETUP_DRY_RUN=1 source setup.sh` and `globusiri_cron.sh --dry-run`. Read-only checks, then a `DRY RUN:` report (project, queue, resources, run area, uploads, downloads, the job's command, token expiry, folders that would be created); nothing written, changed or submitted; exit 0 when the checks pass, 1 when it could not check, 3 when a token is expired and has no refresh token (an expired access token with a refresh token passes: the real submit renews it). Rendered files go to a temporary folder removed afterwards (`--keep-temp` keeps it). A dry run never runs your script (`adopt` capture mode is refused).
- **`adopt --payload-exit propagate|log` and `--payload-exit-file FILE`** (site profile `payload.exit`, `payload.exit_file`): record the script's own exit code instead of failing the job with it; Ferret's own failures (setup, container, `/cvmfs`) still fail it. Codes per task in the task log, `task_<N>/work/ferret_payload_exit.<N>`, `jobinfo/payload_exit/<N>.tsv`, `run.json` (`payload`, `job_record.payload`) and a `payload:` line of `ferret status` / `ferret record`. The exit file is removed before the script starts, and a file saying 0 does not hide the script's failure; a missing file records the script's own non-zero code, else `missing`. In log mode a task Ferret stopped before the walltime still ends with the script's code. In propagate mode a missing exit file ends the task with the new job code 87 (`exitcodes.JOB.PAYLOAD_EXIT_MISSING`), and a code outside 0-255 with 1. The per-task file is `ferret_payload_exit.<task>` (tasks sharing a folder don't overwrite it); the record's `jobinfo/payload_exit/<N>.tsv` is one file per task, written only with a job record.
- **Test jobs for a new setup:** `examples/smoke/run_hello.sh` (the smallest real job) and `examples/spot/run_fullsim.sh` (SPOT's FullSim ttbar MT job, SPOT's scripts unchanged, `--payload-exit log --payload-exit-file __exitcode`). `examples/env.sh` takes `MODE=dry-run`.
- **`backends/globus_common.py`:** the GlobusIRI client, token renewal (`ensure_tokens`, read-only `token_summary`) and `stage_in` / `stage_out`, shared by the GlobusIRI backend and a future Globus Compute layer; `backends/globuscompute.py` documents each extension point. The old names in `backends.globusiri` still work.
- **`.env.example`** with every variable Ferret reads, and a README for colleagues (architecture, setup, test jobs, dry runs, what Ferret writes where, extending with Globus Compute); the full manual moved to `docs/reference.md`.

### Changed
- **`~/.ferret` (before 0.4.0) is no longer moved automatically.** `ferret init --migrate-old-state` copies its discovered overrides into `$FERRET_HOME`; the originals stay. Until then, every command says so in one line.
- **`cvmfs.cache.lustre_root` defaults to `/tmp/ferret_cvmfsexec-$USER`** (was `/tmp/ferret_cvmfsexec`, shared by everyone on a node). Only where no profile and no GlobusIRI work dir set it (not on Crux). Work areas left in the old `/tmp/ferret_cvmfsexec` are no longer swept by the ended-job cleanup: remove them by hand if any remain.
- **`submit --dry-run` no longer creates GlobusIRI's local folders,** and passes `--set` values to GlobusIRI's check.
- `examples/env.sh` has no default `ATHENA_TEST` (a dated nightly path); the ART example asks for it, and records the test's exit code (`--payload-exit log`).
- `.gitignore` covers Globus token stores (`storage.db`, `.globus*/`, `.globus_compute/`), logs, virtualenvs and caches, and keeps `.env.example`.

### Removed
- `resources.clear_cache` (unused).

### Fixed
- Two tests failed when GlobusIRI was installed (`test_paths`, `test_facility`); they no longer depend on it.

## Unreleased (0.4.1)

Job format 29. To be checked on Crux and Perlmutter with a format-29 job per site before the tag.

### Upgrading from 0.4.0

- **Site profiles:** `software.launch_tasks` is now `software.launch_nodes` (Crux: `mpiexec -n "$FERRET_N_NODE" --ppn 1`). `software.launch_cpu_bind` and `software.launch_label_re` are gone. A profile layer that still sets one gets a warning naming the replacement. Run `ferret config update` for the shipped profiles.
- **Exit codes:** with several tasks, only task 0 ends non-zero (the first failed task's code); the other copies end with 0 and their codes are in `done.txt`. Tools that looked at each Perlmutter step's exit code should read the job's (task 0) or `done.txt` / `job_record.usage.tasks`.

### Added

- **`scripts/build_cvmfsexec.sh`:** builds a new self-extracting cvmfsexec (`makedist -m <machine> <source>`, then `makedist -o`) and installs it under a new name with a `.info` file, through an atomic rename, never over an existing file; optionally carries the old file's `*.local` settings over (`--keep-local`) and test-mounts it. Not needed for new releases (they come live), only for a new CVMFS client, cvmfsexec or image OS.
- **`ferret cvmfs alien setup | check | clean | report`:** upkeep of a shared CVMFS alien cache with one small job through GlobusIRI (`templates/ferret_cvmfs_alien.sh`). `setup` creates the folder and CVMFS's layout group-writable with setgid; `check` reports permissions, layout, a write test, access times, leftovers and space (`--count`: every object); `clean` lists, and with `--apply` unlinks, old partial downloads and (with `--max-age`) unused objects. The job refuses unsafe folders and folders that aren't alien caches, takes a lock in the cache, never changes other people's files, and keeps `.ferret/last_clean.txt`. Settings: `cvmfs.cache.alien` (`dir`, `group`, `upkeep.*`) in the site profile; exit codes in `exitcodes.ALIEN`. Reports go to `$FERRET_HOME/cvmfs/<run id>/`.
- **CVMFS and container facts for tuning a slow job start.** The discovery job records each node's own storage (type, size, free space of `/tmp`, `/var/tmp`, `/dev/shm`, `$TMPDIR`, `software.tmpdir`), the apptainer the jobs use (version, `apptainer.conf` settings, image start time) and the path a CVMFS download takes (each `software.cvmfs_probe_urls` and its root catalog through the proxy and without it, on the node and inside the image): `discovery.json` `local_storage`, `apptainer`, `cvmfs_download`, and `discovery.md`. Job records have each node's `local_storage`. Inside a job (format 31) the CVMFS check also runs when the script ends, and both times logs each repository's downloads, kB received, speed, hit rate, I/O errors, timeouts, catalogs and open files, and cvmfsexec's cache size.
- **Examples** (`examples/`): working jobs for Crux and Perlmutter with ATLAS software (PyTorch from a nightly, an Athena ART test, the FastChain test), NERSC's PyTorch module on 2 nodes x 2 tasks without a container, and GlobusIRI's hello job files. The PyTorch payload trains a small CNN on fake FashionMNIST-like data (no download). `MODE=show|render` tries an example without submitting; a test renders every example against the test site profiles.
- **Install instructions** for uv (including installing uv) and for pip in a venv (README "Install"). uv takes GlobusIRI from its git repository (`[tool.uv.sources]` in `pyproject.toml`); pip users install it from there first.
- **PyTorch example inputs per task:** `train_fake_fashion_mnist.py --write-data 'data_{task}.pt'` writes an input file, and `--data 'data_{task}.pt'` trains on it (`{task}` is `$FERRET_TASK`); `metrics.json` names the input, node and task. `tests/test_torch.py` runs it as a 2 x 2 Perlmutter job, each task on its own input (skipped where PyTorch is missing).
- **Node leaders** (job format 22). Ferret's batch script runs once per node, enters the container once (one apptainer start, one `/cvmfs` mount, one cvmfsexec cache per node under `cvmfsexec_cache/<job>/`), and starts the node's tasks side by side inside it: `FERRET_TASK` = node × tasks per node + `FERRET_LOCAL_TASK`, `taskset` pinning with `n_cpu_per_task`, a `TMPDIR` per task, usage measured per task. Crux starts the leaders with `mpiexec --ppn 1`; on Perlmutter Ferret asks the IRI for one process per node. A single node needs no launcher for several tasks.
- **Each task in a folder of its own** (job format 23; outputs `tasks.dir`: `own`, the default, or `shared`). With several tasks, task N has `task_<N>/` in the working directory with its log `script.log` and `work/`, where it runs, holding links to the files there at the start (Ferret's and GlobusIRI's own files left out). Four copies of an ATLAS test in one directory overwrote each other's runwrapper ("Text file busy"), logs and HITS file (Perlmutter 2026-12-01, job 62360274: all four failed with 65 or 251). The names are settings: `outputs: {tasks: {folder, work_dir, log, no_links}}`. `$FERRET_TASK_DIR` and `$FERRET_TASK_LOG` name them.
- **A task's leftovers cannot hold the job open.** Each task runs in a session of its own and writes to its log file; the job's output follows the log. What the task leaves running when it ends is stopped (Crux 2026-12-01, job 382150 kept running after its tasks).
- **Every task has a log** (job format 25): `task_<N>/script.log`, a single task too, written as it runs; `tail -f` it during the job (Crux: no ssh to the node, and the job's output comes back only at the end).
- **The proxy and Frontier inside the container** (job format 25): every variable in the new `network.proxy_vars` (Crux: `HTTP_PROXY HTTPS_PROXY http_proxy https_proxy ftp_proxy`) and `FRONTIER_SERVER` are set for every task inside the container and again after the `--setup` lines; a setup that changed them is named in the task's log.
- **Stop before the walltime** (job format 24). Each node's task starter sends `SIGTERM` (as the PanDA pilot) to every task and what it started 5 min before the requested walltime ends (at most 10 % of it), `SIGKILL` after 60 s, so the job ends by itself with its codes, record and archives, and GlobusIRI downloads them. The record notes it (`jobinfo/stop.tsv`, `job_record.stop`) as the pilot's `REACHEDMAXTIME` (1213) with the signal's pilot code. Settings: `walltime_stop` in `defaults.yaml` (before, at_most, signal, grace, reason, pilot_signal_codes); per job `--stop-before`, `--stop-signal`. A single task now also runs in a session of its own.
- **Cancelled runs bring their files back.** `ferret cancel` waits for a started job to stop on the facility (task 0 packs the record and results when told to stop; at most `cancel.wait_s` in `defaults.yaml`), downloads its stdout/stderr, `results.tgz` and `jobrecord.tgz`, then unpacks and writes `run.json`. GlobusIRI's own cancel downloads nothing. `--no-fetch` skips it; `ferret fetch RUN` does it later. The backend gains `fetch` (`ferret backends`).
- **`software.tmpdir`**: where the tasks' `TMPDIR` goes when the job's is missing, not writable, or under `/var/run` / `/run`. On Crux PALS set `TMPDIR=/var/run/palsd/<id>/tmp`, which the container cannot see, so cvmfsexec wrote its helper files to `/` and failed (job 382015).
- **`software.job_cgroup`** and `jobinfo/task_cgroups.tsv`: each task's cgroup and whether the site's job cgroup exists on the node (Crux: `/sys/fs/cgroup/jobs/<job number>`; Perlmutter: `.../slurmstepd.scope/job_<id>`). `ferret record` prints a `tasks' cgroup:` line; `ferret.parsers.task_cgroups_block` reads it.
- **Each node's memory cgroup** in `record.nodes` (job format 21): cgroup version, path, limits and peak up the tree, OOM kills. The probe before a node memory sampler.
- **Job exit 99**: the container ended without starting the script (it was a bare 95, the same number as "no launcher").
- `setup.sh` in the repository: `source setup.sh` sets `FERRET_HOME`, the results and bundle folders, and puts `.venv/bin` on the PATH.

### Changed

- **The `cvmfs:` block and cache modes (job format 32).**
  - **How the mount works:** the self-extracting cvmfsexec unpacks itself (`cvmfsexec -v`). Ferret then adds its lines to the unpacked `default.local`: the pinned server (`cvmfs.server_url`), the pinned proxy (`cvmfs.http_proxy` = `network.proxy`), the cache, then `cvmfs.client`. Before this, the server line had no effect: cvmfsexec reads its config only from files.
  - **`cvmfs.cache.mode`:**
    - `node` (default): one cache per node, CVMFS's default size unless `quota_mb`.
    - `task`: one mount and cache per task; a failed mount is retried only with `task_mount_retries`, else exit 90.
    - `alien`: a shared folder, from named `caches` with one in `use`. Optionally over a read-only `lower`, or read-only itself (`write: false`, a per-node cache in front). A missing cache stops the job with exit 89.
  - **`cvmfs.cache.base`:**
    - `job_tmp` (default): the scheduler's per-job folder, e.g. `/var/tmp/pbs.<id>` on Crux.
    - `node_local`, `lustre` (as before), or a path. Shared roots are swept of ended jobs' areas.
  - **Cleanup:** areas are removed after each mount and by the leader's exit trap.
  - **What comes back:** the `default.local` each mount used, in `cvmfsexec_logs/`.
  - **Old names:** `software.cvmfsexec_exe`, `cvmfs_repos`, `cvmfs_server_url`, `mount_env`, `cvmfs_cache`, … still work, with one warning naming the file.
  - **Other commands:** `adopt show` and `vet` print the cache settings. `--site-set KEY=VALUE` changes a profile setting for one command. `cvmfs alien … --cache NAME` works on a named cache. Discovery times the pinned server first.
  - **Tests:** they get their own `$FERRET_HOME` before test modules load profiles.
- **A single task runs in `task_0/work/`** (job format 30), the same as each of several tasks, instead of in the run directory (with `tasks.dir=own`, the default; `tasks.dir=shared` keeps the run directory). The run directory keeps only the job's own files and the archives; `--stageout` names a task's file as `task_0/work/<file>`, and `results.tgz` has it under that path.
- **Ready to publish: no personal or project-specific values are shipped.** Your project's own paths are now settings you make in `user/config.yaml`: a profile lists them under `required_settings` (Crux: `software.image`, `software.cvmfsexec_exe`). A job in a container is refused until they are set, with the lines to add; `ferret vet` lists any that are missing, and `--container none` needs none. On Crux, `el9` follows `software.image` (`{site.<key>}` works in `container_aliases`). `storage.project_root` and `cvmfs_cache` are optional and empty by default. Crux's `mount_env` is empty: the X509 proxy path is gone, as the mount does not need it. No cron host profile writes the PanDA secret any more; choose the one writer in `user/config.yaml` or with `--upload-to-panda`. `FASTCHAIN_TEST` has no default in the examples. Test fixtures use made-up users, projects, paths and Globus ids. `.gitignore` covers credential files.
- **Tests reorganised and reduced** from 234 functions to 130, every check kept: one file per area of Ferret (see the README's Tests section), shared stand-ins in `tests/helpers.py`, fixtures under `tests/fixtures/`. Tests that set up the same thing now share it. A run-id test that depended on the clock is fixed.

### Fixed

- **Crux: Ferret mounts /cvmfs with the lines of `mount_cvmfs.sh`** (`software.mount_cvmfs: ferret`, job format 29). The batch script writes `.ferret/mount_cvmfs.<node>.sh` and runs it inside the image: the self-extracting cvmfsexec is copied into the work area as `cvmfsexec` and run directly (`$jobtmp/cvmfsexec $CVMFS_REPOS -- <payload>`), with `CVMFS_SERVER_URL` (`software.cvmfs_server_url`), `CVMFS_REPOS` (`software.cvmfs_repos`) and any variables in `software.mount_env` (none are needed). A site script is still used when `mount_cvmfs` is its path.
- **Crux: CVMFS through the ALCF proxy, checked from inside.** The standard Crux mount (job 382341) takes the ALCF proxy from `http_proxy`; job 382168 failed because it had no proxy (`switching proxy from (none) to DIRECT`). Inside the container the job's log names each repository's server and proxy and warns when one goes DIRECT. With `log.mount_debug` (full level) the CVMFS client logs of a mount that worked are copied to `cvmfsexec_logs/` too, beside those of failed tries.
- **Crux: the proxy is set again before cvmfsexec mounts /cvmfs.** On 2026-12-01 (job 382168) the lower-case `http_proxy`/`https_proxy` were gone when cvmfsexec started (only `HTTP_PROXY` was left after the host modules loaded to find apptainer), so cvmfs went DIRECT and the first mount failed after 2 minutes (exit 16). The batch script exports them again after finding apptainer and logs when something had dropped them.
- **Ferret's options after the script are refused** (exit 2). `adopt show|render|submit SCRIPT --set … --setup …` used to pass them to the script, so the job ran without them (Perlmutter 2026-12-01: one node, one task, no asetup). Arguments that only look like Ferret's go after `SCRIPT --`.
- **The record is packed when a task fails.** On Perlmutter a failed task's copy ended non-zero, Slurm cancelled the step, task 0 was killed and no `jobrecord.tgz` came back (job 62317827). On Crux one rank failing made `mpiexec` kill the others, so the job reported 143 instead of the script's code (job 382015). Now every task notes its code in `done.txt`, leaders and copies other than task 0 end with 0, and task 0 packs and ends with the first failed task's code.
- **Walltime:** the job script notes SIGTERM; task 0 packs at once instead of waiting up to `node_wait_s`. The task starter forwards the signal to every task, the line filters (the task starter's and the job script's stamping) outlive it (a filter killed first made the next write fail with SIGPIPE, 141), and each task still notes its code once.
- **Mangled lines on Crux:** PALS `--label` merged lines of different tasks. The task starter prefixes each line itself.
- One cvmfsexec cache per task (4× the download for 4 tasks on a node): now one per node.
- The cvmfsexec cache on Crux follows GlobusIRI's work directory (`<parent of remote.work_dir>/cvmfsexec_cache`).

## 0.4.0 (2026-11-29)

Job format 20. Checked on ALCF Crux (PBS, PALS) and NERSC Perlmutter (Slurm) through GlobusIRI.

### Upgrading from 0.3: what you must do

1. **Run `ferret config update`** after installing. Ferret now refuses to write a job from an old, unedited copy of a template in `$FERRET_HOME/templates` (exit 7, naming the files). Copies you edited are still used, with a warning.
2. **Move your settings to `$FERRET_HOME`.** It defaults to `<project folder>/ferret_local`: the repository for a source or editable install, otherwise the folder holding the venv. The first `ferret` command copies the package's `configs/` and `templates/` there. Your own changes go in `$FERRET_HOME/user/config.yaml`, which holds only what differs.
3. **Drop the removed variables.** `FERRET_SITE_PATH`, `FERRET_STATE_DIR` and `FERRET_PRESET_PATH` are gone, with no fallback. Use `$FERRET_HOME` (and `$FERRET_CONFIG_PATH` for extra config folders).
4. **Put the project account in GlobusIRI's `sites.yaml`** (`sites.<site>.job_defaults.project`). The keys GlobusIRI also uses (project, custom attributes, other job defaults, remote work directory, IRI base URL) now come only from there, so every tool on top of GlobusIRI agrees. A job without a project is refused, with the key and file to edit. A shared key set in a Ferret layer is ignored, with a warning.
5. **Use the new resource names** in `--set`, profiles and `user/config.yaml`:

   | Old | New |
   |---|---|
   | `n_process_per_node` | `n_task_per_node` |
   | `n_core_per_node` | `n_cpu_per_node` |
   | (new) | `n_cpu_per_task` |
   | `duration` | `walltime` |

   The old names still work until 0.5, with one warning per place. GlobusIRI's job file keeps GlobusIRI's names.
6. **If you read `run.json` or the job record from your own tools**, see "Changed" below: `job_record.json` is retired, Slurm's `cpu_time_s` changed meaning, and the readers moved to `ferret.parsers` / `ferret.timeutil`.

### Added

- **Settings in one place** (`$FERRET_HOME`): `ferret init`, `ferret config update` (replaces the files you have not edited, writes `<file>.new` beside the ones you have) and a warning for every copied file the installed Ferret has changed. Layers, later wins: Ferret's configs, `$FERRET_CONFIG_PATH`, `user/discovered/` (from `site discover`), `user/config.yaml`, GlobusIRI's shared keys, per-job flags.
- **Output levels** (`configs/outputs/outputs.yaml`): `minimal`, `standard` (default) and `full`, plus per-item switches with `--output NAME=VALUE` or under `outputs:` in `user/config.yaml`. `ferret config outputs` lists every item, its value and where it came from. `--record`, `--no-label` and `--no-results` are kept as shortcuts.
- **Several tasks of a plain script per node.** `n_node × n_task_per_node` copies, each bound to `n_cpu_per_task` CPUs, each with `FERRET_TASK`. On Crux the batch script finds the launcher itself (the PATH, `software.launch_paths`, then `software.launch_module_sets`; exit 95 with a clear error if none works) and starts the copies with `mpiexec`. On Perlmutter the IRI's `srun` starts them. Every output line is stamped with its own task.
- **What each task used** (`record.usage`, standard and full). Each task runs as the child of a small `python3` parent, which records its CPU user and system time, the peak memory of its largest process, and the blocks it read and wrote. Results are in `run.json` → `job_record.usage`, per task and for the job, and in a `used:` line of `ferret record`. This fills a gap on both sites: NERSC's IRI report has only the allocation row (memory, disk and CPU-used columns empty), and Crux's has no accounting. Reads are a lower bound (the page cache is not counted). Without `python3` on the node the task runs unmeasured.
- **Storage in the record:** `job_record.storage.inodes_total` (run directory plus CVMFS cache) and `quotas`, the full quota reports at the start and the end (kbytes and files used, soft and hard limits).
- **Scheduler accounting fields:** `cpu_alloc_s`, `requested_memory`, `energy_j`, and the per-step maxima (`max_vmem`, disk read and write) when a report has them. Values are copied verbatim; empty ones are left out.
- **Cost of Ferret's own collection:** `durations_s.record_before_script` / `record_after_script`, and a `ferret's record:` line in `ferret record`.
- **Library API** for other tools, documented under "Library use" in the README and pinned by a test:
  - `ferret.timeutil`: times, durations and stamps;
  - `ferret.parsers`: the record and run-directory readers. Schedulers (`SCHEDULERS`) and quota tools (`QUOTA_TOOLS`) are table entries, so a new one is added without editing the readers.
- **The facility status check follows GlobusIRI's IRI API version** (`iri.api_version` in its `sites.yaml`, else GlobusIRI's default for the facility: ALCF v2, NERSC v1 with GlobusIRI 960959c and later). It calls `/api/<version>/status`; `status.api_path` in a site profile still forces a path. Works with GlobusIRI before and after its IRI v2 support.
- An error hint when the facility's IRI server fails toward the scheduler with an expired certificate.

### Changed

- **Default site from settings:** `configs/defaults/defaults.yaml` (`site: crux`), changeable in `user/config.yaml` (`defaults: {site: perlmutter}`) or with `$FERRET_SITE`. The fallback GlobusIRI site is the default profile's `globusiri_site`. Each site profile names its `default_queue` (`debug` on both); a site without one gets no queue directive, the scheduler's default.
- **Exit codes in one table** (`ferret.exitcodes`, README "Exit codes"). **Job exit 95** is now "no launcher found"; it was 94, which also meant "no setupATLAS script".
- **The `ferret` command line is a package** (`ferret.cli`: one module per command group, `parser.py` for the global options). `ferret.cli.main` and `python -m ferret.cli` are unchanged.
- **Job record files:** one file per collection point, in sections (`=== <name> ===` then the output): `nodes/<host>.txt`, `host.txt`, `pbs.txt` or `slurm.txt`, `storage.txt`, plus `env_full.txt`, `timeline/` and `usage.tsv`. A full record of a 2-node job is about 7 files instead of 35. The end-of-job marks are lines of one `done.txt`. Records written before this still read.
- **Ferret's working files** live in `.ferret/` inside the run directory and are removed at the end (kept on failure in standard and full; `scratch.keep`). The run directory counts in `ferret record` leave them out.
- **`job_record.json` is retired.** `ferret record RUN` prints a summary and rewrites `run.json`. The outputs a run used are saved with the submission (`ferret_submission.json`), so `run.json` reports them even when a later render reused the bundle folder.
- **The record no longer repeats the IRI report:** no end-of-job `scontrol`/`sacct`/`qstat` view, no `exit_code.txt` (the exit code comes from the timeline).
- **Slurm CPU time:** `scheduler.cpu_time_s` used to hold `cputimeraw`, which is *allocated* time (elapsed × allocated CPUs). That is now `cpu_alloc_s`. `cpu_time_s` means CPU time used only (PBS `cput`). For CPU used on either site, read `job_record.usage.job.cpu_time_s`.
- **`scheduler_block`** names its scheduler in every block, and gives `{"source": None, "scheduler": None}` for a record without a scheduler view (it used to give a PBS-shaped block of empty fields).
- **`scratch.keep`** replaces the site profiles' `batch.keep_scratch`.
- `ferret record` prints readable units (`0.6s CPU`, `4.8 MB`, `446 KB`).

### Deprecated (removed in 0.5)

- The old resource names (see the upgrade table).
- `ferret.jobrecord`: every old name, private ones included, still resolves to its new home in `ferret.parsers` or `ferret.timeutil`, with a `DeprecationWarning`.

### Removed

- `FERRET_SITE_PATH`, `FERRET_STATE_DIR`, `FERRET_PRESET_PATH`.
- `examples/configs/sites/`: projects keep their own site add-ons (HPC_benchmark has its own).
- The benchmark-specific code left from before the split with HPC_benchmark (job-record builder, metrics, presets), and the old fallbacks and dead functions.

### Fixed

- `--setup-script` no longer renames the run.
- A refused `site discover` gives a message, not a traceback; `discover` always applies the GlobusIRI overlay; a discovered default queue is reported, not silently applied.
- `sites.yaml` is looked up in one place; the default GlobusIRI site is read when needed, not at import.
- YAML is parsed with a YAML parser everywhere.
- An unreadable token lifetime raises instead of falling back to 2 h.
- The PALS rank is used for the task number on Crux.
- `mpiexec` not on the job's PATH on Crux (exit 127): the launcher is found as above.
- The record held only the first node on Crux: the first copy on each node now records its hardware.
- The PALS `--label` prefix (`<host> <rank>: `) is read correctly when stamping lines.

### Known limits

- The record overhead has been measured only on small jobs (about 2 s per job in total on Crux). `record.storage` (full level only) counts every file in the run directory and CVMFS cache, so it grows with the number of files.
- Data moves only through the IRI upload (inputs) and HTTPS stage-out (results, size-capped). Globus Transfer staging through GlobusIRI's e2e, and the Globus Compute backend (a placeholder today), are planned for 0.5.
- `max_process_rss_kb` is the peak of the largest single process, not a per-task or per-node total.
