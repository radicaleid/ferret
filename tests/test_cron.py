"""Token upkeep with cron: profiles, the crontab block, install/run/status/remove, acron."""
import os
import shutil

import pytest
from helpers import FAKE_CRON


def _cron_env(tmp_path, monkeypatch):
    """A fake host: crontab kept in a file, a venv whose bin/ has a fake globusiri."""
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    shutil.copy(FAKE_CRON / "globusiri", venv / "bin" / "globusiri")
    monkeypatch.setenv("PATH", f"{FAKE_CRON}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CRONTAB", str(tmp_path / "crontab.txt"))
    monkeypatch.setenv("FAKE_GLOBUSIRI_CALLS", str(tmp_path / "calls.txt"))
    monkeypatch.setenv("GLOBUSIRI_WORK_DIR", str(tmp_path / "work"))
    return venv


def test_cron_lines(tmp_path, monkeypatch):
    """Cron profiles and their schedule; the block keeps other entries; acron writes lines, not a crontab."""
    base = tmp_path
    # ---- cron profiles and schedule
    from ferret import token_cron as T
    assert T.pick_profile(hostname="ilogin2.lcrc.anl.gov") == "improv"
    assert T.pick_profile(hostname="lxplus931.cern.ch") == "lxplus"
    assert T.pick_profile(hostname="mylaptop") == "default"
    imp = T.build("improv", work_dir="/w", venv="/v", dir="/c", hostname="ilogin2")
    assert [l.split()[0] for l in T.schedule_lines(imp)] == ["15", "20", "25", "45"]
    assert T.schedule_lines(imp)[0].split()[1] == "*/2"
    assert not imp.upload_to_panda and "refresh iri" in T.schedule_lines(imp)[0]
    lx = T.build("lxplus", venv="/v", dir="/c", hostname="lxplus931", kinds=["iri", "https"])
    lines = T.schedule_lines(lx)
    assert len(lines) == 3 and lines[0].split()[5] == "lxplus.cern.ch"
    assert not lx.upload_to_panda and 'UPLOAD_TO_PANDA="false"' in T.render_env(lx)   # no writer is shipped
    lx = T.build("lxplus", venv="/v", dir="/c", hostname="lxplus931", kinds=["iri", "https"],
                 upload_to_panda=True, validate_args=["--panda"])                   # the one writer
    env = T.render_env(lx)
    assert 'UPLOAD_TO_PANDA="true"' in env and 'VALIDATE_EXTRA_ARGS=("--panda")' in env
    assert 'GLOBUSIRI_WORK_DIR="$HOME/private/globusiri_work"' in env
    with pytest.raises(T.CronError):
        T.build("improv", work_dir="/w", venv="/v", kinds=["iri", "bogus"])
    # ---- cron block keeps other entries
    s = T.build("improv", work_dir="/w", venv="/v", dir="/c", hostname="ilogin2")
    mine = "MAILTO=me@x\n0 3 * * * /home/me/backup.sh\n"
    once = T.merge_block(mine, T.block(s))
    twice = T.merge_block(once, T.block(s))
    assert twice.count(T.BEGIN) == 1 and "backup.sh" in twice and twice.startswith("MAILTO=me@x")
    assert T.remove_block(twice) == mine
    assert "MAILTO" not in T.block(s)                       # never changes the user's other lines
    # ---- cron acron writes lines not crontab
    tmp_path = base / "3"
    tmp_path.mkdir()
    import ferret.cli as C
    venv = _cron_env(tmp_path, monkeypatch)
    cdir = tmp_path / "c"
    assert C.main(["auth", "cron", "install", "--profile", "lxplus", "--dir", str(cdir), "--venv", str(venv),
                   "--work-dir", str(tmp_path / "w")]) == 0
    lines = (cdir / "acrontab.txt").read_text().splitlines()[1:]
    assert len(lines) == 4 and all("lxplus.cern.ch" in l for l in lines)
    assert not (tmp_path / "crontab.txt").exists()           # acron hosts: crontab untouched


def test_cron_install_run_status_remove(tmp_path, monkeypatch, capsys):
    import ferret.cli as C
    venv = _cron_env(tmp_path, monkeypatch)
    (tmp_path / "crontab.txt").write_text("0 3 * * * /home/me/backup.sh\n")
    cdir = tmp_path / "globusiri_cron"
    common = ["--profile", "improv", "--dir", str(cdir), "--venv", str(venv), "--alert-cmd", "cat >> " + str(tmp_path / "alerts.txt")]
    assert C.main(["auth", "cron", "install", *common]) == 0
    assert (cdir / "globusiri_cron.sh").stat().st_mode & 0o111
    assert oct((cdir / "cron.env").stat().st_mode & 0o777) == "0o600"
    tab = (tmp_path / "crontab.txt").read_text()
    assert "backup.sh" in tab and tab.count("globusiri_cron.sh") == 4
    # run two tasks the way cron would
    assert C.main(["auth", "cron", "run", "refresh_iri", *common]) == 0
    assert C.main(["auth", "cron", "run", "validate", *common]) == 0
    calls = (tmp_path / "calls.txt").read_text()
    assert "iri refresh --all --min-lifetime 6h" in calls and "validate --json" in calls
    assert len((tmp_path / "work" / "logs" / "validate.jsonl").read_text().splitlines()) == 3   # one line per check
    capsys.readouterr()
    rc = C.main(["auth", "cron", "status", *common])
    out = capsys.readouterr().out
    assert "OK     2. Schedule (crontab on" in out and "the Ferret block is in `crontab -l`" in out
    assert "refresh_iri    last run" in out and ": OK" in out
    assert "refresh_https  has not run this month" in out
    assert "3 checks: 0 failed, 0 warnings" in out
    assert rc == 1                                           # https/e2e have not run yet
    # a second validate run with a rejected token: status shows only that run's checks
    monkeypatch.setenv("FAKE_VALIDATE_IRI", "FAIL")
    assert C.main(["auth", "cron", "run", "validate", *common]) == 7
    assert "globusiri validate failed (rc=7)" in (tmp_path / "alerts.txt").read_text()
    capsys.readouterr()
    C.main(["auth", "cron", "status", *common])
    out = capsys.readouterr().out
    assert "3 checks: 1 failed, 0 warnings" in out and "FAIL ALCF_CRUX iri api: ls Home" in out
    assert "TO DO  5. Last token check" in out
    monkeypatch.delenv("FAKE_VALIDATE_IRI")
    # a failing refresh is alerted through ALERT_CMD
    monkeypatch.setenv("FAKE_REFRESH_RC", "5")
    assert C.main(["auth", "cron", "run", "refresh_https", *common]) == 5
    assert "https refresh failed (rc=5)" in (tmp_path / "alerts.txt").read_text()
    # reinstall keeps cron.env unless --force; remove keeps other entries
    (cdir / "cron.env").write_text((cdir / "cron.env").read_text() + "# my edit\n")
    assert C.main(["auth", "cron", "install", *common]) == 0
    assert "# my edit" in (cdir / "cron.env").read_text()
    assert C.main(["auth", "cron", "remove"]) == 0
    assert (tmp_path / "crontab.txt").read_text() == "0 3 * * * /home/me/backup.sh\n"




def test_acron_install_dry_run_never_reads_the_crontab(tmp_path, monkeypatch, capsys):
    """lxplus refuses `crontab -l`; install on an acron host never reads it, so its dry run must not."""
    import ferret.cli as C
    venv = _cron_env(tmp_path, monkeypatch)
    deny = tmp_path / "deny"
    deny.mkdir()
    (deny / "crontab").write_text("#!/bin/sh\necho 'You are not allowed to use this program (crontab)' >&2\nexit 1\n")
    (deny / "crontab").chmod(0o755)
    monkeypatch.setenv("PATH", f"{deny}:{os.environ['PATH']}")
    cdir = tmp_path / "c"
    assert C.main(["auth", "cron", "install", "--dry-run", "--profile", "lxplus", "--dir", str(cdir),
                   "--venv", str(venv), "--work-dir", str(tmp_path / "w")]) == 0
    out = capsys.readouterr().out
    assert "acrontab.txt" in out and "NOT READY" not in out and not cdir.exists()


# ---------------------------------------------------------------- status for someone new to cron
def _lines(s):
    from ferret import token_cron as T
    return T.schedule_lines(s)


def _lxplus(tmp_path, monkeypatch, acrontab=None, fail=False):
    """lxplus-like setup: acron profile, a stand-in acrontab, tokens folder = the shell's.
    acrontab(setup) gives the acrontab's text (T.schedule_lines(setup) for a complete one)."""
    from ferret import token_cron as T
    venv = _cron_env(tmp_path, monkeypatch)
    work = tmp_path / "work"
    monkeypatch.setenv("FAKE_ACRONTAB", str(tmp_path / "acrontab.txt"))
    if fail:
        monkeypatch.setenv("FAKE_ACRONTAB_FAIL", "1")
    s = T.build("lxplus", dir=str(tmp_path / "c"), venv=str(venv), work_dir=str(work), hostname="lxplus983")
    T.install(s, log=lambda *_: None)
    if acrontab is not None:
        (tmp_path / "acrontab.txt").write_text(acrontab(s))
    return T, s, work


def test_status_acron_lines_missing_says_how_to_add_them(tmp_path, monkeypatch):
    T, s, _ = _lxplus(tmp_path, monkeypatch, acrontab=lambda s: "0 * * * * lxplus.cern.ch /eos/x/make_manifest.sh\n")
    out = "\n".join(T.status(s)[0])
    assert "TO DO  2. Schedule (CERN acron, every 2 h)" in out
    assert "`acrontab -l` has 0 of the 4 lines" in out and "acrontab -e" in out
    assert all(line in out for line in T.schedule_lines(s))           # the lines to paste, verbatim
    assert "Never run `acrontab < file`" in out


def test_status_acron_complete_is_ok(tmp_path, monkeypatch):
    T, s, _ = _lxplus(tmp_path, monkeypatch,
                      acrontab=lambda s: "0 * * * * lxplus.cern.ch /eos/x/m.sh\n" + "\n".join(_lines(s)) + "\n")
    out = "\n".join(T.status(s)[0])
    assert "OK     2. Schedule (CERN acron" in out and "has all 4 lines" in out


def test_status_acron_unreadable_asks_for_kerberos(tmp_path, monkeypatch):
    T, s, _ = _lxplus(tmp_path, monkeypatch, fail=True)
    out = "\n".join(T.status(s)[0])
    assert "could not read your acrontab" in out and "kinit" in out


def test_status_token_folder_differs_from_the_shells(tmp_path, monkeypatch):
    T, s, work = _lxplus(tmp_path, monkeypatch, acrontab=lambda s: "")
    monkeypatch.setenv("GLOBUSIRI_WORK_DIR", str(tmp_path / "other"))
    out = "\n".join(T.status(s)[0])
    assert f"the cron uses: {work}" in out and f"your shell uses: {tmp_path / 'other'}" in out
    assert f"ferret auth cron install --work-dir {tmp_path / 'other'} --force" in out
    assert "pick ONE folder for both" in out and "nothing to refresh until you log in" not in out


def test_status_reads_the_installed_work_dir_not_the_profiles(tmp_path, monkeypatch):
    T, s, work = _lxplus(tmp_path, monkeypatch, acrontab=lambda s: "")
    fresh = T.build("lxplus", dir=str(tmp_path / "c"), venv=s.venv, hostname="lxplus983")   # profile: ~/private/...
    assert T.installed_work_dir(fresh) == str(work)
    assert f"the cron uses: {work}" in "\n".join(T.status(fresh)[0])


def test_status_no_tokens_says_to_log_in(tmp_path, monkeypatch):
    T, s, _ = _lxplus(tmp_path, monkeypatch, acrontab=lambda s: "")
    out = "\n".join(T.status(s)[0])
    assert "no refresh tokens there yet" in out and "globusiri iri login ALCF_CRUX --prompt-login" in out
    assert "pick ONE folder" not in out


def test_status_tokens_found_and_rejected_token_explained(tmp_path, monkeypatch):
    import json
    T, s, work = _lxplus(tmp_path, monkeypatch, acrontab=lambda s: "\n".join(_lines(s)))
    (work / "tokens" / "iri").mkdir(parents=True)
    (work / "tokens" / "iri" / "alcf.refresh.json").write_text("{}")
    (work / "logs").mkdir(parents=True, exist_ok=True)
    (work / "logs" / "validate.jsonl").write_text(json.dumps(
        {"site": "ALCF_CRUX", "kind": "iri", "check": "api", "status": "FAIL",
         "detail": "POST /api/v2/filesystem/ls/x -> 401 (token rejected); run: globusiri iri login ALCF_CRUX --force"}) + "\n")
    out = "\n".join(T.status(s)[0])
    assert "refresh tokens there: iri/alcf" in out
    assert "ALCF_CRUX refused the iri token" in out
    assert "globusiri iri login ALCF_CRUX --force --prompt-login" in out and "private browser window" in out


def test_status_failed_run_shows_when_and_the_log(tmp_path, monkeypatch):
    from datetime import datetime
    T, s, work = _lxplus(tmp_path, monkeypatch, acrontab=lambda s: "")
    month = datetime.now().strftime("%Y-%m")   # noqa: DTZ005  (the runner names logs by local month)
    (work / "logs" / "cron").mkdir(parents=True)
    (work / "logs" / "cron" / f"validate.{month}.log").write_text(
        "[2026-12-28T14:54:10+0100] [lxplus983] end: validate rc=2\n")
    out = "\n".join(T.status(s)[0])
    assert "validate       last run 2026-12-28T14:54:10+0100: FAILED (rc=2)" in out
    assert "has not run this month (it starts once the schedule is set up)" in out
