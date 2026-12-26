"""`ferret adopt` options -> jobs, without printing: shared by the command line and `ferret resubmit`
(which parses a saved `ferret adopt ...` command again and renders it with new settings).

`args` is the namespace argparse makes for `adopt show|render|submit` (ferret.cli.adopt_cmd); only
the option names are relied on here.
"""
from __future__ import annotations

from pathlib import Path

from .. import outputs as O


def outputs_from_args(args) -> dict:
    """What the job writes: configs/outputs (+ user/config.yaml), the older switches (--record,
    --no-label, --no-results), then --output items in order."""
    return O.resolve(O.shortcuts(record=getattr(args, "record", False), no_label=args.no_label,
                                 no_results=args.no_results) + list(args.output or []))


def placement_from_args(args):
    """--map LOCAL=REMOTE and --upload [DIR] (no DIR: the script's own folder)."""
    from . import Placement
    bad = [m for m in args.map if "=" not in m]
    if bad:
        raise ValueError(f"--map needs LOCAL=REMOTE, got {', '.join(bad)}")
    if args.upload is None:
        upload_dir = None
    elif args.upload == "":
        upload_dir = Path(args.script).expanduser().resolve().parent
    else:
        upload_dir = Path(args.upload).expanduser().resolve()
    return Placement(maps=[tuple(m.split("=", 1)) for m in args.map], upload_dir=upload_dir)


def container_from_args(args):
    """--container, --bind, --container-exe, --swtype, --setup/--setup-script, --interpreter; None when
    none of them is given (the site and preset decide)."""
    from . import Container
    if not (args.container or args.swtype or args.setup or args.interpreter):
        return None
    return Container(args.container or "", args.bind, args.container_exe, args.swtype, args.setup, args.interpreter)


def plan_from_args(args, site: dict):
    """Capture or read the submissions of args.script and build their GlobusIRI jobs for `site`.
    Returns (jobs, the script's own output)."""
    from . import plan
    only = [int(x) for x in args.only.split(",")] if args.only else None
    return plan(args.script, args.script_args, site, cwd=args.cwd, placement=placement_from_args(args),
                container=container_from_args(args), stageout=args.stageout, sets=args.set, only=only,
                mode=args.mode, batch_file=args.batch, presets=args.preset or None,
                outputs=outputs_from_args(args),
                results={"max_file_mb": args.results_max_file_mb, "max_total_mb": args.results_max_total_mb,
                         "exclude": args.results_exclude or None},
                stop=stop_from_args(args), payload_exit=payload_exit_from_args(args, site))


def payload_exit_from_args(args, site: dict) -> dict:
    """--payload-exit / --payload-exit-file over the site profile's payload: block (ferret.payload_exit)."""
    from ..payload_exit import resolve
    return resolve(getattr(args, "payload_exit", None), getattr(args, "payload_exit_file", None), site)


def stop_from_args(args) -> dict:
    """--stop-before / --stop-signal as changes to defaults.yaml walltime_stop. A --stop-before given
    for the job is taken as it is (not capped by walltime_stop.at_most)."""
    before = getattr(args, "stop_before", None)
    return {"before": before, "at_most": "100%" if before is not None else None,
            "signal": getattr(args, "stop_signal", None)}
