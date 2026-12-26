"""Resource names: Ferret's own, GlobusIRI's, the schedulers' (configs/resources/names.yaml).

You type and read Ferret's names (n_task_per_node, n_cpu_per_node, n_cpu_per_task, walltime, ...),
in step with Slurm and PBS; GlobusIRI's job file keeps GlobusIRI's names (n_process_per_node,
n_core_per_node, duration). Inside Ferret the job dict is GlobusIRI's, so names are translated where
people meet them:

    to_globusiri()      Ferret's names -> the job file (site profiles, user/config.yaml)
    translate_sets()    --set resources.<Ferret name>=... -> GlobusIRI's key
    to_ferret()         the job file -> Ferret's names (adopt show, run.json)
    flag()              a name for a message: "resources.n_cpu_per_node"

Names before 0.4.0 (configs/resources/names.yaml `retired`) are still read, with one warning each.
Keys the table does not know (exclusive_node_use, constraint, ...) pass through as they are.
"""
from __future__ import annotations

import functools
import sys

from . import configs

CPUS_PER_TASK = "n_cpu_per_task"          # Ferret's only name GlobusIRI has no key for
_warned: set[str] = set()


@functools.lru_cache(maxsize=1)
def table() -> dict:
    data = configs.load("resources", "names")
    return {"names": data.get("names") or {}, "retired": data.get("retired") or {}}


def clear_cache() -> None:
    table.cache_clear()


def current_name(key: str) -> str:
    """Ferret's current name for `key` (a retired one translated), without a warning."""
    return table()["retired"].get(key, key)


def ferret_name(key: str, where: str = "") -> str:
    """Ferret's current name for `key`; a retired one is translated, with one warning per place."""
    new = table()["retired"].get(key)
    if not new:
        return key
    note = f"{key}@{where}"
    if note not in _warned:
        _warned.add(note)
        print(f"ferret: resources.{key}{' in ' + where if where else ''} is the old name; use "
              f"resources.{new} (read until ferret 0.5)", file=sys.stderr)
    return new


def globusiri_name(key: str) -> str | None:
    """GlobusIRI's key for one of Ferret's names; None for n_cpu_per_task (it has none)."""
    entry = table()["names"].get(key)
    return key if entry is None else entry.get("globusiri")


def to_globusiri(res: dict | None, where: str = "") -> dict:
    """Ferret's names (old ones too) -> GlobusIRI's; n_cpu_per_task becomes n_cpu_per_node when that
    is not given (n_task_per_node x n_cpu_per_task) and is kept under its own name for Ferret."""
    out: dict = {}
    cpt = None
    for key, value in (res or {}).items():
        key = ferret_name(key, where)
        if key == CPUS_PER_TASK:
            cpt = value
            continue
        out[globusiri_name(key)] = value
    if cpt is not None:
        tasks = int(out.get(globusiri_name("n_task_per_node")) or 1)
        out.setdefault(globusiri_name("n_cpu_per_node"), tasks * int(cpt))
        out[CPUS_PER_TASK] = int(cpt)              # Ferret's, removed before the job file is written
    return out


def to_ferret(res: dict | None) -> dict:
    """GlobusIRI's names -> Ferret's (for people and run.json); unknown keys as they are."""
    back = {entry["globusiri"]: name for name, entry in table()["names"].items() if entry.get("globusiri")}
    return {back.get(k, k): v for k, v in (res or {}).items()}


def translate_sets(sets: list[str] | None, where: str = "--set") -> list[str]:
    """--set items with Ferret's resource names -> GlobusIRI's keys (n_cpu_per_task stays as it is:
    apply_cpus_per_task() turns it into CPUs per node once the job's tasks per node are known)."""
    out = []
    for item in sets or []:
        key, sep, value = item.partition("=")
        if sep and key.strip().startswith("resources."):
            name = ferret_name(key.strip()[len("resources."):], where)
            gkey = globusiri_name(name)
            key = f"resources.{gkey or name}"
        out.append(f"{key}{sep}{value}")
    return out


def apply_cpus_per_task(res: dict, chosen: set[str]) -> int | None:
    """Turn n_cpu_per_task in a job's GlobusIRI resources into n_core_per_node (tasks per node x CPUs
    per task), unless CPUs per node were chosen (`chosen`: keys given with --set); return it."""
    cpt = res.pop(CPUS_PER_TASK, None)
    if cpt is None:
        return None
    cpt = int(cpt)
    cores = globusiri_name("n_cpu_per_node")
    if cores not in chosen:
        res[cores] = int(res.get(globusiri_name("n_task_per_node")) or 1) * cpt
    return cpt


def flag(name: str) -> str:
    """How a message names a resource: resources.<Ferret name>."""
    return f"resources.{name}"
