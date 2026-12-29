"""What every Globus-based backend shares: the GlobusIRI client, its site settings, token renewal
and data movement. The GlobusIRI backend uses it; a Globus Compute layer reuses it.

Import direction (no cycles): globus_common imports only base and Ferret's core modules (env, site,
timeutil), never a backend. globusiri.py and a future globuscompute.py import from here, never from
each other, so a Compute layer does not load the IRI job code it replaces.

    client()                       the GlobusIRI API object (its sites.yaml, tokens, run state)
    default_site()                 the GlobusIRI site when a job file names none
    job_site_kinds(job_yaml)       the job's site and the token kinds it needs (iri, https, e2e)
    ensure_tokens(g, site, kinds)  renew access tokens that expire soon (never prompts)
    token_summary(g, site, kinds)  read-only expiry of each token (dry runs)
    stage_in / stage_out           files to and from the facility over Globus HTTPS
                                   (Globus Transfer: g.e2e_stagein / g.e2e_stageout, same arguments)
    transfer_client(g)             GlobusIRI's Globus Transfer client, on the e2e token
                                   (ferret.e2e_sync uses it: folders between sites' storage, sync(),
                                   and the per-file check of a copy, compare())

Extension point: a Globus Compute layer keeps using these for tokens, the site's project and run
areas (GlobusIRI's sites.yaml) and moving files, and replaces only the job calls (IRI submit,
status, cancel) with Globus Compute's (see globuscompute.py). For folders or large inputs it can
stage with ferret.e2e_sync.sync() (Globus Transfer, a tracked GlobusIRI transfer run) instead of
stage_in, and check a stage-out with e2e_sync.compare(). Globus Compute's own login (its SDK's
token) is not one of GlobusIRI's kinds: ensure_tokens does not cover it.
"""
from __future__ import annotations

import time
from pathlib import Path

from ..env import get as setting   # FERRET_<NAME>
from ..timeutil import parse_duration
from .base import BackendError, BackendUnavailable


def client():
    """A GlobusIRI API object (BackendUnavailable when the package is missing)."""
    try:
        from globusiri import GlobusIRI
    except ImportError as exc:
        raise BackendUnavailable("globusiri not installed: pip install globusiri, then `globusiri init`, "
                                      "`globusiri iri login` and `globusiri https login <GlobusIRI site>`") from exc
    return GlobusIRI()


# ============================================================================ tokens

def default_site() -> str:
    """The GlobusIRI site when a job file names none: $FERRET_GLOBUSIRI_SITE, else the default site
    profile's globusiri_site (configs/defaults)."""
    from ..site import default_globusiri_site
    return default_globusiri_site()


def job_site_kinds(job_yaml: str | Path | None) -> tuple[str, list[str]]:
    """Site and token kinds a GlobusIRI job file needs (iri + https; e2e when Transfer staging is on)."""
    import yaml
    try:
        job = yaml.safe_load(Path(job_yaml).read_text()) if job_yaml else {}
    except (OSError, yaml.YAMLError):
        job = {}
    job = job if isinstance(job, dict) else {}
    kinds = ["iri", "https"]
    e2e = (job.get("staging") or {}).get("e2e") or job.get("e2e") or {}
    if isinstance(e2e, dict) and e2e.get("enabled"):
        kinds.append("e2e")
    return str(job.get("site") or default_site()), kinds


def _expiry(g, kind: str, site: str) -> float | None:
    try:
        for tr in g.token_status(kind, None if kind == "e2e" else site, raise_errors=False):
            if getattr(tr, "error", None) is None and getattr(tr.result, "expires_at", None):
                return float(tr.result.expires_at)
    except Exception:
        pass
    return None


def _seconds(life: str) -> float:
    """A token lifetime ('90m', '2h', '1d'; a plain number is seconds); refuses what it cannot read."""
    seconds = parse_duration(life, bare="s")
    if seconds is None:
        raise ValueError(f"token lifetime {life!r} not understood (FERRET_TOKEN_MIN_LIFETIME): use e.g. 90m, 2h, 1d")
    return seconds


def _cli_refresh(kind: str, site: str) -> str | None:
    """Fallback: `globusiri <kind> refresh <site>` (the command GlobusIRI's own messages give)."""
    import shutil
    import subprocess
    import sys
    exe = shutil.which("globusiri") or str(Path(sys.executable).with_name("globusiri"))
    cmd = [exe, kind, "refresh"] + ([] if kind == "e2e" else [site])
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{' '.join(cmd)}: {exc}"
    return None if r.returncode == 0 else f"{' '.join(cmd)}: rc={r.returncode} {(r.stderr or r.stdout).strip()[-300:]}"


def ensure_tokens(g, site: str, kinds=("iri", "https"), min_lifetime: str | None = None) -> list[dict]:
    """Refresh the access tokens that expire within min_lifetime (never prompts), then verify the
    new expiry. API first (GlobusIRI.refresh), `globusiri <kind> refresh <site>` as fallback.
    Raises BackendError when a token is still not valid afterwards (a login is needed)."""
    life = min_lifetime or setting("TOKEN_MIN_LIFETIME", "2h")
    need = _seconds(life)
    done, problems, failed = [], [], []
    for kind in kinds:
        tgt = None if kind == "e2e" else site
        before = _expiry(g, kind, site)
        if before and before - time.time() > need:
            done.append({"kind": kind, "target": site, "refreshed": False, "expires_at": before,
                         "message": f"valid for {(before - time.time()) / 3600:.1f} h"})
            continue
        err = None
        try:
            for r in g.refresh(kind, tgt, min_lifetime=life, raise_errors=False):
                if getattr(r, "error", None) is not None:
                    err = f"{type(r.error).__name__}: {r.error}"
        except Exception as exc:                       # API mismatch etc.: try the CLI
            err = f"{type(exc).__name__}: {exc}"
        after = _expiry(g, kind, site)
        # After a refresh, a token with a minute left is accepted (with a warning below): a facility
        # may issue tokens shorter than min_lifetime, and refusing those would block every submit.
        if not after or after - time.time() <= 60:
            cli_err = _cli_refresh(kind, site)
            after = _expiry(g, kind, site)
            if cli_err:
                err = f"{err}; {cli_err}" if err else cli_err
        if after and after - time.time() > 60:
            left = after - time.time()
            short = f" (WARNING: less than the {life} asked for)" if left < need else ""
            done.append({"kind": kind, "target": site, "refreshed": True, "expires_at": after,
                         "message": f"refreshed; valid for {left / 3600:.1f} h{short}"})
        else:
            problems.append(f"{kind} {site}: still expired after refresh ({err or 'no error reported'})")
            failed.append(kind)
    if problems:
        logins = " && ".join(login_command(kind, site) for kind in failed)
        raise BackendError("token refresh failed: " + "; ".join(problems)
                           + f". If the refresh token expired, log in once: {logins}")
    return done


def login_command(kind: str, site: str) -> str:
    """The command that logs in for one token kind (e2e tokens are not per site)."""
    return f"globusiri {kind} login" + ("" if kind == "e2e" else f" {site}")



def _token_status(g, kind: str, site: str):
    """GlobusIRI's stored status of one token (TokenStatus: expires_at, refresh_exists, ...), or None."""
    try:
        for tr in g.token_status(kind, None if kind == "e2e" else site, raise_errors=False):
            if getattr(tr, "error", None) is None and getattr(tr, "result", None) is not None:
                return tr.result
    except Exception:
        pass
    return None


def token_summary(g, site: str, kinds=("iri", "https")) -> list[dict]:
    """Read-only: each token as GlobusIRI has it stored, for dry runs. Refreshes nothing.

    Returns [{kind, site, valid, refreshable, ready, text}]: valid = the access token has time left;
    refreshable = a refresh token is stored, so ensure_tokens() would renew it without a login;
    ready = valid or refreshable (what a real submit needs)."""
    out = []
    for kind in kinds:
        status = _token_status(g, kind, site)
        expires = getattr(status, "expires_at", None)
        left_h = (float(expires) - time.time()) / 3600 if expires else None
        valid = left_h is not None and left_h > 0
        refreshable = bool(getattr(status, "refresh_exists", False))
        login = f"`{login_command(kind, site)}`"
        if valid:
            text = f"valid for {left_h:.1f} h"
        elif refreshable:
            text = "expired; a real submit would refresh it (refresh token stored)"
        else:
            text = f"expired or missing, and no refresh token: {login}"
        out.append({"kind": kind, "site": site, "valid": valid, "refreshable": refreshable,
                    "ready": valid or refreshable, "text": text})
    return out


# ============================================================================ data movement

def transfer_client(g):
    """GlobusIRI's Globus Transfer client (on the e2e token): .call(what, fn) runs fn(TransferClient)
    and turns Globus errors into GlobusIRI's, with the login that fixes them. The one place Ferret
    reaches GlobusIRI's Transfer client, so a change there is met only here."""
    try:
        return g._transfer()
    except AttributeError as exc:
        raise BackendError("this GlobusIRI has no Transfer client (GlobusIRI._transfer); "
                           "update globusiri for `ferret e2e`") from exc


def stage_in(g, site: str, files: list[str], remote_dir: str) -> list:
    """Upload local files into remote_dir on the facility (Globus HTTPS; the folder is made if missing).

    Inputs: g = client(), site = GlobusIRI site key, files = local paths, remote_dir = facility path.
    Returns GlobusIRI's per-file results. Side effects: writes on the facility.
    Extension point: a Globus Compute layer stages a run's inputs with this before it starts the task.
    """
    return g.https_stagein(site, list(files), remote_dir, mkdir=True)


def stage_out(g, site: str, files: list[str], local_dir: str | Path, overwrite: bool = False) -> list:
    """Download facility files into local_dir (Globus HTTPS).

    Inputs: g = client(), site = GlobusIRI site key, files = facility paths, local_dir = local folder.
    Returns GlobusIRI's per-file results. Side effects: writes in local_dir.
    Extension point: a Globus Compute layer brings back results.tgz and the logs with this.
    """
    return g.https_stageout(site, list(files), str(local_dir), overwrite=overwrite)
