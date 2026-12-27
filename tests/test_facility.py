"""Facility status (IRI), waiting for a facility, vet, tokens before submit and status, the
status path from GlobusIRI's api_version."""
import copy
import json

import pytest
import yaml
from helpers import GLOBUSIRI_SITES_FULL, test_site

from ferret.site import load_site


def _status_urls(site):
    from ferret import facility
    seen = []
    facility.check(site, fetch=lambda url, t: seen.append(url) or {})
    return seen[0]


def _globusiri_sites(tmp_path, iri_extra=None, facility="alcf"):
    path = tmp_path / "sites.yaml"
    path.write_text(yaml.safe_dump({"sites": {"ALCF_CRUX": {
        "facility": facility, "iri": {"base_url": "https://api.alcf.anl.gov", "resource_id": "r1", **(iri_extra or {})},
        "job_defaults": {"project": "P"}, "remote": {"work_dir": "/lus/eagle/x"}}}}))
    return path


def _fake_globusiri_defaults(monkeypatch, table):
    """Stand in for globusiri.config with IRI v2 support (DEFAULT_IRI_API_VERSION)."""
    import sys
    import types
    pkg, cfg = types.ModuleType("globusiri"), types.ModuleType("globusiri.config")
    cfg.DEFAULT_IRI_API_VERSION = table
    pkg.config = cfg
    monkeypatch.setitem(sys.modules, "globusiri", pkg)
    monkeypatch.setitem(sys.modules, "globusiri.config", cfg)


SITE = test_site("crux")


PM = test_site("perlmutter")


CRUX_ID, EAGLE_ID, POLARIS_ID = "00000000-0000-4000-8000-000000000006", "00000000-0000-4000-8000-000000000007", "55c1"


STATUS_API = "https://api.alcf.anl.gov/api/v"      # v1 or v2: GlobusIRI's iri.api_version


def _status_site(sites_yaml=True):
    site = copy.deepcopy(SITE)
    if sites_yaml:
        site["_globusiri"] = {"iri": {"base_url": "https://api.alcf.anl.gov",
                                      "resources": {"compute": CRUX_ID, "work_dir": EAGLE_ID}}}
    return site


def _fake_api(resources, incidents):
    def fetch(url, timeout):
        assert url.startswith(STATUS_API)
        return resources if "/resources" in url else incidents
    return fetch


def _res(rid, name, status, rtype="compute"):
    return {"id": rid, "name": name, "resource_type": rtype, "current_status": status}


def _inc(name, typ, start, end, rids, status="down", resolution="pending"):
    return {"id": name, "name": name, "type": typ, "status": status, "start": start, "end": end,
            "resolution": resolution, "resource_uris": [f"{STATUS_API}1/status/resources/{r}" for r in rids]}


def _clocked_wait(site, replies, **kw):
    """Run facility.wait with a fake clock: each sleep advances it; replies[i] answers check i."""
    from datetime import datetime, timedelta, timezone

    from ferret import facility as F
    t = [datetime(2026, 11, 23, 18, 0, tzinfo=timezone.utc)]
    calls, sleeps, lines = [0], [], []

    def fetch(url, timeout):
        res, inc = replies[min(calls[0], len(replies) - 1)]
        if "/incidents" in url:
            calls[0] += 1
            return inc
        return res

    def sleep(s):
        sleeps.append(s)
        t[0] += timedelta(seconds=s)
    st = F.wait(site, fetch=fetch, sleep=sleep, clock=lambda: t[0], log=lines.append, **kw)
    return st, sleeps, lines


def test_the_status_path_follows_globusiri_api_version(tmp_path, monkeypatch, capsys):
    """The status path is /api/<version>/status from GlobusIRI's iri.api_version (ALCF v2, NERSC v1);
        a profile's own api_path still wins; status.api_version is GlobusIRI's setting."""
    base = tmp_path
    # ---- facility status path follows globusiri api version
    # GlobusIRI 960959c (2026-11-30) talks IRI v2 to ALCF; Ferret's own status calls follow it.
    tmp_path = base / "1"
    tmp_path.mkdir()
    import sys

    from ferret.site import apply_globusiri_sites
    crux = load_site("crux")
    crux["status"].pop("api_path", None)
    for name in [m for m in sys.modules if m == "globusiri" or m.startswith("globusiri.")] + ["globusiri"]:
        monkeypatch.setitem(sys.modules, name, None)               # GlobusIRI before v2 (or absent): v1
                                                                   # (submodules too, when installed)
    site = apply_globusiri_sites(crux, _globusiri_sites(tmp_path))
    assert _status_urls(site).startswith("https://api.alcf.anl.gov/api/v1/status/")
    assert site["_globusiri"]["iri"]["api_version_from"].startswith("no iri.api_version")
    _fake_globusiri_defaults(monkeypatch, {"alcf": "v2", "nersc": "v1"})
    site = apply_globusiri_sites(crux, _globusiri_sites(tmp_path))
    assert _status_urls(site).startswith("https://api.alcf.anl.gov/api/v2/status/")
    assert "status.api_version=v2 (GlobusIRI's default for facility alcf)" in site["_globusiri"]["applied"]
    site = apply_globusiri_sites(crux, _globusiri_sites(tmp_path, {"api_version": "v1"}))
    assert _status_urls(site).startswith("https://api.alcf.anl.gov/api/v1/status/")   # sites.yaml wins
    assert site["_globusiri"]["iri"]["api_version_from"] == "iri.api_version"
    # ---- a profile api path still forces the path
    tmp_path = base / "2"
    tmp_path.mkdir()
    _fake_globusiri_defaults(monkeypatch, {"alcf": "v2"})
    crux = load_site("crux")
    crux["status"]["api_path"] = "/api/v1/status"
    site = apply_globusiri_sites(crux, _globusiri_sites(tmp_path))
    assert _status_urls(site).startswith("https://api.alcf.anl.gov/api/v1/status/")
    # ---- status api version is globusiri s setting
    # Set in a Ferret layer, status.api_version is ignored with a pointer to iri.api_version.
    from ferret import site as S
    found = S._shared_in({"status": {"api_version": "v2"}})
    assert found == {"status.api_version": "iri.api_version"}


def test_an_expired_facility_certificate_gets_its_own_hint():
    """ALCF Crux, 2026-11-27: the API server's certificate toward PBS had expired (HTTP 500)."""
    from ferret import hints
    hints.entries.cache_clear()
    err = ("IRI submit job: HTTP 500: {'detail': 'Compute query failed: [SSL: CERTIFICATE_VERIFY_FAILED] "
           "certificate verify failed: certificate has expired (_ssl.c:1032)'}")
    hint, final = hints.hint_for(err, {"site": "ALCF_CRUX"})[:2]
    assert "a facility fault; the job is fine" in hint and "ALCF_CRUX" in hint and final is False
    hints.entries.cache_clear()


def test_tokens_before_submit_and_status(tmp_path, monkeypatch, capsys):
    """Tokens are refreshed before submit and status; an unexpired token the facility rejects is caught."""
    base = tmp_path
    # ---- tokens refreshed before submit and status
    # GlobusIRI validate failed on expired IRI/HTTPS tokens: ferret refreshes them first.
    tmp_path = base / "1"
    tmp_path.mkdir()
    import types

    from ferret import submit as S
    calls = []

    import time as _time
    exp = {"iri": _time.time() - 7200, "https": _time.time() - 7200}     # both expired 2 h ago

    class R:
        def __init__(self, kind, err=None):
            self.kind, self.target, self.error = kind, "ALCF_CRUX", err
            self.result = types.SimpleNamespace(refreshed=True, expires_at=exp.get(kind), reason="refreshed",
                                                refresh_exists=True)

    class G:
        def token_status(self, kind, site=None, raise_errors=True):
            return [R(kind)]

        def refresh(self, kind, site=None, min_lifetime=None, raise_errors=True):
            calls.append((kind, site, min_lifetime))
            exp[kind] = _time.time() + 48 * 3600
            return [R(kind)]

        def submit(self, job, run_id=None, validate=True):
            calls.append(("submit", run_id))
            return {"run_id": run_id, "status": "active", "plugin_status": "submitted"}

        def monitor(self, ids):
            calls.append(("monitor", ids[0]))
            return {ids[0]: {"status": "active", "plugin_status": "running", "steps": {}}}

        def paths_info(self):
            return [("runs", str(tmp_path / "runs"), "")]
    from ferret.backends import globusiri as GI
    monkeypatch.setattr(GI, "client", lambda: G())
    b = tmp_path / "bundle"
    b.mkdir()
    (b / "workflow_summary.json").write_text(json.dumps({"run_name": "x"}))
    (b / "globusiri_job.yaml").write_text("site: ALCF_CRUX\nstaging:\n  e2e:\n    enabled: false\n")
    out = S.submit(b, run_id="x-1")
    assert calls[:3] == [("iri", "ALCF_CRUX", "2h"), ("https", "ALCF_CRUX", "2h"), ("submit", "x-1")]
    assert out["tokens"][0]["refreshed"]
    calls.clear()
    st = S.status("x-1")                       # still valid: no refresh, straight to monitor
    assert [c[0] for c in calls] == ["monitor"] and "tokens_refreshed" not in st
    exp["iri"] = _time.time() + 600            # expires within 2 h -> refreshed
    calls.clear()
    st = S.status("x-1")
    assert [c[0] for c in calls] == ["iri", "monitor"] and st["tokens_refreshed"]

    class Broken(G):                           # API refresh "succeeds" but nothing changes, CLI fails too
        def refresh(self, kind, site=None, min_lifetime=None, raise_errors=True):
            return [R(kind)]
    exp.update(iri=_time.time() - 60, https=_time.time() - 60)
    monkeypatch.setattr(GI, "client", lambda: Broken())
    from ferret.backends import globus_common as GC          # ensure_tokens lives there (shared with Compute)
    monkeypatch.setattr(GC, "_cli_refresh", lambda k, s: f"globusiri {k} refresh {s}: rc=3 refresh token expired")
    with pytest.raises(S.BackendError, match="still expired after refresh.*rc=3.*globusiri iri login ALCF_CRUX"):
        S.submit(b, run_id="x-2")
    # ---- unexpired but rejected token is caught
    # NERSC 2026-11-23: the IRI token was not expired but the facility answered 401.
    import ferret.cli as C
    import ferret.submit as S
    rejected = [("iri", "api", "FAIL", "GET /api/v1/account/projects -> 401 (token rejected); "
                                       "run: globusiri iri login NERSC_Perlmutter --force")]
    monkeypatch.setattr(C.auth_cmd, "token_lines", lambda site: iter([("iri", site, "valid 12.0 h", True)]))
    monkeypatch.setattr(C.auth_cmd, "live_token_checks", lambda site, kinds=("iri", "https"): rejected)
    rc = C.main(["--site", "perlmutter", "--globusiri-sites", str(GLOBUSIRI_SITES_FULL), "vet", "--no-status"])
    out = capsys.readouterr().out
    assert rc == 1 and "iri token rejected by NERSC_Perlmutter: globusiri iri login NERSC_Perlmutter --force" in out
    assert C.main(["--site", "perlmutter", "--globusiri-sites", str(GLOBUSIRI_SITES_FULL), "vet", "--no-status", "--offline"]) == 0
    # auth refresh: the refresh itself succeeds, the live check stops the stages (exit 3)
    monkeypatch.setattr(S, "_globusiri", lambda: object())
    monkeypatch.setattr(S, "ensure_tokens", lambda g, site, kinds, min_lifetime=None:
                        [{"kind": "iri", "target": site, "expires_at": 9e9}])
    assert C.main(["--site", "perlmutter", "auth", "refresh"]) == 3
    assert "token rejected by NERSC_Perlmutter" in capsys.readouterr().err
    assert C.main(["--site", "perlmutter", "auth", "refresh", "--offline"]) == 0


def test_facility_status_verdicts():
    """The facility's status from the IRI: up, maintenance and upcoming outages, down, degraded,
        unreachable; by name without a GlobusIRI config; a resource the IRI does not report leaves the
        verdict alone; the resource ids come from GlobusIRI's sites.yaml."""
    # ---- facility status up maintenance and upcoming
    from datetime import datetime, timezone

    from ferret import facility as F
    now = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
    res = [_res(CRUX_ID, "Crux", "up"), _res(EAGLE_ID, "Eagle", "up", "storage"), _res(POLARIS_ID, "Polaris", "down")]
    # all up; Polaris being down does not matter; next week's Crux maintenance is listed as upcoming
    st = F.check(_status_site(), now, _fake_api(res, [
        _inc("Polaris outage", "unplanned", "2026-11-24T10:00:00Z", None, [POLARIS_ID]),
        _inc("Crux PM", "planned", "2026-11-26T14:00:00Z", "2026-11-26T22:30:00Z", [CRUX_ID]),
        _inc("old", "planned", "2026-11-20T14:00:00Z", "2026-11-20T22:30:00Z", [CRUX_ID], resolution="completed")]))
    assert st.verdict == "up" and not st.blocking and not st.active
    assert [r["matched"] for r in st.resources] == ["compute", "work_dir"]
    assert [i["name"] for i in st.upcoming] == ["Crux PM"]
    # during the maintenance window (resource itself still says up): maintenance, blocking
    st = F.check(_status_site(), now, _fake_api(res, [
        _inc("Crux PM", "planned", "2026-11-24T14:00:00Z", "2026-11-24T22:30:00Z", [CRUX_ID])]))
    assert st.verdict == "maintenance" and st.blocking and st.active[0]["resources"] == ["Crux"]
    lines = "\n".join(F.to_lines(st))
    assert "MAINTENANCE" in lines and "NOW  [planned] Crux PM" in lines
    # ---- facility status down degraded and unreachable
    import urllib.error

    site = _status_site()
    st = F.check(site, fetch=_fake_api([_res(CRUX_ID, "Crux", "down")], []))
    assert st.verdict == "down" and st.blocking
    st = F.check(site, fetch=_fake_api({"items": [_res(CRUX_ID, "Crux", "up"),
                                                  _res(EAGLE_ID, "Eagle", "degraded", "storage")]}, []))
    assert st.verdict == "degraded" and not st.blocking               # reported, does not fail vet

    def offline(url, timeout):
        raise urllib.error.URLError("timed out")
    st = F.check(site, fetch=offline)
    assert st.verdict == "unknown" and not st.blocking and "timed out" in st.error
    # ---- facility status by name without globusiri config
    site = _status_site(sites_yaml=False)              # only the site profile: status.api + names
    st = F.check(site, fetch=_fake_api([_res("x1", "Crux Compute", "up"), _res("x2", "Aurora", "up")], []))
    assert st.verdict == "up" and [r["name"] for r in st.resources] == ["Crux Compute"]
    st = F.check(site, fetch=_fake_api([_res("x2", "Aurora", "up")], []))
    assert st.verdict == "unknown" and st.available == ["Aurora"]
    # ---- unreported resource does not make verdict unknown
    # ALCF 2026-11-24: Crux up, Eagle 'unknown' -> the verdict is up (and --wait returns).
    site = _status_site()
    res = [_res(CRUX_ID, "Crux", "up"), _res(EAGLE_ID, "Eagle", "unknown", "storage")]
    st = F.check(site, fetch=_fake_api(res, []))
    assert st.verdict == "up"
    assert "Eagle (storage, work_dir): unknown (not reported by the facility; ignored)" in "\n".join(F.to_lines(st))
    st = F.check(site, fetch=_fake_api([_res(CRUX_ID, "Crux", "down"), _res(EAGLE_ID, "Eagle", "unknown", "storage")], []))
    assert st.verdict == "down"
    st = F.check(site, fetch=_fake_api([_res(CRUX_ID, "Crux", "unknown"), _res(EAGLE_ID, "Eagle", "unknown", "storage")], []))
    assert st.verdict == "unknown"                         # nothing reports a state
    up = ([_res(CRUX_ID, "Crux", "up"), _res(EAGLE_ID, "Eagle", "unknown", "storage")], [])
    st, sleeps, _ = _clocked_wait(site, [([_res(CRUX_ID, "Crux", "down")], []), up])
    assert st.verdict == "up" and sleeps == [300]
    # ---- globusiri sites give status resource ids
    from ferret.site import apply_globusiri_sites
    iri = apply_globusiri_sites(copy.deepcopy(SITE), GLOBUSIRI_SITES_FULL)["_globusiri"]["iri"]
    assert iri["base_url"] == "https://api.alcf.anl.gov" and iri["resources"]["compute"] == CRUX_ID


def test_vet_fails_when_facility_in_maintenance(monkeypatch, capsys):
    import ferret.cli as C
    from ferret import facility as F
    monkeypatch.setattr(F, "_get_json", _fake_api([_res(CRUX_ID, "Crux", "up")], [
        _inc("Crux PM", "planned", "2020-01-01T00:00:00Z", None, [CRUX_ID])]))
    monkeypatch.setattr(C.auth_cmd, "token_lines", lambda site: iter([("iri", "ALCF_CRUX", "valid 5.0 h", True)]))
    monkeypatch.setattr(C.auth_cmd, "live_token_checks", lambda site, kinds=("iri", "https"): [("iri", "api", "OK", "accepted")])
    rc = C.main(["--globusiri-sites", str(GLOBUSIRI_SITES_FULL), "vet"])
    out = capsys.readouterr().out
    assert rc == 1 and "MAINTENANCE" in out and "- facility maintenance: wait" in out and "token" not in out.split("NOT ready")[1]
    assert C.main(["--globusiri-sites", str(GLOBUSIRI_SITES_FULL), "vet", "--no-status"]) == 0


def test_waiting_for_a_facility():
    """--wait: polls until up when the end is unknown, follows an announced end but checks early,
        and gives up after the timeout."""
    # ---- wait polls until up when end unknown
    site = _status_site()
    down = ([_res(CRUX_ID, "Crux", "down")], [])
    up = ([_res(CRUX_ID, "Crux", "up")], [])
    st, sleeps, lines = _clocked_wait(site, [down, down, up])
    assert st.verdict == "up" and sleeps == [300, 300]
    assert "end not announced" in lines[0] and "ready to submit" in lines[-1]
    # ---- wait follows announced end but checks early
    site = _status_site()
    pm = _inc("Crux PM", "planned", "2026-11-23T14:00:00Z", "2026-11-23T19:00:00Z", [CRUX_ID])
    maint = ([_res(CRUX_ID, "Crux", "down")], [pm])
    up = ([_res(CRUX_ID, "Crux", "up")], [])
    # end in 60 min: check after 30 min (wait_max_poll_s), then at end + 2 min grace
    st, sleeps, lines = _clocked_wait(site, [maint, maint, up])
    assert st.verdict == "up" and sleeps == [1800, 1800 + 120]
    assert "announced end 2026-11-23T19:00" in lines[0]
    # end already past but still down: back to the regular interval
    late = _inc("Crux PM", "planned", "2026-11-23T14:00:00Z", "2026-11-23T17:00:00Z", [CRUX_ID])
    st, sleeps, _ = _clocked_wait(site, [([_res(CRUX_ID, "Crux", "down")], [late]), up])
    assert sleeps == [300]
    # ---- wait gives up after timeout
    site = _status_site()
    st, sleeps, lines = _clocked_wait(site, [([_res(CRUX_ID, "Crux", "down")], [])], timeout_h=0.25, poll_s=300)
    assert st.verdict == "down" and sleeps == [300, 300, 300] and "giving up" in lines[-1]   # 15 min


