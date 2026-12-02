#!/bin/bash
# Perlmutter: GlobusIRI's hello job file, submitted as it is (no container), with Ferret's job record.
. "$(dirname "$0")/../env.sh"
ferret_submit_job perlmutter --record "$GLOBUSIRI_JOBS/perlmutter_hello_job.yaml"
