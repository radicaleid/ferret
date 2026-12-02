"""Jinja environment for Ferret's templates (and any package that ships its own templates)."""
from __future__ import annotations

from jinja2 import Environment, FileSystemLoader, PackageLoader, StrictUndefined

from .exitcodes import job_exit_names


def env(package: str = "ferret", folder: str = "templates") -> Environment:
    """Templates of `package`/`folder`; Ferret's own come from $FERRET_HOME/templates first (your copy),
    then the package; an unedited copy older than the package is refused. Bash uses `${#arr[@]}`, so Jinja comments are `{## ##}`."""
    if package == "ferret" and folder == "templates":
        from .configs import check_templates, templates_dirs
        check_templates()                  # a stale, unedited copy must not render (StaleTemplateError)
        loader = FileSystemLoader([str(d) for d in templates_dirs()])
    else:
        loader = PackageLoader(package, folder)
    environment = Environment(loader=loader, undefined=StrictUndefined,
                              trim_blocks=True, lstrip_blocks=True, keep_trailing_newline=True,
                              comment_start_string="{##", comment_end_string="##}")
    environment.globals["job_exit"] = job_exit_names()    # {{ job_exit.no_cvmfs }}: numbers in exitcodes.py
    return environment
