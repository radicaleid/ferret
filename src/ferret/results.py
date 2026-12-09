"""The files a job wrote, brought back: results.tgz -> $FERRET_RESULTS_DIR/<run_id>/files/.

The job packs them (jobscript.results_after_lines); GlobusIRI downloads results.tgz into the run's
directory under GLOBUSIRI_WORK_DIR; `ferret status` unpacks it here once the run is over, as `ingest`
did before Ferret 0.3.0. results_manifest.txt (in the archive) lists every file with its size, and
the ones left on the facility with the reason (too big, past the total, excluded).

    unpack(run_id, tgz)   extract once (again if the archive is newer) and summarise
    summary(files_dir)    counts and the left-out files, from the manifest
    copy_job_logs(run_id, local_run_dir)   the scheduler's stdout and stderr -> <run_id>/job_logs/
"""
from __future__ import annotations

import shutil
from pathlib import Path

from .archive import safe_extract
from .env import get as setting
from .jobscript import RESULTS_ARCHIVE, RESULTS_MANIFEST

UNPACKED_MARK = ".unpacked_from"          # in files/: which archive it came from


def results_root() -> Path:
    """$FERRET_RESULTS_DIR (default ./results), as an absolute path."""
    return Path(setting("RESULTS_DIR", "results") or "results").expanduser().resolve()


def files_dir(run_id: str) -> Path:
    return results_root() / run_id / "files"


def summary(files: Path) -> dict:
    """{dir, files, bytes, left_out: [lines]} from the manifest in an unpacked files/ directory."""
    out = {"dir": str(files), "files": 0, "bytes": 0, "left_out": []}
    manifest = files / RESULTS_MANIFEST
    if not manifest.exists():
        return out
    for line in manifest.read_text(errors="replace").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        size, _, rest = line.strip().partition(" ")
        if rest.rstrip().endswith("]") and "  [" in rest:
            out["left_out"].append(line.strip())
        else:
            out["files"] += 1
            out["bytes"] += int(size) if size.isdigit() else 0
    return out


def unpack(run_id: str, tgz: str | Path) -> dict:
    """Extract results.tgz into files/ (fresh copy each time the archive changes) and summarise."""
    tgz = Path(tgz)
    dest = files_dir(run_id)
    mark = dest / UNPACKED_MARK
    stamp = f"{tgz} {tgz.stat().st_mtime_ns} {tgz.stat().st_size}"
    if not (mark.exists() and mark.read_text() == stamp):
        if dest.exists():
            shutil.rmtree(dest)
        dest.mkdir(parents=True)
        safe_extract(tgz, dest)
        mark.write_text(stamp)
    return summary(dest)


JOB_LOG_PATTERNS = ("*_stdout.txt", "*_stderr.txt")     # GlobusIRI's names for the job's PBS/Slurm output


def job_logs_dir(run_id: str) -> Path:
    """$FERRET_RESULTS_DIR/<run_id>/job_logs: beside files/, which is replaced on each unpack."""
    return results_root() / run_id / "job_logs"


def copy_job_logs(run_id: str, local_run_dir: str | None) -> list[str]:
    """Copy the scheduler's stdout and stderr (PBS on Crux, Slurm on Perlmutter: the job's own log,
    with Ferret's `[ferret batch]` lines), as GlobusIRI downloaded them into the run's directory, to
    job_logs/. A file is copied again only when the download is newer or a different size. The
    paths copied (empty when there were none yet)."""
    if not local_run_dir or not Path(local_run_dir).is_dir():
        return []
    dest, copied = job_logs_dir(run_id), []
    for pattern in JOB_LOG_PATTERNS:
        for src in sorted(Path(local_run_dir).glob(pattern)):
            target = dest / src.name
            st = src.stat()
            if not (target.exists() and target.stat().st_size == st.st_size
                    and target.stat().st_mtime_ns >= st.st_mtime_ns):
                dest.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target)
            copied.append(str(target))
    return copied


def describe(s: dict) -> list[str]:
    """Lines for people."""
    lines = [f"results: {s['files']} file(s), {s['bytes'] / 1e6:.1f} MB in {s['dir']}"]
    if s["left_out"]:
        lines.append(f"  {len(s['left_out'])} left on the facility or excluded (size bytes, path, why):")
        lines += [f"    {line}" for line in s["left_out"][:20]]
        if len(s["left_out"]) > 20:
            lines.append(f"    ... see {Path(s['dir']) / RESULTS_MANIFEST}")
    return lines


def find_archive(local_run_dir: str | None, downloaded: dict | None = None) -> Path | None:
    """results.tgz of a run: from GlobusIRI's stage-out record, else in the run's directory."""
    if downloaded and downloaded.get(RESULTS_ARCHIVE):
        return Path(downloaded[RESULTS_ARCHIVE])
    if local_run_dir and Path(local_run_dir, RESULTS_ARCHIVE).exists():
        return Path(local_run_dir, RESULTS_ARCHIVE)
    return None
