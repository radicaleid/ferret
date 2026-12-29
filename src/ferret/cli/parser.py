"""The `ferret` argument parser: the global options here, each command group's own in its module."""
from __future__ import annotations

import argparse

from . import (
    adopt_cmd,
    auth_cmd,
    config_cmd,
    cvmfs_cmd,
    e2e_cmd,
    runs_cmd,
    site_cmd,
    vet_cmd,
)

# the command groups, in the order `ferret --help` lists them; each module has add_parsers(sub)
COMMAND_GROUPS = (config_cmd, site_cmd, adopt_cmd, runs_cmd, auth_cmd, vet_cmd, cvmfs_cmd, e2e_cmd)


class UsageError(Exception):
    """Options that do not parse, raised instead of argparse's exit while FerretParser.raise_errors
    is on (main() turns it on for `adopt check`, which reports parse errors as JSON)."""

    def __init__(self, parser: argparse.ArgumentParser, message: str):
        super().__init__(message)
        self.parser, self.message = parser, message


class FerretParser(argparse.ArgumentParser):
    """argparse's parser; its command parsers are of the same class (add_subparsers' default)."""
    raise_errors = False

    def error(self, message):
        if FerretParser.raise_errors:
            raise UsageError(self, message)
        super().error(message)                     # usage and the message on stderr, exit 2


def build_parser() -> argparse.ArgumentParser:
    from ..provenance import describe as build_description
    p = FerretParser(prog="ferret", description="Ferret: site discovery, job adoption, "
                                "submission and monitoring on HPC through GlobusIRI.")
    p.add_argument("--version", action="version", version=build_description())
    p.add_argument("--site", default=None, help="site profile (default $FERRET_SITE, else `site:` in "
                   "configs/defaults, e.g. crux)")
    p.add_argument("--site-file", help="site profile YAML instead of the packaged one")
    p.add_argument("--site-set", action="append", default=[], metavar="KEY=VALUE",
                   help="change a site-profile setting for this command only (dotted key, YAML value; "
                        "repeatable), e.g. --site-set cvmfs.cache.alien.use=test. --set is for GlobusIRI job keys")
    p.add_argument("--globusiri-sites", help="GlobusIRI sites.yaml (default $GLOBUSIRI_WORK_DIR/config/sites.yaml)")
    p.add_argument("--no-globusiri-sites", action="store_true", help="ignore the GlobusIRI site config (then a "
                   "job must name its own project: -A or --set resources.project=...)")
    p.add_argument("--backend", help="what submits and follows jobs: globusiri (default), globuscompute "
                   "(planned); default $FERRET_BACKEND or the site profile's backend:")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="COMMAND")
    for group in COMMAND_GROUPS:
        group.add_parsers(sub)
    _also_after_the_command(sub)
    return p


# Global options that are also taken after the command (`ferret adopt submit --site-set ...`), as
# people type them there; given there, they go to <dest>_after and main() adds them to the global ones.
ALSO_AFTER = {"--site-set": dict(action="append", metavar="KEY=VALUE",
                                 help="the same as the global --site-set (allowed here too)")}


def _also_after_the_command(sub: argparse._SubParsersAction) -> None:
    """Add ALSO_AFTER to every command and subcommand parser (nested groups included)."""
    for parser in set(sub.choices.values()):
        for flag, spec in ALSO_AFTER.items():
            if flag in parser._option_string_actions:          # already there (a parser seen twice)
                continue
            dest = flag.lstrip("-").replace("-", "_") + "_after"
            parser.add_argument(flag, dest=dest, default=argparse.SUPPRESS, **spec)
        for action in parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                _also_after_the_command(action)


def merge_after(args: argparse.Namespace) -> argparse.Namespace:
    """Global options given after the command join the ones given before it, in typed order."""
    for flag in ALSO_AFTER:
        dest = flag.lstrip("-").replace("-", "_")
        later = getattr(args, dest + "_after", None)
        if later:
            setattr(args, dest, list(getattr(args, dest, None) or []) + list(later))
    return args
