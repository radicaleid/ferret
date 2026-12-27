"""ferret cvmfs alien setup|check|clean|report: upkeep of a CVMFS alien cache, with one small job."""
from __future__ import annotations

from pathlib import Path

from ..exitcodes import ALIEN, CLI
from . import dryrun
from .common import note, site_for

# the job's verdict -> this command's exit code
VERDICT_EXIT = {ALIEN.OK: CLI.OK, ALIEN.PROBLEMS: CLI.FAILED, ALIEN.LOCKED: CLI.FAILED,
                ALIEN.BUSY: CLI.FAILED, ALIEN.REFUSED: CLI.USAGE, ALIEN.ERROR: CLI.FAILED}


def out_root() -> Path:
    """Where reports are saved: $FERRET_HOME/cvmfs/<run id>/."""
    from ..configs import home
    return home() / "cvmfs"


def _options(args) -> dict:
    """The command-line values given (None: not given, the settings decide)."""
    names = {"setup": ("group", "fix_perms"), "check": ("count", "write_test"),
             "clean": ("txn_age_min", "max_age_days", "age_by", "apply")}[args.alien_cmd]
    opts = {"dir": args.dir, "cache": args.cache, "queue": args.queue, "walltime": args.walltime}
    for name in names:
        opts[name] = getattr(args, name)
    wait = getattr(args, "wait", None)          # --wait [MIN]: -1 when given without MIN
    if wait is not None:
        opts["wait"], opts["wait_min"] = True, (None if wait < 0 else wait)
    return opts


def cmd_alien(args):
    """Resolve the settings, then submit the job (or only write its bundle) and read its report."""
    from .. import cvmfs_alien as A
    site = site_for(args)
    try:
        up = A.resolve(site, args.alien_cmd, **_options(args))
    except A.AlienError as exc:
        note(f"[ferret] {exc}")
        return CLI.USAGE
    note(f"[ferret] alien cache {up.action}: {up.dir} (queue {up.queue or 'default'}, walltime {up.walltime})")
    if up.action == "clean" and not up.apply:
        note("[ferret] clean lists only; add --apply to remove the files it lists")
        if up.wait:
            note("[ferret] --wait applies to clean --apply only (a list changes nothing)")
    if up.wait:
        note(f"[ferret] the job waits up to {up.wait_s() // 60} min for jobs' live leases to end")
    if dryrun.wanted(args):
        return _alien_dry_run(args, site, up)
    if args.render_only:
        from ..env import bundle_dir
        bundle = A.job_bundle(site, up, bundle_dir(site.get("profile"), f"cvmfs-alien-{up.action}"))
        print(bundle / "globusiri_job.yaml")
        return CLI.OK
    try:
        report = A.run(site, up, out_root(), poll_s=args.poll, wait=not args.no_wait, log=note)
    except A.AlienError as exc:
        note(f"[ferret] {exc}")
        return CLI.FAILED
    if report.get("status") == "submitted":
        return CLI.OK
    print(A.to_markdown(report))
    return VERDICT_EXIT[A.exit_code(report)]


def _alien_dry_run(args, site: dict, up) -> int:
    """cvmfs alien ACTION --dry-run: the upkeep job that would be submitted, checked offline."""
    from .. import cvmfs_alien as A
    from ..env import bundle_dir
    report = dryrun.Report(f"cvmfs alien {up.action}")
    report.add("cache folder", f"{up.dir} (on the facility; the job would {up.action} it)")
    if up.action == "clean":
        report.add("files", "would be removed" if up.apply else "would only be listed (no --apply)")
    real_bundle = bundle_dir(site.get("profile"), f"cvmfs-alien-{up.action}")
    dryrun.check_rendered_job(args, report, real_bundle, lambda folder: A.job_bundle(site, up, folder))
    if not args.render_only and not args.no_wait:
        report.add("then", f"wait for it (poll {args.poll} s) and save its report under {out_root()}/<run id>/")
    return report.print()


def cmd_alien_report(args):
    """Read a finished upkeep run again."""
    from .. import cvmfs_alien as A
    try:
        report = A.report_run(args.run, out_root(), log=note)
    except A.AlienError as exc:
        note(f"[ferret] {exc}")
        return CLI.FAILED
    print(A.to_markdown(report))
    return VERDICT_EXIT[A.exit_code(report)]


def wait_args(sp) -> None:
    """--wait [MIN] for setup and clean --apply: wait for jobs' live leases on the cache to end."""
    sp.add_argument("--wait", nargs="?", const=-1.0, type=float, default=None, metavar="MIN",
                    help="while jobs hold live leases on the cache, wait for them (at most MIN minutes; "
                         "default half the walltime) instead of refusing")


def add_parsers(sub) -> None:
    cv = sub.add_parser("cvmfs", help="CVMFS upkeep: the alien cache (setup, check, clean)")
    cv_sub = cv.add_subparsers(dest="cvmfs_cmd", required=True, metavar="WHAT")
    alien = cv_sub.add_parser("alien", help="the shared alien cache folder (cvmfs.cache.alien in the site profile)")
    al = alien.add_subparsers(dest="alien_cmd", required=True, metavar="ACTION")

    def common(sp):
        sp.add_argument("--cache", metavar="NAME", help="the named cache of cvmfs.cache.alien.caches (default: alien.use)")
        sp.add_argument("--dir", help="any alien cache folder, instead of a named one")
        sp.add_argument("--queue", help="queue for the job (default: upkeep.queue, else the site's default)")
        sp.add_argument("--walltime", help="the job's walltime (default: upkeep.walltime, 30m)")
        sp.add_argument("--poll", type=int, default=60, help="seconds between status passes (60)")
        sp.add_argument("--no-wait", action="store_true", help="submit and return; read it later with `report RUN`")
        sp.add_argument("--render-only", action="store_true", help="write the job bundle and print its path; submit nothing")
        dryrun.add_args(sp, keep_temp=True)
        sp.set_defaults(fn=cmd_alien)

    sp = al.add_parser("setup", help="create the folder (group-writable, setgid) and CVMFS's layout, then check it")
    common(sp)
    sp.add_argument("--group", help="the folder's group (default: alien.group, else the parent folder's group)")
    sp.add_argument("--fix-perms", action="store_true", default=None,
                    help="also add group write and setgid to the folder and layout folders that are yours")
    wait_args(sp)
    sp = al.add_parser("check", help="report the folder: permissions, layout, write test, leftovers, space")
    common(sp)
    sp.add_argument("--count", action="store_true", default=None, help="count every object, its size and age (slow)")
    sp.add_argument("--no-write-test", dest="write_test", action="store_false", default=None,
                    help="skip creating one test file in txn/")
    sp = al.add_parser("clean", help="list (and with --apply remove) old partial downloads and, with --max-age, old objects")
    common(sp)
    sp.add_argument("--txn-age", dest="txn_age_min", type=int, metavar="MIN",
                    help="txn/ and quarantaine/ files older than this many minutes (default upkeep.txn_max_age_min, 120)")
    sp.add_argument("--max-age", dest="max_age_days", type=float, metavar="DAYS",
                    help="also objects older than this many days (default upkeep.max_age_days: off)")
    sp.add_argument("--age-by", choices=("atime", "mtime"), help="age by last use (atime) or by when cached (mtime)")
    sp.add_argument("--apply", action="store_true", default=None, help="remove the files; without it, only list them")
    wait_args(sp)
    sp = al.add_parser("report", help="read a finished upkeep run again (alien.json, alien.md)")
    sp.add_argument("run", help="the run id or run directory")
    sp.set_defaults(fn=cmd_alien_report)
