# SPOT's Athena test job

SPOT's FullSim ttbar MT job (Sim_tf, EVNT to HITS), adopted unchanged: [FullSim_ttbar_mt_SPOT.sh](FullSim_ttbar_mt_SPOT.sh) and [spot_numa.sh](spot_numa.sh) are SPOT's own scripts. [run_fullsim.sh](run_fullsim.sh) submits it. Pick a fixed release (never `latest`), as the bare number:

```bash
MODE=dry-run SITE=perlmutter ATHENA_RELEASE=25.0.40 bash examples/spot/run_fullsim.sh   # check, submit nothing
             SITE=perlmutter ATHENA_RELEASE=25.0.40 bash examples/spot/run_fullsim.sh   # submit; prints the run id
ferret status <run id> --watch                                                         # ends with: payload: exit 0 (task 0) (log)
```

`ATHENA_RELEASE=25.0.82`, not `Athena,25.0.82`: the script adds `Athena,` itself. `run_fullsim.sh` passes `--payload-exit log --payload-exit-file __exitcode`, so the job ends OK even when Sim_tf fails, and Sim_tf's code (from `__exitcode`) is on the `payload:` line of `ferret status` and in `run.json`. The logs and `jobReport.json` come back under `files/task_0/work/`; the HITS file stays on the facility.

## On ALCF sites (Crux): the AMI proxy shim

The job's `--AMIConfig 's4369'` makes Sim_tf ask AMI at CERN for the tag's options. ALCF's compute nodes reach the internet only through ALCF's proxy, and pyAMI does not use the proxy variables, so Sim_tf stops with "Network is unreachable" and error 72.

[sitecustomize.py](sitecustomize.py), here next to the job script, sends those connections through `$https_proxy` (which Ferret sets on ALCF sites). It is not on by default: add it by hand to the jobs that need it, by putting the job's folder on `PYTHONPATH` after the release's setup. `run_fullsim.sh` has no way to add that line, so on Crux submit with `ferret` directly:

```bash
ferret --site crux adopt submit --no-retry --upload examples/spot \
    --setup "setupATLAS -q; asetup Athena,25.0.82" \
    --setup 'export PYTHONPATH=$FERRET_RUN_DIR${PYTHONPATH:+:$PYTHONPATH}' \
    --set resources.n_node=1 --set resources.n_task_per_node=1 --set resources.walltime=30m \
    --payload-exit log --payload-exit-file __exitcode \
    --results-exclude '*.pool.root' --results-exclude '*.db' \
    examples/spot/FullSim_ttbar_mt_SPOT.sh -- 8 8
ferret status <run id> --watch                                                         # ends with: payload: exit 0 (task 0) (log)
```

Add `--dry-run` after `submit` to check it first. `--upload examples/spot` sends this folder's files with the job, the shim included, and `$FERRET_RUN_DIR` is where they land. The second `--setup` must come after `asetup`, which sets `PYTHONPATH` itself. The shim runs the release's own `sitecustomize.py` (if there is one) before its own patch, since Python loads only the first file of that name. The single quotes keep `$FERRET_RUN_DIR` for the job to fill in.

To check only the AMI lookup, without the simulation: run `timeout 120 GetTfCommand.py --AMI s4369` as the job script, with the same `--upload` and `--setup` lines. It prints the tag's Sim_tf options.

Tested on Crux on 2026-12-27 with Athena 25.0.82: without the shim the job ended with error 72; with it, `__exitcode` was 0 and `jobReport.json` came back.
