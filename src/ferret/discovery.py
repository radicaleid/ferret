"""Site discovery: a short job that collects the site's facts, and their parsing into overrides.

`ferret site discover` (alias `sniff`) submits Ferret's discovery job (job_bundle(): GlobusIRI's
shell_job_template.sh sourcing the job-record collectors, templates/jobinfo.sh.j2). On the first
node it collects: queues and their limits (qstat -Qf / sacctmgr qos, sinfo), the server, nodes
(pbsnodes / sinfo -N), the user's jobs, the allocation, Lustre and site quotas, Lustre usage, CPU
frequency settings, modules, the environment, plus the job record (scheduler view, hardware,
storage). It waits for the job, then parses jobrecord.tgz. `ferret site discover RUN` parses a
finished run instead (any job whose archive has jobinfo/discovery/, e.g. a project's own).

The result is
    discovery.json   all parsed facts (raw text kept where there is no parser)
    discovery.md     a readable summary
    $FERRET_HOME/user/discovered/<site>.yaml   overrides that `load_site` merges into the profile:
        queues.<q>: min/max_walltime_min, min/max_nodes, the per-user, per-project and all-users
        limits (QUEUE_LIMITS), enabled; a routing queue's node and walltime limits are its execution
        queue's when those are stricter (routed_limits)
        node (cores, smt = hardware threads per core, memory_gb, numa_domains),
        storage quota_tb/inode_quota, cvmfs.cvmfsexec_ram_plugin (with cvmfs.cvmfsexec_checked, the
        file it was found in or not); the PBS server's default queue is reported, not used: the
        profile's default_queue is a choice
"""
from __future__ import annotations

import gzip
import json
import re
import tempfile
from pathlib import Path

from .parsers import hardware_block, key_value_lines, parse_apptainer, parse_quota, parse_size_kb, storage_block
from .timeutil import pbs_seconds, slurm_seconds


def _read(p: Path) -> str:
    try:
        if p.suffix == ".gz":
            return gzip.open(p, "rt", errors="replace").read()
        return p.read_text(errors="replace")
    except OSError:
        return ""


def _hms_min(s) -> int | None:
    v = pbs_seconds(s)
    return int(v // 60) if v is not None else None


def _limit(val, key="u") -> int | None:
    """One entity's limit from a PBS limit string: '[u:PBS_GENERIC=1]' (each user), '[p:PBS_GENERIC=10]'
    (each project), '[g:PBS_GENERIC=5]' (each group), '[o:PBS_ALL=8]' (all users together). A bare
    number is an old-style limit for each user. Limits for one named user or project are left out."""
    if val is None:
        return None
    m = re.search(rf"\[{key}:PBS_(?:GENERIC|ALL)=(\d+)\]", str(val))
    if m:
        return int(m.group(1))
    return int(val) if key == "u" and str(val).isdigit() else None


# The PBS queue limits discovery records, as (Ferret's name, PBS attribute, entity). In PBS:
# max_run counts running jobs; max_queued counts jobs queued AND running (all jobs in the queue);
# queued_jobs_threshold counts jobs waiting (queued) only; max_run_res.nodect counts nodes in use.
# Entities: u each user, p each project, g each group, o all users together.
QUEUE_LIMITS = (
    ("max_running_user", "max_run", "u"),
    ("max_queued_user", "queued_jobs_threshold", "u"),       # waiting only (Crux debug: 1)
    ("max_jobs_user", "max_queued", "u"),                    # waiting + running
    ("max_running_project", "max_run", "p"),                 # Crux workq, preemptable: 10
    ("max_queued_project", "queued_jobs_threshold", "p"),
    ("max_jobs_project", "max_queued", "p"),                 # Crux workq-route: 100; workq, preemptable: 20
    ("max_running_group", "max_run", "g"),
    ("max_jobs_group", "max_queued", "g"),
    ("max_running_all", "max_run", "o"),
    ("max_nodes_all", "max_run_res.nodect", "o"),            # nodes in use by everyone (Crux debug: 8)
    ("max_nodes_user", "max_run_res.nodect", "u"),
    ("max_nodes_project", "max_run_res.nodect", "p"),
)
LIMIT_KEYS = tuple(name for name, _attr, _who in QUEUE_LIMITS)
# what goes into the site overrides (discovered/<site>.yaml), besides the limits
QUEUE_OVERRIDE_KEYS = ("max_walltime_min", "min_walltime_min", "min_nodes", "max_nodes", "enabled") + LIMIT_KEYS


def _attr(q: dict, name: str):
    """A queue attribute by its PBS name; 'a.b' also as q['a']['b'] (how qstat -Qf text is parsed)."""
    if name in q:
        return q[name]
    a, _, b = name.partition(".")
    return (q.get(a) or {}).get(b) if b and isinstance(q.get(a), dict) else None


def routed_limits(out: dict) -> None:
    """A routing queue (queue_type Route) sends its jobs on to its execution queue(s), whose node and
    walltime limits then apply too (Crux: workq-route allows 184 nodes, workq 176). So a routing
    queue's max_nodes and max_walltime_min become the stricter of its own and its destinations'
    (min_* the larger); its job-count limits stay its own (jobs wait in it beyond the destination's).
    The routing queue's own values stay in route_own."""
    for name, q in out.items():
        if str(q.get("type") or "").lower() != "route" or not q.get("route_destinations"):
            continue
        dests = [out[d] for d in str(q["route_destinations"]).replace(" ", "").split(",") if d in out]
        if not dests:
            continue
        own = {k: q.get(k) for k in ("max_nodes", "max_walltime_min", "min_nodes", "min_walltime_min")}
        for key, pick in (("max_nodes", min), ("max_walltime_min", min), ("min_nodes", max), ("min_walltime_min", max)):
            values = [v for v in [q.get(key)] + [d.get(key) for d in dests] if v is not None]
            q[key] = pick(values) if values else None
        if own != {k: q.get(k) for k in own}:
            q["route_own"] = own


def parse_queues_text(text: str) -> dict:
    out, cur = {}, None
    for line in text.splitlines():
        m = re.match(r"^Queue:\s*(\S+)", line)
        if m:
            cur = out.setdefault(m.group(1), {})
            continue
        m = re.match(r"\s+([\w.]+) = (.*)$", line)
        if m and cur is not None:
            k, v = m.group(1), m.group(2).strip()
            if "." in k:
                a, b = k.split(".", 1)
                cur.setdefault(a, {})[b] = v
            else:
                cur[k] = v
    return out


def queues(info: Path) -> dict:
    d = info / "discovery"
    raw = {}
    if (d / "queues.json").exists():
        try:
            raw = (json.loads(_read(d / "queues.json")) or {}).get("Queue") or {}
        except ValueError:
            raw = {}
    if not raw and (d / "queues.txt").exists():
        raw = parse_queues_text(_read(d / "queues.txt"))
    out = {}
    for name, q in raw.items():
        rmax, rmin = q.get("resources_max") or {}, q.get("resources_min") or {}
        out[name] = {
            "type": q.get("queue_type"), "enabled": str(q.get("enabled", "")).lower() in ("true", "1"),
            "started": str(q.get("started", "")).lower() in ("true", "1"),
            "max_walltime_min": _hms_min(rmax.get("walltime")), "min_walltime_min": _hms_min(rmin.get("walltime")),
            "max_nodes": _int(rmax.get("nodect") or rmax.get("nodes")),
            "min_nodes": _int(rmin.get("nodect") or rmin.get("nodes")),
            **{name: _limit(_attr(q, attr), who) for name, attr, who in QUEUE_LIMITS},
            "total_jobs": _int(q.get("total_jobs")), "state_count": q.get("state_count"),
            "route_destinations": q.get("route_destinations"),
        }
    routed_limits(out)
    return out


def slurm_queues(info: Path) -> dict:
    """Slurm QOS limits from `sacctmgr -nP show qos format=Name,MaxWall,MaxJobsPU,MaxSubmitPU,
    MaxTRESPU,MaxTRES,MinTRES,Priority` (discovery/qos.txt) in the PBS queue shape. Submit limits
    count running jobs too, so queued = submit - running."""
    out = {}
    for line in _read(info / "discovery" / "qos.txt").splitlines():
        f = line.split("|")
        if len(f) < 4 or not f[0]:
            continue
        name, wall, run_pu, sub_pu = f[0], f[1], _int(f[2]), _int(f[3])
        tres = "|".join(f[4:6]) if len(f) > 5 else ""
        m = re.search(r"node=(\d+)", tres)
        wall_s = slurm_seconds(wall)
        out[name] = {"type": "qos", "enabled": True, "started": True,
                     "max_walltime_min": int(wall_s // 60) if wall_s else None, "min_walltime_min": None,
                     "max_nodes": int(m.group(1)) if m else None, "min_nodes": None,
                     **dict.fromkeys(LIMIT_KEYS),
                     "max_running_user": run_pu, "max_jobs_user": sub_pu,
                     "max_queued_user": (sub_pu - run_pu) if sub_pu is not None and run_pu is not None else None,
                     "total_jobs": None, "state_count": None, "route_destinations": None}
    return out


def slurm_nodes(info: Path, feature: str | None = None) -> dict:
    """Node counts by state, CPUs and memory from `sinfo -N -o '%N|%T|%c|%m|%f'`; only nodes
    with the job's constraint (e.g. cpu) when one is given."""
    seen, states, ncpus, mems = set(), {}, set(), set()
    for line in _read(info / "discovery" / "sinfo_nodes.gz").splitlines():
        f = line.split("|")
        if len(f) < 5 or f[0] in seen:
            continue
        if feature and feature not in f[4].split(","):
            continue
        seen.add(f[0])
        st = f[1].rstrip("*~#!%$@^-")
        states[st] = states.get(st, 0) + 1
        if f[2].isdigit():
            ncpus.add(int(f[2]))
        if f[3].isdigit():
            mems.add(round(int(f[3]) / 1024))
    return {"total": len(seen), "by_state": states, "ncpus": sorted(ncpus), "mem_gb": sorted(mems)} if seen else {}


def _int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def nodes(info: Path, system: str | None = None) -> dict:
    txt = _read(info / "discovery" / "pbsnodes.gz")
    try:
        nd = (json.loads(txt) or {}).get("nodes") or {}
    except ValueError:
        nd = {}
    states, ncpus, mems, n = {}, set(), set(), 0
    for v in nd.values():
        ra = v.get("resources_available") or {}
        if system and ra.get("system") not in (None, system):
            continue
        n += 1
        st = str(v.get("state", "?")).split(",")[0]
        states[st] = states.get(st, 0) + 1
        if ra.get("ncpus"):
            ncpus.add(int(ra["ncpus"]))
        if ra.get("mem"):
            kb = parse_size_kb(ra["mem"])
            if kb:
                mems.add(round(kb / 1024 ** 2))
    return {"total": n, "by_state": states, "ncpus": sorted(ncpus), "mem_gb": sorted(mems)} if n else {}


def kv_lines(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        for part in re.split(r"\s{2,}", line.strip()):
            if "=" in part and not part.startswith("#"):
                k, v = part.split("=", 1)
                k, v = k.strip(), v.strip()
                out[k] = f"{out[k]} {v}" if k in out and k.startswith("cvmfs_") else v   # repo lists add up
    return out


def parse(root: Path, site: dict | None = None) -> dict:
    info = root / "jobinfo"
    d = info / "discovery"
    hw = hardware_block(info)
    first = next(iter((hw.get("nodes") or {}).values()), {})
    server = {}
    try:
        server = next(iter(((json.loads(_read(d / "server.json")) or {}).get("Server") or {}).values()), {})
    except ValueError:
        server = {}
    facts = {
        "schema": "ferret.discovery/v1",
        "collected_on": first.get("hostname") or next(iter(hw.get("nodes") or {}), None),
        "scheduler": "slurm" if (d / "qos.txt").exists() else "pbs",
        "queues": slurm_queues(info) if (d / "qos.txt").exists() else queues(info),
        "server": {k: server.get(k) for k in ("default_queue", "max_run", "max_queued", "pbs_version",
                                              "resources_default", "server_state") if k in server},
        "nodes": (slurm_nodes(info, ((site or {}).get("batch", {}).get("resources") or {}).get("constraint"))
                  if (d / "sinfo_nodes.gz").exists() else nodes(info, (site or {}).get("batch", {}).get("system"))),
        "hardware": first,
        "cpu_settings": kv_lines(_read(d / "cpu_settings.txt")),
        "quota_lustre": parse_quota(_read(d / "lustre_quota.txt")),
        "quota_alcf_raw": _read(d / "alcf_quota.txt").strip()[:4000],
        "quota_site_raw": _read(d / "site_quota.txt").strip()[:4000],
        "associations_raw": _read(d / "associations.txt").strip()[:2000],
        "allocation_raw": _read(d / "allocation.txt").strip()[:4000],
        "lfs_df_raw": _read(d / "lfs_df.txt").strip()[:4000],
        "user_jobs_raw": _read(d / "user_jobs.txt").strip()[:2000],
        "ulimit_raw": _read(d / "ulimit.txt").strip()[:2000],
        "modules_avail_count": len([l for l in _read(d / "modules_avail.txt").splitlines() if l and not l.endswith(":")]),
        "storage": storage_block(info),
        # for tuning the container and the CVMFS cache: the node's own storage, the apptainer the
        # jobs use (apptainer.conf, image start time), how a CVMFS download goes (proxy, direct, image)
        "local_storage": key_value_lines(_read(d / "local_storage.txt")),
        "apptainer": parse_apptainer(_read(d / "apptainer.txt")),
        "cvmfs_download": key_value_lines(_read(d / "cvmfs_download.txt")),
        "cvmfsexec": cvmfsexec_facts(_read(d / "cvmfsexec.txt")),
        "network_ip": network_ip_facts(_read(d / "network_ip.txt")),
    }
    facts["smt_threads_per_core"] = smt_threads_per_core(first, facts["cpu_settings"])
    facts["cvmfsexec_ram_plugin"] = (facts["cvmfsexec"] or {}).get("ram_plugin")
    facts["site_overrides"] = overrides(facts)
    return facts


def smt_threads_per_core(hw: dict, cpu_settings: dict) -> int | None:
    """Hardware threads per core the node offers: lscpu's 'Thread(s) per core' (it counts the
    threads online, so 1 with SMT off), checked against /sys/devices/system/cpu/smt/active."""
    tpc, active = hw.get("threads_per_core"), str(cpu_settings.get("smt", "")).strip()
    if active == "0":                                    # SMT off (or forced off): one per core
        return 1
    return int(tpc) if isinstance(tpc, int) and tpc > 0 else None


def cvmfsexec_facts(text: str) -> dict | None:
    """discovery/cvmfsexec.txt -> {configured, exe, exists, size, version, unpack, plugins,
    info_cache_plugins, ram_plugin: True | False | None}. ram_plugin is None when it is not known
    (the file is missing or did not unpack) and when the site has no cvmfsexec (configured: False,
    e.g. Perlmutter's own /cvmfs, where cvmfs.cache.memory does not apply)."""
    if not text.strip():
        return None
    kv = {}
    for line in text.splitlines():
        m = re.match(r"^unpack=failed(?: \((.*)\))?$", line.strip())
        if m:                                            # 'unpack=failed (<the last line>)'
            kv["unpack"], kv["unpack_error"] = "failed", (m.group(1) or "").replace("_", " ")
            continue
        for word in line.split():
            if "=" in word:
                k, v = word.split("=", 1)
                kv[k] = v
    configured = kv.get("configured") != "no"
    exe = kv.get("exe", "") if configured else ""
    out = {"configured": configured, "exe": exe or None, "exists": kv.get("exists") == "yes" if "exists" in kv else None,
           "size": _int(kv.get("size")), "version": (kv.get("version") or "").replace("_", " ") or None,
           "unpack": kv.get("unpack"), "unpack_error": kv.get("unpack_error"),
           "plugins": [p for p in (kv.get("plugins") or "").split(",") if p],
           "info_cache_plugins": kv.get("info_cache_plugins"),
           "ram_plugin": {"yes": True, "no": False}.get(kv.get("ram_plugin", ""))}
    return out


def network_ip_facts(text: str) -> dict | None:
    """discovery/network_ip.txt -> {ipv4, ipv6, ipv4_route, ipv6_route: True | False | None,
    probes: [{name, host, port, family, resolves, address, connects: True | False | None}]}.
    None when the file is missing (an older discovery job); None per value when not measured."""
    if not text.strip():
        return None
    yes = {"yes": True, "no": False}
    out = {"ipv4": None, "ipv6": None, "ipv4_route": None, "ipv6_route": None, "probes": []}
    for line in text.splitlines():
        kv = dict(w.split("=", 1) for w in line.split() if "=" in w)
        if line.startswith("family=") and kv.get("family") in ("4", "6"):
            out[f"ipv{kv['family']}"] = yes.get(kv.get("address", ""))
            out[f"ipv{kv['family']}_route"] = yes.get(kv.get("route", ""))
        elif line.startswith("probe "):
            out["probes"].append({"name": kv.get("name"), "host": kv.get("host"), "port": _int(kv.get("port")),
                                  "family": _int(kv.get("family")), "resolves": yes.get(kv.get("resolves", "")),
                                  "address": None if kv.get("address") in (None, "-") else kv["address"],
                                  "connects": yes.get(kv.get("connects", ""))})
    return out


def overrides(f: dict) -> dict:
    o: dict = {}
    qs = {}
    for name, q in (f.get("queues") or {}).items():
        entry = {k: q[k] for k in QUEUE_OVERRIDE_KEYS if q.get(k) is not None}
        if entry:
            qs[name] = entry
    if qs:
        o["queues"] = qs
    hw = f.get("hardware") or {}
    node = {}
    if hw.get("cores_per_socket") and hw.get("sockets"):
        node["cores"] = int(hw["cores_per_socket"]) * int(hw["sockets"])
    if hw.get("mem_total_gb"):
        node["memory_gb"] = int(hw["mem_total_gb"])
    if hw.get("numa_nodes"):
        node["numa_domains"] = int(hw["numa_nodes"])
    if f.get("smt_threads_per_core"):                    # the profile's name: node.smt
        node["smt"] = int(f["smt_threads_per_core"])
    if node:
        o["node"] = node
    cx = f.get("cvmfsexec") or {}
    if f.get("cvmfsexec_ram_plugin") is not None and cx.get("exe"):
        # for cvmfs.cache.memory: the plugin is in this file's client, or not (adopt show / vet say so
        # when memory is on and the profile still names the same file)
        o["cvmfs"] = {"cvmfsexec_ram_plugin": bool(f["cvmfsexec_ram_plugin"]), "cvmfsexec_checked": cx["exe"]}
    st = {}
    ql = f.get("quota_lustre") or {}
    # project quota (Eagle), else group, else the user's own (NERSC scratch is a per-user quota)
    q = next((ql[k] for k in ("prj", "grp", "usr") if (ql.get(k) or {}).get("files_limit")
              or (ql.get(k) or {}).get("kbytes_limit")), ql.get("prj") or ql.get("grp") or {})
    if q.get("files_limit") or q.get("files_quota"):
        st["inode_quota"] = q.get("files_limit") or q.get("files_quota")
        st["inode_used"] = q.get("files")
    if q.get("kbytes_limit") or q.get("kbytes_quota"):
        st["quota_tb"] = round((q.get("kbytes_limit") or q.get("kbytes_quota")) / 1024 ** 3, 3)
        st["used_tb"] = round((q.get("kbytes") or 0) / 1024 ** 3, 3)
    if st:
        o["storage"] = st
    return o


def from_tgz(path: str | Path, site: dict | None = None) -> dict:
    p = Path(path)
    if p.is_dir():
        return parse(p, site)
    from .archive import safe_extract as _safe_extract
    with tempfile.TemporaryDirectory() as tmp:
        _safe_extract(p, Path(tmp))
        roots = [Path(tmp)] + [x for x in Path(tmp).iterdir() if x.is_dir() and (x / "jobinfo").is_dir()]
        root = next((r for r in roots if (r / "jobinfo").is_dir()), Path(tmp))
        return parse(root, site)


def _network_ip_markdown(f: dict) -> list[str]:
    """The node's IP families, and how the services jobs need resolve and connect per family."""
    n = f.get("network_ip")
    if not n:
        return []
    def word(v):
        return {True: "yes", False: "**no**", None: "?"}[v]
    out = ["", "## IP families (this node)", "",
           f"- IPv4: address {word(n.get('ipv4'))}, default route {word(n.get('ipv4_route'))}",
           f"- IPv6: address {word(n.get('ipv6'))}, default route {word(n.get('ipv6_route'))}"]
    if n.get("ipv6") is False or n.get("ipv6_route") is False:
        out.append("- no IPv6 here: a client given a service's IPv6 address cannot connect (a setup issue, "
                   "e.g. Frontier without `preferipfamily=4`), and a retry does not help")
    if n.get("probes"):
        out += ["", "| service | host:port | family | resolves | address | connects |", "|---|---|---|---|---|---|"]
        out += [f"| {p['name']} | {p['host']}:{p['port']} | IPv{p['family']} | {word(p['resolves'])} | "
                f"{p.get('address') or '-'} | {word(p['connects']) if p['connects'] is not None else 'n/a'} |"
                for p in n["probes"]]
    return out


def _cvmfsexec_markdown(f: dict) -> list[str]:
    """The site's cvmfsexec: version, cache plugins, and whether cvmfs.cache.memory can work with it."""
    cx = f.get("cvmfsexec")
    if not cx:
        return []
    ram = {True: "yes", False: "**no**: cvmfs.cache.memory needs a cvmfsexec rebuilt with it "
                                "(scripts/build_cvmfsexec.sh)", None: "not known"}[f.get("cvmfsexec_ram_plugin")]
    if cx.get("configured") is False:
        return ["", "## cvmfsexec", "", "- none: the site profile names no cvmfs.exe, so jobs use the node's own "
                "/cvmfs; cvmfs.cache.memory (cvmfsexec's in-memory cache) does not apply there"]
    out = ["", "## cvmfsexec", "", f"- file: {cx.get('exe')} ({'found' if cx.get('exists') else 'not found'})"]
    if cx.get("unpack") == "failed":
        out.append(f"- did not unpack: {cx.get('unpack_error')}")
    if cx.get("version"):
        out.append(f"- version: {cx['version']}")
    out += [f"- cache plugins: {', '.join(cx.get('plugins') or []) or 'none'}"
            + (f" (its .info file: {cx['info_cache_plugins']})" if cx.get("info_cache_plugins") else ""),
            f"- in-memory cache plugin (cvmfs_cache_ram): {ram}"]
    return out


def _tuning_markdown(f: dict) -> list[str]:
    """The node's own storage, the jobs' apptainer and the CVMFS download path, for tuning the cache."""
    lines = []
    if f.get("local_storage"):
        lines += ["", "## The node's own storage (for a cache or scratch on the node)", "",
                  "| place | type | size GB | free GB | mount |", "|---|---|---|---|---|"]
        for p in f["local_storage"]:
            gb = (lambda kb: round(kb / 1024 ** 2, 1) if isinstance(kb, int) else kb)
            lines.append(f"| {p.get('path')} | {p.get('type')} | {gb(p.get('size_kb'))} | {gb(p.get('avail_kb'))} | {p.get('mount')} |")
    a = f.get("apptainer")
    if a:
        starts = ", ".join(f"{s['seconds']} s" for s in a.get("start_image_s") or []) or "not measured"
        lines += ["", "## Apptainer as the jobs use it", "",
                  f"- {a.get('exe')}: {a.get('version')}; image start: {starts}",
                  f"- {a.get('conf_file')}: " + ("; ".join(f"{k} = {v}" for k, v in (a.get("conf") or {}).items()) or "no settings")]
    if f.get("cvmfs_download"):
        lines += ["", "## CVMFS download path (from the compute node)", "",
                  "| where | via | what | HTTP | bytes | seconds | MB/s |", "|---|---|---|---|---|---|---|"]
        for t in f["cvmfs_download"]:
            speed = t.get("speed_Bps")
            mbs = round(speed / 1e6, 2) if isinstance(speed, (int, float)) else speed
            lines.append(f"| {t.get('where')} | {t.get('via')} | {t.get('what')} | {t.get('code')} | "
                         f"{t.get('bytes')} | {t.get('seconds')} | {mbs} |")
    return lines


def to_markdown(f: dict) -> str:
    lines = [f"# Site discovery ({f.get('collected_on')})", "", "## Queues", "",
             "Limits: running / waiting / all jobs (waiting + running), per user and per project; "
             "nodes in use by all users together. A routing queue shows the stricter of its own and its "
             "execution queue's node and walltime limits.", "",
             "| queue | enabled | walltime min | nodes | per user run/wait/all | per project run/wait/all "
             "| nodes all users | routes to | jobs |",
             "|---|---|---|---|---|---|---|---|---|"]
    def n_(v):
        return "-" if v is None else str(v)

    def span(lo, hi):                                # 1-4, ≤176, ≥1, or - (no limit either way)
        if lo is None and hi is None:
            return "-"
        return f"{lo}-{hi}" if lo is not None and hi is not None else (f"≤{hi}" if hi is not None else f"≥{lo}")
    for n, q in sorted((f.get("queues") or {}).items()):
        own = q.get("route_own") or {}
        nodes = span(q.get("min_nodes"), q.get("max_nodes")) + (
            f" (own: {n_(own.get('max_nodes'))})" if own.get("max_nodes") != q.get("max_nodes") and own else "")
        lines.append(f"| {n} | {q.get('enabled')} | {span(q.get('min_walltime_min'), q.get('max_walltime_min'))} | {nodes} | "
                     f"{n_(q.get('max_running_user'))}/{n_(q.get('max_queued_user'))}/{n_(q.get('max_jobs_user'))} | "
                     f"{n_(q.get('max_running_project'))}/{n_(q.get('max_queued_project'))}/{n_(q.get('max_jobs_project'))} | "
                     f"{n_(q.get('max_nodes_all'))} | {q.get('route_destinations') or '-'} | {n_(q.get('total_jobs'))} |")
    nd = f.get("nodes") or {}
    hw = f.get("hardware") or {}
    lines += ["", "## Nodes and hardware", "",
              f"- PBS nodes: {nd.get('total')} ({nd.get('by_state')}), ncpus {nd.get('ncpus')}, mem GB {nd.get('mem_gb')}",
              f"- this node: {hw.get('model')}, {hw.get('sockets')} x {hw.get('cores_per_socket')} cores, "
              f"{hw.get('threads_per_core')} threads/core, {hw.get('numa_nodes')} NUMA, {hw.get('mem_total_gb')} GB, "
              f"{hw.get('os')}, kernel {hw.get('kernel')}",
              (f"- SMT: {f.get('smt_threads_per_core')} hardware thread(s) per core "
               f"(smt/active = {(f.get('cpu_settings') or {}).get('smt', 'n/a')})"),
              f"- CPU settings: {f.get('cpu_settings')}", "", "## Storage and quotas", ""]
    for k, q in (f.get("quota_lustre") or {}).items():
        lines.append(f"- lfs quota {k} {q.get('id')}: {q.get('kbytes')} kB used / limit {q.get('kbytes_limit')}; "
                     f"{q.get('files')} files / limit {q.get('files_limit')}")
    if f.get("quota_alcf_raw"):
        lines += ["", "```", f["quota_alcf_raw"][:1500], "```"]
    ino = (f.get("storage") or {}).get("inodes") or {}
    if ino:
        lines.append(f"- this job: {ino.get('total')} inodes (run dir {ino.get('run_dir')}, cvmfsexec cache {ino.get('cvmfs_cache')})")
    if f.get("allocation_raw"):
        lines += ["", "## Allocation", "", "```", f["allocation_raw"][:1500], "```"]
    lines += _network_ip_markdown(f)
    lines += _cvmfsexec_markdown(f)
    lines += _tuning_markdown(f)
    lines += ["", "## Site overrides (merged into the site profile)", "", "```json",
              json.dumps(f.get("site_overrides"), indent=1), "```"]
    return "\n".join(lines) + "\n"


DISCOVERY_MIN = 20             # walltime of the discovery job


class DiscoveryError(RuntimeError):
    """The discovery job did not deliver its facts (the CLI prints it as one message, exit 1)."""


def job_bundle(site: dict, out_dir: str | Path, run_name: str | None = None, queue: str | None = None,
               minutes: int = DISCOVERY_MIN) -> Path:
    """Write the discovery job's bundle (globusiri_job.yaml, ferret_record.sh, workflow_summary.json)."""
    import yaml
    from . import __version__
    from . import record as R
    from .env import stamp
    from .jobscript import finish_lines, header_lines, job_start_lines
    run_name = run_name or f"discovery-{site.get('profile', 'site')}"
    out = Path(out_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    (out / R.SCRIPT).write_text(R.collectors(site, run_name))
    batch = site.get("batch") or {}
    from .site import require_shared
    require_shared(site, "job_defaults.project", "the discovery job (the scheduler account)")
    res = {"project": batch.get("account"),
           "queue": queue or site.get("default_queue") or next(iter(batch.get("queue_order") or []), None),
           "n_node": 1, "n_process_per_node": 1, "duration": f"{minutes}m"}
    for k, v in (batch.get("resources") or {}).items():
        if k not in ("n_process_per_node",):
            res.setdefault(k, v)
    if batch.get("custom_attributes"):
        res["custom_attributes"] = dict(batch["custom_attributes"])
    command = "\n".join([
        *header_lines(),
        "# ferret site discovery: the job record plus the site's queues, limits, nodes and quotas",
        "set +eu",
        *job_start_lines([R.SCRIPT], (site.get("storage") or {}).get("work_root")),
        *R.before_lines(),
        f'( . "$FERRET_RUN_DIR/{R.SCRIPT}" && collect_discovery ) 2>/dev/null',
        "rc=0",
        *finish_lines(site, record=True),
        "exit 0"]) + "\n"
    job = {"site": site["globusiri_site"], "name": run_name, "template_file": "shell_job_template.sh",
           "template_vars": {"command": command},
           "resources": {k: v for k, v in res.items() if v is not None},
           "inputs": {R.SCRIPT: str(out / R.SCRIPT)},
           "staging": {"e2e": {"enabled": False},
                       "https_stageout": {"stdout_stderr": True, "files": [R.ARCHIVE]}},
           "cleanup": {"remote_run_dir": False, "e2e_stagein": False}}
    (out / "globusiri_job.yaml").write_text(f"# ferret {__version__}: site discovery job for {site.get('name')}\n"
                                            + yaml.safe_dump(job, sort_keys=False, width=200))
    (out / "workflow_summary.json").write_text(json.dumps(
        {"run_name": run_name, "kind": "discovery", "site": site.get("profile"), "generated": stamp(),
         "ferret_version": __version__}, indent=2))
    return out


def run(site: dict, out_dir: str | Path, poll_s: int = 60, queue: str | None = None, install: bool = True,
        log=print) -> dict:
    """Submit the discovery job, wait for it, parse it (discovery.json/.md, site overrides)."""
    from .env import bundle_dir
    from .monitor import watch
    from .runs import run_dir
    from .submit import submit
    bundle = job_bundle(site, bundle_dir(site.get("profile"), f"discovery-{site.get('profile', 'site')}"),
                        queue=queue)
    res = submit(bundle)
    run_id = res.get("run_id")
    if res.get("failed_steps") is not None or not run_id:
        raise DiscoveryError(f"discovery job not submitted: {res.get('message') or res}")
    log(f"discovery job {run_id} submitted; waiting (poll {poll_s} s)")
    st = watch(run_id, poll_s=poll_s, log=log)
    rdir = run_dir(run_id)
    tgz = st.get("job_record") or (rdir / "jobrecord.tgz" if rdir else None)
    if not tgz or not Path(tgz).exists():
        got = sorted(p.name for p in rdir.iterdir()) if rdir else []
        raise DiscoveryError(
            f"discovery job {run_id} ended {st.get('status')} (job {st.get('plugin_status')}) without jobrecord.tgz"
            + (f"; GlobusIRI: {st['transfer_error']}" if st.get("transfer_error") else "")
            + (f"; downloaded: {', '.join(got)}" if got else "")
            + f". Check: globusiri runs {run_id}; the job's stdout/stderr in {rdir}. "
            f"Once it is downloaded: ferret site discover {run_id}")
    return discover_site(tgz, Path(out_dir) / run_id, site, install=install, log=log)


def discover_site(source: str | Path, out_dir: str | Path, site: dict, install: bool = True,
                  log=print) -> dict:
    """Facts from a discovery run's telemetry -> discovery.json/.md in out_dir, and (install)
    the site overrides that every later plan merges into the site profile."""
    import yaml
    from .site import discovered_site_path
    facts = from_tgz(source, site)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "discovery.json").write_text(json.dumps(facts, indent=1, default=str))
    (out / "discovery.md").write_text(to_markdown(facts))
    if install and facts.get("site_overrides"):
        path = discovered_site_path(site["profile"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(yaml.safe_dump({"discovered": facts.get("collected_on"), **facts["site_overrides"]},
                                       sort_keys=False))
        log(f"site overrides installed: {path} (merged into the site profile by every plan; "
            f"FERRET_NO_DISCOVERED=1 to ignore)")
    log(f"wrote {out / 'discovery.json'}, {out / 'discovery.md'}")
    return facts

