"""ferret command line: sites, job adoption, submission, monitoring, job records, tokens.

    site discover|show|status|paths   (aliases: sniff = site discover, den = site show)   site_cmd
    adopt show|render|submit|batch    (alias: ferry)  your own scripts, unchanged          adopt_cmd
    submit BUNDLE|JOB.yaml            any GlobusIRI job (a bundle dir or a job file)       runs_cmd
    status RUN [--watch]  runs  record RUN  cancel  fetch  retry  resubmit  results  backends   runs_cmd
    auth refresh|status|cron          GlobusIRI tokens, by hand or with cron               auth_cmd
    vet (alias doctor)                is this machine ready to submit to the site?         vet_cmd
    init, config paths|show|outputs|update   where settings live                           config_cmd
    cvmfs alien setup|check|clean|report     upkeep of the shared CVMFS alien cache          cvmfs_cmd

The parser is in parser.py; each module above holds its commands and their options. Exit codes are
ferret.exitcodes.CLI. Projects build on the same library functions (ferret.site, ferret.submit,
ferret.monitor, ferret.record, ferret.discovery, ferret.adopt); HPC_benchmark's `hpcb` is one.
"""
from __future__ import annotations

import os
import sys

from ..exitcodes import CLI
from .common import note
from .config_cmd import prepare_home
from .parser import build_parser, merge_after

EXIT_STALE = CLI.STALE          # kept for callers of 0.4.0 before the split


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    args = merge_after(build_parser().parse_args(argv))   # --site-set is taken after the command too
    args.argv = argv                     # the words as typed: argparse drops a "--" (adopt_cmd.misplaced_options)
    prepare_home(args)
    if args.backend:                     # every module asks ferret.backends, which reads this
        os.environ["FERRET_BACKEND"] = args.backend
    from ..configs import StaleTemplateError
    from ..submit import BackendError, StaleJobError
    try:
        return args.fn(args)
    except (StaleJobError, StaleTemplateError) as exc:   # an older bundle or template copy: nothing done
        note(f"[ferret] {exc}")
        return CLI.STALE
    except BackendError as exc:          # e.g. a refresh token that needs a login: one clear line
        note(f"[ferret] {exc}")
        return CLI.BACKEND
    except ValueError as exc:            # a bad argument, an unknown site, ...
        note(f"[ferret] {exc}")
        return CLI.USAGE


__all__ = ["main", "build_parser", "EXIT_STALE"]
