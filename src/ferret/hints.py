"""Hints for facility errors: what a failed or retrying run's error means and what to do.

Entries come from the site profiles' `error_hints:` (tried first), then `errors: error_hints:` in
user/config.yaml, then configs/errors/error_hints.yaml in each config layer, project folders before
Ferret's (errors any Slurm / PBS / IRI site can give); see that file for the fields. Placeholders {project},
{queue} and {site} are filled from the run's job file (GlobusIRI keeps it as job.yaml in the run's
directory), and left as "?" when unknown.

    hint_for(text, context)   (hint, final) of the first entry whose pattern matches, else None
    context_for(view)         {project, queue, site} of a run, from its job file
"""
from __future__ import annotations

import functools
import re
from pathlib import Path


@functools.lru_cache(maxsize=1)
def entries() -> list[dict]:
    """Site profiles' hints first, then the packaged ones; patterns compiled once."""
    import yaml
    out = []
    try:
        from .site import load_site, site_names
        for name in site_names():
            out += load_site(name).get("error_hints") or []
    except Exception:                                  # a broken profile must not break status
        pass
    from . import configs
    out += (configs.user_settings().get("errors") or {}).get("error_hints") or []
    for f in reversed(configs.files("errors").get("error_hints", [])):     # higher layers first
        out += yaml.safe_load(f.read_text()) or []
    compiled = []
    for e in out:
        try:
            compiled.append({**e, "re": re.compile(e["match"], re.I)})
        except (KeyError, re.error):
            continue
    return compiled


class _Blank(dict):
    def __missing__(self, key):
        return "?"


def hint_for(text: str | None, context: dict | None = None) -> tuple[str, bool] | None:
    if not text:
        return None
    for e in entries():
        if e["re"].search(text):
            return str(e.get("hint", "")).format_map(_Blank(context or {})), bool(e.get("final"))
    return None


def context_for(view: dict) -> dict:
    """{project, queue, site} from the run's job file (job.yaml in its local directory)."""
    import yaml
    rd = view.get("local_run_dir")
    try:
        job = yaml.safe_load(Path(rd, "job.yaml").read_text()) if rd else {}
    except (OSError, yaml.YAMLError):
        job = {}
    res = (job or {}).get("resources") or {}
    return {k: v for k, v in {"project": res.get("project") or res.get("account"), "queue": res.get("queue"),
                              "site": (job or {}).get("site")}.items() if v}
