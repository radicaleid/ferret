#!/bin/bash
# Crux: PyTorch from an ATLAS nightly (LCG) in the el9 image, /cvmfs mounted by cvmfsexec.
#   --record                 the whole job record: scheduler, nodes, software, container, storage
#   --no-retry               a test job: GlobusIRI does not submit it again if it fails
#   --output level=full      also the CVMFS client logs (cvmfsexec_logs/) and the mount checks
#   walltime 1h              a cold /cvmfs cache makes the setup slow on Crux
#   setupATLAS;asetup ...    inside the container, before the script; asetup needs setupATLAS first
# What to look for: "[ferret batch] cvmfs atlas.cern.ch: <server> via <proxy>" (no WARNING),
# task_0/script.log while it runs, then results.tgz (task_0/work/: model.pt, metrics.json) and `ferret record RUN`.
. "$(dirname "$0")/../env.sh"
ferret_adopt crux \
    --record --no-retry --output level=full \
    --set resources.queue=debug --set resources.walltime=1h \
    --setup 'setupATLAS;asetup Athena,main--dev3LCG,latest' \
    "$PYTORCH_TRAINING" --threads 64
