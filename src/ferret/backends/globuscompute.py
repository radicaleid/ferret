"""Globus Compute backend: a placeholder, so the choice exists and says what it will need.

Not implemented yet: `ferret --backend globuscompute ...` reports that instead of failing obscurely.

How it fits (see backends/base.py for the contract every backend follows):

    backends/base.py           Backend: submit, monitor, cancel, fetch, watch, run views (the contract)
    backends/globus_common.py  shared with GlobusIRI: client(), the site's settings from GlobusIRI's
                               sites.yaml (project, run areas), ensure_tokens(), stage_in/stage_out
    backends/globusiri.py      GlobusIRI's job calls: IRI submit, monitor passes, daemon, cancel
    backends/globuscompute.py  this file: Globus Compute's job calls, on the same shared pieces

So a Globus Compute layer sits on top of GlobusIRI: GlobusIRI still holds the site settings, the
tokens and the file transfers; Globus Compute replaces how the job is started and followed. Import
only from .base and .globus_common here, never from .globusiri (no import cycle, and the IRI job code
is not loaded).

Each method below names its extension point. The bundle's job file is the same one GlobusIRI takes
(command, inputs, resources, stage-out), so `ferret adopt` and `ferret submit` need no change.
Views must follow base.py (run_id, status, plugin_status, local_run_dir, files, ...) so status
tables, results unpacking (results.tgz), run.json, cancel and resubmit work unchanged.
"""
from __future__ import annotations

from .base import Backend, BackendUnavailable

PLANNED = ("the Globus Compute backend is not implemented yet: use --backend globusiri "
           "(see ferret/backends/globuscompute.py for the planned mapping)")


class GlobusComputeBackend(Backend):
    """Placeholder: says it is not usable, and where each piece of a real one goes."""

    name = "globuscompute"
    capabilities = frozenset()                       # nothing yet; add base.SUBMIT, base.MONITOR, ... as they land

    def available(self) -> tuple[bool, str]:
        """(usable here, why not): never usable yet; says whether the SDK is installed."""
        try:
            import globus_compute_sdk  # noqa: F401
            have = "globus-compute-sdk is installed"
        except ImportError:
            have = "globus-compute-sdk is not installed"
        return False, f"not implemented yet ({have})"

    def submit(self, job_file, run_id, *, validate=True, sets=None, dry_run=False, max_attempts=None) -> dict:
        """Start a run; returns its first view (see base.Backend.submit).

        Extension point: submit.
          1. tokens and site: g = globus_common.client(); site, kinds = globus_common.job_site_kinds(job_file);
             globus_common.ensure_tokens(g, site, kinds) for the transfers
          2. inputs: globus_common.stage_in(g, site, <the job file's inputs>, <remote run dir>)
          3. the job: a globus_compute_sdk ShellFunction running the job's command on the facility's
             endpoint; the endpoint's user_endpoint_config holds the scheduler resources (its provider
             submits the batch job). Keep the task id in a small local state file per run, like
             GlobusIRI's <WORK_DIR>/runs/<run_id>/state.json, so list_runs/run_state work.
          dry_run: render and check as above, contact nothing, and return {"dry_run": True, ...} in the
             shape cli/dryrun.add_submission reads (then add base.DRY_RUN to capabilities).
        """
        raise BackendUnavailable(PLANNED)

    def monitor(self, run_ids) -> dict[str, dict]:
        """One pass over these runs: {run_id: view} (see base.Backend.monitor).

        Extension point: monitor. Globus Compute's task status for several ids in one call
        (Client.get_batch_result); when a task has ended, globus_common.stage_out(...) brings back
        results.tgz, jobrecord.tgz and the logs into the local run dir, and the view lists them in
        `files` (submit.finish then unpacks them and writes run.json, as for GlobusIRI runs).
        """
        raise BackendUnavailable(PLANNED)

    # Extension point: watch. The SDK's futures (Executor) give completion callbacks: override
    #   watch() with a loop of its own and add base.WATCH; without it, base.Backend.watch runs
    #   monitor() passes in a loop.
    # Extension point: cancel. Client/Executor task cancellation, where the SDK and the endpoint
    #   support it; add base.CANCEL.
    # Extension point: list_runs / run_state / run_dir: read the per-run state files written by submit.
