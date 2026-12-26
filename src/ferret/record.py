"""Job record: scheduler, timing, hardware and storage facts of one job, for any job (`--record`).

In the job (opt-in, a few seconds at each end; a failed probe never changes the job's exit code):
    ferret_record start            rank 0: scheduler view, host, storage; each node: hardware
                                   (each call in a subshell: nothing it does can end the job)
    <the job's own script>
    ferret_record end <rc>         rank 0: scheduler view and storage again, exit code -> jobrecord.tgz
The collectors are templates/jobinfo.sh.j2, shared with the discovery job and with projects that
build their own job scripts (collectors()).

On this machine, `ferret record RUN` reads jobrecord.tgz and the GlobusIRI run directory
(state.json, iri_job_report.json) and writes job_record.json (schema ferret.job_record/v1,
scheduler-neutral names) plus a two-line summary.
"""
from __future__ import annotations

import tempfile
from pathlib import Path

from . import payload_exit
from .archive import safe_extract
from .parsers import (first_event, globusiri_block, hardware_block, load_timeline, scheduler_block, storage_block,
                      stop_block, task_cgroups_block, usage_block)
from .schedulers import for_site
from .timeutil import epoch_iso, iso_epoch, seconds_between, span_hms

SCHEMA = "ferret.job_record/v1"
SCRIPT = "ferret_record.sh"         # the collectors, uploaded with the job
# The parts of a job record (record.<part> in configs/outputs/outputs.yaml), in collection order.
# record.<part> outputs. All but `usage` are collected by ferret_record.sh; `usage` is measured
# around each task by the batch script (adopt_batch.sh.j2) into jobinfo/usage.tsv.
PARTS = ("timeline", "scheduler", "env", "nodes", "software", "container", "storage", "usage")
ARCHIVE = "jobrecord.tgz"           # what the job stages out


# ======================================================================== in the job

def _cvmfs_facts(site: dict) -> dict:
    """What the collectors need from the cvmfs: block: the cvmfsexec file, the shared cache root to
    count (base lustre), and the URLs to time: probe_urls plus the pinned server's atlas.cern.ch manifest."""
    from .cvmfs_config import RAM_PLUGIN, CvmfsSettingError, resolve
    try:
        cv = resolve(site)
    except CvmfsSettingError:
        return {"exe": None, "count_root": None, "probe_urls": [], "ram_plugin": RAM_PLUGIN}
    urls = list(cv["probe_urls"])
    if cv["server_url"] and "@fqrn@" in cv["server_url"]:
        first = cv["server_url"].split(";")[0]          # a ";" list: its first server
        pinned = first.replace("@fqrn@", "atlas.cern.ch").rstrip("/") + "/.cvmfspublished"
        urls = [pinned] + [u for u in urls if u != pinned]
    return {"exe": cv["exe"], "count_root": cv["cache"]["lustre_root"] if cv["cache"]["base"] == "lustre" else None,
            "probe_urls": urls, "ram_plugin": RAM_PLUGIN}          # discovery: is the plugin in its dist/


# The services whose IP families discovery probes (network_ip.probes): name -> where it comes from.
NETWORK_TARGETS = (("frontier_server", "the first serverurl of network.frontier_server"),
                   ("frontier_proxy", "the first proxyurl of network.frontier_server"),
                   ("cvmfs_proxy", "cvmfs.http_proxy, else network.proxy"))
DEFAULT_PORTS = {"http": 80, "https": 443}


def host_port(url: str) -> tuple[str, int] | None:
    """'http://host:port/path' -> (host, port); the scheme's port when none is given; None if not a URL."""
    from urllib.parse import urlsplit
    try:
        u = urlsplit(url.strip())
        host, port = u.hostname, u.port or DEFAULT_PORTS.get(u.scheme)
    except ValueError:
        return None
    return (host, int(port)) if host and port else None


def network_targets(site: dict) -> list[dict]:
    """The Frontier server and proxy and the CVMFS proxy, as {name, host, port}, from the site's
    settings (with user/config.yaml); a setting that is missing or not a URL is left out."""
    import re

    from .cvmfs_config import CvmfsSettingError, resolve
    net = site.get("network") or {}
    frontier = str(net.get("frontier_server") or "")
    urls = {"frontier_server": (re.findall(r"\(serverurl=([^)]+)\)", frontier) or [""])[0],
            "frontier_proxy": (re.findall(r"\(proxyurl=([^)]+)\)", frontier) or [""])[0]}
    try:
        cvmfs_proxy = resolve(site).get("http_proxy") or ""
    except CvmfsSettingError:
        cvmfs_proxy = ""
    # CVMFS_HTTP_PROXY: groups split by ';', alternatives by '|'; DIRECT means none
    first = re.split(r"[;|]", cvmfs_proxy)[0].strip() if cvmfs_proxy else ""
    urls["cvmfs_proxy"] = first if first and first.upper() != "DIRECT" else str(net.get("proxy") or "")
    out = []
    for name, _source in NETWORK_TARGETS:
        hp = host_port(urls[name]) if urls[name] else None
        if hp:
            out.append({"name": name, "host": hp[0], "port": hp[1]})
    return out


def collectors(site: dict, run_name: str, parts: list[str] | tuple[str, ...] = PARTS) -> str:
    """The collector functions for a site (bash, to be sourced by a job script); `ferret_record`
    collects only `parts` (default: all; outputs.record_parts() for an adopted job)."""
    from .templating import env
    unknown = sorted(set(parts) - set(PARTS))
    if unknown:
        raise ValueError(f"unknown job-record part(s) {', '.join(unknown)} (parts: {', '.join(PARTS)})")
    project_root = (site.get("storage") or {}).get("project_root") or "$FERRET_RUN_DIR"
    return env().get_template("jobinfo.sh.j2").render(site=site, sched=for_site(site), run_name=run_name,
                                                       project_root=project_root, cvmfs=_cvmfs_facts(site),
                                                       net_targets=network_targets(site),
                                                       parts=[p for p in PARTS if p in parts])


def before_lines() -> list[str]:
    return ["# ---- ferret --record: job record, before the job (best effort) ----",
            f'( . "$FERRET_RUN_DIR/{SCRIPT}" && ferret_record start ) 2>/dev/null || true']


def after_lines() -> list[str]:
    return ["# ---- ferret --record: after the job ----",
            f'( . "$FERRET_RUN_DIR/{SCRIPT}" && ferret_record end "$rc" ) 2>/dev/null || true']


# ======================================================================== on this machine

def _first(*values):
    return next((v for v in values if v not in (None, "")), None)


def build(info_root: Path, run_dir: Path | None = None) -> dict:
    """Neutral job record from an extracted jobinfo/ tree and the GlobusIRI run directory."""
    info = info_root / "jobinfo" if (info_root / "jobinfo").is_dir() else info_root
    sched, gi = scheduler_block(info), globusiri_block(run_dir) or {}
    hw, storage = hardware_block(info), storage_block(info) or {}
    ev = load_timeline(info)
    rc_text = next((e["detail"][3:] for e in ev if e["event"] == "script_end" and e["detail"].startswith("rc=")), None)
    t0, t1 = first_event(ev, "script_start", "job"), first_event(ev, "script_end", "job")
    created, submitted = iso_epoch(gi.get("created_at")), iso_epoch(gi.get("submitted_at"))
    stage_done, finished = iso_epoch(gi.get("stageout_done_at")), iso_epoch(gi.get("finished_at"))
    c, s, e = sched.get("ctime_epoch"), sched.get("stime_epoch"), sched.get("obittime_epoch")
    req = sched.get("requested") or {}
    used = (sched.get("resources_used_at_end") or {}).get("walltime_s")
    wall_req = req.get("walltime_s")
    timeline = {
        "globusiri_run_created": epoch_iso(created), "iri_submit_accepted": epoch_iso(submitted),
        "sched_submit": epoch_iso(c), "sched_start": epoch_iso(s), "script_start": epoch_iso(t0),
        "script_end": epoch_iso(t1), "sched_end": epoch_iso(e),
        "results_downloaded": epoch_iso(stage_done), "run_finished": epoch_iso(finished),
    }
    durations = {
        "submit_latency": seconds_between(created, submitted), "queue_wait": seconds_between(c, s),
        "start_to_script": seconds_between(s, t0), "script_runtime": seconds_between(t0, t1),
        "walltime_used": used, "walltime_requested": wall_req,
        "walltime_used_fraction": round((seconds_between(t0, t1) or used or 0) / wall_req, 3) if wall_req and (t1 or used) else None,
        "submit_to_results": seconds_between(created, stage_done or finished),
        # Ferret's own collection (job format 19): on task 0, before the script and after it
        "record_before_script": seconds_between(t0, first_event(ev, "record_start_done", "job")),
        "record_after_script": seconds_between(t1, first_event(ev, "record_end_done", "job")),
    }
    nodes = [{"host": h, "cpu": n.get("model"), "sockets": n.get("sockets"),
              "cores": (n.get("sockets") or 0) * (n.get("cores_per_socket") or 0) or None,
              "threads": n.get("cpus"), "numa_domains": n.get("numa_nodes"), "memory_gb": n.get("mem_total_gb"),
              "os": n.get("os"), "kernel": n.get("kernel"), "load_at_start": n.get("loadavg_start"),
              "local_storage": n.get("local_storage"), "cgroup": _cgroup_summary(n.get("cgroup"))}
             for h, n in hw["nodes"].items()]
    end_usage = ((storage.get("end") or {}).get("usage") or {}).get("run_dir") or {}
    inodes = storage.get("inodes") or {}
    return {
        "schema": SCHEMA,
        "run_id": gi.get("run_id"), "site": gi.get("site"),
        "scheduler": sched.get("scheduler") or ("pbs" if sched.get("source") else None),
        "job_id": sched.get("job_id"), "iri_job_id": gi.get("iri_job_id"),
        "request": {"queue": _first(sched.get("queue"), req.get("qos")), "nodes": req.get("nodect"),
                    "cpus": req.get("ncpus"), "walltime_s": wall_req,
                    "project": sched.get("Account_Name") or sched.get("project"),
                    "constraint": req.get("constraint"), "select": req.get("select")},
        "timeline": timeline,
        "durations_s": durations,
        "exit": {"script": int(rc_text) if rc_text and rc_text.strip().lstrip("-").isdigit() else None,
                 "scheduler_state": sched.get("job_state"), "iri_exit_code": gi.get("exit_code"),
                 "globusiri_status": gi.get("status")},
        "nodes": nodes,
        "host": hw["host"],
        "container": hw.get("container"),
        "usage": usage_block(info),
        "payload": payload_exit.record_block(info),       # --payload-exit / --payload-exit-file
        "task_cgroups": task_cgroups_block(info),
        "stop": stop_block(info, _pilot_signal_codes()),
        "storage": storage_summary(storage, end_usage, inodes),
        "flags": ["timeline mixes the submit host and compute-node clocks (cross_host)"]
        if created and t0 else [],
        "raw": {"scheduler": sched, "globusiri": gi or None},
    }


def storage_summary(storage: dict, end_usage: dict, inodes: dict) -> dict:
    """The job record's storage section, at the end of the job:
    run_dir_*              the run directory: bytes, files, dirs, inodes (Ferret's .ferret/ not counted)
    ferret_scratch_inodes  Ferret's own .ferret/ (removed after the record is packed)
    inodes_total           the job's own inodes: the run directory + its CVMFS cache, when it has one
    quota                  the file counts against each quota scope (usr, prj, grp): end, limit,
                           fraction, change during the job
    quotas                 the full quota reports at the start and the end, {start|end: {scope: {...}}},
                           as the file system names its columns. For Lustre (lfs quota): kbytes,
                           kbytes_quota (the soft limit), kbytes_limit (the hard limit), files,
                           files_quota (soft), files_limit (hard), id, filesystem; 0 means no limit."""
    quotas = {tag: (storage.get(tag) or {}).get("quota") for tag in ("start", "end")}
    return {"run_dir_bytes": end_usage.get("bytes"),
            "run_dir_files": end_usage.get("files"), "run_dir_dirs": end_usage.get("dirs"),
            "run_dir_inodes": inodes.get("run_dir"),
            "ferret_scratch_inodes": inodes.get("ferret_scratch"),
            "inodes_total": inodes.get("total") if end_usage else None,
            "quota": {k: v for k, v in inodes.items() if k.startswith("quota_")},
            "quotas": {tag: q for tag, q in quotas.items() if q} or None}


def from_archive(tgz: Path, run_dir: Path | None = None) -> dict:
    """The record of one jobrecord.tgz (and the GlobusIRI run directory beside it, when it has one)."""
    with tempfile.TemporaryDirectory() as tmp:
        safe_extract(tgz, tmp)
        return build(Path(tmp), run_dir if run_dir and (run_dir / "state.json").exists() else None)


def from_run(run: str | Path) -> tuple[dict, Path | None]:
    """A run id / GlobusIRI run directory / jobrecord.tgz -> (record, the GlobusIRI run directory).
    The record lives in the run's run.json (ferret.runinfo); nothing else is written here."""
    from .runs import run_dir as find_run_dir
    p = Path(run).expanduser()
    if p.is_file() and p.name.endswith((".tgz", ".tar.gz")):
        tgz, rdir = p, p.parent
    else:
        rdir = find_run_dir(run)
        if not rdir:
            raise ValueError(f"{run}: no GlobusIRI run directory (looked in $GLOBUSIRI_WORK_DIR/runs)")
        tgz = rdir / ARCHIVE
        if not tgz.exists():
            raise ValueError(f"{tgz} not downloaded yet: was the job submitted with --record? "
                             f"(`ferret status {run}` downloads it when the run ends)")
    return from_archive(tgz, rdir), (rdir if (rdir / "state.json").exists() else None)


def summary(rec: dict) -> list[str]:
    """A few lines for people: the job, its nodes, the run directory, what the tasks used."""
    d, r, x = rec["durations_s"], rec["request"], rec["exit"]
    frac = d.get("walltime_used_fraction")
    lines = [f"{rec.get('job_id') or '?'} on {rec.get('site') or '?'} ({r.get('queue') or '?'}, "
             f"{r.get('nodes') or '?'} node(s)): queued {span_hms(d.get('queue_wait'))}, ran "
             f"{span_hms(d.get('script_runtime') or d.get('walltime_used'))} of {span_hms(d.get('walltime_requested'))}"
             + (f" ({frac:.0%})" if frac else "") + f", exit {x.get('script') if x.get('script') is not None else x.get('iri_exit_code')}"]
    for n in rec["nodes"][:4]:
        lines.append(f"node {n['host']}: {n.get('cpu') or '?'}, {n.get('sockets') or '?'} sockets, "
                     f"{n.get('cores') or '?'} cores, {n.get('numa_domains') or '?'} NUMA, {n.get('memory_gb') or '?'} GB")
        if cg := n.get("cgroup"):
            lines.append(f"  cgroup {cg['version'] or '?'} ({n.get('os') or '?'}, kernel {cg['kernel'] or '?'}): limit "
                         + (f"{_size(cg['limit_bytes'])} at {cg['limit_level']}" if cg["limit_bytes"] else "none found")
                         + f"; peak file {'yes' if cg['peak_file'] else 'no'}; OOM kills {cg['oom_kill']}")
    if line := _task_cgroups_line(rec.get("task_cgroups")):
        lines.append(line)
    if stop := rec.get("stop"):
        reason = f"; {stop['reason_name']} ({stop['reason_code']})" if stop.get("reason_name") else ""
        lines.append(f"stopped before the walltime: SIG{stop.get('signal')} at {stop.get('at')} on "
                     f"{len(stop.get('nodes') or [])} node(s){reason}")
    st = rec["storage"]
    if st.get("run_dir_bytes") is not None:
        if st.get("run_dir_files") is not None:
            text = f"run dir: {_size(st['run_dir_bytes'])}, {st['run_dir_files']} files, {st.get('run_dir_dirs')} directories"
        else:                              # a record from before files and directories were apart
            text = f"run dir: {_size(st['run_dir_bytes'])}, {st.get('run_dir_inodes')} files and directories"
        if st.get("ferret_scratch_inodes"):
            text += f" (+ {st['ferret_scratch_inodes']} in Ferret's .ferret/, removed at the end)"
        lines.append(text)
    before, after = d.get("record_before_script"), d.get("record_after_script")
    if before is not None or after is not None:
        lines.append(f"ferret's record: {_secs(before)} before the script, {_secs(after)} after it (task 0)")
    if job := (rec.get("usage") or {}).get("job"):
        lines.append(usage_line(job))
    if payload_line := payload_exit.summary_line(rec.get("payload")):
        lines.append(payload_line)
    return lines


def _pilot_signal_codes() -> dict:
    """The PanDA pilot's error code per signal (defaults.yaml walltime_stop.pilot_signal_codes)."""
    try:
        from .early_stop import settings
        return dict(settings().get("pilot_signal_codes") or {})
    except Exception:                        # noqa: BLE001  (a record is read even without settings)
        from .early_stop import DEFAULTS
        return dict(DEFAULTS["pilot_signal_codes"])


def _task_cgroups_line(rows: list[dict] | None) -> str | None:
    """One line on where the tasks ran: in the job's cgroup (the memory limit that applies), or not."""
    if not rows:
        return None
    paths = sorted({r["cgroup"] or "?" for r in rows})
    where = paths[0] if len(paths) == 1 else f"{len(paths)} cgroups"
    inside = [r["in_job_cgroup"] for r in rows]
    if all(v is None for v in inside):
        verdict = "the site names no job cgroup" if not any(r["job_cgroup"] for r in rows) else "job cgroup unknown"
    elif all(inside):
        verdict = "all in the job's cgroup"
    else:
        missing = sum(1 for v in inside if v is False)
        seen = {r["job_cgroup_seen"] for r in rows}
        verdict = f"{missing} not in the job's cgroup" + (" (it does not exist on the node)" if seen == {"no"} else "")
    return f"tasks' cgroup: {len(rows)} task(s) in {where}; {verdict}"


def _cgroup_summary(cg: dict | None) -> dict | None:
    """The job record's view of a node's memory cgroup (parsers.parse_cgroup, without the raw levels)."""
    if not cg:
        return None
    return {k: cg[k] for k in ("version", "kernel", "path", "limit_bytes", "limit_level", "use_bytes",
                               "peak_bytes", "peak_file", "oom_kill")}


def _secs(seconds) -> str:
    return "?" if seconds is None else f"{seconds:.1f}s" if seconds < 60 else span_hms(seconds)


SIZE_UNITS = (("GB", 1024 ** 3), ("MB", 1024 ** 2), ("KB", 1024))


def _size(n_bytes: float) -> str:
    """Bytes in the largest unit that is at least 1 (binary units): 457 KB, 85.9 MB, 2.1 GB."""
    for unit, size in SIZE_UNITS:
        if n_bytes >= size:
            return f"{n_bytes / size:.1f} {unit}" if n_bytes < 100 * size else f"{n_bytes / size:.0f} {unit}"
    return f"{n_bytes:.0f} B"


def usage_line(job: dict) -> str:
    """'used: 1h2m5s CPU (95% user) over 4 task(s), largest process 2.1 GB, read 457 KB, wrote 82 MB'."""
    cpu, user = job.get("cpu_time_s"), job.get("cpu_user_s")
    cpu_text = f"{cpu:.1f}s" if cpu is not None and cpu < 60 else span_hms(cpu)
    text = f"used: {cpu_text} CPU" + (f" ({user / cpu:.0%} user)" if cpu and user is not None else "")
    text += f" over {job.get('tasks_reported')} task(s)"
    if job.get("max_process_rss_kb") is not None:
        text += f", largest process {_size(job['max_process_rss_kb'] * 1024)}"
    for word, key in (("read", "read_bytes"), ("wrote", "write_bytes")):
        if job.get(key) is not None:
            text += f", {word} {_size(job[key])}"
    return text
