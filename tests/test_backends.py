"""The backend layout a Globus Compute layer builds on: shared Globus pieces in globus_common, imported
one way only, and the old import paths kept."""
import os
import subprocess
import sys


def test_globus_common_and_compute_never_load_the_iri_backend():
    """globus_common and globuscompute import only base and Ferret's core, so a Compute layer has no
    import cycle with globusiri.py and does not load the IRI job code (checked in a fresh interpreter)."""
    code = ("import sys, ferret.backends.globus_common, ferret.backends.globuscompute; "
            "print('ferret.backends.globusiri' in sys.modules)")
    # the child gets this test's import path: pytest's pythonpath setting is in-process only, so
    # without it the check would need an installed Ferret
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env).stdout
    assert out.strip() == "False"


def test_the_moved_helpers_keep_their_old_names():
    from ferret.backends import globus_common as GC
    from ferret.backends import globusiri as GI
    for name in ("client", "default_site", "job_site_kinds", "ensure_tokens", "token_summary"):
        assert getattr(GI, name) is getattr(GC, name)


def test_the_compute_placeholder_says_it_is_not_usable():
    from ferret import backends
    from ferret.backends.base import BackendUnavailable
    b = backends.get("globuscompute")
    ok, why = b.available()
    assert not ok and "not implemented" in why and not b.capabilities
    try:
        b.submit("job.yaml", "r1")
    except BackendUnavailable as exc:
        assert "--backend globusiri" in str(exc)
    else:
        raise AssertionError("the placeholder submitted")


def test_a_refreshed_token_shorter_than_asked_is_used_with_a_warning(monkeypatch):
    """A facility may issue tokens shorter than min_lifetime: accepted (blocking every submit would be
    worse), but the answer says so."""
    import time
    from types import SimpleNamespace as NS

    from ferret.backends import globus_common as GC
    expiries = iter([None, time.time() + 600])                    # before: expired; after: 10 minutes
    monkeypatch.setattr(GC, "_expiry", lambda g, kind, site: next(expiries))
    done = GC.ensure_tokens(NS(refresh=lambda *a, **k: []), "ALCF_CRUX", kinds=("iri",), min_lifetime="2h")
    assert done[0]["refreshed"] and "WARNING: less than the 2h asked for" in done[0]["message"]
