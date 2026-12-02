#!/bin/bash
# Perlmutter: the FastChain ACTS/Fatras ttbar test in the ATLAS el9 container (entered through ALRB,
# setupATLAS -c el9), debug queue, 30 min (the site's defaults).
#   two --setup lines        run in order inside the container, before the script
. "$(dirname "$0")/../env.sh"
: "${FASTCHAIN_TEST:?set FASTCHAIN_TEST to your copy of the FastChain test script (e.g. test_MC16_ATLFAST3F_ACTSMT_ttbar.sh)}"
ferret_adopt perlmutter \
    --record --no-retry \
    --setup 'setupATLAS -q' --setup 'asetup Athena,main,latest' \
    "$FASTCHAIN_TEST"
