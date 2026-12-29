# Ferret reference

The full manual: every command, setting and file. Start with the [README](../README.md) (architecture, setup, the test jobs, `--dry-run`, extending with Globus Compute); come here for the details.

Ferret gets jobs onto HPC sites and keeps track of them, through [GlobusIRI](https://github.com/wguanicedew/GlobusIRI). It knows the sites (hardware, queues, schedulers, containers and `/cvmfs`, facility status) and submits the jobs your own scripts already submit, unchanged. It follows those jobs to the end and can record what happened to them. It does not plan or analyse workloads: projects build that on top. [HPC_benchmark](https://github.com/radicaleid/HPC_benchmark)'s `hpcb` is one such project.

## Install

Ferret needs Python 3.10 or newer. Submitting, monitoring and tokens also need
[GlobusIRI](https://github.com/wguanicedew/GlobusIRI) (the `iri` extra); without it Ferret can
still show and render jobs. Use either uv or pip; both install the `ferret` command.

### With uv

```bash
# 1. uv itself (once; a single binary in ~/.local/bin, no root needed)
curl -LsSf https://astral.sh/uv/install.sh | sh     # or: pip install --user uv
source ~/.local/bin/env                              # or open a new shell; then: uv --version

# 2. Ferret, in a clone of this repository
git clone https://github.com/radicaleid/ferret.git && cd ferret
uv sync --extra iri          # .venv/ with Ferret (editable), GlobusIRI (from its git repository) and pytest
source setup.sh              # FERRET_HOME, results and bundle folders, .venv/bin on PATH
uv run ferret --version && uv run pytest -q
```

uv picks a Python 3.10+ it finds, or downloads one if the system's is older (`uv python install 3.12`
does it explicitly; `uv sync --python 3.12` chooses it). `uv run CMD` runs CMD in `.venv` without
activating it; after `source setup.sh` plain `ferret` works too. To update: `git pull && uv sync --extra iri`.

**GlobusIRI's run index on MySQL/MariaDB.** GlobusIRI keeps its run index in SQLite under its work
folder by default; SQLite's WAL mode doesn't work on a network filesystem (AFS, EOS, NFS). To use a
MySQL or MariaDB server instead (GlobusIRI's `database.url` in its `sites.yaml`, see its
`docs/configuration.md`), install the driver with the `mysql` extra, and keep it in the update command:

```bash
uv sync --extra iri --extra mysql     # PyMySQL, from GlobusIRI's own mysql extra
```

`uv sync` makes `.venv` match exactly the extras it is given: a later `uv sync --extra iri` alone
removes PyMySQL again, as it removes anything added with `uv pip install`. With pip: the `[mysql]`
line below.

From another uv project (HPC_benchmark, ...):

```bash
uv add --editable ../ferret --extra iri      # or: uv add "ferret-hpc[iri] @ git+https://github.com/radicaleid/ferret.git"
```

### With pip in a venv

```bash
git clone https://github.com/radicaleid/ferret.git && cd ferret
python3 --version                            # 3.10 or newer (Perlmutter: module load python)
python3 -m venv .venv                        # the same .venv/ that setup.sh puts on PATH
source .venv/bin/activate
python -m pip install --upgrade pip
pip install "globusiri @ git+https://github.com/wguanicedew/GlobusIRI"   # not on PyPI
#   or, for its run index on MySQL/MariaDB: pip install "globusiri[mysql] @ git+https://github.com/wguanicedew/GlobusIRI"
pip install -e ".[iri,test]"                 # Ferret (editable), GlobusIRI already there, pytest
source setup.sh
ferret --version && pytest -q
```

Activate the venv in every new shell (`source .venv/bin/activate`, or `source setup.sh`, which puts
`.venv/bin` on PATH). Leave out `-e` for a fixed copy that does not follow the checkout; then
reinstall after each `git pull`. Leave out `iri` (and the GlobusIRI line) to only show and render jobs.

### Then, either way

```bash
globusiri init                                    # GlobusIRI's config: edit <WORK_DIR>/config/sites.yaml
globusiri iri login NERSC_Perlmutter && globusiri https login NERSC_Perlmutter   # once per site
ferret --site perlmutter vet                      # config, paths, facility status, tokens
```

On Crux, first set your project's image and cvmfsexec in `user/config.yaml` (see [Sites](#sites)); `ferret --site crux vet` says what is missing.

## Examples

[examples/](../examples/README.md) has working jobs for both sites, each one short script: PyTorch from an ATLAS
nightly on Crux (cvmfsexec) and Perlmutter (ALRB), an Athena ART test, the FastChain test, NERSC's own PyTorch
on 2 nodes x 2 tasks without a container, and GlobusIRI's hello job files. The PyTorch payload trains on
fake data, so it needs no download. `MODE=show bash examples/atlas/crux_pytorch.sh` lists the job without
submitting it.

## Commands

| group | commands |
|---|---|
| sites | `site discover [RUN]` (alias `sniff`), `site show` (alias `den`), `site status [--wait]`, `site paths` |
| jobs | `adopt show/render/submit/check/batch SCRIPT [ARGS]` (alias `ferry`), `submit BUNDLE\|JOB.yaml`, `status RUN [--watch]`, `runs`, `record RUN`, `cancel RUN`, `fetch RUN` |
| tokens | `auth refresh`, `auth status`, `auth cron show/install/status/run/remove` |
| readiness | `vet` (alias `doctor`) |
| CVMFS upkeep | `cvmfs alien setup/check/clean [--apply]`, `cvmfs alien report RUN` |

Every command that writes, deletes or submits takes `--dry-run`: it does the read-only checks (settings, site, bundle, tokens, paths), prints what it would do, and writes, changes and submits nothing (exit 0 when the checks pass; README, "Dry runs"). Commands that render files to check them also take `--keep-temp`.

Global options: `--site` (default `$FERRET_SITE`, else `site:` in `configs/defaults/defaults.yaml`, which ships as `crux`; change it in `user/config.yaml` with `defaults: {site: perlmutter}`), `--site-file`, `--globusiri-sites`, `--no-globusiri-sites`. The site profile's `globusiri_site` is also the GlobusIRI site a job file or token command falls back to (`$FERRET_GLOBUSIRI_SITE` overrides it).

### Where settings live

Ferret ships its settings in `src/ferret/configs/<kind>/` (`sites`, `presets`, `errors`, `cron`, `defaults`; `outputs` and `resources` follow) and its job-script templates in `src/ferret/templates/`. The first `ferret` command (or `ferret init`) copies both into the Ferret folder, on the machine where you run `ferret`:
```
$FERRET_HOME/              default <project folder>/ferret_local (the repo for a checkout, else the folder holding the venv)
  configs/<kind>/          copied; never overwritten
  templates/               copied; never overwritten
  user/config.yaml         your changes only
  user/discovered/<site>.yaml   written by `ferret site discover`
  logs/  discovery/        watch logs, discovery job bundles
```
`user/config.yaml` names only what differs, as `<kind>: <file name>: <settings>`, deep-merged over the files:
```yaml
sites:
  crux: {queues: {debug: {max_nodes: 2}}}
outputs:
  level: minimal
presets:
  atlas: {env: {EXTRA_VAR: "1"}}
errors:
  error_hints: [{match: "my facility says no", hint: "ask the admins"}]
```
Layers, later wins: your copies in `$FERRET_HOME/configs` → project folders on `$FERRET_CONFIG_PATH` (each laid out like `configs/`) → `user/discovered/` (sites) → `user/config.yaml` → the GlobusIRI site config (sites) → per-job options. `ferret config paths` lists them, and `ferret config show sites/crux` prints the merged result with the files it came from.

Each command compares the copies with the installed Ferret and warns about every file the new version changed or added since it was copied. `ferret config update` replaces the files you have not edited and writes `<file>.new` beside the ones you have. Templates are code and must match the Ferret that renders them: a template copy you never edited, which the installed Ferret has changed, is not used, and writing a job stops (exit 7) until `ferret config update`. A copy you have edited is used as it is, with the warning. Jobs on the facility never read these files: Ferret writes the settings into each job.

Environment variables:
- `FERRET_SITE`: the default site profile.
- `FERRET_HOME`, `FERRET_CONFIG_PATH`: the Ferret folder and project config folders (above).
- `FERRET_BUNDLE_DIR`: where bundles are written, as `<site>/<job name>` (default `./bundles`).
- `FERRET_PRESETS`: environment presets.
- `FERRET_CREATE_PATHS`: `0` only checks GlobusIRI paths and creates none.
- `FERRET_TOKEN_MIN_LIFETIME` and `FERRET_GLOBUSIRI_SITE`.

## Sites

A site profile (`configs/sites/<name>.yaml`) describes:
- the hardware (cores, NUMA domains, memory);
- the queues and their limits, and the scheduler (`pbs` or `slurm`);
- the batch defaults, including whether the IRI starts the job script once or once per task;
- how jobs reach containers and `/cvmfs` (native, or cvmfsexec inside an image), and the network (proxy, Frontier);
- the facility status endpoint.

Shipped: `crux` (ALCF, PBS, cvmfsexec) and `perlmutter` (NERSC CPU nodes, Slurm, native `/cvmfs`).

**Your project's own paths.** A profile ships the facility's facts, not your project's files. The ones it
needs are listed under `required_settings` in the profile; set them in `user/config.yaml`. Crux needs the
ATLAS el9 image and the self-extracting cvmfsexec your project keeps on Eagle:
```yaml
sites:
  crux:
    software:
      image: /lus/eagle/projects/<project>/<path>/atlas-grid-almalinux9.sif
    cvmfs:
      exe: /lus/eagle/projects/<project>/<path>/cvmfsexec_4.51_el9
    storage: {project_root: /lus/eagle/projects/<project>}     # optional: quotas in the job record
```
Until they are set, a job in a container is refused with these lines, and `ferret vet` lists what is
missing; a job with `--container none` needs none of them.

The profile in use is assembled in layers:
1. Ferret's profile (your copy in `$FERRET_HOME/configs/sites/`).
2. `sites/` in each folder on `$FERRET_CONFIG_PATH`: a file with the same name is deep-merged, and a file with a `name:` is a new site. Projects use this layer for their own keys; HPC_benchmark, for instance, adds its NUMA layout and per-queue job limits in its own `sites/<site>.yaml`, e.g.
   ```yaml
   # <project>/configs/sites/crux.yaml
   batch: {queue_limits: {debug: {max_user_jobs: 1}}}
   ```
3. The overrides installed by `site discover`.
4. `sites: <name>:` in `user/config.yaml`.
5. The GlobusIRI site config.

**Settings GlobusIRI also uses come only from GlobusIRI's `sites.yaml`**, so Ferret, HPC_benchmark and GlobusIRI agree and you set them in one place:

| Ferret key | GlobusIRI key, under `sites.<GLOBUSIRI_SITE>` |
|---|---|
| `batch.account` | `job_defaults.project` |
| `batch.custom_attributes` | `job_defaults.custom_attributes` |
| `batch.resources.<key>` other than `n_node`, `n_task_per_node`, `n_cpu_per_node`, `n_cpu_per_task` (e.g. `constraint`) | `job_defaults.<key>` |
| `storage.work_root` | `remote.work_dir` |
| `status.api` | `iri.base_url` |
| `status.api_version` | `iri.api_version` (absent: GlobusIRI's default for the site's `facility`, ALCF v2 and NERSC v1; a GlobusIRI without IRI v2 support: v1). Ferret's facility status check calls `/api/<version>/status`, so it uses the same API version as GlobusIRI. A profile's `status.api_path` still forces a path |

Set in a Ferret layer (a profile, a project folder, `user/config.yaml`), they are ignored, with a warning naming the file and the GlobusIRI key. A job is refused when there is no project: neither in GlobusIRI nor given by the job (`-A`, `--set resources.project=...`); the message names the key and the file. Each shipped profile lists the GlobusIRI keys it relies on at its top, with the values used so far. Ferret's layout defaults per site (`n_cpu_per_node`, `n_task_per_node`) stay in its profiles.

`ferret site show` prints the result.

`ferret site discover` submits Ferret's discovery job, waits for it, and installs the site overrides.
- The job collects queues and limits (`qstat -Qf` / `sacctmgr qos`, `sinfo`), nodes, the user's jobs, the allocation, Lustre and site quotas, CPU frequency settings, modules and the environment, plus the job record.
- For tuning the container and the CVMFS cache it also records the node's own storage (`/tmp`, `/var/tmp`, `/dev/shm`, `$TMPDIR`, `software.tmpdir`: type and free space; `tmpfs` is held in memory), the apptainer the jobs use (found as they find it, with its version, the settings of its `apptainer.conf` and how long the image takes to start, twice) and the path a CVMFS download takes: the configured `cvmfs.server_url` (if set) and each of `cvmfs.probe_urls`, with its root catalog, through `network.proxy` and without it, on the node and inside the image (HTTP code, bytes, seconds, speed). They are in `discovery.json` (`local_storage`, `apptainer`, `cvmfs_download`) and `discovery.md`; every job record has each node's `local_storage` too.
- Two node and software facts: `smt_threads_per_core`, the hardware threads per core (lscpu's `Thread(s) per core`; 1 when `/sys/devices/system/cpu/smt/active` is 0), and `cvmfsexec_ram_plugin`, whether the site's cvmfsexec (`cvmfs.exe`) has CVMFS's in-memory cache plugin, which `cvmfs.cache.memory` needs. For that the job unpacks a copy of the file in a scratch folder with `cvmfsexec -v` (which mounts nothing), looks into its client package, and removes it; `discovery.json` has the version and every cache plugin under `cvmfsexec`. A site without cvmfsexec (no `cvmfs.exe`, e.g. Perlmutter's own `/cvmfs`) records `cvmfsexec: {configured: false}` and `cvmfsexec_ram_plugin: null`, and writes no `cvmfs:` override; `cvmfs.cache.memory` does not apply there.
- The node's IP families, `network_ip`: whether the compute node has a global IPv4 and IPv6 address and a default route of each (`ip addr` / `ip route`), and, for the Frontier server, the Frontier proxy (the first `serverurl` and `proxyurl` of `network.frontier_server`) and the CVMFS proxy (`cvmfs.http_proxy`, else `network.proxy`), whether each resolves per family (`getent ahostsv4|ahostsv6`) and accepts a TCP connect (5 s, the first address). A network error reads differently on a node without IPv6: a client given a service's IPv6 address cannot connect, which is a setup issue (for Frontier, `preferipfamily=4`) that a retry does not fix. In `discovery.json` and `discovery.md`; not an override.
- Queue limits from `qstat -Qf` (PBS) or the QOS (Slurm): walltime and node range, and every count limit by whom it binds. In PBS, `max_run` counts running jobs, `queued_jobs_threshold` waiting jobs and `max_queued` all jobs (waiting and running); each for each user (`u:`), each project (`p:`), each group (`g:`) or all users together (`o:`). They become `max_running_user`, `max_queued_user`, `max_jobs_user`, the same with `_project` and `_group`, `max_running_all`, and `max_nodes_all` (nodes in use by all users, Crux `debug`: 8). A routing queue (Crux `workq-route`, which routes to `workq`) gets the stricter of its own and its execution queue's node and walltime limits (176 nodes, not its own 184; `discovery.md` shows its own too); its job counts stay its own (100 per project). `adopt` warns about a walltime below a queue's minimum too.
- The overrides (queue limits, node facts with `node.smt`, quotas, and `cvmfs.cvmfsexec_ram_plugin` with `cvmfs.cvmfsexec_checked`, the file it was checked in) go to `$FERRET_HOME/user/discovered/<site>.yaml`. With `cvmfs.cache.memory` on and no plugin found in the same file, `adopt show`, `vet` and `adopt check` warn, and `adopt submit` stops on the warning (without `--yes`). Discovery never overrides a `cvmfs:` setting.
- `site discover RUN` parses a finished run instead.

`ferret site status` asks the IRI Facility Status API whether the resources jobs use are up, degraded, down or in maintenance (`--wait` waits for an outage to end). `ferret site paths` checks the GlobusIRI paths, here and on the facility, and creates missing ones unless switched off.

### Environment presets

A preset (`configs/presets/<name>.yaml`) is the software environment a community's jobs expect:
- environment variables, with `{site.<key>}` values taken from the site profile;
- lines every bash of the job reads first (through `BASH_ENV`, since a batch shell has no aliases and no `~/.bashrc`);
- container short names;
- the `/cvmfs` path that must be present.

Ferret ships `atlas`: `setupATLAS` (then `asetup`, `lsetup`), `ATLAS_LOCAL_ROOT_BASE`, the site's Frontier servers, and `el9`/`centos7` images. Sites turn it on with `default_presets: [atlas]`. Use `--preset NAME` for one job, `--preset none` for no preset, `FERRET_PRESETS` for a default; your own presets go in `presets/` of a folder on `$FERRET_CONFIG_PATH`, changes to a shipped one in `user/config.yaml`.

## Your own scripts: `ferret adopt` (alias `ferry`)

`ferret adopt` submits the jobs your own submit script submits, through GlobusIRI, without changing any of your files.

```bash
ferret --site perlmutter adopt show   ./run_FastChain_test.sh              # what it would submit
ferret --site perlmutter adopt submit --map $PWD=$HOME/fc ./run_FastChain_test.sh
ferret --site perlmutter adopt submit --upload --set resources.queue=debug ./submit_container_job.sh <args>
ferret status <run id> --watch
```

Options go before the script, and everything after the script is passed to it.

**Checking options without submitting: `adopt check`.** It takes exactly the options of `adopt submit`, through the same parser, merges them with the site profile, `user/config.yaml`, `--site-set` and GlobusIRI's local `sites.yaml` as `submit` does, and prints one JSON report on stdout: the options as given, the site (with the `--site-set` changes), the outputs, the results.tgz limits, the walltime stop, the setup lines, the container, each `--set` as the GlobusIRI key it becomes, and the CVMFS settings. With a script it also gives each job as `submit` would build it (resources under Ferret's and GlobusIRI's names, tasks, stop, notes, warnings); a driver script that calls `sbatch`/`qsub` itself is not run, so its jobs are left out (the report says so). No bundle is rendered, nothing is written and GlobusIRI is not contacted. Options that do not parse come back in the same JSON (`"ok": false`, `"errors": [...]`). Exit code 0 when it all resolves, 2 with errors, 5 when the warnings would stop `submit` (without `--yes`). `report_format` names the version of the report's keys.

```bash
ferret --site crux adopt check --set resources.n_node=2 --output level=full --stop-before 10m ./task.sh
```

**Three kinds of script.** Ferret decides by reading the script, and only a driver is ever run on this machine (`--mode` overrides the choice):

| the script | Ferret | example |
|---|---|---|
| calls `sbatch`/`qsub` (a driver) | runs it here and captures each submission | `run_FastChain_test.sh` |
| has `#SBATCH`/`#PBS` lines (a batch script) | reads it; does not run it | `submit_container_job.sh` |
| neither (a plain script, the job itself) | submits it through the site's ready-made batch script; does not run it | a script that calls `asetup` and `Sim_tf.py` |

The ready-made batch script comes from the site profile; `ferret --site perlmutter adopt batch` prints it.
- It sets the scheduler defaults: 1 node, the default queue, 30 min, and the constraint, system and filesystems the site needs.
- It provides the environment of the site's presets (the `atlas` preset: `setupATLAS`, so `asetup`/`lsetup`, through `BASH_ENV`, and Frontier), `/cvmfs` access and the site's proxy settings.
- It runs your script unchanged, on the node itself or in a container.
- The container is chosen per job with `--container el9|centos7|<image or docker://...>` (and `--bind`), which sets `FERRET_CONTAINER` for that job.
- On Crux, where nodes have no `/cvmfs`, it mounts it with cvmfsexec inside the site's el9 image.
- Change the layout with `--set resources.n_node=2 --set resources.walltime=2h`, or keep an edited copy with `adopt batch -o mine.sbatch` and pass `--batch mine.sbatch`.
- Only the script itself is sent. `--upload` sends its whole directory, and `--map` uses a copy on the facility.

**What happens**
1. **Capture.** A driver script (one that calls `sbatch` or `qsub`) runs on this machine as it is. Stand-ins for `sbatch`/`qsub` record each call instead of submitting: its options, the batch script and its arguments, the submit directory, and the variables the script exported. Stand-ins for `squeue`/`qstat` report no jobs. Everything else in the script runs for real, so check it with `adopt show` first. Each `sbatch` in a loop becomes one job.
   A batch script with `#SBATCH`/`#PBS` lines is not run here. It is taken as `sbatch|qsub <script> <args>` from its own directory (`--mode` overrides this).
2. **Translate.** The command line wins over `#SBATCH`/`#PBS` lines, as the schedulers do. The site profile fills in the rest (account, constraint, PBS custom attributes).

   | Slurm | PBS | Ferret (`--set resources.<name>`) | GlobusIRI job file |
   |---|---|---|---|
   | `-N` | `select=N` | `n_node` | `n_node` |
   | `--ntasks-per-node` (or `--ntasks`) | `mpiprocs` | `n_task_per_node` | `n_process_per_node` |
   | `-c` × tasks per node | `ncpus` | `n_cpu_per_node` | `n_core_per_node` |
   | `-c`, `--cpus-per-task` | `ncpus` ÷ `mpiprocs` | `n_cpu_per_task` | — (Ferret asks for `n_cpu_per_node` = tasks × CPUs per task) |
   | `-t` | `walltime` | `walltime` | `duration` |
   | `-q`, `-A`, `-C` | `-q`, `-A` | `queue`, `project`, `constraint` | the same |

   You type and read Ferret's names (`--set`, site profiles, `user/config.yaml`, `adopt show`, `run.json`); GlobusIRI's job file and its `sites.yaml` keep GlobusIRI's. The table is `configs/resources/names.yaml`. The names before 0.4.0 (`n_process_per_node`, `n_core_per_node`, `duration`) are still read until 0.5, with a warning naming where they were used.
   | `--export` (default ALL) | `-V`, `-v` | exported before the batch script starts |
   | | other `-l` keys (`filesystems`, `place`) | `custom_attributes` |

   `--output`/`--error` are replaced by GlobusIRI's stdout/stderr stage-out, and `--mail-*` and `--module` are dropped. Ferret warns about options it does not translate: arrays, memory, GPUs, `--image` and dependencies.
3. **Run.** The job uses GlobusIRI's own `shell_job_template.sh`. Its `template_vars.command` starts your batch script, which travels with the job as an input, as sbatch and qsub copy it too.
   - Slurm starts the script in the submit directory, and `SLURM_SUBMIT_DIR`/`PBS_O_WORKDIR` point there when that directory exists on the facility.
   - On NERSC, the IRI already starts the script once per task, so an `srun` stand-in in the job just runs its command (`--label` is kept).

**Paths.** Arguments and variables often name local paths, such as `-B $localdir:/srv`.
- `--map LOCAL=REMOTE` points them at a copy that already exists on the facility.
- `--upload [DIR]` sends DIR's top-level files with the job (GlobusIRI `inputs`, one archive) and points DIR at the run directory.
- Without either, the paths stay as they are, and Ferret warns about those under the script's directory.

**Containers.** Ferret adds none. A job that needs a container starts its own in the script, with whatever image that job uses. `--container IMAGE` (with `--bind`, `--container-exe`) runs a batch script that has no container of its own inside an image. Ferret looks for apptainer in the site's `apptainer_paths`, then on PATH.

**Each task's log.** Every task, a single one too, writes its stdout and stderr to `task_<N>/script.log` in the working directory as it runs, so `tail -f task_0/script.log` follows it during the job without logging in to the node (the job's own output comes back only at the end; it shows the same lines). A single task runs in `task_0/work/` the same way as several (with `tasks.dir=own`, the default), so `--stageout` names its files as `task_0/work/<file>`; `results.tgz` takes them either way.

**CVMFS on Crux** (the `cvmfs:` block of the profile; job format 32). The job copies the self-extracting cvmfsexec (`cvmfs.exe`) into a work area and lets it unpack itself (`cvmfsexec -v`, which mounts nothing). Ferret's lines go into the unpacked `dist/etc/cvmfs/default.local`: the server from the config (`cvmfs.server_url`, `CVMFS_SERVER_URL`; none in the shipped Crux profile, because servers change, so set it in `user/config.yaml`, or leave it unset for the servers of cvmfsexec's own config), the proxy (`cvmfs.http_proxy`, the site's `network.proxy`, so never DIRECT), the cache, then anything in `cvmfs.client`. The server and proxy also go into `dist/etc/cvmfs/config.d/<repo>.local` for each repository (job format 38). CVMFS reads that file last, so the OSG config can't set them back. A `;` list in `server_url` is tried in order. Then `<area>/cvmfsexec <cvmfs.repos> -- <payload>` mounts the repositories with them. Ferret unpacks nothing itself, and the `default.local` each mount used comes back in `cvmfsexec_logs/<area>/`.

Two things about cvmfsexec's own config handling, both seen on Crux (2026-12-05):
- **Paths under `/var`, `/etc` or `/cvmfs`:** cvmfsexec's `mountrepo` puts its `dist/` in front of every config value that starts with one of these. Crux's `job_tmp` work areas are under `/var/tmp`, so Ferret writes them as `/./var/…`, the same folder, which `mountrepo` leaves alone.
- **A server only in `default.local` isn't used.** The OSG config repository, and cvmfsexec's own `config.d/config-osg.opensciencegrid.org.conf`, set `CVMFS_SERVER_URL` again after it. Since job format 38, Ferret also writes the configured server into each repository's `config.d/<repo>.local`. The log warns at each mount if a repository still uses another server (`WARNING: not the pinned server …`), and `log.cvmfs_server` checks the configured server itself.

| `cvmfs.cache.mode` | Cache | Work areas (`<cvmfs.cache.base>/<job number>/…`) |
|---|---|---|
| `node` (default) | one per node, CVMFS's default size unless `quota_mb` | `node<N>-<try>` |
| `task` | one per task: each task mounts /cvmfs itself; a failed mount is retried inside the container only `cvmfs.task_mount_retries` times, else the task ends with 90 | `task<T>-<try>` |
| `alien` | a shared folder kept between jobs, production's too (`alien.caches`, `use`, optionally over a read-only `lower`; `write: false` reads it only, with a per-node cache in front). It must exist, or the job stops with 89 | `alien<N>-<try>` (workspace only) |

**Mount time limit (`cvmfs.mount_timeout_s`, default 600, job format 36).** A mount try that hasn't started the script after that many seconds is stopped, and the next way in `mount_retries` is tried. A job where no try started the script ends with 88. Once the node is told to stop (walltime), no further try is started. `0` means no limit. The in-memory cache's socket is always `/tmp/ferret_cvmfs.<uid>.<job>/<area>.sock`, removed when the job ends.

**In memory (`cvmfs.cache.memory`, job format 34; off by default).** `size: 4000` (MB, at least 100) or `size: "10%"` (of the node's RAM) keeps each mount's cache in RAM with CVMFS's `cvmfs_cache_ram` plugin, taken from the cvmfsexec's own `dist/` (`scripts/build_cvmfsexec.sh` lists the plugins in its `.info`; a cvmfsexec without it stops the mount with a message). It works with every mode:
- **`node`:** one RAM cache per node.
- **`task`:** one per task, so a node uses tasks × size.
- **`alien`:** the RAM cache sits in front of the alien cache (a CVMFS tiered cache). With `write: true`, new files are still added to the alien cache; with `write: false`, it is only read. It can't be combined with `alien.lower`, because CVMFS has a single tier.

How the plugin starts:
- **The launcher:** CVMFS starts the plugin through a small launcher the mount script writes, `<area>/cache_ram.sh`. The launcher gives the plugin the client's libraries from `dist/usr/lib64` and appends its messages to `cache_ram.stderr.log`.
- **The check before mounting:** the mount script first runs the plugin once on its own. If it can't run in the image, the job stops with an ERROR naming the plugin, the library folder and the plugin's error.
- **The logs:** each repository's client log says `connected to cache plugin at unix=…`. With `log.mount_debug`, the plugin's own debug log, `cache_ram.log`, comes back as well.
- **Tested** on Crux (job 385416, 2026-12-05), with 4000 MB in front of the alien cache.

For `node` and `task`, `over_disk: true` keeps the disk cache (`quota_mb`) under the RAM one. The RAM counts against the job's memory, and it must hold every file the job has open at once. On Crux, `job_tmp` is already in memory, so the plugin's gains there are a fixed size and eviction.

`cvmfs.cache.base` is where the work areas go:
- **`job_tmp` (default):** the scheduler's per-job folder on each node, the first of `job_tmp_paths` that exists. On Crux that is `/var/tmp/pbs.<job id>`, held in memory, which the scheduler removes even after a failed job.
- **`node_local`:** `software.tmpdir`.
- **`lustre`:** beside your GlobusIRI job directories, as before job format 32.
- **Or any absolute path.** On a shared root (`lustre` or a path), node 0 removes your own areas of jobs the scheduler no longer knows.

Each area also goes when its mount ends, and the leader's exit trap removes what is left.

- **Old names:** `software.cvmfsexec_exe`, `cvmfs_repos`, `cvmfs_server_url`, `mount_env`, `cvmfs_cache`, … still work, with one warning naming the file.
- **Per command:** `--site-set KEY=VALUE` changes any profile setting for one command (`--site-set cvmfs.cache.alien.use=test`), and says so. `adopt show` and `vet` print the mode, where it goes and the quota. Inside the container the job's log names each repository's server and proxy (`[ferret batch] cvmfs atlas.cern.ch: http://... via http://140.221.69.93:3128`) and warns when one goes DIRECT, or uses a server other than the configured `cvmfs.server_url`. With `--output log.cvmfs_server=on` (on at the full level), node 0 first asks the configured server for each repository's manifest, through the CVMFS proxy, and logs the HTTP code and time: `cvmfs server check: atlas.cern.ch: HTTP 200 in 0.05 s (…)`, or a WARNING for each repository it doesn't serve (Crux, 2026-12-05: 503 for all of them). It also logs what each repository cost, right after the mount and again when the script ends (`[ferret batch] cvmfs atlas.cern.ch at end: downloads=… rx_kb=… speed_kbs=… hitrate=…% io_errors=… timeout_s=… catalogs=… open_files=…`), and the size of cvmfsexec's cache (`cvmfs cache at end: … kB in …`): the difference between the two is what the task read over the network. With `--output log.mount_debug=on` (on at the full level) the CVMFS client's logs come back in `cvmfsexec_logs/<area>/`, for the mount that worked as well as failed tries. `cvmfs.mount: <path>` uses a site script instead.

**Network inside the container (Crux).** The site's proxy (`network.proxy`) goes into every variable in `network.proxy_vars` (`HTTP_PROXY`, `HTTPS_PROXY`, `http_proxy`, `https_proxy`, `ftp_proxy`): on the host at the start, again after the host modules are loaded to find apptainer (they drop the lower-case ones), inside the container for every task, and again after the `--setup` lines, right before the script. `FRONTIER_SERVER` (the atlas preset takes it from `network.frontier_server`, with the ALCF proxy and `(preferipfamily=4)`) is set for every task before the `--setup` lines but not put back after them, because `asetup` builds on it and adds the release's own servers and proxies (job format 37). A setup that changed a proxy variable is named in the task's log (`... after the setup; set again to ...`). A changed `FRONTIER_SERVER` is named as kept, with a WARNING if the setup dropped one of the job's `proxyurl`s.

**Several tasks.** `--set resources.n_node=2 --set resources.n_task_per_node=4` runs 8 copies of a plain script; each finds its number in `$FERRET_TASK` (0-7) and its place on the node in `$FERRET_LOCAL_TASK` (0-3). Each task gets a folder of its own, `task_<N>/` in the script's working directory, holding its log `script.log` (the script's stdout and stderr; the job's output shows the same lines, each with its task) and `work/`, where the script runs, with links to the files of the working directory at the start (the script, uploaded inputs; not Ferret's or GlobusIRI's files). A script written for one copy, such as an ATLAS test, then finds its inputs and its copies do not overwrite each other's files. `$FERRET_TASK_DIR` and `$FERRET_TASK_LOG` name them; results.tgz brings back the logs and what each task wrote (not the links). Read the linked inputs, do not write to them. The script itself is a copy in each `work/`, not a link, so a script that goes to its own folder (`cd "$(dirname "$(readlink -f "$0")")"`, as ATLAS test scripts do) stays in its task's folder instead of all tasks sharing the job's (where Athena's `runwrapper.*.sh` of one task is `Text file busy` for the next). Only a script uploaded at the top of the working directory is copied; one inside a subfolder (`sub/run.sh`) stays a link, as before. A task that leaves no file in its own folder gets a WARNING in the job's output only when there is a sign that its script went to another folder: the task failed, or files appeared in the job's own folder while the tasks ran (a script that only prints writes nothing to `work/`, and gets none). The names are settings (`outputs: {tasks: {folder: task_, work_dir: work, log: script.log, no_links: [...]}}` in `user/config.yaml`; `work_dir: ""` runs the script in `task_<N>/` itself). Per job, `--output tasks.folder=inst_ --output tasks.width=3 --output tasks.log=payload.log` gives `inst_000/payload.log`, `inst_001/…`; `width` zero-pads the number so the folders sort right past 9 (default `0`: `task_7`). `--output tasks.dir=shared` runs all tasks in the working directory instead, for scripts that pick their own paths from `$FERRET_TASK`. Each task runs in a session of its own and writes to its log, not to a pipe: what it leaves running when it ends is stopped then, so a leftover process cannot keep the job from ending. Ferret's batch script runs once per node as the *node leader*: it records the node, picks a `TMPDIR` the container can see, and enters the container once (one apptainer start, one `/cvmfs` mount and one cvmfsexec cache per node); inside, it starts the node's tasks side by side, each with a `TMPDIR` of its own (removed when the task ends). `--set resources.n_cpu_per_task=16` asks for 4 x 16 CPUs per node and pins each task to its own 16 with `taskset`. On Crux the IRI starts the batch script once, so it starts one leader per node with the site's launcher (`software.launch_nodes`: `mpiexec -n <nodes> --ppn 1`); on Perlmutter Ferret asks the IRI for one process per node (`adopt show` lists the tasks per node you asked for). Every task writes its exit code to `done.txt`; only task 0 ends non-zero, with the code of the first task (in task order) that failed, so one failure never makes the launcher or Slurm stop the other tasks, and the record and results are always packed. Each output line is stamped with the task that wrote it (the leader prefixes each line with `<task>| `, the stamping turns that into `[task N]`). At walltime (SIGTERM) every task gets the signal and notes its code, and task 0 packs at once instead of waiting `node_wait_s` for the rest. Before that, Ferret stops the tasks itself so the rest of the walltime goes to the end of the job (codes, record, archives) and the job ends by itself, which lets GlobusIRI download everything: each node's task starter sends `SIGTERM` (as the PanDA pilot does) to every task and what it started 5 minutes before the requested walltime ends, but never more than 10 % of it, then `SIGKILL` 60 s later to whatever is left. The record notes the stop as the pilot's `REACHEDMAXTIME` (1213), plus the pilot's code for the signal (`SIGTERM` 1201), and `ferret record` prints a `stopped before the walltime` line. Per job: `--stop-before 10m` (taken as given), `--stop-before 0` (off), `--stop-signal USR1`; for every job, `walltime_stop` (before, at_most, signal, grace, reason, pilot_signal_codes) under `defaults:` in `user/config.yaml`. `adopt show` prints the plan. `adopt show` says how the tasks will start.

**Log lines.** Ferret stamps every line of the job's stdout and stderr like the PanDA pilot wrapper does: `2026-11-25 11:41:46,121 [task 3] …`, in UTC, with the task (rank) number. The output of all tasks can then be merged and sorted. Ferret's own lines read `… [ferret task 3] …`. `--output log.stamp=off` (or `--no-label`) leaves the output as it is. The stamping filter is a small perl script sent with the job (`ferret_label.pl`); before the job starts, Ferret tries it on one line, falls back to bash + `date`, and if neither works it says why and leaves the output unstamped, so stamping never stops a job. The job log says which way it used (`line stamping with perl (/usr/bin/perl)`).

**Which Ferret wrote a job.** The first line every job writes names the Ferret build that wrote it: `… [ferret task 0] job written by ferret 0.3.0+gdd72b55 at 2026-11-25 12:03:22 UTC (job format 3); run directory … on nid004489`. `ferret --version` shows the build on this machine and where it is loaded from (an installed copy, not a git checkout, keeps old code until it is reinstalled). `ferret submit BUNDLE` refuses a bundle written with an older job format (exit 7) and prints the command that writes it again; `--allow-stale` submits it as it is. `ferret adopt submit` always writes a fresh bundle.

**What Ferret writes.** Every item Ferret writes for a run, on the facility and here, is listed in `configs/outputs/outputs.yaml` and switches on or off. A level picks a set, and single items change on top of it:

| item | minimal | standard | full |
|---|---|---|---|
| `log.stamp` line stamping | | ● | ● |
| `log.ferret` Ferret's own lines (ERROR lines always) | | ● | ● |
| `log.cvmfs_server` the configured `cvmfs.server_url` asked for each repository just before the mount, inside the container (curl's exit code and message when it fails) | | | ● |
| `log.mount_debug` cvmfsexec logs, bash -x try, server checks (Crux) | | | ● |
| `scratch.keep` `.ferret/` at the end | never | on_failure | on_failure |
| `results` results.tgz | | ● | ● |
| `record.timeline` script start, end, exit code | | ● | ● |
| `record.usage` per task: CPU time used (user, system), its largest process's peak memory, blocks read and written | | ● | ● |
| `record.scheduler`, `record.env`, `record.nodes`, `record.software`, `record.container`, `record.storage` | | | ● |
| `local.unpack` results.tgz unpacked here | | ● | ● |
| `local.job_logs` the PBS/Slurm stdout and stderr copied to `results/<run>/job_logs/` | ● | ● | ● |
| `local.run_json`, `local.iri_report` | ● | ● | ● |
| `local.watch_log` a log file per watch | | ● | ● |

Standard is the default. Change it in `user/config.yaml` (`outputs: {level: minimal, items: {record.nodes: on}}`) or per job with `--output level=full` and `--output record.env=off` (repeatable; a level given per job starts from that level alone). `--record` is `--output level=full`, `--no-label` is `log.stamp=off`, `--no-results` is `results=off`. `ferret config outputs [--output ...]` prints every item, its value and where the value came from; `adopt show` prints the level and what differs from it; the bundle's `workflow_summary.json` and the run's `run.json` keep what the job was written with.

**Before submitting.** `adopt submit` stops (exit 5) when there are warnings, until you add `--yes`. `--set` changes any GlobusIRI job key, for example `resources.queue=debug`. `--only 2,3` picks submissions, and `--stageout FILE` downloads files at the end. Each job gets a bundle under `$FERRET_BUNDLE_DIR/<site>/<job name>`, one folder per site profile, so the same script rendered for Crux and Perlmutter at the same time gets two bundles. Run ids stay unique too: a second submission in the same second gets `-2`. A bundle holds `globusiri_job.yaml`, `captured.json` (the raw call) and `workflow_summary.json`.

## Job records

An adopted job collects the record parts its outputs turn on (standard: the timeline only; `--record` / `--output level=full`: all), and `ferret submit --record JOB.yaml` adds the whole record around a job on GlobusIRI's `shell_job_template.sh`. It costs a few seconds at each end and never changes the job's exit code.
- **Before the job:** rank 0 records the start time (`record.timeline`), the scheduler's view of the job (`scontrol -o` / `qstat -f -F json`, `record.scheduler`), the whole environment, secrets masked (`record.env`), host software (`record.software`) and the run directory's files, bytes and quotas (`record.storage`). The first task on each node records its hardware: `lscpu`, `meminfo`, `numactl`, OS, kernel and load (`record.nodes`).
- **Around each task** (`record.usage`): the task runs as the child of a small `python3` parent, which appends one line to `usage.tsv` when the task ends: the operating system's count for the task and everything it started (CPU user and system time, the peak memory of its largest process, blocks read and written; network file systems may count no blocks). It runs where the task runs, so inside a container it is the image's `python3`, and the container's own start is not counted. Signals and the exit code pass through; without `python3` there the task runs unmeasured.
- **Each task's cgroup** (`record.nodes`, job format 22): one line per task in `task_cgroups.tsv` (its cgroup, the site's job cgroup from `software.job_cgroup`, and whether that exists on the node). `ferret record` says whether the tasks ran inside the job's cgroup, where the job's memory limit applies (on Crux copies started by PALS itself ran in `/system.slice/palsd.service`).
- **Container (`record.container`):** for adopted jobs, the site batch script writes how it ran the script: `jobinfo/host/container.txt` (none, apptainer, cvmfsexec or alrb, with the image, runtime and swtype) and `container_inside.txt` (the image's OS and the runtime's variables, seen from inside). The node's own `apptainer.txt` often says there is none on the PATH at job start, because Crux loads apptainer from a module and ALRB brings its own.
- **Few files:** each collection point is one file of sections (`=== lscpu.json ===` then the output): `nodes/<host>.txt` per node, `host.txt`, `pbs.txt` or `slurm.txt`, `storage.txt`, `env_full.txt`, the timeline. A full record of a 2-node job is 7 files, not ~35; the end-of-job marks are lines of one `done.txt`. Records written before job format 17 (one file per command) are still read.
- **After the job:** once every task has ended, rank 0 records the end time with the exit code and the storage again, and packs `jobrecord.tgz`; the loose `jobinfo/` is then removed, so the archive is the only copy. GlobusIRI downloads it with stdout/stderr. The scheduler's view at the end is not taken again: the IRI job report has it, in `run.json`'s `scheduler` section.

The record goes into the run's `run.json` (see below) by itself, as `job_record` (schema `ferret.job_record/v1`). `ferret record RUN` prints a summary and writes `run.json` again:
```
61912345 on NERSC_Perlmutter (regular, 1 node(s)): queued 19m32s, ran 1h26m16s of 2h0m0s (72%), exit 0
node nid004123: AMD EPYC 7763 64-Core Processor, 2 sockets, 128 cores, 8 NUMA, 503.2 GB
```
The collectors (`src/ferret/templates/jobinfo.sh.j2`) are also what the discovery job uses. Projects that write their own job scripts can source them too (`ferret.record.collectors(site, run_name)`).

## Submitting and following jobs

**Watching many runs.** `ferret status --watch` keeps current runs apart from finished ones, grouped by site. It starts with one block: per-site counts of the watched runs, and how many runs were already over (counted once, never repeated). Each pass prints only what changed, under one time stamp, with the run's queue: `debug  <run> submitted -> running (job …, waited 39 m)`, or `running -> finished (exit 0, 14 m)` plus where the results landed or why it failed, with a hint. Several runs of a site retrying or failing the same way get one line with a count (`--detail` lists each run). After `--heartbeat N` quiet passes (default 10, 0 = never) there is one line of counts per site and queue: `crux debug 1/1 running · 1/1 queued (oldest waiting 38 m), at the per-user limit · workq-route 3 running · 2 queued │ 9 ended so far`. Queued means the scheduler has the job and hasn't started it; a run with no scheduler job yet (uploading, submit retries) counts as submitting. `n/limit` and "at the per-user limit" come from the site profile's `queues.<name>.max_running_user` / `max_queued_user`; a queue with only a per-project running limit (Crux `workq`: 10) shows `n/10 running (project limit)`, counting only the watched runs; a run's queue from its job file, else the profile's `default_queue`. Only the watched runs are counted, not other jobs of yours in the queue. Every `--running-every MIN` minutes (default 30, 0 = never) there is one block of the jobs still running (how long each has run) and the jobs queued (how long each has waited), by site and queue. A job already running when the watch began shows as `running at least …`, with its time since submission. Two signs that a site is in trouble, each said in one brief line ending `(details in the watch log)`, again when it is over, and first in the heartbeat meanwhile:
- **The facility's status:** every `--facility-every MIN` minutes (default 10, 0 = never) the watch asks each watched site's facility status API (as `ferret site status` does): `crux facility DOWN: Crux outage since 14:55 UTC, end not announced`, later `crux facility UP again (was down for 2.7 h)`. The full report goes to the log. It shows only what the facility publishes.
- **No job states coming in:** GlobusIRI's monitor calls failing for a site's runs (or Ferret's whole monitor pass failing) for 5 minutes: `crux no job states from GlobusIRI since 09:02 (6 failed call(s); last: ConnectionError …)`, later `crux job states coming in again (none for 2.1 h)`. This doesn't depend on the facility announcing anything. Each failed call is in the log, not on the terminal. At the end comes a table of the runs that ended during the watch, by site. GlobusIRI's own lines go to the log, tagged with the run a job id belongs to; `--globusiri-log` shows them too. Every watch writes a log (UTC times) to `<state dir>/watch/watch-<UTC time>.log`, or `--log FILE`; `--silent` prints only that path. `--site crux` (repeatable) narrows to one site. Without `--watch`, `ferret status --all` lists `active now` and `ended in the last 24h` (`--since`), by site.

**No retries for test jobs.** `--no-retry` (or `--max-attempts N`) on `submit`, `adopt submit` and `resubmit` makes GlobusIRI end the run at its first failed step (its `max_attempts`, default 5). For every job, set `FERRET_MAX_ATTEMPTS=1`, or `max_attempts: 1` in a site profile. Download/upload retries are GlobusIRI-wide settings in its own config: `defaults.transfer_retries` (default 3) and `defaults.transfer_retry_interval` (10 min).

**Backends.** What submits and follows jobs is a backend (`ferret/backends/`): `globusiri` (the default) or `globuscompute` (a placeholder, not implemented yet; its module describes the planned mapping). Choose with `--backend`, `$FERRET_BACKEND` or the site profile's `backend:`; `ferret backends` lists them, the chosen one, and what each can do (submit, monitor, watch, watch_all, cancel, list_runs, ...). Other packages can add one through the entry-point group `ferret.backends`. A backend implements `submit`, `monitor` (one pass over several runs) and optionally `cancel`, `list_runs`, `run_state` and its own `watch`; Ferret's own work (bundle checks, results, tables, resubmit) works unchanged on top. Watching uses the backend's own loop when it has one. GlobusIRI: `status --all --watch` runs GlobusIRI's daemon (every active run, new submissions included; Ferret renews tokens and reads the saved state between its passes; if another GlobusIRI daemon already runs for the work directory, Ferret only reads the state it writes). For named runs, each pass is one GlobusIRI `monitor` call for all of them, because the daemon cannot be limited to chosen runs. A backend without a loop of its own gets monitor passes every `--poll` seconds.

**Why a run failed.** A failed run's status line gives the reason: the scheduler's own error line when there is one. A retried step gets the same. Under it goes a hint when Ferret recognises the error, e.g. a NERSC project with no hours left, too many CPUs for the QOS, or a rejected token. Hints are data: `configs/errors/error_hints.yaml` (generic Slurm/PBS/IRI), your own under `errors: error_hints:` in `user/config.yaml`, and a site profile's `error_hints:` (NERSC's are in `perlmutter.yaml`). `{project}`, `{queue}` and `{site}` are filled from the run's job file. During Ferret's GlobusIRI calls, GlobusIRI's own warnings print as one line each instead of tracebacks. Before `status --all --watch` starts GlobusIRI's daemon, Ferret rebuilds GlobusIRI's run index if it lists runs whose `state.json` is gone, because the daemon works from the index and would fail on them every pass. `ferret runs --reindex` does that by hand.

**Refusals that cannot change are not retried.** GlobusIRI retries a failed submit up to 5 times, one pass apart, even when the scheduler's answer cannot change: no allocation left, wrong queue or project, more CPUs than the QOS allows. When Ferret sees a run retrying its submit with an error its hints mark `final: true`, it stops it through GlobusIRI's cancel (no job exists yet) and records why in `ferret_stopped.json`. This happens right after `ferret submit` / `adopt submit`, or during `status` / `--watch`. Ferret never cancels a queued or running job because of an error. Retrying again is manual: `ferret retry RUN` reopens the same run (Ferret will not stop it again), `ferret resubmit RUN --set ...` starts a new one, and `--keep-retrying` at submit keeps GlobusIRI's retries for that run. `FERRET_STOP_PERMANENT_ERRORS=0` turns it off; `FERRET_STOP_STEPS` (default `submit`) names the steps it applies to. The proper fix is in GlobusIRI; see `docs/globusiri-permanent-errors.md`.

**Several runs, cancelling, changing a queued job.** `ferret status` takes several run ids, quoted globs (`'test_MC16_*'`) or `--all` (every run GlobusIRI has not finished with). With `--watch` it prints one line per run on each pass and each run's results as it ends, then a table (status, IRI job, exit code, results). `ferret cancel RUN... | --all` cancels the IRI jobs, queued or running, and their transfers. It asks first for `--all` or a glob, unless `--yes`. For a job that had started, it then waits for the job to stop on the facility (task 0 packs the record and results when it is told to stop; at most `cancel.wait_s`, 300 s, in `configs/defaults/defaults.yaml`) and downloads its stdout/stderr, `results.tgz` and `jobrecord.tgz` into GlobusIRI's run directory, then unpacks the results and writes `run.json` as for any run that ended (GlobusIRI's own cancel downloads nothing). `--no-fetch` skips that; `cancel.fetch: false` in `user/config.yaml` (`defaults:`) turns it off. `ferret fetch RUN... [--wait S]` does the same later, for a run that ended without its files; what came back is in `ferret_fetch.json`. GlobusIRI cannot change a job after it is submitted, so `ferret resubmit RUN --set resources.queue=regular --set resources.walltime=2h` renders the bundle again with the `ferret adopt` command saved in it plus your new settings, so the queue checks run again. Only if that is clean does it cancel the old run and submit a new one. It refuses once the job is running, unless `--force`. Each run remembers its bundle in `ferret_submission.json`.

**The job's files come back.** As before Ferret 0.3.0, the files a job writes come back. At the end, task 0 waits for the other tasks (`batch.node_wait_s`), then packs every file created or changed during the job into `results.tgz`. That covers the run directory, plus the directory it started in, as `job_dir/`. Inputs and Ferret's and GlobusIRI's own files are left out. GlobusIRI downloads the archive with stdout/stderr, and `ferret status` unpacks it into `$FERRET_RESULTS_DIR/<run_id>/files/` (default `./results`) when the run ends. `ferret results RUN` does the same by hand. The scheduler's own log (PBS on Crux, Slurm on Perlmutter: GlobusIRI's `<name>_stdout.txt` and `_stderr.txt`, with Ferret's `[ferret batch]` lines) is copied to `$FERRET_RESULTS_DIR/<run_id>/job_logs/` at the same time (`local.job_logs`, on at every level). Files over 500 MB, or past 5000 MB in all, stay on the facility and are listed with their size in `results_manifest.txt`; the smallest go in first, so logs always come back. Options: `--results-max-file-mb`, `--results-max-total-mb`, `--results-exclude GLOB`, `--output results=off`; site defaults go in the profile's `results:` block. `results_manifest.txt` is only in the archive.

**One file per run: `run.json`.** When a run ends, `ferret status` / `--watch` writes `$FERRET_RESULTS_DIR/<run_id>/run.json` (schema `ferret.run/v1`) next to `files/`, for programs such as HPC_benchmark:

| section | what | from |
|---|---|---|
| `site` | profile name, GlobusIRI site, facility, scheduler, node, the requested queue's limits, as they were at submit time | `ferret_submission.json` |
| `request` | name, resources, inputs, staged-out files, `--set` items | GlobusIRI's copy of the job file |
| `scheduler` | job id, state, exit code, queue, partition, account, nodes, node list, CPUs, submit/start/end, elapsed, time limit, CPU time used (`cpu_time_s`; PBS), allocated CPU time (`cpu_alloc_s`; Slurm's `cputimeraw`), requested memory, energy, and the per-step maxima (RSS, virtual memory, disk read/write) when the report has them (`schedulers.ACCOUNTING_FIELDS`; values verbatim, names the report lacks or leaves empty are left out), plus the IRI report verbatim under `iri` | `iri_job_report.json` |
| `globusiri` | status, steps, times, remote log directory | `state.json` |
| `results` | file count, bytes, files left on the facility | `files/results_manifest.txt` |
| `job_record` | measured timeline, hardware, storage, container (the record parts that were on). `storage` has the run directory's size and inodes, `inodes_total` (run directory + CVMFS cache) and `quotas`: the full quota reports at the start and the end (for Lustre: kbytes and files used, soft limit `*_quota`, hard limit `*_limit`) | `jobrecord.tgz` |
| `outputs` | what the job was written to write | the bundle's `workflow_summary.json` |

It is written again when one of those changes. The Slurm field names are sacct's, as NERSC's IRI reports carry them. NERSC's report holds only the allocation row, where the per-step columns (memory, disk, used CPU) are empty; ALCF Crux's has no accounting at all (2026-11-28). What the job actually used is therefore measured in the job: `job_record.usage` (`record.usage`), per task and totalled: `cpu_time_s` (user + system), `max_process_rss_kb`, `read_bytes`, `write_bytes`.

**Few files on the facility.** Ferret keeps its own files in the run directory under one folder, `.ferret/`: the batch script's helper scripts per task, the start and done marks, the job record's `jobinfo/` and the packing lists. Task 0 removes it at the end, so a job that ended well leaves its inputs, the job's own files, `results.tgz` and `jobrecord.tgz`. It is kept for a look when a task failed or did not report its end; the `scratch.keep` output (`never`, `on_failure`, `always`), or `FERRET_KEEP_SCRATCH` in the job's environment, changes that.

**Other scripts (Python, ML).** Ferret's batch script starts a script by its `#!` line. Without one, it goes by the extension: `.py` python3, `.pl` perl, `.R` Rscript, `.rb` ruby, `.jl` julia, anything else bash; a site profile can add entries under `software.interpreters`. `--interpreter 'python3 -u'` overrides both, and `adopt show` prints the result (`starts: ...`). For scripts that are not ATLAS jobs, use `--preset none`: no ATLAS environment and no container. `--container none` keeps the ATLAS environment but runs on the node. On Perlmutter, NERSC's PyTorch comes from `module load pytorch/<version>`, e.g. `--setup 'source /etc/profile; module load pytorch'`.

**ATLAS jobs run in a container.** With the atlas preset, Ferret's batch script always runs your script in an ATLAS OS container (el9 by default). Where the site profile has `software.alrb_container` (Perlmutter), it is entered the ATLAS way: `source /global/cfs/cdirs/atlas/scripts/setupATLAS.sh`, `TMPDIR=/tmp/$USER`, `setupATLAS -c el9 --swtype apptainer -m /global -m /pscratch -m <run dir>`, with your script as the container payload (`ALRB_CONT_RUNPAYLOAD`, as the PanDA pilot does). The payload file carries the preset's variables, what your submission exported and the site's `pass_env` names, because podman and shifter do not pass the host's environment. Your script's exit code is the job's exit code. Per job: `--container el9|centos7|docker://registry.cern.ch/atlas/athena:25.0.52|none`, `--swtype apptainer|podman|shifter`, `--bind DIR`, `--setup CMD` for commands and `--setup-script FILE` for a script, both repeatable and run in the order given. They run before your script, where it runs: inside the container when there is one (Perlmutter's ALRB container, Crux's el9 image with cvmfsexec), in the shell that then starts your script, so its exports and aliases carry over. A `--setup` value is split at `;` and `&&` outside quotes into one line each, so an alias defined in one part works in the next: `--setup 'setupATLAS -q; asetup Athena,main,latest'`. A setup script is sent with the job and sourced there. `adopt show` lists the setup lines and where they run. A failing setup command stops the job (exit 98) before the script (all job exit codes: "Exit codes" below). Mounts the site's setupATLAS makes itself (`implicit_mounts`; Perlmutter: /global, /pscratch) are not passed again. `adopt show` prints the exact `setupATLAS -c` line, and the job log repeats it.

**Queues.** A site profile can give a queue its own GlobusIRI resources (`queues.<q>.resources`); on Perlmutter `shared` and `shared_overrun` get half a node (128 CPUs) and `exclusive_node_use: false`, since NERSC rejects more. `--set` values win. `ferret adopt` checks the request against the queue's `max_nodes` (below 1 = a fraction of a node) and `max_walltime_min` and warns before anything is uploaded; `adopt submit` then needs `--yes`. `ferret status --watch` shows when GlobusIRI is retrying a failed step.

`ferret submit` takes a bundle (a directory with `globusiri_job.yaml`, plus `workflow_summary.json` for the run name) or a GlobusIRI job file.
- Before every submit and status pass, it renews the IRI and HTTPS tokens (and e2e when the job stages with Transfer) when they expire within `FERRET_TOKEN_MIN_LIFETIME` (2 h).
- `ferret status RUN [--watch]` makes GlobusIRI monitor passes. At the end, GlobusIRI downloads the staged-out files, and Ferret saves the IRI job report next to the run's state.
- `ferret runs` lists the runs on this machine.

## The shared CVMFS alien cache: `ferret cvmfs alien`

An alien cache is one folder on the facility's shared file system that every job's CVMFS client reads from and adds to, production jobs included. Ordinary jobs never create, check or clean it. `ferret cvmfs alien` does, with one small job submitted through GlobusIRI (one node, `upkeep.walltime`, the site's default queue). Set the folder once in `user/config.yaml`:

```yaml
sites:
  crux:
    cvmfs:
      cache:
        alien:
          caches:                                # one or more, side by side
            production: /lus/eagle/projects/<project>/<path>/cvmfs_alien
            test: /lus/eagle/projects/<project>/<you>/cvmfs_alien_test
          use: production                        # the one jobs (and upkeep without --cache) use
          group: <the project's unix group>      # optional: setup's group (default: the parent folder's)
          upkeep: {max_age_days: 60}             # optional: let clean remove objects unused for 60 days
```

| Command | What the job does |
|---|---|
| `cvmfs alien setup [--group G] [--fix-perms] [--wait [MIN]]` | Creates the folder (group-writable, setgid) and CVMFS's layout (`00`..`ff`, `txn/`, `quarantaine/`, and `.ferret/users/` for the jobs' leases), then checks it. On an existing cache it refuses while jobs hold live leases (see below), or waits with `--wait`. Safe to repeat; refuses an existing folder holding other files. A job in alien mode never creates the cache: run `setup` first, or the job stops with exit 89 and names the cause (missing, not readable, not set up, `txn/` not writable). With a shared work-area root (`cvmfs.cache.base: lustre` or a path), an alien cache can't be that root itself or sit inside one of its job-number folders, because each job removes the numbered folders of ended jobs. A named folder there (`<root>/cvmfs_alien_test`) is fine. With `base: job_tmp` (the default) or `cvmfs.mount: none`, nothing is checked. `--fix-perms` adds group write and setgid to the folders that are yours. |
| `cvmfs alien check [--count] [--no-write-test]` | Reports permissions, layout, a write test, whether access times are recorded, leftovers in `txn/` and `quarantaine/`, the jobs' leases (live and stale, each with its job, host and user), free space and inodes (each cached object is one file), and the Lustre group and user quotas for both space and files (a hard limit reached is a problem); `--count` adds every object with its size and age (slow). Exit 1 when the cache isn't usable as it is. |
| `cvmfs alien clean [--txn-age MIN] [--max-age DAYS] [--age-by atime\|mtime] [--apply] [--wait [MIN]]` | Lists (with the jobs' leases), and only with `--apply` removes, and only while no job holds a live lease (or after waiting for them with `--wait`): partial downloads older than `--txn-age` (120 min) and, with `--max-age`, objects not used (or not cached) for that long. It only unlinks files, which CVMFS says is safe at any time, even while jobs use the cache; never folders. Also removes stale leases. Writes `.ferret/last_clean.txt` in the cache. |
| `cvmfs alien report RUN` | Reads a finished upkeep run again. |

- **Common options:** `--cache NAME` (one of `caches`; default `use`), `--dir` (any folder), `--queue`, `--walltime`, `--no-wait` (submit and return), `--render-only` (write the bundle, submit nothing).
- **Before anything else, the job refuses:**
  - a folder that isn't absolute, is less than three folders deep, is a home folder or a file system's root;
  - for `clean` and `--fix-perms`, a folder that doesn't look like an alien cache.
- **One at a time:** a lock (`.ferret/lock` in the cache) lets only one upkeep job change the folder at a time. A lock older than the walltime is a killed job's and is taken over.
- **Jobs using the cache: leases.** While a job uses an alien cache, each of its nodes keeps a lease file in it, `.ferret/users/<run id>.node<N>` (its job, host, user, read or write), for the cache in use and the `lower` one. The node touches it every `cvmfs.cache.alien.lease.refresh_min` (5) and removes it when the mount ends; one not touched for `missed` (3) refreshes in a row was left by a killed job and is stale. `setup` and `clean --apply` refuse while a live lease is there (exit 1, status `busy`, nothing changed, the leases named), or with `--wait [MIN]` wait for them to end (at most MIN minutes; default half the walltime, so give a longer `--walltime` to wait longer). Jobs still take no lock against each other: CVMFS writes each object into `txn/` and renames it into place. A job that cannot leave its lease (no `.ferret/users/` it can write: run `setup` once more) says so with a WARNING and runs as before. `lease: {refresh_min: 0}` turns leases off.
- **Other people's files:** files owned by other people (production) are never changed.
- **What comes back:** the job's report is saved as `alien.json` and `alien.md` under `$FERRET_HOME/cvmfs/<run id>/`, with `alien_clean_list.txt.gz` (every file listed or removed) for `clean`.

### Rebuilding cvmfsexec

New ATLAS releases and nightlies need no rebuild: they come live from the repositories. Rebuild only when the CVMFS client itself should change: a CVMFS or cvmfsexec release with a fix you need, or a new OS in the image. `scripts/build_cvmfsexec.sh` does it safely:

```bash
scripts/build_cvmfsexec.sh --dest /lus/eagle/projects/<project>/<path>/image \
    --keep-local /lus/eagle/projects/<project>/<path>/image/cvmfsexec_4.51_el9 --group <unix group> --test-mount
```

- **Where it runs:** on a host with internet and `curl`, `rpm2cpio`, `cpio`, `git`. The result is for `--machine` (default `rhel9-x86_64`, matching the el9 image), not for the build host.
- **What it builds:** cvmfsexec at its newest release (`--cvmfsexec-ref`), the latest CVMFS from `--source osg` (`--cvmfs-version`). `--keep-local` carries over the `*.local` settings of the file you use now, showing what differs.
- **How it installs:** under a new name, `cvmfsexec_<version>_el9`, with a `.info` file beside it, through a temporary file and an atomic rename. It never overwrites a file, and works in a temporary folder that is always removed.
- **Switching** is your step: the script prints the `user/config.yaml` lines.

**As a Ferret job on Crux**, in the el9 image on a compute node (internet through the site's proxy), with no `/cvmfs`: `--site-set cvmfs.mount=none` runs the image without mounting anything, and `--preset none` skips the ATLAS setup that would need it. Ferret sends the script with the job; what follows `--` goes to it.

```bash
ferret --site crux --site-set cvmfs.mount=none adopt submit --preset none --container el9 \
    --set resources.walltime=30m scripts/build_cvmfsexec.sh -- \
    --dest /lus/eagle/projects/<project>/<path>/image --group <unix group> --test-mount
```

The image needs `git`, `curl`, `rpm2cpio` and `cpio`; the script names the first one missing. `cvmfs.mount: none` works for any job that needs the image but not `/cvmfs` (`null`, as on Perlmutter, still means the node's own `/cvmfs`).

## Copying folders between sites: `ferret e2e sync`

`ferret e2e sync SRC DST` copies a folder from one site's storage to another's with Globus Transfer
(GlobusIRI's e2e). SRC and DST are `SITE:/folder` with the facility's mount paths; each site's e2e
endpoint and `path_map` come from GlobusIRI's sites.yaml.

```bash
ferret e2e sync --dry-run crux:/lus/eagle/projects/P/data perlmutter:/global/cfs/cdirs/m/data
ferret e2e sync           crux:/lus/eagle/projects/P/data perlmutter:/global/cfs/cdirs/m/data
```

- The dry run lists the source on its endpoint (read only), checks the plan and shows the first file
  pairs; nothing is submitted.
- The copy is one tracked GlobusIRI transfer run (a stage-in to DST's site from SRC's endpoint), so
  `ferret status RUN` and `globusiri e2e task ID` follow it. `--no-wait` returns after submitting.
- When it ends, it prints what Globus did (files copied, files skipped because they were already
  there) and checks the result: both folders are listed again and every source file is shown by its
  absolute destination path as `OK` (same size), `MISSING` or `SIZE DIFFERS`. Any file not `OK`
  ends the command with 1.
- `ferret e2e check SRC DST` runs only that check (read only), e.g. after `--no-wait`.
- `--sync-level`: `exists` copies only missing files; `size` (default), `mtime`, `checksum` also
  replace files that differ that way. Nothing is ever deleted at the destination.
- Symlinks are skipped; a folder with more than 100000 files is refused (`--max-files N`).
- Needs the e2e token: `globusiri e2e login`, which asks you to sign in to every endpoint in
  `e2e.endpoints` that has `data_access: true`. Without an account at one of them (BNL, say), set
  its `data_access: false` in sites.yaml before logging in.

## Token upkeep with cron

`ferret auth cron` keeps the GlobusIRI tokens fresh without anyone logged in. It ships one runner, `src/ferret/cron/globusiri_cron.sh`, which refreshes the iri, https and e2e tokens and runs a live `globusiri validate`, with a lock, monthly logs and alerts. What differs between hosts comes from a profile in `configs/cron/hosts.yaml` (`improv`, `lxplus`, `default`), chosen from the hostname or with `--profile`:

| | improv (LCRC) | lxplus (CERN) | default |
|---|---|---|---|
| scheduler | crontab, one pinned login node | acron (`acrontab -e`) | crontab |
| minutes (every 2 h) | :15 :20 :25, validate :45 | :00 :05 :10, validate :30 | :00 :05 :10, validate :30 |
| PanDA upload | no | no | no |
| work dir | `$GLOBUSIRI_WORK_DIR` | `$HOME/private/globusiri_work` | `$GLOBUSIRI_WORK_DIR` |

```bash
ferret auth cron show --alert-email you@anl.gov      # what would be written, changes nothing
ferret auth cron install --alert-email you@anl.gov   # runner + cron.env (600) in ~/globusiri_cron, crontab block
ferret auth cron run validate                        # run one task now, as cron would
ferret auth cron status                              # 5 numbered parts, each OK or TO DO with the commands that fix it
ferret auth cron remove                              # remove the block (files stay)
```

On crontab hosts, the schedule goes between two marker lines in the existing crontab. Other entries are kept, and no `MAILTO`/`SHELL` lines are added. On acron hosts, the lines are written to `~/globusiri_cron/acrontab.txt` to paste with `acrontab -e`. `cron.env` is kept on reinstall unless `--force`. Options such as `--kinds iri,https`, `--min-lifetime`, `--[no-]upload-to-panda`, `--validate-args`, `--setup-script` and `--venv` override the profile. Only one host may write the PanDA secret, so every profile ships with `upload_to_panda: false`; choose the writer in `user/config.yaml` (`cron: {hosts: {lxplus: {upload_to_panda: true, validate_args: [--panda]}}}`) or with `--upload-to-panda` on that host. The runner logs to `<WORK_DIR>/logs/cron/<task>.<YYYY-MM>.log` and `<WORK_DIR>/logs/validate.jsonl`.

**Split mode is not covered yet.** GlobusIRI's docs (`docs/cli.md`, "Cron") describe two modes. In single-host mode, which `ferret auth cron` sets up, one host both refreshes the tokens and runs the jobs. In split mode, a separate runtime host (e.g. Harvester) has its own WORK_DIR and no refresh tokens; it pulls fresh access tokens from PanDA every hour, after the token host uploaded them:

```cron
GLOBUSIRI_WORK_DIR=/path/to/runtime_work
20 * * * *   globusiri iri   download_from_panda --all
21 * * * *   globusiri https download_from_panda --all
22 * * * *   globusiri e2e   download_from_panda
```

This needs a token host with `--upload-to-panda` (only one host may upload). Until the runner has a `download` task and a `runtime` profile, add these lines by hand on the runtime host, with `GLOBUSIRI_WORK_DIR` and the venv's `bin` set for cron. Check them with `globusiri validate --panda` there.

## For projects

```python
import json
from ferret import site, submit, monitor, record, discovery, adopt, runinfo
s = site.load("perlmutter", overlays=["my_project/sites"])     # Ferret's profile + your add-ons + GlobusIRI
res = submit.submit("bundles/perlmutter/my-job")                          # any bundle or GlobusIRI job file
final = monitor.watch(res["run_id"])                           # until finished / failed / cancelled
rec, _ = record.from_run(res["run_id"])                        # a job with record parts on
run = json.load(open(runinfo.path(res["run_id"])))             # everything about the run, once it ended
```
- `ferret.schedulers.SCHEDULERS` names each scheduler's job variables for job-script templates.
- `ferret.templating.env(package)` gives a project's own templates the same Jinja settings.
- `ferret.gpaths.check(..., extra=[(label, path)])` adds a project's directories to the path check.

## Exit codes

All of them are in `src/ferret/exitcodes.py`; the job templates get the job codes from there (`{{ job_exit.<name> }}`), so each number is written once and means one thing.

| `ferret` command | Meaning |
|---|---|
| 0 | done |
| 1 | the thing asked about is not good: a run failed, not ready (`vet`), nothing found |
| 2 | a bad argument, unknown site or setting; a question answered "no" |
| 3 | the backend refused or cannot work (e.g. a token that needs a login) |
| 5 | warnings stopped a submit (add `--yes`), or a resubmit was refused |
| 6 | the submit failed (as `globusiri submit`) |
| 7 | refused: a bundle written by an older Ferret, or an old unedited template copy (`ferret config update`) |

A `--dry-run` exits with the same codes: 0 when its checks pass, 1 when it could not check (an `adopt` script that would have to run here), 3 when a token is not valid and cannot be refreshed, 5 when the real submit would stop at warnings.

The job's exit code is the script's own, unless `adopt --payload-exit log` asks Ferret to record it instead (README, "The script's own exit code"); the job codes below are Ferret's own in either case.

| Job (on the facility) | Ferret stopped the job because |
|---|---|
| 87 | `--payload-exit propagate --payload-exit-file FILE`: the script never wrote FILE (job format 41) |
| 88 | `/cvmfs` had not started the script after `cvmfs.mount_timeout_s` (job format 36) |
| 89 | the alien cache (`cvmfs.cache.alien`) is missing or not usable (job format 32) |
| 90 | cache mode `task`: a task's own `/cvmfs` did not mount (job format 32) |
| 91 | no `/cvmfs` on the node (and no cvmfsexec), or a path the preset needs is missing |
| 92 | no apptainer/singularity on the node |
| 93 | cannot prepare the job's folder for cvmfsexec |
| 94 | no setupATLAS script on the node (ALRB containers) |
| 95 | no launcher (`mpiexec`, ...) for several tasks (94 before job format 20) |
| 96 | cannot enter the job's directory inside the container |
| 97 | cannot create `TMPDIR` |
| 98 | a `--setup` / `--setup-script` line failed; your script did not run |
| 99 | the container ended without starting your script (ALRB `setupATLAS -c` returned 0; a bare 95 before job format 22) |

Any other job exit code is your script's own.

| Alien cache upkeep job | `cvmfs alien` exits | Meaning |
|---|---|---|
| 0 | 0 | done |
| 2 | 2 | refused (unsafe folder, not an alien cache, bad setting): nothing changed |
| 3 | 1 | another upkeep job holds the folder's lock |
| 4 | 1 | `check`: the cache is not usable as it is (the report says why) |
| 1 | 1 | something else failed |

## Library use

Two modules are Ferret's promised API for other tools (HPC_benchmark, a dashboard, your own scripts). Their `__all__` is the contract, `tests/test_library_api.py` checks it name by name, and a change to it comes with a version bump. Everything else, and every name starting with `_`, may change. Nothing here is tied to a project or a site: the record readers follow Ferret's own record format, and scheduler and quota readers are picked from tables.

**`ferret.timeutil`**: times and durations. Every parser returns `None` for what it cannot read; times are UTC.

| Names | What |
|---|---|
| `now`, `utc_stamp`, `run_stamp` | the current time; `2026-11-28 12:03:22 UTC`; `20261128-120322` (run ids) |
| `parse_iso`, `iso_epoch`, `epoch_iso` | ISO 8601 ↔ datetime / epoch seconds (no zone = UTC) |
| `pbs_epoch`, `slurm_epoch` | scheduler time strings → epoch seconds |
| `seconds_between` | end − start, `None` if either is missing |
| `parse_duration` | `90s`, `30m`, `2h`, `1d`, `HH:MM:SS` → seconds; a plain number in the unit you pass (`bare=`) |
| `pbs_seconds`, `slurm_seconds`, `slurm_minutes` | scheduler durations (Slurm's `D-HH:MM:SS` forms; minutes rounded up) |
| `span_hms`, `span_rough` | seconds → `1h2m5s`; → `35 s` / `14 m` / `2.1 h` |

**`ferret.parsers`**: readers for a job record (`jobrecord.tgz`, unpacked) and a GlobusIRI run directory. They read records of every job format.

| Names | What |
|---|---|
| `SECTION_MARK`, `sections`, `read_entry`, `entries`, `has_entry` | the record's files: `read_entry(info / "nodes" / host / "lscpu.json")` reads a file, or that section of `nodes/<host>.txt` |
| `load_timeline`, `first_event`, `last_event` | timeline events (`{t, utc, scope, host, event, detail}`) and lookups in them |
| `SCHEDULERS`, `scheduler_block`, `pbs_block`, `slurm_block` | the scheduler's view of the job, in one shape for every scheduler. `SCHEDULERS` maps a scheduler to its record folder and reader: add an entry for a new one |
| `parse_qstat_text`, `parse_qstat_json`, `parse_scontrol` | raw scheduler output → dict |
| `QUOTA_TOOLS`, `parse_quota`, `parse_lfs_quota` | quota reports → `{usr|prj|grp: {files, files_limit, kbytes, ...}}`. `QUOTA_TOOLS` maps a tool to "is this its output?" and a reader: add an entry for GPFS, NFS, ... |
| `parse_usage`, `parse_size_kb`, `storage_block` | run-directory usage and inodes, at the start and the end |
| `USAGE_COLUMNS`, `usage_block` | what each task used (CPU user/system, its largest process's peak memory, blocks read/written) and the job's totals |
| `TASK_CGROUP_COLUMNS`, `task_cgroups_block` | each task's cgroup, and whether it is the job's (the memory limit that applies); job format 22 |
| `STOP_COLUMNS`, `stop_block` | the walltime stop: when, the signal, the reason (PanDA pilot code), the nodes; job format 24 |
| `hardware_block`, `container_block`, `parse_cgroup` | each node's hardware (and its memory cgroup: version, limit and where it is set, peak file, OOM kills), the first node's modules and launcher, how the script was run |
| `globusiri_block` | GlobusIRI's view of the run (`state.json`, `iri_job_report.json`) |

```python
from pathlib import Path
from ferret import parsers, timeutil
info = Path("unpacked/jobinfo")
events = parsers.load_timeline(info)
ran = timeutil.seconds_between(parsers.first_event(events, "script_start", "job"),
                               parsers.first_event(events, "script_end", "job"))
print(parsers.scheduler_block(info).get("queue"), timeutil.span_hms(ran))
```

`ferret.jobrecord`, where these lived before 0.4.0, still answers to its old names (private ones included) with a `DeprecationWarning` naming the new home, until 0.5.

## Tests

```bash
uv run pytest -q                   # with pip, in the activated venv: pytest -q
```
The tests use fake scheduler tools (`tests/fixtures/fake_env/`) and never touch a facility. One file
per area of Ferret; shared stand-ins (test site profiles, fake job runs, a fake cvmfsexec and apptainer)
are in `tests/helpers.py`.

| File | What it checks |
|---|---|
| `test_adopt.py` | Planning a job from a script: presets, setup steps, interpreter, scratch |
| `test_cli.py` | The command set, Ferret's options after SCRIPT |
| `test_configs.py` | `$FERRET_HOME` copies, user config, default site, GlobusIRI's settings |
| `test_build_cvmfsexec.py` | `scripts/build_cvmfsexec.sh` with a stand-in cvmfsexec repository |
| `test_cvmfs_alien.py` | `ferret cvmfs alien`: the upkeep job on a stand-in folder, its safety rules and lock |
| `test_containers.py` | apptainer and cvmfsexec on Crux, setup lines inside the container |
| `test_cron.py` | Token-refresh cron lines |
| `test_discovery.py` | `ferret site discover` |
| `test_examples.py` | Every example in `examples/` renders against the test sites |
| `test_facility.py` | Facility status, `--wait`, tokens |
| `test_jobscript.py` | Exit codes, job format, line stamping |
| `test_library_api.py` | `ferret.timeutil` and `ferret.parsers` |
| `test_outputs.py` | `--output` levels and items |
| `test_paths.py` | GlobusIRI paths |
| `test_record.py` | `--record`, `run.json` |
| `test_resources.py` | Resource names, queue limits, your own batch script |
| `test_runs.py` | Watching, retries, cancel, fetch, resubmit |
| `test_tasks.py` | Several tasks: launcher, folders, walltime stop, CPUs, failures |
| `test_torch.py` | The PyTorch example as a 2 x 2 job, an input per task (skipped without PyTorch) |
