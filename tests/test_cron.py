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
    assert "ferret block present" in out and "refresh_iri" in out and "rc=0" in out
    assert "last validate: 3 checks, 0 FAIL, 0 WARN" in out
    assert rc == 1                                           # https/e2e have not run yet
    # a second validate run with a rejected token: status shows only that run's checks
    monkeypatch.setenv("FAKE_VALIDATE_IRI", "FAIL")
    assert C.main(["auth", "cron", "run", "validate", *common]) == 7
    assert "globusiri validate failed (rc=7)" in (tmp_path / "alerts.txt").read_text()
    capsys.readouterr()
    C.main(["auth", "cron", "status", *common])
    out = capsys.readouterr().out
    assert "last validate: 3 checks, 1 FAIL, 0 WARN" in out and "FAIL ALCF_CRUX iri api: ls Home" in out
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
