"""The site profile's `cvmfs:` block: how a job mounts /cvmfs with cvmfsexec, and where its cache goes.

One place reads it (resolve), for the job writer (adopt.batch), `adopt show`, `vet` and the alien
cache upkeep (cvmfs_alien). The settings that used to live under `software:` (software.cvmfsexec_exe,
software.cvmfs_repos, ...) are moved here layer by layer when a profile is loaded (translate_layer),
with one warning naming the file, so old user configs keep working.

Cache modes (cvmfs.cache.mode), all set through lines Ferret adds to cvmfsexec's default.local:
  node   one cache per node, in that node's work area (default)
  task   one cache per task: each task mounts /cvmfs with its own cvmfsexec
  alien  a shared folder kept between jobs (cvmfs.cache.alien), production's too; optionally
         read-only (write: false: a per-node cache in front of it) or over another one (lower)
In memory (cvmfs.cache.memory.size, off by default), with any mode: each mount (one per node, or one
per task in mode task) keeps its cache in RAM with CVMFS's cvmfs_cache_ram plugin, alone, or in front
of the mode's disk cache (over_disk) or of the alien cache (a tiered cache: RAM upper, alien lower).
Plan and reasons: claude/cvmfs-cache-modes-plan.md in the project docs.
"""
from __future__ import annotations

import os
import re
import sys

MODES = ("node", "task", "alien")
BASES = ("job_tmp", "node_local", "lustre")       # or an absolute path
FERRET_MOUNT = "ferret"                           # cvmfs.mount: Ferret runs cvmfsexec itself
NO_MOUNT = ("none", False)                       # cvmfs.mount: no /cvmfs in the job's image (null: as before)
MOUNT_RETRIES = ("login", "clean_proxy", "clean_debug")
# Old software.<key> -> new cvmfs.<dotted key> (translate_layer)
OLD_NAMES = {
    "mount_cvmfs": "mount", "cvmfsexec_exe": "exe", "cvmfsexec_name": "exe_name", "cvmfs_repos": "repos",
    "cvmfs_server_url": "server_url", "mount_env": "mount_env", "cvmfs_mount_retries": "mount_retries",
    "cvmfs_probe": "probe", "cvmfs_probe_urls": "probe_urls", "cvmfs_cache": "cache.lustre_root",
    "cvmfs_cache_follow_globusiri": "cache.lustre_follow_globusiri",
}
# CVMFS parameters Ferret writes itself for the cache modes, or cvmfsexec writes: not in cvmfs.client
MANAGED = re.compile(r"^CVMFS_(CACHE_\w+|ALIEN_CACHE|QUOTA_LIMIT|SHARED_CACHE|WORKSPACE|MOUNT_DIR|USYSLOG)$")
CLIENT_KEY = re.compile(r"^CVMFS_[A-Z0-9_]+$")
# In default.local lines, the mount's work area and the unpacked cvmfsexec's dist/ folder, as the
# mount script writes them: cvmfsexec's mountrepo puts $DIST in front of every config value that
# starts with /var, /etc or /cvmfs (its `relocate`), and job_tmp is /var/tmp/pbs.<job> on Crux. The
# script spells such a path /./var/... (the same folder), which mountrepo leaves alone.
AREA = "${area_cfg}"
DIST = "${dist_cfg}"
SOCK = "${sock}"                                  # ... the in-memory cache plugin's socket (always under /tmp:
                                                  #     never rewritten by mountrepo, short enough for a socket)
SHELL_VARS = (AREA, DIST, SOCK)                   # filled in by the mount script, not escaped
RAM_PLUGIN = "usr/libexec/cvmfs/cache/cvmfs_cache_ram"   # in cvmfsexec's dist/ (the CVMFS client package)
RAM_MIN_MB = 100                                  # the plugin's own minimum heap
RAM_MAX_PERCENT = 80
DEFAULT_MOUNT_TIMEOUT_S = 600                     # cvmfs.mount_timeout_s when the profile has none
# cvmfs.cache.alien.lease: while a node uses an alien cache it keeps a lease file there,
# <cache>/.ferret/users/<run>.node<N>, touched every refresh_min; it counts as stale once `missed`
# refreshes in a row did not come (a killed job). The upkeep's clean --apply and setup see live leases.
LEASE_DIR = ".ferret/users"                       # in the alien cache folder
LEASE_DEFAULTS = {"refresh_min": 5, "missed": 3}
_warned: set[str] = set()


class CvmfsSettingError(ValueError):
    """A bad cvmfs setting (the message names the key)."""


# ---- loading: old names, layer by layer ------------------------------------------------------------


# cvmfs.cache.lustre_root when nothing sets it (no profile value, no GlobusIRI work dir): per user, so
# two people's jobs on a shared node never share or remove each other's work areas. Shell syntax: it
# is expanded on the node, where the job scripts assign it ("CVMFS_ROOT=...", as adopt/batch.py's TMPDIR).
USER_SHELL_TEXT = "${USER:-$(id -un)}"
DEFAULT_LUSTRE_ROOT = f"/tmp/ferret_cvmfsexec-{USER_SHELL_TEXT}"


def as_local_path(root: str) -> str:
    """A work-area root as a path, for comparing paths in Python: the per-user default's shell text
    gets this user's name (the job expands it itself, on the node; facility and submit-machine user
    names are assumed to match, as for the other per-user paths)."""
    import getpass
    return root.replace(USER_SHELL_TEXT, getpass.getuser())

def _set_dotted(d: dict, dotted: str, value) -> None:
    keys = dotted.split(".")
    for k in keys[:-1]:
        d = d.setdefault(k, {})
    d[keys[-1]] = value


def translate_layer(data: dict, where: str) -> dict:
    """A profile layer with its old software.* CVMFS keys moved into cvmfs.* (warned once each)."""
    sw = data.get("software")
    if not isinstance(sw, dict) or not any(k in sw for k in OLD_NAMES):
        return data
    data = {**data, "software": dict(sw), "cvmfs": _copy(data.get("cvmfs") or {})}
    for old, new in OLD_NAMES.items():
        if old in data["software"]:
            _set_dotted(data["cvmfs"], new, data["software"].pop(old))
            if (old, where) not in _warned and not where.startswith(_package_configs()):
                _warned.add((old, where))
                print(f"ferret: software.{old} in {where} is now cvmfs.{new} (it still works; please rename it)",
                      file=sys.stderr)
    return data


def _copy(d: dict) -> dict:
    return {k: _copy(v) if isinstance(v, dict) else v for k, v in d.items()}


def _package_configs() -> str:
    from .configs import package_dir
    return str(package_dir() / "configs")


# ---- resolving: everything a job needs, checked -------------------------------------------------------

def _get(site: dict, dotted: str, default=None):
    """cvmfs.<dotted>, else the old software.<name> a caller set directly on a loaded profile."""
    d = site.get("cvmfs") or {}
    for k in dotted.split("."):
        d = d.get(k) if isinstance(d, dict) else None
    old = next((o for o, n in OLD_NAMES.items() if n == dotted), None)
    legacy = (site.get("software") or {}).get(old) if old else None
    if legacy is not None:                        # set on the loaded profile by code (tests, projects)
        return legacy
    return default if d is None else d


def resolve(site: dict) -> dict:
    """The site's CVMFS settings, defaults filled in and checked (CvmfsSettingError names the key)."""
    from .presets import fill_site
    cache = _get(site, "cache") or {}
    alien = dict(cache.get("alien") or {})
    mode = cache.get("mode") or "node"
    if mode not in MODES:
        raise CvmfsSettingError(f"cvmfs.cache.mode is one of {', '.join(MODES)} (got {mode!r})")
    base = cache.get("base") or "job_tmp"
    if base not in BASES and not str(base).startswith("/"):
        raise CvmfsSettingError(f"cvmfs.cache.base is one of {', '.join(BASES)} or an absolute path (got {base!r})")
    quota = cache.get("quota_mb")
    if quota is not None and (not isinstance(quota, int) or quota <= 0):
        raise CvmfsSettingError(f"cvmfs.cache.quota_mb is a number of MB, or null for CVMFS's default (got {quota!r})")
    client = {str(k): v for k, v in (_get(site, "client") or {}).items()}
    for key in client:
        if not CLIENT_KEY.match(key):
            raise CvmfsSettingError(f"cvmfs.client.{key}: CVMFS parameters look like CVMFS_...")
        if MANAGED.match(key):
            raise CvmfsSettingError(f"cvmfs.client.{key} is set by Ferret for the cache mode or by cvmfsexec; "
                                    "use cvmfs.cache (mode, base, quota_mb, alien) instead")
    # cvmfs.mount_timeout_s: a try that hasn't started the script by then is stopped (0: no limit)
    try:
        mount_timeout = int(_get(site, "mount_timeout_s", DEFAULT_MOUNT_TIMEOUT_S) or 0)
    except (TypeError, ValueError):
        raise CvmfsSettingError("cvmfs.mount_timeout_s is a number of seconds (0: no limit)") from None
    if mount_timeout < 0:
        raise CvmfsSettingError("cvmfs.mount_timeout_s is 0 (no limit) or more seconds")
    retries = int(_get(site, "task_mount_retries", 0) or 0)
    if retries < 0:
        raise CvmfsSettingError("cvmfs.task_mount_retries is 0 or more")
    http_proxy = _get(site, "http_proxy")
    # cvmfs.mount: none: the job runs in its image without /cvmfs (e.g. building cvmfsexec itself),
    # not even the node's; nothing is mounted, so the cvmfsexec in cvmfs.exe isn't used
    mount = _get(site, "mount")
    mounting = mount not in NO_MOUNT
    cfg = {
        "mount": mount if mounting else None, "exe": _get(site, "exe") if mounting else None,
        "exe_name": _get(site, "exe_name"), "mounting": mounting,
        "repos": list(_get(site, "repos") or []), "server_url": _get(site, "server_url") or None,
        "http_proxy": (fill_site(str(http_proxy), site) or "") if http_proxy else "",
        "mount_env": {str(k): str(v) for k, v in (_get(site, "mount_env") or {}).items()},
        "mount_retries": [r for r in _get(site, "mount_retries") or [] if r in MOUNT_RETRIES],
        "probe": _get(site, "probe"), "probe_urls": list(_get(site, "probe_urls") or []),
        "task_mount_retries": retries, "mount_timeout_s": mount_timeout, "client": client,
        "cache": {"mode": mode, "base": base, "quota_mb": quota,
                  "job_tmp_paths": list(cache.get("job_tmp_paths") or ["${TMPDIR:-}"]),
                  "lustre_root": _get(site, "cache.lustre_root") or DEFAULT_LUSTRE_ROOT,
                  "max_node_fraction": cache.get("max_node_fraction")},
        "alien": _alien(alien, mode),
    }
    cfg["cache"]["memory"] = _memory(cache.get("memory") or {}, mode, cfg["alien"])
    cfg["ram_plugin_found"] = discovered_ram_plugin(site, cfg["exe"])
    _check_alien_apart(cfg)
    return cfg


def discovered_ram_plugin(site: dict, exe: str | None) -> bool | None:
    """What `site discover` found in this cvmfsexec: True / False when it checked the same file the
    profile names now (cvmfs.cvmfsexec_checked), else None (not checked, or since replaced)."""
    found, checked = _get(site, "cvmfsexec_ram_plugin"), _get(site, "cvmfsexec_checked")
    if found is None or not exe or checked != exe:
        return None
    return bool(found)


def _memory(memory: dict, mode: str, alien: dict) -> dict | None:
    """cvmfs.cache.memory: None (off), or {size: CVMFS_CACHE_PLUGIN_SIZE, over_disk}. size is MB
    (a number, at least 100) or a share of the node's RAM ("10%"), for each mount."""
    size = memory.get("size")
    if size in (None, 0, "", False):
        return None
    text = str(size).strip()
    if text.endswith("%"):
        try:
            percent = int(text[:-1])
        except ValueError:
            percent = 0
        if not 1 <= percent <= RAM_MAX_PERCENT:
            raise CvmfsSettingError(f"cvmfs.cache.memory.size: a share of the node's RAM is 1% to "
                                    f"{RAM_MAX_PERCENT}% (got {size!r})")
    elif not text.isdigit() or int(text) < RAM_MIN_MB:
        raise CvmfsSettingError(f"cvmfs.cache.memory.size is MB (at least {RAM_MIN_MB}) or a share of the "
                                f"node's RAM like \"10%\", or null for off (got {size!r})")
    over_disk = bool(memory.get("over_disk", False))
    if mode == "alien" and alien.get("lower"):
        raise CvmfsSettingError("cvmfs.cache.memory with cvmfs.cache.alien.lower: CVMFS has one tiered layer "
                                "(RAM over the alien cache); drop alien.lower or memory.size")
    if mode == "alien" and over_disk:
        raise CvmfsSettingError("cvmfs.cache.memory.over_disk is for modes node and task; in mode alien the "
                                "RAM cache is always in front of the alien cache")
    return {"size": text, "over_disk": over_disk}


def shared_root(cache: dict) -> str | None:
    """The folder that holds the work areas of every job (base lustre: lustre_root; base <path>), or
    None for a per-job folder the scheduler removes (job_tmp, node_local)."""
    base = cache["base"]
    if base in ("job_tmp", "node_local"):
        return None
    return cache["lustre_root"] if base == "lustre" else base


def _check_alien_apart(cfg: dict) -> None:
    """An alien cache must not be swept as old work areas. In a shared work-area root, node 0 of each
    job removes your own folders named by a job number (all digits) whose job has ended: an alien cache
    AT the root would lose its 00..99 folders, and one inside such a numbered folder would go entirely.
    A named folder inside the root (root/cvmfs_alien_test) is never touched; nor is any folder when the
    work areas are per job (base job_tmp, node_local) or nothing is mounted (cvmfs.mount: none)."""
    alien, root = cfg["alien"], shared_root(cfg["cache"])
    if cfg["cache"]["mode"] != "alien" or not root or not cfg["mounting"]:
        return
    root = os.path.normpath(as_local_path(root))
    for name, path in alien["caches"].items():
        if name not in (alien["use"], alien["lower"]):
            continue
        rel = os.path.relpath(os.path.normpath(path), root)
        first = rel.split(os.sep, 1)[0]
        if rel == "." or (not rel.startswith("..") and first.isdigit()):
            raise CvmfsSettingError(
                f"cvmfs.cache.alien.caches.{name} ({path}) is {'' if rel == '.' else 'inside a job-number folder of '}"
                f"the shared work-area root ({root}, cvmfs.cache.base {cfg['cache']['base']}), where each job "
                f"removes the ended jobs' numbered folders: give the alien cache a named folder, e.g. "
                f"{root}/cvmfs_alien_{name} or {os.path.dirname(root)}/cvmfs_alien_{name}, then run "
                f"`ferret cvmfs alien setup --cache {name}`")

def lease_settings(alien: dict) -> dict | None:
    """cvmfs.cache.alien.lease -> {refresh_s, stale_after_s}, or None when off (refresh_min 0)."""
    raw = alien.get("lease")
    cfg = {**LEASE_DEFAULTS, **(raw if isinstance(raw, dict) else {})}
    if raw is False:
        return None
    try:
        refresh_min, missed = float(cfg["refresh_min"] or 0), int(cfg["missed"])
    except (TypeError, ValueError):
        raise CvmfsSettingError("cvmfs.cache.alien.lease: refresh_min is minutes (0: no leases), "
                                "missed a whole number") from None
    if refresh_min <= 0:
        return None
    if missed < 1:
        raise CvmfsSettingError("cvmfs.cache.alien.lease.missed is 1 or more (refreshes missed before a lease is stale)")
    refresh_s = max(int(refresh_min * 60), 1)
    return {"refresh_s": refresh_s, "stale_after_s": refresh_s * missed}


def _alien(alien: dict, mode: str) -> dict | None:
    """The alien cache settings: the folder in use, the read-only one below it, write, upper quota."""
    caches = {str(k): v for k, v in (alien.get("caches") or {}).items() if v}
    if alien.get("dir"):
        caches.setdefault("default", alien["dir"])
    use = alien.get("use") or ("default" if "default" in caches else None)
    out = {"caches": caches, "use": use, "lower": alien.get("lower"), "write": bool(alien.get("write", False)),
           "upper_quota_mb": alien.get("upper_quota_mb"), "group_writable": alien.get("group_writable", True),
           "if_unusable": alien.get("if_unusable") or "refuse", "lease": lease_settings(alien)}
    if mode != "alien":
        return out
    if not caches:
        raise CvmfsSettingError("cvmfs.cache.mode alien needs cvmfs.cache.alien.caches (or .dir) in user/config.yaml")
    if use not in caches:
        raise CvmfsSettingError(f"cvmfs.cache.alien.use is {use!r}; set it to one of {', '.join(caches)}")
    if out["lower"] is not None:
        if out["lower"] not in caches or out["lower"] == use:
            raise CvmfsSettingError(f"cvmfs.cache.alien.lower is {out['lower']!r}; it names another cache of "
                                    f"{', '.join(caches)} (not the one in use, {use})")
        if not out["write"]:
            raise CvmfsSettingError("cvmfs.cache.alien.lower needs write: true (the cache in use is the "
                                    "written layer above it)")
    if out["if_unusable"] != "refuse":
        raise CvmfsSettingError("cvmfs.cache.alien.if_unusable: only 'refuse' is supported")
    for name, path in caches.items():
        if not str(path).startswith("/"):
            raise CvmfsSettingError(f"cvmfs.cache.alien.caches.{name} must be an absolute path (got {path!r})")
    caches.update({name: os.path.normpath(str(path)) for name, path in caches.items()})
    out["dir"] = caches[use]
    out["lower_dir"] = caches[out["lower"]] if out["lower"] else None
    return out


# ---- what Ferret adds to cvmfsexec's default.local ------------------------------------------------------

def _line(key: str, value) -> str:
    """KEY='value' for the default.local heredoc: ${area}, ${dist} and ${sock} stay for the shell,
    other $, ` and \\ are escaped."""
    text = str(value).replace("\\", "\\\\").replace("`", "\\`").replace("$", "\\$")
    for var in SHELL_VARS:
        text = text.replace("\\" + var, var)
    return f'{key}="{text}"' if any(var in text for var in SHELL_VARS) else f"{key}='{text}'"


def _ram_lines(name: str = "ram") -> list[str]:
    """The in-memory cache instance: CVMFS's cvmfs_cache_ram plugin, started by the first client of the
    mount and stopped by the last; its size and socket are in ${area}/cache_ram.conf (the mount script).
    It is started through ${area}/cache_ram.sh, which sets the libraries (dist/usr/lib64, where
    libcvmfs_cache is) and keeps its messages in cache_ram.stderr.log."""
    return [_line(f"CVMFS_CACHE_{name}_TYPE", "external"),
            # the plugin in the unpacked dist/ (Crux, 2026-12-05: /var/tmp/... was relocated by mountrepo to
            # <dist>/var/tmp/... and the plugin never started; see AREA)
            # ... started through the mount script's launcher, cache_ram.sh (the client's libraries, its
            # messages kept; Crux, 2026-12-05: the plugin ran by hand but CVMFS couldn't connect to it)
            _line(f"CVMFS_CACHE_{name}_CMDLINE", f"{AREA}/cache_ram.sh,{AREA}/cache_ram.conf"),
            _line(f"CVMFS_CACHE_{name}_LOCATOR", f"unix={SOCK}")]


def _tiered(upper: str, lower: str, lower_readonly: bool) -> list[str]:
    """CVMFS's tiered cache 'ferret': a fast upper layer in front of a lower one."""
    return [_line("CVMFS_WORKSPACE", f"{AREA}/workspace"), _line("CVMFS_CACHE_PRIMARY", "ferret"),
            _line("CVMFS_CACHE_ferret_TYPE", "tiered"), _line("CVMFS_CACHE_ferret_UPPER", upper),
            _line("CVMFS_CACHE_ferret_LOWER", lower),
            _line("CVMFS_CACHE_ferret_LOWER_READONLY", "yes" if lower_readonly else "no")]


def _posix(name: str, *, alien: str | None = None, base: str | None = None, quota=None) -> list[str]:
    """A posix cache instance: an alien folder (unmanaged, no quota), or a managed folder (base)."""
    if alien:
        return [_line(f"CVMFS_CACHE_{name}_TYPE", "posix"), _line(f"CVMFS_CACHE_{name}_ALIEN", alien),
                _line(f"CVMFS_CACHE_{name}_SHARED", "no"), _line(f"CVMFS_CACHE_{name}_QUOTA_LIMIT", "-1")]
    lines = [_line(f"CVMFS_CACHE_{name}_TYPE", "posix"), _line(f"CVMFS_CACHE_{name}_BASE", base),
             _line(f"CVMFS_CACHE_{name}_SHARED", "yes")]
    return lines + ([_line(f"CVMFS_CACHE_{name}_QUOTA_LIMIT", quota)] if quota else [])


def repo_lines(cfg: dict) -> list[str]:
    """The lines written to dist/etc/cvmfs/config.d/<repo>.local for each mounted repository: the
    server and proxy from the config (cvmfs.server_url, cvmfs.http_proxy), when set. CVMFS reads that
    file last, after the config repository's domain.d/ and config.d/ files and cvmfsexec's own
    config.d/config-osg.opensciencegrid.org.conf, which set CVMFS_SERVER_URL again after default.local
    (Crux, 2026-12-05: a server in default.local was never used). Empty when neither is set: then
    CVMFS uses the servers of cvmfsexec's own config. A ";" list in server_url is tried in order."""
    lines = []
    if cfg["server_url"]:
        lines.append(_line("CVMFS_SERVER_URL", cfg["server_url"]))
    if cfg["http_proxy"]:
        lines.append(_line("CVMFS_HTTP_PROXY", cfg["http_proxy"]))
    return ["# ---- added by Ferret: cvmfs.server_url / cvmfs.http_proxy from the config"] + lines if lines else []


def local_lines(cfg: dict) -> list[str]:
    """The lines appended to cvmfsexec's dist/etc/cvmfs/default.local, in order (later lines win):
    the pinned server and proxy, the cache mode's lines, then cvmfs.client. ${area} is the mount's
    work area, ${dist} the unpacked dist/ and ${sock} the RAM plugin's socket (the shell fills them in)."""
    c, a, mem = cfg["cache"], cfg["alien"], cfg["cache"].get("memory")
    lines = [f"# ---- added by Ferret: cvmfs.cache.mode {c['mode']}"
             + (f", in memory {mem['size']}" if mem else "") + " (see cvmfs_config.py)"]
    if cfg["server_url"]:
        lines.append(_line("CVMFS_SERVER_URL", cfg["server_url"]))
    if cfg["http_proxy"]:
        lines.append(_line("CVMFS_HTTP_PROXY", cfg["http_proxy"]))
    if c["mode"] in ("node", "task") and not mem:
        lines.append(_line("CVMFS_CACHE_BASE", f"{AREA}/cache"))
        if c["quota_mb"]:
            lines.append(_line("CVMFS_QUOTA_LIMIT", c["quota_mb"]))
    elif c["mode"] in ("node", "task") and mem["over_disk"]:   # RAM in front of the mount's disk cache
        lines += _tiered("ram", "disk", lower_readonly=False) + _ram_lines() \
            + _posix("disk", base=f"{AREA}/cache", quota=c["quota_mb"])
    elif c["mode"] in ("node", "task"):                          # RAM only
        lines += [_line("CVMFS_WORKSPACE", f"{AREA}/workspace"), _line("CVMFS_CACHE_BASE", f"{AREA}/workspace"),
                  _line("CVMFS_CACHE_PRIMARY", "ram")] + _ram_lines()
    elif mem:                                                    # RAM in front of the alien cache
        lines += _tiered("ram", "alien", lower_readonly=not a["write"]) + _ram_lines() + _posix("alien", alien=a["dir"])
    elif not a["write"]:                          # read the alien cache, never write it: tiered
        lines += _tiered("upper", "alien", lower_readonly=True) \
            + _posix("upper", base=f"{AREA}/upper", quota=a["upper_quota_mb"]) + _posix("alien", alien=a["dir"])
    elif a["lower_dir"]:                          # write the cache in use, read the lower one
        lines += _tiered("use", "lower", lower_readonly=True) \
            + _posix("use", alien=a["dir"]) + _posix("lower", alien=a["lower_dir"])
    else:                                         # the alien cache, written
        lines += [_line("CVMFS_ALIEN_CACHE", a["dir"]), _line("CVMFS_QUOTA_LIMIT", "-1"),
                  _line("CVMFS_SHARED_CACHE", "no"), _line("CVMFS_WORKSPACE", f"{AREA}/workspace"),
                  _line("CVMFS_CACHE_BASE", f"{AREA}/workspace")]
    lines += [_line(k, v) for k, v in cfg["client"].items()]
    return lines


def describe(cfg: dict, n_task_per_node: int = 1) -> list[str]:
    """For `adopt show` and `vet`: the cache mode, where it goes, and what it may use."""
    c, a = cfg["cache"], cfg["alien"]
    quota = f"{c['quota_mb']} MB" if c["quota_mb"] else "CVMFS's default (4000 MB)"
    out = [f"server {cfg['server_url'] or 'from cvmfsexec'}, proxy {cfg['http_proxy'] or 'from cvmfsexec (auto)'}"]
    if c["mode"] == "alien":
        how = ("read-only, a per-node cache in front of it" if not a["write"] else
               f"written, over {a['lower']} ({a['lower_dir']}) read-only" if a["lower_dir"] else "written")
        out.append(f"cache: alien {a['use']} = {a['dir']} ({how}); work areas in {c['base']}")
        if lease := a.get("lease"):
            out.append(f"lease: each node keeps .ferret/users/<run>.node<N> in the alien cache, touched every "
                       f"{lease['refresh_s']} s (stale after {lease['stale_after_s']} s); upkeep setup and clean --apply refuse (or --wait) while it is live")
    else:
        each = "node" if c["mode"] == "node" else "task"
        n = 1 if each == "node" else max(1, n_task_per_node)
        total = f"; up to {n} x {quota} per node" if each == "task" and c["quota_mb"] else ""
        out.append(f"cache: one per {each} in {c['base']}, quota {quota}{total}")
    if mem := c.get("memory"):
        per = "task" if c["mode"] == "task" else "node"
        n = max(1, n_task_per_node) if per == "task" else 1
        front = ("in front of the alien cache" if c["mode"] == "alien" else
                 "in front of the disk cache above" if mem["over_disk"] else "instead of a disk cache")
        out.append(f"memory: {mem['size']}{' MB' if mem['size'].isdigit() else ' of RAM'} per {per} "
                   f"({n} per node), {front}; counts against the job's memory")
        if cfg.get("ram_plugin_found") is False:
            out.append(f"WARNING: site discovery found no in-memory cache plugin in {cfg['exe']}: the mount "
                       "will stop; rebuild it with scripts/build_cvmfsexec.sh, or turn cvmfs.cache.memory off")
    if cfg["client"]:
        out.append("client: " + ", ".join(f"{k}={v}" for k, v in cfg["client"].items()))
    return out
