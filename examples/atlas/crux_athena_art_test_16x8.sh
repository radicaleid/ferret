#!/bin/bash
# Crux: the same ART test as crux_athena_art_test.sh, 16 copies side by side on one node, 8 CPUs each,
# full record and CVMFS logs (--output level=full). A layout for comparing a full node with one copy.
# Change the layout for one run:   N_TASK=8 N_CPU=16 bash examples/atlas/crux_athena_art_test_16x8.sh
# What to look for:
#   - each copy runs in its own task_<N>/work/ (its transform log in task_<N>/script.log);
#   - every copy ends with exit 127 at the ART comparison step (no reference file), after the
#     simulation has finished: check `step ... rc=0` / log.EVNTtoHITS rather than the job's exit code;
#   - the `[ferret batch] cvmfs <repo> at end:` lines (downloads, hit rate, io_errors) and
#     `cvmfs cache at end:` show what the 16 copies read through one node's CVMFS cache;
#   - `ferret record RUN` for the time, CPU and memory per task.
# asetup ... latest takes the newest nightly, not necessarily the one ATHENA_TEST's path names.
. "$(dirname "$0")/../env.sh"
N_TASK="${N_TASK:-16}"      # copies of the test on the node
N_CPU="${N_CPU:-8}"         # CPUs per copy (Ferret pins each task to its own CPUs)
ferret_adopt crux \
    --record --no-retry --output level=full \
    --set resources.n_node=1 \
    --set "resources.n_task_per_node=$N_TASK" \
    --set "resources.n_cpu_per_task=$N_CPU" \
    --set resources.queue=debug \
    --setup 'setupATLAS;asetup Athena,main,latest' \
    "$ATHENA_TEST"
