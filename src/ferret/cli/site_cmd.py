"""ferret site discover|show|status|paths (aliases: sniff = site discover, den = site show)."""
from __future__ import annotations

import json
from pathlib import Path

from ..exitcodes import CLI
from ..site import globusiri_sites_path
from . import dryrun
from .common import json_arg, note, site_for


def cmd_site_discover(args):
    """Submit the discovery job and parse it, or parse a finished RUN."""
    from .. import discovery
    from ..configs import discovery_dir
    site = site_for(args)
    out = Path(args.out) if args.out else discovery_dir()
    if dryrun.wanted(args):
        return _discover_dry_run(args, site, out)
    if args.run:
        source = _record_of(args.run)
        if source is None:
            note(f"{args.run}: no jobrecord.tgz / telemetry.tgz / run directory found")
            return CLI.FAILED
        facts = discovery.discover_site(source, out / Path(str(args.run)).name, site,
                                        install=not args.no_install, log=note)
    else:
        try:
            facts = discovery.run(site, out, poll_s=args.poll, queue=args.queue, install=not args.no_install, log=note)
        except discovery.DiscoveryError as exc:
            note(f"[ferret] {exc}")
            return CLI.FAILED
    print(discovery.to_markdown(facts))
    return CLI.OK


def _discover_dry_run(args, site: dict, out: Path) -> int:
    """site discover --dry-run: what the discovery would write (and, without RUN, the job it would submit)."""
    from .. import discovery
    from ..configs import discovered_dir
    from ..env import bundle_dir
    profile = site.get("profile", "site")
    report = dryrun.Report("site discover")
    if args.run:
        source = _record_of(args.run)
        report.add("would parse", source or f"{args.run} (no record archive found)")
        report.add("would write", f"{out / Path(str(args.run)).name}/ (discovery.json, discovery.md)")
    else:
        real_bundle = bundle_dir(profile, f"discovery-{profile}")
        dryrun.check_rendered_job(args, report, real_bundle,
                                  lambda folder: discovery.job_bundle(site, folder, queue=args.queue))
        report.add("then", f"wait for it (poll {args.poll} s), write {out}/<run id>/ (discovery.json, discovery.md)")
    if not args.no_install:
        report.add("would install", f"{discovered_dir() / (profile + '.yaml')} (site overrides)")
    return report.print()


RECORD_ARCHIVES = ("jobrecord.tgz", "telemetry.tgz")     # what a discovery run brings back, newest name first


def _record_of(run: str) -> Path | None:
    """The record archive of a finished run: a path given outright, else from its run directory."""
    from ..runs import run_dir
    given = Path(run).expanduser()
    if given.exists():
        return given
    rd = run_dir(run)
    return next((rd / n for n in RECORD_ARCHIVES if rd and (rd / n).exists()), None)


def cmd_site_show(args):
    """The assembled site profile (add-ons, discovered overrides, GlobusIRI)."""
    import yaml
    site = site_for(args)
    site.pop("_globusiri", None)
    print(json.dumps(site, indent=1, default=str) if args.json else yaml.safe_dump(site, sort_keys=False, width=110))
    return CLI.OK


def cmd_site_status(args):
    """Facility status of the resources this site's jobs use (exit 1 when down or in maintenance)."""
    from .. import facility
    site = site_for(args, quiet=True)
    if args.wait:                      # poll until usable (or timeout); progress on stderr
        fs = facility.wait(site, poll_s=args.interval, timeout_h=args.timeout, log=note)
        ok = fs.verdict in facility.USABLE
    else:
        fs = facility.check(site)
        ok = not fs.blocking
    print(json.dumps(fs.to_dict(), indent=1) if args.json else "\n".join(facility.to_lines(fs)))
    return CLI.OK if ok else CLI.FAILED


def cmd_site_paths(args):
    """GlobusIRI paths, local and on the facility: exist? create the missing ones unless switched off."""
    from .. import gpaths
    site = site_for(args, quiet=True)
    dry = dryrun.wanted(args)
    rows = gpaths.check(site["globusiri_site"], create=gpaths.create_enabled(args.no_create) and not dry,
                        remote=not args.offline, sites_yaml=globusiri_sites_path(args.globusiri_sites),
                        dry_run=dry)
    if dry and not args.json:
        print("DRY RUN: ferret site paths (nothing was created)")
    print(json.dumps(gpaths.as_dicts(rows), indent=2) if args.json else "\n".join(r.line() for r in rows))
    return CLI.FAILED if any(r.status in gpaths.BAD for r in rows) else CLI.OK


def add_parsers(sub) -> None:
    site = sub.add_parser("site", help="site facts: discover, show, status, paths")
    site_sub = site.add_subparsers(dest="site_cmd", required=True, metavar="ACTION")
    for parent, name in ((site_sub, "discover"), (sub, "sniff")):
        sp = parent.add_parser(name, help="submit the discovery job and turn its facts into site overrides "
                               "(or parse a finished RUN)" + (" (= site discover)" if name == "sniff" else ""))
        sp.add_argument("run", nargs="?", help="a finished run id, run directory or archive to parse instead")
        sp.add_argument("-o", "--out", help="output directory (default <state dir>/discovery)")
        sp.add_argument("--no-install", action="store_true", help="do not install the site overrides")
        sp.add_argument("--queue", help="queue for the discovery job (default: the site's default)")
        sp.add_argument("--poll", type=int, default=60, help="seconds between status passes (60)")
        dryrun.add_args(sp, keep_temp=True)
        sp.set_defaults(fn=cmd_site_discover)
    for parent, name in ((site_sub, "show"), (sub, "den")):
        sp = parent.add_parser(name, help="assembled site profile (add-ons, discovered overrides, GlobusIRI)"
                               + (" (= site show)" if name == "den" else ""))
        json_arg(sp)
        sp.set_defaults(fn=cmd_site_show)
    sp = site_sub.add_parser("status", help="facility status: up, degraded, down or maintenance (+ upcoming)")
    json_arg(sp)
    sp.add_argument("--wait", action="store_true",
                    help="check until the resources are usable (exit 0) or the timeout passes (exit 1); "
                         "checks right after an announced end of the outage")
    sp.add_argument("--interval", type=float, metavar="S",
                    help="seconds between checks when no end is announced (default status.wait_poll_s, 300)")
    sp.add_argument("--timeout", type=float, metavar="H",
                    help="hours to wait at most (default status.wait_timeout_h, 24)")
    sp.set_defaults(fn=cmd_site_status)
    sp = site_sub.add_parser("paths", help="GlobusIRI paths here and on the facility: check, and create "
                             "the missing ones (unless --no-create or FERRET_CREATE_PATHS=0)")
    json_arg(sp)
    sp.add_argument("--no-create", action="store_true", help="only check; create nothing")
    sp.add_argument("--offline", action="store_true", help="local paths only (no IRI calls)")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_site_paths)
