#!/bin/bash
# Crux: the RUN3 FullG4MT ttbar ART test of an Athena nightly, in the el9 image with cvmfsexec.
# The test script is read from /cvmfs where you submit (or set ATHENA_TEST to a copy).
# What to look for: the transform's log in task_0/script.log; log.EVNTtoHITS and the HITS file
# under task_0/work/ in results.tgz; `ferret record RUN` for the time, CPU and memory it took.
# Full mode also turns on the Frontier client's debug log: task_0/work/frontier.log in results.tgz
# shows each conditions/geometry request, the server and proxy it went to, and any failure and retry.
# --payload-exit log: a failing ART test does not fail the Ferret job; its exit code is in the job log,
# run.json (job_record.payload.exit_codes) and `ferret status` / `ferret record`.
. "$(dirname "$0")/../env.sh"
: "${ATHENA_TEST:?set ATHENA_TEST to the ART test script (see examples/env.sh for where nightlies keep it)}"
ferret_adopt crux \
    --record --no-retry --output level=full --payload-exit log \
    --set resources.queue=debug \
    --setup 'setupATLAS;asetup Athena,main,latest' \
    --setup 'export FRONTIER_LOG_LEVEL=debug FRONTIER_LOG_FILE=frontier.log' \
    "$ATHENA_TEST"
