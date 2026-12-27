#!/bin/bash
# Smoke test: the smallest real job, to check your setup end to end (GlobusIRI login, project, queue,
# run area, results coming back) before anything bigger. No container, no /cvmfs, ten minutes at most.
#
#   MODE=dry-run SITE=perlmutter examples/smoke/run_hello.sh    # check everything, submit nothing
#                SITE=perlmutter examples/smoke/run_hello.sh    # submit; then: ferret status <run id> --watch
#
# SITE: your site profile (crux, perlmutter; default $FERRET_SITE, else crux). QUEUE: a queue to use
# (default: the site's default queue, e.g. debug). Your project comes from GlobusIRI's sites.yaml.
. "$(dirname "$0")/../env.sh"
site="${SITE:-${FERRET_SITE:-crux}}"
extra=()
[ -n "${QUEUE:-}" ] && extra+=(--set "resources.queue=$QUEUE")
ferret_adopt "$site" \
    --preset none --container none \
    --no-retry \
    --set resources.walltime="${WALLTIME:-10m}" "${extra[@]}" \
    "$(dirname "$0")/hello_job.sh"
