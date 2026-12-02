"""What state a run is in: the backend's run statuses and the text of their errors.

Kept apart from ferret.monitor (which follows runs and imports the submit side) so every module, the
backends included, can import these at the top without an import cycle.
"""
from __future__ import annotations

import re

FINAL_STATES = ("finished", "failed", "cancelled")     # GlobusIRI plugin_status values (the IRI job)
# GlobusIRI run status: a run is over only in one of these. upload_failed / download_failed are not:
# GlobusIRI redoes the transfer (a run named in `monitor` at once) up to defaults.transfer_retries
# times, then marks it final_upload_failed / final_download_failed.
RUN_DONE = ("finished", "failed", "cancelled", "final_upload_failed", "final_download_failed")
RUN_RETRYING = ("upload_failed", "download_failed")


def done(st: dict) -> bool:
    """The run is over: its GlobusIRI status is final (a job that ended while its files are still
    being downloaded, or retried, is not)."""
    status = st.get("status")
    if status in RUN_DONE:
        return True
    if status in RUN_RETRYING or status == "active":
        return False
    return st.get("plugin_status") in FINAL_STATES and status not in RUN_RETRYING   # older GlobusIRI


def error_text(st: dict) -> str | None:
    """The error behind a run's state: what GlobusIRI is retrying, a transfer error, the last error."""
    retry = st.get("retrying") or {}
    if retry.get("error"):
        return str(retry["error"])
    for key in ("transfer_error", "last_error", "message"):
        value = st.get(key)
        if isinstance(value, dict):
            value = value.get("error") or value.get("message")
        if value:
            return str(value)
    return None


# the scheduler's own words inside an IRI error ("HTTP 400: {... 'detail': 'sbatch: error: ...'}")
_SCHEDULER_LINE = re.compile(r"\b(?:sbatch|srun|salloc|qsub|qalter)\b: (?:error: )?([^\\\n'\"]+)")


def short_error(text: str, limit: int = 300) -> str:
    """One readable line: the scheduler's first error line when there is one, else the text, cut."""
    m = _SCHEDULER_LINE.search(text)
    line = m.group(0) if m else text
    line = " ".join(line.split())
    return line if len(line) <= limit else line[:limit - 3] + "..."
