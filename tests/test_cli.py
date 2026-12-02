"""The command line: the command set and aliases, project commands, Ferret's options after
SCRIPT, `--`."""
import pytest

SCRIPT = '''#!/bin/bash
cd "$FERRET_RUN_DIR"     # all tasks write to one out/ (each runs in its own task_<N>/ otherwise)
mkdir -p out && echo "task $FERRET_TASK on $(hostname -s)" > "out/$FERRET_TASK.txt"
echo "hello from $FERRET_TASK"
[ "$FERRET_TASK" = "${FAIL_TASK:-none}" ] && exit 7
exit 0
'''


@pytest.mark.parametrize("argv,fn", [
    (["site", "discover"], "cmd_site_discover"), (["sniff"], "cmd_site_discover"),
    (["site", "show"], "cmd_site_show"), (["den"], "cmd_site_show"), (["site", "status"], "cmd_site_status"),
    (["site", "paths"], "cmd_site_paths"), (["adopt", "show", "x.sh"], "cmd_adopt_show"),
    (["ferry", "submit", "--record", "x.sh"], "cmd_adopt_submit"), (["adopt", "batch"], "cmd_adopt_batch"),
    (["submit", "b"], "cmd_submit"), (["status", "r"], "cmd_status"), (["runs"], "cmd_runs"),
    (["record", "r"], "cmd_record"), (["auth", "refresh"], "cmd_auth_refresh"), (["auth", "cron", "show"], "cmd_auth_cron"),
    (["vet"], "cmd_vet"), (["doctor"], "cmd_vet"), (["cvmfs", "alien", "setup"], "cmd_alien"),
    (["cvmfs", "alien", "check"], "cmd_alien"), (["cvmfs", "alien", "clean", "--apply"], "cmd_alien"),
    (["cvmfs", "alien", "report", "r"], "cmd_alien_report")])
def test_cli_commands_and_aliases(argv, fn):
    import ferret.cli as C
    assert C.build_parser().parse_args(argv).fn.__name__ == fn


@pytest.mark.parametrize("gone", ["plan", "render", "ingest", "scan", "romp", "dig", "dook", "squeeze", "stash", "metrics", "llm"])
def test_project_commands_are_not_ferrets(gone):
    import ferret.cli as C
    with pytest.raises(SystemExit):
        C.build_parser().parse_args([gone, "x"])


def test_ferret_options_after_the_script(tmp_path, capsys):
    """Perlmutter 2026-12-01: Ferret's options typed after SCRIPT went to the script; they are refused
        (exit 2), and after `SCRIPT --` the script gets them."""
    base = tmp_path
    # ---- ferret options after the script are refused
    # Perlmutter 2026-12-01: `adopt submit SCRIPT --set resources.n_node=2 ... --record --setup
    # "asetup ..."` passed all of them to the script; the job ran on one node with no asetup.
    tmp_path = base / "1"
    tmp_path.mkdir()
    from ferret import cli
    script = tmp_path / "t.sh"
    script.write_text("#!/bin/bash\necho hi\n")
    rc = cli.main(["--site", "perlmutter", "adopt", "show", str(script), "--set", "resources.n_node=2",
                   "--setup", "asetup Athena,main,latest", "--output=level=full", "input.root"])
    assert rc == 2
    err = capsys.readouterr().err
    assert "--set --setup --output=level=full come after the script" in err and "SCRIPT -- ARGS" in err
    # ---- after a double dash the script gets them
    from ferret.cli.adopt_cmd import misplaced_options
    from ferret.cli.parser import build_parser
    argv = ["adopt", "show", "t.sh", "--", "--set", "x"]
    args = build_parser().parse_args(argv)
    args.argv = argv
    assert args.script_args == ["--set", "x"] and misplaced_options(args) == []
    assert cli  # imported for the parser's registrations


