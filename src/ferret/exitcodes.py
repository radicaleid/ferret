"""Every exit code Ferret uses, in one place.

Two families, kept apart so a number always means one thing:

  CLI   what `ferret ...` returns on the submit host (0-7)
  JOB   what Ferret's job scripts return on the facility when Ferret itself stops the job before or
        around your script (88-99). Your script's own exit code passes through unchanged, so these
        are chosen above the range scripts usually use. The templates get them as `job_exit.<name>`
        (templating.env), so the numbers are written only here.
"""
from __future__ import annotations

from enum import IntEnum


class CLI(IntEnum):
    """`ferret` command exit codes."""
    OK = 0
    FAILED = 1            # the thing asked about is not good: a run failed, not ready, not found
    USAGE = 2             # a bad argument, unknown site or setting; a question answered "no"
    BACKEND = 3           # the backend refused or cannot work (e.g. a token that needs a login)
    WARNINGS = 5          # warnings stopped the submit (add --yes), or a resubmit was refused
    SUBMIT_FAILED = 6     # the submit failed (same code as `globusiri submit`)
    STALE = 7             # refused: a bundle written by an older Ferret, or an old unedited template copy


class JOB(IntEnum):
    """Job-script exit codes (adopt_batch.sh.j2)."""
    PAYLOAD_EXIT_MISSING = 87  # --payload-exit propagate: the script's --payload-exit-file was not written (job format 41)
    CVMFS_MOUNT_TIMEOUT = 88  # /cvmfs had not started the script after cvmfs.mount_timeout_s (job format 36)
    NO_ALIEN_CACHE = 89       # the alien cache (cvmfs.cache.alien) is missing or not usable (job format 32)
    CVMFS_NOT_MOUNTED = 90    # cache mode task: a task's own /cvmfs did not mount (job format 32)
    NO_CVMFS = 91             # no /cvmfs on the node (and no cvmfsexec), or a path a preset needs is missing
    NO_APPTAINER = 92         # no apptainer/singularity on the node
    NO_JOB_TMP = 93           # cannot prepare the job's private folder for cvmfsexec
    NO_ALRB_SETUP = 94        # no setupATLAS script on the node (ALRB containers)
    NO_LAUNCHER = 95          # no launcher (mpiexec, ...) for several tasks; was 94 before job format 20
    NO_JOB_DIR = 96           # cannot enter the job's directory inside the container
    NO_TMPDIR = 97            # cannot create TMPDIR
    SETUP_FAILED = 98         # a --setup / --setup-script line failed: the script did not run
    CONTAINER_NOT_STARTED = 99  # the container ended without starting the script (was a bare 95 before job format 22)


def job_exit_names() -> dict[str, int]:
    """{'no_cvmfs': 91, ...} for the templates (`{{ job_exit.no_cvmfs }}`)."""
    return {code.name.lower(): int(code) for code in JOB}


def describe_job_exit(code: int) -> str | None:
    """What a job exit code from Ferret means, or None for your script's own codes."""
    try:
        return JOB(code).name.lower().replace("_", " ")
    except ValueError:
        return None


class ALIEN(IntEnum):
    """Exit codes of the alien cache upkeep job (templates/ferret_cvmfs_alien.sh, its header too)."""
    OK = 0
    ERROR = 1                 # something failed (cannot create a folder, ...)
    REFUSED = 2               # unsafe path, not an alien cache, bad setting: nothing changed
    LOCKED = 3                # another upkeep job holds the folder's lock
    PROBLEMS = 4              # check: the cache is not usable as it is (see the report's reason)
    BUSY = 5                  # setup, clean --apply: jobs hold live leases on the cache; nothing changed
