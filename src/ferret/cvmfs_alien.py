"""Upkeep of a CVMFS alien cache: `ferret cvmfs alien setup | check | clean | report`.

An alien cache is one folder on the facility's shared file system that every job's CVMFS client
reads from and adds to (production jobs too). Ordinary jobs never create, check or clean it; this
module does, with one small job submitted through GlobusIRI (Ferret runs on the submit host, the
folder lives on the facility). The job itself is templates/ferret_cvmfs_alien.sh, which reads its
settings from ALIEN_* variables and writes alien_report.txt (key=value lines); for `clean` also
alien_clean_list.txt.gz (size<TAB>path of every file listed or removed).

Settings: `cvmfs.cache.alien` in the site profile (dir, group, upkeep.*), overridable in
user/config.yaml; command-line options win. See the plan in the project docs
(claude/cvmfs-cache-modes-plan.md, section 10).
"""
from __future__ import annotations

import json
import shlex
from dataclasses import asdict, dataclass, field
from pathlib import Path

from .exitcodes import ALIEN

ACTIONS = ("setup", "check", "clean")
AGE_BY = ("atime", "mtime")
SCRIPT = "ferret_cvmfs_alien.sh"             # the job's input (templates/ferret_cvmfs_alien.sh)
REPORT = "alien_report.txt"                  # what the job writes, staged back
CLEAN_LIST = "alien_clean_list.txt.gz"       # clean: the files listed (or removed)
LEASE_STALE_DEFAULT_S = 900                  # leases off in the profile: still judge any that are there
UPKEEP_DEFAULTS = {"queue": None, "walltime": "30m", "txn_max_age_min": 120, "max_age_days": None,
                   "age_by": "atime"}


class AlienError(ValueError):
    """A bad setting or a job that did not bring its report back (the CLI prints it as one message)."""


@dataclass
class Upkeep:
    """One upkeep job: the action and every setting it runs with (settings, then the command line)."""
    action: str
    dir: str
    group: str | None = None
    fix_perms: bool = False
    count: bool = False
    write_test: bool = True
    txn_age_min: int = 120
    max_age_days: float | None = None
    age_by: str = "atime"
    apply: bool = False
    wait: bool = False                              # setup, clean --apply: wait for live leases to end
    wait_min: float | None = None                   # ... for at most this long (None: half the walltime)
    lease_stale_s: int = 900                        # a lease file that does not say when it is stale
    queue: str | None = None
    walltime: str = "30m"
    sources: dict = field(default_factory=dict)     # where dir, group and each upkeep value came from

    def wait_s(self) -> int:
        """How long the job waits for live leases: --wait MIN, else half its walltime."""
        from .timeutil import parse_duration
        if not self.wait:
            return 0
        if self.wait_min is not None:
            return int(self.wait_min * 60)
        return int((parse_duration(self.walltime, bare="m") or 1800) / 2)

    def env(self) -> dict[str, str]:
        """The job's ALIEN_* variables (see the script's header)."""
        from .timeutil import parse_duration
        return {
            "ALIEN_ACTION": self.action, "ALIEN_DIR": self.dir, "ALIEN_GROUP": self.group or "",
            "ALIEN_FIX_PERMS": "1" if self.fix_perms else "0", "ALIEN_COUNT": "1" if self.count else "0",
            "ALIEN_WRITE_TEST": "1" if self.write_test else "0", "ALIEN_TXN_AGE_MIN": str(self.txn_age_min),
            "ALIEN_MAX_AGE_DAYS": "" if self.max_age_days is None else f"{self.max_age_days:g}",
            "ALIEN_AGE_BY": self.age_by, "ALIEN_APPLY": "1" if self.apply else "0",
            # a lock older than this job's walltime was left by a killed job
            "ALIEN_LOCK_STALE_S": str(int(parse_duration(self.walltime, bare="m") or 3600)),
            # jobs' leases (cvmfs.cache.alien.lease): when one counts as stale, and whether to wait
            "ALIEN_LEASE_STALE_S": str(self.lease_stale_s),
            "ALIEN_WAIT": "1" if self.wait else "0", "ALIEN_WAIT_S": str(self.wait_s()),
        }


def settings(site: dict, cache: str | None = None) -> dict:
    """The site's `cvmfs.cache.alien` block, with the upkeep defaults filled in, and `dir` set to the
    folder of the named cache (`cache`, else `use`; `dir` alone is the single-cache shorthand)."""
    alien = dict((((site.get("cvmfs") or {}).get("cache") or {}).get("alien")) or {})
    alien["upkeep"] = {**UPKEEP_DEFAULTS, **(alien.get("upkeep") or {})}
    caches = {str(k): v for k, v in (alien.get("caches") or {}).items() if v}
    if alien.get("dir"):
        caches.setdefault("default", alien["dir"])
    name = cache or alien.get("use") or ("default" if "default" in caches else None)
    if cache and cache not in caches:
        raise AlienError(f"no alien cache named {cache!r} in cvmfs.cache.alien.caches"
                         + (f" (have: {', '.join(caches)})" if caches else ""))
    alien["dir"] = caches.get(name) if name else None
    alien["cache_name"] = name
    return alien


def resolve(site: dict, action: str, **options) -> Upkeep:
    """The upkeep job for `action`: the site's settings, then `options` (command-line values; None
    means not given). Refuses a bad action, a missing or relative folder, or bad ages."""
    from .timeutil import parse_duration
    if action not in ACTIONS:
        raise AlienError(f"unknown action {action!r} (one of {', '.join(ACTIONS)})")
    alien = settings(site, options.pop("cache", None))
    up = alien["upkeep"]
    where = (f"cvmfs.cache.alien in the {site.get('profile') or 'site'} profile"
             + (f" (cache {alien['cache_name']})" if alien.get("cache_name") else ""))
    picked, sources = {}, {}
    for key, setting in (("dir", alien.get("dir")), ("group", alien.get("group")),
                         ("queue", up.get("queue") or site.get("default_queue")), ("walltime", up.get("walltime")),
                         ("txn_age_min", up.get("txn_max_age_min")), ("max_age_days", up.get("max_age_days")),
                         ("age_by", up.get("age_by"))):
        given = options.pop(key, None)
        picked[key] = given if given is not None else setting
        sources[key] = "command line" if given is not None else where
    flags = {k: v for k, v in options.items() if v is not None}
    unknown = set(flags) - {"fix_perms", "count", "write_test", "apply", "wait", "wait_min"}
    if unknown:
        raise AlienError(f"unknown option(s) {', '.join(sorted(unknown))}")
    folder = str(picked["dir"] or "")
    if not folder:
        raise AlienError(f"no alien cache folder: set cvmfs.cache.alien.caches (and use) or .dir for site "
                         f"{site.get('profile')} in user/config.yaml, or give --cache NAME or --dir")
    if not folder.startswith("/"):
        raise AlienError(f"the alien cache folder must be an absolute path (got {folder!r}, from {sources['dir']})")
    if picked["age_by"] not in AGE_BY:
        raise AlienError(f"age_by is one of {', '.join(AGE_BY)} (got {picked['age_by']!r})")
    if int(picked["txn_age_min"]) < 1:
        raise AlienError("the txn/ age must be at least 1 minute")
    if picked["max_age_days"] is not None and float(picked["max_age_days"]) <= 0:
        raise AlienError("max_age_days must be more than 0 (or not set, to keep every object)")
    if parse_duration(picked["walltime"], bare="m") is None:
        raise AlienError(f"walltime {picked['walltime']!r} is not a duration (30m, 1h, 01:00:00)")
    if flags.get("wait") and action == "check":
        raise AlienError("--wait is for setup and clean --apply (check only lists the leases)")
    if flags.get("wait_min") is not None and flags["wait_min"] < 0:
        raise AlienError("--wait MIN is 0 or more minutes")
    from .cvmfs_config import CvmfsSettingError, lease_settings
    try:
        lease = lease_settings(alien)
    except CvmfsSettingError as exc:
        raise AlienError(str(exc)) from None
    return Upkeep(action=action, dir=folder.rstrip("/") or "/", group=picked["group"],
                  txn_age_min=int(picked["txn_age_min"]),
                  max_age_days=None if picked["max_age_days"] is None else float(picked["max_age_days"]),
                  age_by=picked["age_by"], queue=picked["queue"], walltime=str(picked["walltime"]),
                  lease_stale_s=lease["stale_after_s"] if lease else LEASE_STALE_DEFAULT_S,
                  sources=sources, **flags)


# ---- the job ------------------------------------------------------------------------------------

def script_text() -> str:
    """The job script (your copy in $FERRET_HOME/templates if there is one)."""
    from .configs import template_path
    return template_path(SCRIPT).read_text()


def command(up: Upkeep, site: dict) -> str:
    """The job's command: find and enter the run directory, set ALIEN_*, run the script, exit with its code."""
    from .jobscript import header_lines, job_start_lines
    return "\n".join([
        *header_lines(),
        f"# ferret cvmfs alien {up.action}: {up.dir}",
        "set +eu",
        *job_start_lines([SCRIPT], (site.get("storage") or {}).get("work_root")),
        *(f"export {k}={shlex.quote(v)}" for k, v in up.env().items()),
        f'bash "$FERRET_RUN_DIR/{SCRIPT}"; rc=$?',
        'ferret_log "alien cache ' + up.action + ': exit $rc (report: alien_report.txt)"',
        "exit $rc"]) + "\n"


def job_bundle(site: dict, up: Upkeep, out_dir: str | Path, run_name: str | None = None) -> Path:
    """Write the upkeep job's bundle: globusiri_job.yaml, the script, workflow_summary.json."""
    import yaml

    from . import __version__
    from .env import stamp
    from .site import require_shared
    require_shared(site, "job_defaults.project", "the alien cache upkeep job (the scheduler account)")
    run_name = run_name or f"cvmfs-alien-{up.action}"
    out = Path(out_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    (out / SCRIPT).write_text(script_text())
    batch = site.get("batch") or {}
    res = {"project": batch.get("account"), "queue": up.queue, "n_node": 1, "n_process_per_node": 1,
           "duration": up.walltime}
    if batch.get("custom_attributes"):
        res["custom_attributes"] = dict(batch["custom_attributes"])
    stageout = [REPORT] + ([CLEAN_LIST] if up.action == "clean" else [])
    job = {"site": site["globusiri_site"], "name": run_name, "template_file": "shell_job_template.sh",
           "template_vars": {"command": command(up, site)},
           "resources": {k: v for k, v in res.items() if v is not None},
           "inputs": {SCRIPT: str(out / SCRIPT)},
           "staging": {"e2e": {"enabled": False}, "https_stageout": {"stdout_stderr": True, "files": stageout}},
           "cleanup": {"remote_run_dir": False, "e2e_stagein": False}}
    (out / "globusiri_job.yaml").write_text(
        f"# ferret {__version__}: alien cache {up.action} for {site.get('name')}\n"
        + yaml.safe_dump(job, sort_keys=False, width=200))
    (out / "workflow_summary.json").write_text(json.dumps(
        {"run_name": run_name, "kind": "cvmfs_alien", "action": up.action, "site": site.get("profile"),
         "upkeep": {k: v for k, v in asdict(up).items() if k != "sources"}, "generated": stamp(),
         "ferret_version": __version__}, indent=2))
    return out


def run(site: dict, up: Upkeep, out_root: str | Path, poll_s: int = 60, wait: bool = True, log=print) -> dict:
    """Submit the upkeep job; unless not `wait`, wait for it and read its report (saved under out_root/<run id>)."""
    from .env import bundle_dir
    from .monitor import watch
    from .submit import submit
    bundle = job_bundle(site, up, bundle_dir(site.get("profile"), f"cvmfs-alien-{up.action}"))
    res = submit(bundle)
    run_id = res.get("run_id")
    if res.get("failed_steps") is not None or not run_id:
        raise AlienError(f"upkeep job not submitted: {res.get('message') or res}")
    log(f"alien cache {up.action} job {run_id} submitted for {up.dir}")
    if not wait:
        log(f"not waiting; read it later with: ferret cvmfs alien report {run_id}")
        return {"run_id": run_id, "status": "submitted"}
    log(f"waiting (poll {poll_s} s)")
    st = watch(run_id, poll_s=poll_s, log=log)
    return report_run(run_id, out_root, log=log, state=st)


# ---- reading the report -------------------------------------------------------------------------

def _value(text: str):
    """A reported value: an int or float when it is one, else the text."""
    for kind in (int, float):
        try:
            return kind(text)
        except ValueError:
            pass
    return text


def parse_report(text: str) -> dict:
    """alien_report.txt -> {key: value}, numbers as numbers, in the order written."""
    out = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = _value(value)
    return out


def report_run(run: str | Path, out_root: str | Path, log=print, state: dict | None = None) -> dict:
    """The report of a finished upkeep run (run id or folder): saved as alien.json and alien.md."""
    from .runs import run_dir
    rdir = run_dir(run)
    report_file = rdir / REPORT if rdir else None
    if not report_file or not report_file.exists():
        st = state or {}
        raise AlienError(f"run {run}: no {REPORT}" + (f" (it ended {st.get('status')})" if st else "")
                         + (f" in {rdir}; see the job's stdout/stderr there" if rdir else "; run not found"))
    report = parse_report(report_file.read_text())
    report["run_id"] = Path(str(run)).name
    out = Path(out_root) / report["run_id"]
    out.mkdir(parents=True, exist_ok=True)
    (out / "alien.json").write_text(json.dumps(report, indent=1))
    (out / "alien.md").write_text(to_markdown(report))
    if (rdir / CLEAN_LIST).exists():
        (out / CLEAN_LIST).write_bytes((rdir / CLEAN_LIST).read_bytes())
    log(f"wrote {out / 'alien.json'}, {out / 'alien.md'}")
    return report


def exit_code(report: dict) -> int:
    """The job's verdict as an ALIEN code (ok, problems, refused, locked; anything else: error)."""
    return {"ok": ALIEN.OK, "problems": ALIEN.PROBLEMS, "refused": ALIEN.REFUSED,
            "locked": ALIEN.LOCKED, "busy": ALIEN.BUSY}.get(str(report.get("status")), ALIEN.ERROR)


def _inodes(free, total) -> str:
    """'; inodes: F free of T (P % used)', or '' when df gave none (some file systems have no count)."""
    if not isinstance(total, int) or total <= 0 or not isinstance(free, int):
        return ""
    return f"; inodes: {free:,} free of {total:,} ({100 * (total - free) / total:.0f} % used)"


def _limit(r: dict, who: str, what: str, show) -> str:
    """A quota's hard limit (else its soft one), shown with `show`, with the share used; 'no limit' at 0."""
    hard, soft, used = (r.get(f"lfs_{who}_{what}_{k}") for k in ("hard", "soft", "used"))
    limit = hard if isinstance(hard, int) and hard > 0 else soft if isinstance(soft, int) and soft > 0 else None
    if limit is None:
        return "no limit"
    share = f" ({100 * used / limit:.0f} %)" if isinstance(used, int) else ""
    return f"{show(limit)}{share}"


def to_markdown(r: dict) -> str:
    """A short page: what was done, the verdict, then every reported value."""
    def gb(kb):
        return f"{kb / 1024 ** 2:.1f} GB" if isinstance(kb, (int, float)) else "?"
    lines = [f"# Alien cache {r.get('action')}: {r.get('status')}", "",
             f"- folder: `{r.get('dir')}`", f"- on {r.get('host')} at {r.get('when')} (run {r.get('run_id')})"]
    if r.get("reason"):
        lines.append(f"- **{r['reason']}**")
    if "exists" in r:
        lines.append(f"- owner {r.get('owner')}, group {r.get('group')}, mode {r.get('mode')} "
                     f"(setgid {r.get('setgid')}, group-writable {r.get('group_writable')}); "
                     f"layout {r.get('layout_hex_dirs')}, txn {r.get('layout_txn')}; write test {r.get('write', 'skipped')}; "
                     f"access times recorded: {r.get('atime_updates', '?')}")
        oldest = f" (oldest {r['txn_oldest_min']} min)" if r.get("txn_oldest_min") else ""
        lines.append(f"- leftovers: txn {r.get('txn_files', '?')} files{oldest}, "
                     f"quarantaine {r.get('quarantaine_files', '?')}")
        lines.append(f"- file system {r.get('fs_type')}: {gb(r.get('fs_avail_kb'))} free of {gb(r.get('fs_size_kb'))}"
                     + _inodes(r.get("fs_inodes_free"), r.get("fs_inodes")))
        for who in ("group", "user"):                # Lustre quotas: space, and files (one per object)
            if f"lfs_{who}_files_used" in r:
                lines.append(f"- {who} quota: space {gb(r.get(f'lfs_{who}_kb_used'))} of {_limit(r, who, 'kb', gb)}; "
                             f"files {r[f'lfs_{who}_files_used']} of {_limit(r, who, 'files', str)}")
    if "leases_live" in r:                      # the jobs using the cache (cvmfs.cache.alien.lease)
        lines.append(f"- jobs using it: {r['leases_live']} live lease(s), {r.get('leases_stale', 0)} stale"
                     + (f" ({r['clean_stale_leases_removed']} stale removed)" if r.get("clean_stale_leases_removed") else "")
                     + (f"; waited {r['waited_s']} s" if "waited_s" in r else ""))
        lines += [f"  - `{k[len('lease.'):]}`: {v}" for k, v in r.items() if k.startswith("lease.")]
    if "objects" in r:
        lines.append(f"- objects: {r['objects']} ({r.get('objects_bytes', 0) / 1e9:.1f} GB), "
                     f"{r.get('objects_not_mine', 0)} added by others")
        # the age buckets don't overlap: under 1 day, 1-7 days, 7-30, 30-90, older
        labels = (("1d", "<1d"), ("7d", "1-7d"), ("30d", "7-30d"), ("90d", "30-90d"), ("older", ">90d"))
        for what, key in (("last used", "used"), ("cached", "cached")):
            ages = [f"{label} {r[f'objects_{key}_within_{k}']}" for k, label in labels
                    if f"objects_{key}_within_{k}" in r]
            if ages:
                lines.append(f"- {what}: " + ", ".join(ages))
    if "clean_total_files" in r:
        applied = str(r.get("clean_apply", "")).startswith("yes")
        days = r.get("clean_max_age_days")
        objects = (f"objects not {'used' if r.get('clean_age_by') == 'atime' else 'cached'} for {days} days: "
                   f"{r.get('clean_objects_files', 0)}" if days not in (None, "", "off") else "objects: age clean off")
        lines.append(f"- {'removed' if applied else 'would remove (list only; --apply removes)'}: "
                     f"{r['clean_total_files']} files, {r.get('clean_total_bytes', 0) / 1e6:.1f} MB "
                     f"(txn/quarantaine older than {r.get('clean_txn_age_min')} min: {r.get('clean_txn_files')}; {objects})")
    lines += ["", "| key | value |", "|---|---|", *(f"| {k} | {v} |" for k, v in r.items())]
    return "\n".join(lines) + "\n"
