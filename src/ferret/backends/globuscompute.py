"""Globus Compute backend: a placeholder, so the choice exists and says what it will need.

Not implemented yet. `ferret --backend globuscompute ...` reports this instead of failing obscurely.
The intended mapping, for whoever implements it:

    submit    the bundle's job (GlobusIRI job YAML today: command, inputs, resources) -> a
              globus_compute_sdk ShellFunction run on a Globus Compute endpoint at the facility, whose
              user_endpoint_config holds the scheduler resources (the endpoint's provider submits the
              batch job); inputs staged with Globus Transfer first, task id kept as the run's id
    monitor   Executor/Client task status for several task ids in one call (get_batch_result)
    watch     the SDK's futures (Executor) give completion callbacks: a loop of its own (WATCH)
    cancel    Client.cancel? (task cancellation support depends on the SDK version and endpoint)
    runs      a small local state file per run, like GlobusIRI's <WORK_DIR>/runs/<run_id>/state.json
    results   results.tgz from the run directory, back with Globus Transfer

Views must follow ferret.backends.base (run_id, status, plugin_status, local_run_dir, files, ...)
so status tables, results unpacking, cancel and resubmit work unchanged.
"""
from __future__ import annotations

from .base import Backend, BackendUnavailable

PLANNED = ("the Globus Compute backend is not implemented yet: use --backend globusiri "
           "(see ferret/backends/globuscompute.py for the planned mapping)")


class GlobusComputeBackend(Backend):
    name = "globuscompute"
    capabilities = frozenset()                       # nothing yet

    def available(self) -> tuple[bool, str]:
        try:
            import globus_compute_sdk  # noqa: F401
            have = "globus-compute-sdk is installed"
        except ImportError:
            have = "globus-compute-sdk is not installed"
        return False, f"not implemented yet ({have})"

    def submit(self, job_file, run_id, *, validate=True, sets=None, dry_run=False, max_attempts=None) -> dict:
        raise BackendUnavailable(PLANNED)

    def monitor(self, run_ids) -> dict[str, dict]:
        raise BackendUnavailable(PLANNED)
