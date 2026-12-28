"""Scheduler command lines and script directives -> plain option dictionaries.

Slurm (sbatch, #SBATCH, srun) and PBS (qsub, #PBS) options are parsed the way the tools read them:
the first word that is not an option (or not an option's value) ends the options; the rest is the
batch script and its arguments. Nothing here knows about GlobusIRI; see adopt/job.py for that.
"""
from __future__ import annotations

import math
import re
import shlex

from .. import timeutil

# ======================================================================== Slurm

# canonical name for every spelling we translate or report
SLURM_NAMES = {
    "-N": "nodes", "--nodes": "nodes",
    "-n": "ntasks", "--ntasks": "ntasks",
    "--ntasks-per-node": "ntasks_per_node",
    "-c": "cpus_per_task", "--cpus-per-task": "cpus_per_task",
    "-q": "qos", "--qos": "qos",
    "-p": "partition", "--partition": "partition",
    "-t": "time", "--time": "time",
    "-A": "account", "--account": "account",
    "-C": "constraint", "--constraint": "constraint",
    "-J": "job_name", "--job-name": "job_name",
    "-o": "output", "--output": "output",
    "-e": "error", "--error": "error",
    "-D": "chdir", "--chdir": "chdir",
    "--export": "export",
    "--wrap": "wrap",
    "-a": "array", "--array": "array",
    "-d": "dependency", "--dependency": "dependency",
    "--mem": "mem", "--mem-per-cpu": "mem_per_cpu",
    "--mail-type": "mail_type", "--mail-user": "mail_user",
    "--image": "image", "--module": "module",
    "-G": "gpus", "--gpus": "gpus", "--gpus-per-node": "gpus_per_node", "--gpus-per-task": "gpus_per_task",
    "--gres": "gres",
    "--parsable": "parsable",
}

# short options that take a value (sbatch and srun together); every other short option is a flag
SLURM_VALUE_SHORT = set("AabcCdDeGiJLmMnNopqrStTwWx")
# long options that take a value when written without '='
SLURM_VALUE_LONG = {
    "--account", "--array", "--begin", "--chdir", "--comment", "--constraint", "--cores-per-socket",
    "--cpu-bind", "--cpus-per-gpu", "--cpus-per-task", "--dependency", "--distribution", "--error",
    "--exclude", "--export", "--gpus", "--gpus-per-node", "--gpus-per-task", "--gres", "--hint",
    "--image", "--input", "--job-name", "--licenses", "--mail-type", "--mail-user", "--mem",
    "--mem-per-cpu", "--mem-per-gpu", "--module", "--mpi", "--network", "--nice", "--nodelist",
    "--nodes", "--ntasks", "--ntasks-per-node", "--open-mode", "--output", "--partition", "--qos",
    "--reservation", "--signal", "--sockets-per-node", "--switches", "--threads-per-core", "--time",
    "--time-min", "--wckey", "--wrap",
}


def parse_slurm(tokens: list[str]) -> tuple[dict, list[str]]:
    """sbatch/srun words -> ({canonical or raw option: value}, [script, args...]).
    Flags get the value True. A repeated option keeps its last value, as Slurm does."""
    opts: dict = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if not tok.startswith("-") or tok == "-":
            break
        if tok.startswith("--"):
            name, eq, value = tok.partition("=")
            if not eq and name in SLURM_VALUE_LONG and i + 1 < len(tokens):
                value, i = tokens[i + 1], i + 1
            opts[SLURM_NAMES.get(name, name)] = value if (eq or name in SLURM_VALUE_LONG) else True
        else:
            letter = tok[1:2]
            if letter in SLURM_VALUE_SHORT:
                if len(tok) > 2:                         # -c50, -t08:29:00
                    value = tok[2:]
                elif i + 1 < len(tokens):
                    value, i = tokens[i + 1], i + 1
                else:
                    value = ""
                opts[SLURM_NAMES.get("-" + letter, "-" + letter)] = value
            else:
                for ch in tok[1:]:                      # -ul = -u -l
                    opts[SLURM_NAMES.get("-" + ch, "-" + ch)] = True
        i += 1
    return opts, tokens[i:]


def directive_tokens(text: str, prefix: str) -> list[str]:
    """Words of the `#SBATCH` / `#PBS` lines at the top of a script (until the first command)."""
    words: list[str] = []
    for line in text.splitlines()[1:] if text.startswith("#!") else text.splitlines():
        s = line.strip()
        if not s:
            continue
        if not s.startswith("#"):
            break                                     # directives after the first command are ignored
        if s.startswith(prefix + " ") or s.startswith(prefix + "\t"):
            body = s[len(prefix):].split(" #", 1)[0]  # trailing comments
            words += shlex.split(body)
    return words


def has_directives(text: str) -> str | None:
    """'sbatch' / 'qsub' when the script carries #SBATCH / #PBS directives (a batch script)."""
    if directive_tokens(text, "#SBATCH"):
        return "sbatch"
    if directive_tokens(text, "#PBS"):
        return "qsub"
    return None


# Slurm --time (MM, MM:SS, HH:MM:SS, D-HH, D-HH:MM, D-HH:MM:SS) -> whole minutes, rounded up
slurm_minutes = timeutil.slurm_minutes


def first_int(text) -> int | None:
    """'2' -> 2, '2-4' (a node range) -> 2."""
    m = re.match(r"\s*(\d+)", str(text))
    return int(m.group(1)) if m else None


# ======================================================================== PBS

PBS_VALUE = set("AaceJjklMmNoPpqrSuvW")     # qsub options that take a value
PBS_NAMES = {"-A": "account", "-N": "job_name", "-q": "queue", "-o": "output", "-e": "error",
             "-j": "join", "-v": "variables", "-V": "export_all", "-m": "mail_events", "-M": "mail_user",
             "-J": "array", "-W": "attributes", "-I": "interactive"}


def parse_pbs(tokens: list[str]) -> tuple[dict, list[str]]:
    """qsub words -> ({option: value}, [script] or [executable, args...] after `--`).
    `-l` may repeat: its values are collected in opts['resources'] (key -> value)."""
    opts: dict = {"resources": {}}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            return opts, tokens[i + 1:]
        if not tok.startswith("-") or tok == "-":
            break
        letter = tok[1:2]
        if letter in PBS_VALUE:
            value = tok[2:] if len(tok) > 2 else (tokens[i + 1] if i + 1 < len(tokens) else "")
            i += 0 if len(tok) > 2 else 1
            if letter == "l":
                for item in split_pbs_list(value):
                    k, _, v = item.partition("=")
                    opts["resources"][k] = v
            else:
                opts[PBS_NAMES.get("-" + letter, "-" + letter)] = value
        else:
            opts[PBS_NAMES.get("-" + letter, "-" + letter)] = True
        i += 1
    return opts, tokens[i:]


def pbs_runs_command(tokens: list[str]) -> bool:
    """True when qsub's options end with `--` (`qsub [options] -- COMMAND ARGS`: no batch script).
    A `--` after the script name is one of the script's own arguments, not qsub's."""
    rest = parse_pbs(tokens)[1]
    used = len(tokens) - len(rest)
    return used > 0 and tokens[used - 1] == "--"


def split_pbs_list(value: str) -> list[str]:
    """'select=2:system=crux,walltime=01:00:00' -> ['select=2:system=crux', 'walltime=01:00:00']
    (commas split items, but not inside a select chunk's values)."""
    return [p for p in re.split(r",(?=[A-Za-z_]+=)", value) if p]


def pbs_select(select: str) -> dict:
    """'2:ncpus=64:mpiprocs=4:system=crux' -> {'nodes': 2, 'ncpus': '64', 'mpiprocs': '4', 'system': 'crux'}."""
    out: dict = {}
    for i, part in enumerate(select.split(":")):
        if i == 0 and part.isdigit():
            out["nodes"] = int(part)
        elif "=" in part:
            k, v = part.split("=", 1)
            out[k] = v
    out.setdefault("nodes", 1)
    return out


def pbs_minutes(text: str) -> int | None:
    """PBS walltime HH:MM:SS (or seconds) -> whole minutes."""
    seconds = timeutil.pbs_seconds(text)
    if seconds is not None:
        return math.ceil(seconds / 60)
    return slurm_minutes(text) if ":" in str(text) else None


def parse_var_list(value: str) -> list[tuple[str, str | None]]:
    """'A=1,B,C=x' (qsub -v, sbatch --export) -> [('A','1'), ('B', None), ('C','x')]."""
    out = []
    for item in [p for p in re.split(r",(?=[A-Za-z_][A-Za-z0-9_]*(?:=|,|$))", value) if p]:
        k, eq, v = item.partition("=")
        out.append((k.strip(), v if eq else None))
    return out
