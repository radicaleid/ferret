"""`ferret e2e sync SRC DST`: copy a folder between two sites' storage with Globus Transfer
(the library is ferret.e2e_sync)."""
from __future__ import annotations

from ..exitcodes import CLI
from . import dryrun

SHOW_PAIRS = 5          # how many file pairs a dry run prints
FAILED_STATES = ("failed", "cancelled")   # GlobusIRI run states that end the command with 1


def add_parsers(sub) -> None:
    e2e = sub.add_parser("e2e", help="Globus Transfer between sites' storage (GlobusIRI's e2e)")
    e_sub = e2e.add_subparsers(dest="e2e_cmd", required=True, metavar="ACTION")
    sp = e_sub.add_parser("sync", help="copy a folder from one site to another (never deletes at the destination)")
    sp.add_argument("src", metavar="SRC", help="SITE:/folder to copy from, e.g. crux:/lus/eagle/projects/P/data")
    sp.add_argument("dst", metavar="DST", help="SITE:/folder to copy into, e.g. perlmutter:/global/cfs/cdirs/m/data")
    sp.add_argument("--sync-level", default="size", choices=("exists", "size", "mtime", "checksum"),
                    help="which files to copy: exists = only missing ones; size (default) / mtime / "
                         "checksum = also replace files that differ that way")
    sp.add_argument("--max-files", type=int, default=None, help="refuse folders with more files (default 100000)")
    sp.add_argument("--no-wait", action="store_true",
                    help="submit and return; `ferret status RUN` or `globusiri e2e task ID` follows it")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_sync)


def cmd_sync(args) -> int:
    from .. import e2e_sync as E
    from ..backends.base import BackendError
    from ..backends.globus_common import client, ensure_tokens, token_summary

    g = client()
    try:
        src, dst = E.resolve(g, args.src), E.resolve(g, args.dst)
    except E.SyncError as exc:
        print(f"[ferret] {exc}")
        return CLI.USAGE
    limit = args.max_files or E.DEFAULT_MAX_FILES
    if dryrun.wanted(args):
        return _dry_run(g, E, src, dst, args, limit, token_summary)
    try:
        ensure_tokens(g, dst.gsite, ["e2e"])          # renews a token about to expire; never prompts
        result = E.sync(g, src, dst, sync_level=args.sync_level, wait=not args.no_wait, max_files=limit)
    except E.SyncError as exc:
        print(f"[ferret] {exc}")
        return CLI.USAGE
    except BackendError as exc:
        print(f"[ferret] {exc}")
        return CLI.BACKEND
    except Exception as exc:                          # noqa: BLE001  (GlobusIRI's errors carry the fix)
        print(f"[ferret] the transfer failed: {exc}")
        fix = getattr(exc, "fix", None)
        if fix:
            print(f"  to fix: {fix}")
        return CLI.FAILED
    status = result.get("status") or "submitted"
    print(f"[ferret] {result['files']} file(s); run {result.get('run_id', '?')}: {status}"
          + (f"; Globus task(s) {', '.join(result['task_ids'])}" if result.get("task_ids") else ""))
    if args.no_wait:
        print(f"  follow it: ferret status {result.get('run_id', 'RUN')} --watch")
    return CLI.FAILED if status in FAILED_STATES else CLI.OK


def _dry_run(g, E, src, dst, args, limit, token_summary) -> int:
    """List the source (read only), build the GlobusIRI plan, show the first pairs; submit nothing."""
    report = dryrun.Report("e2e sync")
    report.add("from", str(src))
    report.add("to", str(dst))
    report.add("sync level", f"{args.sync_level} (nothing is deleted at the destination)")
    for t in token_summary(g, dst.gsite, ["e2e"]):
        report.add(f"token {t['kind']}", t["text"])
    try:
        result = E.sync(g, src, dst, sync_level=args.sync_level, dry_run=True, max_files=limit)
    except E.SyncError as exc:
        report.fail(str(exc), CLI.USAGE)
        return report.print()
    except Exception as exc:                          # noqa: BLE001  (a listing refused: say why)
        report.fail(f"cannot list {src}: {exc}", CLI.BACKEND)
        fix = getattr(exc, "fix", None)
        if fix:
            report.add("to fix", fix)
        return report.print()
    report.add("would copy", f"{result['files']} file(s), in one GlobusIRI transfer run")
    shown = [f"{s} -> {d}" for s, d in result["pairs"][:SHOW_PAIRS]]
    if result["files"] > SHOW_PAIRS:
        shown.append(f"... and {result['files'] - SHOW_PAIRS} more")
    report.add("files", shown)
    return report.print()
