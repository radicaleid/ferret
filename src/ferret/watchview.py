"""What `ferret status --watch` prints: current runs apart from finished ones, grouped by site.

    start      one block: what is watched (per site counts), what is already over and not watched
    each pass  only what changed, grouped by site under one time stamp:
                 run   queued -> running  (job 381022)
                 run   running -> finished  exit 0  (14 m)   + where its results landed, or why it
                       failed and a hint (said once when several runs of a site fail the same way)
               identical retry errors of several runs at one site: one line with a count
    heartbeat  when nothing changed for `heartbeat` passes: one line of counts per site and queue
               (running, queued, submitting; "1/1" against the site profile's per-user limit of a
               queue, and "at the per-user limit" when its queued count reaches it) and how often
               passes really come (measured: a backend may wait --poll after a long pass, not between
               pass starts)
    running    every `running_every_s` (default 30 min): each running job with how long it has been
               running, and each queued job with how long it has waited, grouped by site and queue
               (from the pass that first saw it running; a job already running when the watch began
               is shown as "at least", with its time since submission)

Queues: a run's queue and the queues' limits come from `queue_of(view)` and `queue_limits(site,
queue)` (cli/runs_cmd.queue_namer: the job file, the site profile). Without them, by site only.
"Queued" is a job the scheduler has and has not started; a run with no scheduler job yet (uploading,
submit retries) counts as "submitting".
    end        a table of the runs that ended during the watch, grouped by site, with totals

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

    def _log(self, text: str) -> None:
        stamp = f"{_now():%Y-%m-%d %H:%M:%S} UTC "
        for line in text.splitlines() or [""]:
            self.file.write(stamp + line + "\n")

    def say(self, text: str) -> None:
        """For people: terminal (unless silent) and the log."""
        self._log(text)
        if not self.silent:
            print(text, file=self.stream, flush=True)

    def backend(self, text: str) -> None:
        """A line from the backend's loop: GlobusIRI's own lines go to the log (and to the terminal
        with show_backend), with the run id added when they name a job; Ferret's go to both."""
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


def phase(st: dict) -> str:
    """Where an active run is: running; queued (the scheduler has the job, not started); submitting
    (no scheduler job yet: uploading, submit retries); else its label (retrying, final states)."""
    now = label(st)
    if now == "running":
        return "running"
    if now in ("queued", "submitted", "active"):
        return "queued" if st.get("job_id") else "submitting"
    return now


class WatchDisplay:
    """Turns each pass's views into the lines described above (see the module docstring)."""

    def __init__(self, out: Output, poll_s: int, mode: str, heartbeat: int = 10, detail: bool = False,
                 site_of=None, not_watched: int = 0, running_every_s: int = RUNNING_EVERY_S,
                 queue_of=None, queue_limits=None):
        self.out, self.poll_s, self.mode = out, poll_s, mode
        self.running_every_s = running_every_s         # 0: no running-time report
        self.running_since: dict[str, tuple[datetime, bool]] = {}  # run -> (first seen running, seen start)
        self.last_running_report: float | None = None  # set at the first pass
        self.heartbeat, self.detail = heartbeat, detail
        self.site_of = site_of or (lambda view: view.get("site") or "?")
        self.queue_of = queue_of or (lambda view: None)                  # None: by site only
        self.queue_limits = queue_limits or (lambda site, queue: {})
        self.not_watched = not_watched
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
        lines = self._lines(changes, ended_now, retry_groups)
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
            parts.append(f"{site} " + " · ".join(texts))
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
