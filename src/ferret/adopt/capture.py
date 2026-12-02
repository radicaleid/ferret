"""Run a user's own submit script on this machine and record the jobs it would submit.

`capture()` puts stand-ins for sbatch and qsub (and empty squeue/qstat) first on PATH, runs the
script as it is, and returns one `Call` per submission: the tool, its arguments, the working
directory and the environment at that moment. Everything else the script does happens for real.

`direct()` is for a batch script itself (one with #SBATCH or #PBS lines): it is not run here,
it is treated as `sbatch|qsub <script> <args>` from its own directory.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from .options import has_directives

SUBMIT_TOOLS = ("sbatch", "qsub")
QUERY_TOOLS = ("squeue", "qstat")
# variables that belong to the shell or the scheduler, never part of a job's environment
_NOT_JOB_ENV = {"PATH", "PWD", "OLDPWD", "SHLVL", "_", "FERRET_CAPTURE_DIR", "PS1", "COLUMNS", "LINES"}
_NOT_JOB_PREFIXES = ("BASH_FUNC_", "SLURM_", "PBS_")


class CaptureError(ValueError):
    """The script submitted nothing, or could not run (the CLI prints it, exit 2)."""


@dataclass
class Call:
    """One submission the script made (or would make)."""
    tool: str                                  # sbatch | qsub
    argv: list[str]                            # its arguments
    cwd: str                                   # where it was called (the job's submit directory)
    env: dict[str, str] = field(default_factory=dict)       # variables the script set or changed
    stdin: str = ""                            # a batch script piped to it, if any
    index: int = 1
    batch: tuple[str, str] | None = None       # (name, text) of a ready-made batch script that runs
                                               # argv[0] (a plain script); see adopt/batch.py


def _standins(bin_dir: Path) -> None:
    from ..templating import env as _env
    tpl = _env()
    for tool in SUBMIT_TOOLS:
        (bin_dir / tool).write_text(tpl.get_template("adopt_capture.sh.j2").render(tool=tool))
    for tool in QUERY_TOOLS:
        (bin_dir / tool).write_text(tpl.get_template("adopt_query.sh.j2").render(tool=tool))
    for f in bin_dir.iterdir():
        f.chmod(0o755)


def job_env(seen: dict[str, str], start: dict[str, str]) -> dict[str, str]:
    """Variables the script exported or changed relative to the environment it started with."""
    return {k: v for k, v in seen.items()
            if start.get(k) != v and k not in _NOT_JOB_ENV and not k.startswith(_NOT_JOB_PREFIXES)}


def _read_env(path: Path) -> dict[str, str]:
    out = {}
    for item in path.read_bytes().split(b"\0"):
        k, eq, v = item.decode(errors="replace").partition("=")
        if eq and k:
            out[k] = v
    return out


def command_for(script: Path) -> list[str]:
    """How you would start it: directly if executable (its #! line decides), else with bash."""
    return [str(script)] if os.access(script, os.X_OK) else ["bash", str(script)]


def capture(script: str | Path, args: list[str] | None = None, cwd: str | Path | None = None,
            timeout_s: int = 600) -> tuple[list[Call], str]:
    """Run the script with the stand-ins; returns (calls, the script's output for the record)."""
    script = Path(script).expanduser().resolve()
    if not script.is_file():
        raise CaptureError(f"{script}: no such script")
    run_dir = Path(cwd).expanduser().resolve() if cwd else script.parent
    with tempfile.TemporaryDirectory(prefix="ferret-adopt-") as tmp:
        bin_dir, rec = Path(tmp, "bin"), Path(tmp, "calls")
        bin_dir.mkdir()
        rec.mkdir()
        _standins(bin_dir)
        start = dict(os.environ)
        env = {**start, "PATH": f"{bin_dir}:{start.get('PATH', '')}", "FERRET_CAPTURE_DIR": str(rec)}
        try:
            proc = subprocess.run(command_for(script) + list(args or []), cwd=run_dir, env=env,
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            raise CaptureError(f"{script.name} still running after {timeout_s} s (does it wait for its jobs?)") from None
        calls = []
        for i, argv_file in enumerate(sorted(rec.glob("*.argv")), start=1):
            stem = argv_file.with_suffix("")
            argv = [a.decode() for a in argv_file.read_bytes().split(b"\0")[:-1]]
            stdin_file = stem.with_suffix(".stdin")
            calls.append(Call(tool=stem.with_suffix(".tool").read_text(), argv=argv,
                              cwd=stem.with_suffix(".cwd").read_text(),
                              env=job_env(_read_env(stem.with_suffix(".env")), env),
                              stdin=stdin_file.read_text() if stdin_file.exists() else "", index=i))
    output = proc.stdout + (("\n[stderr]\n" + proc.stderr) if proc.stderr else "")
    if not calls:
        tail = "\n".join(output.strip().splitlines()[-8:])
        raise CaptureError(f"{script.name} (exit {proc.returncode}) submitted nothing with sbatch or qsub"
                           + (f"; its last output:\n{tail}" if tail else ""))
    return calls, output


def direct(script: str | Path, args: list[str] | None = None) -> Call:
    """A batch script with #SBATCH/#PBS lines, as if submitted from its own directory."""
    script = Path(script).expanduser().resolve()
    tool = has_directives(script.read_text(errors="replace"))
    if not tool:
        raise CaptureError(f"{script.name} has no #SBATCH or #PBS lines, so --mode direct cannot submit it "
                           "as a batch script; use --mode auto (a plain script goes through the site's batch "
                           "script) or --mode capture (run here, its sbatch/qsub calls captured)")
    return Call(tool=tool, argv=[str(script)] + list(args or []), cwd=str(script.parent))
