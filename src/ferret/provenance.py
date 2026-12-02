"""Which Ferret wrote a job: version, git commit and where the package was loaded from.

The version number alone cannot tell two builds apart (0.3.0 before and after a fix look the same),
so every job Ferret writes carries `build_id()` and the job script logs it when it starts. If a job
on the facility behaves like old code, its first log line says which Ferret wrote it, and
`ferret --version` says which one this machine runs.

    build_id()     "0.3.0+gdd72b55" ("+gdd72b55.dirty" with uncommitted changes; "0.3.0" outside git)
    describe()     one line for people: build id and the package directory
"""
from __future__ import annotations

import functools
import subprocess
from pathlib import Path

from . import __version__

PACKAGE_DIR = Path(__file__).resolve().parent


def _git(*args: str) -> str | None:
    """Output of a git command run in the package directory, or None (no git, not a checkout)."""
    try:
        r = subprocess.run(["git", "-C", str(PACKAGE_DIR), *args], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


@functools.lru_cache(maxsize=1)
def git_commit() -> str | None:
    """Short commit of the checkout Ferret runs from (None for an installed copy)."""
    return _git("rev-parse", "--short", "HEAD")


@functools.lru_cache(maxsize=1)
def git_dirty() -> bool:
    """Whether the package sources differ from the commit (only files under the package count)."""
    return bool(_git("status", "--porcelain", "--", str(PACKAGE_DIR)))


def build_id() -> str:
    commit = git_commit()
    if not commit:
        return __version__
    return f"{__version__}+g{commit}" + (".dirty" if git_dirty() else "")


def describe() -> str:
    where = f"loaded from {PACKAGE_DIR}"
    if not git_commit():
        where += (" (an installed copy, not a git checkout: source changes take effect only after "
                  "reinstalling, or with an editable install)")
    return f"ferret {build_id()} - {where}"
