"""Ferret's settings: $FERRET_HOME copies and updates, user/config.yaml, templates, the
settings GlobusIRI owns, the default site and queue, presets, --config-path, GlobusIRI
overlays, retired names."""
import copy
import json
import re
from pathlib import Path

import pytest
import yaml
from helpers import GLOBUSIRI_SITES_FULL, test_site

from ferret import adopt, cli, configs, presets, site
from ferret.adopt import batch
from ferret.site import load_site, site_names

PM, CRUX = test_site("perlmutter"), test_site("crux")


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "ferret_home"
    monkeypatch.setenv("FERRET_HOME", str(h))
    monkeypatch.setattr(configs, "_notes_given", set())
    return h


def _said():
    lines = []
    return lines, lines.append


def _old_unedited_template(home, name="jobinfo.sh.j2"):
    """Make <home>/templates/<name> look copied from an older ferret and never edited."""
    configs.ensure_home(say=lambda _l: None)
    manifest = json.loads((home / ".copied_from").read_text())
    old = home / "templates" / name
    old.write_text("# written for an older job format\n")
    manifest["files"][f"templates/{name}"] = configs._sha(old)
    (home / ".copied_from").write_text(json.dumps(manifest))
    return old


def _gsites(tmp_path, crux: dict) -> str:
    p = tmp_path / "globusiri_sites.yaml"
    p.write_text(yaml.safe_dump({"sites": {"ALCF_CRUX": crux}}))
    return str(p)


@pytest.fixture
def ready_home(tmp_path, monkeypatch):
    """$FERRET_HOME made, with no FERRET_SITE / FERRET_GLOBUSIRI_SITE from the shell."""
    monkeypatch.setenv("FERRET_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("FERRET_SITE", raising=False)
    monkeypatch.delenv("FERRET_GLOBUSIRI_SITE", raising=False)
    configs.ensure_home(say=lambda _line: None)
    return tmp_path / "home"


def _user_config(home, data):
    path = home / "user" / "config.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data))


SITE = test_site("crux")


PM = test_site("perlmutter")


def test_home_copies(monkeypatch, home):
    """$FERRET_HOME defaults to the project folder; the first run copies the configs and keeps them; a
        warning when the package changed a copied file."""
    # ---- default home is the project folder
    monkeypatch.delenv("FERRET_HOME", raising=False)
    repo = Path(__file__).resolve().parents[1]                       # a source checkout: the repo
    assert configs.home() == repo / "ferret_local"
    assert "source checkout" in configs.home_reason()
    monkeypatch.setenv("FERRET_HOME", str(home))
    # ---- first run copies then keeps
    lines, say = _said()
    configs.ensure_home(say=say)
    assert (home / "configs" / "sites" / "crux.yaml").is_file() and (home / "templates" / "adopt_batch.sh.j2").is_file()
    assert (home / "user" / "discovered").is_dir()
    manifest = json.loads((home / ".copied_from").read_text())
    assert "configs/sites/crux.yaml" in manifest["files"] and manifest["version"]
    assert any(line.startswith("copied the package's configs/") for line in lines)
    (home / "configs" / "sites" / "crux.yaml").write_text("# mine\n")
    lines, say = _said()
    done = configs.ensure_home(say=say)
    assert f"{home / 'configs'} exists: kept" in done and lines == []          # nothing overwritten, nothing to say
    assert (home / "configs" / "sites" / "crux.yaml").read_text() == "# mine\n"
    # ---- warns when the package changed a copied file
    configs.ensure_home(say=lambda _l: None)
    manifest = json.loads((home / ".copied_from").read_text())
    old_crux = home / "configs" / "sites" / "crux.yaml"                # as copied from an older ferret
    old_crux.write_text("older crux\n")
    manifest["files"]["configs/sites/crux.yaml"] = configs._sha(old_crux)
    manifest["files"]["configs/presets/atlas.yaml"] = "0" * 64          # older, and then edited by you
    (home / ".copied_from").write_text(json.dumps(manifest))
    (home / "configs" / "presets" / "atlas.yaml").write_text("name: atlas\n")
    (home / "configs" / "cron" / "hosts.yaml").unlink()                         # ...and one never copied
    (home / "templates" / "jobinfo.sh.j2").write_text("# my edit only\n")      # yours alone: not reported
    lines, say = _said()
    configs.check_copies(say=say)
    text = "\n".join(lines)
    assert "sites/crux.yaml: the installed ferret changed it since it was copied" in text
    assert "presets/atlas.yaml: the installed ferret changed it, and so did you" in text
    assert "cron/hosts.yaml: new in the installed ferret" in text
    assert "jobinfo.sh.j2" not in text and len(lines) == 3


def test_update_replaces_unedited_and_writes_new_beside_edited(home):
    configs.ensure_home(say=lambda _l: None)
    manifest = json.loads((home / ".copied_from").read_text())
    for rel in ("configs/sites/crux.yaml", "configs/presets/atlas.yaml"):
        manifest["files"][rel] = "0" * 64
    (home / ".copied_from").write_text(json.dumps(manifest))
    (home / "configs" / "sites" / "crux.yaml").write_text("old copy\n")
    manifest["files"]["configs/sites/crux.yaml"] = configs._sha(home / "configs" / "sites" / "crux.yaml")
    (home / ".copied_from").write_text(json.dumps(manifest))               # crux: unedited old copy
    (home / "configs" / "presets" / "atlas.yaml").write_text("my atlas\n")  # atlas: edited by you
    out = "\n".join(configs.update())
    package = configs.package_dir() / "configs"
    assert (home / "configs" / "sites" / "crux.yaml").read_text() == (package / "sites" / "crux.yaml").read_text()
    assert (home / "configs" / "presets" / "atlas.yaml").read_text() == "my atlas\n"
    assert (home / "configs" / "presets" / "atlas.yaml.new").read_text() == (package / "presets" / "atlas.yaml").read_text()
    assert "updated" in out and "atlas.yaml.new" in out
    lines, say = _said()
    configs.check_copies(say=say)
    assert lines == []                                                     # told once, then quiet


def test_user_config(home):
    """user/config.yaml changes only what it names and rejects unknown sections."""
    # ---- user config changes only what it names
    from ferret import hints, presets
    from ferret.site import load_site
    (home / "user").mkdir(parents=True)
    (home / "user" / "config.yaml").write_text(yaml.safe_dump({
        "sites": {"crux": {"batch": {"keep_scratch": "always"}, "queues": {"debug": {"max_nodes": 2}}}},
        "presets": {"atlas": {"env": {"EXTRA": "1"}}},
        "errors": {"error_hints": [{"match": "my facility says no", "hint": "ask the admins"}]}}))
    crux = load_site("crux")
    assert crux["batch"]["keep_scratch"] == "always" and crux["queues"]["debug"]["max_nodes"] == 2
    assert crux["queues"]["debug"]["max_walltime_min"] == 120                 # the rest from the profile
    assert crux["_layers"][-1].endswith("config.yaml (sites.crux)")
    assert presets.load(["atlas"], crux)["env"]["EXTRA"] == "1"
    hints.entries.cache_clear()
    assert hints.hint_for("job: my facility says no", {})[0] == "ask the admins"
    hints.entries.cache_clear()
    # ---- user config rejects unknown sections
    (home / "user" / "config.yaml").write_text("sitez: {}\n")
    with pytest.raises(ValueError, match="unknown section"):
        configs.user_settings()


def test_template_copies(home, tmp_path, capsys):
    """Templates come from the copy in $FERRET_HOME; an old unedited copy is refused (the CLI exits 7),
        an edited old copy is used with a warning."""
    base = tmp_path
    # ---- templates come from the copy
    from ferret.templating import env
    configs.ensure_home(say=lambda _l: None)
    (home / "templates" / "ferret_label.pl").write_text("# my label filter\n")
    from ferret.jobscript import label_script_text
    assert label_script_text() == "# my label filter\n"
    assert env().get_template("adopt_batch.sh.j2").filename.startswith(str(home))
    # ---- an old unedited template copy is refused
    # Review N4: templates are code; an unedited copy older than the installed ferret must not
    # render a job beside newer Python (it used to, with only a warning).
    old = _old_unedited_template(home)
    with pytest.raises(configs.StaleTemplateError, match="config update") as err:
        env()
    assert str(old) in str(err.value)
    with pytest.raises(configs.StaleTemplateError):
        label_script_text()                                               # the plain-file lookup too
    lines, say = _said()
    configs.check_copies(say=say)
    assert any("jobs are not written from it" in line for line in lines)
    configs.update()                                                      # the fix the message names
    assert env().get_template("jobinfo.sh.j2").filename.startswith(str(home))
    # ---- an edited old template copy is used with a warning
    old = _old_unedited_template(home)
    old.write_text("# my own edit\n")                                     # old and edited: yours
    assert env().get_template("jobinfo.sh.j2").filename == str(old)
    lines, say = _said()
    configs.check_copies(say=say)
    assert any("and so did you" in line for line in lines)
    # ---- the cli refuses with exit 7
    tmp_path = base / "4"
    tmp_path.mkdir()
    _old_unedited_template(home, "adopt_batch.sh.j2")
    script = tmp_path / "hello.sh"
    script.write_text("echo hi\n")
    rc = cli.main(["--site", "crux", "adopt", "render", "-o", str(tmp_path / "out"), str(script)])
    assert rc == cli.EXIT_STALE and "Nothing was written" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_old_discovered_overrides_are_copied_only_on_request(home, tmp_path, monkeypatch, capsys):
    """~/.ferret (before 0.4.0) is never touched on its own; `init --migrate-old-state` copies its
    overrides into $FERRET_HOME (the originals stay), and its dry run only lists them."""
    old = tmp_path / "dot_ferret"
    old.mkdir()
    original = old / "site_discovered.crux.yaml"
    original.write_text("queues: {debug: {max_nodes: 3}}\n")
    monkeypatch.setattr(configs, "OLD_STATE_DIR", old)
    new = home / "user" / "discovered" / "crux.yaml"
    said = []
    configs.ensure_home(say=said.append)
    assert not new.exists() and original.is_file()                       # nothing automatic ...
    assert any("--migrate-old-state" in line for line in said)          # ... but every command says so
    assert cli.main(["init", "--dry-run", "--migrate-old-state"]) == 0
    assert "would copy" in capsys.readouterr().out and not new.exists()
    assert cli.main(["init", "--migrate-old-state"]) == 0
    assert new.is_file() and original.is_file()                           # copied, original left
    from ferret.site import load_site
    assert load_site("crux")["queues"]["debug"]["max_nodes"] == 3
    assert configs.migrate_old_state() == []                              # never replaces


def test_config_commands(home, capsys):
    assert cli.main(["config", "paths"]) == 0
    out = capsys.readouterr().out
    assert f"FERRET_HOME   {home}" in out and "sites" in out and "templates" in out
    assert cli.main(["--no-globusiri-sites", "config", "show", "sites/crux"]) == 0
    out = capsys.readouterr().out
    assert "# sites/crux, from (later wins):" in out and "scheduler: pbs" in out
    assert cli.main(["config", "update"]) == 0 and "up to date" in capsys.readouterr().out
    with pytest.raises(ValueError):
        cli.config_cmd.cmd_config_show(type("A", (), {"what": "nonsense", "globusiri_sites": None, "no_globusiri_sites": True})())


def test_settings_globusiri_owns(home, tmp_path, monkeypatch, capsys):
    """The settings GlobusIRI owns (site.SHARED_KEYS): ignored with a warning in Ferret's layers, supplied
        by GlobusIRI; a missing project, a missing config and a missing iri.base_url name the key and file."""
    base = tmp_path
    # ---- shared keys set in ferret layers are ignored with a warning
    from ferret import site as S
    monkeypatch.setattr(S, "_shared_warned", set())
    (home / "user").mkdir(parents=True)
    (home / "user" / "config.yaml").write_text(yaml.safe_dump({"sites": {"crux": {
        "batch": {"account": "MINE", "resources": {"constraint": "gpu", "n_cpu_per_node": 64}},
        "storage": {"work_root": "/mine"}, "status": {"api": "https://mine"}}}}))
    crux = S.load_site("crux")
    assert "account" not in crux["batch"] and "work_root" not in crux["storage"] and "api" not in crux["status"]
    assert crux["batch"]["resources"] == {"n_core_per_node": 64}           # Ferret's layout key stays (as GlobusIRI names it)
    err = capsys.readouterr().err
    for key, gkey in (("batch.account", "job_defaults.project"), ("batch.resources.constraint", "job_defaults.constraint"),
                      ("storage.work_root", "remote.work_dir"), ("status.api", "iri.base_url")):
        assert f"ferret: {key} in {home / 'user' / 'config.yaml'} (sites.crux) is ignored" in err
        assert f"set {gkey} under sites.ALCF_CRUX in GlobusIRI's sites.yaml" in err
    S.load_site("crux")
    assert capsys.readouterr().err == ""                                    # once per key and file
    # ---- globusiri supplies the shared keys
    tmp_path = base / "2"
    tmp_path.mkdir()
    from ferret.site import load
    crux = load("crux", globusiri_sites=_gsites(tmp_path, {
        "job_defaults": {"project": "P1", "custom_attributes": {"place": "scatter"}},
        "remote": {"work_dir": "/w"}, "iri": {"base_url": "https://iri"}}))
    assert crux["batch"]["account"] == "P1" and crux["batch"]["custom_attributes"] == {"place": "scatter"}
    assert crux["storage"]["work_root"] == "/w" and crux["_globusiri"]["iri"]["base_url"] == "https://iri"
    # ---- a job without a project is refused naming the key and file
    tmp_path = base / "3"
    tmp_path.mkdir()
    gpath = _gsites(tmp_path, {"remote": {"work_dir": "/w"}})               # no job_defaults.project
    crux = load("crux", globusiri_sites=gpath)
    (tmp_path / "s.sh").write_text("#!/bin/bash\necho hi\n")
    with pytest.raises(ValueError) as err:
        adopt.plan(tmp_path / "s.sh", [], crux, presets=["none"], container=adopt.Container("none"))
    assert f"needs job_defaults.project under sites.ALCF_CRUX in {gpath}; add it there" in str(err.value)
    jobs, _ = adopt.plan(tmp_path / "s.sh", [], crux, presets=["none"], container=adopt.Container("none"),
                         sets=["resources.project=GIVEN"])                    # the job gives it: fine
    assert jobs[0].job["resources"]["project"] == "GIVEN"
    # ---- no globusiri config at all says where it was looked for
    tmp_path = base / "4"
    tmp_path.mkdir()
    crux = load("crux", globusiri_sites=str(tmp_path / "missing.yaml"))
    (tmp_path / "s.sh").write_text("#!/bin/bash\n")
    with pytest.raises(ValueError, match="none found: --globusiri-sites, \\$GLOBUSIRI_CONFIG"):
        adopt.plan(tmp_path / "s.sh", [], crux, presets=["none"], container=adopt.Container("none"))
    # ---- facility status without iri base url names the globusiri key
    tmp_path = base / "5"
    tmp_path.mkdir()
    from ferret import facility
    gpath = _gsites(tmp_path, {"job_defaults": {"project": "P1"}})
    st = facility.check(load("crux", globusiri_sites=gpath), fetch=lambda url, t: {})
    assert st.error == f"no status API: set iri.base_url under sites.ALCF_CRUX in {gpath}"


def test_the_default_site(ready_home, monkeypatch, capsys):
    """The default site comes from configs/defaults, user/config.yaml and $FERRET_SITE; none is a clear
        error; the fallback GlobusIRI site follows it; the CLI uses it."""
    # ---- the default site comes from settings
    assert site.default_site_name() == "crux"                         # configs/defaults/defaults.yaml
    _user_config(ready_home, {"defaults": {"site": "perlmutter"}})
    assert site.default_site_name() == "perlmutter"                   # user/config.yaml
    monkeypatch.setenv("FERRET_SITE", "crux")
    assert site.default_site_name() == "crux"                         # the shell wins
    # ---- no default site is a clear error
    monkeypatch.delenv("FERRET_SITE")
    _user_config(ready_home, {"defaults": {"site": None}})
    with pytest.raises(ValueError, match="no site named"):
        site.default_site_name()
    # ---- the globusiri site follows the default profile
    from ferret.backends import globusiri
    _user_config(ready_home, {"defaults": {"site": "crux"}})
    assert globusiri.default_site() == site.load_site("crux")["globusiri_site"]
    _user_config(ready_home, {"defaults": {"site": "perlmutter"}})
    assert globusiri.default_site() == site.load_site("perlmutter")["globusiri_site"]
    monkeypatch.setenv("FERRET_GLOBUSIRI_SITE", "SOMEWHERE")
    assert globusiri.default_site() == "SOMEWHERE"
    # ---- the cli uses the default site
    from ferret import cli
    _user_config(ready_home, {"defaults": {"site": "perlmutter"}})
    assert cli.main(["--no-globusiri-sites", "site", "show", "--json"]) == 0
    assert '"profile": "perlmutter"' in capsys.readouterr().out


@pytest.mark.parametrize("name", ["crux", "perlmutter"])
def test_no_default_queue_means_no_queue_directive(ready_home, name):
    profile = site.load_site(name)
    assert f"-q {profile['default_queue']}" in batch.render(profile)
    profile.pop("default_queue")
    text = batch.render(profile)
    assert not re.search(r"^#(SBATCH|PBS) -q", text, re.M)


def test_config_path_adds_keys_and_new_sites(tmp_path, monkeypatch):
    add = tmp_path / "project_configs" / "sites"                            # laid out like configs/
    add.mkdir(parents=True)
    (add / "perlmutter.yaml").write_text("campaign: {poll_s: 5}\nqueues: {debug: {max_nodes: 4}}\n")
    (add / "mysite.yaml").write_text("name: MY_SITE\nglobusiri_site: MY\nscheduler: slurm\n")
    monkeypatch.setenv("FERRET_CONFIG_PATH", str(add.parent))
    s = load_site("perlmutter")
    assert s["campaign"]["poll_s"] == 5 and s["queues"]["debug"]["max_nodes"] == 4
    assert s["queues"]["regular"]["max_walltime_min"] == 2880                 # the rest is untouched
    assert "mysite" in site_names() and load_site("mysite")["name"] == "MY_SITE"
    assert "campaign" not in CRUX                                            # project keys are not Ferret's


def test_atlas_preset_and_no_preset():
    assert presets.names_for(PM) == ["atlas"]
    p = presets.load(["atlas"], PM)
    assert p["env"]["FRONTIER_SERVER"] == PM["network"]["frontier_server"]
    assert "alias setupATLAS" in p["login_env"]
    assert presets.load(["atlas"], CRUX)["containers"]["el9"].endswith(".sif")   # the site's image wins
    from ferret.adopt import batch
    assert "setupATLAS" not in batch.render(PM, ["none"])
    with pytest.raises(ValueError, match="no preset"):
        presets.load(["cms"], PM)


def test_globusiri_overlays(tmp_path, monkeypatch):
    """GlobusIRI's sites.yaml over the profiles (Crux, Perlmutter); one lookup, honouring GLOBUSIRI_CONFIG."""
    base = tmp_path
    # ---- globusiri sites overlay
    from ferret.site import apply_globusiri_sites
    site = apply_globusiri_sites(SITE, GLOBUSIRI_SITES_FULL)
    assert site["_globusiri"]["error"] is None
    assert site["storage"]["work_root"] == "/lus/eagle/projects/MyProject/auser/IRI_workdir/jobs"
    # cache base lustre sits beside GlobusIRI's job directories (crux.yaml follows its work_dir)
    assert site["cvmfs"]["cache"]["lustre_root"] == "/lus/eagle/projects/MyProject/auser/IRI_workdir/cvmfsexec_cache"
    assert "cvmfs.cache.lustre_root=/lus/eagle/projects/MyProject/auser/IRI_workdir/cvmfsexec_cache" \
        in site["_globusiri"]["applied"]
    pinned = copy.deepcopy(SITE); pinned["cvmfs"]["cache"].update(lustre_follow_globusiri=False, lustre_root="/own")
    assert apply_globusiri_sites(pinned, GLOBUSIRI_SITES_FULL)["cvmfs"]["cache"]["lustre_root"] == "/own"
    assert site["batch"]["account"] == "MyProject" and site["batch"]["custom_attributes"]["filesystems"] == "home:eagle"
    missing = apply_globusiri_sites(dict(SITE, globusiri_site="NOPE"), GLOBUSIRI_SITES_FULL)
    assert "not in" in missing["_globusiri"]["error"]
    # ---- perlmutter globusiri overlay
    s = apply_globusiri_sites(copy.deepcopy(PM), GLOBUSIRI_SITES_FULL)
    assert s["_globusiri"]["error"] is None
    assert s["batch"]["account"] == "m0000" and s["batch"]["resources"]["constraint"] == "cpu"
    assert s["storage"]["work_root"].startswith("/pscratch/sd/a/auser/") and not s["cvmfs"]["cache"].get("lustre_root")   # native CVMFS: no cvmfsexec cache
    assert s["_globusiri"]["iri"]["base_url"] == "https://api.iri.nersc.gov"
    # ---- one sites yaml lookup honours globusiri config
    tmp_path = base / "3"
    tmp_path.mkdir()
    from ferret import gpaths
    from ferret.backends.globusiri import runs_dir
    from ferret.site import globusiri_sites_path
    monkeypatch.setenv("GLOBUSIRI_WORK_DIR", str(tmp_path / "work"))
    monkeypatch.delenv("GLOBUSIRI_CONFIG", raising=False)
    assert gpaths.sites_yaml_path() == tmp_path / "work" / "config" / "sites.yaml"
    assert globusiri_sites_path() is None                                     # no file there
    elsewhere = tmp_path / "my_sites.yaml"
    elsewhere.write_text("sites: {}\n")
    monkeypatch.setenv("GLOBUSIRI_CONFIG", str(elsewhere))
    assert globusiri_sites_path() == elsewhere == gpaths.sites_yaml_path()
    row = [r for r in gpaths.check_local(create=False) if r.what == "sites.yaml"][0]
    assert row.path == str(elsewhere)                                          # `ferret site paths` agrees
    assert runs_dir() == (tmp_path / "work").resolve() / "runs"


def test_retired_names_warn_once(monkeypatch, capsys):
    """Retired environment names and profile keys are named once and ignored."""
    # ---- env retired names warn once and are ignored
    from ferret import env
    monkeypatch.setattr(env, "_warned", set())
    monkeypatch.delenv("FERRET_LLM_MODEL", raising=False)
    monkeypatch.setenv("HEPAGENT_LLM_MODEL", "old-model")
    assert env.get("LLM_MODEL") is None and env.get("LLM_MODEL") is None   # the old name is not read
    err = capsys.readouterr().err
    assert err.count("HEPAGENT_LLM_MODEL is no longer read; use FERRET_LLM_MODEL") == 1
    monkeypatch.setenv("FERRET_LLM_MODEL", "new-model")
    assert env.get("LLM_MODEL") == "new-model"
    monkeypatch.setenv("FERRET_NO_DISCOVERED", "0")
    assert not env.flag("NO_DISCOVERED") and env.get("MISSING", "dflt") == "dflt"
    # ---- a retired profile key is named once
    from ferret import site as S
    monkeypatch.setattr(S, "_shared_warned", set())
    S._normalize({"profile": "old", "software": {"launch_tasks": "mpiexec -n 4"}})
    S._normalize({"profile": "old", "software": {"launch_tasks": "mpiexec -n 4"}})
    err = capsys.readouterr().err
    assert err.count("software.launch_tasks in site profile old is no longer read; use software.launch_nodes") == 1




def test_the_project_paths_a_profile_needs(tmp_path, capsys):
    """The Crux profile ships no project paths (required_settings: software.image, cvmfs.exe):
    without them a job in a container is refused naming the keys and the user/config.yaml lines,
    `vet` lists them, and --container none still works. Set, el9 follows software.image."""
    import os

    from helpers import workflow
    home = Path(os.environ["FERRET_HOME"])
    _user_config(home, {})                                     # a person who has set nothing yet
    crux = test_site("crux")
    assert set(site.missing_settings(crux)) == {"software.image", "cvmfs.exe"}
    script = workflow(tmp_path) / "plain.sh"
    script.write_text("#!/bin/bash\necho hi\n")
    with pytest.raises(ValueError, match=r"needs your project's settings software\.image, cvmfs\.exe") as err:
        adopt.plan(script, [], crux)
    assert "sites: {crux: {...}} in user/config.yaml" in str(err.value) and "exe: ..." in str(err.value)
    jobs, _ = adopt.plan(script, [], crux, presets=["none"], container=adopt.Container("none"))   # on the node
    assert len(jobs) == 1
    assert cli.main(["--site", "crux", "vet", "--no-status", "--offline"]) != 0
    out = capsys.readouterr().out
    assert "MISSING software.image: the ATLAS el9 image" in out and "software.image, cvmfs.exe not set" in out
    # set in user/config.yaml: nothing missing, and el9 is the image
    _user_config(home, {"sites": {"crux": {"software": {"image": "/p/el9.sif"}, "cvmfs": {"exe": "/p/cvmfsexec"}}}})
    crux = test_site("crux")
    assert site.missing_settings(crux) == {}
    assert presets.load(["atlas"], crux)["containers"]["el9"] == "/p/el9.sif"
