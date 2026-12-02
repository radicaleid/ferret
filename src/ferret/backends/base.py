"""What a Ferret backend is: the part that submits a job to a facility and follows it.

A backend takes a bundle's job file and handles the run's life on the facility: submit, one
monitor pass over several runs, watching until they end, cancelling, listing runs, the state kept on
this machine. Everything Ferret does around that (rendering bundles, stale-bundle checks, unpacking
results, tables) stays out of the backends, so a new backend is one module.

Each backend says what it can do (`capabilities`); callers ask with `has()` instead of assuming, and
a feature the backend lacks is either done generically here (watch = monitor passes in a loop) or
refused with a clear message (NotSupported).

Views. Backends report a run as a "view": a plain dict with at least
    run_id, status         the backend's run status ("active", "finished", "failed", "cancelled", ...)
    plugin_status          the facility job's state ("submitted", "running", "finished", "failed", ...)
    local_run_dir          where the backend keeps the run on this machine (or None)
and, when known: site (the backend's site name), job_id (the scheduler's), created_at, finished_at
(ISO times), files (downloaded name -> local path), retrying, transfer_error, iri_exit_code,
last_error, iri_job_report, job_record, telemetry, tokens_refreshed.
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from ..runstates import RUN_DONE

# ---------------------------------------------------------------------------- what a backend can do
SUBMIT = "submit"              # submit a bundle's job file
DRY_RUN = "dry_run"            # check a submission without submitting
MONITOR = "monitor"            # one pass over several runs (advances them: transfers, job state)
WATCH = "watch"                # a loop of its own until runs end (else: MONITOR passes in a loop here)
WATCH_ALL = "watch_all"        # a loop of its own over every active run, picking up new ones
CANCEL = "cancel"              # cancel a run's job (queued or running)
LIST_RUNS = "list_runs"        # the runs it knows on this machine
RETRY = "retry"                # reopen a failed or stopped run so the backend retries it
FETCH = "fetch"                # download a run's logs and archives after it ended without them (cancel)


class BackendError(RuntimeError):
    """A backend call failed in a way the person has to act on (e.g. log in again)."""


class BackendUnavailable(BackendError):
    """The backend is not installed, not configured, or not implemented yet."""


class NotSupported(BackendError):
    """The backend cannot do this (see its capabilities)."""


@dataclass
class RunInfo:
    """One run as `list_runs()` reports it."""
    run_id: str
    created: str = ""                 # ISO time, for sorting
    status: str | None = None
    plugin_status: str | None = None
    site: str | None = None
    extra: dict = field(default_factory=dict)


# what a watch calls after every pass: {run_id: view} -> True when the watch should end
OnPass = Callable[[dict], bool]


class Backend(ABC):
    name: str = "?"
    capabilities: frozenset[str] = frozenset()

    def has(self, capability: str) -> bool:
        return capability in self.capabilities

    def available(self) -> tuple[bool, str]:
        """(usable here, why not). Override when the backend needs a package or configuration."""
        return True, ""

    # ------------------------------------------------------------------ the run's life
    @abstractmethod
    def submit(self, job_file: str, run_id: str, *, validate: bool = True,
               sets: list[str] | None = None, dry_run: bool = False,
               max_attempts: int | None = None) -> dict:
        """Submit; returns {run_id, status, plugin_status, ...} (failed steps when it failed at once).
        max_attempts: how many failed passes in a row end the run (1 = no retries; None = the
        backend's default)."""

    @abstractmethod
    def monitor(self, run_ids: list[str]) -> dict[str, dict]:
        """One pass over these runs: {run_id: view}. A run that cannot be read now gets a view with
        only run_id and status (e.g. "busy"); one bad run never stops the others."""

    def cancel(self, run_id: str) -> dict:
        raise NotSupported(f"the {self.name} backend cannot cancel runs")

    def fetch(self, run_id: str, *, wait_s: float = 0, poll_s: float = 15, log=print) -> dict:
        """Wait (up to wait_s) for a run's job to stop on the facility, then download what a run that
        ended by itself brings back (stdout/stderr, results.tgz, jobrecord.tgz). Returns its view."""
        raise NotSupported(f"the {self.name} backend cannot fetch a run's files")

    def retry(self, run_id: str) -> dict:
        """Reopen a failed or stopped run and make one pass; returns its view."""
        raise NotSupported(f"the {self.name} backend cannot reopen runs; `ferret resubmit` starts a new one")

    def peek(self, run_ids: list[str]) -> dict[str, dict]:
        """Views from the state kept on this machine, without a monitor pass (which could make the
        backend try a step again). Backends that cannot, return {}."""
        return {}

    def list_runs(self) -> list[RunInfo]:
        raise NotSupported(f"the {self.name} backend cannot list runs")

    def run_state(self, run_id: str) -> dict:
        """The run's last known state on this machine, without contacting the facility ({} if unknown)."""
        return {}

    def run_dir(self, run_id: str) -> Path | None:
        return None

    # ------------------------------------------------------------------ following runs
    def watch(self, run_ids: list[str] | None, on_pass: OnPass, interval: int = 60, log=print,
              finished=()) -> None:
        """Follow runs until on_pass() says stop. run_ids None = every active run (new ones too).
        `finished`: runs the caller is done with (it adds to it as runs end): left out of later passes.
        Generic version: a monitor pass every `interval` seconds; backends with a loop of their own
        (WATCH / WATCH_ALL) override this."""
        while True:
            ids = run_ids if run_ids is not None else self.active_run_ids()
            ids = [r for r in ids if r not in finished]
            try:
                views = self.monitor(list(ids)) if ids else {}
            except BackendError:                           # needs the person: stop
                raise
            except Exception as exc:                       # network etc.: try again next pass
                log(f"[ferret] monitor pass failed ({type(exc).__name__}: {exc}); again in {interval} s")
                views = None
            if views is not None and on_pass(views):
                return
            time.sleep(interval)

    def active_run_ids(self) -> list[str]:
        """Runs the backend is still working on (from list_runs)."""
        return [r.run_id for r in self.list_runs() if r.status not in RUN_DONE]
