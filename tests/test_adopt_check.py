"""`ferret adopt check`: the options of `adopt submit`, parsed and resolved, printed as JSON; nothing
written, no bundle, no GlobusIRI."""
import json
import os

import pytest

PLAIN = "#!/bin/bash\necho hello\n"
CAPTURING = "#!/bin/bash\nsbatch -N 1 -t 10 job.sh\n"


def run_check(capsys, *argv) -> tuple[int, dict]:
    import ferret.cli as C
    rc = C.main(["--site", "crux", "adopt", "check", *argv])
    return rc, json.loads(capsys.readouterr().out)


def files_under(root) -> list[str]:
    """Files under root, except the test's own Ferret home (every command makes its copies there once)."""
    return sorted(p for p in (os.path.relpath(os.path.join(d, f), root) for d, _, fs in os.walk(root) for f in fs)
                  if not p.startswith("_isolated/ferret_home/"))


def test_check_is_registered_with_submits_options():
    import ferret.cli as C
    p = C.build_parser()
    args = p.parse_args(["adopt", "check", "--yes", "--no-retry", "--dry-run", "--record", "-o", "x", "s.sh"])
    assert args.fn.__name__ == "cmd_adopt_check" and args.yes and args.max_attempts == 1
    assert p.parse_args(["ferry", "check"]).script is None          # SCRIPT is optional for check only
    with pytest.raises(SystemExit):
        p.parse_args(["adopt", "submit"])


def test_options_only_resolve_without_a_script(tmp_path, capsys):
    bundles = os.environ["FERRET_BUNDLE_DIR"]
    rc, r = run_check(capsys, "--site-set", "cvmfs.cache.mode=task", "--set", "resources.n_task_per_node=16",
                      "--set", "resources.queue=debug", "--output", "level=full", "--stop-before", "10m",
                      "--stop-signal", "SIGINT", "--setup", "setupATLAS; asetup Athena,main,latest")
    assert rc == 0 and r["ok"] and r["errors"] == [] and r["report_format"] == 1
    assert r["site"]["profile"] == "crux" and r["site"]["site_sets"] == ["cvmfs.cache.mode=task"]
    assert r["cvmfs"]["settings"]["cache"]["mode"] == "task"
    assert {"given": "resources.queue=debug", "key": "resources.queue", "value": "debug"} in r["sets"]
    assert r["outputs"]["items"]["level"] == "full"
    assert r["walltime_stop"]["before"] == "10m" and r["walltime_stop"]["signal"] == "INT"
    assert r["setup"]["lines"] == ["setupATLAS", "asetup Athena,main,latest"]
    assert r["jobs"] == [] and any("no SCRIPT" in n for n in r["notes"])
    assert not os.path.exists(bundles)                               # no bundle written


def test_with_a_plain_script_the_jobs_resolve_as_submit_builds_them(tmp_path, capsys, monkeypatch):
    import ferret.submit as S
    monkeypatch.setattr(S, "submit", lambda *a, **k: pytest.fail("check must not submit"))
    script = tmp_path / "task.sh"
    script.write_text(PLAIN)
    before = files_under(tmp_path)
    rc, r = run_check(capsys, "--set", "resources.n_node=2", "--set", "resources.n_task_per_node=16",
                      "--set", "resources.n_cpu_per_task=8", "--set", "resources.walltime=60m", str(script))
    assert rc == 0, r["errors"]
    assert r["script"]["mode"] == "payload" and len(r["jobs"]) == 1
    job = r["jobs"][0]
    assert job["resources"]["n_node"] == 2 and job["stop"]["before_s"] > 0
    assert files_under(tmp_path) == before                           # nothing written next to the script


def test_parse_errors_come_back_as_json(capsys):
    import ferret.cli as C
    rc = C.main(["adopt", "check", "--stop-before"])                 # the option's value is missing
    r = json.loads(capsys.readouterr().out)
    assert rc == 2 and not r["ok"] and "--stop-before" in r["errors"][0]
    rc = C.main(["adopt", "check", "--no-such-option", "x.sh"])
    r = json.loads(capsys.readouterr().out)
    assert rc == 2 and "unrecognized arguments" in r["errors"][0]


def test_other_commands_keep_argparses_errors(capsys):
    import ferret.cli as C
    with pytest.raises(SystemExit) as exc:
        C.main(["adopt", "submit", "--stop-before"])
    assert exc.value.code == 2 and capsys.readouterr().out == ""


@pytest.mark.parametrize("argv,needle", [
    (["--set", "resources.queue"], "--set needs key=value"),
    (["--site-set", "cvmfs.cache.no_such_key=1"], "no such setting"),
    (["--stop-before", "soon"], "walltime_stop.before"),
    (["--stop-signal", "NOPE"], "unknown signal"),
    (["--setup-script", "/no/such/setup.sh"], "no such file"),
    (["--output", "no.such.item=on"], "no.such.item"),
])
def test_bad_values_are_errors_with_the_rest_still_resolved(capsys, argv, needle):
    rc, r = run_check(capsys, *argv)
    assert rc == 2 and not r["ok"]
    assert any(needle in e for e in r["errors"]), r["errors"]


def test_a_capturing_script_is_not_run(tmp_path, capsys):
    script = tmp_path / "submit_all.sh"
    script.write_text(CAPTURING)
    rc, r = run_check(capsys, str(script))
    assert rc == 0 and r["script"]["mode"] == "capture" and r["jobs"] == []
    assert any("does not run it" in n for n in r["notes"])


def test_warnings_that_would_stop_submit(tmp_path, capsys):
    script = tmp_path / "task.sh"
    script.write_text(PLAIN)
    rc, r = run_check(capsys, "--set", "resources.queue=no_such_queue", str(script))
    assert rc == 5 and r["ok"] and r["submit_would_stop"]
    assert any("no_such_queue" in w for w in r["warnings"])
    rc, r = run_check(capsys, "--yes", "--set", "resources.queue=no_such_queue", str(script))
    assert rc == 0 and not r["submit_would_stop"]


def test_options_after_the_script_are_reported(tmp_path, capsys):
    script = tmp_path / "task.sh"
    script.write_text(PLAIN)
    rc, r = run_check(capsys, str(script), "--set", "resources.n_node=2")
    assert rc == 2 and any("after the script" in e for e in r["errors"])
