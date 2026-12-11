"""Site profiles: what Ferret knows about a facility, and how other projects add to it.

A profile (configs/sites/<name>.yaml) describes hardware, queues, scheduler, batch defaults,
container and /cvmfs access, network, facility status endpoints and environment presets. It is
assembled from these layers, later wins (ferret.configs explains the folders):

    1. configs/sites/<name>.yaml in $FERRET_HOME   your copy (the package's until it is copied)
    2. <folder>/sites/<name>.yaml on $FERRET_CONFIG_PATH   a whole new site (it has `name:`), or an
                                          add-on that is deep-merged (e.g. a project's planning keys)
    3. `overlays` given by the caller     directories a package ships (my_project/sites)
    4. discovered overrides               $FERRET_HOME/user/discovered/<name>.yaml (`site discover`)
    5. your changes                       `sites: <name>:` in $FERRET_HOME/user/config.yaml
    6. the GlobusIRI site config          project, custom attributes, remote work dir, IRI endpoint

`load_site()` does 1-5; `apply_globusiri_sites()` does 6; `load()` does both.

Settings GlobusIRI also uses (SHARED_KEYS) come ONLY from GlobusIRI's sites.yaml, so Ferret, HPC_benchmark
and other tools on top of GlobusIRI agree and are configured in one place. Set in a Ferret layer, they
are ignored with a warning; a job that needs one GlobusIRI does not have is refused (require_shared).
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

from . import configs
from .configs import deep_merge                     # noqa: F401  (kept importable from here)
from .env import get as setting


# ======================================================================== settings shared with GlobusIRI
# Ferret's key in a profile -> GlobusIRI's key under sites.<GLOBUSIRI_SITE> in its sites.yaml.
SHARED_KEYS = {
    "batch.account": "job_defaults.project",
    "batch.custom_attributes": "job_defaults.custom_attributes",
    "storage.work_root": "remote.work_dir",
    "status.api": "iri.base_url",
    "status.api_version": "iri.api_version",
}
# The IRI API version when GlobusIRI's sites.yaml names none: GlobusIRI's own default for the site's
# facility (globusiri.config.DEFAULT_IRI_API_VERSION; ALCF v2, NERSC v1 since GlobusIRI 960959c).
# A GlobusIRI without that table speaks only v1.
IRI_API_VERSION_BEFORE_V2 = "v1"
# batch.resources keys that stay Ferret's: the layout it plans with (per-site defaults), as GlobusIRI
# names them once translated (resources.to_globusiri). Any other batch.resources key is one of
# GlobusIRI's job_defaults (e.g. NERSC `constraint`).
FERRET_RESOURCE_KEYS = ("n_node", "n_process_per_node", "n_core_per_node", "n_cpu_per_task")
_shared_warned: set[str] = set()
# Profile keys Ferret no longer reads, and what replaced them (warned once each, by _normalize).
RETIRED_KEYS = {
    "software.launch_tasks": "software.launch_nodes (job format 22: one leader per node, e.g. "
                             "'mpiexec -n \"$FERRET_N_NODE\" --ppn 1'; the leader starts the node's tasks)",
    "software.launch_cpu_bind": "nothing: the node leader pins each task with taskset (n_cpu_per_task)",
    "software.launch_label_re": "nothing: the task starter prefixes each line (jobscript.TASK_LABEL_RE)",
}


def _shared_in(data: dict) -> dict[str, str]:
    """{Ferret key: GlobusIRI key} for each shared key `data` (a profile layer) sets."""
    found = {}
    for key, gkey in SHARED_KEYS.items():
        section, _, leaf = key.partition(".")
        value = (data.get(section) or {}).get(leaf) if isinstance(data.get(section), dict) else None
        if value not in (None, {}, []):
            found[key] = gkey
    for k, v in (((data.get("batch") or {}).get("resources")) or {}).items():
        if k not in FERRET_RESOURCE_KEYS and v is not None:
            found[f"batch.resources.{k}"] = f"job_defaults.{k}"
    return found


def _drop_shared(site: dict, sources: list[tuple[str, dict]]) -> dict:
    """Remove shared keys from a profile assembled from Ferret's layers, warning once per key and
    naming the layer that set it and the GlobusIRI key to set instead."""
    for source, data in sources:
        for key, gkey in _shared_in(data).items():
            note = f"{key} in {source}"
            if note not in _shared_warned:
                _shared_warned.add(note)
                print(f"ferret: {key} in {source} is ignored: it is GlobusIRI's setting; set {gkey} under "
                      f"sites.{site.get('globusiri_site')} in GlobusIRI's sites.yaml", file=sys.stderr)
    for key in _shared_in(site):
        section, _, leaf = key.partition(".")
        if section == "batch" and leaf.startswith("resources."):
            site["batch"]["resources"].pop(leaf.split(".", 1)[1], None)
        else:
            (site.get(section) or {}).pop(leaf, None)
    return site


def require_shared(site: dict, gkey: str, needed_for: str, given: object = None) -> None:
    """Refuse when GlobusIRI's sites.yaml lacks `gkey` (e.g. "job_defaults.project") and the job does
    not give it either (`given`): the message names the key and the file to edit."""
    if given not in (None, ""):
        return
    g = site.get("_globusiri") or {}
    value = None
    if g.get("sites_yaml"):
        raw = yaml.safe_load(Path(g["sites_yaml"]).read_text()) or {}
        value = (raw.get("sites") or {}).get(site.get("globusiri_site")) or {}
        for part in gkey.split("."):
            value = value.get(part) if isinstance(value, dict) else None
    if value not in (None, ""):
        return
    where = g.get("sites_yaml") or "GlobusIRI's sites.yaml (none found: --globusiri-sites, $GLOBUSIRI_CONFIG " \
                                  "or <GLOBUSIRI_WORK_DIR>/config/sites.yaml)"
    raise ValueError(f"{needed_for} needs {gkey} under sites.{site.get('globusiri_site')} in {where}; "
                     f"add it there (Ferret takes it only from GlobusIRI)")



# ======================================================================== settings the profile needs from you

def missing_settings(site: dict) -> dict[str, str]:
    """The profile's `required_settings` ({dotted key: what it is}) that are still empty once every
    layer is applied: your project's own paths, which a shipped profile cannot know."""
    missing = {}
    for dotted, what in (site.get("required_settings") or {}).items():
        value = site
        for part in dotted.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if value in (None, "", [], {}):
            missing[dotted] = str(what)
    return missing


def settings_hint(site: dict, missing: dict[str, str]) -> str:
    """Where to set them: the user/config.yaml lines, with what each one is."""
    name = site.get("profile") or site.get("name", "<site>")
    lines = [f"  sites: {{{name}: {{...}}}} in user/config.yaml, for example:", "    sites:", f"      {name}:"]
    groups: dict[str, list[tuple[str, str]]] = {}
    for dotted, what in missing.items():
        head, _, rest = dotted.partition(".")
        groups.setdefault(head, []).append((rest or head, what))
    for head, keys in groups.items():
        lines.append(f"        {head}:")
        lines += [f"          {key}: ...   # {what}" for key, what in keys]
    return "\n".join(lines)


def require_settings(site: dict, needed_for: str) -> None:
    """Refuse when the profile's required_settings are not all set (see missing_settings)."""
    missing = missing_settings(site)
    if missing:
        raise ValueError(f"{needed_for} on {site.get('name')} needs your project's settings "
                         f"{', '.join(missing)}; set them in\n{settings_hint(site, missing)}")

# ======================================================================== where profiles come from

def site_files(name: str, overlays: list[str | Path] | None = None) -> list[Path]:
    """The files that make up a profile, lowest layer first (steps 1-3)."""
    extra = [Path(d) / f"{name}.yaml" for d in overlays or []]
    return configs.files("sites").get(name, []) + [f for f in extra if f.is_file()]


def site_names(overlays: list[str | Path] | None = None) -> list[str]:
    """Every site with a whole profile (one of its files names the site, or it is shipped)."""
    names = set()
    shipped = configs.package_dir() / "configs" / "sites"
    candidates = set(configs.files("sites")) | {p.stem for d in overlays or [] for p in Path(d).glob("*.yaml")}
    for name in candidates:
        layers = site_files(name, overlays)
        if (shipped / f"{name}.yaml").is_file() or any((yaml.safe_load(f.read_text()) or {}).get("name")
                                                        for f in layers):
            names.add(name)
    return sorted(names)


def _translate_resources(data: dict, where: str) -> dict:
    """A profile layer with Ferret's resource names (batch.resources, queues.<q>.resources) turned
    into GlobusIRI's, which the rest of Ferret works with (ferret.resources)."""
    from .resources import to_globusiri
    data = dict(data)
    if isinstance((data.get("batch") or {}).get("resources"), dict):
        data["batch"] = {**data["batch"], "resources": to_globusiri(data["batch"]["resources"], where)}
    if isinstance(data.get("queues"), dict):
        data["queues"] = {q: ({**v, "resources": to_globusiri(v["resources"], where)}
                              if isinstance(v, dict) and isinstance(v.get("resources"), dict) else v)
                          for q, v in data["queues"].items()}
    return data


def _translate_cvmfs(data: dict, where: str) -> dict:
    """A profile layer with its old software.* CVMFS keys moved into the cvmfs: block (cvmfs_config)."""
    from .cvmfs_config import translate_layer
    return translate_layer(data, where)


# the cvmfs: keys `site discover` writes (discovery.overrides): facts about the cvmfsexec file
DISCOVERED_CVMFS_KEYS = ("cvmfsexec_ram_plugin", "cvmfsexec_checked")


def discovered_site_path(name: str) -> Path:
    return configs.discovered_dir() / f"{name}.yaml"


def _normalize(site: dict) -> dict:
    """Fill the generic keys a profile may leave out."""
    site.setdefault("scheduler", "pbs")
    b = site.setdefault("batch", {})
    b.setdefault("script_runs", "once")
    b.setdefault("resources", {})
    b.setdefault("custom_attributes", {})
    b.setdefault("queue_order", list(site.get("queues", {})))
    site.setdefault("network", {}).setdefault("proxy", None)
    site.setdefault("software", {})
    site.setdefault("storage", {})
    site.setdefault("presets", {})
    for key, instead in RETIRED_KEYS.items():
        section, _, leaf = key.partition(".")
        if leaf in (site.get(section) or {}) and key not in _shared_warned:
            _shared_warned.add(key)
            print(f"ferret: {key} in site profile {site.get('profile') or site.get('name') or '?'} is no "
                  f"longer read; use {instead}", file=sys.stderr)
    return site


def defaults() -> dict:
    """configs/defaults/defaults.yaml through every layer (Ferret's own fallbacks; see that file)."""
    data = configs.load("defaults", "defaults", required=False)
    data.pop("_layers", None)
    return data


# GlobusIRI site -> Ferret profile, rebuilt only when a settings file changes (_settings_stamp)
_PROFILE_BY_GLOBUSIRI_SITE: dict[tuple, dict[str, str]] = {}


def _settings_stamp() -> tuple:
    """Which settings files there are and when each last changed: the site profiles in every layer,
    the discovered overrides and user/config.yaml."""
    paths = [f for layers in configs.files("sites").values() for f in layers]
    paths += sorted(configs.discovered_dir().glob("*.yaml")) if configs.discovered_dir().is_dir() else []
    paths.append(configs.user_dir() / configs.USER_CONFIG)
    return tuple((str(p), p.stat().st_mtime_ns if p.exists() else None) for p in paths)


def profile_for_globusiri_site(globusiri_site: str | None) -> str | None:
    """The Ferret site profile (crux, perlmutter) whose globusiri_site is `globusiri_site`, or None.
    Every profile is loaded once, not on each call (a watch asks this for every run)."""
    if not globusiri_site:
        return None
    stamp = _settings_stamp()
    table = _PROFILE_BY_GLOBUSIRI_SITE.get(stamp)
    if table is None:
        table = {}
        for name in site_names():
            table.setdefault(str(load_site(name).get("globusiri_site")), name)
        _PROFILE_BY_GLOBUSIRI_SITE.clear()               # keep only the table of the current settings
        _PROFILE_BY_GLOBUSIRI_SITE[stamp] = table
    return table.get(str(globusiri_site))


def default_site_name() -> str:
    """The site profile when none is named: $FERRET_SITE, else `site:` in the defaults."""
    name = setting("SITE") or defaults().get("site")
    if not name:
        raise ValueError("no site named: pass --site, set FERRET_SITE, or set `defaults: {site: NAME}` in "
                         f"{configs.user_dir() / configs.USER_CONFIG}")
    return str(name)


def default_globusiri_site() -> str:
    """The GlobusIRI site when a job file or token command names none: $FERRET_GLOBUSIRI_SITE, else
    the default site profile's globusiri_site."""
    name = setting("GLOBUSIRI_SITE") or load_site(default_site_name()).get("globusiri_site")
    if not name:
        raise ValueError(f"site profile {default_site_name()!r} has no globusiri_site: set it there, or "
                         "FERRET_GLOBUSIRI_SITE")
    return str(name)


def load_site(name: str, path: str | None = None, overlays: list[str | Path] | None = None) -> dict:
    """The assembled profile, steps 1-5 (see the module docstring). `path` replaces steps 1-3 with
    one file. Discovered overrides are skipped with FERRET_NO_DISCOVERED=1."""
    sources: list[tuple[str, dict]] = []                 # (where, what it set), for the shared-key check
    if path:
        sources.append((str(path), yaml.safe_load(Path(path).read_text()) or {}))
    else:
        if name not in site_names(overlays):
            raise ValueError(f"no site profile '{name}' (have: {', '.join(site_names(overlays))})")
        sources += [(str(f), yaml.safe_load(f.read_text()) or {}) for f in site_files(name, overlays)]
    sources = [(where, _translate_cvmfs(_translate_resources(data, where), where)) for where, data in sources]
    site, layers = {}, [where for where, _ in sources]
    for _, data in sources:
        site = deep_merge(site, data)
    site = _normalize(site)
    dp = discovered_site_path(name)
    if not setting("NO_DISCOVERED") and dp.exists():
        ov = yaml.safe_load(dp.read_text()) or {}
        ov = {k: v for k, v in ov.items() if k in ("queues", "node", "storage", "cvmfs")}
        # from cvmfs: only what discovery found in the cvmfsexec, never a setting
        if "cvmfs" in ov:
            ov["cvmfs"] = {k: v for k, v in (ov["cvmfs"] or {}).items() if k in DISCOVERED_CVMFS_KEYS}
        # only known queues are updated: discovery may list queues the profile does not route to
        if "queues" in ov:
            ov["queues"] = {q: v for q, v in ov["queues"].items() if q in site.get("queues", {})}
        site = deep_merge(site, ov)
        site["_discovered_from"] = str(dp)
        layers.append(str(dp))
    changes = configs.user_changes("sites", name)
    if changes:
        layers.append(f"{configs.user_dir() / configs.USER_CONFIG} (sites.{name})")
        changes = _translate_cvmfs(_translate_resources(changes, layers[-1]), layers[-1])
        site = deep_merge(site, changes)
        sources.append((layers[-1], changes))
    site = _drop_shared(site, sources)                   # GlobusIRI's settings come only from GlobusIRI
    site["_layers"] = layers
    site["profile"] = name               # profile name, e.g. "crux" (overrides are keyed on it)
    return site


# ======================================================================== GlobusIRI site config

def globusiri_sites_path(explicit: str | None = None) -> Path | None:
    """The GlobusIRI sites.yaml in use (gpaths.sites_yaml_path: --globusiri-sites, else
    $GLOBUSIRI_CONFIG, else <WORK_DIR>/config/sites.yaml); None when there is none."""
    from .gpaths import sites_yaml_path
    path = sites_yaml_path(explicit)
    return path if explicit or path.is_file() else None


def apply_globusiri_sites(site: dict, sites_path: Path | None) -> dict:
    """Take project, custom attributes, other job defaults, the remote run area and the IRI
    endpoint from the GlobusIRI site config, so jobs match what `globusiri submit` will use."""
    site = json.loads(json.dumps(site))
    site["_globusiri"] = {"sites_yaml": None, "applied": [], "error": None}
    if not sites_path or not Path(sites_path).is_file():
        site["_globusiri"]["error"] = f"GlobusIRI sites.yaml not found ({sites_path})"
        return site
    raw = yaml.safe_load(Path(sites_path).read_text()) or {}
    site["_globusiri"]["sites_yaml"] = str(sites_path)
    gs = (raw.get("sites") or {}).get(site["globusiri_site"])
    if not gs:
        site["_globusiri"]["error"] = (f"site '{site['globusiri_site']}' not in {sites_path} "
                                      f"(has: {', '.join(raw.get('sites') or {})})")
        return site
    applied = site["_globusiri"]["applied"]
    jd = gs.get("job_defaults") or {}
    batch = site["batch"]
    if jd.get("project"):
        batch["account"] = jd["project"]
        applied.append(f"batch.account={jd['project']}")
    for k, v in (jd.get("custom_attributes") or {}).items():
        batch["custom_attributes"][k] = v
        applied.append(f"batch.custom_attributes.{k}={v}")
    # other job defaults (e.g. NERSC `constraint: cpu`) go into the job's resources; the queue
    # and the layout keys stay the job's
    for k, v in jd.items():
        if k not in ("project", "custom_attributes", "queue", "n_node", "duration") and v is not None:
            batch["resources"][k] = v
            applied.append(f"batch.resources.{k}={v}")
    wd = (gs.get("remote") or {}).get("work_dir")
    if wd:
        site["storage"]["work_root"] = wd
        applied.append(f"storage.work_root={wd}")
        cache_cfg = site.setdefault("cvmfs", {}).setdefault("cache", {})
        follow = site["software"].get("cvmfs_cache_follow_globusiri", cache_cfg.get("lustre_follow_globusiri", True))
        if follow:      # cvmfs.cache.base lustre: beside the person's job directories
            cache = str(Path(wd).parent / "cvmfsexec_cache")
            cache_cfg["lustre_root"] = cache
            site["software"].pop("cvmfs_cache", None)
            applied.append(f"cvmfs.cache.lustre_root={cache}")
    # IRI endpoint, API version and the resources jobs use, for the facility status check (ferret.facility)
    iri, remote = gs.get("iri") or {}, gs.get("remote") or {}
    version, version_from = iri_api_version(iri, gs.get("facility"))
    applied.append(f"status.api_version={version} ({version_from})")
    site["_globusiri"]["iri"] = {
        "base_url": (iri.get("base_url") or "").rstrip("/") or None,
        "api_version": version, "api_version_from": version_from,
        "resources": {role: rid for role, rid in (("compute", iri.get("resource_id")),
                                                  ("work_dir", remote.get("work_dir_resource_id")),
                                                  ("log_dir", remote.get("log_dir_resource_id"))) if rid},
    }
    if gs.get("unsupported_resource_fields") is not None:
        site["_globusiri"]["unsupported_resource_fields"] = gs["unsupported_resource_fields"]
    return site


def iri_api_version(iri: dict, facility: str | None) -> tuple[str, str]:
    """(IRI API version, where it came from) the way GlobusIRI decides it: iri.api_version in its
    sites.yaml, else GlobusIRI's default for the facility, else v1 (a GlobusIRI before v2 support)."""
    if iri.get("api_version"):
        return str(iri["api_version"]).lower(), "iri.api_version"
    try:
        from globusiri.config import DEFAULT_IRI_API_VERSION
    except ImportError:                  # GlobusIRI not importable here, or from before IRI v2
        return IRI_API_VERSION_BEFORE_V2, "no iri.api_version; GlobusIRI without IRI v2 support"
    version = DEFAULT_IRI_API_VERSION.get(str(facility or "").lower())
    if version:
        return version, f"GlobusIRI's default for facility {facility}"
    return IRI_API_VERSION_BEFORE_V2, f"no iri.api_version and no GlobusIRI default for facility {facility!r}"


def load(name: str, *, path: str | None = None, overlays: list[str | Path] | None = None,
         globusiri_sites: str | None = None, use_globusiri: bool = True) -> dict:
    """One call for other projects: the assembled profile with the GlobusIRI config applied."""
    site = load_site(name, path, overlays)
    return apply_globusiri_sites(site, globusiri_sites_path(globusiri_sites)) if use_globusiri else site
