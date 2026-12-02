"""What each scheduler gives a job script. Templates use these instead of naming PBS_* or SLURM_*
variables, so a site picks its scheduler with `scheduler:` in its profile.

    job_id      the job's id                   queue       queue / QOS the job runs in
    workdir     submit dir (fallback run dir)  node_rank   this copy's node index (0..nodes-1)
    nodes       bash expression: node count    env_prefix  variables recorded in jobinfo/<info_dir>/env.txt
    info_dir    jobinfo/<info_dir>/ holds the scheduler's view of the job
    accounting  where the IRI job report (status.meta_data) keeps each fact, by Ferret's neutral name;
                each value lists candidate keys (dotted = nested), the first one present wins. Read by
                runinfo.scheduler_view() for run.json; the report itself is kept there verbatim too.
"""
# Neutral accounting names, in the order run.json lists them.
# run.json's neutral accounting names. Values are the facility's, verbatim (Slurm's '1234K', PBS's
# '1024kb'); a name the facility's report lacks, or leaves empty, is left out.
#   cpu_time_s    CPU time the job used (PBS resources_used.cput). Not Slurm's cputimeraw: that is
#                 allocated CPU time (elapsed x allocated CPUs), so it is cpu_alloc_s.
#   max_rss .. max_disk_write: per job step in sacct. NERSC's IRI report holds only the allocation
#                 row, where they are empty (Perlmutter, 2026-11-28, job 62162408), as is totalcpu;
#                 the job record's `usage` part measures them per task instead.
ACCOUNTING_FIELDS = ("job_id", "state", "exit_code", "queue", "partition", "account", "nodes", "node_list",
                     "cpus", "submit", "start", "end", "elapsed_s", "time_limit", "cpu_time_s", "cpu_alloc_s",
                     "requested_memory", "energy_j", "max_rss", "max_vmem", "ave_disk_read", "ave_disk_write",
                     "max_disk_read", "max_disk_write")
SCHEDULERS = {
    "pbs": {"job_id": "PBS_JOBID", "queue": "PBS_QUEUE", "workdir": "PBS_O_WORKDIR",
            "node_rank": "PALS_RANKID",
            "nodes": '$( [ -n "${PBS_NODEFILE:-}" ] && [ -f "$PBS_NODEFILE" ] && sort -u "$PBS_NODEFILE" | wc -l || echo 1 )',
            "env_prefix": "PBS_[A-Z_]+|PALS_[A-Z_]+|NCPUS|OMP_NUM_THREADS", "info_dir": "pbs",
            # qstat -f -F json names, for a facility whose IRI report carries them. ALCF Crux's does not
            # (2026-11-28: status.meta_data is empty); there the job record's record.scheduler is the source
            "accounting": {"state": ["job_state"], "exit_code": ["Exit_status"], "queue": ["queue"],
                           "account": ["Account_Name", "project"], "nodes": ["Resource_List.nodect"],
                           "node_list": ["exec_host"], "cpus": ["Resource_List.ncpus"], "submit": ["ctime", "qtime"],
                           "start": ["stime"], "end": ["obittime", "mtime"], "time_limit": ["Resource_List.walltime"],
                           "cpu_time_s": ["resources_used.cput"], "max_rss": ["resources_used.mem"],
                           "max_vmem": ["resources_used.vmem"]}},
    "slurm": {"job_id": "SLURM_JOB_ID", "queue": "SLURM_JOB_QOS", "workdir": "SLURM_SUBMIT_DIR",
              "node_rank": "SLURM_NODEID",
              "nodes": "${SLURM_JOB_NUM_NODES:-${SLURM_NNODES:-1}}",
              "env_prefix": "SLURM_[A-Z_]+|SLURMD_[A-Z_]+|OMP_NUM_THREADS", "info_dir": "slurm",
              # sacct names, as NERSC's IRI reports them (Perlmutter, 2026-11-25)
              "accounting": {"job_id": ["jobid", "jobidraw"], "state": ["state"], "exit_code": ["exitcode"],
                             "queue": ["qos"], "partition": ["partition"], "account": ["account"],
                             "nodes": ["nnodes", "allocnodes"], "node_list": ["nodelist"],
                             "cpus": ["alloccpus", "ncpus"], "submit": ["submit"], "start": ["start"], "end": ["end"],
                             "elapsed_s": ["elapsedraw"], "time_limit": ["timelimit"], "cpu_alloc_s": ["cputimeraw"],
                             "requested_memory": ["reqmem"], "energy_j": ["consumedenergyraw"], "max_rss": ["maxrss"], "max_vmem": ["maxvmsize"],
                             "ave_disk_read": ["avediskread"], "ave_disk_write": ["avediskwrite"],
                             "max_disk_read": ["maxdiskread"], "max_disk_write": ["maxdiskwrite"]}},
}


def for_site(site: dict) -> dict:
    return SCHEDULERS[site.get("scheduler", "pbs")]
