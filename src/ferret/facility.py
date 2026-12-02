"""Facility status: is the machine up, degraded, down or in maintenance right now?

Reads the IRI Facility Status API that the facility publishes next to its IRI job API
(ALCF: https://api.alcf.anl.gov/api/v2/status/...; the version follows GlobusIRI, see status_path):

    GET /api/v1/status/resources   id, name, resource_type, current_status (up|down|degraded|unknown)
    GET /api/v1/status/incidents   name, type (planned|unplanned|reservation), status, start, end,
                                   resolution (unresolved|pending|extended|completed|cancelled),
                                   resource_uris

The resources a job depends on are matched by id from the GlobusIRI site config (iri.resource_id
= the compute system, remote.work_dir_resource_id = the file system holding the run area) and by
the name patterns in the site profile's `status.resources`. An incident counts when it names one
of those resources (or names none, which means the whole facility).

Verdict for the site, worst first:
    down          a matched resource is down, or an unplanned "down" incident on it is active
    maintenance   a planned incident on a matched resource is active now
    degraded      a matched resource is degraded (jobs may still run)
    up            every matched resource that reports a state is up
    unknown       the status API could not be read, no resource matched, or none reports a state
A resource whose current_status is "unknown" is listed but does not set the verdict.
Only "down" and "maintenance" make `ferret vet` fail; the others are reported.

wait() (`ferret site status --wait`) checks until the verdict is up or degraded. Without an
announced end it checks every status.wait_poll_s; when the incidents happening now announce an
end, it checks wait_grace_s after it, but at least every wait_max_poll_s in case the machine
comes back early. An end that has passed without recovery counts as unknown again.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from .timeutil import parse_iso

BLOCKING = ("down", "maintenance")          # verdicts that stop vet (and scripts that run it)
_DONE = ("completed", "cancelled")          # incident resolutions that no longer matter
_ORDER = {"down": 0, "maintenance": 1, "degraded": 2, "unknown": 3, "up": 4}


@dataclass
class FacilityStatus:
    api: str | None
    verdict: str = "unknown"
    resources: list[dict] = field(default_factory=list)    # matched resources (+ why they matched)
    active: list[dict] = field(default_factory=list)       # incidents happening now
    upcoming: list[dict] = field(default_factory=list)     # planned incidents within lookahead_h
    available: list[str] = field(default_factory=list)     # all resource names (when nothing matched)
    error: str | None = None
    checked_at: str = ""

    @property
    def blocking(self) -> bool:
        return self.verdict in BLOCKING

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in ("api", "verdict", "resources", "active", "upcoming",
                                              "available", "error", "checked_at")}


def _get_json(url: str, timeout: float):
    """GET url -> parsed JSON. The status endpoints need no token at ALCF."""
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "ferret"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "null")


def _items(payload) -> list[dict]:
    """The API returns a list; tolerate {"items"/"data"/"results": [...]} wrappers too."""
    if isinstance(payload, dict):
        for key in ("items", "data", "results", "resources", "incidents"):
            if isinstance(payload.get(key), list):
                return payload[key]
        return [payload]
    return payload if isinstance(payload, list) else []


def _targets(site: dict) -> tuple[str | None, dict, list[str]]:
    """(API base URL, {resource id: role} from GlobusIRI, name patterns from the site profile)."""
    cfg = site.get("status") or {}
    iri = (site.get("_globusiri") or {}).get("iri") or {}
    base = iri.get("base_url")              # GlobusIRI's iri.base_url only (site.SHARED_KEYS)
    ids = {rid: role for role, rid in (iri.get("resources") or {}).items()}
    names = [str(x).lower() for x in cfg.get("resources") or []]
    return (base.rstrip("/") if base else None), ids, names


# Where the status endpoints sit under GlobusIRI's iri.base_url, first that applies:
#   status.api_path in the site profile   an explicit path (a facility whose status API differs)
#   /api/<version>/status                 version = GlobusIRI's IRI API version for the site
#                                         (iri.api_version, else GlobusIRI's facility default;
#                                         site.iri_api_version), so Ferret calls what GlobusIRI calls
#   DEFAULT_API_PATH                      without GlobusIRI's site config
STATUS_PATH = "/api/{version}/status"
DEFAULT_API_PATH = STATUS_PATH.format(version="v1")


def status_path(site: dict) -> str:
    """The status API path for this site (see above)."""
    explicit = (site.get("status") or {}).get("api_path")
    if explicit:
        return "/" + str(explicit).strip("/")
    version = ((site.get("_globusiri") or {}).get("iri") or {}).get("api_version")
    return STATUS_PATH.format(version=version) if version else DEFAULT_API_PATH


def check(site: dict, now: datetime | None = None, fetch=None) -> FacilityStatus:
    """Facility status for the resources this site's jobs use (see the module docstring).
    fetch(url, timeout) -> JSON defaults to an HTTP GET (tests pass a fake)."""
    fetch = fetch or _get_json
    cfg = site.get("status") or {}
    base, ids, names = _targets(site)
    now = now or datetime.now(timezone.utc)
    st = FacilityStatus(api=f"{base}{status_path(site)}" if base else None,
                        checked_at=now.isoformat(timespec="seconds"))
    if not base:
        g = site.get("_globusiri") or {}
        st.error = (f"no status API: set iri.base_url under sites.{site.get('globusiri_site')} in "
                    f"{g.get('sites_yaml') or 'GlobusIRI sites.yaml'}")
        return st
    timeout = float(cfg.get("timeout_s", 15))
    try:
        resources = _items(fetch(f"{st.api}/resources?limit=1000", timeout))
        incidents = _items(fetch(f"{st.api}/incidents?limit=1000", timeout))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        st.error = f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}"
        return st

    # resources the jobs depend on: by GlobusIRI id first, then by name pattern
    uris = {}
    for r in resources:
        name = str(r.get("name") or "")
        role = ids.get(r.get("id")) or next((f"name~{p}" for p in names if p in name.lower()), None)
        if role:
            st.resources.append({"id": r.get("id"), "name": name or r.get("id"), "type": r.get("resource_type"),
                                 "status": r.get("current_status") or "unknown", "matched": role})
            uris[r.get("id")] = name or r.get("id")
    if not st.resources:
        st.available = sorted(str(r.get("name")) for r in resources if r.get("name"))
        st.error = "none of the site's resources is listed by the status API"

    # incidents on those resources (or on the whole facility), now and within the lookahead
    ahead = now + timedelta(hours=float(cfg.get("lookahead_h", 72)))
    for inc in incidents:
        if inc.get("resolution") in _DONE:
            continue
        refs = [u for u in inc.get("resource_uris") or [] if u]
        hit = [uris[rid] for rid in uris for u in refs if str(u).rstrip("/").endswith(str(rid))]
        if refs and not hit:
            continue
        start, end = parse_iso(inc.get("start")), parse_iso(inc.get("end"))
        row = {"name": inc.get("name") or inc.get("id"), "type": inc.get("type"), "status": inc.get("status"),
               "resolution": inc.get("resolution"), "start": inc.get("start"), "end": inc.get("end"),
               "resources": sorted(set(hit)) or ["whole facility"], "description": inc.get("description")}
        if start and start <= now and (end is None or end > now):
            st.active.append(row)
        elif start and now < start <= ahead and inc.get("type") in ("planned", "reservation"):
            st.upcoming.append(row)
    st.upcoming.sort(key=lambda r: r["start"] or "")
    st.verdict = _verdict(st)
    return st


def _verdict(st: FacilityStatus) -> str:
    """Worst state of the matched resources that report one, raised by active incidents.
    A resource the facility reports as "unknown" (ALCF lists Eagle so) is shown but does not
    decide the verdict; only when no matched resource reports a state is the verdict unknown."""
    known = [r for r in st.resources if r["status"] in ("down", "degraded", "up")]
    if not known and not st.active:
        return "unknown"
    worst = "up"

    def worse(v):
        nonlocal worst
        worst = v if _ORDER[v] < _ORDER[worst] else worst

    for r in known:                   # every matched resource is one the jobs need
        worse(r["status"])
    for inc in st.active:
        if inc["type"] == "planned":
            worse("maintenance")
        elif inc["type"] == "unplanned":
            worse("down" if inc["status"] == "down" else "degraded")
    return worst


def to_lines(st: FacilityStatus) -> list[str]:
    """Human-readable report (used by vet and `ferret site status`)."""
    out = [f"facility status    = {st.verdict.upper()}  ({st.api or 'no API'}, checked {st.checked_at})"]
    for r in st.resources:
        ignored = "" if r["status"] in ("down", "degraded", "up") else " (not reported by the facility; ignored)"
        out.append(f"  {r['name']} ({r['type']}, {r['matched']}): {r['status']}{ignored}")
    for inc in st.active:
        out.append(f"  NOW  [{inc['type']}] {inc['name']}: {inc['start']} -> {inc['end'] or 'open'} "
                   f"({inc['status']}, {inc['resolution']}; {', '.join(inc['resources'])})")
    for inc in st.upcoming:
        out.append(f"  NEXT [{inc['type']}] {inc['name']}: {inc['start']} -> {inc['end'] or 'open'} "
                   f"({', '.join(inc['resources'])})")
    if st.error:
        out.append(f"  note: {st.error}")
    if st.available:
        out.append(f"  listed resources: {', '.join(st.available[:30])} (add a name to status.resources)")
    return out


# ---------------------------------------------------------------- waiting for the machine

USABLE = ("up", "degraded")        # verdicts --wait returns on (jobs can run)


def expected_end(st: FacilityStatus, now: datetime) -> datetime | None:
    """Latest announced end of the incidents happening now; None when any is open-ended
    or none is announced (then the outage has no known end)."""
    ends = [parse_iso(i.get("end")) for i in st.active]
    if not ends or any(e is None for e in ends):
        return None
    end = max(ends)
    return end if end > now else None          # an end already past: overrunning, unknown again


def next_check_s(st: FacilityStatus, now: datetime, cfg: dict) -> tuple[float, str]:
    """Seconds until the next check, and why. With an announced end: shortly after it, but never
    more than wait_max_poll_s ahead (the machine may come back early). Otherwise wait_poll_s."""
    poll = float(cfg.get("wait_poll_s", 300))
    longest = max(poll, float(cfg.get("wait_max_poll_s", 1800)))
    end = expected_end(st, now)
    if end is None:
        return poll, "end not announced"
    until_end = (end - now).total_seconds() + float(cfg.get("wait_grace_s", 120))
    if until_end <= longest + poll:            # the end is near: go straight to it (+ grace)
        return max(30.0, until_end), f"announced end {end.isoformat(timespec='minutes')}"
    return longest, f"announced end {end.isoformat(timespec='minutes')} (checking every {longest / 60:.0f} min until then)"


def wait(site: dict, *, poll_s: float | None = None, timeout_h: float | None = None, log=print,
         fetch=None, sleep=time.sleep, clock=lambda: datetime.now(timezone.utc)) -> FacilityStatus:
    """Check the facility until the jobs' resources are usable (verdict up or degraded) or the
    timeout passes; returns the last status. poll_s / timeout_h override the site's status.wait_*."""
    cfg = dict(site.get("status") or {})
    if poll_s:
        cfg["wait_poll_s"] = poll_s
    deadline = clock() + timedelta(hours=float(timeout_h or cfg.get("wait_timeout_h", 24)))
    while True:
        now = clock()
        st = check(site, now, fetch)
        if st.verdict in USABLE:
            log(f"[{now:%H:%M} UTC] {st.verdict}: ready to submit")
            return st
        delay, why = next_check_s(st, now, cfg)
        if now + timedelta(seconds=delay) > deadline:
            log(f"[{now:%H:%M} UTC] still {st.verdict}; giving up (timeout {deadline:%Y-%m-%d %H:%M} UTC)")
            return st
        detail = "; ".join(f"{i['name']} ({i['type']})" for i in st.active) or st.error or "no incident listed"
        log(f"[{now:%H:%M} UTC] {st.verdict} - {detail}; next check in {delay / 60:.0f} min ({why})")
        sleep(delay)
