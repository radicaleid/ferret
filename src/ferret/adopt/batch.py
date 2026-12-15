"""Ready-made, site-specific batch scripts for plain scripts, and how a script is classified.

A plain script (no sbatch/qsub calls, no #SBATCH/#PBS lines) is the job itself: it is never run on
this machine. `ferret adopt` submits it through the site's batch script instead, as
`sbatch|qsub <batch script> <your script> [args]`. The batch script is rendered from the site
profile and the environment presets (templates/adopt_batch.sh.j2): scheduler defaults, network
settings, the presets' environment (e.g. `setupATLAS` from the atlas preset), /cvmfs access, and an
optional container per job (FERRET_CONTAINER).
"""
from __future__ import annotations

import re
import shlex
from pathlib import Path

from .. import __version__
from ..jobscript import RESULTS_ALWAYS_EXCLUDED, SCRATCH_DIR, TASK_SEP
from .options import has_directives

SUFFIX = {"slurm": "sbatch", "pbs": "qsub"}
# where the tasks' TMPDIR goes when the job's own is missing or not seen inside a container (site
# profile: software.tmpdir; shell syntax allowed). Each task gets a folder of its own under it.
DEFAULT_TMPDIR = "/tmp/ferret-${USER:-$(id -un)}"
from ..cvmfs_config import (
    FERRET_MOUNT,  # noqa: E402,F401  (cvmfs.mount: Ferret runs cvmfsexec itself)
)

# The variables a site's network.proxy goes into (site profile: network.proxy_vars)
DEFAULT_PROXY_VARS = ["HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ftp_proxy"]
# a scheduler submission on a line that is not a comment: sbatch ..., $(qsub ...), ...; sbatch ...
_SUBMITS = re.compile(r"(?<![\w./-])(sbatch|qsub)(?![\w.-])")


def classify(script: str | Path) -> str:
    """direct  - a batch script (#SBATCH/#PBS lines): read, not run;
       capture - a driver that calls sbatch/qsub: run here with stand-ins;
       payload - anything else: the job itself, wrapped in the site's batch script, not run here."""
    text = Path(script).expanduser().read_text(errors="replace")
    if has_directives(text):
        return "direct"
    code = "\n".join(line.split("#", 1)[0] if not line.lstrip().startswith("#!") else ""
                     for line in text.splitlines())
    return "capture" if _SUBMITS.search(code) else "payload"


def file_name(site: dict) -> str:
    return f"ferret_{site.get('profile', 'site')}.{SUFFIX.get(site.get('scheduler', 'pbs'), 'sh')}"


def render(site: dict, presets: list[str] | None = None, outputs: dict | None = None) -> str:
    """The batch script text for a site profile, the chosen environment presets and the run's
    outputs (ferret.outputs: Ferret's log lines, mount diagnostics, the container record). Nothing
    site-specific is written here: it all comes from the profile and the presets."""
    from .. import outputs as O
    from .. import presets as P
    out = outputs if outputs is not None else O.resolve()
    debug = bool(out.get("log.mount_debug"))
    from ..templating import env as _env
    sched = site.get("scheduler", "pbs")
    batch, sw, net = site.get("batch") or {}, site.get("software") or {}, site.get("network") or {}
    res = dict(batch.get("resources") or {})
    pre = P.load(P.names_for(site, presets), site)
    default_container, why = container_default(site, pre)
    alrb = alrb_settings(site, pre)
    from .. import cvmfs_config as C
    cv = C.resolve(site)                              # the cvmfs: block (mount, cache mode, default.local)
    return _env().get_template("adopt_batch.sh.j2").render(
        sched=sched, site_name=site.get("name", site.get("profile")), version=__version__,
        queue=site.get("default_queue"),               # none: no queue directive, the scheduler's default
        cores=res.get("n_core_per_node"),
        extra_directives={k: v for k, v in res.items() if k == "constraint"},
        system=batch.get("system"),
        attrs=dict(batch.get("custom_attributes") or {}),
        proxy=net.get("proxy") if net.get("proxy_env", "host") != "none" else None,
        proxy_vars=list(net.get("proxy_vars") or DEFAULT_PROXY_VARS),
        preset_names=pre["names"], preset_env=pre["env"], login_env=pre["login_env"],
        container_aliases=pre["containers"],
        default_container=default_container, container_why=why,
        alrb=alrb, alrb_env_names=sorted(pre["env"]),
        alrb_options=" ".join(shlex.quote(str(o)) for o in (alrb or {}).get("options") or []),
        binds=list(sw.get("container_binds") or []),
        apptainer_paths=list(sw.get("apptainer_paths") or []),
        module_sets=list(sw.get("host_module_sets") or []),
        # /cvmfs on the node? (else cvmfsexec); cvmfs.mount none: not looked for, the job runs without it
        cvmfs_probe=(cv["probe"] or pre["cvmfs_probe"]) if cv["mounting"] else None,
        # what the presets need on the node (the site's probe path wins when a preset needs one)
        native_probe=(cv["probe"] or pre["cvmfs_probe"]) if pre["cvmfs_probe"] and cv["mounting"] else None,
        no_cvmfs=not cv["mounting"],
        cvmfsexec_exe=cv["exe"], cvmfsexec_name=cv["exe_name"], mount_cvmfs=cv["mount"],
        # cvmfs.mount: ferret = Ferret runs the self-extracting cvmfsexec with its own default.local lines
        ferret_mount=str(cv["mount"] or "") == FERRET_MOUNT,
        cvmfs_repos=cv["repos"], mount_env=cv["mount_env"],
        cache=cv["cache"], alien=cv["alien"], local_lines=C.local_lines(cv), repo_lines=C.repo_lines(cv),
        lease_dir=C.LEASE_DIR,                          # alien.lease: <cache>/.ferret/users/<run>.node<N>
        task_mount_retries=cv["task_mount_retries"],
        mount_timeout_s=cv["mount_timeout_s"],           # a mount try that hasn't started the script is stopped
        ram_plugin=C.RAM_PLUGIN,                        # cvmfs.cache.memory: the plugin in cvmfsexec's dist/
        # after a failed cvmfsexec mount: how to try again, and the CVMFS servers to check from the node
        # (the diagnostic ones only with log.mount_debug: the bash -x try, logs, server checks)
        mount_retries=[r for r in cv["mount_retries"] if r in MOUNT_RETRIES
                       and (debug or r not in DIAGNOSTIC_RETRIES)],
        probe_urls=cv["probe_urls"] if debug else [],
        # outputs log.cvmfs_server (level full): ask the pinned server (cvmfs.server_url) for each
        # repository before mounting, through the CVMFS proxy, so the log shows whether it serves them
        # asked inside the container by Ferret's own mount script (a site mount script is its own)
        server_check=bool(out.get("log.cvmfs_server")) and bool(cv["server_url"]) and str(cv["mount"] or "") == FERRET_MOUNT,
        server_url=cv["server_url"], server_proxy=cv["http_proxy"],
        mount_debug=debug,
        record_container=bool(out.get("record.container")),
        # several nodes: the IRI starts this script once (batch.script_runs once), so it starts one
        # leader per node; each leader starts its node's tasks inside the container (jobscript.TASK_SEP)
        launch=sw.get("launch_nodes") if batch.get("script_runs", "once") == "once" else None,
        launcher=(sw.get("launcher") or str(sw.get("launch_nodes") or "").split(" ")[0] or "mpiexec"),
        task_sep=TASK_SEP,
        # several tasks: each in a folder of its own (outputs: tasks.dir), or all in one; the
        # folder, number width, work folder, log and links come from outputs.yaml `tasks:`, and the
        # folder, width and log can be changed per job (--output tasks.folder=inst_ tasks.width=3)
        task_own_dir=out.get("tasks.dir", "own") == "own",
        tasks=O.task_settings(out=out),
        scratch_dir=SCRATCH_DIR,
        # Ferret's and GlobusIRI's own files in the job folder (not a sign a task's script wrote there)
        own_file_names=[p for p in RESULTS_ALWAYS_EXCLUDED if "/" not in p],
        tmpdir=sw.get("tmpdir") or DEFAULT_TMPDIR,      # when the job's TMPDIR is not usable in a container
        job_cgroup=sw.get("job_cgroup"),                # the job's memory cgroup on a node (record.nodes)
        launch_paths=list(sw.get("launch_paths") or []),
        launch_module_sets=list(sw.get("launch_module_sets") or []),
        record_nodes=bool(out.get("record.nodes")),
        record_usage=bool(out.get("record.usage")),
        log_ferret=bool(out.get("log.ferret")),
        interpreters=interpreters(site))


# How a script without a #! line starts, by extension (site profile: software.interpreters adds or
# replaces entries); anything else runs under bash.
INTERPRETERS = {".py": "python3", ".pl": "perl", ".R": "Rscript", ".rb": "ruby", ".jl": "julia"}


def interpreters(site: dict) -> dict:
    return {**INTERPRETERS, **((site.get("software") or {}).get("interpreters") or {})}


def describe_interpreter(script: str | Path, site: dict, env: dict) -> str:
    """For `adopt show`: how the site batch script will start this script (same rules as the script)."""
    if env.get("FERRET_INTERPRETER"):
        return f"{env['FERRET_INTERPRETER']} (--interpreter)"
    try:
        first = Path(script).read_text(errors="replace").splitlines()[0] if Path(script).stat().st_size else ""
    except (OSError, IndexError):
        first = ""
    if first.startswith("#!"):
        return f"its #! line: {first[2:].strip()}"
    ext = Path(script).suffix
    cmd = interpreters(site).get(ext)
    return f"{cmd} (no #! line; {ext} file)" if cmd else "bash (no #! line)"


# Ways to try a failed cvmfsexec mount again (site profile: software.cvmfs_mount_retries):
#   login        the same command from a login shell (bash -l: the person's modules and environment)
#   clean_proxy  an empty environment except HOME, USER, PATH and the proxy variables
#   clean_debug  as clean_proxy, with the mount script traced (bash -x) into cvmfs_mount_debug.<rank>.log
MOUNT_RETRIES = ("login", "clean_proxy", "clean_debug")
DIAGNOSTIC_RETRIES = ("clean_debug",)    # tries that exist to collect logs (outputs: log.mount_debug)


def container_default(site: dict, pre: dict) -> tuple[str, str]:
    """(image the site batch script uses unless FERRET_CONTAINER says otherwise, why).
    '' = run on the node. A site without /cvmfs on its nodes (Crux: cvmfsexec) always needs its image;
    a preset that requires a container (atlas) gets its image (el9) everywhere else."""
    from ..cvmfs_config import resolve
    sw = site.get("software") or {}
    if resolve(site)["exe"]:
        return sw.get("image") or "", "/cvmfs comes from cvmfsexec inside it"
    need = pre.get("container") or {}
    if need.get("required"):
        return need.get("image") or sw.get("image") or "", f"preset {', '.join(pre['names'])} needs a container"
    return "", ""


def alrb_settings(site: dict, pre: dict) -> dict | None:
    """The site's software.alrb_container when the presets enter containers through ALRB, else None
    (then `apptainer exec`)."""
    alrb = (site.get("software") or {}).get("alrb_container")
    if not alrb or (pre.get("container") or {}).get("enter") != "alrb":
        return None
    return {"setup_script": alrb.get("setup_script"), "tmpdir": alrb.get("tmpdir"),
            "swtype": alrb.get("swtype") or "apptainer", "mounts": list(alrb.get("mounts") or []),
            "implicit_mounts": list(alrb.get("implicit_mounts") or []),
            "options": list(alrb.get("options") or []), "pass_env": list(alrb.get("pass_env") or [])}


def describe_container(site: dict, presets: list[str] | None, env: dict) -> str | None:
    """One line for `adopt show`: where the site batch script runs the script, after the job's
    FERRET_CONTAINER* settings (--container, --swtype)."""
    from .. import presets as P
    pre = P.load(P.names_for(site, presets), site)
    default, why = container_default(site, pre)
    image = env.get("FERRET_CONTAINER", default)
    if not image or image == "none":
        return "none (runs on the node)"
    alrb = alrb_settings(site, pre)
    if alrb and env.get("FERRET_CONTAINER_ENTER", "alrb") == "alrb":
        mounts = env.get("FERRET_CONTAINER_BINDS", ",".join(alrb["mounts"]))
        how = (f"via ALRB: setupATLAS -c {image} --swtype {env.get('FERRET_CONTAINER_SWTYPE', alrb['swtype'])}"
               + "".join(f" -m {m}" for m in mounts.split(",") if m)
               + (f" (it mounts {', '.join(alrb['implicit_mounts'])} itself)" if alrb["implicit_mounts"] else ""))
    else:
        how = f"{image} (apptainer exec)"
    how += f"  [default: {why}]" if image == default and why else ""
    return how


def load(site: dict, path: str | Path | None = None, presets: list[str] | None = None,
         outputs: dict | None = None) -> tuple[str, str]:
    """(name, text): your own batch script (--batch FILE), else the site's rendered one."""
    if path:
        p = Path(path).expanduser()
        if not has_directives(p.read_text(errors="replace")):
            raise ValueError(f"--batch {p}: no #SBATCH or #PBS lines")
        return p.name, p.read_text()
    return file_name(site), render(site, presets, outputs)
