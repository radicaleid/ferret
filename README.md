# Ferret

Ferret gets jobs onto HPC sites (ALCF Crux, NERSC Perlmutter) through [GlobusIRI](https://github.com/wguanicedew/GlobusIRI) and keeps track of them. It knows the sites (hardware, queues, schedulers, containers, `/cvmfs`, facility status), submits the jobs your own scripts already submit, unchanged, follows them to the end, and records what happened. It does not plan or analyse workloads; projects such as [HPC_benchmark](https://github.com/radicaleid/HPC_benchmark) build that on top.

This page gets you from a fresh clone to a test job. Every command and setting is in the [reference](docs/reference.md).

## Architecture

```mermaid
flowchart LR
    you["your script<br/>(sbatch/qsub, #SBATCH, or plain)"] --> adopt["ferret adopt<br/>(adopt/)"]
    adopt --> bundle["bundle<br/>globusiri_job.yaml + site batch script"]
    bundle --> submit["ferret submit / status / cancel<br/>(submit.py, monitor.py)"]
    submit --> contract["Backend contract<br/>(backends/base.py)"]
    contract --> iri["GlobusIRI backend<br/>(backends/globusiri.py)<br/>IRI job submit, monitor, cancel"]
    contract -.-> gc["Globus Compute backend<br/>(backends/globuscompute.py)<br/>planned"]
    iri --> common["shared Globus pieces<br/>(backends/globus_common.py)<br/>client, tokens, staging"]
    gc -.-> common
    common --> globusiri["GlobusIRI library<br/>sites.yaml, tokens, IRI API, Globus HTTPS/Transfer"]
    globusiri --> facility["facility<br/>(Crux PBS, Perlmutter Slurm)"]
```

| Layer | Where | What it does |
|---|---|---|
| Site profiles | `src/ferret/configs/sites/`, your `user/config.yaml`, GlobusIRI's `sites.yaml` | facility facts (queues, nodes, containers); your project and run areas come from GlobusIRI's `sites.yaml` |
| Adopt | `src/ferret/adopt/` | reads or captures your script's submissions and turns each into a GlobusIRI job (a bundle) |
| Submit and follow | `submit.py`, `monitor.py`, `results.py`, `runinfo.py` | submits bundles, follows runs, unpacks results, writes `run.json`; backend-independent |
| Backend contract | `backends/base.py` | `submit`, `monitor`, `cancel`, `fetch`, `watch`, and the "view" each run is reported as |
| GlobusIRI backend | `backends/globusiri.py` | the IRI job calls: submit, monitor passes, daemon, cancel |
| Shared Globus pieces | `backends/globus_common.py` | GlobusIRI client, token renewal, staging files in and out; used by GlobusIRI's backend and by a Globus Compute layer |
| Globus Compute backend | `backends/globuscompute.py` | placeholder with the extension points ([below](#extending-a-globus-compute-layer-on-globusiri)) |

## Install

Python 3.10 or newer. With [uv](https://docs.astral.sh/uv/):

```bash
git clone https://github.com/radicaleid/ferret.git && cd ferret
uv sync --extra iri          # .venv with Ferret, GlobusIRI and pytest
                             # (add --extra mysql for GlobusIRI's run index on MySQL: reference, "Install")
source setup.sh              # FERRET_HOME, results and bundle folders, .venv/bin on PATH
ferret --version
```

With pip, and from another project: [reference, "Install"](docs/reference.md#install).

## Quick start: Crux

From your clone (its folder may have another name, e.g. `ferret-cleanup`), with GlobusIRI's work area in a folder next to it:

```bash
cd ferret                                                    # your clone
export GLOBUSIRI_WORK_DIR="$(cd .. && pwd)/globusiri_work"   # an absolute path (see below)
uv sync --extra iri                                          # first time, and after pulling changes
. ./setup.sh
globusiri init                                               # first time: writes $GLOBUSIRI_WORK_DIR/config/sites.yaml
globusiri iri login ALCF_CRUX
globusiri https login ALCF_CRUX
globusiri validate                                           # asks the facility: logins, endpoints, paths
ferret --site crux auth status --offline                     # Ferret's view of the tokens (expiry only)
```

- **`GLOBUSIRI_WORK_DIR` must be an absolute path.** A relative one such as `../globusiri_work` points somewhere else as soon as a command runs from another folder, and the link `setup.sh` makes to `sites.yaml` (in `$FERRET_HOME/user/`) would point nowhere.
- **In a new shell,** only the `export` and `. ./setup.sh` are needed. The logins last until the facility's login expires (30 days for IRI and HTTPS); `globusiri validate` says when one is needed again.
- **Before the first job:** put your project and run area into `sites.yaml`, and Crux's image settings into `$FERRET_HOME/user/config.yaml` (steps 1 and 3 below). Then run `ferret --site crux vet --dry-run`.
- **Perlmutter:** the same steps with `NERSC_Perlmutter` and `--site perlmutter`.

## Set up your accounts and logins

Nothing personal is in this repository. Your project, run areas and logins live in your own files:

1. **GlobusIRI's site settings.** `globusiri init` writes `<GLOBUSIRI_WORK_DIR>/config/sites.yaml` (default `~/.local/share/globusiri`). Put your own values there, for each site you use:

   ```yaml
   sites:
     ALCF_CRUX:
       job_defaults: {project: <your ALCF project>}
       remote: {work_dir: /lus/eagle/projects/<your project>/<you>/ferret_runs}
     NERSC_Perlmutter:
       job_defaults: {project: <your NERSC project>, constraint: cpu}
       remote: {work_dir: <your $SCRATCH>/ferret_runs}
   ```

   Ferret, `hpcb` and `globusiri` all read this one file. A job with no project is refused with a message naming the key.

2. **Logins**, once per site; GlobusIRI keeps the tokens in its work area (mode 0700) and Ferret renews them without asking:

   ```bash
   globusiri iri login NERSC_Perlmutter && globusiri https login NERSC_Perlmutter
   globusiri iri login ALCF_CRUX && globusiri https login ALCF_CRUX
   ```

3. **Crux only:** your project's ATLAS el9 image and cvmfsexec, in `$FERRET_HOME/user/config.yaml` ([reference, "Sites"](docs/reference.md#sites)).

4. **Optional environment:** copy [.env.example](.env.example) to `.env` (ignored by git), uncomment what you need, and load it with `set -a; . ./.env; set +a`. It lists every variable Ferret reads (`FERRET_SITE`, `GLOBUSIRI_WORK_DIR`, ...). Never put tokens or passwords in it.

5. **Check:** `ferret --site perlmutter vet --dry-run`, then `ferret --site perlmutter vet` (which also creates GlobusIRI's missing folders).

## Run the test jobs

Each step first with `MODE=dry-run`: Ferret checks your settings, renders the job, has GlobusIRI check it offline, and prints the project, queue, resources, run area, uploads, downloads and the job's command. Nothing is written or submitted. Then submit it for real.

**1. Smoke test** ([examples/smoke/](examples/smoke/run_hello.sh)): the smallest real job; no container, no `/cvmfs`, ten minutes at most.

```bash
MODE=dry-run SITE=perlmutter bash examples/smoke/run_hello.sh     # exit 0 = ready
             SITE=perlmutter bash examples/smoke/run_hello.sh     # submits; prints the run id
ferret status <run id> --watch                                    # until it ends; results in $FERRET_RESULTS_DIR/<run id>/
```

**2. Athena test job** ([examples/spot/](examples/spot/run_fullsim.sh)): SPOT's FullSim ttbar MT job (Sim_tf, EVNT to HITS), with SPOT's own scripts unchanged. Pick a fixed release (never `latest`):

```bash
MODE=dry-run SITE=perlmutter ATHENA_RELEASE=25.0.40 bash examples/spot/run_fullsim.sh
             SITE=perlmutter ATHENA_RELEASE=25.0.40 bash examples/spot/run_fullsim.sh
ferret status <run id> --watch          # ends with "payload: exit 0 (task 0) (log)": Sim_tf's exit code
ferret record <run id>                  # time, CPU, memory, nodes, storage
```

Sim_tf's exit code is recorded, not the job's (`--payload-exit log --payload-exit-file __exitcode`): a failing Sim_tf is a result to look at, and the run still brings back its logs. `NTHREADS`, `NEVENTS`, `WALLTIME`, `QUEUE` and `SPOT_NUMA_DISABLE=1` change the job. On ALCF sites, Sim_tf's AMI lookup needs the proxy shim in [examples/spot/README.md](examples/spot/README.md). [examples/README.md](examples/README.md) lists the other examples.

What each exit code means: [reference, "Exit codes"](docs/reference.md#exit-codes). A dry run that ends with 3 says which login is missing.

## Dry runs

Every command that writes, deletes or submits takes `--dry-run`: `submit`, `adopt submit/render/batch`, `site discover`, `site paths`, `vet`, `init`, `config update`, `status`, `cancel`, `fetch`, `retry`, `resubmit`, `results`, `runs --reindex`, `record`, `auth refresh`, `auth cron install/remove/run`, `cvmfs alien setup/check/clean`; also `FERRET_SETUP_DRY_RUN=1 source setup.sh`, `scripts/build_cvmfsexec.sh --dry-run` and the cron runner (`globusiri_cron.sh --dry-run TASK`).

A dry run:
- does the read-only checks: settings, site profile, bundle format, token expiry, which folders exist (`status --dry-run`: the saved run state, the facility's status, tokens, the remote work folder, and the quota last measured by `site discover`);
- prints a `DRY RUN:` report of what it would write, create, submit or change, with `NOT READY:` lines for checks that failed;
- writes, changes and submits nothing, and never runs your script here (an `adopt` script that calls `sbatch` itself is refused with a note, exit 1);
- exits 0 when the checks pass, 1 when it could not check, 3 when a login is needed (an expired token with a refresh token is fine: the real submit renews it), 5 when the real submit would stop at warnings.

Files a dry run must render to check them go to a temporary folder that is removed afterwards, also when a check fails. `--keep-temp` keeps it, under `$FERRET_HOME/tmp/dry-run/<time>/`, for debugging.

## The script's own exit code

By default the script's exit code is the job's. For test jobs whose failure is a result, not a broken run (ART tests, SPOT jobs), `ferret adopt` takes:

- `--payload-exit log`: the script's code is recorded; the job then fails only on Ferret's own steps (setup 98, container, `/cvmfs`: exit codes 87-99), told apart by when they happen, not by number. A task Ferret stopped before the walltime still ends with the script's code;
- `--payload-exit-file FILE`: read the code from FILE (relative to the task's folder), for scripts that write it there and exit 0 themselves. FILE is removed before the script starts, so an earlier attempt's file is never read, and a FILE saying 0 does not hide the script's own failure. If FILE is missing (the script crashed or was killed first), the script's own non-zero code is recorded, else `missing`. With `propagate`, a missing FILE ends the task with 87, and a code outside 0-255 with 1.

Both can also be set per site (`payload: {exit: log, exit_file: __exitcode}` in the site profile). The codes, keyed by task id, are in the task's log, in `task_<N>/work/ferret_payload_exit.<N>`, in `run.json` (`payload`, and `job_record.payload` with a job record), and on a `payload:` line of `ferret status` and `ferret record`. Plain scripts only (those Ferret wraps in its batch script).

## What Ferret writes, and where

Everything goes to folders you choose; nothing is written under system directories.

| What | Where (setting) |
|---|---|
| copied settings and templates, your `user/config.yaml`, discovered site overrides | `$FERRET_HOME` (default `<clone>/ferret_local`) |
| bundles from `adopt` and discovery | `$FERRET_BUNDLE_DIR` (default `./bundles`) |
| results, `run.json`, job logs | `$FERRET_RESULTS_DIR/<run id>/` (default `./results`); `files/` is replaced when a newer `results.tgz` arrives |
| GlobusIRI's run state, tokens, logs | `$GLOBUSIRI_WORK_DIR` (GlobusIRI's own; `vet` and `site paths` create its folders) |
| run areas on the facility | GlobusIRI's `remote.work_dir`; `vet` / `site paths` create them unless `--no-create` or `FERRET_CREATE_PATHS=0` |

The writes outside those folders, all on request or documented:
- `ferret auth cron install` adds a block to your crontab (between marker lines; nothing else is touched) and writes `~/globusiri_cron/` (or `--dir`); the cron runner's lock files are in `$TMPDIR` or `/tmp` (`LOCK_DIR` in `cron.env` changes it).
- `ferret init --migrate-old-state` copies site overrides left in `~/.ferret` by Ferret before 0.4.0 (never automatic; the originals stay).
- `ferret adopt show/render/submit` on a script that calls `sbatch`/`qsub` itself runs that script on your machine, with stand-ins for `sbatch`/`qsub`, to see its jobs; it says so first (plain scripts and batch scripts are never run here).
- On the compute nodes, jobs use per-user folders under `/tmp` (for example `/tmp/ferret-$USER` on Crux, `/tmp/$USER` on Perlmutter, `/tmp/ferret_cvmfsexec-$USER`) when the scheduler gives no job folder; site profiles change them (`software.tmpdir`, `cvmfs.cache.lustre_root`).

## Extending: a Globus Compute layer on GlobusIRI

A Globus Compute backend reuses GlobusIRI for what it already does (the site's project and run areas from `sites.yaml`, tokens, moving files) and replaces only how the job is started and followed. Everything above the backend contract (adopt, bundles, status tables, results, `run.json`, `--dry-run`) works unchanged as long as the backend returns the same run views.

1. Implement `GlobusComputeBackend` in [src/ferret/backends/globuscompute.py](src/ferret/backends/globuscompute.py). Each method's docstring is an `Extension point:` with what goes there:
   - `submit`: `globus_common.client()`, `job_site_kinds()`, `ensure_tokens()`; `stage_in()` the inputs; run the job's command as a `globus_compute_sdk` `ShellFunction` on the facility's endpoint (its endpoint config holds the scheduler resources); keep the task id in a small local state file per run. With `dry_run=True`, check without contacting anything and return the shape `cli/dryrun.add_submission` reads.
   - `monitor`: task status for several runs in one call; when a task ends, `stage_out()` `results.tgz`, `jobrecord.tgz` and the logs and list them in the view's `files`.
   - `watch`, `cancel`, `list_runs`, `run_state`: notes in the file.
2. Import only from `backends/base.py` and `backends/globus_common.py`, never from `backends/globusiri.py` (a test checks there is no import cycle, and that the IRI job code is not loaded).
3. Add each capability to `capabilities` as it lands (`base.SUBMIT`, `base.MONITOR`, `base.DRY_RUN`, ...); callers ask with `has()` and say clearly what a backend cannot do.
4. Choose it with `ferret --backend globuscompute`, `FERRET_BACKEND`, or `backend: globuscompute` in a site profile. A backend from another package can register itself through the `ferret.backends` entry point instead.

## Tests and more

```bash
uv run pytest -q          # or: pytest -q in the venv
```

- [docs/reference.md](docs/reference.md): every command, setting, file and exit code; library use from other tools.
- [examples/README.md](examples/README.md): working jobs for Crux and Perlmutter.
- [CHANGELOG.md](CHANGELOG.md): what changed in each version.
