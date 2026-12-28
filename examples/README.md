# Ferret examples

Working jobs for ALCF Crux and NERSC Perlmutter, each one short script with the reason for every option
beside it. Run them from anywhere; they find their payloads through `env.sh`.

```bash
MODE=show    bash examples/atlas/crux_pytorch.sh    # list the job (ferret adopt show); nothing submitted
MODE=dry-run bash examples/atlas/crux_pytorch.sh    # check everything, print what would be submitted; nothing written
MODE=render  bash examples/atlas/crux_pytorch.sh    # write the GlobusIRI bundle; nothing submitted
             bash examples/atlas/crux_pytorch.sh    # submit
ferret status <run id> --watch                 # follow it (the submit prints the run id)
ferret record <run id>                         # what it used: time, CPU, memory, nodes, storage
```

Each submitted run comes back in GlobusIRI's run folder and in `$FERRET_RESULTS_DIR/<run id>/`: the job's
stdout/stderr, `results.tgz` (unpacked: what the job wrote), `jobrecord.tgz` with `--record`, and `run.json`
(everything about the run in one file). While a job runs, each task's output is in `task_<N>/script.log`
in the job's run directory on the facility (`tail -f` it).

## The payloads

| Variable (in `env.sh`) | What | Default |
|---|---|---|
| `PYTORCH_TRAINING` | [pytorch/train_fake_fashion_mnist.py](pytorch/train_fake_fashion_mnist.py): a small CNN on fake FashionMNIST-like data, CPU only, no download | shipped here |
| `ATHENA_TEST` | the RUN3 FullG4MT ttbar ART test of an Athena nightly | none: set it to the test's path on `/cvmfs/atlas-nightlies.cern.ch` (`env.sh` shows the pattern) |
| `FASTCHAIN_TEST` | the FastChain ACTS/Fatras ttbar test | none: set it to your copy (the example stops and says so) |
| `GLOBUSIRI_JOBS` | GlobusIRI's example job files | `$GLOBUSIRI_WORK_DIR/jobs` |

A script is read where you submit and sent with the job; change a path for one run with
`ATHENA_TEST=/my/copy.sh bash examples/atlas/crux_athena_art_test.sh`.

The PyTorch payload runs anywhere PyTorch is: an ATLAS release's (LCG), or a site's own module. It
prints `Configuration: Threads=...`, one `Summary: Epoch 1 completed in ... seconds` line with loss and
accuracy, and an `Inference Check`, then writes `model.pt` and `metrics.json`. With several tasks each
takes its seed from `$FERRET_TASK` and writes into its own folder. `--epochs`, `--train-samples`,
`--batch-size` and `--noise` change the work; `--help` lists them.

To give each task an input of its own, write the inputs first with `--write-data` and name them with
`{task}`, which each task replaces with its `$FERRET_TASK`:

```bash
for t in 0 1 2 3; do FERRET_TASK=$t python3 train_fake_fashion_mnist.py --write-data data_{task}.pt --train-samples $((1000 * (t + 1))); done
# then, in the example, the payload's arguments:  --data 'data_{task}.pt'   (task 2 reads data_2.pt)
```

Put the inputs next to the script (they are uploaded with it); each task finds them in its
`task_<N>/work/`. `metrics.json` names the input, the node and the task. `tests/test_torch.py` runs
this as a 2 x 2 job wherever PyTorch is (on Perlmutter: `module load pytorch && pytest tests/test_torch.py`).

## Start here: test jobs for a new setup (`smoke/`, `spot/`)

Run these first, each with `MODE=dry-run` before the real submit. `SITE` picks the site profile
(default `$FERRET_SITE`, else crux); your project comes from GlobusIRI's `sites.yaml`.

| Example | What it checks |
|---|---|
| [run_hello.sh](smoke/run_hello.sh) | the smallest real job ([hello_job.sh](smoke/hello_job.sh): host, CPUs, memory, one file back): login, project, queue, run area and results, with no container or `/cvmfs` |
| [run_fullsim.sh](spot/run_fullsim.sh) | the Athena test job: SPOT's [FullSim_ttbar_mt_SPOT.sh](spot/FullSim_ttbar_mt_SPOT.sh) (Sim_tf, EVNT to HITS) with [spot_numa.sh](spot/spot_numa.sh), both unchanged; set `ATHENA_RELEASE`. On ALCF sites, add [sitecustomize.py](spot/sitecustomize.py) by hand: see [spot/README.md](spot/README.md). Sim_tf's exit code is recorded, not the job's (`--payload-exit log --payload-exit-file __exitcode`) |

```bash
MODE=dry-run SITE=perlmutter bash examples/smoke/run_hello.sh
             SITE=perlmutter bash examples/smoke/run_hello.sh
MODE=dry-run SITE=perlmutter ATHENA_RELEASE=25.0.40 bash examples/spot/run_fullsim.sh
             SITE=perlmutter ATHENA_RELEASE=25.0.40 bash examples/spot/run_fullsim.sh
ferret status <run id> --watch     # ends with a `payload:` line: Sim_tf's exit code
```

## ATLAS software (`atlas/`)

The Crux examples need your project's ATLAS el9 image and cvmfsexec in `user/config.yaml` (README, "Your
project's own paths"); `ferret --site crux vet` says what is missing.

| Example | Site | What it shows |
|---|---|---|
| [crux_pytorch.sh](atlas/crux_pytorch.sh) | Crux | PyTorch from an ATLAS nightly in the el9 image, `/cvmfs` mounted by cvmfsexec; full record and CVMFS logs; 1 h |
| [crux_athena_art_test.sh](atlas/crux_athena_art_test.sh) | Crux | an Athena ART test from the nightly; its transform logs and HITS file in `results.tgz`; full mode, with the Frontier client's debug log (`FRONTIER_LOG_LEVEL=debug`, in `task_0/work/frontier.log`); the test's exit code is recorded, not the job's (`--payload-exit log`) |
| [perlmutter_fastchain.sh](atlas/perlmutter_fastchain.sh) | Perlmutter | the FastChain test in the ATLAS el9 container (ALRB); two `--setup` lines in order |
| [perlmutter_pytorch_alrb.sh](atlas/perlmutter_pytorch_alrb.sh) | Perlmutter | PyTorch from an ATLAS nightly in the ATLAS el9 container (ALRB) |
| [nested_alrb.sh](atlas/nested_alrb.sh) | both | any job script in ALRB's el9 container started from inside Ferret's (`setupATLAS -c el9 -r`), plain or pilot style (`-e -C`), as a PanDA pilot or a transform's container step does; your variables are written into the inner script; the script's own exit code comes back. Example and results: [Nested containers](#nested-containers-nested_alrbsh) |

What to look for:

- **Crux**: one line per CVMFS repository, `[ferret batch] cvmfs atlas.cern.ch: <server> via <proxy>`, with
  no `WARNING: no proxy (DIRECT)`. With `--output level=full` the CVMFS client logs come back in
  `cvmfsexec_logs/node0-first/`.
- **`--setup`**: the lines run inside the container, in order, before the script. `asetup` exists only
  after `setupATLAS`, so both are needed (`'setupATLAS;asetup ...'`, or two `--setup` options). If a setup
  line fails, the job ends with exit 98 and the script does not run.
- **Walltime**: the debug queues give 30 min unless `--set resources.walltime=...` says otherwise.
  Ferret stops the tasks a few minutes before the end (SIGTERM, then SIGKILL) so the record and
  `results.tgz` are still written and come back; `ferret record` then says `stopped before the walltime`.

## Nested containers (`nested_alrb.sh`)

Ferret runs the wrapper in its own container; the wrapper starts ALRB's container inside it and runs
your script there. Options before `--` are the wrapper's, then the script and its arguments:

| Option | What |
|---|---|
| `--image IMAGE` | ALRB's container (default `el9`) |
| `--alrb-opt OPT` | one more `setupATLAS` option; `--alrb-opt -e --alrb-opt -C` is pilot style (apptainer `--containall`) |
| `--mount DIR` | one more folder (`setupATLAS -m`); Ferret's own binds come in anyway |
| `--setup CMD` | a command run inside before the script, in order (`asetup Athena,25.0.82`); a failing one ends with 98 |
| `--env NAME` | carry a variable in: ALRB starts the container with a clean environment (`apptainer -e`), so values are written into the inner script. `FERRET_RUN_DIR` and `FERRET_TASK` always are |
| `--dry-run` | print the inner script and the `setupATLAS` call; start nothing |

The script is a path, or a name in `$FERRET_RUN_DIR` (where `--upload` puts files). The wrapper ends with
the script's own exit code, read back from a file (2: bad option, 3: no ALRB or no script, 4: the
container never ran the script).

SPOT's FullSim job, pilot style. `--upload` sends one folder, so put the wrapper next to SPOT's files:

```bash
mkdir -p ../spot_nested && cp examples/spot/{FullSim_ttbar_mt_SPOT.sh,spot_numa.sh,sitecustomize.py} \
    examples/atlas/nested_alrb.sh ../spot_nested/
ferret --site crux adopt submit --dry-run --no-retry --upload ../spot_nested \
  --set resources.n_node=1 --set resources.n_task_per_node=1 --set resources.walltime=30m \
  --payload-exit log --payload-exit-file __exitcode \
  --results-exclude '*.pool.root' --results-exclude '*.db' \
  ../spot_nested/nested_alrb.sh -- \
    --alrb-opt -e --alrb-opt -C \
    --setup 'asetup Athena,25.0.82' \
    --setup 'export PYTHONPATH=$FERRET_RUN_DIR${PYTHONPATH:+:$PYTHONPATH}' \
    -- FullSim_ttbar_mt_SPOT.sh 8 8
```

Drop `--dry-run` to submit. The `PYTHONPATH` line turns on the AMI proxy shim ([spot/README.md](spot/README.md)),
which ALCF needs; leave it out on Perlmutter (`--site perlmutter`). Leave out the two `--alrb-opt` for the
plain case. The run ends with `payload: exit 0 (task 0) (log)` (Sim_tf's code from `__exitcode`), and the
log has `[nested_alrb] inside: AlmaLinux 9.9 ... in /srv`.

Tested 2026-12-28 with Athena 25.0.82 on Crux, pilot style (the harvester `atlas-grid-almalinux9.sif`
image, `/cvmfs` from cvmfsexec), and on Perlmutter (ALRB's DefaultContainer): both Sim_tf runs succeeded.
The inner apptainer (1.5.5 from `/cvmfs`, unprivileged) sees `/cvmfs`, the run folder, `/srv` (the
task's work folder), `https_proxy` and `FRONTIER_SERVER`. On Perlmutter it prints "destination is
already in the mount point list" warnings: harmless (the outer `APPTAINER_BIND` and ALRB's `-B` list
the same folders).

## No container (`plain/`)

| Example | Site | What it shows |
|---|---|---|
| [perlmutter_pytorch_2x2.sh](plain/perlmutter_pytorch_2x2.sh) | Perlmutter | NERSC's PyTorch module (`module load pytorch`), no ATLAS, no container; 2 nodes x 2 tasks x 16 CPUs |

What to look for: `task_0/` .. `task_3/` in `results.tgz`, each with `script.log` and `work/metrics.json`
(a different seed in each); `Configuration: Threads=16` in every log (each task is pinned to its own
16 CPUs). The job ends with the code of the first task that failed, if one did, and the record is
packed either way.

## GlobusIRI job files (`globusiri/`)

| Example | Site | What it shows |
|---|---|---|
| [crux_hello.sh](globusiri/crux_hello.sh) | Crux | GlobusIRI's `crux_hello_job.yaml` submitted as it is, with Ferret's job record around its command |
| [perlmutter_hello.sh](globusiri/perlmutter_hello.sh) | Perlmutter | the same with `perlmutter_hello_job.yaml` |

A job file names its own site, project and queue, so use the one that matches `--site`. `MODE=show` and
`MODE=render` are a dry run here (`ferret submit --dry-run`).
