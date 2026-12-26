"""ferret vet (alias doctor): is this machine ready to submit to the site?

Checks, in order: the GlobusIRI site config, the site profile, the GlobusIRI paths here and on the
facility, the facility status, the tokens (expiry, then whether the facility accepts them). Ends
with one line per problem found, each with what to do about it.
"""
from __future__ import annotations

import os

from ..exitcodes import CLI
from ..site import apply_globusiri_sites, globusiri_sites_path, load_site
from . import auth_cmd  # its token checks (one place to stand in for them in tests)
from . import dryrun
from .common import site_name

GLOBUSIRI_INSTALL = "uv add 'globusiri[panda]'"


def cmd_vet(args):
    problems: list[tuple[str, str]] = []          # (what is wrong, what to do)
    sites_yaml = globusiri_sites_path(args.globusiri_sites)
    site = _check_config(args, sites_yaml, problems)
    _check_paths(args, site, sites_yaml, problems)
    if not args.no_status:
        _check_facility(site, problems)
    _check_tokens(args, site["globusiri_site"], problems)
    if not problems:
        print("ready")
        return CLI.OK
    print("NOT ready:")
    for what, todo in problems:
        print(f"  - {what}: {todo}")
    return CLI.FAILED


def _check_config(args, sites_yaml, problems) -> dict:
    """GlobusIRI's work dir and sites.yaml, what they add to the profile, and Ferret's own folders."""
    from ..configs import home
    from ..env import bundles_root
    print(f"GLOBUSIRI_WORK_DIR = {os.environ.get('GLOBUSIRI_WORK_DIR', '(unset)')}")
    site = apply_globusiri_sites(load_site(site_name(args), args.site_file), sites_yaml)
    g = site["_globusiri"]
    print(f"sites.yaml         = {g['sites_yaml'] or sites_yaml}")
    if g["error"]:
        print(f"  ERROR {g['error']}")
        problems.append(("GlobusIRI site config", "run `globusiri init` or pass --globusiri-sites"))
    else:
        for applied in g["applied"]:
            print(f"  {applied}")
    if site.get("_discovered_from"):
        print(f"site overrides     = {site['_discovered_from']}")
    from ..site import missing_settings, settings_hint
    missing = missing_settings(site)                  # the project's own paths (required_settings)
    for key, what in missing.items():
        print(f"  MISSING {key}: {what}")
    if missing:
        problems.append((f"{', '.join(missing)} not set", "set them in\n" + settings_hint(site, missing)))
    from ..cvmfs_config import CvmfsSettingError, describe, resolve
    try:                                              # how /cvmfs is mounted, and its cache (cvmfs: block)
        cv = resolve(site)
        if cv["exe"] or cv["mount"]:
            for line in describe(cv):
                print(f"cvmfs              = {line}")
    except CvmfsSettingError as exc:
        problems.append((f"cvmfs settings: {exc}", "fix it in user/config.yaml (sites.<site>.cvmfs)"))
    print(f"bundles / home     = {bundles_root()} / {home()}")
    return site


def _check_paths(args, site, sites_yaml, problems) -> None:
    from .. import gpaths
    dry = dryrun.wanted(args)
    create = gpaths.create_enabled(args.no_create) and not dry
    mode = "dry run: missing ones are only listed" if dry else ("missing ones are created" if create else "check only")
    print(f"paths ({mode}{'; local only' if args.offline else ''}):")
    rows = gpaths.check(site["globusiri_site"], create=create, remote=not args.offline, sites_yaml=sites_yaml,
                        dry_run=dry)
    for r in rows:
        print("  " + r.line())
    problems += gpaths.problems(rows)


def _check_facility(site, problems) -> None:
    from .. import facility
    fs = facility.check(site)
    print("\n".join(facility.to_lines(fs)))
    if fs.blocking:
        problems.append((f"facility {fs.verdict}", "wait until `ferret site status` reports up, then retry"))


def _check_tokens(args, globusiri_site: str, problems) -> None:
    """Expiry of each token, then (online) whether the facility accepts them: unexpired is not enough."""
    login = f"globusiri {{kind}} login {globusiri_site}"
    try:
        for kind, target, text, good in auth_cmd.token_lines(globusiri_site):
            print(f"token {kind:5} {target}: {text}")
            if not good:
                problems.append((f"{kind} token", login.format(kind=kind)))
        if args.offline:
            return
        try:
            for kind, check, status, text in auth_cmd.live_token_checks(globusiri_site):
                print(f"live  {kind:5} {check}: {status} {text}")
                if status == "FAIL":
                    problems.append((f"{kind} token rejected by {globusiri_site}",
                                     login.format(kind=kind) + " --force"))
        except ImportError:
            raise
        except Exception as exc:
            print(f"live token check skipped: {type(exc).__name__}: {exc}")
    except ImportError:
        print(f"globusiri not importable ({GLOBUSIRI_INSTALL})")
        problems.append(("globusiri missing", GLOBUSIRI_INSTALL))


def add_parsers(sub) -> None:
    sp = sub.add_parser("vet", aliases=["doctor"],
                        help="check GlobusIRI config, site, paths, facility status and tokens")
    sp.add_argument("--no-status", action="store_true", help="skip the facility status check")
    sp.add_argument("--offline", action="store_true", help="do not ask the facility (tokens, remote paths)")
    sp.add_argument("--no-create", action="store_true", help="report missing GlobusIRI paths, create nothing "
                    "(also FERRET_CREATE_PATHS=0)")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_vet)
