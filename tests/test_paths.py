"""GlobusIRI paths: local folders and private tokens, remote folders checked and created."""
import stat
from types import SimpleNamespace

import pytest

from ferret import gpaths


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("GLOBUSIRI_WORK_DIR", str(tmp_path / "gw"))
    monkeypatch.setenv("FERRET_BUNDLE_DIR", str(tmp_path / "bundles"))
    monkeypatch.setenv("FERRET_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("FERRET_CREATE_PATHS", raising=False)
    monkeypatch.delenv("GLOBUSIRI_CONFIG", raising=False)
    return tmp_path


def by_name(rows):
    return {r.what: r for r in rows}


@pytest.fixture(autouse=True)
def _fake_remote_errors(monkeypatch):
    """FakeIRI raises RuntimeError with .status; count it as GlobusIRI's RemoteError even when the
    real globusiri is installed (its RemoteError is a different class)."""
    monkeypatch.setattr(gpaths, "_remote_error_types", lambda: (RuntimeError, OSError))


class FakeIRI:
    """GlobusIRI API double: fs_stat/fs_ls/fs_mkdir on a set of existing remote dirs."""
    def __init__(self, existing, stat_501=False):
        self.existing, self.stat_501, self.made = set(existing), stat_501, []
        site = SimpleNamespace(work_dir="/pscratch/jobs", work_dir_resource_id="scratch",
                               log_dir="/pscratch/logs", log_dir_resource_id="scratch")
        self.config = SimpleNamespace(site=lambda name: site)

    def _err(self, status, msg):
        e = RuntimeError(msg)
        e.status = status
        return e

    def fs_stat(self, site, path, resource_id=None):
        if self.stat_501:
            raise self._err(501, "not implemented")
        if path not in self.existing:
            raise self._err(404, "No such file or directory")

    def fs_ls(self, site, path, resource_id=None):
        if path not in self.existing:
            raise self._err(404, "No such file or directory")

    def fs_mkdir(self, site, path, resource_id=None, parents=False):
        assert parents
        self.made.append(path)
        self.existing.add(path)


def test_local_paths_created_with_private_tokens(dirs):
    rows = by_name(gpaths.check_local(create=True))
    assert rows["WORK_DIR"].status == gpaths.CREATED and (dirs / "gw" / "runs").is_dir()
    assert stat.S_IMODE((dirs / "gw" / "tokens" / "iri").stat().st_mode) == 0o700
    assert rows["ferret bundles"].status == gpaths.CREATED and (dirs / "home").is_dir()
    extra = by_name(gpaths.check_local(create=True, extra=[("project results", dirs / "results")]))
    assert extra["project results"].status == gpaths.CREATED
    assert rows["sites.yaml"].status == gpaths.MISSING                  # never invented
    again = by_name(gpaths.check_local(create=True))
    assert again["runs"].status == gpaths.OK



def test_switched_off_by_flag_or_env(dirs, monkeypatch):
    assert not gpaths.create_enabled(flag_no_create=True)
    monkeypatch.setenv("FERRET_CREATE_PATHS", "0")
    assert not gpaths.create_enabled()
    rows = gpaths.check_local(create=gpaths.create_enabled())
    assert not (dirs / "gw").exists() and by_name(rows)["runs"].status == gpaths.MISSING
    probs = gpaths.problems(rows)
    assert len(probs) == 2 and "missing" in probs[0][0] and "sites.yaml" in probs[1][0]



def test_remote_dirs_checked_and_created():
    g = FakeIRI({"/pscratch/jobs"}, stat_501=True)
    rows = by_name(gpaths.check_remote("NERSC_Perlmutter", create=True, g=g))
    assert rows["remote.work_dir"].status == gpaths.OK and "ls" in rows["remote.work_dir"].detail
    assert rows["remote.log_dir"].status == gpaths.CREATED and g.made == ["/pscratch/logs"]
    g = FakeIRI(set())
    rows = by_name(gpaths.check_remote("NERSC_Perlmutter", create=False, g=g))
    assert rows["remote.work_dir"].status == gpaths.MISSING and g.made == []
