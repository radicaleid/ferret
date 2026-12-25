#!/bin/bash
# The Athena test job: SPOT's FullSim ttbar MT job (Sim_tf, EVNT -> HITS), adopted unchanged.
# FullSim_ttbar_mt_SPOT.sh and spot_numa.sh are SPOT's own scripts, as SPOT runs them.
#
#   MODE=dry-run SITE=perlmutter ATHENA_RELEASE=25.0.40 examples/spot/run_fullsim.sh   # check, submit nothing
#                SITE=perlmutter ATHENA_RELEASE=25.0.40 examples/spot/run_fullsim.sh   # submit
#
# Settings (environment): ATHENA_RELEASE (required; a fixed release, never `latest`), SITE (default
# $FERRET_SITE, else crux), NTHREADS and NEVENTS (8 and 8), WALLTIME (30m: fits a debug queue), QUEUE (the site's default),
# SPOT_NUMA_DISABLE=1 to run unpinned.
#
# Why each option:
#   --upload THIS FOLDER   sends spot_numa.sh with the job: the SPOT script sources it from its own folder
#   --setup                ATLAS's setup and the release, inside the container, before the script
#   --payload-exit log     Sim_tf's failure is a result to look at, not a failed Ferret job: its exit
#   --payload-exit-file    code (the script writes it to __exitcode and itself exits 0) is recorded in
#                          the job log, run.json and `ferret status`
#   one task, one node     spot_numa.sh decides the placement (numactl/taskset on NUMA node 0), so
#                          Ferret pins nothing; a whole node, so node 0's CPUs are all the job's (on a
#                          shared queue numactl could be refused them)
#   --results-exclude      the HITS file and databases stay on the facility; the logs, __exitcode,
#                          perfmon JSON and jobReport.json come back in results.tgz
. "$(dirname "$0")/../env.sh"
here="$(cd "$(dirname "$0")" && pwd)"
: "${ATHENA_RELEASE:?set ATHENA_RELEASE to the Athena release to set up, e.g. 25.0.40 (never latest)}"
[ -f "$here/spot_numa.sh" ] || echo "WARNING: $here/spot_numa.sh is missing; FullSim_ttbar_mt_SPOT.sh sources it, so the job would fail there" >&2
site="${SITE:-${FERRET_SITE:-crux}}"
extra=()
[ -n "${QUEUE:-}" ] && extra+=(--set "resources.queue=$QUEUE")
[ "${SPOT_NUMA_DISABLE:-0}" = 1 ] && extra+=(--setup "export SPOT_NUMA_DISABLE=1")
ferret_adopt "$site" \
    --upload "$here" \
    --setup "setupATLAS -q; asetup Athena,$ATHENA_RELEASE" \
    --payload-exit log --payload-exit-file __exitcode \
    --set resources.n_node=1 --set resources.n_task_per_node=1 \
    --set resources.walltime="${WALLTIME:-30m}" \
    --results-exclude '*.pool.root' --results-exclude '*.db' \
    "${extra[@]}" \
    "$here/FullSim_ttbar_mt_SPOT.sh" -- "${NTHREADS:-8}" "${NEVENTS:-8}"
