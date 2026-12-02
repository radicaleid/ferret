"""Which outputs Ferret writes for a run: configs/outputs/outputs.yaml, resolved.

The file lists every item (catalog), named sets of them (levels) and the default level. resolve()
turns that, your changes in $FERRET_HOME/user/config.yaml (`outputs:`) and per-job `--output`
items into {item: value}: True/False; scratch.keep is one of never | on_failure | always, and
tasks.dir own | shared.

Order, later wins:
    1. outputs.yaml through the config layers (its `level`, then its `items`)
    2. user/config.yaml `outputs:` (merged into 1 by ferret.configs)
    3. --output items, in order; `--output level=X` starts again from level X alone

Facility items are fixed when the bundle is written (saved in workflow_summary.json, and so in
run.json); `local.*` items are read when a run ends.
"""
from __future__ import annotations

from . import configs

KIND = "outputs"
KEEP_CHOICES = ("never", "on_failure", "always")
TASK_DIR_CHOICES = ("own", "shared")
VALUE_ITEMS = {"scratch.keep": KEEP_CHOICES,      # items that take a word, not on/off
               "tasks.dir": TASK_DIR_CHOICES}
TRUE_WORDS = ("on", "true", "yes", "1")
FALSE_WORDS = ("off", "false", "no", "0")
RECORD_PREFIX = "record."


def settings() -> dict:
    """outputs.yaml through every layer (user/config.yaml included)."""
    return configs.load(KIND, KIND)


def catalog() -> dict[str, dict]:
    return settings().get("catalog") or {}


def _level_items(cfg: dict, level: str) -> dict:
    levels = cfg.get("levels") or {}
    if level not in levels:
        raise ValueError(f"outputs: unknown level '{level}' (levels: {', '.join(levels)})")
    names = list(cfg.get("catalog") or {}) if levels[level] == "all" else list(levels[level] or [])
    out = {name: (name in names) for name in cfg.get("catalog") or {} if name not in VALUE_ITEMS}
    out["scratch.keep"] = (cfg.get("scratch_keep") or {}).get(level, "on_failure")
    out["tasks.dir"] = str(task_settings(cfg)["dir"])               # the same at every level
    return out


def _value(name: str, raw, known: dict) -> bool | str:
    if name not in known:
        raise ValueError(f"outputs: unknown item '{name}' (items: {', '.join(known)})")
    if name in VALUE_ITEMS:
        if str(raw) not in VALUE_ITEMS[name]:
            raise ValueError(f"outputs: {name} is one of {', '.join(VALUE_ITEMS[name])}, not '{raw}'")
        return str(raw)
    if isinstance(raw, bool):
        return raw
    word = str(raw).strip().lower()
    if word in TRUE_WORDS or word in FALSE_WORDS:
        return word in TRUE_WORDS
    raise ValueError(f"outputs: {name} is on or off, not '{raw}'")


TASK_DEFAULTS = {"dir": "own", "folder": "task_", "work_dir": "work", "log": "script.log", "no_links": []}


def task_settings(cfg: dict | None = None) -> dict:
    """outputs.yaml `tasks:` (folder, work_dir, log, no_links, dir) over TASK_DEFAULTS: where each task
    of a job with several tasks runs and logs."""
    cfg = settings() if cfg is None else cfg
    out = {**TASK_DEFAULTS, **(cfg.get("tasks") or {})}
    for key in ("folder", "log"):
        if not str(out[key]).strip() or "/" in str(out[key]):
            raise ValueError(f"outputs tasks.{key}: a plain name, not '{out[key]}'")
    out["work_dir"] = str(out["work_dir"] or "").strip("/")
    out["no_links"] = [str(g) for g in out["no_links"] or []]
    return out


def resolve(changes: list[str] | None = None) -> dict:
    """{item: value} for a run, plus `_level` and `_source` ({item: where its value came from})."""
    cfg = settings()
    known = cfg.get("catalog") or {}
    level = str(cfg.get("level") or "standard")
    out = _level_items(cfg, level)
    source = {name: f"level {level}" for name in out}
    for name, raw in (cfg.get("items") or {}).items():
        out[name] = _value(name, raw, known)
        source[name] = "outputs items (" + ", ".join(cfg.get("_layers", [])[-1:]) + ")"
    for item in changes or []:
        name, sep, raw = item.partition("=")
        name = name.strip()
        if not sep:
            raise ValueError(f"--output wants NAME=VALUE, got '{item}'")
        if name == "level":
            level = raw.strip()
            out = _level_items(cfg, level)
            source = {n: f"--output level={level}" for n in out}
            continue
        out[name] = _value(name, raw.strip(), known)
        source[name] = f"--output {item}"
    out["_level"] = level
    out["_source"] = source
    return out


def record_parts(out: dict) -> list[str]:
    """The job-record parts that are on ('scheduler', 'nodes', ...); empty: no job record."""
    return [k[len(RECORD_PREFIX):] for k, v in out.items() if k.startswith(RECORD_PREFIX) and v is True]


def public(out: dict) -> dict:
    """The resolved items without the bookkeeping keys (what bundles and run.json keep)."""
    return {"level": out.get("_level"), **{k: v for k, v in out.items() if not k.startswith("_")}}


def describe_line(out: dict) -> str:
    """One line for `adopt show`: the level and what differs from it."""
    cfg = settings()
    base = _level_items(cfg, out.get("_level") or "standard")
    diff = [f"{k}={'on' if v is True else 'off' if v is False else v}" for k, v in out.items()
            if not k.startswith("_") and base.get(k) != v]
    return f"level {out.get('_level')}" + (f" with {', '.join(diff)}" if diff else "") + \
        " (ferret config outputs)"


def local(name: str) -> bool:
    """A `local.*` item, read now (when a run ends on this machine)."""
    return bool(resolve().get(name, True))


def shortcuts(record: bool = False, no_label: bool = False, no_results: bool = False) -> list[str]:
    """The older options as --output items: --record = level full, --no-label, --no-results."""
    return [*(["level=full"] if record else []), *(["log.stamp=off"] if no_label else []),
            *(["results=off"] if no_results else [])]
