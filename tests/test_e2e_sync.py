"""ferret e2e sync: a folder copy between two sites' storage (ferret.e2e_sync, cli/e2e_cmd.py), with
a stand-in GlobusIRI: its config gives each site's e2e endpoint, its Transfer client lists a fake
folder tree, and e2e_plan / e2e_submit record what they were asked; e2e_submit also "copies" the
files into the destination tree, so the check after it has something to compare."""
from types import SimpleNamespace

import pytest
from globusiri.config import PathMap

from ferret import e2e_sync as E
from ferret.cli import e2e_cmd

CRUX_EP = SimpleNamespace(label="Crux", id="crux-ep", path_map=PathMap({"/lus/eagle/projects": "/"}))
NERSC_EP = SimpleNamespace(label="NERSC", id="nersc-ep", path_map=PathMap({}))
ENDPOINTS = {"ALCF_CRUX": CRUX_EP, "NERSC_Perlmutter": NERSC_EP}
SRC = "crux:/lus/eagle/projects/ATLAS_workflow_ALCF/rwang/spot/spot-job-inputs"
DST = "perlmutter:/global/cfs/cdirs/m2616/spot/spot-job-inputs"

# the source tree as Globus sees it (Crux's path_map: /lus/eagle/projects -> /)
TREE = {
    "/ATLAS_workflow_ALCF/rwang/spot/spot-job-inputs": [
        {"name": "EVNT.pool.root", "type": "file", "size": 2_500_000}, {"name": "conditions", "type": "dir"},
        {"name": "link", "type": "link"}],
    "/ATLAS_workflow_ALCF/rwang/spot/spot-job-inputs/conditions": [
        {"name": "a.db", "type": "file", "size": 40_000}, {"name": "deeper", "type": "dir"}],
    "/ATLAS_workflow_ALCF/rwang/spot/spot-job-inputs/conditions/deeper": [{"name": "b.xml", "type": "file", "size": 12}],
}


class FakeTransfer:
    def __init__(self, tree):
        self.tree, self.listed = tree, []

    def call(self, what, fn):
        return fn(self)

    def operation_ls(self, endpoint_id, path):
        self.listed.append((endpoint_id, path))
        if path not in self.tree:
            raise RuntimeError(f"ClientError.NotFound: ls {path}: not found")
        return self.tree[path]


class FakeGlobusIRI:
    def __init__(self, tree=TREE, status="finished", drop="(none)", wrong_size="(none)"):
        self.transfer = FakeTransfer({k: list(v) for k, v in tree.items()})
        self.drop, self.wrong_size = drop, wrong_size
        self.planned, self.submitted, self.status = [], [], status
        self.config = SimpleNamespace(site=lambda name: SimpleNamespace(e2e_endpoint=lambda: ENDPOINTS[name]))

    def _transfer(self):
        return self.transfer

    def e2e_plan(self, site, direction, *, pairs, endpoint):
        self.planned.append((site, direction, endpoint, list(pairs)))

    def e2e_submit(self, site, direction, *, pairs, endpoint, sync_level, wait, echo):
        self.submitted.append({"site": site, "direction": direction, "endpoint": endpoint,
                               "pairs": list(pairs), "sync_level": sync_level, "wait": wait})
        for src, dst in pairs:                  # "copy": the destination tree gets each file
            if src.endswith(self.drop):
                continue
            size = 1 if src.endswith(self.wrong_size) else self._size(src)
            folder, name = dst.rsplit("/", 1)
            self.transfer.tree.setdefault(folder, []).append({"name": name, "type": "file", "size": size})
            parts = folder.split("/")
            for i in range(len(parts) - 1, 0, -1):          # each parent lists its child folder
                parent, child = "/".join(parts[:i]) or "/", parts[i]
                kids = self.transfer.tree.setdefault(parent, [])
                if not any(k["name"] == child for k in kids):
                    kids.append({"name": child, "type": "dir"})
        return {"run_id": "e2e-stagein-1", "status": self.status,
                "steps": {"e2e_stagein": {"status": "done", "task_ids": ["task-1"]}}}

    def e2e_task(self, task_id):
        return {"status": "SUCCEEDED", "files": 3, "files_transferred": 2, "files_skipped": 1}

    def _size(self, src):
        globus = src.replace("/lus/eagle/projects", "", 1)
        folder, name = globus.rsplit("/", 1)
        return next(e["size"] for e in TREE[folder] if e["name"] == name)


LOADER = {"crux": {"globusiri_site": "ALCF_CRUX"}, "perlmutter": {"globusiri_site": "NERSC_Perlmutter"}}.__getitem__


def sides(g):
    return E.resolve(g, SRC, site_loader=LOADER), E.resolve(g, DST, site_loader=LOADER)


# ---------------------------------------------------------------- resolve

def test_resolve_maps_ferret_site_to_endpoint_and_globus_path():
    src, dst = sides(FakeGlobusIRI())
    assert (src.gsite, src.endpoint.label) == ("ALCF_CRUX", "Crux")
    assert src.globus_path == "/ATLAS_workflow_ALCF/rwang/spot/spot-job-inputs"
    assert dst.globus_path == "/global/cfs/cdirs/m2616/spot/spot-job-inputs"


@pytest.mark.parametrize("text", ["crux", "crux:relative/path", ":/x", "crux:/", "crux:/.."])
def test_bad_sides_are_refused(text):
    with pytest.raises(E.SyncError):
        E.split_side(text)


def test_unknown_site_is_refused():
    def loader(name):
        raise KeyError(name)
    with pytest.raises(E.SyncError, match="unknown Ferret site 'nowhere'"):
        E.resolve(FakeGlobusIRI(), "nowhere:/x", site_loader=loader)


def test_site_without_an_endpoint_says_where_to_add_it():
    g = FakeGlobusIRI()
    g.config = SimpleNamespace(site=lambda name: SimpleNamespace(e2e_endpoint=lambda: (_ for _ in ()).throw(
        RuntimeError("no e2e.endpoint"))))
    with pytest.raises(E.SyncError, match=r"sites\.ALCF_CRUX\.e2e\.endpoint"):
        E.resolve(g, SRC, site_loader=LOADER)


# ---------------------------------------------------------------- listing and pairs

def test_list_files_walks_folders_and_skips_links():
    g = FakeGlobusIRI()
    src, _ = sides(g)
    assert E.list_files(g, src) == ["EVNT.pool.root", "conditions/a.db", "conditions/deeper/b.xml"]
    assert all(ep == "crux-ep" for ep, _ in g.transfer.listed)


def test_list_files_refuses_past_the_limit():
    g = FakeGlobusIRI()
    src, _ = sides(g)
    with pytest.raises(E.SyncError, match="more than 2 files"):
        E.list_files(g, src, max_files=2)


def test_pairs_keep_the_folder_layout_in_mount_paths():
    src, dst = sides(FakeGlobusIRI())
    assert E.plan_pairs(src, dst, ["conditions/a.db"]) == [
        ("/lus/eagle/projects/ATLAS_workflow_ALCF/rwang/spot/spot-job-inputs/conditions/a.db",
         "/global/cfs/cdirs/m2616/spot/spot-job-inputs/conditions/a.db")]


# ---------------------------------------------------------------- sync

def test_sync_submits_a_stagein_to_the_destination_from_the_source_endpoint():
    g = FakeGlobusIRI()
    src, dst = sides(g)
    out = E.sync(g, src, dst, sync_level="size", echo=lambda *_: None)
    sub = g.submitted[0]
    assert (sub["site"], sub["direction"], sub["endpoint"], sub["sync_level"]) == (
        "NERSC_Perlmutter", "stagein", "Crux", "size")
    assert len(sub["pairs"]) == 3 and out["run_id"] == "e2e-stagein-1" and out["files"] == 3
    assert out["task_ids"] == ["task-1"] and out["tasks"][0]["copied"] == 2
    assert [c.state for c in out["checks"]] == ["OK", "OK", "OK"]
    assert out["checks"][0].dst_path == "/global/cfs/cdirs/m2616/spot/spot-job-inputs/EVNT.pool.root"


def test_dry_run_plans_but_submits_nothing():
    g = FakeGlobusIRI()
    src, dst = sides(g)
    out = E.sync(g, src, dst, dry_run=True)
    assert out["files"] == 3 and g.planned and not g.submitted


def test_sync_refuses_an_empty_folder_the_same_folder_and_a_bad_level():
    g = FakeGlobusIRI(tree={"/ATLAS_workflow_ALCF/rwang/spot/spot-job-inputs": []})
    src, dst = sides(g)
    with pytest.raises(E.SyncError, match="no files"):
        E.sync(g, src, dst)
    with pytest.raises(E.SyncError, match="same folder"):
        E.sync(g, src, src)
    with pytest.raises(E.SyncError, match="sync level"):
        E.sync(g, src, dst, sync_level="newest")
    assert not g.submitted


# ---------------------------------------------------------------- the command

def _args(**kw):
    base = {"src": SRC, "dst": DST, "sync_level": "size", "max_files": None, "no_wait": False, "dry_run": False}
    return SimpleNamespace(**{**base, **kw})


@pytest.fixture
def cli(monkeypatch):
    g = FakeGlobusIRI()
    import ferret.backends.globus_common as GC
    monkeypatch.setattr(GC, "client", lambda: g)
    monkeypatch.setattr(GC, "ensure_tokens", lambda *a, **k: [])
    monkeypatch.setattr(GC, "token_summary", lambda *a, **k: [{"kind": "e2e", "text": "valid for 40.0 h"}])
    real = E.resolve
    monkeypatch.setattr(E, "resolve", lambda g_, text, **_: real(g_, text, site_loader=LOADER))
    return g


def test_command_dry_run_lists_and_shows_the_first_pairs(cli, capsys):
    assert e2e_cmd.cmd_sync(_args(dry_run=True)) == 0
    out = capsys.readouterr().out
    assert "DRY RUN: ferret e2e sync" in out and "would copy" in out and "3 file(s)" in out
    assert "conditions/deeper/b.xml" in out and "nothing is deleted at the destination" in out
    assert not cli.submitted


def test_command_submits_and_reports_the_run_and_each_file(cli, capsys):
    assert e2e_cmd.cmd_sync(_args()) == 0
    out = capsys.readouterr().out
    assert "3 file(s), 2.5 MB; run e2e-stagein-1: finished" in out
    assert "Globus task task-1: SUCCEEDED; 3 file(s): 2 copied, 1 skipped" in out
    assert "check: 3 of 3 file(s) at the destination with the source's size" in out
    assert "OK           /global/cfs/cdirs/m2616/spot/spot-job-inputs/conditions/deeper/b.xml  12 B" in out


def test_compare_finds_missing_and_wrong_size(cli):
    g = FakeGlobusIRI(drop="a.db", wrong_size="b.xml")
    src, dst = sides(g)
    out = E.sync(g, src, dst, echo=lambda *_: None)
    assert {c.rel: c.state for c in out["checks"]} == {
        "EVNT.pool.root": "OK", "conditions/a.db": "MISSING", "conditions/deeper/b.xml": "SIZE DIFFERS"}


def test_command_exits_1_when_a_file_did_not_arrive(cli, monkeypatch, capsys):
    import ferret.backends.globus_common as GC
    g = FakeGlobusIRI(drop="a.db")
    monkeypatch.setattr(GC, "client", lambda: g)
    assert e2e_cmd.cmd_sync(_args()) == 1
    out = capsys.readouterr().out
    assert "MISSING      /global/cfs/cdirs/m2616/spot/spot-job-inputs/conditions/a.db" in out
    assert "1 file(s) not copied correctly" in out


def test_check_before_any_copy_lists_everything_missing(cli, capsys):
    assert e2e_cmd.cmd_check(SimpleNamespace(src=SRC, dst=DST, max_files=None)) == 1
    out = capsys.readouterr().out
    assert "check: 0 of 3 file(s)" in out and out.count("MISSING") == 3


def test_check_after_a_copy_is_ok(cli, capsys):
    E.sync(cli, *sides(cli), echo=lambda *_: None)
    assert e2e_cmd.cmd_check(SimpleNamespace(src=SRC, dst=DST, max_files=None)) == 0
    assert "check: 3 of 3" in capsys.readouterr().out


def test_command_failed_transfer_exits_1(cli):
    cli.status = "failed"
    assert e2e_cmd.cmd_sync(_args()) == 1


def test_command_bad_side_exits_2(cli, capsys):
    assert e2e_cmd.cmd_sync(_args(src="crux:relative")) == 2
    assert "SITE:/absolute/folder" in capsys.readouterr().out


# ---------------------------------------------------------------- the backend boundary

def test_transfer_client_is_reached_through_globus_common():
    from ferret.backends.globus_common import transfer_client
    g = FakeGlobusIRI()
    assert transfer_client(g) is g.transfer


def test_transfer_client_missing_says_to_update_globusiri():
    from ferret.backends.base import BackendError
    from ferret.backends.globus_common import transfer_client
    with pytest.raises(BackendError, match="update globusiri"):
        transfer_client(object())


def test_e2e_sync_does_not_import_the_iri_job_backend():
    """A Globus Compute layer reuses e2e_sync: it must not pull in backends/globusiri.py."""
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(E))
    names = {(n.module or "") for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert not any(m.endswith("globusiri") and "globus_common" not in m for m in names), names
