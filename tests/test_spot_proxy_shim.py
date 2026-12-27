"""examples/spot/sitecustomize.py: direct HTTPS connections go through $https_proxy, and nothing else changes."""
import os
import subprocess
import sys
from pathlib import Path

SHIM_DIR = Path(__file__).resolve().parents[1] / "examples" / "spot"
PROBE = ("import http.client; c = http.client.HTTPSConnection('atlas-ami.cern.ch', 443); "
         "print(c.host, c.port, c._tunnel_host, c._tunnel_port)")


def _connection_with(**env_vars):
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("https_proxy", "no_proxy")}
    env.update(env_vars, PYTHONPATH=str(SHIM_DIR))
    out = subprocess.run([sys.executable, "-c", PROBE], env=env, capture_output=True, text=True, check=True)
    return out.stdout.split()


def test_a_direct_connection_is_tunnelled_through_the_proxy():
    assert _connection_with(https_proxy="http://proxy.alcf.anl.gov:3128") == [
        "proxy.alcf.anl.gov", "3128", "atlas-ami.cern.ch", "443"]


def test_a_proxy_without_a_port_uses_port_80():
    assert _connection_with(https_proxy="proxy.example.org")[:2] == ["proxy.example.org", "80"]


def test_without_a_proxy_the_connection_is_unchanged():
    assert _connection_with() == ["atlas-ami.cern.ch", "443", "None", "None"]


def test_a_host_in_no_proxy_stays_direct():
    assert _connection_with(https_proxy="http://proxy.alcf.anl.gov:3128", no_proxy=".cern.ch") == [
        "atlas-ami.cern.ch", "443", "None", "None"]
