"""examples/spot/sitecustomize.py (the AMI proxy shim): Python loads only the first sitecustomize.py
on sys.path, so the shim must also run the release's own one, or packages that file sets up are
missing (seen 2026-12-29: RDOtoRDOTrigger failed with "No module named 'idna'")."""
import subprocess
import sys
from pathlib import Path

SHIM = Path(__file__).resolve().parents[1] / "examples" / "spot" / "sitecustomize.py"
CHECK = ("import relpkg, http.client\n"
         "c = http.client.HTTPSConnection('ami.in2p3.fr')\n"
         "print(relpkg.VALUE, c.host)\n")


def _area(tmp_path):
    (tmp_path / "shim").mkdir()
    (tmp_path / "shim" / "sitecustomize.py").write_text(SHIM.read_text())
    (tmp_path / "pkgs" / "relpkg").mkdir(parents=True)
    (tmp_path / "pkgs" / "relpkg" / "__init__.py").write_text("VALUE = 'found'\n")
    (tmp_path / "release").mkdir()
    (tmp_path / "release" / "sitecustomize.py").write_text(f"import sys\nsys.path.append({str(tmp_path / 'pkgs')!r})\n")
    return tmp_path


def _run(path, proxy="http://proxy.example:3128"):
    env = {"PYTHONPATH": path, "PATH": "/usr/bin:/bin", "https_proxy": proxy}
    return subprocess.run([sys.executable, "-c", CHECK], env=env, capture_output=True, text=True, check=False)


def test_shim_first_still_runs_the_releases_sitecustomize(tmp_path):
    a = _area(tmp_path)
    res = _run(f"{a / 'shim'}:{a / 'release'}")
    assert res.returncode == 0, res.stderr
    assert res.stdout.split() == ["found", "proxy.example"]      # the release's paths and the tunnel


def test_shim_without_a_release_sitecustomize_starts(tmp_path):
    a = _area(tmp_path)
    res = subprocess.run([sys.executable, "-c", "print('ok')"], env={"PYTHONPATH": str(a / "shim")},
                         capture_output=True, text=True, check=False)
    assert res.returncode == 0 and res.stdout.strip() == "ok", res.stderr


def test_without_a_proxy_connections_are_left_alone(tmp_path):
    a = _area(tmp_path)
    res = _run(f"{a / 'shim'}:{a / 'release'}", proxy="")
    assert res.stdout.split() == ["found", "ami.in2p3.fr"], res.stderr
