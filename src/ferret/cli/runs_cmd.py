"""Commands on runs: submit, status [--watch], cancel, retry, resubmit, results, runs, record, backends."""
from __future__ import annotations

import json
import sys
from pathlib import Path

from ..exitcodes import CLI
from ..runstates import RUN_DONE
from ..timeutil import parse_duration, parse_iso
from . import dryrun
from .adopt_cmd import report_submit
from .common import is_glob, json_arg, keep_retrying_args, note, site_for

RECENT_DEFAULT = "24h"          # `status --all` also lists runs that ended within this


# ======================================================================== submit

def cmd_submit(args):
    """Submit a bundle (directory with globusiri_job.yaml) or a GlobusIRI job file."""
    if dryrun.wanted(args):
        return _submit_dry_run(args)
    from ..submit import submit
    res = submit(args.target, run_id=args.run_id, validate=not args.no_validate,
                 record=args.record, allow_stale=args.allow_stale, keep_retrying=args.keep_retrying,
                 max_attempts=args.max_attempts)
    print(json.dumps(res, indent=2, default=str))
    return CLI.SUBMIT_FAILED if report_submit(res) else CLI.OK


def _submit_dry_run(args) -> int:
    """submit --dry-run: check the bundle and let the backend render the job offline; files the check
    renders (--record) go to a scratch folder that is removed even when a check fails."""
    from ..submit import check_submission
    report = dryrun.Report("submit")
    with dryrun.scratch_dir(args) as scratch:
        res = check_submission(args.target, scratch, run_id=args.run_id, record=args.record,
                               allow_stale=args.allow_stale, max_attempts=args.max_attempts)
        dryrun.add_submission(report, res, scratch)
    return report.print()


# ======================================================================== status and watch

def cmd_status(args):
    """One pass, or --watch until the runs end, for one run, several, globs or --all; grouped by site."""
    from .. import backends
    from ..runs import select_runs
    backend = backends.get()
    site_of = site_namer(backend)
    keep = (lambda view: site_of(view) in args.site) if args.site else None
    runs = select_runs(args.run, active=args.all)
    if args.site:
        runs = [r for r in runs if site_of({"run_id": r}) in args.site]
    every_active = args.watch and args.all and not args.run      # the backend's loop over every active run
    if not runs and not every_active:
        note("[ferret] no runs to check" + (" (no active runs)" if args.all else "") + "; `ferret runs` lists them")
        return CLI.FAILED
    if dryrun.wanted(args):
        return _status_dry_run(args, backend, runs, site_of)
    single = len(runs) == 1 and not args.all and not is_glob(args.run)   # one run named outright
    if not args.watch:
        return _status_once(args, backend, runs, single, site_of, keep)
    return _watch(args, backend, runs, single, every_active, site_of, keep)


def _status_once(args, backend, runs, single, site_of, keep):
    """One backend pass: a single run's full status, else a table grouped by site."""
    from .. import watchview
    from ..submit import status, status_many
    if single:
        st = status(runs[0])
        print(json.dumps(st, indent=2, default=str))
        say_results(st)
        return CLI.OK
    views = status_many(runs)                                      # one backend pass for all of them
    recent = ended_recently(backend, args.since, exclude=set(views), keep=keep) if args.all else {}
    for line in watchview.sections(views, recent, site_of, args.since):
        print(line)
    if args.json:
        print(json.dumps({"active": views, "ended_recently": recent}, indent=2, default=str))
    return CLI.OK


def _watch(args, backend, runs, single, every_active, site_of, keep):
    """Passes until every run ends; exit 0 when all finished, else 1."""
    from .. import watchview
    from ..backends.base import LIST_RUNS
    from ..monitor import watch_many
    from ..outputs import local
    out = watchview.Output(args.log, silent=args.silent, show_backend=args.globusiri_log,
                           keep_log=local("local.watch_log"))
    if args.silent:
        note(f"[ferret] watching silently; log: {out.path}")
    try:
        watched = set(runs)
        not_watched = sum(1 for r in backend.list_runs() if r.status in RUN_DONE and r.run_id not in watched) \
            if backend.has(LIST_RUNS) else 0
        mode = (f"{backend.name} daemon (every active run; new ones picked up)" if every_active
                else f"{backend.name} monitor pass for {len(runs)} run(s)")
        queue_of, queue_limits = queue_namer(backend, site_of)
        display = watchview.WatchDisplay(out, args.poll, mode, heartbeat=args.heartbeat, detail=args.detail,
                                         site_of=site_of, not_watched=not_watched,
                                         queue_of=queue_of, queue_limits=queue_limits,
                                         running_every_s=int(args.running_every * 60),
                                         facility_of=facility_checker(args),
                                         facility_every_s=int(args.facility_every * 60),
                                         automatic=every_active)
        final = watch_many(None if every_active else runs, poll_s=args.poll, log=out.say,
                           display=display, keep=keep)
        display.finish()
    finally:
        out.close()
    if single:
        print(json.dumps(final.get(runs[0], {}), indent=2, default=str))
    if args.json and not single:
        print(json.dumps(final, indent=2, default=str))
    all_finished = all(st.get("status") == "finished" and not st.get("stopped") for st in final.values())
    return CLI.OK if all_finished else CLI.FAILED


def _status_dry_run(args, backend, runs, site_of) -> int:
    """status --dry-run: each run's state as saved on this machine (no monitor pass, so nothing is
    downloaded, unpacked or stopped), then a minimal read-only check of each site's facility."""
    report = dryrun.Report("status")
    for run_id in runs:
        state = backend.run_state(run_id)         # the saved state file only: peek() may write reports
        job_id = ((state.get("steps") or {}).get("submit") or {}).get("job_id")
        job = f", job {job_id}" if job_id else ""
        report.add(run_id, f"{state.get('status') or '?'} / {state.get('plugin_status') or '?'}{job} (saved state)")
    for site in sorted({site_of({"run_id": r}) for r in runs}):
        for label, value in facility_snapshot(args, site):
            report.add(f"{site} {label}", value)
    report.add("a real status would", ["ask the facility for each run's state (one backend pass)",
                                       "download and unpack the results of ended runs into $FERRET_RESULTS_DIR/<run>/",
                                       "write run.json, and stop runs that keep retrying a permanent error"])
    if args.watch:
        report.add("--watch", "ignored in a dry run (one look only)")
    return report.print()


def facility_snapshot(args, site_name: str) -> list[tuple[str, str]]:
    """Read-only checks of a site, for dry runs: [(label, text)].

    Facility status (IRI status API), tokens (expiry as stored; nothing refreshed), the remote work
    folder (stat/ls; nothing created), and the quota from the newest discovery with its date (GlobusIRI
    cannot read quotas from outside a job). A check that cannot run says why instead of failing.
    """
    from .. import facility, gpaths
    try:
        site = site_for(args, quiet=True, name=site_name)
    except (ValueError, OSError, SystemExit) as exc:
        return [("site", f"not a Ferret site profile ({exc})")]
    out = [("facility", facility.check(site).verdict)]
    globusiri_site = site.get("globusiri_site")
    try:
        from ..backends.globusiri import client, token_summary
        out += [(f"token {t['kind']}", t["text"]) for t in token_summary(client(), globusiri_site)]
    except Exception as exc:                          # noqa: BLE001  (globusiri missing, no config)
        out.append(("tokens", f"not checked: {type(exc).__name__}: {exc}"))
    for row in gpaths.check_remote(globusiri_site, create=False, dry_run=True):
        out.append((row.what, f"{row.status}: {row.path}" + (f" ({row.detail})" if row.detail else "")))
    out.append(("quota", _quota_text(site)))
    return out


def _quota_text(site: dict) -> str:
    """The storage quota as the newest `site discover` recorded it, with when."""
    storage = site.get("storage") or {}
    parts = [f"{storage['quota_tb']} TB" if storage.get("quota_tb") else None,
             f"{storage['inode_quota']} files" if storage.get("inode_quota") else None]
    parts = [p for p in parts if p]
    if not parts:
        return "unknown (run `ferret site discover` to record it)"
    when = site.get("discovered") or "an earlier discovery"
    return f"{', '.join(parts)} (from {when}; `ferret site discover` measures it again)"


def site_namer(backend):
    """view -> the Ferret site profile name of its run (crux, perlmutter), else the backend's site
    name; looked up once per run."""
    from ..site import profile_for_globusiri_site
    cache: dict[str, str] = {}

    def site_of(view: dict) -> str:
        run_id = view.get("run_id", "")
        if run_id in cache:
            return cache[run_id]
        site = view.get("site") or backend.run_state(run_id).get("site")
        name = profile_for_globusiri_site(site) or site or "?"
        if run_id:
            cache[run_id] = name
        return name
    return site_of


def facility_checker(args):
    """site name -> its facility status now (facility.check, the IRI status API), with the site
    profile and GlobusIRI's sites.yaml loaded once per site; None for a site that is not a Ferret
    profile."""
    from .. import facility
    sites: dict[str, dict | None] = {}

    def check(name: str):
        if name not in sites:
            try:
                sites[name] = site_for(args, quiet=True, name=name)
            except (ValueError, OSError, SystemExit):
                sites[name] = None
        return facility.check(sites[name]) if sites[name] else None
    return check


def queue_namer(backend, site_of):
    """(view -> the queue its job asked for, (site, queue) -> that queue's per-user limits).

    The queue comes from the run's job file (GlobusIRI's job.yaml, resources.queue), else the site
    profile's default_queue; the limits (max_running_user, max_queued_user) from the site profile's
    queues. Each is looked up once per run or site."""
    import yaml

    from ..site import load_site
    queues: dict[str, str | None] = {}
    profiles: dict[str, dict] = {}

    def profile(site: str) -> dict:
        if site not in profiles:
            try:
                profiles[site] = load_site(site)
            except (ValueError, OSError, SystemExit):     # not a Ferret profile (a GlobusIRI-only site)
                profiles[site] = {}
        return profiles[site]

    def queue_of(view: dict) -> str | None:
        run_id = view.get("run_id", "")
        if run_id not in queues:
            queue = None
            run_dir = view.get("local_run_dir") or backend.run_dir(run_id)
            try:
                job = (yaml.safe_load(Path(run_dir, "job.yaml").read_text()) or {}) if run_dir else {}
                queue = (job.get("resources") or {}).get("queue")
            except (OSError, yaml.YAMLError):
                pass
            queues[run_id] = queue or profile(site_of(view)).get("default_queue")
        return queues[run_id]

    def queue_limits(site: str, queue: str | None) -> dict:
        q = (profile(site).get("queues") or {}).get(queue) or {}
        return {k: q[k] for k in ("max_running_user", "max_queued_user", "max_running_project")
                if isinstance(q.get(k), int)}
    return queue_of, queue_limits


def ended_recently(backend, since: str, exclude: set[str], keep=None) -> dict[str, dict]:
    """Views (from saved state, no pass) of runs that ended within `since` ("24h", "90m", "2d")."""
    from datetime import datetime, timedelta, timezone

    from ..backends.base import LIST_RUNS
    if not backend.has(LIST_RUNS):
        return {}
    window = parse_duration(since, bare="m") or parse_duration(RECENT_DEFAULT)
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=window)
    out = {}
    for r in backend.list_runs():
        if r.run_id in exclude or r.status not in RUN_DONE:
            continue
        state = backend.run_state(r.run_id)
        ended = parse_iso(state.get("finished_at"))
        if ended is None or ended < cutoff:
            continue
        view = {"run_id": r.run_id, "status": state.get("status"), "plugin_status": state.get("plugin_status"),
                "site": state.get("site"), "created_at": state.get("created_at"),
                "finished_at": state.get("finished_at"),
                "iri_exit_code": ((state.get("steps") or {}).get("monitor") or {}).get("exit_code")}
        if keep is None or keep(view):
            out[r.run_id] = view
    return out


def say_results(st: dict) -> None:
    """Where the job's files landed (after the JSON, for people)."""
    from .. import results
    if st.get("results"):
        for line in results.describe(st["results"]):
            note(f"[ferret] {line}")
    elif st.get("results_error"):
        note(f"[ferret] results.tgz could not be unpacked: {st['results_error']}")
    from ..payload_exit import summary_line
    if line := summary_line(st.get("payload")):
        note(f"[ferret] {line}")
    if st.get("run_info"):
        note(f"[ferret] run summary (site, request, scheduler, results, record): {st['run_info']}")
    elif st.get("run_info_error"):
        note(f"[ferret] run.json could not be written: {st['run_info_error']}")


# ======================================================================== cancel, retry, resubmit

def cmd_cancel(args):
    """Cancel runs: their IRI jobs (queued or running) and transfers. Asks first when the runs come from
    --all or a glob, unless --yes."""
    from ..runs import run_state, select_runs
    from ..submit import cancel
    runs = select_runs(args.run, active=args.all)
    going = [r for r in runs if run_state(r).get("status") not in RUN_DONE]
    for r in sorted(set(runs) - set(going)):
        note(f"[ferret] {r}: already over ({run_state(r).get('status')}), nothing to cancel")
    if not going:
        note("[ferret] no runs to cancel")
        return CLI.FAILED
    if dryrun.wanted(args):
        return _cancel_dry_run(args, going)
    if (args.all or is_glob(args.run)) and not args.yes and not _confirm(going):
        return CLI.USAGE
    rc = CLI.OK
    started = {r: _job_started(run_state(r)) for r in going}
    for r in going:
        try:
            res = cancel(r)
        except Exception as exc:
            note(f"[ferret] {r}: cancel failed ({type(exc).__name__}: {exc})")
            rc = CLI.FAILED
            continue
        note(f"[ferret] {r}: {res.get('status')} / {res.get('plugin_status')}"
             + (f" ({res['message']})" if res.get("message") else ""))
    if _fetch_after_cancel(args):
        ran = [r for r in going if started[r]]
        for r in sorted(set(going) - set(ran)):
            note(f"[ferret] {r}: the job had not started; nothing to fetch")
        if ran and _fetch_runs(ran, args.fetch_wait) != CLI.OK:
            rc = CLI.FAILED
    return rc


def _cancel_dry_run(args, going: list[str]) -> int:
    """cancel --dry-run: the runs and jobs that would be cancelled, and whether files would be fetched."""
    from ..runs import run_state
    report = dryrun.Report("cancel")
    fetch = _fetch_after_cancel(args)
    for r in going:
        state = run_state(r)
        then = _after_cancel_text(fetch, _job_started(state))
        report.add(r, _cancel_dry_line(state, then))
    return report.print()


def _cancel_dry_line(state: dict, then: str) -> str:
    """One run's line in `cancel --dry-run`: its job and its state as saved on this machine (a dry run
    asks the facility nothing, so a job that ended since the last status pass still reads as going)."""
    job_id = ((state.get("steps") or {}).get("submit") or {}).get("job_id")
    return (f"would cancel job {job_id or '(not submitted yet)'} "
            f"({state.get('plugin_status') or state.get('status') or '?'}, saved state); {then}")


def _after_cancel_text(fetch: bool, started: bool) -> str:
    """What `cancel` does after cancelling a run, for its dry run."""
    if not fetch:
        return "no fetch (--no-fetch)"
    if not started:
        return "nothing to fetch (the job had not started)"
    return "then fetch its logs and archives"


def _job_started(state: dict) -> bool:
    """Whether a run's job got to run (as far as the last monitor pass saw): only then are there
    logs and archives to fetch after a cancel."""
    mon = (state.get("steps") or {}).get("monitor") or {}
    return mon.get("state") not in (None, "submitted")


def _fetch_after_cancel(args) -> bool:
    from ..site import defaults
    if args.no_fetch:
        return False
    return bool((defaults().get("cancel") or {}).get("fetch", True))


def _fetch_runs(runs: list[str], wait_s) -> int:
    """Fetch each run's logs and archives (submit.fetch) and say what came back."""
    from ..submit import fetch
    rc = CLI.OK
    for r in runs:
        note(f"[ferret] {r}: waiting for the job to stop on the facility, then downloading its logs and archives")
        try:
            view = fetch(r, wait_s=wait_s, log=note)
        except Exception as exc:                         # noqa: BLE001  (one run must not stop the others)
            note(f"[ferret] {r}: fetch failed ({type(exc).__name__}: {exc})")
            rc = CLI.FAILED
            continue
        got = view.get("fetched", {})
        files = got.get("files") or {}
        ok = sorted(Path(str(k)).name for k, v in files.items() if not str(v).startswith(("error", "skipped")))
        bad = sorted(Path(str(k)).name for k, v in files.items() if str(v).startswith("error"))
        note(f"[ferret] {r}: job {got.get('job_state')}; downloaded {', '.join(ok) or 'nothing'}"
             + (f"; not there: {', '.join(bad)}" if bad else "")
             + (f"; results in {view['results'].get('dir')}" if isinstance(view.get("results"), dict) and view["results"].get("dir") else ""))
    return rc


def cmd_fetch(args):
    """Download the logs and archives of runs that ended without them (cancelled ones)."""
    from ..runs import select_runs
    runs = select_runs(args.run)
    if not runs:
        note("[ferret] no runs to fetch")
        return CLI.FAILED
    if dryrun.wanted(args):
        from .. import results
        from ..runs import run_dir
        report = dryrun.Report("fetch")
        for r in runs:
            report.add(r, f"would wait for the job to stop, download stdout/stderr, results.tgz and "
                          f"jobrecord.tgz into {run_dir(r) or '(its run directory)'}, and unpack into "
                          f"{results.files_dir(r)}")
        return report.print()
    return _fetch_runs(runs, args.wait)


def _confirm(going: list[str]) -> bool:
    """Ask before cancelling runs picked by --all or a glob (no terminal: no, with the flag to add)."""
    note("[ferret] would cancel " + str(len(going)) + " run(s):\n  " + "\n  ".join(going))
    if not sys.stdin.isatty():
        note("[ferret] add --yes to cancel them")
        return False
    return input("cancel them? [y/N] ").strip().lower() in ("y", "yes")


def cmd_retry(args):
    """Force it: reopen a run Ferret stopped (or that failed) and let the backend retry it."""
    from ..monitor import status_line
    from ..submit import retry
    if dryrun.wanted(args):
        from ..runs import run_state
        state = run_state(args.run)
        report = dryrun.Report("retry")
        report.add(args.run, f"would reopen it ({state.get('status') or 'unknown here'}) and make one backend pass; "
                             "Ferret would no longer stop its retries")
        return report.print()
    print(status_line(args.run, retry(args.run)))
    note(f"[ferret] {args.run} reopened; Ferret will not stop its retries. Follow with: "
         f"ferret status {args.run} --watch")
    return CLI.OK


def cmd_resubmit(args):
    """Cancel a run (while it waits in the queue) and submit it again with new settings."""
    from ..resubmit import ResubmitError, resubmit
    if dryrun.wanted(args):
        return _resubmit_dry_run(args)
    try:
        res = resubmit(args.run, args.set, force=args.force, yes=args.yes, log=note, max_attempts=args.max_attempts)
    except ResubmitError as exc:
        note(f"[ferret] {exc}")
        return CLI.WARNINGS
    print(json.dumps(res, indent=2, default=str))
    if res.get("run_id"):
        note(f"[ferret] {res['run_id']} replaces {args.run}; follow with: ferret status {res['run_id']} --watch")
    return CLI.OK if res.get("failed_steps") is None else CLI.SUBMIT_FAILED


def _resubmit_dry_run(args) -> int:
    """resubmit --dry-run: the bundle it would render again, the run it would cancel, the new settings."""
    import shlex

    from ..resubmit import ResubmitError, prepare
    report = dryrun.Report("resubmit")
    try:
        plan = prepare(args.run, args.set, force=args.force)
    except ResubmitError as exc:
        report.warn(str(exc))
        return report.print(CLI.WARNINGS)
    report.add("bundle", plan.bundle)
    if plan.argv:
        report.add("would render again", f"ferret {shlex.join(plan.argv)}")
        report.add("check that job first", f"ferret {shlex.join(_with_dry_run(plan.argv))}")
    else:
        report.add("new settings", args.set or ["(none)"])
    for n in plan.notes:
        report.warn(n)
    going = plan.state.get("status") not in RUN_DONE
    report.add("would cancel", args.run if going else f"nothing ({args.run} is already over)")
    report.add("would submit", "the new bundle as a new run")
    return report.print()


def _with_dry_run(argv: list[str]) -> list[str]:
    """A saved `adopt submit ...` command with --dry-run added right after `submit`."""
    if "submit" in argv:
        i = argv.index("submit") + 1
        return argv[:i] + ["--dry-run"] + argv[i:]
    return argv


# ======================================================================== results, runs, record, backends

def cmd_results(args):
    """Unpack a run's results.tgz into $FERRET_RESULTS_DIR/<run_id>/files and list what was left out."""
    from .. import results
    from ..runs import run_dir
    target = Path(args.run).expanduser()
    if target.is_file():                                   # results.tgz itself
        run_id, tgz = target.resolve().parent.name, target
    else:
        run_id = target.name if target.is_dir() else args.run
        rd = run_dir(target if target.is_dir() else run_id)
        tgz = results.find_archive(str(rd) if rd else None)
    if not tgz:
        note(f"[ferret] no results.tgz for {run_id} yet: it is downloaded when the run ends "
             f"(`ferret status {run_id}`); jobs submitted with --no-results or before Ferret wrote "
             "job format 6 have none")
        return CLI.FAILED
    if dryrun.wanted(args):
        report = dryrun.Report("results")
        report.add("archive", tgz)
        report.add("would unpack into", f"{results.files_dir(run_id)} (an earlier copy there is replaced)")
        report.add("would copy job logs to", results.job_logs_dir(run_id))
        return report.print()
    for line in results.describe(results.unpack(run_id, tgz)):
        print(line)
    logs = results.copy_job_logs(run_id, str(tgz.parent))       # the scheduler's stdout and stderr too
    if logs:
        print(f"job logs: {', '.join(Path(p).name for p in logs)} in {results.job_logs_dir(run_id)}")
    return CLI.OK


def cmd_runs(args):
    """Runs the backend knows on this machine, newest first: created, id, status, job state, site."""
    from .. import backends
    backend = backends.get()
    if args.reindex and dryrun.wanted(args):
        report = dryrun.Report("runs --reindex")
        stale = backend.stale_runs() if hasattr(backend, "stale_runs") else []
        report.add("would drop from the index", stale or ["(nothing: every indexed run has its state)"])
        return report.print()
    if args.reindex:
        if not hasattr(backend, "reindex"):
            note(f"[ferret] the {backend.name} backend keeps no run index")
            return CLI.FAILED
        backend.reindex(log=note)
    runs = backend.list_runs()
    if not runs:
        note(f"[ferret] no runs known to the {backend.name} backend on this machine")
        return CLI.FAILED
    for r in sorted(runs, key=lambda r: r.created, reverse=True)[:args.limit]:
        rec = " record" if r.extra.get("record") else ""
        print(f"{r.created[:19]:19}  {r.run_id:50} {r.status or '?':9} {r.plugin_status or '':9} {r.site or ''}{rec}")
    return CLI.OK


def cmd_record(args):
    """The job record of a run (its jobrecord.tgz), and run.json written again with it."""
    from .. import record, runinfo
    rec, run_dir = record.from_run(args.run)
    print(json.dumps(rec, indent=2, default=str) if args.json else "\n".join(record.summary(rec)))
    if dryrun.wanted(args):
        report = dryrun.Report("record")
        report.add("would write", runinfo.path(Path(run_dir).name) if run_dir else "(no run directory: nothing)")
        return report.print()
    written = runinfo.refresh(run_dir) if run_dir else None
    if written:
        note(f"[ferret] run summary written again with the record: {written}")
    return CLI.OK


def cmd_backends(args):
    """The backends Ferret knows: which one is chosen, whether it is usable here, what it can do."""
    from .. import backends
    chosen = backends.chosen_name()
    for name in backends.names():
        try:
            b = backends.get(name)
            ok, why = b.available()
            caps = ", ".join(sorted(b.capabilities)) or "-"
        except Exception as exc:
            ok, why, caps = False, f"{type(exc).__name__}: {exc}", "-"
        mark = "*" if name == chosen else " "
        print(f"{mark} {name:14} {'usable' if ok else 'not usable'}{(': ' + why) if why else ''}")
        print(f"  {'':14} can: {caps}")
    print(f"(* = chosen: --backend, $FERRET_BACKEND, the site profile's backend:, else {backends.DEFAULT})")
    return CLI.OK


# ======================================================================== the parsers

def add_parsers(sub) -> None:
    sp = sub.add_parser("backends", help="the backends Ferret knows, which is chosen, what each can do")
    sp.set_defaults(fn=cmd_backends)
    sp = sub.add_parser("submit", help="submit a bundle (dir with globusiri_job.yaml) or a GlobusIRI job file")
    sp.add_argument("target", help="bundle directory or job YAML")
    dryrun.add_args(sp, keep_temp=True)
    sp.add_argument("--run-id", help="default <run name>-<UTC stamp>")
    sp.add_argument("--no-validate", action="store_true", help="skip GlobusIRI's pre-submit validation")
    sp.add_argument("--record", action="store_true", help="add the job record around a job file's command")
    keep_retrying_args(sp)
    sp.add_argument("--allow-stale", action="store_true", help="submit a bundle written by an older Ferret "
                    "as it is (default: refuse it and print the command that writes it again)")
    sp.set_defaults(fn=cmd_submit)
    _add_status(sub)
    sp = sub.add_parser("cancel", help="cancel runs: their IRI jobs (queued or running) and transfers")
    sp.add_argument("run", nargs="*", help="run ids, GlobusIRI run directories, or quoted globs on run ids")
    sp.add_argument("--all", action="store_true", help="every run GlobusIRI has not finished with")
    sp.add_argument("-y", "--yes", action="store_true", help="do not ask (with --all or a glob)")
    sp.add_argument("--no-fetch", action="store_true", help="do not wait for the job to stop and download "
                    "its logs, results.tgz and jobrecord.tgz (default: defaults.yaml cancel.fetch)")
    sp.add_argument("--fetch-wait", type=float, metavar="S", help="wait at most S seconds for the job to stop "
                    "before downloading (default: defaults.yaml cancel.wait_s)")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_cancel)
    sp = sub.add_parser("fetch", help="download the logs, results.tgz and jobrecord.tgz of runs that ended "
                        "without them (cancelled), then unpack and write run.json as for any ended run")
    sp.add_argument("run", nargs="+", help="run ids, GlobusIRI run directories, or quoted globs on run ids")
    sp.add_argument("--wait", type=float, metavar="S", help="wait at most S seconds for the job to stop first "
                    "(default: defaults.yaml cancel.wait_s)")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_fetch)
    sp = sub.add_parser("retry", help="force it: reopen a run Ferret stopped for a permanent error (or "
                        "a failed one) and let the backend retry it; Ferret will not stop it again")
    sp.add_argument("run", help="run id")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_retry)
    sp = sub.add_parser("resubmit", help="change a submitted job: cancel it while it waits in the queue and "
                        "submit it again with new settings (queue, time, nodes, cores)")
    sp.add_argument("run", help="run id")
    sp.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="new setting, e.g. resources.queue=regular, resources.walltime=2h; repeatable")
    sp.add_argument("--force", action="store_true", help="also when the job is already running (it starts over)")
    retry = sp.add_mutually_exclusive_group()
    retry.add_argument("--no-retry", dest="max_attempts", action="store_const", const=1,
                       help="the new run fails at its first failed step")
    retry.add_argument("--max-attempts", dest="max_attempts", type=int, metavar="N")
    sp.add_argument("-y", "--yes", action="store_true", help="submit even when the new settings give warnings")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_resubmit)
    sp = sub.add_parser("results", help="unpack a run's results.tgz into $FERRET_RESULTS_DIR/<run>/files "
                        "(status does this when the run ends) and list the files left on the facility")
    sp.add_argument("run", help="run id, GlobusIRI run directory or results.tgz")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_results)
    sp = sub.add_parser("runs", help="runs the backend knows on this machine, newest first")
    sp.add_argument("--limit", type=int, default=30)
    sp.add_argument("--reindex", action="store_true", help="first rebuild the backend's run index from the "
                    "saved run states (GlobusIRI: drops runs whose state.json is gone)")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_runs)
    sp = sub.add_parser("record", help="a run's job record (jobrecord.tgz); writes its run.json again")
    sp.add_argument("run", help="run id, GlobusIRI run directory or jobrecord.tgz")
    json_arg(sp)
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_record)


def _add_status(sub) -> None:
    sp = sub.add_parser("status", help="GlobusIRI monitor pass for one or more runs (downloads and unpacks "
                        "results when a run ends)")
    sp.add_argument("run", nargs="*", help="run ids, GlobusIRI run directories, or quoted globs on run ids "
                    "('test_MC16_*')")
    sp.add_argument("--all", action="store_true", help="also every run GlobusIRI has not finished with")
    sp.add_argument("--watch", action="store_true", help="repeat until every run ends (exit 0 if all finished, "
                    "else 1); with several runs, a table at the end")
    sp.add_argument("--poll", type=int, default=60, help="seconds between passes with --watch (60)")
    sp.add_argument("--json", action="store_true", help="with several runs, also print every status as JSON")
    sp.add_argument("--site", action="append", metavar="NAME", help="only runs at this site profile "
                    "(crux, perlmutter); repeatable")
    sp.add_argument("--since", default=RECENT_DEFAULT, help="with --all and no --watch: also list runs that ended "
                    f"within this time (24h, 90m, 2d; default {RECENT_DEFAULT})")
    sp.add_argument("--heartbeat", type=int, default=10, metavar="N", help="with --watch: a one-line per-site "
                    "summary after N passes with no change (0 = never; default 10)")
    sp.add_argument("--facility-every", type=float, default=watchview_facility_min(), metavar="MIN",
                    help="ask each watched site's facility status (IRI status API) this often, and say when "
                         "it goes down, into maintenance or back up (default %(default)s; 0 = never)")
    sp.add_argument("--running-every", type=float, default=watchview_running_min(), metavar="MIN",
                    help="with --watch: every MIN minutes, how long each running job has been running "
                    "(0 = never; default %(default)g)")
    sp.add_argument("--detail", action="store_true", help="with --watch: one line per run instead of one line "
                    "for several runs of a site failing the same way")
    sp.add_argument("--log", metavar="FILE", help="with --watch: the log file (default: "
                    "<state dir>/watch/watch-<UTC time>.log; every watch writes one)")
    sp.add_argument("--silent", action="store_true", help="with --watch: print nothing but the log file's "
                    "path; everything goes to the log")
    sp.add_argument("--globusiri-log", action="store_true", help="with --watch: also show GlobusIRI's own "
                    "lines (always in the log)")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_status)


def watchview_facility_min() -> float:
    """The default of --facility-every, in minutes (watchview.FACILITY_EVERY_S)."""
    from ..watchview import FACILITY_EVERY_S
    return FACILITY_EVERY_S / 60


def watchview_running_min() -> float:
    """The default of --running-every, in minutes (watchview.RUNNING_EVERY_S)."""
    from .. import watchview
    return watchview.RUNNING_EVERY_S / 60
