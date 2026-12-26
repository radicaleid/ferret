"""ferret init, ferret config paths|show|outputs|update: where settings live and what they add up to."""
from __future__ import annotations

from .. import configs
from ..exitcodes import CLI
from ..site import globusiri_sites_path
from . import dryrun
from .common import note


def cmd_init(args):
    """Copy the package's configs/ and templates/ into $FERRET_HOME (kept when there); with
    --migrate-old-state, also copy pre-0.4.0 discovered overrides from ~/.ferret."""
    dry = dryrun.wanted(args)
    lines = configs.ensure_home(say=lambda _line: None, dry_run=dry)
    if args.migrate_old_state:
        lines += configs.migrate_old_state(dry_run=dry) or [f"nothing to copy from {configs.OLD_STATE_DIR}"]
    elif configs.old_state_files():
        lines.append(f"{configs.OLD_STATE_DIR} holds discovered overrides from before 0.4.0; "
                     "`ferret init --migrate-old-state` copies them here")
    if dry:
        report = dryrun.Report("init")
        report.add("plan", lines)
        return report.print()
    for line in lines:
        print(line)
    print(f"your changes go in {configs.user_dir() / configs.USER_CONFIG} (only what differs)")
    return CLI.OK


def cmd_config_paths(args):
    """Each place settings come from, in the order they apply."""
    print(f"FERRET_HOME   {configs.home()}   ({configs.home_reason()})")
    print("layers, later wins:")
    for kind in configs.KINDS:
        dirs = configs.kind_dirs(kind)
        print(f"  {kind:<10} " + "  >  ".join(f"{d}{'' if d.is_dir() else ' (none)'}" for d in dirs))
    print(f"  discovered {configs.discovered_dir()}  (sites only)")
    user_config = configs.user_dir() / configs.USER_CONFIG
    print(f"  your changes {user_config}{'' if user_config.is_file() else ' (none yet)'}")
    print(f"  GlobusIRI  {globusiri_sites_path(args.globusiri_sites) or '(no sites.yaml found)'}  (sites only)")
    print("templates     " + "  >  ".join(str(d) for d in configs.templates_dirs()))
    return CLI.OK


def cmd_config_show(args):
    """The merged settings of KIND[/NAME], and the files they came from."""
    import yaml
    kind, _, name = args.what.partition("/")
    if kind not in configs.KINDS:
        raise ValueError(f"unknown kind '{kind}' (known: {', '.join(configs.KINDS)})")
    names = [name] if name else sorted(configs.files(kind))
    if not names:
        print(f"no {kind} settings in any layer")
    for n in names:
        data, sources = _merged(kind, n, args)
        print(f"# {kind}/{n}, from (later wins):")
        for src in sources:
            print(f"#   {src}")
        print(yaml.safe_dump(data, sort_keys=False, default_flow_style=False).rstrip())
        print()
    return CLI.OK


def _merged(kind: str, name: str, args) -> tuple[dict, list[str]]:
    """(settings without Ferret's _keys, the files and layers they came from, lowest first)."""
    if kind == "sites":
        from ..site import load
        data = load(name, globusiri_sites=args.globusiri_sites, use_globusiri=not args.no_globusiri_sites)
        applied = (data.get("_globusiri") or {}).get("applied") or []
        sources = data.pop("_layers", []) + ([f"GlobusIRI {data['_globusiri']['sites_yaml']}: "
                                              + ", ".join(applied)] if applied else [])
    else:
        data = configs.load(kind, name)
        sources = data.pop("_layers", [])
    return {k: v for k, v in data.items() if not k.startswith("_")}, sources


def cmd_config_outputs(args):
    """Every output item: on/off for a run with these --output items, where it is written, and why."""
    from .. import outputs as O
    out = O.resolve(list(args.output or []))
    print(f"level {out['_level']}  (levels: minimal, standard, full; --output level=...)")
    for name, info in O.catalog().items():
        value = out.get(name)
        shown = "on" if value is True else "off" if value is False else str(value)
        print(f"  {name:<17} {shown:<10} {info.get('where', ''):<9} {info.get('what', '')}")
        print(f"  {'':<17} {'':<10} {'':<9} from {out['_source'].get(name, '?')}")
    return CLI.OK


def cmd_config_update(args):
    """Bring the copies in $FERRET_HOME up to date with the installed Ferret."""
    lines = configs.update(dry_run=dryrun.wanted(args)) or ["everything is up to date"]
    if dryrun.wanted(args):
        report = dryrun.Report("config update")
        report.add("plan", lines)
        return report.print()
    for line in lines:
        print(line)
    return CLI.OK


def prepare_home(args) -> None:
    """Before every command: the copies in $FERRET_HOME exist, and the package's changes are reported.
    In a dry run nothing is copied (settings are then read from the package's own files)."""
    if getattr(args, "fn", None) is cmd_init:
        return
    quiet = getattr(args, "silent", False)          # --silent prints only its log path: notices wait
    say = (lambda _line: None) if quiet else configs.notice
    try:
        if dryrun.wanted(args):                      # nothing copied; `ferret init --dry-run` lists it
            configs.ensure_home(say=lambda _line: None, dry_run=True)
        else:
            configs.ensure_home(say=say)
        configs.check_copies(say=say)
    except OSError as exc:                           # a read-only install: work from the package's files
        note(f"[ferret] could not prepare the Ferret folder: {exc}")


def add_parsers(sub) -> None:
    sp = sub.add_parser("init", help="copy the package's configs/ and templates/ into $FERRET_HOME (kept when there)")
    sp.add_argument("--migrate-old-state", action="store_true", help="also copy discovered site overrides "
                    "left in ~/.ferret by Ferret before 0.4.0 (never replaces a file; the originals stay)")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_init)
    cfg = sub.add_parser("config", help="where settings come from, the merged result, updates")
    cfg_sub = cfg.add_subparsers(dest="config_cmd", required=True, metavar="ACTION")
    sp = cfg_sub.add_parser("paths", help="$FERRET_HOME and every settings layer, in the order they apply")
    sp.set_defaults(fn=cmd_config_paths)
    sp = cfg_sub.add_parser("show", help="merged settings of KIND[/NAME] (sites/crux, presets, ...) and their files")
    sp.add_argument("what", help=f"{', '.join(configs.KINDS)}; /NAME for one file")
    sp.set_defaults(fn=cmd_config_show)
    sp = cfg_sub.add_parser("outputs", help="what Ferret writes for a run: every item, on or off, and why")
    sp.add_argument("--output", action="append", default=[], metavar="NAME=VALUE",
                    help="as for adopt: level=... or an item, to see the result")
    sp.set_defaults(fn=cmd_config_outputs)
    sp = cfg_sub.add_parser("update", help="bring the copies in $FERRET_HOME up to date: unedited files are "
                            "replaced, edited ones get <file>.new beside them")
    dryrun.add_args(sp)
    sp.set_defaults(fn=cmd_config_update)
