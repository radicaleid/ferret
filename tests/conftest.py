"""Keep tests off the real GlobusIRI WORK_DIR and Ferret directories: commands that check or create
GlobusIRI paths (vet, submit, site paths) then work in a fresh temporary tree. Tests that need their
own locations set these variables again."""
import pytest
from helpers import GLOBUSIRI_SITES, USER_SITE_SETTINGS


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

