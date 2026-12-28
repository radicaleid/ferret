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


# ---------------------------------------------------------------- status: a report anyone can follow
@dataclass
class Part:
    """One numbered part of `ferret auth cron status`: what it checks, OK or not, the facts, and the
    exact commands that fix it."""
    title: str
    ok: bool
    facts: list = field(default_factory=list)
    fix: list = field(default_factory=list)


def status(s: CronSetup) -> tuple[list[str], bool]:
    """(report lines, all good). Each part says OK or TO DO, and under TO DO the commands to run, in
    order, so someone who knows nothing about cron, acron or tokens can follow it."""
    work_dir = installed_work_dir(s) or os.path.expandvars(s.work_dir)
    logs = Path(work_dir).expanduser() / "logs"
    schedule = _schedule_part(s)
    parts = [_files_part(s), schedule, _work_dir_part(s, work_dir),
             _runs_part(s, logs, scheduled=schedule.ok), _validate_part(logs)]
    todo = sum(not p.ok for p in parts)
    head = (f"Token upkeep on {socket.gethostname()} (profile {s.profile}, {s.scheduler}): "
            + ("everything is in place" if not todo else f"{todo} of {len(parts)} parts need you"))
    out = [head, ""]
    for n, part in enumerate(parts, 1):
        out.append(f"{'OK   ' if part.ok else 'TO DO'}  {n}. {part.title}")
        out += [f"          {line}" for line in part.facts]
        if part.fix:
            out.append("          To fix:")
            out += [f"            {line}" for line in part.fix]
        out.append("")
    out.append("Do the TO DO parts from the top, then run `ferret auth cron status` again." if todo
               else "Tokens are refreshed and checked on schedule; nothing to do.")
    return out, not todo


def installed_work_dir(s: CronSetup) -> str:
    """GLOBUSIRI_WORK_DIR as written in the installed cron.env (what the cron really uses), or ''."""
    try:
        text = s.env_file.read_text()
    except OSError:
        return ""
    for line in text.splitlines():
        if line.startswith("GLOBUSIRI_WORK_DIR="):
            return os.path.expandvars(line.split("=", 1)[1].split("#", 1)[0].strip().strip('"\''))
    return ""


def _files_part(s: CronSetup) -> Part:
    missing = [p for p in (s.runner, s.env_file) if not p.exists()]
    facts = [f"{'missing' if p in missing else 'present'}: {p}" for p in (s.runner, s.env_file)]
    fix = ([f"ferret auth cron install --dry-run    # shows what it writes in {s.dir}",
            "ferret auth cron install"] if missing else [])
    return Part("The cron's runner script and settings file", not missing, facts, fix)


def _schedule_part(s: CronSetup) -> Part:
    every = f"every {s.every_hours} h"
    if s.scheduler == "acron":
        return _acron_part(s, every)
    try:
        blk = installed_block(read_crontab())
    except CronError as exc:
        return Part(f"Schedule (crontab, {every})", False, [f"could not read the crontab: {exc}"],
                    ["log in to the node the cron was installed on, then run this again"])
    if blk:
        return Part(f"Schedule (crontab on {socket.gethostname()}, {every})", True,
                    [f"the Ferret block is in `crontab -l` ({len(s.tasks)} lines)"])
    return Part(f"Schedule (crontab, {every})", False,
                [f"`crontab -l` on {socket.gethostname()} has no Ferret block.",
                 "Crontabs belong to one machine: it may be on the node you installed from."],
                ["ferret auth cron install    # on the node that should run it; your other cron lines are kept"])


def read_acrontab() -> str:
    """`acrontab -l` (read only). Raises CronError when it cannot be read."""
    if not shutil.which("acrontab"):
        raise CronError("the acrontab command is not on this host")
    r = subprocess.run(["acrontab", "-l"], capture_output=True, text=True, timeout=60, check=False)
    if r.returncode != 0:
        raise CronError((r.stderr or r.stdout).strip() or f"acrontab -l exit {r.returncode}")
    return r.stdout


def _acron_part(s: CronSetup, every: str) -> Part:
    title = f"Schedule (CERN acron, {every})"
    wanted = schedule_lines(s)
    paste = s.dir / "acrontab.txt"
    try:
        current = read_acrontab()
    except (CronError, subprocess.TimeoutExpired, OSError) as exc:
        return Part(title, False, [f"could not read your acrontab: {exc}"],
                    ["kinit    # acron needs a valid Kerberos ticket; then run this again"])
    have = [w for w in wanted if _command_of(w) in current]
    missing = [w for w in wanted if w not in have]
    if not missing:
        return Part(title, True, [f"`acrontab -l` has all {len(wanted)} lines that run {s.runner}"])
    return Part(title, False,
                [f"`acrontab -l` has {len(have)} of the {len(wanted)} lines the cron needs.",
                 "acron is CERN's cron: it runs the lines in your acrontab on its own schedule."],
                ["acrontab -e        # opens your acrontab in an editor",
                 f"paste these {len(missing)} line(s) at the end, below what is already there, then save:",
                 *[f"    {line}" for line in missing],
                 f"(the same lines are in {paste})",
                 "Never run `acrontab < file`: it replaces everything already in your acrontab."])


def _command_of(line: str) -> str:
    """The command of a schedule line: what follows the 5 time fields (and acron's host)."""
    fields = line.split()
    start = 6 if len(fields) > 6 and not fields[5].startswith("/") else 5
    return " ".join(fields[start:])


def _work_dir_part(s: CronSetup, work_dir: str) -> Part:
    """Where the cron keeps the tokens, against where the shell logs in, and whether tokens are there."""
    title = "Token folder (GLOBUSIRI_WORK_DIR)"
    shell = os.environ.get("GLOBUSIRI_WORK_DIR", "")
    tokens = Path(work_dir).expanduser() / "tokens"
    found = sorted(tokens.glob("*/*.refresh.*")) if tokens.is_dir() else []
    have = ("refresh tokens there: " + ", ".join(f"{p.parent.name}/{p.name.split('.')[0]}" for p in found)
            if found else "no refresh tokens there yet")
    facts = [f"the cron uses: {work_dir} ({have})"] + ([f"your shell uses: {shell}"] if shell else [])
    if shell and _same_dir(shell, work_dir) is False:
        facts.append("They differ: the cron refreshes tokens you never log in to, and your logins are never refreshed.")
        return Part(title, False, facts, [
            "pick ONE folder for both:",
            "  a) keep yours: point the cron at it (your acrontab lines stay the same)",
            f"       ferret auth cron install --work-dir {shell} --force",
            "  b) use the cron's: set it in your shell (and in setup scripts), then log in there",
            f"       export GLOBUSIRI_WORK_DIR={work_dir}",
            "       globusiri iri login ALCF_CRUX --prompt-login      # once per site and kind",
            "then run `ferret auth cron status` again"])
    if not found:
        return Part(title, False, facts, [
            "nothing to refresh until you log in; once for each site and kind, e.g.:",
            "    globusiri iri login ALCF_CRUX --prompt-login",
            "    globusiri https login ALCF_CRUX --prompt-login",
            "(open the link in a private browser window and sign in with the site's own account)"])
    return Part(title, True, facts)


def _same_dir(a: str, b: str) -> bool | None:
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except OSError:
        return None


def _runs_part(s: CronSetup, logs: Path, scheduled: bool) -> Part:
    month = datetime.now().strftime("%Y-%m")
    facts, fix, ok = [], [], True
    for task in s.tasks:
        log_file = logs / "cron" / f"{task}.{month}.log"
        ends = [l for l in _log_tail(log_file, 50) if " end: " in l]
        if not ends:
            ok = False
            waiting = "" if scheduled else " (it starts once the schedule is set up)"
            facts.append(f"{task:14s} has not run this month{waiting}")
            continue
        when = ends[-1].split("]", 1)[0].lstrip("[")
        rc = ends[-1].rsplit("rc=", 1)[-1].strip()
        if rc == "0":
            facts.append(f"{task:14s} last run {when}: OK")
        else:
            ok = False
            facts.append(f"{task:14s} last run {when}: FAILED (rc={rc}); log: {log_file}")
    if not ok:
        fix.append("to run one now, the way the cron does:   ferret auth cron run validate")
        fix.append("(or refresh_iri, refresh_https, refresh_e2e; a failure is explained in part 5)")
    return Part("Runs this month", ok, facts, fix)


def _validate_part(logs: Path) -> Part:
    checks = last_validate_run(logs / "validate.jsonl")
    title = "Last token check (`globusiri validate`)"
    if not checks:
        return Part(title, False, ["no check recorded yet"], ["ferret auth cron run validate"])
    bad = [c for c in checks if c.get("status") in ("FAIL", "WARN")]
    fails = sum(c.get("status") == "FAIL" for c in checks)
    warns = len(bad) - fails
    facts = [f"{len(checks)} check{'s' * (len(checks) != 1)}: {fails} failed, {warns} warning{'s' * (warns != 1)}"]
    fix = []
    for c in bad:
        detail = str(c.get("detail", ""))
        facts.append(f"{c.get('status')} {c.get('site') or '-'} {c.get('kind')} {c.get('check')}: {detail[:160]}")
        fix += _fix_for(c)
    if fix:
        fix.append("then check again:   ferret auth cron run validate")
    return Part(title, fails == 0, facts, list(dict.fromkeys(fix)))


def _fix_for(check: dict) -> list[str]:
    """Plain steps for one failed check: GlobusIRI's own `run: ...` advice, explained."""
    detail = str(check.get("detail", ""))
    command = detail.split("run: ", 1)[1].strip() if "run: " in detail else ""
    if "401" in detail or "rejected" in detail:
        login = command or f"globusiri {check.get('kind')} login {check.get('site')} --force"
        if "--prompt-login" not in login:
            login += " --prompt-login"
        return [f"{check.get('site')} refused the {check.get('kind')} token: log in again.",
                f"    {login}",
                "    open the link in a private browser window and sign in with the site's own",
                "    account (for ALCF: your ALCF/Argonne identity, not CERN)"]
    if command:
        return [f"    {command}"]
    return []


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
