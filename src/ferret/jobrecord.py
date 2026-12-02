"""Old home of the record readers; moved to ferret.parsers and ferret.timeutil in 0.4.0.

Every old name still resolves, with a DeprecationWarning naming its new home. Kept until 0.5.
"""
from __future__ import annotations

import warnings

from . import parsers, timeutil

# old name -> (new module, new name)
MOVED = {
    # public names, same name in ferret.parsers
    **{name: (parsers, name) for name in (
        "parse_qstat_text", "parse_scontrol", "slurm_block", "scheduler_block", "load_timeline",
        "parse_lfs_quota", "parse_usage", "storage_block", "hardware_block", "container_block",
        "globusiri_block", "SECTION_MARK")},
    "PBS_TIME_KEYS": (parsers, "TIME_KEYS"),
    "PBS_KEEP": (parsers, "PBS_KEEP"),
    "load_pbs": (parsers, "_load_pbs"),
    # private helpers that other tools imported anyway
    "_sections": (parsers, "sections"), "_read": (parsers, "read_entry"),
    "_entries": (parsers, "entries"), "_has": (parsers, "has_entry"),
    "_first": (parsers, "first_event"), "_last": (parsers, "last_event"),
    "_lscpu": (parsers, "_lscpu"), "_kb": (parsers, "parse_size_kb"),
    "_iso": (timeutil, "epoch_iso"), "_epoch_iso": (timeutil, "iso_epoch"),
    "_epoch_pbs": (timeutil, "pbs_epoch"), "_epoch_slurm": (timeutil, "slurm_epoch"),
    "_hms": (timeutil, "pbs_seconds"), "_slurm_duration": (timeutil, "slurm_seconds"),
    "_dur": (timeutil, "seconds_between"),
}


def __getattr__(name: str):
    if name not in MOVED:
        raise AttributeError(f"module 'ferret.jobrecord' has no attribute {name!r}")
    module, new = MOVED[name]
    warnings.warn(f"ferret.jobrecord.{name} moved to {module.__name__}.{new} (ferret 0.4.0); "
                  f"the old name goes in 0.5", DeprecationWarning, stacklevel=2)
    return getattr(module, new)
