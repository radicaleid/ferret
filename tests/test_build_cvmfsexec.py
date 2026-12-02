"""scripts/build_cvmfsexec.sh with a stand-in cvmfsexec repository (its makedist writes a small dist
and a self-extracting file): install under a new name with a .info file, never over an existing
file, *.local settings carried over, nothing left in the temporary folder."""
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "build_cvmfsexec.sh"

# makedist: `makedist [-v X] -m M SOURCE` makes dist/; `makedist -o FILE` packs it after a stub that
# answers -v with the cvmfsexec version (as the real self-extracting file does, through cvmfsexec -v)
MAKEDIST = r'''#!/bin/bash
if [ "$1" = -o ]; then
    out=$2
    { printf '#!/bin/bash\n[ "$1" = -v ] && { echo 4.99; exit 0; }\nexit 1\n__TAR_BELOW__\n'
      tar -czf - dist; } > "$out"
    chmod +x "$out"; exit 0
fi
[ -e dist ] && { echo "dist exists" >&2; exit 1; }
mkdir -p dist/etc/cvmfs dist/usr/bin
echo "args=$*" > dist/.cvmfsexecdist
printf 'CVMFS_HTTP_PROXY="auto;DIRECT"\n' > dist/etc/cvmfs/default.local
printf '#!/bin/bash\necho "CernVM-FS version 2.13.2"\n' > dist/usr/bin/cvmfs2; chmod +x dist/usr/bin/cvmfs2
'''


@pytest.fixture
def repo(tmp_path):
    """A git repository standing in for cvmfsexec, tagged v4.99."""
    r = tmp_path / "cvmfsexec_repo"
    r.mkdir()
    (r / "makedist").write_text(MAKEDIST)
    (r / "makedist").chmod(0o755)
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.org"]
    for cmd in (["init", "-q"], ["add", "."], ["commit", "-qm", "stand-in"], ["tag", "v4.99"]):
        subprocess.run(git + cmd, cwd=r, check=True)
    return r


def build(tmp_path, repo, *args):
    """Run the script (stand-ins for rpm2cpio and cpio on PATH, TMPDIR inside tmp_path)."""
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    for t in ("rpm2cpio", "cpio"):
        (tools / t).write_text("#!/bin/bash\nexit 0\n")
        (tools / t).chmod(0o755)
    (tmp_path / "tmp").mkdir(exist_ok=True)
    env = {"PATH": f"{tools}:{os.environ['PATH']}", "HOME": str(tmp_path), "TMPDIR": str(tmp_path / "tmp")}
    return subprocess.run(["bash", str(SCRIPT), "--cvmfsexec-repo", str(repo), *args],
                          capture_output=True, text=True, env=env, timeout=120)


def test_builds_and_installs_under_a_new_name_and_never_overwrites(tmp_path, repo):
    dest = tmp_path / "images"
    dest.mkdir()
    res = build(tmp_path, repo, "--dest", str(dest))
    assert res.returncode == 0, res.stderr
    new = dest / "cvmfsexec_4.99_el9"
    assert new.exists() and os.access(new, os.X_OK)
    info = (dest / "cvmfsexec_4.99_el9.info").read_text()
    assert "cvmfsexec=4.99 (v4.99," in info and "cvmfs_client=2.13.2" in info and "machine=rhel9-x86_64" in info
    assert "cvmfsexec_exe: " + str(new) in res.stdout and "cvmfsexec_name: cvmfsexec_4.99_el9" in res.stdout
    assert not list((tmp_path / "tmp").iterdir())                           # the work folder is gone
    assert not [p for p in dest.iterdir() if p.name.startswith(".")]        # no temporary file left
    # the same build again: nothing to do; a different file of that name: never overwritten
    res = build(tmp_path, repo, "--dest", str(dest))
    assert res.returncode == 0 and "already this build" in res.stderr
    new.write_text("production's copy")
    res = build(tmp_path, repo, "--dest", str(dest))
    assert res.returncode == 1 and "never overwritten" in res.stderr and new.read_text() == "production's copy"
    res = build(tmp_path, repo, "--dest", str(dest), "--name", "cvmfsexec_4.99_el9_b", "--machine", "rhel10-x86_64")
    assert res.returncode == 0 and "machine=rhel10-x86_64" in (dest / "cvmfsexec_4.99_el9_b.info").read_text()


def test_carries_the_local_settings_of_the_cvmfsexec_in_use(tmp_path, repo):
    """--keep-local: the *.local files of the old self-extracting file go into the new one (with a diff)."""
    old_dist = tmp_path / "old" / "dist" / "etc" / "cvmfs"
    (old_dist / "domain.d").mkdir(parents=True)
    (old_dist / "default.local").write_text('CVMFS_HTTP_PROXY="http://proxy.example.org:3128"\n')
    (old_dist / "domain.d" / "cern.ch.local").write_text("CVMFS_SERVER_URL=http://s1.example.org/cvmfs/@fqrn@\n")
    old = tmp_path / "cvmfsexec_old"
    with tarfile.open(tmp_path / "old.tgz", "w:gz") as tar:
        tar.add(tmp_path / "old" / "dist", arcname="dist")
    old.write_bytes(b"#!/bin/bash\nexit 0\n__TAR_BELOW__\n" + (tmp_path / "old.tgz").read_bytes())
    dest = tmp_path / "images"
    dest.mkdir()
    res = build(tmp_path, repo, "--dest", str(dest), "--keep-local", str(old))
    assert res.returncode == 0, res.stderr
    assert "2 *.local file(s) carried over" in res.stderr and "proxy.example.org" in res.stderr   # the diff
    line = next(i for i, l in enumerate((dest / "cvmfsexec_4.99_el9").read_bytes().split(b"\n")) if l == b"__TAR_BELOW__")
    payload = b"\n".join((dest / "cvmfsexec_4.99_el9").read_bytes().split(b"\n")[line + 1:])
    (tmp_path / "new.tgz").write_bytes(payload)
    with tarfile.open(tmp_path / "new.tgz") as tar:
        assert b"proxy.example.org" in tar.extractfile("dist/etc/cvmfs/default.local").read()
        assert b"s1.example.org" in tar.extractfile("dist/etc/cvmfs/domain.d/cern.ch.local").read()


def test_checks_before_building(tmp_path, repo):
    dest = tmp_path / "images"
    dest.mkdir()
    for args, msg in ((["--source", "osg"], "--dest DIR is required"), (["--dest", str(tmp_path / "no")], "not a folder"),
                      (["--dest", str(dest), "--source", "cern"], "osg, egi, default or none"),
                      (["--dest", str(dest), "--machine", "el9"], "looks like rhel9-x86_64"),
                      (["--dest", str(dest), "--keep-local", str(tmp_path / "none")], "is not a file")):
        res = build(tmp_path, repo, *args)
        assert res.returncode != 0 and msg in res.stderr, (args, res.stderr)
    res = build(tmp_path, repo, "--dest", str(dest), "--dry-run")
    assert res.returncode == 0 and "dry run: nothing built" in res.stderr and not list(dest.iterdir())
