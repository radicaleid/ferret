"""GlobusIRI paths: check that they exist, and create the missing ones unless switched off.

Local (this machine):
    WORK_DIR and its subdirectories, laid out as GlobusIRI's own `Paths` (config, logs, runs,
    templates, jobs, inputs, tokens/{iri,https,e2e} with mode 0700); Ferret's directories (bundles,
    state) and any a calling project adds (`extra`). The site config (config/sites.yaml) is a
    file with your settings: it is reported, never invented (`globusiri init` writes it).
Remote (the facility, through the IRI filesystem API):
    the site's remote.work_dir and remote.log_dir from sites.yaml. Checked with stat, then ls (ALCF
    has no stat); created with mkdir -p. GlobusIRI also creates <work_dir>/<run_id> at submission,
    so a failure here is a warning about access, found before a job depends on it.

Switch creation off with `--no-create` or FERRET_CREATE_PATHS=0; switch the remote part off with
`--offline`.
"""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path

from .env import get as setting   # FERRET_<NAME>

# GlobusIRI's WORK_DIR layout, used when globusiri is not importable (same names as globusiri.paths)
_FALLBACK_SUBDIRS = ("config", "logs", "runs", "templates", "jobs", "inputs")
_PRIVATE_SUBDIRS = ("tokens", "tokens/iri", "tokens/https", "tokens/e2e")   # mode 0700

OK, CREATED, MISSING, FAILED, UNCHECKED = "ok", "created", "missing", "FAILED", "unchecked"
WOULD_CREATE = "would create"          # --dry-run: missing now, would be created by the real command
BAD = (MISSING, FAILED)


@dataclass
class PathCheck:
    where: str           # local | remote
    what: str            # e.g. "WORK_DIR", "tokens/iri", "remote.work_dir"
    path: str
    status: str          # ok | created | missing | FAILED | unchecked
    detail: str = ""

    def line(self) -> str:
        return f"{self.where:6} {self.what:16} {self.status:9} {self.path}" + (f"  ({self.detail})" if self.detail else "")


def create_enabled(flag_no_create: bool = False) -> bool:
    """Creation is on unless --no-create or FERRET_CREATE_PATHS is 0/false/no/off."""
    if flag_no_create:
        return False
    return str(setting("CREATE_PATHS", "1")).strip().lower() not in ("0", "false", "no", "off")


# ======================================================================== local

def work_dir() -> tuple[Path, str]:
    """GlobusIRI WORK_DIR and how it was chosen (GlobusIRI's own resolution when importable)."""
    try:
        from globusiri.paths import work_dir_source
        return work_dir_source()
    except ImportError:
        env = os.environ.get("GLOBUSIRI_WORK_DIR")
        if env:
            return Path(env).expanduser().resolve(), "$GLOBUSIRI_WORK_DIR"
        try:
            from platformdirs import user_data_dir
            return Path(user_data_dir("globusiri")), "per-user data dir"
        except ImportError:
            return Path.home() / ".local" / "share" / "globusiri", "default"


def sites_yaml_path(explicit: str | Path | None = None) -> Path:
    """GlobusIRI's sites.yaml: --globusiri-sites, else $GLOBUSIRI_CONFIG, else <WORK_DIR>/config/sites.yaml.
    The one lookup Ferret uses (site loading, `ferret site paths`, the backend)."""
    chosen = explicit or os.environ.get("GLOBUSIRI_CONFIG")
    return Path(chosen).expanduser() if chosen else work_dir()[0] / "config" / "sites.yaml"


def local_dirs(root: Path, extra: list[tuple[str, Path]] | None = None) -> list[tuple[str, Path, bool]]:
    """(label, directory, private) for WORK_DIR, its subdirectories, Ferret's directories and the
    caller's `extra` ones (a project's results directory, ...)."""
    try:
        from globusiri.paths import Paths
        p = Paths(root)
        public = [("WORK_DIR", p.root), ("config", p.config_dir), ("logs", p.logs_dir), ("runs", p.runs_dir),
                  ("templates", p.templates_dir), ("jobs", p.jobs_dir), ("inputs", p.inputs_dir)]
        private = [("tokens", p.tokens_dir)] + [(f"tokens/{k}", p.tokens_dir / k) for k in ("iri", "https", "e2e")]
    except ImportError:
        public = [("WORK_DIR", root)] + [(d, root / d) for d in _FALLBACK_SUBDIRS]
        private = [(d, root / d) for d in _PRIVATE_SUBDIRS]
    from .configs import home
    from .env import bundles_root
    # FERRET_BUNDLE_DIR may be relative: it follows the current directory
    ferret = [("ferret bundles", bundles_root()), ("ferret home", home())] + list(extra or [])
    return ([(lbl, Path(d), False) for lbl, d in public] + [(lbl, Path(d), True) for lbl, d in private]
            + [(lbl, Path(d).expanduser().resolve(), False) for lbl, d in ferret])


def check_local(create: bool = True, sites_yaml: str | Path | None = None,
                extra: list[tuple[str, Path]] | None = None, dry_run: bool = False) -> list[PathCheck]:
    """WORK_DIR layout + Ferret's directories; sites_yaml = the config in use (default WORK_DIR's).
    Side effects: creates missing folders (token folders with mode 0700) when `create` and not
    `dry_run`; a dry run reports them as WOULD_CREATE instead."""
    root, source = work_dir()
    out = []
    for label, d, private in local_dirs(root, extra):
        detail = f"WORK_DIR from {source}" if label == "WORK_DIR" else ""
        if d.is_dir():
            if private and (d.stat().st_mode & 0o077):
                detail = f"mode {oct(d.stat().st_mode & 0o777)}: tokens should be 0700 (chmod 700 {d})"
            out.append(PathCheck("local", label, str(d), OK, detail))
        elif d.exists():
            out.append(PathCheck("local", label, str(d), FAILED, "exists but is not a directory"))
        elif dry_run:
            out.append(PathCheck("local", label, str(d), WOULD_CREATE, "mode 0700" if private else detail))
        elif not create:
            out.append(PathCheck("local", label, str(d), MISSING, "creation switched off"))
        else:
            try:
                d.mkdir(parents=True, exist_ok=True)
                if private:
                    os.chmod(d, 0o700)
                out.append(PathCheck("local", label, str(d), CREATED, "mode 0700" if private else detail))
            except OSError as exc:
                out.append(PathCheck("local", label, str(d), FAILED, f"{type(exc).__name__}: {exc.strerror or exc}"))
    cfg = sites_yaml_path(sites_yaml) if (sites_yaml or os.environ.get("GLOBUSIRI_CONFIG")) \
        else root / "config" / "sites.yaml"
    out.append(PathCheck("local", "sites.yaml", str(cfg), OK if cfg.is_file() else MISSING,
                         "" if cfg.is_file() else "your site settings: run `globusiri init`, then edit it"))
    return out


# ======================================================================== remote

def _exists_remote(g, site: str, path: str, rid: str | None) -> tuple[bool | None, str]:
    """True / False / None (could not tell), with what was tried. GlobusIRI raises RemoteError
    (with .status) for API errors; anything else (login needed, IRI down) propagates."""
    from_api = _remote_error_types()
    try:
        g.fs_stat(site, path, resource_id=rid)
        return True, "stat"
    except from_api as stat_exc:
        try:
            g.fs_ls(site, path, resource_id=rid)
            return True, "ls" + (" (stat not implemented)" if getattr(stat_exc, "status", None) == 501 else "")
        except from_api as ls_exc:
            text = str(ls_exc).lower()
            if getattr(ls_exc, "status", None) == 404 or "no such" in text or "not found" in text:
                return False, f"ls: {ls_exc}"
            return None, f"stat: {stat_exc}; ls: {ls_exc}"


def _remote_error_types() -> tuple[type, ...]:
    try:
        from globusiri.errors import RemoteError
        return (RemoteError,)
    except ImportError:                         # tests and offline use: any error with a .status
        return (RuntimeError, OSError)


def check_remote(globusiri_site: str, create: bool = True, g=None, dry_run: bool = False) -> list[PathCheck]:
    """remote.work_dir and remote.log_dir of a GlobusIRI site (needs a valid IRI token).
    Read-only checks (stat, ls) always; `mkdir -p` on the facility when `create` and not `dry_run`."""
    try:
        if g is None:
            from globusiri import GlobusIRI
            g = GlobusIRI()
        site = g.config.site(globusiri_site)
    except ImportError:
        return [PathCheck("remote", "remote.work_dir", "?", UNCHECKED, "globusiri not installed")]
    except Exception as exc:                       # no config, unknown site
        return [PathCheck("remote", "remote.work_dir", "?", UNCHECKED, f"{type(exc).__name__}: {exc}")]
    targets = [("remote.work_dir", site.work_dir, site.work_dir_resource_id)]
    if site.log_dir and site.log_dir != site.work_dir:
        targets.append(("remote.log_dir", site.log_dir, site.log_dir_resource_id))
    out = []
    for label, path, rid in targets:
        try:
            exists, how = _exists_remote(g, globusiri_site, path, rid)
        except Exception as exc:                   # login needed, IRI down
            out.append(PathCheck("remote", label, path, UNCHECKED, f"{type(exc).__name__}: {exc}"))
            continue
        if exists:
            out.append(PathCheck("remote", label, path, OK, how))
        elif dry_run:
            out.append(PathCheck("remote", label, path, WOULD_CREATE if exists is False else UNCHECKED,
                                 (how + "; would mkdir -p") if exists is False else how))
        elif not create:
            out.append(PathCheck("remote", label, path, MISSING if exists is False else UNCHECKED,
                                 how + "; creation switched off"))
        else:                                       # missing, or unknown: mkdir -p is harmless either way
            try:
                g.fs_mkdir(globusiri_site, path, resource_id=rid, parents=True)
                out.append(PathCheck("remote", label, path, CREATED if exists is False else OK,
                                     "mkdir -p" + ("" if exists is False else f" (after: {how})")))
            except Exception as exc:
                out.append(PathCheck("remote", label, path, FAILED, f"mkdir -p: {type(exc).__name__}: {exc}"))
    return out


# ======================================================================== both

def check(globusiri_site: str | None, create: bool = True, remote: bool = True, g=None,
          sites_yaml: str | Path | None = None, extra: list[tuple[str, Path]] | None = None,
          dry_run: bool = False) -> list[PathCheck]:
    """Local, then (unless remote=False) remote paths; see check_local and check_remote."""
    rows = check_local(create, sites_yaml, extra, dry_run=dry_run)
    if remote and globusiri_site:
        rows += check_remote(globusiri_site, create, g, dry_run=dry_run)
    return rows


def problems(rows: list[PathCheck]) -> list[tuple[str, str]]:
    """(what is wrong, what to do) for `ferret vet`'s summary; missing paths are listed together."""
    out = []
    off = [r for r in rows if r.status == MISSING and "switched off" in r.detail]
    if off:
        out.append((f"{len(off)} GlobusIRI/ferret path(s) missing: {', '.join(r.path for r in off[:4])}"
                    + (" ..." if len(off) > 4 else ""), "`ferret site paths` creates them (without --no-create "
                    "and FERRET_CREATE_PATHS=0)"))
    for r in rows:
        if r.status not in BAD or r in off:
            continue
        if r.what == "sites.yaml":
            out.append(("GlobusIRI sites.yaml missing", "globusiri init, then edit it"))
        else:
            out.append((f"{r.where} {r.what} {r.path}: {r.detail}", "check permissions / the IRI token"))
    return out


def as_dicts(rows: list[PathCheck]) -> list[dict]:
    return [asdict(r) for r in rows]
