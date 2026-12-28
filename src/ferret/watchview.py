"""What `ferret status --watch` prints: current runs apart from finished ones, grouped by site.

    start      one block: what is watched (per site counts), what is already over and not watched
    each pass  only what changed, grouped by site under one time stamp:
                 run   queued -> running  (job 381022)
                 run   running -> finished  exit 0  (14 m)   + where its results landed, or why it
                       failed and a hint (said once when several runs of a site fail the same way)
               identical retry errors of several runs at one site: one line with a count
                 next: under a run whose upload or download failed, what to run (transfer_next):
                       `ferret retry RUN` once no automatic retries are left; in a watch of every
                       active run, when the next automatic retry is due and that `ferret status RUN`
                       retries it now
    heartbeat  when nothing changed for `heartbeat` passes: one line of counts per site and queue
               (running, queued, submitting; "1/1" against the site profile's per-user limit of a
               queue, and "at the per-user limit" when its queued count reaches it) and how often
               passes really come (measured: a backend may wait --poll after a long pass, not between
               pass starts)
    running    every `running_every_s` (default 30 min): each running job with how long it has been
               running, and each queued job with how long it has waited, grouped by site and queue
               (from the pass that first saw it running; a job already running when the watch began
               is shown as "at least", with its time since submission)

    facility   every `facility_every_s` (default 10 min), for each site with runs still going: the
               facility's status (facility.check: the IRI status API). A change is said as it
               happens, under the pass's time stamp ("crux facility DOWN: <incident> since 08:55,
               end not announced", "crux facility UP again (was down 2.4 h)"); while a site is not up,
               the heartbeat and the running block say so first. A status API that cannot be read
               is said once (then again only when the error changes).
    contact    GlobusIRI not getting job states from a site (its monitor call fails for the site's
               runs, or Ferret's whole monitor pass fails) for `contact_after_s` (default 5 min):
               said once, briefly, and again when states come in ("crux no job states since 09:02
               (6 failed passes)", "crux job states coming in again (none for 2.1 h)"); the
               heartbeat says so first meanwhile. The failing lines themselves go only to the log.

Facility and contact lines are one line each, ending "(details in the watch log)": the full facility
report and every failed call are written to the log, whose path the start block gives.
    end        a table of the runs that ended during the watch, grouped by site, with totals

Queues: a run's queue and the queues' limits come from `queue_of(view)` and `queue_limits(site,
queue)` (cli/runs_cmd.queue_namer: the job file, the site profile). Without them, by site only.
"Queued" is a job the scheduler has and has not started; a run with no scheduler job yet (uploading,
submit retries) counts as "submitting". The facility's status comes from `facility_of(site)`
(cli/runs_cmd.facility_checker); without it, none is checked.

Everything also goes to a log file (always, with UTC times); `silent` prints nothing to the
terminal. The backend's own lines (GlobusIRI's daemon) go only to the log unless `show_backend`;
a line naming a scheduler job id gets the run id it belongs to.
"""
from __future__ import annotations

import re
import statistics
import sys
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path

from .runstates import RUN_RETRYING, done, error_text, short_error
from .timeutil import parse_iso, span_rough

PASS_TIMES_KEPT = 6                 # the gap shown is the median of the last few passes
RUNNING_EVERY_S = 30 * 60           # how often the watch says how long each running job has run
FACILITY_EVERY_S = 10 * 60          # how often the watch asks each site's facility status API
CONTACT_AFTER_S = 5 * 60            # failing this long before "no job states from <site>" is said
LOG_POINTER = "(details in the watch log)"
# a failed monitor call: GlobusIRI's per-run "monitor <run_id>: <error>" line, or Ferret's whole pass
MONITOR_RUN_FAILED_RE = re.compile(r"^\[globusiri\] monitor (\S+?):? (.+)$")
MONITOR_PASS_FAILED = "[ferret] monitor pass failed"

JOB_ID_RE = re.compile(r"\bjob (\d[\w.\-]*)")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def took(start, end=None) -> str:
    """'14 m', '2.1 h', '35 s' between two ISO times (end: now)."""
    a, b = parse_iso(start), parse_iso(end) if end else _now()
    return span_rough((b - a).total_seconds()) if a and b else "?"


def default_log_path() -> Path:
    from .configs import logs_dir
    return logs_dir() / "watch" / f"watch-{_now():%Y%m%d-%H%M%S}.log"


# ============================================================================ where lines go

class Output:
    """The terminal (stderr, unless silent) and, always, the log file (UTC time on every line)."""

    def __init__(self, log_path: str | Path | None = None, silent: bool = False,
                 show_backend: bool = False, stream=None, keep_log: bool = True):
        """keep_log=False (outputs local.watch_log off): no log file, unless one is named or silent."""
        import os
        self.path = Path(log_path) if log_path else (default_log_path() if keep_log or silent else None)
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("a", buffering=1) if self.path else open(os.devnull, "w")
        self.silent, self.show_backend = silent, show_backend
        self.stream = stream or sys.stderr
        self.job_runs: dict[str, str] = {}             # scheduler job id -> run id (from the views)
        self.trouble_hook = None                       # line -> True when it is a failed monitor call
        self.facility_hook = None

    def _log(self, text: str) -> None:
        stamp = f"{_now():%Y-%m-%d %H:%M:%S} UTC "
        for line in text.splitlines() or [""]:
            self.file.write(stamp + line + "\n")

    def say(self, text: str) -> None:
        """For people: terminal (unless silent) and the log."""
        self._log(text)
        if not self.silent:
            print(text, file=self.stream, flush=True)

    def log_only(self, text: str) -> None:
        """For the log alone: the details behind a brief terminal line."""
        self._log(text)

    def backend(self, text: str) -> None:
        """A line from the backend's loop: GlobusIRI's own lines go to the log (and to the terminal
        with show_backend), with the run id added when they name a job; Ferret's go to both, except a
        failed monitor pass, which the display counts and says briefly (trouble_hook)."""
        if self.trouble_hook and self.trouble_hook(text) and not text.startswith("[globusiri]"):
            return self._log(text)
        if not text.startswith("[globusiri]"):
            return self.say(text)
        m = JOB_ID_RE.search(text)
        if m and m.group(1) in self.job_runs:
            text = text.replace(m.group(0), f"{m.group(0)} ({self.job_runs[m.group(1)]})", 1)
        self._log(text)
        if self.show_backend and not self.silent:
            print("    " + text, file=self.stream, flush=True)

    def close(self) -> None:
        self.file.close()


# ============================================================================ what is said

def label(st: dict) -> str:
    """One word for a run's state: queued/submitted/running while active, else its final status."""
    if st.get("stopped"):
        return "stopped"
    status = st.get("status")
    if status == "active":
        return st.get("plugin_status") or "active"
    if status in RUN_RETRYING:
        return f"{status} (retrying)"
    return status or "unknown"


def transfer_next(run_id: str, st: dict, automatic: bool) -> str | None:
    """What to do about a run whose upload or download failed, or None when nothing is needed.

    automatic: the watch follows every active run through the backend's own loop (GlobusIRI's
    daemon). That loop retries a failed transfer only after a wait, and never once the retries are
    used up; a watch of named runs retries it at every pass, so it needs no hint then."""
    status = str(st.get("status") or "")
    if status.startswith("final_") and status.endswith(("upload_failed", "download_failed")):
        return (f"no automatic retries left: `ferret retry {run_id}` reopens it, "
                f"then `ferret status {run_id} --watch`")
    if status not in RUN_RETRYING or not automatic:
        return None
    retry = st.get("transfer_retry") or {}
    count = (f" {retry['done'] + 1}/{retry['max']}"
             if isinstance(retry.get("done"), int) and isinstance(retry.get("max"), int) else "")
    due = parse_iso(retry.get("due_at"))
    when = f"due {due:%H:%M} UTC" if due else "after a wait"
    return f"automatic retry{count} {when}; `ferret status {run_id}` retries it now"


def phase(st: dict) -> str:
    """Where an active run is: running; queued (the scheduler has the job, not started); submitting
    (no scheduler job yet: uploading, submit retries); else its label (retrying, final states)."""
    now = label(st)
    if now == "running":
        return "running"
    if now in ("queued", "submitted", "active"):
        return "queued" if st.get("job_id") else "submitting"
    return now


def facility_text(st) -> str:
    """The incidents happening now, short: 'Crux outage since 08:55, end not announced'; or the
    resources not up when no incident says why."""
    from datetime import timezone as tz

    from .timeutil import parse_iso
    parts = []
    for inc in getattr(st, "active", None) or []:
        start, end = parse_iso(inc.get("start")), parse_iso(inc.get("end"))
        when = f" since {start.astimezone(tz.utc):%H:%M} UTC" if start else ""
        until = f", until {end.astimezone(tz.utc):%m-%d %H:%M} UTC" if end else ", end not announced"
        parts.append(f"{inc.get('name')}{when}{until}")
    if not parts:
        parts = [f"{r['name']} {r['status']}" for r in getattr(st, "resources", None) or []
                 if r.get("status") in ("down", "degraded")]
    return "; ".join(parts)


class WatchDisplay:
    """Turns each pass's views into the lines described above (see the module docstring)."""

    def __init__(self, out: Output, poll_s: int, mode: str, heartbeat: int = 10, detail: bool = False,
                 site_of=None, not_watched: int = 0, running_every_s: int = RUNNING_EVERY_S,
                 queue_of=None, queue_limits=None, facility_of=None, facility_every_s: int = FACILITY_EVERY_S,
                 contact_after_s: int = CONTACT_AFTER_S, automatic: bool = False):
        self.out, self.poll_s, self.mode = out, poll_s, mode
        self.automatic = automatic                       # every active run, the backend's loop (transfer_next)
        self.running_every_s = running_every_s         # 0: no running-time report
        self.running_since: dict[str, tuple[datetime, bool]] = {}  # run -> (first seen running, seen start)
        self.last_running_report: float | None = None  # set at the first pass
        self.heartbeat, self.detail = heartbeat, detail
        self.site_of = site_of or (lambda view: view.get("site") or "?")
        self.queue_of = queue_of or (lambda view: None)                  # None: by site only
        self.queue_limits = queue_limits or (lambda site, queue: {})
        self.not_watched = not_watched
        self.facility_of = facility_of                   # site -> facility.FacilityStatus | None
        self.facility_every_s = facility_every_s         # 0: not checked
        self.facility: dict[str, dict] = {}              # site -> {verdict, since, error, checked, text}
        self.contact_after_s = contact_after_s
        self.contact: dict[str, dict] = {}               # site -> {since, first, last_pass, count, said, error}
        self.passes_done = 0                             # failures are noted with the pass they belong to
        out.trouble_hook = self.note_trouble
        self.last: dict[str, str] = {}                 # run -> label at the last pass
        self.last_error: dict[str, str] = {}           # run -> the retry error said last
        self.views: dict[str, dict] = {}               # run -> latest view (active and ended)
        self.ended: dict[str, dict] = {}               # runs that ended during the watch
        self.started = False
        self.quiet_passes = 0
        self.pass_times: deque[float] = deque(maxlen=PASS_TIMES_KEPT)  # when the last passes came

    # ------------------------------------------------------------------ start
    def _start(self, views: dict[str, dict]) -> None:
        self.out.say(f"ferret watch · {_now():%Y-%m-%d %H:%M} UTC · every {self.poll_s} s · {self.mode}")
        for site, runs in self._by_site(views).items():
            counts = self._counts(runs)
            self.out.say(f"  {site:<12} {len(runs)} watched: {counts}")
        if self.not_watched:
            self.out.say(f"  already over, not watched: {self.not_watched} runs -> ferret runs")
        if self.out.path:
            self.out.say(f"  log: {self.out.path}")
        self.started = True

    # ------------------------------------------------------------------ each pass
    def on_pass(self, views: dict[str, dict]) -> None:
        pass_time = time.monotonic()                   # one clock reading per pass
        self.pass_times.append(pass_time)
        if self.last_running_report is None:
            self.last_running_report = pass_time
        for run_id, st in views.items():
            if st.get("job_id"):
                self.out.job_runs[str(st["job_id"])] = run_id
        first = not self.started
        if first:
            self._start(views)
        changes: dict[str, list[str]] = {}             # site -> lines
        ended_now: dict[tuple, list[str]] = {}          # (site, reason) -> runs that ended that way
        retry_groups: dict[tuple, list[str]] = {}       # (site, error) -> runs newly retrying with it
        for run_id, st in views.items():
            if str(st.get("status") or "").startswith("error"):
                # GlobusIRI could not read this run's state now: keep the last one (note_trouble counts it)
                self.note_trouble(f"[globusiri] monitor {run_id}: {st['status']}", logged=False, at=pass_time)
                continue
            self.views[run_id] = st
            if run_id in self.ended:
                continue
            site, now = self.site_of(st), label(st)
            before = self.last.get(run_id)
            self.last[run_id] = now
            if now == "running" and run_id not in self.running_since:
                # seen start: it was seen queued or submitted before (not already running at the start)
                self.running_since[run_id] = (_now(), before is not None and not first)
            if first and not done(st):
                before = now                            # shown in the start block, not as a change
            if before != now:
                changes.setdefault(site, []).append((run_id, self._change_line(run_id, st, before, now)))
            if done(st):
                self.ended[run_id] = st
                reason = self._ending(st)
                if reason:
                    ended_now.setdefault((site, reason), []).append(run_id)
                continue
            err = error_text(st) if (st.get("retrying") or st.get("status") in RUN_RETRYING) else None
            key = short_error(err) if err else None
            if key and self.last_error.get(run_id) != key:
                retry_groups.setdefault((site, key), []).append(run_id)
            if key:
                self.last_error[run_id] = key
            else:
                self.last_error.pop(run_id, None)
        lines = (self._facility_lines(pass_time) + self._contact_back()
                 + self._lines(changes, ended_now, retry_groups))
        self.passes_done += 1
        if lines:
            self.quiet_passes = 0
            stamp = f"{_now():%H:%M}"
            for i, line in enumerate(lines):
                self.out.say((stamp if i == 0 else " " * len(stamp)) + " " + line)
        else:
            self.quiet_passes += 1
            if self.heartbeat and self.quiet_passes % self.heartbeat == 0:
                self.out.say(f"{_now():%H:%M} {self._summary()} · {self.cadence()}")
        if self.running_every_s and pass_time - self.last_running_report >= self.running_every_s:
            self.last_running_report = pass_time
            for line in self.running_lines():
                self.out.say(line)

    # ------------------------------------------------------------------ the facility's status
    def _facility_lines(self, pass_time: float) -> list[str]:
        """Ask each site with runs still going for its facility status, when due; a line for each
        site whose status changed (none for a first check that finds it up)."""
        if not self.facility_of or not self.facility_every_s:
            return []
        going = {self.site_of(st) for r, st in self.views.items() if r not in self.ended}
        lines = []
        for site in sorted(going):
            seen = self.facility.get(site)
            if seen and pass_time - seen["checked"] < self.facility_every_s:
                continue
            try:
                st = self.facility_of(site)
            except Exception as exc:                       # a status check never stops the watch
                st, err = None, f"{type(exc).__name__}: {exc}"
            else:
                err = (st.error if st is not None else None) or None
            verdict = st.verdict if st is not None else "unknown"
            now = {"verdict": verdict, "error": err, "checked": pass_time,
                   "since": seen["since"] if seen and seen["verdict"] == verdict else _now(),
                   "text": facility_text(st) if st is not None else ""}
            self.facility[site] = now
            line = self._facility_change(site, seen, now)
            if line:
                lines.append(f"{line}  {LOG_POINTER}")
                if st is not None:                          # the full report, for the log only
                    from .facility import to_lines
                    for detail in to_lines(st):
                        self.out.log_only(f"  {site} {detail}")
                elif err:
                    self.out.log_only(f"  {site} facility check failed: {err}")
        return lines

    def _facility_change(self, site: str, seen: dict | None, now: dict) -> str | None:
        before = seen["verdict"] if seen else None
        if now["verdict"] == "unknown":
            # said once, and again when the reason changes (not on every check)
            if seen and before == "unknown" and seen["error"] == now["error"]:
                return None
            return f"{site:<12} facility status unknown: {now['error'] or 'no resource reports a state'}"
        if before == now["verdict"] or (before is None and now["verdict"] == "up"):
            return None
        if now["verdict"] == "up":
            was = f" (was {before} for {took(seen['since'].isoformat())})" if seen and before != "unknown" else ""
            return f"{site:<12} facility UP again{was}"
        return f"{site:<12} facility {now['verdict'].upper()}{': ' + now['text'] if now['text'] else ''}"

    # ------------------------------------------------------------------ contact with the site
    def note_trouble(self, text: str, logged: bool = True, at: float | None = None) -> bool:
        """A failed monitor call (backend line or error view): count it for its site, and say once,
        briefly, when a site has had no job states for contact_after_s. True when it was one."""
        m = MONITOR_RUN_FAILED_RE.match(text)
        if m and m.group(1) in self.views:
            sites, error = {self.site_of(self.views[m.group(1)])}, m.group(2)
        elif text.startswith(MONITOR_PASS_FAILED):
            sites = {self.site_of(st) for r, st in self.views.items() if r not in self.ended}
            error = text[len(MONITOR_PASS_FAILED):].strip(" ();")
        else:
            return False
        now_t = time.monotonic() if at is None else at
        for site in sites:
            c = self.contact.setdefault(site, {"since": _now(), "first": now_t, "count": 0, "said": False})
            # one failed call can come twice (GlobusIRI's line, then the run's error view): count the line
            c.update(last_pass=self.passes_done, error=error,
                     count=c["count"] + (1 if logged or not c["count"] else 0))
            if not c["said"] and now_t - c["first"] >= self.contact_after_s:
                c["said"] = True
                self.out.say(f"{_now():%H:%M} {site:<12} no job states from GlobusIRI since {c['since']:%H:%M} "
                             f"({c['count']} failed call(s); last: {short_error(error, 80)})  {LOG_POINTER}")
        return True

    def _contact_back(self) -> list[str]:
        """Sites with no failed call in this pass (failures between two passes belong to the next)."""
        lines = []
        for site, c in list(self.contact.items()):
            if c["last_pass"] >= self.passes_done:
                continue                                    # it failed in this pass too
            del self.contact[site]
            if c["said"]:
                lines.append(f"{site:<12} job states coming in again (none for {took(c['since'].isoformat())})")
        return lines

    def _facility_note(self, site: str) -> str:
        """'DOWN since 09:02 (...)' for a site whose facility is not up, else ''."""
        f = self.facility.get(site)
        if not f or f["verdict"] in ("up", "unknown"):
            return ""
        return f"{f['verdict'].upper()} since {f['since']:%H:%M}" + (f" ({f['text']})" if f["text"] else "")

    def running_lines(self) -> list[str]:
        """Each running job (how long it has run, longest first) and each queued job (how long it has
        waited), grouped by site and queue, with the queue's counts against its per-user limits."""
        going = {r: st for r, st in self.views.items() if r not in self.ended
                 and ((phase(st) == "running" and r in self.running_since) or phase(st) == "queued")}
        if not going:
            return []
        n = {p: sum(1 for st in going.values() if phase(st) == p) for p in ("running", "queued")}
        head = f"running ({n['running']})" + (f", queued ({n['queued']})" if n["queued"] else "")
        lines = [f"{_now():%H:%M} {head}:"]
        for site, runs in self._by_site(going).items():
            if note := self._facility_note(site):
                lines.append(f"      {site} facility {note}")
            for queue, qruns in self._by_queue(runs).items():
                counts = self._queue_counts(site, queue, qruns, ("running", "queued"))
                lines.append(f"      {site} {queue}: {counts}" if queue else f"      {site}")
                running = sorted((st for st in qruns if phase(st) == "running"),
                                 key=lambda v: self.running_since[v["run_id"]][0])
                queued = sorted((st for st in qruns if phase(st) == "queued"), key=lambda v: v.get("created_at") or "")
                for st in running + queued:
                    job = f"  (job {st['job_id']})" if st.get("job_id") else ""
                    lines.append(f"        {st['run_id']:<48} {self._how_long(st)}{job}")
        return lines

    def _how_long(self, st: dict) -> str:
        """'running 15 m', 'running at least 15 m (...)', or 'queued 38 m' (since submission)."""
        if phase(st) == "queued":
            return f"queued {took(st.get('created_at'))}"
        since, seen_start = self.running_since[st["run_id"]]
        span = took(since.isoformat())
        return (f"running {span}" if seen_start
                else f"running at least {span} (already running when the watch began; "
                     f"submitted {took(st.get('created_at'))} ago)")

    def _change_line(self, run_id: str, st: dict, before: str | None, now: str) -> str:
        what = f"{before} -> {now}" if before else f"new: {now}"
        extra = []
        if st.get("job_id") and now in ("queued", "running", "submitted"):
            extra.append(f"job {st['job_id']}")
        if now == "running" and before in ("queued", "submitted"):
            extra.append(f"waited {took(st.get('created_at'))}")           # since it was submitted
        queue = self.queue_of(st)
        if queue:
            run_id = f"{queue:<10} {run_id}"
        if done(st):
            if st.get("iri_exit_code") is not None:
                extra.append(f"exit {st['iri_exit_code']}")
            extra.append(took(st.get("created_at"), st.get("finished_at")))
        return f"{run_id:<48} {what}" + (f"  ({', '.join(extra)})" if extra else "")

    def _ending(self, st: dict) -> str | None:
        """What to say under an ended run: where its results are, or why it failed (+ hint)."""
        res = st.get("results")
        if res and st.get("status") == "finished" and not st.get("stopped"):
            return None                                 # said per run (results differ per run)
        if st.get("stopped"):
            return f"stopped: {short_error(st['stopped'].get('error', ''))}"
        err = error_text(st)
        return short_error(err) if err and st.get("status") != "finished" else None

    def _lines(self, changes, ended_now, retry_groups) -> list[str]:
        from .hints import context_for, hint_for
        lines: list[str] = []
        sites = sorted(set(changes) | {s for s, _ in ended_now} | {s for s, _ in retry_groups})
        for site in sites:
            head = f"{site:<12}"
            for run_id, line in changes.get(site, []):
                lines.append(f"{head} {line}")
                head = " " * 12
                st = self.views.get(run_id) or {}
                if done(st) and st.get("results") and not st.get("stopped"):
                    r = st["results"]
                    lines.append(f"{'':12}   results: {r['files']} file(s), {r['bytes'] / 1e6:.1f} MB in {r['dir']}")
                if done(st) and st.get("run_info"):
                    lines.append(f"{'':12}   summary: {st['run_info']}")
            for (s, reason), runs in sorted(ended_now.items()):
                if s != site:
                    continue
                count = f" ({len(runs)} runs)" if len(runs) > 1 else ""
                lines.append(f"{'':12}   why{count}: {reason}")
                st = self.views.get(runs[0]) or {}
                found = st.get("stopped", {}).get("hint") if st.get("stopped") else None
                if not found:
                    h = hint_for(error_text(st) or "", context_for(st))
                    found = h[0] if h else None
                if found:
                    lines.append(f"{'':12}   hint: {found}")
            for (s, key), runs in sorted(retry_groups.items()):
                if s != site:
                    continue
                if len(runs) > 1 and not self.detail:
                    lines.append(f"{site:<12} {len(runs)} runs retrying: {key}")
                else:
                    lines += [f"{site:<12} {r:<48} retrying: {key}" for r in runs]
                st = self.views.get(runs[0]) or {}
                h = hint_for(key, context_for(st))
                if h:
                    lines.append(f"{'':12}   hint: {h[0]}" + ("  [the retries will not help]" if h[1] else ""))
            for run_id, _line in changes.get(site, []):     # last: the command for a failed transfer
                todo = transfer_next(run_id, self.views.get(run_id) or {}, self.automatic)
                if todo:
                    lines.append(f"{'':12}   next: {todo}")
        return lines

    # ------------------------------------------------------------------ summaries
    def _by_site(self, views: dict[str, dict]) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for st in views.values():
            out.setdefault(self.site_of(st), []).append(st)
        return dict(sorted(out.items()))

    def _by_queue(self, runs: list[dict]) -> dict[str | None, list[dict]]:
        out: dict[str | None, list[dict]] = {}
        for st in runs:
            out.setdefault(self.queue_of(st), []).append(st)
        return dict(sorted(out.items(), key=lambda kv: kv[0] or ""))

    def _queue_counts(self, site: str, queue: str | None, runs: list[dict], phases=None, waits=False) -> str:
        """'1/1 running · 1/1 queued, at the per-user limit · 2 submitting': the counts of one queue's
        runs by phase, with the site profile's limits (max_running_user, max_queued_user; else
        max_running_project, marked "project limit");
        with `waits`, how long the oldest queued job has waited."""
        limits = self.queue_limits(site, queue) if queue else {}
        counts: dict[str, int] = {}
        for st in runs:
            counts[phase(st)] = counts.get(phase(st), 0) + 1
        order = list(phases or ("running", "queued", "submitting")) + sorted(set(counts) - {"running", "queued", "submitting"})
        parts = []
        for p in order:
            if not counts.get(p) and p not in ("running", "queued"):
                continue
            if not counts.get(p) and not limits:
                continue
            limit, whose = limits.get(f"max_{p}_user"), ""
            if not limit and limits.get(f"max_{p}_project"):            # e.g. Crux workq: 10 running per project
                limit, whose = limits[f"max_{p}_project"], " (project limit)"
            text = (f"{counts.get(p, 0)}/{limit} {p}{whose}" if limit else f"{counts.get(p, 0)} {p}")
            if p == "queued" and waits:
                oldest = min((st.get("created_at") or "" for st in runs if phase(st) == "queued"), default="")
                text += f" (oldest waiting {took(oldest)})" if oldest else ""
            if p == "queued" and limit and counts.get(p, 0) >= limit:
                text += ", at the per-user limit"
            parts.append(text)
        return " · ".join(parts)

    def _counts(self, runs: list[dict]) -> str:
        counts: dict[str, int] = {}
        for st in runs:
            counts[label(st)] = counts.get(label(st), 0) + 1
        return ", ".join(f"{n} {lab}" for lab, n in sorted(counts.items(), key=lambda kv: -kv[1]))

    def cadence(self) -> str:
        """How often passes come: measured once there are two, with --poll beside it when it differs
        ('passes every ~5 m (poll 60 s)'), since a pass of many runs can take minutes."""
        times = list(self.pass_times)
        if len(times) < 2:
            return f"passes every {self.poll_s} s"
        gap = statistics.median(b - a for a, b in zip(times, times[1:], strict=False))
        text = f"passes every ~{span_rough(gap)}"
        return text if abs(gap - self.poll_s) < max(15, 0.25 * self.poll_s) else f"{text} (poll {self.poll_s} s)"

    def _summary(self) -> str:
        """Per-site and per-queue counts of the runs still going, plus how many ended so far."""
        going = {r: st for r, st in self.views.items() if r not in self.ended}
        parts = []
        for site, runs in self._by_site(going).items():
            texts = []
            for queue, qruns in self._by_queue(runs).items():
                text = self._queue_counts(site, queue, qruns, waits=True)
                texts.append(f"{queue} {text}" if queue else text)
            notes = []                                      # what is wrong at the site, first
            if facility := self._facility_note(site):
                notes.append(f"facility {facility}")
            c = self.contact.get(site)
            if c and c["said"]:
                notes.append(f"no job states since {c['since']:%H:%M}")
            parts.append(f"{site} " + "".join(f"{n} · " for n in notes) + " · ".join(texts))
        parts.append(f"{len(self.ended)} ended so far")
        return " │ ".join(parts)

    def finish(self) -> list[str]:
        """The table of runs that ended during the watch, grouped by site, with totals."""
        rows = [f"ended during this watch ({len(self.ended)})"]
        for site, runs in self._by_site(self.ended).items():
            rows.append(f"{site:<12} {self._counts(runs).replace(',', ' ·')}")
            for st in sorted(runs, key=lambda s: s.get("finished_at") or ""):
                exit_code = st.get("iri_exit_code")
                if st.get("results") and not st.get("stopped"):
                    tail = f"{st['results']['files']} file(s) in {st['results']['dir']}"
                else:
                    tail = self._ending(st) or ""
                rows.append(f"  {st['run_id']:<48} {label(st):<10} "
                            f"{'-' if exit_code is None else exit_code:<5} "
                            f"{took(st.get('created_at'), st.get('finished_at')):<7} {tail}")
        if any(st.get("run_info") for st in self.ended.values()):
            from .runinfo import FILE_NAME
            rows.append(f"one summary per run (site, request, scheduler, results, record): "
                        f"<results dir>/<run_id>/{FILE_NAME}")
        if self.not_watched:
            rows.append(f"already over before the watch: {self.not_watched} (ferret runs)")
        for row in rows:
            self.out.say(row)
        return rows


# ============================================================================ one pass, no watch

def sections(views: dict[str, dict], ended_recent: dict[str, dict], site_of, since: str) -> list[str]:
    """`ferret status --all` without --watch: runs active now and runs that ended within `since`,
    each grouped by site."""
    display = WatchDisplay.__new__(WatchDisplay)
    display.site_of = site_of
    lines = [f"active now ({sum(1 for v in views.values() if not done(v))})"]
    active = {r: v for r, v in views.items() if not done(v)}
    for site, runs in display._by_site(active).items():
        lines.append(f"{site:<12} {display._counts(runs).replace(',', ' ·')}")
        for st in sorted(runs, key=lambda s: s.get("created_at") or ""):
            job = f"job {st['job_id']}" if st.get("job_id") else ""
            err = error_text(st) if st.get("retrying") else None
            lines.append(f"  {st['run_id']:<48} {label(st):<10} {job:<14} {took(st.get('created_at'))}"
                         + (f"  retrying: {short_error(err)}" if err else ""))
    ended = {**{r: v for r, v in views.items() if done(v)}, **ended_recent}
    lines.append(f"ended in the last {since} ({len(ended)})")
    for site, runs in display._by_site(ended).items():
        lines.append(f"{site:<12} {display._counts(runs).replace(',', ' ·')}")
        for st in sorted(runs, key=lambda s: s.get("finished_at") or "", reverse=True):
            code = st.get("iri_exit_code")
            lines.append(f"  {st['run_id']:<48} {label(st):<10} {'' if code is None else 'exit ' + str(code):<8}"
                         f" ended {took(st.get('finished_at'))} ago")
    return lines
