"""ferret auth refresh|status|cron: GlobusIRI tokens, by hand or on a schedule."""
from __future__ import annotations

import argparse
import time

from ..exitcodes import CLI
from ..site import load_site
from . import dryrun
from .common import note, site_name

TOKEN_KINDS = ("iri", "https")          # what every job needs; e2e only when it stages with Transfer
CRON_TASKS = ["refresh_iri", "refresh_https", "refresh_e2e", "validate"]


def token_lines(globusiri_site: str):
    """(kind, target, text, ok) for the IRI and HTTPS tokens of a GlobusIRI site."""
    from globusiri import GlobusIRI
    gi = GlobusIRI()
    for kind in TOKEN_KINDS:
        try:
            for tr in gi.token_status(kind, globusiri_site, raise_errors=False):
                if tr.error is not None:
                    yield kind, tr.target, f"ERROR {tr.error}", False
                    continue
                st, exp = tr.result, getattr(tr.result, "expires_at", None)
                left = (exp - time.time()) / 3600 if exp else None
                state = ("expiry unknown" if left is None else f"valid {left:.1f} h" if left > 0
                         else f"EXPIRED {-left:.1f} h ago (ferret auth refresh / submit / status renew it)")
                refresh = "present" if st.refresh_exists else "MISSING (login needed)"
                yield kind, tr.target, f"{state}; refresh token {refresh}", bool(st.refresh_exists)
        except Exception as exc:  # token never created, wrong site, ...
            yield kind, globusiri_site, f"{type(exc).__name__}: {exc}", False


def live_token_checks(globusiri_site: str, kinds=TOKEN_KINDS) -> list[tuple[str, str, str, str]]:
    """Ask the facility whether the tokens work (GlobusIRI validate, live): an unexpired token can
    still be rejected (e.g. NERSC wants a fresh login session). [(kind, check, status, text)]."""
    from globusiri import GlobusIRI
    checks = GlobusIRI().validate([globusiri_site], kinds=list(kinds))
    return [(c.kind, c.check, c.status, c.detail_with_fix) for c in checks]


def globusiri_site_of(args) -> str:
    """--globusiri-site, else the site profile's globusiri_site, else the default one (configs/defaults)."""
    from ..site import default_globusiri_site
    return args.globusiri_site or load_site(site_name(args), args.site_file).get("globusiri_site") \
        or default_globusiri_site()


def cmd_auth_refresh(args):
    from ..submit import BackendError, _globusiri, ensure_tokens
    target = globusiri_site_of(args)
    kinds = args.kinds.split(",")
    if dryrun.wanted(args):
        return _refresh_dry_run(args, target, kinds)
    try:
        for t in ensure_tokens(_globusiri(), target, kinds, min_lifetime=args.min_lifetime):
            left = (t.get("expires_at") or 0) - time.time()
            print(f"{t['kind']:5s} {t.get('target', target)}: {'refreshed' if t.get('refreshed') else 'ok'}; "
                  f"valid for {left / 3600:.1f} h" + (f" ({t['error']})" if t.get("error") else ""))
    except BackendError as exc:
        note(f"[ferret] {exc}")
        return CLI.BACKEND
    if args.offline:
        return CLI.OK
    # an unexpired token can still be refused by the facility: ask it (GlobusIRI validate, live)
    try:
        bad = [c for c in live_token_checks(target, [k for k in kinds if k in TOKEN_KINDS]) if c[2] == "FAIL"]
    except Exception as exc:                     # validation unavailable: report, do not block
        note(f"[ferret] live token check skipped: {type(exc).__name__}: {exc}")
        return CLI.OK
    for kind, check, _, text in bad:
        note(f"[ferret] {kind} token rejected by {target} ({check}): {text}")
    return CLI.BACKEND if bad else CLI.OK


def _refresh_dry_run(args, target: str, kinds: list[str]) -> int:
    """auth refresh --dry-run: each token's expiry as stored, and the rule for which would be renewed."""
    from ..backends.globusiri import client, token_summary
    from ..env import get as setting
    report = dryrun.Report("auth refresh")
    for token in token_summary(client(), target, kinds):
        report.add(f"token {token['kind']}", token["text"])
    life = args.min_lifetime or setting("TOKEN_MIN_LIFETIME", "2h")
    report.add("would renew", f"each token with less than {life} left, from its refresh token (never prompts)")
    return report.print()


def cmd_auth_status(args):
    target = globusiri_site_of(args)
    try:
        ok = True
        for kind, where, text, good in token_lines(target):
            print(f"token {kind:5} {where}: {text}")
            ok &= good
        if not args.offline:
            for kind, check, status, text in live_token_checks(target):
                print(f"live  {kind:5} {check}: {status} {text}")
                ok &= status != "FAIL"
    except ImportError:
        note("globusiri not importable (uv add 'globusiri[panda]')")
        return CLI.FAILED
    return CLI.OK if ok else CLI.FAILED


def _cron_setup(args):
    from .. import token_cron
    kinds = [k for k in (args.kinds or "").split(",") if k] or None
    return token_cron.build(args.profile, dir=args.dir, work_dir=args.work_dir, venv=args.venv,
                            min_lifetime=args.min_lifetime, upload_to_panda=args.upload_to_panda, kinds=kinds,
                            no_validate=args.no_validate, alert_email=args.alert_email, alert_cmd=args.alert_cmd,
                            setup_script=args.setup_script, config=args.config,
                            validate_args=args.validate_args.split() if args.validate_args is not None else None)


def cmd_auth_cron(args):
    """Scheduled token upkeep with the GlobusIRI cron runner (see ferret/token_cron.py)."""
    from .. import token_cron
    try:
        if dryrun.wanted(args):
            return _cron_dry_run(args)
        if args.cron_cmd == "remove":
            token_cron.remove(log=print)
            return CLI.OK
        setup = _cron_setup(args)
        if args.cron_cmd == "show":
            print(token_cron.describe(setup))
        elif args.cron_cmd == "install":
            token_cron.install(setup, force=args.force, schedule=not args.no_schedule, log=print)
            for n in setup.notes:
                print(f"note   : {n}")
            print("check  : ferret auth cron run validate    (then: ferret auth cron status)")
        elif args.cron_cmd == "run":
            return token_cron.run_now(setup, args.task)
        elif args.cron_cmd == "status":
            lines, ok = token_cron.status(setup)
            print("\n".join(lines))
            return CLI.OK if ok else CLI.FAILED
    except token_cron.CronError as exc:
        note(f"[ferret] {exc}")
        return CLI.USAGE
    return CLI.OK


def _cron_dry_run(args) -> int:
    """auth cron install|remove|run --dry-run: the files and crontab change, or the command, without doing it."""
    from .. import token_cron
    report = dryrun.Report(f"auth cron {args.cron_cmd}")
    if args.cron_cmd == "remove":
        current = _read_crontab_for(report)
        report.add("crontab", "would remove the ferret block (files kept)" if token_cron.installed_block(current)
                   else "no ferret block on this node: nothing to remove")
        return report.print()
    setup = _cron_setup(args)
    if args.cron_cmd == "run":
        task_args = ["refresh", args.task.split("_", 1)[1]] if args.task.startswith("refresh_") else ["validate"]
        report.add("would run", f"GLOBUSIRI_CRON_ENV={setup.env_file} {setup.runner} {' '.join(task_args)}")
        return report.print()
    report.add("would write", [f"{setup.runner} (runner, mode 755)",
                               f"{setup.env_file} (mode 600)" + ("" if args.force or not setup.env_file.exists()
                                                                 else ": kept, it exists (--force rewrites it)")])
    if args.no_schedule:
        report.add("schedule", "none (--no-schedule)")
    elif setup.scheduler == "acron":              # as install(): the crontab is never read or written
        report.add("would write", f"{setup.dir / 'acrontab.txt'} (lines to add with `acrontab -e`)")
    else:
        current = _read_crontab_for(report)
        verb = "replace" if token_cron.installed_block(current) else "add"
        report.add("crontab", f"would {verb} the ferret block on {setup.host}:")
        report.add("", token_cron.block(setup).rstrip("\n").splitlines())
    return report.print()


def _read_crontab_for(report) -> str:
    """This node's crontab for a dry run; a crontab that cannot be read fails the report."""
    from .. import token_cron
    try:
        return token_cron.read_crontab()
    except token_cron.CronError as exc:              # e.g. no crontab command on this host
        report.fail(str(exc))
        return ""


def add_parsers(sub) -> None:
    auth = sub.add_parser("auth", help="GlobusIRI tokens: refresh, status, cron")
    a_sub = auth.add_subparsers(dest="auth_cmd", required=True, metavar="ACTION")
    sp = a_sub.add_parser("refresh", help="renew access tokens that expire soon (never prompts)")
    sp.add_argument("--kinds", default=",".join(TOKEN_KINDS), help="token kinds (iri,https; add e2e for Transfer)")
    sp.add_argument("--min-lifetime", help="renew when less is left (default $FERRET_TOKEN_MIN_LIFETIME or 2h)")
    sp.add_argument("--offline", action="store_true", help="skip asking the facility whether the tokens work")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_auth_refresh)
    sp = a_sub.add_parser("status", help="token expiry, and whether the facility accepts them")
    sp.add_argument("--offline", action="store_true", help="expiry only; do not ask the facility")
    sp.set_defaults(fn=cmd_auth_status)
    for sp in (a_sub.choices["refresh"], a_sub.choices["status"]):
        sp.add_argument("--globusiri-site", help="GlobusIRI site key (default: the site profile's globusiri_site)")
    _add_cron(a_sub)


def _add_cron(a_sub) -> None:
    cron = a_sub.add_parser("cron", help="scheduled token upkeep (refresh iri/https/e2e + validate) with cron/acron")
    c_sub = cron.add_subparsers(dest="cron_cmd", required=True, metavar="ACTION")
    helps = {"show": "print the cron.env and schedule install would write (changes nothing)",
             "install": "write the runner and cron.env to --dir and add the schedule (crontab block / acrontab.txt)",
             "status": "files, crontab block on this node, last run of each task, last validate record",
             "run": "run one task now through the installed runner (output in its monthly log)",
             "remove": "remove the ferret block from this node's crontab (files are kept)"}
    for action, text in helps.items():
        sp = c_sub.add_parser(action, help=text)
        sp.set_defaults(fn=cmd_auth_cron)
        if action in ("install", "remove", "run"):
            dryrun.add_args(sp)
        if action == "remove":
            continue
        if action == "run":
            sp.add_argument("task", choices=CRON_TASKS)
        sp.add_argument("--profile", help="host profile in configs/cron/hosts.yaml: improv | lxplus | default "
                                          "(default: chosen from the hostname)")
        sp.add_argument("--dir", help="where the runner and cron.env live (default ~/globusiri_cron)")
        sp.add_argument("--work-dir", help="GlobusIRI WORK_DIR (default: the profile's, else $GLOBUSIRI_WORK_DIR)")
        sp.add_argument("--venv", help="environment whose bin/ has globusiri (default: the one running ferret)")
        sp.add_argument("--min-lifetime", help="refresh when less is left (profile default 6h)")
        sp.add_argument("--upload-to-panda", action=argparse.BooleanOptionalAction, default=None,
                        help="write the PanDA secret (only ONE host may; profile default)")
        sp.add_argument("--kinds", help="token kinds to refresh (default iri,https,e2e)")
        sp.add_argument("--no-validate", action="store_true", help="no scheduled `globusiri validate`")
        sp.add_argument("--validate-args", help='extra validate arguments, e.g. "--panda" (profile default)')
        sp.add_argument("--alert-email", help="mail alerts here (ALERT_CMD = mail -s ...)")
        sp.add_argument("--alert-cmd", help="command that receives the alert text on stdin")
        sp.add_argument("--setup-script", help="file sourced before each run (module load, PanDA client env)")
        sp.add_argument("--config", help="GlobusIRI sites.yaml (default <WORK_DIR>/config/sites.yaml)")
        if action == "install":
            sp.add_argument("--force", action="store_true", help="rewrite an existing cron.env")
            sp.add_argument("--no-schedule", action="store_true", help="write the files only")
