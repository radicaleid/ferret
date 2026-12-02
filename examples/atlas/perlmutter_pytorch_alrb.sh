#!/bin/bash
# Perlmutter: PyTorch from an ATLAS nightly (LCG) in the ATLAS el9 container (ALRB), debug queue, 30 min.
. "$(dirname "$0")/../env.sh"
ferret_adopt perlmutter \
    --record --no-retry --set resources.queue=debug \
    --setup 'setupATLAS' --setup 'asetup Athena,main--dev3LCG,latest' \
    "$PYTORCH_TRAINING" --threads 64
