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
    sp = e_sub.add_parser("check", help="compare a folder's files at two sites (read only): sizes, absolute paths")
    sp.add_argument("src", metavar="SRC", help="SITE:/folder that was copied from")
    sp.add_argument("dst", metavar="DST", help="SITE:/folder it was copied into")
    sp.add_argument("--max-files", type=int, default=None, help="refuse folders with more files (default 100000)")
    sp.set_defaults(fn=cmd_check)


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
    print(f"[ferret] {result['files']} file(s), {_size(result.get('bytes'))}; run {result.get('run_id', '?')}: {status}")
    for t in result.get("tasks") or []:
        print(f"  Globus task {t['task_id']}: {t['status']}; {t['files']} file(s): {t['copied']} copied, "
              f"{t['skipped']} skipped (already at the destination with the same {args.sync_level})")
    if args.no_wait:
        print(f"  follow it: ferret status {result.get('run_id', 'RUN')} --watch; "
              f"then check: ferret e2e check {args.src} {args.dst}")
        return CLI.FAILED if status in FAILED_STATES else CLI.OK
    bad = print_checks(result.get("checks") or [])
    return CLI.FAILED if status in FAILED_STATES or bad else CLI.OK


def print_checks(checks) -> int:
    """Every source file's copy, by absolute destination path, then a verdict. Returns how many are not OK."""
    bad = [c for c in checks if c.state != "OK"]
    print(f"  check: {len(checks) - len(bad)} of {len(checks)} file(s) at the destination with the source's size")
    for c in checks:
        size = _size(c.dst_size) if c.dst_size is not None else f"(source {_size(c.src_size)})"
        print(f"    {c.state:12s} {c.dst_path}  {size}")
    if bad:
        print(f"[ferret] {len(bad)} file(s) not copied correctly; run the same sync again, or see "
              "`globusiri e2e task ID --failures`")
    return len(bad)


def _size(n) -> str:
    """Bytes for people: 1.2 GB, 340 kB, 12 B."""
    if n is None:
        return "?"
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n} B"


def cmd_check(args) -> int:
    """Compare SRC's files with DST's (read only): every file's absolute destination path and state."""
    from .. import e2e_sync as E
    from ..backends.globus_common import client
    g = client()
    try:
        src, dst = E.resolve(g, args.src), E.resolve(g, args.dst)
        checks = E.compare(g, src, dst, max_files=args.max_files or E.DEFAULT_MAX_FILES)
    except E.SyncError as exc:
        print(f"[ferret] {exc}")
        return CLI.USAGE
    except Exception as exc:                          # noqa: BLE001  (a listing refused: say why)
        print(f"[ferret] cannot list: {exc}")
        fix = getattr(exc, "fix", None)
        if fix:
            print(f"  to fix: {fix}")
        return CLI.BACKEND
    print(f"[ferret] {src} -> {dst}")
    return CLI.FAILED if print_checks(checks) else CLI.OK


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
