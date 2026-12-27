#!/bin/bash
# The smoke test's payload: says where it ran and what it got. No software, no inputs, a few seconds.
echo "host      : $(hostname)"
echo "date      : $(date -u '+%Y-%m-%d %H:%M:%S UTC')"
echo "user      : $(id -un)"
echo "task      : ${FERRET_TASK:-0} of ${FERRET_N_TASK:-1}"
echo "folder    : $PWD"
echo "cpus      : $(nproc 2>/dev/null || echo '?')"
echo "memory    : $(awk '/^MemTotal:/ { printf "%.1f GB", $2 / 1048576 }' /proc/meminfo 2>/dev/null)"
echo "hello from Ferret" > hello.txt     # one file, so results.tgz has something to bring back
