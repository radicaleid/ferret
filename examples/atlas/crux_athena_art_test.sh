#!/bin/bash
# Crux: the RUN3 FullG4MT ttbar ART test of an Athena nightly, in the el9 image with cvmfsexec.
# The test script is read from /cvmfs where you submit (or set ATHENA_TEST to a copy).
# What to look for: the transform's log in task_0/script.log; log.EVNTtoHITS and the HITS file
# under task_0/work/ in results.tgz; `ferret record RUN` for the time, CPU and memory it took.
. "$(dirname "$0")/../env.sh"
ferret_adopt crux \
    --record --no-retry --output level=full \
    --set resources.queue=debug \
    --setup 'setupATLAS;asetup Athena,main,latest' \
    "$ATHENA_TEST"
