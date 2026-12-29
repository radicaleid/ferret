"""Copy a folder from one site's storage to another's with Globus Transfer (GlobusIRI's "e2e").

    ferret e2e sync crux:/lus/eagle/projects/P/x perlmutter:/global/cfs/cdirs/m/x [--dry-run]

GlobusIRI's own `globusiri e2e stagein` moves the files it is given, one SRC DST pair per file. This
module adds what a folder copy needs on top of it:

    resolve(g, "crux:/lus/...")     the side: Ferret site -> GlobusIRI site -> its e2e endpoint
    list_files(g, side)             every file below the folder, listed on the endpoint (read only)
    plan_pairs(src, dst, files)     (source file, destination file) in mount paths, folders kept
    sync(g, src, dst, ...)          the tracked GlobusIRI transfer run (e2e_submit, as stage-in to
                                    the destination site from the source site's endpoint)
    compare(g, src, dst)            each source file against the destination: OK (same size),
                                    MISSING or SIZE DIFFERS, with absolute destination paths
    task_counts(g, task_ids)        what Globus did: files copied and skipped (already there)

Paths are the facility mount paths (/lus/eagle/..., /global/cfs/...); each endpoint's path_map in
GlobusIRI's sites.yaml turns them into Globus paths. Nothing is deleted at the destination: Globus
only adds or replaces files (sync_level: exists = copy what is missing, size / mtime / checksum =
also replace files that differ). Needs the e2e token (`globusiri e2e login`), with consent for
both endpoints.

Backends: this uses only backends.globus_common (the Transfer client) and GlobusIRI's transfer
runs, never IRI's job calls, so a Globus Compute layer can stage with it unchanged.
"""
from __future__ import annotations

import posixpath
from dataclasses import dataclass

from .backends.base import BackendError
from .backends.globus_common import transfer_client

SYNC_LEVELS = ("exists", "size", "mtime", "checksum")
DEFAULT_MAX_FILES = 100_000          # a folder bigger than this is refused (raise it with --max-files)


class SyncError(BackendError):
    """A sync that cannot be planned or started (bad side, unknown endpoint, too many files)."""


@dataclass
class Side:
    """One end of the copy: the Ferret site, its GlobusIRI site, the e2e endpoint and the folder."""
    site: str              # Ferret site name (crux)
    gsite: str             # GlobusIRI site (ALCF_CRUX)
    endpoint: object       # globusiri.config.Endpoint (label, id, path_map)
    path: str              # folder as a mount path (/lus/eagle/...)

    @property
    def globus_path(self) -> str:
        return self.endpoint.path_map.to_globus(self.path)

    def __str__(self) -> str:
        return f"{self.site}:{self.path} ({self.gsite}, endpoint {self.endpoint.label})"


def split_side(text: str) -> tuple[str, str]:
    """'SITE:/abs/path' -> (site, normalised path). Raises SyncError on anything else."""
    site, sep, path = text.partition(":")
    if not sep or not site or not path.startswith("/"):
        raise SyncError(f"'{text}': give SITE:/absolute/folder, e.g. crux:/lus/eagle/projects/P/data")
    path = posixpath.normpath(path)
    if path == "/":
        raise SyncError(f"'{text}': refusing to copy a whole file system root")
    return site, path


def resolve(g, text: str, *, site_loader=None) -> Side:
    """The side for 'SITE:/path': the GlobusIRI site from Ferret's site profile (globusiri_site),
    and that site's e2e endpoint from GlobusIRI's sites.yaml."""
    site, path = split_side(text)
    if site_loader is None:
        from .site import load_site as site_loader
    try:
        gsite = site_loader(site).get("globusiri_site") or site
    except Exception as exc:                                   # unknown site: say which
        raise SyncError(f"unknown Ferret site '{site}': {exc}") from exc
    try:
        endpoint = g.config.site(gsite).e2e_endpoint()
    except Exception as exc:                                   # GlobusIRI config error
        raise SyncError(f"{gsite} has no e2e endpoint in GlobusIRI's sites.yaml "
                        f"(sites.{gsite}.e2e.endpoint): {exc}") from exc
    if not getattr(endpoint, "id", None):
        raise SyncError(f"e2e endpoint '{endpoint.label}' has no id in GlobusIRI's sites.yaml")
    return Side(site, gsite, endpoint, path)


def listing(g, side: Side, *, max_files: int = DEFAULT_MAX_FILES, transfer=None,
            missing_ok: bool = False) -> dict[str, int]:
    """{relative path: size in bytes} for every regular file below the folder, listed through Globus
    Transfer on the side's endpoint. Read only; symlinks are skipped. Raises SyncError past max_files.
    missing_ok: a folder that does not exist (yet) lists as empty instead of raising."""
    tc = transfer or transfer_client(g)       # GlobusIRI's Transfer client, on the e2e token
    found: dict[str, int] = {}
    pending = [""]
    while pending:
        rel_dir = pending.pop()
        where = posixpath.join(side.globus_path, rel_dir) if rel_dir else side.globus_path
        try:
            entries = tc.call(f"list {side.endpoint.label}:{where}",
                              lambda c, p=where: c.operation_ls(side.endpoint.id, path=p))
        except Exception as exc:
            if missing_ok and not rel_dir and _not_found(exc):
                return {}
            raise
        for entry in entries:
            name = posixpath.join(rel_dir, entry["name"]) if rel_dir else entry["name"]
            if entry.get("type") == "dir":
                pending.append(name)
            elif entry.get("type") == "file":
                found[name] = int(entry.get("size") or 0)
                if len(found) > max_files:
                    raise SyncError(f"more than {max_files} files below {side}; give --max-files N to allow it")
    return found


def _not_found(exc: Exception) -> bool:
    """A Globus listing error that means the folder is not there (ClientError.NotFound, 404)."""
    text = f"{getattr(exc, 'code', '')} {getattr(exc, 'http_status', '')} {exc}"
    return "NotFound" in text or "404" in text or "not found" in text.lower()


def list_files(g, side: Side, *, max_files: int = DEFAULT_MAX_FILES, transfer=None) -> list[str]:
    """Every regular file below the folder, as sorted paths relative to it (see listing)."""
    return sorted(listing(g, side, max_files=max_files, transfer=transfer))


@dataclass
class FileCheck:
    """One source file compared with its copy: state OK, MISSING or SIZE DIFFERS."""
    rel: str
    dst_path: str          # absolute destination path (mount path)
    src_size: int
    dst_size: int | None   # None: not at the destination

    @property
    def state(self) -> str:
        if self.dst_size is None:
            return "MISSING"
        return "OK" if self.dst_size == self.src_size else "SIZE DIFFERS"


def compare(g, src: Side, dst: Side, *, max_files: int = DEFAULT_MAX_FILES,
            src_files: dict[str, int] | None = None) -> list[FileCheck]:
    """Each source file against the destination (sizes, listed on both endpoints; read only).
    Files that are only at the destination are not reported: a sync never deletes them."""
    src_files = src_files if src_files is not None else listing(g, src, max_files=max_files)
    dst_files = listing(g, dst, max_files=max_files + len(src_files), missing_ok=True)
    return [FileCheck(rel, posixpath.join(dst.path, rel), size, dst_files.get(rel))
            for rel, size in sorted(src_files.items())]


def run_task_ids(state: dict) -> list[str]:
    """The Globus task ids of a GlobusIRI transfer run: kept per step (steps.<step>.task_ids)."""
    ids = list(state.get("task_ids") or [])
    for step in (state.get("steps") or {}).values():
        if isinstance(step, dict):
            ids += [t for t in step.get("task_ids") or [] if t not in ids]
    return ids


def task_counts(g, task_ids) -> list[dict]:
    """Globus's own numbers for each task: status, files, copied, skipped (already there)."""
    out = []
    for task_id in task_ids or []:
        info = g.e2e_task(task_id) or {}
        out.append({"task_id": task_id, "status": info.get("status") or info.get("nice_status"),
                    "files": info.get("files"), "copied": info.get("files_transferred"),
                    "skipped": info.get("files_skipped")})
    return out


def plan_pairs(src: Side, dst: Side, files: list[str]) -> list[tuple[str, str]]:
    """(source file, destination file) for each relative path, both as mount paths."""
    return [(posixpath.join(src.path, f), posixpath.join(dst.path, f)) for f in files]


def sync(g, src: Side, dst: Side, *, sync_level: str = "size", wait: bool = True, dry_run: bool = False,
         max_files: int = DEFAULT_MAX_FILES, echo=print) -> dict:
    """Copy src's folder into dst's. Returns {"files", "pairs"} plus, unless dry_run, GlobusIRI's
    run state ({"run_id", "status", "task_ids", ...}). Raises SyncError before anything is sent."""
    if sync_level not in SYNC_LEVELS:
        raise SyncError(f"sync level '{sync_level}' is not one of {', '.join(SYNC_LEVELS)}")
    if src.endpoint.id == dst.endpoint.id and src.globus_path == dst.globus_path:
        raise SyncError("source and destination are the same folder")
    sizes = listing(g, src, max_files=max_files)
    if not sizes:
        raise SyncError(f"no files below {src}")
    files = sorted(sizes)
    pairs = plan_pairs(src, dst, files)
    out = {"files": len(files), "pairs": pairs, "bytes": sum(sizes.values())}
    if dry_run:
        g.e2e_plan(dst.gsite, "stagein", pairs=pairs, endpoint=src.endpoint.label)   # checks the paths map
        return out
    echo(f"submitting {len(files)} file(s): {src} -> {dst} (sync level {sync_level})")
    state = g.e2e_submit(dst.gsite, "stagein", pairs=pairs, endpoint=src.endpoint.label,
                         sync_level=sync_level, wait=wait, echo=echo)
    out.update(state if isinstance(state, dict) else {"state": state})
    out["task_ids"] = run_task_ids(out)
    if wait:                                   # the transfer has ended: what Globus did, then what is there
        out["tasks"] = task_counts(g, out["task_ids"])
        out["checks"] = compare(g, src, dst, max_files=max_files, src_files=sizes)
    return out
