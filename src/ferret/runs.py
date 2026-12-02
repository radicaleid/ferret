"""Runs on this machine, as the backend keeps them (GlobusIRI: <WORK_DIR>/runs/<run_id>/ with
state.json, job.yaml, downloaded files and the IRI job report `ferret status` saves at the end).

    select_runs(patterns, active)   run ids for status / cancel: ids, run directories, globs, --all
    run_state(run_id)               the backend's saved state of a run ({} if unknown)
    run_dir(run)                    a run id or path -> the run's local directory
"""
from __future__ import annotations

from pathlib import Path

from . import backends
from .runstates import RUN_DONE


def run_dir(run: str | Path) -> Path | None:
    """A run id or a path -> the run's local directory, if it exists."""
    p = Path(run).expanduser()
    if p.is_dir():
        return p
    return backends.for_run(str(run)).run_dir(str(run))


def select_runs(patterns: list[str] | None = None, active: bool = False) -> list[str]:
    """Run ids for `ferret status` / `ferret cancel`, oldest first. Each pattern is a run id, a run
    directory or a shell glob on run ids (quote it: 'sim-scan-8x*'); `active` adds every run the
    backend has not finished with. Unknown exact ids are kept: the backend says what it knows."""
    import fnmatch
    known = {}                                            # run id -> RunInfo
    try:
        known = {r.run_id: r for r in backends.get().list_runs()}
    except backends.BackendError:                         # a backend that cannot list runs
        pass
    chosen: list[str] = []
    for pat in patterns or []:
        path = Path(pat).expanduser()
        if path.is_dir() and (path / "state.json").exists():
            chosen.append(path.name)
        elif any(ch in pat for ch in "*?["):
            chosen += [r for r in known if fnmatch.fnmatchcase(r, pat)]
        else:
            chosen.append(pat)
    if active:
        chosen += [r for r, info in known.items() if info.status not in RUN_DONE]
    unique = list(dict.fromkeys(chosen))
    return sorted(unique, key=lambda r: known[r].created if r in known else "")


def run_state(run_id: str) -> dict:
    """The backend's saved state of a run on this machine ({} when there is none)."""
    return backends.for_run(run_id).run_state(run_id)

