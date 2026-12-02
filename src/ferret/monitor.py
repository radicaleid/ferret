"""Following GlobusIRI runs until they end.

`watch_many()` makes one GlobusIRI monitor pass over every run still going each `poll_s` seconds
(ferret.submit.status: tokens refreshed, results downloaded and unpacked at the end, IRI job report
saved) and returns the last status of each; `watch()` is the same for one run.
"""
from __future__ import annotations

from datetime import datetime, timezone

from .runstates import (FINAL_STATES, RUN_DONE, RUN_RETRYING, done, error_text,  # noqa: F401 (kept importable here)
                        short_error)

DEFAULT_POLL_S = 60


def status_line(run_id: str, st: dict) -> str:
    """One line per run and pass: UTC time (as in the job's log), run, backend status / job status,
    what is being retried or why the run failed; under it, a hint when the error is a known one."""
    from .hints import context_for, hint_for
    status = st.get("status")
    line = (f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S} UTC {run_id}: {status} / {st.get('plugin_status')}")
    if status in RUN_RETRYING and st.get("transfer_error"):
        line += f" (GlobusIRI retries: {st['transfer_error']})"
    retry = st.get("retrying")
    if retry:
        of = f"/{retry['max_attempts']}" if retry.get("max_attempts") else ""
        line += f" (GlobusIRI retrying {retry['step']}, attempt {retry.get('attempt')}{of}: {short_error(retry['error'])})"
    stopped = st.get("stopped")
    if stopped:                                      # Ferret ended the retries of a permanent refusal
        line += (f" - stopped by Ferret at {stopped.get('step')} attempt {stopped.get('attempt')}: "
                 f"{short_error(stopped.get('error', ''))}\n    hint: {stopped.get('hint')}"
                 f"\n    retry anyway: {stopped.get('retry')}")
        return line
    err = error_text(st)
    failed = done(st) and status not in ("finished", "cancelled")
    if failed and err:
        line += f" ({short_error(err)})"
    found = hint_for(err, context_for(st)) if err and (failed or retry or status in RUN_RETRYING) else None
    if found:
        text, final = found
        line += f"\n    hint: {text}" + ("  [the retries will not help]" if final and not failed else "")
    return line


def watch_many(run_ids: list[str] | None, poll_s: int = DEFAULT_POLL_S, log=print,
               display=None, keep=None) -> dict[str, dict]:
    """Follow runs until all are over; returns {run_id: last status}. run_ids None = every active
    run, new submissions included.

    The loop is the backend's own (ferret.backends; GlobusIRI: its daemon for every active run, one
    monitor call per pass for chosen runs). After each pass this prints one line per run still
    going, finishes runs that ended (results unpacked) and stops following them.

    `display` (ferret.watchview.WatchDisplay): print per site and only what changed instead of one
    line per run and pass; the backend's own lines then go to its log. `keep(view)`: watch only the
    runs it accepts (e.g. one site); the backend may still advance the others."""
    from . import backends
    from .submit import finish
    backend = backends.get()
    pending = list(dict.fromkeys(run_ids)) if run_ids is not None else None
    final: dict[str, dict] = {}

    def on_pass(views: dict[str, dict]) -> bool:
        if keep:
            views = {r: v for r, v in views.items() if keep(v)}
        shown = {}
        for run_id, st in views.items():
            if run_id in final:
                continue
            st = shown[run_id] = finish(st)
            if display is None:
                log(status_line(run_id, st))
            if done(st):
                final[run_id] = st
                if pending is not None and run_id in pending:
                    pending.remove(run_id)        # the backend's next pass leaves it out
        if pending is not None:
            over, total = not pending, len(final) + len(pending)
        else:                                     # every active run: over when none is left going
            over, total = not [r for r in views if r not in final], len(set(views) | set(final))
        if display is not None:
            display.on_pass(shown)
        elif not over and total > 1:
            log(f"  {len(final)} of {total} run(s) over; next pass in {poll_s} s")
        return over

    backend.watch(pending, on_pass, interval=poll_s, log=display.out.backend if display else log,
                  finished=final)
    return final


def watch(run_id: str, poll_s: int = DEFAULT_POLL_S, log=print) -> dict:
    """Monitor passes until the run is over (see done()); returns the last status. While a transfer
    is being retried, each pass says which step failed and why."""
    return watch_many([run_id], poll_s, log)[run_id]
