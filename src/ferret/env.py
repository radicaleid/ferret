"""Environment variables that configure Ferret, and the directories they point at.

Every knob is read as FERRET_<NAME>. Use `get("SITE")`, never `os.environ["FERRET_SITE"]`, so the
warning about retired names below applies everywhere.

    FERRET_SITE          default site profile
    FERRET_HOME          Ferret's folder: copied configs/ and templates/, user/ (default
                         <project folder>/ferret_local; see ferret.configs)
    FERRET_CONFIG_PATH   project config folders (colon separated), each laid out like configs/
    FERRET_BUNDLE_DIR    where bundles are written (default ./bundles)
    FERRET_PRESETS       environment presets for adopted jobs (default: the site profile's)
    FERRET_CREATE_PATHS  0 = only check GlobusIRI paths, create none
    FERRET_TOKEN_MIN_LIFETIME, FERRET_GLOBUSIRI_SITE
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from .timeutil import run_stamp

PREFIX = "FERRET_"
# Names that are no longer read. Each maps to what replaces it; setting one prints a warning once.
RETIRED_PREFIX = "HEPAGENT_"      # renamed to FERRET_ in ferret 0.2
_warned: set[str] = set()


def _warn_retired(old: str, new: str) -> None:
    """Tell the user once per variable that a setting they made is ignored, and what to use."""
    if old not in _warned:
        _warned.add(old)
        print(f"ferret: {old} is no longer read; use {new}", file=sys.stderr)


def get(name: str, default: str | None = None) -> str | None:
    """Value of FERRET_<name>, else `default`. Empty strings count as unset."""
    value = os.environ.get(PREFIX + name)
    if value:
        return value
    if os.environ.get(RETIRED_PREFIX + name):
        _warn_retired(RETIRED_PREFIX + name, PREFIX + name)
    return default


def flag(name: str) -> bool:
    """True when FERRET_<name> is set to anything but '', '0', 'false', 'no'."""
    return (get(name) or "").strip().lower() not in ("", "0", "false", "no")


def bundles_root() -> Path:
    """Where bundles go: $FERRET_BUNDLE_DIR, else ./bundles."""
    return Path(get("BUNDLE_DIR", "bundles"))


def bundle_dir(site_profile: str | None, run_name: str, root: str | Path | None = None) -> Path:
    """<root>/<site>/<run name>: one folder per site, so the same script rendered for two sites (and
    submitted at the same time) gets two bundles instead of one overwriting the other."""
    import re
    site = re.sub(r"[^A-Za-z0-9._-]+", "_", site_profile or "site")
    return Path(root if root is not None else bundles_root()) / site / run_name


def stamp() -> str:
    """UTC time stamp used in run ids and file names."""
    return run_stamp()
