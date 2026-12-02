#!/bin/bash
# Perlmutter, no ATLAS, no container: NERSC's own PyTorch module, 2 nodes x 2 tasks x 16 CPUs.
#   --preset none --container none   the script runs on the node itself
#   --setup '. /etc/profile; module load pytorch'
#                                    a batch shell has no modules yet: /etc/profile sets them up
#   n_node / n_task_per_node / n_cpu_per_task
#                                    one leader per node starts its 2 tasks, each pinned to its own
#                                    16 CPUs; FERRET_TASK is 0..3
# What to look for: task_0/ .. task_3/ in results.tgz, each with script.log and work/metrics.json
# (a different seed per task); the job ends with the first failed task's code, if any.
. "$(dirname "$0")/../env.sh"
ferret_adopt perlmutter \
    --no-retry --preset none --container none --output level=full \
    --set resources.n_node=2 --set resources.n_task_per_node=2 --set resources.n_cpu_per_task=16 \
    --setup '. /etc/profile; module load pytorch' \
    "$PYTORCH_TRAINING" --threads 16
