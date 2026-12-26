"""Where Ferret's settings live, and how they are layered.

Ferret ships its settings in the package (src/ferret/configs/<kind>/) and its job-script templates
(src/ferret/templates/). The first time `ferret` runs (or `ferret init`), both are copied into the
Ferret folder, $FERRET_HOME, where they can be read and edited:

    $FERRET_HOME/                 default: <project folder>/ferret_local (see home())
        configs/<kind>/           copied from the package; never overwritten
        templates/                copied from the package; never overwritten
        user/config.yaml          your changes only: <kind>: <file name>: <settings> (see user_settings())
        user/discovered/<site>.yaml   written by `ferret site discover`
        logs/                     watch logs
        discovery/                discovery job bundles
        .copied_from              Ferret version and a checksum of each copied file

Every run compares the copies with the installed package and warns about each file the package has
changed since it was copied (check_copies()); `ferret config update` brings in the files you have
not edited and writes <file>.new beside the ones you have (update()).

Templates are code: they must match the Python that renders them (the job format). So a template
copy you never edited, which the installed package has changed since, is not used: writing a job
stops with StaleTemplateError until `ferret config update` (check_templates()). A copy you have
edited is still used, with the warning.

Layers, later wins (sites also get user/discovered/ and the GlobusIRI site config, see site.py):
    1. $FERRET_HOME/configs/<kind>/      (the package's configs/<kind>/ until the copy exists)
    2. each folder on $FERRET_CONFIG_PATH, as <folder>/<kind>/   (projects, e.g. HPC_benchmark)
    3. $FERRET_HOME/user/config.yaml, section <kind>
Everything here runs on the machine where you use `ferret`; jobs on the facility never read it.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

import yaml

from .env import get as setting

KINDS = ("sites", "presets", "outputs", "resources", "errors", "cron", "defaults")   # configs/<kind>/
COPIED = ("configs", "templates")                 # what the first run copies into $FERRET_HOME
HOME_DIR_NAME = "ferret_local"                    # $FERRET_HOME default: <project folder>/ferret_local
MANIFEST = ".copied_from"                         # version + checksums of the copied files
USER_DIR = "user"
USER_CONFIG = "config.yaml"
DISCOVERED_DIR = "discovered"
OLD_STATE_DIR = Path.home() / ".ferret"           # where discovered overrides lived before 0.4.0 (read only)

_notes_given: set[str] = set()                    # each notice once per process


# ======================================================================== where things are

def package_dir() -> Path:
    return Path(__file__).resolve().parent


def project_folder() -> tuple[Path, str]:
    """The project folder Ferret was installed into, and how it was found:
    a source checkout or editable install -> the folder with pyproject.toml above the package;
    an installed package in a virtual environment -> the folder that holds the environment;
    anything else -> your home folder."""
    pkg = package_dir()
    if "site-packages" not in pkg.parts and "dist-packages" not in pkg.parts:
        for parent in pkg.parents:
            if (parent / "pyproject.toml").is_file():
                return parent, "source checkout (pyproject.toml)"
    if sys.prefix != sys.base_prefix:
        return Path(sys.prefix).resolve().parent, f"folder holding the virtual environment {sys.prefix}"
    return Path.home(), "no project folder found (not a checkout, not in a virtual environment)"


def home() -> Path:
    """$FERRET_HOME, else <project folder>/ferret_local."""
    explicit = setting("HOME")
    return Path(explicit).expanduser().resolve() if explicit else project_folder()[0] / HOME_DIR_NAME


def home_reason() -> str:
    return "$FERRET_HOME" if setting("HOME") else f"<project folder>/{HOME_DIR_NAME}; {project_folder()[1]}"


def user_dir() -> Path:
    return home() / USER_DIR


def discovered_dir() -> Path:
    return user_dir() / DISCOVERED_DIR


def logs_dir() -> Path:
    return home() / "logs"


def discovery_dir() -> Path:
    return home() / "discovery"


def templates_dirs() -> list[Path]:
    """Where templates are looked up: the copy in $FERRET_HOME first, then the package's.
    Callers that render call check_templates() first (templating.env and template_path do)."""
    return [d for d in (home() / "templates", package_dir() / "templates") if d.is_dir()]


def template_path(name: str) -> Path:
    check_templates()
    return next((d / name for d in templates_dirs() if (d / name).is_file()), package_dir() / "templates" / name)


# ======================================================================== layers

def config_path_dirs() -> list[Path]:
    """Folders on $FERRET_CONFIG_PATH (colon separated), each laid out like configs/."""
    return [Path(p).expanduser() for p in (setting("CONFIG_PATH", "") or "").split(":") if p]


def kind_dirs(kind: str) -> list[Path]:
    """configs/<kind>/ folders, lowest layer first: the $FERRET_HOME copy (else the package's), then
    $FERRET_CONFIG_PATH."""
    copied = home() / "configs" / kind
    base = copied if copied.is_dir() else package_dir() / "configs" / kind
    return [base] + [d / kind for d in config_path_dirs()]


def files(kind: str) -> dict[str, list[Path]]:
    """name -> the files that define it, lowest layer first."""
    found: dict[str, list[Path]] = {}
    for d in kind_dirs(kind):
        for f in sorted(d.glob("*.yaml")) if d.is_dir() else []:
            found.setdefault(f.stem, []).append(f)
    return found


def user_settings() -> dict:
    """$FERRET_HOME/user/config.yaml: only what you change, by kind and file name, e.g.
        sites:   {crux: {batch: {keep_scratch: always}}}
        presets: {atlas: {env: {FRONTIER_SERVER: ...}}}
        outputs: {level: minimal}       (a kind with one file of its own name takes it directly)"""
    path = user_dir() / USER_CONFIG
    if not path.is_file():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected a mapping of kind -> settings")
    unknown = sorted(set(data) - set(KINDS))
    if unknown:
        raise ValueError(f"{path}: unknown section(s) {', '.join(unknown)} (known: {', '.join(KINDS)})")
    return data


def user_changes(kind: str, name: str) -> dict:
    section = user_settings().get(kind) or {}
    if kind == name:                       # outputs/outputs.yaml: `outputs: {level: ...}`
        return section
    return section.get(name) or {}


def deep_merge(a: dict, b: dict) -> dict:
    out = dict(a)
    for k, v in (b or {}).items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load(kind: str, name: str, *, required: bool = True) -> dict:
    """configs/<kind>/<name>.yaml through every layer, plus user/config.yaml. `_layers` lists the
    files used, in order."""
    layers = files(kind).get(name, [])
    if not layers and required:
        raise ValueError(f"no {kind} named '{name}' (have: {', '.join(sorted(files(kind))) or 'none'})")
    data: dict = {}
    for f in layers:
        data = deep_merge(data, yaml.safe_load(f.read_text()) or {})
    changes = user_changes(kind, name)
    used = [str(f) for f in layers]
    if changes:
        data = deep_merge(data, changes)
        used.append(f"{user_dir() / USER_CONFIG} ({kind}{'' if kind == name else '.' + name})")
    data["_layers"] = used
    return data


# ======================================================================== the copies in $FERRET_HOME

def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _package_files() -> dict[str, Path]:
    """relative path ('configs/sites/crux.yaml') -> package file, for everything that is copied."""
    out = {}
    for top in COPIED:
        root = package_dir() / top
        for f in sorted(root.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                out[f"{top}/{f.relative_to(root).as_posix()}"] = f
    return out


def _read_manifest(root: Path) -> dict:
    try:
        return json.loads((root / MANIFEST).read_text())
    except (OSError, ValueError):
        return {"version": None, "files": {}}


def _write_manifest(root: Path, recorded: dict[str, str]) -> None:
    from . import __version__
    (root / MANIFEST).write_text(json.dumps({"version": __version__, "files": dict(sorted(recorded.items()))},
                                            indent=1) + "\n")


def notice(text: str) -> None:
    if text not in _notes_given:
        _notes_given.add(text)
        print(f"ferret: {text}", file=sys.stderr)


def ensure_home(say=notice, dry_run: bool = False) -> list[str]:
    """Copy configs/ and templates/ into $FERRET_HOME where they are missing.

    A folder that is already there is kept as it is. Returns what was done (or, with dry_run, what
    would be done), one line each; each line is also passed to `say`.
    Side effects: creates $FERRET_HOME/{configs,templates,user/discovered} and the manifest, unless
    dry_run. Files outside $FERRET_HOME are never touched (see migrate_old_state for ~/.ferret).
    """
    root = home()
    done = []
    manifest = _read_manifest(root)
    recorded = dict(manifest.get("files") or {})
    package = _package_files()
    for top in COPIED:
        target = root / top
        if target.exists():
            done.append(f"{target} exists: kept")
            continue
        if dry_run:
            done.append(f"would copy the package's {top}/ to {target}")
            continue
        shutil.copytree(package_dir() / top, target, ignore=shutil.ignore_patterns("__pycache__"))
        recorded.update({rel: _sha(f) for rel, f in package.items() if rel.startswith(top + "/")})
        hint = f"put your changes in {user_dir() / USER_CONFIG}" if top == "configs" else "edit them there"
        done.append(f"copied the package's {top}/ to {target} ({hint})")
    if dry_run:
        if not discovered_dir().is_dir():
            done.append(f"would create {discovered_dir()}")
    else:
        if any(line.startswith("copied") for line in done):
            _write_manifest(root, recorded)
        discovered_dir().mkdir(parents=True, exist_ok=True)
    for line in done:
        if not line.endswith(": kept"):          # nothing new to say about folders that were there
            say(line)
    if old_state_files():                         # said by every command until copied (or the folder goes)
        say(f"{OLD_STATE_DIR} holds discovered site overrides from before 0.4.0, no longer read: "
            "`ferret init --migrate-old-state` copies them into $FERRET_HOME")
    return done


def old_state_files() -> list[tuple[Path, Path]]:
    """Discovered overrides left by Ferret before 0.4.0: [(~/.ferret/site_discovered.<site>.yaml,
    $FERRET_HOME/user/discovered/<site>.yaml)], only those whose new file does not exist yet."""
    if not OLD_STATE_DIR.is_dir():
        return []
    pairs = []
    for old in sorted(OLD_STATE_DIR.glob("site_discovered.*.yaml")):
        site = old.name[len("site_discovered."):-len(".yaml")]
        new = discovered_dir() / f"{site}.yaml"
        if not new.exists():
            pairs.append((old, new))
    return pairs


def migrate_old_state(dry_run: bool = False) -> list[str]:
    """Copy pre-0.4.0 discovered overrides from ~/.ferret into $FERRET_HOME (`ferret init --migrate-old-state`).

    Never automatic, never replaces a file, and only copies: the originals in ~/.ferret stay, so
    nothing outside $FERRET_HOME changes. Returns one line per file (what would be copied, with dry_run).
    """
    lines = []
    for old, new in old_state_files():
        if dry_run:
            lines.append(f"would copy {old} to {new}")
            continue
        new.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old, new)
        lines.append(f"copied {old} to {new} (the original is left; delete it when you no longer need it)")
    return lines


def copy_status() -> list[dict]:
    """Each copied file compared with the installed package: {path, package_changed, you_changed,
    status} where status is ok | package | you | both | new (in the package, not copied) | gone
    (no longer in the package). Nothing for a $FERRET_HOME without copies."""
    root = home()
    recorded = _read_manifest(root).get("files") or {}
    out = []
    for rel, pkg_file in _package_files().items():
        mine = root / rel
        if not (root / rel.split("/")[0]).is_dir():
            continue                                      # that folder was never copied
        if not mine.is_file():
            out.append({"path": rel, "status": "new"})
            continue
        was = recorded.get(rel)
        package_changed = was is not None and _sha(pkg_file) != was
        you_changed = was is not None and _sha(mine) != was
        if was is None:                                   # no record: compare the contents directly
            package_changed = you_changed = _sha(pkg_file) != _sha(mine)
        status = {(False, False): "ok", (True, False): "package", (False, True): "you", (True, True): "both"}
        out.append({"path": rel, "status": status[(package_changed, you_changed)]})
    for rel in sorted(set(recorded) - set(_package_files())):
        out.append({"path": rel, "status": "gone"})
    return out


WARN_TEXT = {
    "package": "the installed ferret changed it since it was copied (your copy is unchanged): check the new "
               "settings, then `ferret config update`",
    "both": "the installed ferret changed it, and so did you: `ferret config update` writes the new one beside "
            "yours as .new to compare",
    "new": "new in the installed ferret, not in your copy: `ferret config update` adds it",
}


TEMPLATE_STALE_TEXT = ("an unedited copy of a template the installed ferret has changed: jobs are not written from "
                       "it (templates must match the code); run `ferret config update`")


class StaleTemplateError(ValueError):
    """A copied template is older than the installed Ferret and was never edited."""


def stale_templates() -> list[Path]:
    """Copied templates you have not edited that the installed package has changed since the copy."""
    return [home() / c["path"] for c in copy_status()
            if c["path"].startswith("templates/") and c["status"] == "package"]


def check_templates() -> None:
    """Refuse to render from a stale, unedited template copy (see the module docstring)."""
    stale = stale_templates()
    if stale:
        names = ", ".join(str(p) for p in stale)
        raise StaleTemplateError(f"{names}: {TEMPLATE_STALE_TEXT}. Nothing was written. "
                                 f"(Edited copies are used as they are, with a warning.)")


def _warn_text(path: str, status: str) -> str:
    if path.startswith("templates/") and status == "package":
        return TEMPLATE_STALE_TEXT
    return WARN_TEXT[status]


def check_copies(say=notice) -> list[str]:
    """Warn once per file the installed package changed (or added) since the copy. Your own edits
    alone are not reported: they are yours."""
    lines = [f"{home() / c['path']}: {_warn_text(c['path'], c['status'])}"
             for c in copy_status() if c["status"] in WARN_TEXT]
    for line in lines:
        say(line)
    return lines


def update(dry_run: bool = False) -> list[str]:
    """Bring the copies up to date with the installed package.

    Missing files are added, files you have not edited are replaced, edited ones get <file>.new
    beside them. Returns one line per file (what would happen, with dry_run).
    Side effects: writes in $FERRET_HOME (files and the manifest), unless dry_run.
    """
    root = home()
    recorded = dict(_read_manifest(root).get("files") or {})
    package = _package_files()
    would = "would " if dry_run else ""
    out = []
    for c in copy_status():
        rel, status = c["path"], c["status"]
        mine = root / rel
        if status in ("new", "package"):
            if not dry_run:
                mine.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(package[rel], mine)
                recorded[rel] = _sha(package[rel])
            verb = "add" if status == "new" else "update"
            out.append(f"{would}{verb if dry_run else verb + 'd'} {mine}")
        elif status == "both":
            if not dry_run:
                shutil.copy2(package[rel], mine.with_name(mine.name + ".new"))
                recorded[rel] = _sha(package[rel])       # told once: no warning until the package changes again
            out.append(f"{'would keep' if dry_run else 'kept'} your {mine}; the installed version "
                       f"{'would go' if dry_run else 'is'} {mine.name}.new beside it")
        elif status == "gone":
            recorded.pop(rel, None)
            out.append(f"{mine}: no longer shipped with ferret (left as it is)")
    if not dry_run:
        _write_manifest(root, recorded)
    return out
