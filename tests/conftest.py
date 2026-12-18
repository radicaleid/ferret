"""Keep tests off the real GlobusIRI WORK_DIR and Ferret directories: commands that check or create
GlobusIRI paths (vet, submit, site paths) then work in a fresh temporary tree. Tests that need their
own locations set these variables again."""
import os
import tempfile
from pathlib import Path

import pytest
from helpers import GLOBUSIRI_SITES, USER_SITE_SETTINGS

# Test modules load profiles when they are imported (CRUX = test_site("crux")), before any fixture:
# give that a fresh Ferret home too, so a developer's own ferret_local (old copies) is never read.
_IMPORT_HOME = Path(tempfile.mkdtemp(prefix="ferret_tests_home_"))
(_IMPORT_HOME / "user").mkdir()
(_IMPORT_HOME / "user" / "config.yaml").write_text(USER_SITE_SETTINGS)
os.environ["FERRET_HOME"] = str(_IMPORT_HOME)
os.environ["GLOBUSIRI_CONFIG"] = str(GLOBUSIRI_SITES)


@pytest.fixture(autouse=True)
def isolated_dirs(tmp_path, monkeypatch):
    root = tmp_path / "_isolated"
    monkeypatch.setenv("GLOBUSIRI_WORK_DIR", str(root / "globusiri_work"))
    monkeypatch.setenv("FERRET_BUNDLE_DIR", str(root / "bundles"))
    monkeypatch.setenv("FERRET_HOME", str(root / "ferret_home"))   # never the project's ferret_local
    monkeypatch.setenv("FERRET_RESULTS_DIR", str(root / "results"))  # never ./results in the repo
    monkeypatch.setenv("GLOBUSIRI_CONFIG", str(GLOBUSIRI_SITES))       # GlobusIRI's shared settings
    # the project's own paths a profile needs (required_settings), as a person sets them in user/config.yaml
    user = root / "ferret_home" / "user"
    user.mkdir(parents=True)
    (user / "config.yaml").write_text(USER_SITE_SETTINGS)
    # no facility status API from tests (the watch asks it): a test that wants one passes a fake fetch
    from ferret import facility

    def offline(url, timeout):
        raise OSError(f"no network in tests ({url})")
    monkeypatch.setattr(facility, "_get_json", offline)

