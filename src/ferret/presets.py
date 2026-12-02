"""Environment presets: the software environment a community's jobs expect (presets/<name>.yaml).

A preset contributes environment variables (`env`, with {site.<key>} placeholders filled from the
site profile), lines every bash of the job reads first (`login_env`, through BASH_ENV), container
short names (`containers`), the /cvmfs path that proves the software area is there
(`cvmfs_probe`), and whether its jobs need a container (`container`: required, enter = alrb |
apptainer, the default image). Which presets apply: --preset on the command line, else $FERRET_PRESETS
(comma separated, "none" for none), else the site profile's `default_presets`.
Presets are configs/presets/<name>.yaml through Ferret's config layers (ferret.configs): your copy in
$FERRET_HOME, project folders on $FERRET_CONFIG_PATH, then `presets: <name>:` in user/config.yaml.
"""
from __future__ import annotations

import re

from . import configs
from .env import get as setting


def available() -> list[str]:
    """Names of the presets defined in any config layer."""
    return sorted(configs.files("presets"))


def names_for(site: dict, chosen: list[str] | None = None) -> list[str]:
    """--preset values, else $FERRET_PRESETS, else the site's default_presets ("none" = none)."""
    if chosen:
        names = chosen
    elif setting("PRESETS"):
        names = setting("PRESETS").split(",")
    else:
        names = list(site.get("default_presets") or [])
    names = [n.strip() for n in names if n.strip()]
    return [] if names in (["none"], []) else names


def _site_value(site: dict, dotted: str):
    node = site
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def fill_site(text: str, site: dict) -> str | None:
    """`text` with each {site.<dotted key>} replaced by that value of the site profile; None when
    any of them is not set (the caller then leaves the line out)."""
    missing = False

    def fill(m):
        nonlocal missing
        val = _site_value(site, m.group(1))
        missing = missing or val in (None, "")
        return "" if val is None else str(val)
    value = re.sub(r"\{site\.([\w.]+)\}", fill, text)
    return None if missing else value


def load(names: list[str], site: dict) -> dict:
    """Merged preset: env (placeholders filled), login_env (joined), containers, cvmfs_probe."""
    known = available()
    merged = {"names": [], "env": {}, "login_env": "", "containers": {}, "cvmfs_probe": None,
              # the job needs a container: required by any preset; enter/image from the first that says
              "container": {"required": False, "enter": None, "image": None}}
    for name in names:
        if name not in known:
            raise ValueError(f"no preset '{name}' (have: {', '.join(known) or '-'})")
        p = configs.load("presets", name)
        merged["names"].append(name)
        for k, v in (p.get("env") or {}).items():
            value = fill_site(str(v), site)
            if value is not None:
                merged["env"][k] = value
        if p.get("login_env"):
            merged["login_env"] += p["login_env"].rstrip("\n") + "\n"
        merged["containers"].update(p.get("containers") or {})
        merged["cvmfs_probe"] = merged["cvmfs_probe"] or p.get("cvmfs_probe")
        c, need = merged["container"], p.get("container") or {}
        c["required"] = c["required"] or bool(need.get("required"))
        c["enter"] = c["enter"] or need.get("enter")
        c["image"] = c["image"] or need.get("image")
    # the site knows better where an image lives (e.g. el9 as a .sif where /cvmfs is not mounted)
    # ({site.<key>} placeholders allowed: el9 on Crux is "{site.software.image}"; an unset one drops the alias)
    for short, image in ((site.get("software") or {}).get("container_aliases") or {}).items():
        filled = fill_site(str(image), site)
        if filled:
            merged["containers"][short] = filled
    return merged
