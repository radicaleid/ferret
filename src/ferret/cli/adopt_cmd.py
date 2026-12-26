"""ferret adopt show|render|submit|check|batch (alias ferry): your own scripts, unchanged, as GlobusIRI jobs."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from ..exitcodes import CLI
from .common import SetupAction, keep_retrying_args, note, site_for


def misplaced_options(args) -> list[str]:
    """Ferret's own options typed after SCRIPT: they go to the script, not to Ferret, so the job would
    run without them (Perlmutter 2026-12-01: --set, --record and --setup after the script path; one
    node, one task, no asetup). Words after a "--" that follows SCRIPT are meant for the script."""
    own = set(getattr(args, "ferret_options", ()))
    words = list(args.script_args or [])
    typed = getattr(args, "argv", None) or []
    if args.script in typed:
        after = typed[typed.index(args.script) + 1:]
        if after[:1] == ["--"]:
            return []
    return [w for w in words if w.split("=", 1)[0] in own]


def plan(args):
    """Capture/read the submissions of args.script, build their GlobusIRI jobs and describe them."""
    from .. import adopt
    from ..adopt.from_args import plan_from_args
    if wrong := misplaced_options(args):
        raise ValueError(
            f"{' '.join(wrong)} come{'s' if len(wrong) == 1 else ''} after the script, so "
            f"{'it goes' if len(wrong) == 1 else 'they go'} to the script, not to Ferret. Put Ferret's options "
            f"before SCRIPT; if the script itself takes these, write `SCRIPT -- ARGS`")
    jobs, output = plan_from_args(args, site_for(args, quiet=True))
    if output.strip() and args.verbose:
        note("[ferret] the script's own output:\n" + output.rstrip())
    for j in jobs:
        print("\n".join(adopt.describe(j)))
    return adopt, jobs


def write_bundles(args, adopt, jobs) -> list[Path]:
    """Write each job's bundle to <bundles>/<site>/<run name> (-o DIR replaces <bundles>)."""
    from ..env import bundle_dir, bundles_root
    root = Path(args.out) if args.out else bundles_root()
    profile = site_for(args, quiet=True).get("profile")
    invocation = {"argv": list(sys.argv), "cwd": os.getcwd()}     # how to render these bundles again
    out = []
    for j in jobs:
        out.append(adopt.write(j, bundle_dir(profile, j.run_name, root), invocation))
        print(f"bundle  : {out[-1]}")
    return out


def report_submit(res: dict) -> bool:
    """The lines after a submit (what failed and how to fix it, or how to follow the run); True if it failed."""
    if res.get("failed_steps") is not None:
        note(f"[ferret] run {res['run_id']} {res.get('status')}: {res.get('message')}")
        for fix in res.get("fix") or []:                   # e.g. the login a rejected token needs
            note(f"[ferret] to fix: {fix}   (then submit again)")
        return True
    if res.get("run_id") and not res.get("dry_run"):
        note(f"[ferret] follow with: ferret status {res['run_id']} --watch")
    return False


def cmd_adopt_batch(args):
    """Print (or write) the site's ready-made batch script used for plain scripts."""
    from ..adopt import batch
    text = batch.render(site_for(args, quiet=True), args.preset or None)
    if args.out:
        Path(args.out).write_text(text)
        Path(args.out).chmod(0o755)
        note(f"[ferret] wrote {args.out}; use it with: ferret adopt submit --batch {args.out} <script>")
    else:
        print(text, end="")
    return CLI.OK


def cmd_adopt_show(args):
    plan(args)
    return CLI.OK


def cmd_adopt_render(args):
    adopt, jobs = plan(args)
    for b in write_bundles(args, adopt, jobs):
        print(f"submit  : ferret submit {b}")
    return CLI.OK


def cmd_adopt_submit(args):
    from ..submit import submit
    adopt, jobs = plan(args)
    if any(j.request.warnings for j in jobs) and not (args.yes or args.dry_run):
        note("[ferret] warnings above; read them, then add --yes to submit anyway")
        return CLI.WARNINGS
    rc = CLI.OK
    for b in write_bundles(args, adopt, jobs):
        res = submit(b, run_id=args.run_id if len(jobs) == 1 else None, validate=not args.no_validate,
                     dry_run=args.dry_run, keep_retrying=args.keep_retrying, max_attempts=args.max_attempts)
        print(json.dumps(res, indent=2, default=str))
        if report_submit({**res, "dry_run": args.dry_run}):
            rc = CLI.SUBMIT_FAILED
    return rc


def cmd_adopt_check(args):
    """The options of `adopt submit`, parsed and resolved, as JSON; nothing written or submitted."""
    from ..adopt.check import add_error, check, exit_code
    report = check(args, lambda: site_for(args, quiet=True))
    if wrong := misplaced_options(args):          # as submit refuses them, check reports them
        add_error(report, f"{' '.join(wrong)} after the script go to the script, not to Ferret; put "
                          "Ferret's options before SCRIPT, or write `SCRIPT -- ARGS`")
    print(json.dumps(report, indent=2, default=str))
    return exit_code(report)


def add_parsers(sub) -> None:
    adopt = sub.add_parser("adopt", aliases=["ferry"], help="submit the jobs your own sbatch/qsub script "
                           "submits, unchanged, through GlobusIRI")
    ad_sub = adopt.add_subparsers(dest="adopt_cmd", required=True, metavar="ACTION")
    sp = ad_sub.add_parser("batch", help="print the site's ready-made batch script for plain scripts "
                           "(-o FILE to keep an editable copy)")
    sp.add_argument("-o", "--out", help="write it here instead of printing")
    sp.add_argument("--preset", action="append", default=[], metavar="NAME", help="environment preset(s)")
    sp.set_defaults(fn=cmd_adopt_batch)
    for action, fn, text in (("show", cmd_adopt_show, "run the script with sbatch/qsub stand-ins; list its jobs"),
                             ("render", cmd_adopt_render, "write one GlobusIRI bundle per job"),
                             ("submit", cmd_adopt_submit, "render, then submit every job"),
                             ("check", cmd_adopt_check, ("parse and resolve the options of `adopt submit` and "
                              "print them as JSON (with SCRIPT: its jobs too); writes nothing, no GlobusIRI"))):
        sp = ad_sub.add_parser(action, help=text, description="Options go before SCRIPT; everything after "
                               "SCRIPT is passed to it.")
        _job_options(sp)
        if action != "show":
            sp.add_argument("-o", "--out", help="bundles root (default $FERRET_BUNDLE_DIR); one dir per job")
            sp.add_argument("--record", action="store_true", help="the whole job record (scheduler, "
                            "environment, nodes, software, container, storage, timeline) = --output level=full")
        if action in ("submit", "check"):         # check takes exactly what submit takes
            sp.add_argument("--dry-run", action="store_true", help="GlobusIRI job_submit --dry-run")
            sp.add_argument("--run-id", help="with one job: default <run name>-<UTC stamp>")
            sp.add_argument("--no-validate", action="store_true", help="skip GlobusIRI's pre-submit validation")
            sp.add_argument("-y", "--yes", action="store_true", help="submit even when there are warnings")
            keep_retrying_args(sp)
        sp.add_argument("script", nargs="?" if action == "check" else None,
                        help="your submit script (or a batch script with #SBATCH/#PBS lines)"
                        + ("; optional for check: without it, only the options are resolved" if action == "check" else ""))
        sp.add_argument("script_args", nargs=argparse.REMAINDER, help="its arguments (after `--` when "
                        "they look like Ferret's options)")
        # Ferret's own option names, to catch them typed after SCRIPT (misplaced_options)
        sp.set_defaults(fn=fn, ferret_options=tuple(o for a in sp._actions for o in a.option_strings))


def _job_options(sp) -> None:
    """The options of adopt show|render|submit that shape the jobs (adopt.from_args reads them)."""
    sp.add_argument("--map", action="append", default=[], metavar="LOCAL=REMOTE",
                    help="a local path and where the same files are on the facility (repeatable)")
    sp.add_argument("--upload", nargs="?", const="", default=None, metavar="DIR",
                    help="send DIR's files with the job (default: the script's directory); DIR's path "
                         "becomes the run directory")
    sp.add_argument("--cwd", help="directory to run the script in (default: its own)")
    sp.add_argument("--mode", choices=("auto", "capture", "direct", "payload"), default="auto",
                    help="auto: #SBATCH/#PBS lines -> a batch script (direct); calls sbatch/qsub -> run "
                         "here and capture them; neither -> a plain script (payload), submitted through "
                         "the site's batch script. Only capture runs the script on this machine")
    sp.add_argument("--preset", action="append", default=[], metavar="NAME",
                    help="environment preset for plain scripts (repeatable; 'none' for none; default "
                         "$FERRET_PRESETS or the site's default_presets, e.g. atlas)")
    sp.add_argument("--output", action="append", default=[], metavar="NAME=VALUE",
                    help="what Ferret writes for this job: level=minimal|standard|full, or one item "
                    "on/off (log.stamp=off, record.nodes=on, scratch.keep=always, ...); repeatable. "
                    "`ferret config outputs` lists them")
    sp.add_argument("--no-label", action="store_true", help="leave the job's output lines as they are "
                    "(= --output log.stamp=off)")
    sp.add_argument("--batch", metavar="FILE", help="your own batch script for a plain script (default: "
                    "the site's, see `ferret adopt batch`)")
    sp.add_argument("--only", metavar="N[,N]", help="only these submissions (1-based, in order)")
    sp.add_argument("--container", metavar="IMAGE", help="the image to run the job in: el9, centos7, a "
                    "registry URI, a .sif path, or none. Plain scripts with the atlas preset always run in one "
                    "(el9 by default; on Perlmutter through ALRB's setupATLAS -c); other jobs only with this")
    sp.add_argument("--no-results", action="store_true", help="do not bring back the files the job "
                    "writes (= --output results=off)")
    sp.add_argument("--results-max-file-mb", type=int, metavar="MB", help="files bigger than this stay on "
                    "the facility, listed in results_manifest.txt (default 500, or the site's results.max_file_mb)")
    sp.add_argument("--results-max-total-mb", type=int, metavar="MB", help="at most this much in results.tgz "
                    "(default 5000); the smallest files go in first")
    sp.add_argument("--results-exclude", action="append", default=[], metavar="GLOB", help="leave out "
                    "matching files (path or name, e.g. '*.pool.root'); repeatable")
    sp.add_argument("--setup", action=SetupAction, dest="setup", default=[], metavar="CMD",
                    help="commands to run before your script, where it runs (inside the container), in "
                    "the shell that then starts it; ';' and '&&' split them into lines, so an alias works "
                    "on the next part: --setup 'setupATLAS -q; asetup Athena,main,latest'; repeatable")
    sp.add_argument("--setup-script", action=SetupAction, dest="setup", metavar="FILE",
                    help="a script sent with the job and sourced there before your script (same place "
                    "and shell as --setup; both run in the order given); repeatable")
    sp.add_argument("--interpreter", metavar="CMD", help="how to start the script, e.g. 'python3 -u' "
                    "(default: its #! line, else by extension: .py python3, .pl perl, .R Rscript, else bash)")
    sp.add_argument("--swtype", metavar="RUNTIME", help="container runtime for ALRB's setupATLAS -c "
                    "(apptainer, podman, shifter); default from the site profile")
    sp.add_argument("--bind", action="append", default=[], metavar="SRC[:DST]", help="with --container")
    sp.add_argument("--container-exe", help="apptainer/singularity to use (default: the site's "
                    "apptainer_paths, then PATH)")
    sp.add_argument("--stageout", action="append", default=[], metavar="FILE",
                    help="file in the run directory to download at the end (repeatable)")
    sp.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="GlobusIRI job key, e.g. resources.queue=debug resources.walltime=30m")
    sp.add_argument("--stop-before", metavar="DURATION", help="stop the tasks this long before the walltime "
                    "ends, to leave time for the record and archives: 10m, 300s, 5%% of the walltime, 0 = off "
                    "(default: defaults.yaml walltime_stop)")
    sp.add_argument("--stop-signal", metavar="NAME", help="the signal that stops them: TERM (default, as the "
                    "PanDA pilot), INT, USR1, ... (then SIGKILL after walltime_stop.grace)")
    sp.add_argument("-v", "--verbose", action="store_true", help="print the script's own output")
