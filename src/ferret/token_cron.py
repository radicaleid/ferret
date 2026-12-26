"""Scheduled GlobusIRI token upkeep: `ferret auth cron show|install|status|run|remove`.

Ferret ships one generic runner, cron/globusiri_cron.sh. It refreshes the iri, https and e2e
tokens and runs a live validation, with locking, monthly logs and alerts. Everything that differs
between hosts lives in a small bash env file next to it. This module writes that env file from
a host profile (configs/cron/hosts.yaml: improv, lxplus, default) plus options, and installs the schedule:

    crontab  the schedule goes into the user's crontab between two marker lines; the rest of
             the crontab is never touched. Crontabs are per node: the block records the node.
    acron    (CERN) the lines are written to <dir>/acrontab.txt; paste them with `acrontab -e`
             (`acrontab <file` would replace the whole acrontab).

Files in the cron directory (default ~/globusiri_cron):
    globusiri_cron.sh   the runner (refreshed from Ferret on every install)
    cron.env            the host profile (chmod 600; kept unless --force)
    acrontab.txt        acron hosts only
Logs (written by the runner): <WORK_DIR>/logs/cron/<task>.<YYYY-MM>.log, <WORK_DIR>/logs/validate.jsonl

Single-host mode only (GlobusIRI docs/cli.md, "Cron"). Split mode, where a runtime host pulls the
access tokens from PanDA (`globusiri <kind> download_from_panda`, hourly) and one token host uploads
them, is not set up here yet: see docs/reference.md.
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime
from importlib import resources
from pathlib import Path

from .timeutil import utc_stamp

BEGIN = "# >>> ferret: GlobusIRI token upkeep >>>"
END = "# <<< ferret: GlobusIRI token upkeep <<<"
TASKS = ("refresh_iri", "refresh_https", "refresh_e2e", "validate")   # in schedule order
RUNNER = "globusiri_cron.sh"


class CronError(RuntimeError):
    pass


# ---------------------------------------------------------------- profiles and settings
def _pkg(name: str):
    return resources.files("ferret").joinpath("cron", name)


def profiles() -> dict:
    """configs/cron/hosts.yaml through the config layers (`cron: hosts:` in user/config.yaml)."""
    from . import configs
    data = configs.load("cron", "hosts")
    data.pop("_layers", None)
    return data


def pick_profile(name: str | None = None, hostname: str | None = None) -> str:
    """The named profile, else the first whose host_patterns occur in the hostname, else default."""
    all_ = profiles()
    if name:
        if name not in all_:
            raise CronError(f"no cron profile '{name}' (have: {', '.join(all_)})")
        return name
    host = (hostname or socket.gethostname()).lower()
    return next((n for n, p in all_.items() if any(pat in host for pat in p.get("host_patterns") or [])), "default")


def default_venv() -> str:
    """The environment that has `globusiri`: the one running Ferret when it does (uv run), else the
    environment of `globusiri` on PATH."""
    if (Path(sys.prefix) / "bin" / "globusiri").exists():
        return sys.prefix
    exe = shutil.which("globusiri")
    return str(Path(exe).resolve().parent.parent) if exe else ""


@dataclass
class CronSetup:
    profile: str
    host: str
    dir: Path
    scheduler: str                       # crontab | acron
    work_dir: str
    venv: str
    min_lifetime: str
    upload_to_panda: bool
    tasks: list[str]                     # subset of TASKS
    minutes: dict
    every_hours: int
    validate_args: list = field(default_factory=list)
    alert_cmd: str = ""
    setup_script: str = ""
    config: str = ""
    acron_host: str = ""
    log_retention_days: int = 90
    notes: list = field(default_factory=list)

    @property
    def runner(self) -> Path:
        return self.dir / RUNNER

    @property
    def env_file(self) -> Path:
        return self.dir / "cron.env"


def build(profile: str | None = None, *, dir: str | None = None, work_dir: str | None = None,
          venv: str | None = None, min_lifetime: str | None = None, upload_to_panda: bool | None = None,
          kinds: list[str] | None = None, no_validate: bool = False, alert_email: str | None = None,
          alert_cmd: str | None = None, setup_script: str | None = None, config: str | None = None,
          validate_args: list[str] | None = None, hostname: str | None = None) -> CronSetup:
    """Settings for this host: profile values, overridden by the given options."""
    host = hostname or socket.gethostname()
    name = pick_profile(profile, host)
    p = {**profiles()["default"], **profiles()[name]}
    wd = work_dir or p.get("work_dir") or os.environ.get("GLOBUSIRI_WORK_DIR", "")
    if not wd:
        raise CronError("no GlobusIRI work dir: give --work-dir or set GLOBUSIRI_WORK_DIR (source setup.sh)")
    env_dir = venv or default_venv()
    if not env_dir:
        raise CronError("cannot find the environment with `globusiri`: give --venv")
    kinds = kinds or ["iri", "https", "e2e"]
    tasks = [f"refresh_{k}" for k in kinds if f"refresh_{k}" in TASKS] + ([] if no_validate else ["validate"])
    bad = [k for k in kinds if f"refresh_{k}" not in TASKS]
    if bad:
        raise CronError(f"unknown token kinds {bad} (use iri, https, e2e)")
    if alert_email and not alert_cmd:
        alert_cmd = f'mail -s "[GlobusIRI][{name}] alert" {alert_email}'
    return CronSetup(
        profile=name, host=host, dir=Path(dir or Path.home() / "globusiri_cron").expanduser(),
        scheduler=p["scheduler"], work_dir=wd, venv=env_dir,
        min_lifetime=min_lifetime or p["min_lifetime"],
        upload_to_panda=p["upload_to_panda"] if upload_to_panda is None else upload_to_panda,
        tasks=tasks, minutes=p["minutes"], every_hours=int(p["every_hours"]),
        validate_args=list(p.get("validate_args") or []) if validate_args is None else validate_args,
        alert_cmd=alert_cmd or "", setup_script=setup_script or "", config=config or "",
        acron_host=p.get("acron_host", ""), log_retention_days=int(p.get("log_retention_days", 90)),
        notes=list(p.get("notes") or []))


# ---------------------------------------------------------------- what gets written
def render_env(s: CronSetup) -> str:
    from jinja2 import Template
    tpl = Template(_pkg("cron.env.j2").read_text(), keep_trailing_newline=True)
    return tpl.render(profile=s.profile, host=s.host, written=utc_stamp(seconds=False),
                      work_dir=s.work_dir, venv=s.venv, min_lifetime=s.min_lifetime,
                      upload_to_panda=s.upload_to_panda, config=s.config, validate_args=s.validate_args,
                      setup_script=s.setup_script, alert_cmd=s.alert_cmd.replace("'", "'\\''"),
                      log_retention_days=s.log_retention_days)


def _command(s: CronSetup, task: str) -> str:
    kind = task.split("_", 1)[1] if task.startswith("refresh_") else None
    # the runner reads cron.env next to itself, so the line needs no environment settings
    return f"{s.runner} " + (f"refresh {kind}" if kind else "validate")


def schedule_lines(s: CronSetup) -> list[str]:
    """One line per task: `m */N * * * [acron host] command`."""
    hours = f"*/{s.every_hours}" if s.every_hours > 1 else "*"
    host = f"{s.acron_host:<16} " if s.scheduler == "acron" else ""
    return [f"{int(s.minutes[t]):<5} {hours:<4} *   *   *     {host}{_command(s, t)}" for t in s.tasks]


def block(s: CronSetup) -> str:
    """The crontab block between the markers (no MAILTO/SHELL lines: those would change the
    user's other crontab entries too; alerts go through ALERT_CMD in cron.env)."""
    when = utc_stamp(seconds=False)
    return "\n".join([BEGIN,
                      f"# profile {s.profile}, installed on node {s.host} ({when}); crontabs are per node.",
                      f"# env: {s.env_file}; logs: {s.work_dir}/logs/cron/; remove: ferret auth cron remove",
                      *schedule_lines(s), END])


def merge_block(crontab: str, new_block: str) -> str:
    """crontab with our block replaced (or appended); other lines kept as they are."""
    kept = remove_block(crontab).rstrip("\n")
    return (kept + "\n\n" if kept else "") + new_block + "\n"


def remove_block(crontab: str) -> str:
    out, inside = [], False
    for line in crontab.splitlines():
        if line.strip() == BEGIN:
            inside = True
        elif line.strip() == END:
            inside = False
        elif not inside:
            out.append(line)
    text = "\n".join(out).rstrip("\n")
    return text + "\n" if text else ""


def installed_block(crontab: str) -> str | None:
    if BEGIN not in crontab:
        return None
    return crontab[crontab.index(BEGIN): crontab.index(END) + len(END)] if END in crontab else None


# ---------------------------------------------------------------- the user's crontab
def read_crontab() -> str:
    if not shutil.which("crontab"):
        raise CronError("crontab command not found on this host")
    r = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if r.returncode != 0:
        if "no crontab" in (r.stderr + r.stdout).lower():
            return ""
        raise CronError(f"crontab -l failed: {r.stderr.strip()}")
    return r.stdout


def write_crontab(text: str) -> None:
    r = subprocess.run(["crontab", "-"], input=text, capture_output=True, text=True)
    if r.returncode != 0:
        raise CronError(f"crontab - failed: {r.stderr.strip()}")


# ---------------------------------------------------------------- actions
def install(s: CronSetup, force: bool = False, schedule: bool = True, log=print) -> None:
    """Write the runner and cron.env, then the schedule (crontab block, or acrontab.txt)."""
    s.dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(str(_pkg(RUNNER)), s.runner)
    s.runner.chmod(0o755)
    log(f"runner : {s.runner}")
    if s.env_file.exists() and not force:
        log(f"env    : {s.env_file} kept (exists; --force rewrites it)")
    else:
        s.env_file.write_text(render_env(s))
        s.env_file.chmod(stat.S_IRUSR | stat.S_IWUSR)          # 600: names the token location
        log(f"env    : {s.env_file} (profile {s.profile})")
    if not schedule:
        return
    if s.scheduler == "acron":
        path = s.dir / "acrontab.txt"
        path.write_text("# m   h    dom mon dow   host             command\n" + "\n".join(schedule_lines(s)) + "\n")
        log(f"acron  : lines in {path}; add them with `acrontab -e` (check with `acrontab -l`)")
        return
    current = read_crontab()
    write_crontab(merge_block(current, block(s)))
    log(f"crontab: {'updated' if installed_block(current) else 'added'} the ferret block on {s.host} "
        f"({len(s.tasks)} tasks, every {s.every_hours} h)")


def remove(log=print) -> bool:
    current = read_crontab()
    if not installed_block(current):
        log("no ferret block in this node's crontab")
        return False
    write_crontab(remove_block(current))
    log(f"removed the ferret block from the crontab on {socket.gethostname()} (files kept)")
    return True


def run_now(s: CronSetup, task: str) -> int:
    """Run one task through the installed runner, as cron would (the output goes to its log)."""
    if not s.runner.exists() or not s.env_file.exists():
        raise CronError(f"not installed in {s.dir}: run `ferret auth cron install` first")
    args = ["refresh", task.split("_", 1)[1]] if task.startswith("refresh_") else ["validate"]
    return subprocess.run([str(s.runner), *args], env={**os.environ, "GLOBUSIRI_CRON_ENV": str(s.env_file)}).returncode


def _log_tail(path: Path, n: int = 3) -> list[str]:
    try:
        return path.read_text(errors="replace").splitlines()[-n:]
    except OSError:
        return []


def status(s: CronSetup) -> tuple[list[str], bool]:
    """(report lines, all good)."""
    out, ok = [], True
    for path in (s.runner, s.env_file):
        out.append(f"{'ok  ' if path.exists() else 'MISSING'} {path}")
        ok &= path.exists()
    if s.scheduler == "crontab":
        try:
            blk = installed_block(read_crontab())
        except CronError as exc:
            blk, ok = None, False
            out.append(f"crontab: {exc}")
        if blk:
            node = next((l.split("installed on node ", 1)[1].split(" ")[0] for l in blk.splitlines()
                         if "installed on node" in l), "?")
            out.append(f"crontab: ferret block present on {socket.gethostname()} (installed on {node})")
        else:
            ok = False
            out.append(f"crontab: no ferret block on {socket.gethostname()} (crontabs are per node: "
                       f"check the node it was installed on)")
    else:
        out.append(f"acron  : `acrontab -l` should list {len(s.tasks)} lines running {s.runner}")
    logs = Path(os.path.expandvars(s.work_dir)).expanduser() / "logs"
    month = datetime.now().strftime("%Y-%m")
    for t in s.tasks:
        tail = [l for l in _log_tail(logs / "cron" / f"{t}.{month}.log", 20) if "end:" in l or "ALERT" in l][-1:]
        out.append(f"{t:14s}: {tail[0] if tail else 'no run logged this month'}")
        ok &= bool(tail) and "rc=0" in tail[0]
    checks = last_validate_run(logs / "validate.jsonl")
    if checks:
        counts = {st: sum(1 for c in checks if c.get("status") == st) for st in ("OK", "WARN", "FAIL")}
        out.append(f"last validate: {len(checks)} checks, {counts['FAIL']} FAIL, {counts['WARN']} WARN")
        for c in checks:
            if c.get("status") in ("FAIL", "WARN"):
                out.append(f"  {c.get('status'):4} {c.get('site') or '-'} {c.get('kind')} {c.get('check')}: "
                           f"{str(c.get('detail', ''))[:160]}")
        ok &= counts["FAIL"] == 0
    return out, ok


def last_validate_run(path: Path, max_lines: int = 500) -> list[dict]:
    """The checks of the most recent `globusiri validate --json` run in validate.jsonl.
    validate prints one object per check (site, kind, check, status, detail, expires_at) with no
    run marker, so a run ends where a (site, kind, check) seen later appears again."""
    rows, seen = [], set()
    for line in reversed(_log_tail(path, max_lines)):
        try:
            c = json.loads(line)
        except ValueError:
            continue
        if not isinstance(c, dict):
            continue
        key = (c.get("site"), c.get("kind"), c.get("check"))
        if key in seen:
            break
        seen.add(key)
        rows.append(c)
    return rows[::-1]


def describe(s: CronSetup) -> str:
    """What install would write (cron.env and the schedule), for `ferret auth cron show`."""
    sched = (block(s) if s.scheduler == "crontab"
             else "# acrontab -e, then paste:\n" + "\n".join(schedule_lines(s)))
    notes = "\n".join(f"# note: {n}" for n in s.notes)
    return f"# ---- {s.env_file}\n{render_env(s)}\n# ---- schedule ({s.scheduler})\n{sched}\n{notes}\n"
