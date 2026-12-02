"""What every command module shares: notes on stderr, the site of a command, common options."""
from __future__ import annotations

import argparse
import sys

from ..site import (
    apply_globusiri_sites,
    default_site_name,
    globusiri_sites_path,
    load_site,
)


def note(msg: str) -> None:
    """Notes and progress go to stderr, so stdout stays clean for tables and JSON."""
    print(msg, file=sys.stderr)


def site_name(args) -> str:
    """The site profile of this command: --site, else $FERRET_SITE, else the defaults' site.
    (`ferret status --site` is a filter list under the same name, so a list is not a profile.)"""
    return args.site if isinstance(args.site, str) and args.site else default_site_name()


def apply_site_sets(site: dict, sets: list[str]) -> dict:
    """--site-set KEY=VALUE: a site-profile setting changed for this command only (dotted key, the
    value read as YAML: 'true', '4000', '[a, b]', 'null'). A key that is not in the profile is refused,
    so a typo cannot pass silently."""
    import yaml
    for item in sets:
        key, sep, raw = item.partition("=")
        if not sep or not key.strip():
            raise SystemExit(f"ferret: --site-set {item!r}: use KEY=VALUE (e.g. cvmfs.cache.mode=task)")
        parts, node = key.strip().split("."), site
        for p in parts[:-1]:
            if not isinstance(node.get(p), dict):
                raise SystemExit(f"ferret: --site-set {key}: the profile has no section {p!r} there")
            node = node[p]
        if parts[-1] not in node:
            raise SystemExit(f"ferret: --site-set {key}: no such setting in the site profile "
                             f"(have: {', '.join(sorted(node))})")
        node[parts[-1]] = yaml.safe_load(raw) if raw.strip() else None
        site.setdefault("_site_sets", []).append(f"{key.strip()}={raw}")
    if sets:                                       # said even for quiet commands: the profile was changed
        note(f"[ferret] site settings for this command: {', '.join(site['_site_sets'])}")
    return site


def site_for(args, quiet: bool = False, name: str | None = None) -> dict:
    """Site profile (`name`, else this command's) overlaid with the GlobusIRI sites.yaml that
    `globusiri submit` will use, unless --no-globusiri-sites."""
    site = load_site(name or site_name(args), args.site_file)
    site = apply_site_sets(site, getattr(args, "site_set", None) or [])
    if args.no_globusiri_sites:
        return site
    site = apply_globusiri_sites(site, globusiri_sites_path(args.globusiri_sites))
    g = site["_globusiri"]
    if not quiet:
        if g["error"]:
            note(f"[ferret] note: {g['error']}; no project, run area or status API from GlobusIRI")
        else:
            note(f"[ferret] GlobusIRI sites: {g['sites_yaml']} -> {'; '.join(g['applied'])}")
    return site


def json_arg(sp) -> None:
    sp.add_argument("--json", action="store_true", help="machine-readable output")


def keep_retrying_args(sp) -> None:
    """--keep-retrying, and --no-retry / --max-attempts N, for the commands that submit."""
    sp.add_argument("--keep-retrying", action="store_true", help="let the backend retry the submit even "
                    "when the facility refuses it for good (no allocation, wrong queue...); by default "
                    "Ferret stops those at once")
    retry = sp.add_mutually_exclusive_group()
    retry.add_argument("--no-retry", dest="max_attempts", action="store_const", const=1, help="the run "
                       "fails at its first failed step (GlobusIRI --max-attempts 1); for all jobs: "
                       "FERRET_MAX_ATTEMPTS=1")
    retry.add_argument("--max-attempts", dest="max_attempts", type=int, metavar="N", help="failed passes "
                       "in a row before the backend gives up (GlobusIRI default 5)")


def is_glob(patterns) -> bool:
    """Whether any of the run names given is a glob ('test_*'): such picks ask before acting."""
    return any(ch in "".join(patterns or []) for ch in "*?[")


class SetupAction(argparse.Action):
    """--setup CMD and --setup-script FILE into one ordered list of SetupSteps."""

    def __call__(self, parser, namespace, value, option_string=None):
        from ..adopt.setup import SetupStep
        steps = list(getattr(namespace, self.dest, None) or [])
        steps.append(SetupStep("script" if option_string == "--setup-script" else "command", value))
        setattr(namespace, self.dest, steps)
