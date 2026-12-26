"""Readers for what a Ferret job records about itself, and for the GlobusIRI run directory.

What they read:

  the job record (jobrecord.tgz -> jobinfo/, written by ferret_record.sh)
      timeline/<scope>.tsv     phase timestamps, compute-node clock: "<epoch>\t<host>\t<event>\t<detail>"
      <scheduler>.txt          the scheduler's view of the job at its start (pbs.txt, slurm.txt)
      nodes/<host>.txt         hardware of each node
      host.txt                 modules, launcher, container of the first node
      storage.txt              run-directory size and file-system quotas
      usage.tsv                what each task used (CPU, peak memory, blocks), measured around it
      software/*.txt           NAME=value lines
  the GlobusIRI run directory on the submit host (<WORK_DIR>/runs/<run_id>/)
      state.json, iri_job_report.json

Since job format 17 each of those .txt files is a list of sections ("=== <name> ===" then the
output of one command). Records written before that kept one file per command in a folder of
the same name. read_entry() and entries() read both, so nothing here cares which.

Two tables make this extendable without editing the functions that use them:
  SCHEDULERS  which record folder holds which scheduler's view, and the reader for it
  QUOTA_TOOLS how to recognise and read a file-system quota report (Lustre's `lfs quota` today)

Part of Ferret's library API (see "Library use" in docs/reference.md); __all__ is the contract. Names
starting with "_" may change at any time.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path

from .timeutil import epoch_iso, pbs_epoch, pbs_seconds, slurm_epoch, slurm_seconds

__all__ = [
    # the record's files, in either layout
    "SECTION_MARK", "sections", "read_entry", "entries", "has_entry",
    # timeline
    "load_timeline", "first_event", "last_event",
    # schedulers
    "SCHEDULERS", "scheduler_block", "pbs_block", "slurm_block", "parse_qstat_text", "parse_qstat_json",
    "parse_scontrol",
    # storage
    "QUOTA_TOOLS", "parse_quota", "parse_lfs_quota", "parse_usage", "parse_size_kb", "storage_block",
    # what the tasks used
    "USAGE_COLUMNS", "usage_block", "TASK_CGROUP_COLUMNS", "task_cgroups_block", "STOP_COLUMNS", "stop_block",
    # hardware, software, container
    "hardware_block", "container_block", "parse_cgroup",
    # the submit host
    "globusiri_block",
]


# ======================================================================== the record's files

SECTION_MARK = re.compile(r"^=== (.+) ===$", re.M)


def sections(group_file: Path) -> dict[str, str]:
    """{name: text} of a section file ("=== <name> ===" lines); {} if it cannot be read."""
    try:
        text = group_file.read_text(errors="replace")
    except OSError:
        return {}
    parts = SECTION_MARK.split(text)
    return {parts[i]: parts[i + 1].lstrip("\n") for i in range(1, len(parts) - 1, 2)}


def read_entry(path: Path) -> str | None:
    """One record entry: the file itself (records before job format 17), else the section of that
    name in <folder>.txt (nodes/<host>/lscpu.json -> section 'lscpu.json' of nodes/<host>.txt)."""
    try:
        return path.read_text(errors="replace")
    except OSError:
        return sections(path.parent.with_suffix(".txt")).get(path.name)


def entries(folder: Path) -> list[str]:
    """The entry names of a record folder, in either layout."""
    names = {f.name for f in folder.iterdir() if f.is_file()} if folder.is_dir() else set()
    return sorted(names | set(sections(folder.with_suffix(".txt"))))


def has_entry(folder: Path) -> bool:
    """Whether the record has this folder (or, since job format 17, its section file)."""
    return folder.is_dir() or folder.with_suffix(".txt").is_file()


def _key_values(text: str | None, sep: str = "=") -> dict[str, str]:
    """'KEY=value' lines (or 'key: value' with sep=': ') -> dict; other lines are skipped."""
    return dict(line.split(sep, 1) for line in (text or "").splitlines() if sep in line)


def _errors(folder: Path, prefix: str) -> dict[str, str]:
    """{name: text} of the <prefix>*.err entries: what a collecting command complained about."""
    return {n: (read_entry(folder / n) or "").strip() for n in entries(folder)
            if n.startswith(prefix) and n.endswith(".err")}


# ======================================================================== timeline

def load_timeline(info: Path) -> list[dict]:
    """Every timeline event, oldest first: {t, utc, scope, host, event, detail}."""
    events = []
    for f in sorted((info / "timeline").glob("*.tsv")):
        for line in (read_entry(f) or "").splitlines():
            parts = line.split("\t")
            if len(parts) < 3:
                continue
            try:
                t = float(parts[0])
            except ValueError:
                continue
            events.append({"t": t, "utc": epoch_iso(t), "scope": f.stem, "host": parts[1], "event": parts[2],
                           "detail": parts[3] if len(parts) > 3 else ""})
    events.sort(key=lambda e: e["t"])
    return events


def _matches(e: dict, event: str, scope: str | None, detail_prefix: str | None) -> bool:
    return e["event"] == event and (scope is None or e["scope"] == scope) and \
        (detail_prefix is None or e["detail"].startswith(detail_prefix))


def first_event(events: list[dict], event: str, scope: str | None = None,
                detail_prefix: str | None = None) -> float | None:
    """Time of the first matching event (scope: the timeline file, e.g. 'job'), or None."""
    return next((e["t"] for e in events if _matches(e, event, scope, detail_prefix)), None)


def last_event(events: list[dict], event: str, scope: str | None = None) -> float | None:
    """Time of the last matching event, or None."""
    times = [e["t"] for e in events if _matches(e, event, scope, None)]
    return max(times) if times else None


# ======================================================================== schedulers
# Every scheduler block has the same shape, so the job record treats all schedulers alike:
#   source, scheduler, job_id, <name>_version/_server, the PBS-named fields below, <t>time and
#   <t>time_epoch for ctime qtime etime stime mtime obittime, requested{walltime_s, nodect, ncpus,
#   ...}, resources_used_at_end{walltime_s, ...}, nodes, env, errors (when any).

TIME_KEYS = ("ctime", "qtime", "etime", "stime", "mtime", "obittime")
PBS_KEEP = ("Job_Name", "Job_Owner", "job_state", "queue", "server", "Account_Name", "project",
            "exec_host", "exec_vnode", "session_id", "run_count", "comment", "Exit_status",
            "substate", "Priority", "eligible_time", "Resource_List", "resources_used")


def parse_qstat_text(text: str) -> dict:
    """`qstat -fx` text: 'Job Id: X' then 'key = value' lines (tab-indented continuations) -> dict;
    dotted keys (Resource_List.walltime) become nested dicts."""
    job: dict = {}
    key = None
    for line in text.splitlines():
        if line.startswith("Job Id:"):
            job["_job_id"] = line.split(":", 1)[1].strip()
            continue
        if line.startswith("\t") and key:                      # a continuation of the last value
            parent, _, sub = key.partition(".")
            if sub:
                job[parent][sub] += line.strip()
            else:
                job[key] = str(job[key]) + line.strip()
            continue
        m = re.match(r"\s+([\w.]+) = (.*)$", line)
        if not m:
            continue
        key, val = m.group(1), m.group(2)
        parent, _, sub = key.partition(".")
        if sub:
            job.setdefault(parent, {})[sub] = val
        else:
            job[key] = val
    return job


def parse_qstat_json(text: str) -> dict | None:
    """`qstat -fx -F json` -> the (first) job's dict, with _job_id, _pbs_version, _pbs_server."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    jobs = data.get("Jobs") or {}
    if not jobs:
        return None
    jid, job = next(iter(jobs.items()))
    return {**job, "_job_id": jid, "_pbs_version": data.get("pbs_version"), "_pbs_server": data.get("pbs_server")}


def _load_pbs(folder: Path, tag: str) -> dict | None:
    """The qstat view taken at <tag> (start; 'end' in records before job format 12)."""
    js = read_entry(folder / f"qstat_{tag}.json")
    job = parse_qstat_json(js) if js else None
    if job:
        return job
    txt = read_entry(folder / f"qstat_{tag}.txt")
    return parse_qstat_text(txt) if txt else None


def pbs_block(folder: Path) -> dict:
    """The job as PBS saw it (the record's pbs.txt / pbs/)."""
    start, end = _load_pbs(folder, "start"), _load_pbs(folder, "end")
    job = end or start or {}
    out: dict = {"source": "qstat -fx" if job else None, "scheduler": "pbs", "job_id": job.get("_job_id"),
                 "pbs_version": job.get("_pbs_version"), "pbs_server": job.get("_pbs_server")}
    out.update({k: job[k] for k in PBS_KEEP if k in job})
    for k in TIME_KEYS:
        v = job.get(k) or (start or {}).get(k)
        out[k] = v
        out[f"{k}_epoch"] = pbs_epoch(v)
    used = (end or {}).get("resources_used") or {}
    out["resources_used_at_end"] = {
        "walltime_s": pbs_seconds(used.get("walltime")), "cput_s": pbs_seconds(used.get("cput")),
        "mem_kb": parse_size_kb(used.get("mem")), "vmem_kb": parse_size_kb(used.get("vmem")), "ncpus": used.get("ncpus"),
        "cpupercent": used.get("cpupercent"), "raw": used or None,
    } if used else None
    asked = job.get("Resource_List") or {}
    out["requested"] = {"walltime_s": pbs_seconds(asked.get("walltime")), "nodect": asked.get("nodect"),
                        "select": asked.get("select"), "place": asked.get("place"),
                        "filesystems": asked.get("filesystems"), "ncpus": asked.get("ncpus")} if asked else None
    if errs := _errors(folder, "qstat_"):
        out["errors"] = errs
    if env := read_entry(folder / "env.txt"):
        out["env"] = _key_values(env)
    nodes = read_entry(folder / "nodefile.txt")
    out["nodes"] = sorted(set(nodes.split())) if nodes else None
    mtime = read_entry(folder / "nodefile_mtime.txt")
    out["nodefile_mtime_epoch"] = float(mtime) if mtime and mtime.strip().isdigit() else None
    return out


def parse_scontrol(text: str) -> dict:
    """`scontrol show job -o` (one line of Key=Value pairs; only the last values, Command and the
    like, may hold spaces) -> dict."""
    out, key = {}, None
    for tok in text.strip().split(" "):
        k, eq, v = tok.partition("=")
        if eq and re.fullmatch(r"[A-Za-z][\w:/]*", k):
            key = k
            out[key] = v
        elif key:                         # a value with spaces (Command=..., Reason=...)
            out[key] += " " + tok
    return out


# Slurm field -> the shared (PBS-named) field
SLURM_FIELDS = (("Job_Name", "JobName"), ("job_state", "JobState"), ("queue", "QOS"), ("partition", "Partition"),
                ("Account_Name", "Account"), ("exec_host", "NodeList"), ("run_count", "Restarts"),
                ("Exit_status", "ExitCode"), ("Priority", "Priority"), ("comment", "Reason"))
SLURM_TIMES = {"ctime": "SubmitTime", "qtime": "SubmitTime", "etime": "EligibleTime", "stime": "StartTime",
               "mtime": "LastSchedEval", "obittime": None}


def slurm_block(folder: Path) -> dict:
    """The job as Slurm saw it (the record's slurm.txt / slurm/), in the shared shape."""
    start = parse_scontrol(read_entry(folder / "scontrol_start.txt") or "")
    end = parse_scontrol(read_entry(folder / "scontrol_end.txt") or "")      # before job format 12
    job = end or start
    out: dict = {"source": "scontrol show job" if job else None, "scheduler": "slurm",
                 "job_id": job.get("JobId"), "pbs_version": None, "pbs_server": None}
    out.update({ours: job[theirs] for ours, theirs in SLURM_FIELDS if job.get(theirs) is not None})
    for ours, theirs in SLURM_TIMES.items():
        v = (job.get(theirs) or start.get(theirs)) if theirs else None
        out[ours] = v
        out[f"{ours}_epoch"] = slurm_epoch(v)
    out["resources_used_at_end"] = {"walltime_s": slurm_seconds(end.get("RunTime")),
                                    "raw": {"RunTime": end.get("RunTime")}} if end else None
    out["requested"] = {"walltime_s": slurm_seconds(job.get("TimeLimit")), "nodect": job.get("NumNodes"),
                        "ncpus": job.get("NumCPUs"), "constraint": job.get("Features"),
                        "qos": job.get("QOS")} if job else None
    if errs := _errors(folder, "scontrol_"):
        out["errors"] = errs
    if env := read_entry(folder / "env.txt"):
        out["env"] = _key_values(env)
    nodes = read_entry(folder / "nodelist.txt")
    out["nodes"] = sorted(set(nodes.split())) if nodes and nodes.strip() else None
    out["nodefile_mtime_epoch"] = None
    if sacct := read_entry(folder / "sacct_end.txt"):                        # before job format 12
        rows = sacct.splitlines()
        out["sacct"] = [dict(zip(rows[0].split("|"), r.split("|"), strict=False)) for r in rows[1:]]
        out["sacct_note"] = ("taken inside the job while it was still running (records before job format 12): "
                             "RUNNING-state values; the completed accounting is run.json's scheduler section")
    return out


# scheduler name -> (the record folder its view is in, the reader). Add an entry for a new one.
SCHEDULERS: dict[str, tuple[str, Callable[[Path], dict]]] = {
    "slurm": ("slurm", slurm_block),
    "pbs": ("pbs", pbs_block),
}


def scheduler_block(info: Path) -> dict:
    """The scheduler's view of the job, from whichever scheduler's folder the record has;
    {'source': None, 'scheduler': None} for a record without one."""
    for folder, reader in SCHEDULERS.values():
        if has_entry(info / folder):
            return reader(info / folder)
    return {"source": None, "scheduler": None}


# ======================================================================== storage

def parse_size_kb(value) -> float | None:
    """'1024kb', '3gb', '512b' (PBS memory) -> kilobytes."""
    m = re.fullmatch(r"(\d+)\s*([kmgt]?b)", str(value or "").strip().lower())
    if not m:
        return None
    return int(m.group(1)) * {"b": 1 / 1024, "kb": 1, "mb": 1024, "gb": 1024 ** 2, "tb": 1024 ** 3}[m.group(2)]


QUOTA_KINDS = {"user": "usr", "project": "prj", "group": "grp"}          # long names -> short
QUOTA_FIELDS = ("kbytes", "kbytes_quota", "kbytes_limit", "files", "files_quota", "files_limit")


def parse_lfs_quota(text: str) -> dict:
    """`lfs quota -u|-p|-g` -> {usr|prj|grp: {id, filesystem, kbytes, kbytes_quota, kbytes_limit,
    files, files_quota, files_limit}} (kbytes as printed without -h; a trailing '*' = over quota)."""
    out, kind = {}, None
    lines = text.splitlines()
    for i, line in enumerate(lines):
        m = re.match(r"\s*Disk quotas for (usr|user|prj|project|grp|group) (\S+)", line)
        if m:
            kind = QUOTA_KINDS.get(m.group(1), m.group(1))
            out[kind] = {"id": m.group(2)}
            continue
        if kind and re.match(r"\s*/\S+", line):
            toks = line.split()
            if len(toks) == 1 and i + 1 < len(lines):        # long file-system names wrap
                toks += lines[i + 1].split()
            numbers = [int(t.rstrip("*")) for t in toks[1:] if t.rstrip("*").isdigit()]
            if len(numbers) >= 6:
                out[kind].update(dict(zip(QUOTA_FIELDS, numbers[:6], strict=True)))
            elif len(numbers) >= 3:
                out[kind].update(dict(zip(QUOTA_FIELDS, numbers[:3], strict=False)))   # used, quota, limit
            out[kind]["filesystem"] = toks[0]
            kind = None
    return out


# quota tool -> (does this text come from it?, the reader). Every reader returns
# {usr|prj|grp: {files, files_quota, files_limit, kbytes, ...}}. Add an entry for GPFS, NFS, ...
QUOTA_TOOLS: dict[str, tuple[Callable[[str], bool], Callable[[str], dict]]] = {
    "lfs": (lambda text: "Disk quotas for " in text, parse_lfs_quota),
}


def parse_quota(text: str | None) -> dict:
    """A quota report from any tool in QUOTA_TOOLS -> the shared shape; {} if none recognises it."""
    for recognises, reader in QUOTA_TOOLS.values():
        if text and recognises(text):
            return reader(text)
    return {}


def parse_usage(text: str | None) -> dict:
    """storage usage lines, '<name> files=N dirs=N links=N bytes=N' -> {name: {files, ...}}."""
    out = {}
    for line in (text or "").splitlines():
        name, _, rest = line.partition(" ")
        kv = _key_values(rest.replace(" ", "\n"))
        out[name] = {k: int(v) for k, v in kv.items() if v.lstrip("-").isdigit()}
    return out


def _inodes(usage: dict, name: str) -> int:
    u = usage.get(name) or {}
    return u.get("files", 0) + u.get("dirs", 0) + u.get("links", 0)


def storage_block(info: Path) -> dict | None:
    """Run-directory size and quotas at the start and the end; inodes summarised. None without one."""
    folder = info / "storage"
    if not has_entry(folder):
        return None
    blk = {}
    for tag in ("start", "end"):
        usage, quota = read_entry(folder / f"usage_{tag}.txt"), read_entry(folder / f"quota_{tag}.txt")
        if usage or quota:
            blk[tag] = {"usage": parse_usage(usage), "quota": parse_quota(quota)}
    end = (blk.get("end") or {}).get("usage") or {}
    blk["inodes"] = {
        "run_dir": _inodes(end, "run_dir"), "cvmfs_cache": _inodes(end, "cvmfs_cache"),
        "total": _inodes(end, "run_dir") + _inodes(end, "cvmfs_cache"),
        "run_dir_bytes": (end.get("run_dir") or {}).get("bytes"),
        "cvmfs_cache_bytes": (end.get("cvmfs_cache") or {}).get("bytes"),
        # Ferret's own .ferret/ at the end (not the job's; removed after the record is packed)
        "ferret_scratch": _inodes(end, "ferret_scratch") if "ferret_scratch" in end else None,
    }
    quota_start = (blk.get("start") or {}).get("quota") or {}
    quota_end = (blk.get("end") or {}).get("quota") or {}
    for kind in QUOTA_KINDS.values():
        a, b = quota_start.get(kind) or {}, quota_end.get(kind) or {}
        if b.get("files") is None:
            continue
        limit = b.get("files_limit") or b.get("files_quota") or 0
        blk["inodes"][f"quota_{kind}_files_end"] = b["files"]
        blk["inodes"][f"quota_{kind}_files_limit"] = limit or None
        blk["inodes"][f"quota_{kind}_files_fraction"] = round(b["files"] / limit, 4) if limit else None
        if a.get("files") is not None:
            blk["inodes"][f"quota_{kind}_files_delta"] = b["files"] - a["files"]
    return blk


# ======================================================================== what the tasks used

# usage.tsv, one line per task (the batch script's measuring parent, outputs record.usage)
USAGE_COLUMNS = ("task", "host", "exit_code", "wall_s", "cpu_user_s", "cpu_sys_s", "max_process_rss_kb",
                 "blocks_in", "blocks_out")
BLOCK_BYTES = 512                       # getrusage's ru_inblock / ru_oublock unit


def _number(text: str):
    try:
        return int(text)
    except ValueError:
        try:
            return float(text)
        except ValueError:
            return text


def usage_block(info: Path) -> dict | None:
    """What the tasks used: {tasks: [one row per task, USAGE_COLUMNS], job: totals}. None without
    usage.tsv. Job totals: CPU seconds summed (user, system, both), the largest single process's peak
    memory over all tasks, bytes read and written from the block counts, and how many tasks reported."""
    text = read_entry(info / "usage.tsv")
    if not text:
        return None
    tasks = []
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) == len(USAGE_COLUMNS):
            tasks.append(dict(zip(USAGE_COLUMNS, map(_number, fields), strict=True)))
    tasks.sort(key=lambda t: (str(t["task"]).zfill(8)))

    def total(key):
        values = [t[key] for t in tasks if isinstance(t[key], (int, float))]
        return round(sum(values), 3) if values else None
    user, system = total("cpu_user_s"), total("cpu_sys_s")
    peaks = [t["max_process_rss_kb"] for t in tasks if isinstance(t["max_process_rss_kb"], int)]
    blocks_in, blocks_out = total("blocks_in"), total("blocks_out")
    return {"tasks": tasks,
            "job": {"tasks_reported": len(tasks), "cpu_user_s": user, "cpu_sys_s": system,
                    "cpu_time_s": round(user + system, 3) if user is not None and system is not None else None,
                    "max_process_rss_kb": max(peaks) if peaks else None,
                    "read_bytes": int(blocks_in * BLOCK_BYTES) if blocks_in is not None else None,
                    "write_bytes": int(blocks_out * BLOCK_BYTES) if blocks_out is not None else None}}


TASK_CGROUP_COLUMNS = ("task", "host", "cgroup", "job_cgroup", "job_cgroup_seen")


def task_cgroups_block(info: Path) -> list[dict] | None:
    """Each task's cgroup, as the task starter wrote it (jobinfo/task_cgroups.tsv, job format 22):
    [{task, host, cgroup (path in the v2 tree), job_cgroup (the site's job cgroup path, or None),
    job_cgroup_seen (yes | no | unknown), in_job_cgroup (True/False/None)}]. None without the file."""
    text = read_entry(info / "task_cgroups.tsv")
    if not text:
        return None
    rows = []
    for line in text.splitlines():
        fields = line.split("\t")
        if len(fields) != len(TASK_CGROUP_COLUMNS):
            continue
        row = dict(zip(TASK_CGROUP_COLUMNS, fields, strict=True))
        row["task"] = _number(row["task"])
        row["job_cgroup"] = None if row["job_cgroup"] in ("", "-") else row["job_cgroup"]
        job = (row["job_cgroup"] or "").removeprefix("/sys/fs/cgroup")
        row["in_job_cgroup"] = (row["cgroup"] == job or row["cgroup"].startswith(job.rstrip("/") + "/")) \
            if job and row["cgroup"] else None
        rows.append(row)
    return sorted(rows, key=lambda r: str(r["task"]).zfill(8))


STOP_COLUMNS = ("at", "host", "signal", "reason", "tasks")


def stop_block(info: Path, signal_codes: dict | None = None) -> dict | None:
    """The walltime stop, as the task starters noted it (jobinfo/stop.tsv, one line per node that
    stopped its tasks; job format 24): {at (first), signal, reason_code, reason_name, nodes: [...],
    signal_code (the PanDA pilot's code for that signal, from `signal_codes`)}. None: no stop."""
    text = read_entry(info / "stop.tsv")
    if not text:
        return None
    rows = [dict(zip(STOP_COLUMNS, line.split("\t"), strict=False)) for line in text.splitlines() if line.strip()]
    if not rows:
        return None
    first = min(rows, key=lambda r: r.get("at") or "")
    code, _, name = (first.get("reason") or "").partition(" ")
    return {"at": first.get("at"), "signal": first.get("signal"),
            "reason_code": _number(code) if code else None, "reason_name": name or None,
            "signal_code": (signal_codes or {}).get(first.get("signal")),
            "nodes": [{"host": r.get("host"), "at": r.get("at"), "tasks": r.get("tasks")} for r in rows]}


# ======================================================================== hardware, software, container

def _lscpu(node: Path) -> dict:
    """lscpu -J (or plain lscpu) of a node -> model, sockets, cores, threads, NUMA, ..."""
    kv = {}
    js = read_entry(node / "lscpu.json")
    if js:
        try:
            kv = {row.get("field", "").rstrip(":"): row.get("data") for row in json.loads(js).get("lscpu", [])}
        except json.JSONDecodeError:
            pass
    else:
        kv = {k.strip(): v.strip() for k, v in _key_values(read_entry(node / "lscpu.txt"), ":").items()}

    def number(key):
        try:
            return int(str(kv.get(key)).split()[0])
        except (TypeError, ValueError, IndexError):
            return None
    return {"model": kv.get("Model name"), "sockets": number("Socket(s)"),
            "cores_per_socket": number("Core(s) per socket"), "threads_per_core": number("Thread(s) per core"),
            "cpus": number("CPU(s)"), "numa_nodes": number("NUMA node(s)"),
            "max_mhz": kv.get("CPU max MHz"), "l3": kv.get("L3 cache")}


# cgroup memory files: version -> (use, limit, peak, OOM-kill file) (jobinfo.sh.j2 cgroup_memory)
CGROUP_FILES = {"v2": ("memory.current", "memory.max", "memory.peak", "memory.events"),
                "v1": ("memory.usage_in_bytes", "memory.limit_in_bytes", "memory.max_usage_in_bytes",
                       "memory.oom_control")}
CGROUP_NO_LIMIT = 1 << 60          # v1 writes "unlimited" as ~2**63 (page-rounded); v2 writes "max"


def _cgroup_bytes(value: str | None) -> int | None:
    try:
        n = int(str(value).split()[0])
    except (TypeError, ValueError, IndexError):
        return None                                   # "max", missing
    return None if n >= CGROUP_NO_LIMIT else n


def parse_cgroup(text: str | None) -> dict | None:
    """The cgroup section of a node (job format 21) -> {version, kernel, path, levels, limit_bytes,
    limit_level, use_bytes, peak_bytes, peak_file, oom_kill}. levels: the task's memory cgroup, then
    each parent (dir and the memory files found); limit_*: the nearest level with a real limit (the
    job's, usually an ancestor of the task's); peak_file: whether the kernel has a peak file (v2
    memory.peak arrived in kernel 5.19). None without the section."""
    if not text:
        return None
    head, levels = {}, []
    for line in text.splitlines():
        if line.startswith("--- "):
            levels.append({"dir": line[4:], "files": {}})
        elif levels:
            name, _, value = line.partition(" ")
            levels[-1]["files"][name] = value.strip()
        else:
            key, _, value = line.partition(" ")
            head.setdefault(key, []).append(value.strip())
    fs_type = (head.get("fs_type") or [""])[0]
    version = "v2" if fs_type == "cgroup2fs" else "v1" if fs_type == "tmpfs" else None
    use_f, limit_f, peak_f, events_f = CGROUP_FILES.get(version, CGROUP_FILES["v2"])
    own = levels[0]["files"] if levels else {}
    limited = next((lv for lv in levels if _cgroup_bytes(lv["files"].get(limit_f)) is not None), None)
    events = (limited or (levels[0] if levels else {"files": {}}))["files"].get(events_f, "")
    oom = re.search(r"\boom_kill (\d+)", events)            # the job's OOM kills, from the limited level
    return {"version": version, "fs_type": fs_type or None, "kernel": (head.get("kernel") or [None])[0],
            "path": levels[0]["dir"] if levels else None, "levels": levels,
            "limit_bytes": _cgroup_bytes(limited["files"].get(limit_f)) if limited else None,
            "limit_level": limited["dir"] if limited else None,
            "use_bytes": _cgroup_bytes(own.get(use_f)), "peak_bytes": _cgroup_bytes(own.get(peak_f)),
            "peak_file": any(peak_f in lv["files"] for lv in levels),
            "oom_kill": int(oom.group(1)) if oom else None}


def _text(entry: Path, limit: int | None = None) -> str | None:
    t = (read_entry(entry) or "").strip()
    return (t[:limit] if limit else t) or None


def _number(v: str | None):
    """An int or float from text, else the text (None stays None)."""
    if v is None:
        return None
    try:
        return int(v)
    except ValueError:
        try:
            return float(v)
        except ValueError:
            return v


def key_value_lines(text: str | None) -> list[dict]:
    """Lines of `key=value key=value ...` (local_storage.txt, cvmfs_download.txt) -> one dict per line,
    numbers as numbers."""
    rows = []
    for line in (text or "").splitlines():
        row = dict(w.split("=", 1) for w in line.split() if "=" in w)
        if row:
            rows.append({k: _number(v) for k, v in row.items()})
    return rows


def parse_apptainer(text: str | None) -> dict | None:
    """discovery/apptainer.txt -> {exe, version, conf_file, conf: {setting: value}, start_image_s: [..]}."""
    if not (text or "").strip():
        return None
    out: dict = {"exe": None, "version": None, "conf_file": None, "conf": {}, "start_image_s": []}
    for line in text.splitlines():
        if line.startswith("  ") and "=" in line:                    # a setting of apptainer.conf
            k, v = line.strip().split("=", 1)
            out["conf"][k.strip()] = v.strip()
        elif line.startswith("apptainer: "):
            out["exe"] = line.split(": ", 1)[1]
        elif line.startswith("version: "):
            out["version"] = line.split(": ", 1)[1]
        elif line.startswith("conf: "):
            out["conf_file"] = line.split(": ", 1)[1]
        elif m := re.match(r"start_image_\d+: ([\d.]+) s \(exit (\d+)\)", line):
            out["start_image_s"].append({"seconds": float(m.group(1)), "exit": int(m.group(2))})
    return out


def _node(node: Path) -> dict:
    mem = re.search(r"MemTotal:\s+(\d+)", read_entry(node / "meminfo.txt") or "")
    osr = re.search(r'PRETTY_NAME="?([^"\n]+)', read_entry(node / "os-release.txt") or "")
    uname = (read_entry(node / "uname.txt") or "").split()
    stripe = re.search(r"stripe_count:\s+(-?\d+).*?stripe_size:\s+(\d+)",
                       read_entry(node / "lfs_getstripe.txt") or "", re.S)
    return {
        **_lscpu(node),
        "mem_total_gb": round(int(mem.group(1)) / 1024 ** 2, 1) if mem else None,
        "os": osr.group(1) if osr else None,
        "kernel": uname[2] if len(uname) > 2 else None,
        "nproc": _text(node / "nproc.txt"),
        "loadavg_start": _text(node / "loadavg_start.txt"),
        "numactl": _text(node / "numactl.txt", 2000),
        "rundir_lustre_stripe": {"count": int(stripe.group(1)), "size": int(stripe.group(2))} if stripe else None,
        "apptainer": (read_entry(node / "apptainer.txt") or "").strip().splitlines()[-1:] or None,
        "local_storage": key_value_lines(read_entry(node / "local_storage.txt")) or None,
        "cgroup": parse_cgroup(read_entry(node / "cgroup.txt")),
    }


HOST_ENTRIES = ("modules", "launcher", "apptainer", "image")


def hardware_block(info: Path) -> dict:
    """{nodes: {host: hardware}, host: {modules, launcher, ...}, software: {name: {K: v}}, container}."""
    nodes_dir = info / "nodes"
    hosts = sorted({p.stem if p.suffix == ".txt" else p.name for p in nodes_dir.glob("*")}) \
        if nodes_dir.is_dir() else []
    nodes = {h: _node(nodes_dir / h) for h in hosts if has_entry(nodes_dir / h)}
    host = {name: t for name in HOST_ENTRIES if (t := _text(info / "host" / f"{name}.txt"))}
    software = {Path(n).stem: _key_values(read_entry(info / "software" / n))
                for n in entries(info / "software") if n.endswith(".txt")}
    return {"nodes": nodes, "host": host, "software": software, "container": container_block(info / "host")}


def container_block(host_dir: Path) -> dict | None:
    """How the job's script was run (ferret adopt's batch script writes these):
    container.txt         'key: value' lines from the host side: entered (none, apptainer, cvmfsexec,
                          alrb), image, runtime, swtype, command
    container_inside.txt  PRETTY_NAME of the image's OS and the runtime's variables (NAME=value)
    None when neither is there (a job that was not adopted, or ran before job format 10)."""
    outside, inside = read_entry(host_dir / "container.txt"), read_entry(host_dir / "container_inside.txt")
    if outside is None and inside is None:
        return None
    block = _key_values(outside, ": ")
    variables = {}
    for name, value in _key_values(inside).items():
        if name == "PRETTY_NAME":
            block["image_os"] = value.strip('"')
        else:
            variables[name] = value
    if variables:
        block["variables"] = variables
    return block


# ======================================================================== the submit host

def globusiri_block(run_dir: Path | None) -> dict | None:
    """GlobusIRI's view of the run (state.json and iri_job_report.json); None without state.json."""
    if not run_dir or not (run_dir / "state.json").exists():
        return None
    st = json.loads(read_entry(run_dir / "state.json") or "{}")
    steps = st.get("steps") or {}

    def step(name):
        return steps.get(name) or {}
    out = {
        "run_id": st.get("run_id"), "site": st.get("site"), "status": st.get("status"),
        "remote_work_dir": st.get("remote_work_dir"),
        "created_at": st.get("created_at"),
        "upload_done_at": step("upload").get("updated_at"),
        "submitted_at": step("submit").get("submitted_at"),
        "iri_job_id": step("submit").get("job_id"),
        "monitor_last_check_at": step("monitor").get("checked_at"),
        "monitor_done_at": step("monitor").get("updated_at") if step("monitor").get("status") == "done" else None,
        "monitor_final_state": step("monitor").get("state"),
        "exit_code": step("monitor").get("exit_code"),
        "stageout_done_at": step("https_stageout").get("updated_at"),
        "finished_at": st.get("finished_at"),
        "last_error": st.get("last_error"),
    }
    report = read_entry(run_dir / "iri_job_report.json")
    if report:
        try:
            r = json.loads(report)
            s = r.get("status") or {}
            out["iri_report"] = {"state": s.get("state"), "time": s.get("time"), "exit_code": s.get("exit_code"),
                                 "message": s.get("message"), "meta_data": s.get("meta_data"),
                                 "saved_at": r.get("_ferret_saved_at")}
        except json.JSONDecodeError:
            pass
    return out
