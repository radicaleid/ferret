"""Setup before the job's script: commands (--setup) and scripts (--setup-script), in the order given.

They run where the script runs, inside the container when there is one (the site batch script
writes them into a small file the container runs, then starts the script from it), in one shell,
one command per line: what a line exports or defines (an alias such as setupATLAS, then asetup)
is there for the next lines and for the script. If one fails, the script does not run (exitcodes.JOB.SETUP_FAILED, 98).

    --setup 'export X=1; alias s="source $X/setup.sh"; s'   split at ; and && outside quotes,
                                                           so the alias works on the next part
    --setup-script ./env_setup.sh                          sent with the job, sourced inside

setup_lines(steps) -> (lines for FERRET_SETUP, {input name: local path} of the scripts to send)
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

SCRIPT_PREFIX = "ferret_setup_"           # setup scripts travel as ferret_setup_<n>_<name>


@dataclass(frozen=True)
class SetupStep:
    kind: str                             # "command" | "script"
    text: str                             # the command, or the script's path on this machine


def split_commands(text: str) -> list[str]:
    """Split shell text into commands at top-level ';', '&&' and newlines: not inside quotes, $(...),
    `...`, (...) or {...}, and not after a backslash. Each part becomes its own line, so an alias one
    part defines is expanded in the next (bash expands aliases per line read). '&&' keeps its meaning:
    each setup line stops the job when it fails. '||', '|' and '&' are left alone."""
    parts, buf, depth, quote, i = [], [], 0, None, 0

    def cut():
        part = "".join(buf).strip()
        if part:
            parts.append(part)
        buf.clear()
    while i < len(text):
        c = text[i]
        if quote:                                      # inside '...', "..." or `...`
            buf.append(c)
            if c == "\\" and quote != "'" and i + 1 < len(text):
                buf.append(text[i + 1])
                i += 1
            elif c == quote:
                quote = None
        elif c == "\\" and i + 1 < len(text):
            buf.append(c + text[i + 1])
            i += 1
        elif c in "'\"`":
            quote = c
            buf.append(c)
        elif c in "({":
            depth += 1
            buf.append(c)
        elif c in ")}":
            depth = max(0, depth - 1)
            buf.append(c)
        elif depth == 0 and (c in ";\n" or text.startswith("&&", i)):
            if text.startswith(";;", i):               # case ... ;; esac: not a separator
                buf.append(";;")
                i += 2
            else:
                cut()
                i += 2 if c == "&" else 1              # "&&" is two characters
            continue
        else:
            buf.append(c)
        i += 1
    cut()
    return parts


def setup_lines(steps: list[SetupStep]) -> tuple[list[str], dict[str, str]]:
    """FERRET_SETUP lines (commands split into one per line; a script as `source <its copy in the run
    directory>`) and the scripts to send with the job ({input name: local path})."""
    lines, files = [], {}
    for step in steps:
        if step.kind == "script":
            path = Path(step.text).expanduser().resolve()
            name = f"{SCRIPT_PREFIX}{len(files) + 1}_{path.name}"
            files[name] = str(path)
            lines.append(f'source "${{FERRET_RUN_DIR}}/{name}"')
        else:
            lines += split_commands(step.text)
    return lines, files


def missing_scripts(steps: list[SetupStep]) -> list[str]:
    return [s.text for s in steps if s.kind == "script" and not Path(s.text).expanduser().is_file()]
