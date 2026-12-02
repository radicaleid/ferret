#!/bin/bash
# Crux: GlobusIRI's hello job file, submitted as it is (no container), with Ferret's job record.
. "$(dirname "$0")/../env.sh"
ferret_submit_job crux --record "$GLOBUSIRI_JOBS/crux_hello_job.yaml"
