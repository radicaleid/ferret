"""One captured submission -> one GlobusIRI job, built from GlobusIRI's own pieces.

    Request      what the submission asked the scheduler for (command line over #SBATCH/#PBS lines)
    Placement    where the local paths it names are on the facility (--map, --upload)
    Container    optional: run the batch script inside an image (--container); off by default,
                 since a script that needs a container usually starts its own
    build()      -> the GlobusIRI job dict: template_file shell_job_template.sh (GlobusIRI's generic
                    job script) whose template_vars.command runs the batch script unchanged; the
                    batch script and any uploads travel as GlobusIRI `inputs` (archive_inputs)

The batch script is always uploaded and started from the run directory, like sbatch/qsub copy it
to a spool directory; it starts in the submit directory (Slurm) or wherever the IRI starts it (PBS),
with SLURM_SUBMIT_DIR / PBS_O_WORKDIR pointing at the submit directory when it exists there.
"""
from __future__ import annotations

import math
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

from .capture import Call
from ..timeutil import parse_duration
from .options import (directive_tokens, first_int, parse_pbs, parse_slurm, parse_var_list, pbs_minutes,
                      pbs_runs_command, pbs_select, slurm_minutes)

RUN_DIR_VAR = "FERRET_RUN_DIR"             # the GlobusIRI run directory, inside the job
_RUN_DIR_TOKEN = "\x00RUN_DIR\x00"           # marks it in mapped strings until they are quoted
BUNDLE = "@bundle/"                          # inputs written into the bundle when it is rendered
SRUN_STANDIN = "ferret_srun_standin.sh"
# warned when neither the submission nor --set gives a walltime (adopt.plan drops it after --set)
NO_TIME_LIMIT = "no time limit in the submission; using 30 min (set --set resources.walltime=...)"
STDIN_SCRIPT = "ferret_stdin_job.sh"
# resource keys the submission decides; the site profile adds the others (e.g. constraint: cpu)
LAYOUT_KEYS = ("project", "queue", "n_node", "n_process_per_node", "n_core_per_node", "duration")
CONTAINER_TOOLS = ("apptainer", "singularity", "shifter", "podman-hpc", "podman", "docker", "charliecloud")


class AdoptError(ValueError):
    """The submission cannot be translated for this site (the CLI prints it, exit 2)."""


# ======================================================================== what was asked for

@dataclass
class Request:
    scheduler: str                             # slurm | pbs
    n_node: int = 1
    n_process_per_node: int = 1
    n_core_per_node: int | None = None
    queue: str | None = None
    minutes: int | None = None
    account: str | None = None
    constraint: str | None = None
    custom_attributes: dict = field(default_factory=dict)
    job_name: str | None = None
    script_name: str | None = None             # batch script (uploaded under this name)
    script_path: str | None = None             # local file, or None when it came on stdin
    script_text: str = ""
    wrap: str | None = None                    # sbatch --wrap / qsub -- command, instead of a script
    args: list[str] = field(default_factory=list)
    submit_dir: str = ""
    chdir: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)    # field -> "command line" | "#SBATCH" | ...
    notes: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    container: str | None = None               # where the site batch script runs the script (for people)
    interpreter: str | None = None             # how it starts the script (for people)
    setup_files: dict = field(default_factory=dict)  # --setup-script copies to send: {input name: path}
    command_context: dict = field(default_factory=dict)  # what write_command() needs (build() fills it)
    stop: dict | None = None                   # early_stop.plan(): when and how the tasks are stopped
    payload_exit: dict | None = None           # payload_exit.resolve(): the script's exit code, kept or only recorded
    tasks_per_node: int | None = None          # tasks per node when the IRI is asked for one leader per node


def _script(call: Call, rest: list[str]) -> tuple[str | None, str | None, str, list[str]]:
    """(name, local path, text, args) of the batch script a submission names (or pipes in)."""
    if call.batch:                                # site batch script running a plain script
        name, text = call.batch
        return name, None, text, rest
    if rest:
        path = Path(call.cwd, rest[0]).expanduser()
        if not path.is_file():
            raise AdoptError(f"{call.tool} #{call.index}: batch script {path} not found")
        return path.name, str(path.resolve()), path.read_text(errors="replace"), rest[1:]
    if call.stdin.strip():
        return STDIN_SCRIPT, None, call.stdin, []
    raise AdoptError(f"{call.tool} #{call.index}: no batch script and no --wrap")


def _merged(cli: dict, directives: dict, label: str) -> tuple[dict, dict]:
    """Command line over directives, as the schedulers do; remember where each value came from."""
    opts = {**directives, **cli}
    sources = {k: ("the command line" if k in cli else f"{label} lines") for k in opts}
    return opts, sources


def slurm_request(call: Call) -> Request:
    cli, rest = parse_slurm(call.argv)
    req = Request("slurm", submit_dir=call.cwd)
    if cli.get("wrap"):
        req.wrap, text = str(cli["wrap"]), ""
    else:
        req.script_name, req.script_path, text, req.args = _script(call, rest)
    req.script_text = text
    directives = parse_slurm(directive_tokens(text, "#SBATCH"))[0] if text else {}
    o, req.sources = _merged(cli, directives, "#SBATCH")

    nodes, ntasks = first_int(o.get("nodes", "")), first_int(o.get("ntasks", ""))
    tpn, cpt = first_int(o.get("ntasks_per_node", "")), first_int(o.get("cpus_per_task", ""))
    if tpn is None:
        tpn = math.ceil(ntasks / nodes) if ntasks and nodes else (ntasks or 1)
    if nodes is None:
        nodes = math.ceil(ntasks / tpn) if ntasks else 1
    if ntasks and nodes * tpn != ntasks:
        req.warnings.append(f"--ntasks {ntasks} is not nodes x tasks-per-node ({nodes} x {tpn}); "
                            f"the IRI starts {nodes * tpn} tasks")
    req.n_node, req.n_process_per_node = nodes, tpn
    req.n_core_per_node = tpn * cpt if cpt else None
    req.queue = o.get("qos") or None
    req.minutes = slurm_minutes(o["time"]) if o.get("time") else None
    req.account, req.constraint, req.job_name = o.get("account"), o.get("constraint"), o.get("job_name")
    req.chdir = o.get("chdir")
    req.env = slurm_export(str(o.get("export", "ALL")), call.env, req)

    if o.get("partition"):
        req.warnings.append(f"partition {o['partition']} not translated (set resources keys with --set)")
    for key, what in (("output", "stdout file"), ("error", "stderr file")):
        if o.get(key):
            req.notes.append(f"{what} {o[key]} replaced by GlobusIRI's stdout/stderr stage-out")
    for key in ("mail_type", "mail_user", "module", "parsable"):
        if o.get(key):
            req.notes.append(f"--{key.replace('_', '-')} dropped")
    for key in ("mem", "mem_per_cpu", "gpus", "gpus_per_node", "gpus_per_task", "gres", "dependency"):
        if o.get(key):
            req.warnings.append(f"--{key.replace('_', '-')}={o[key]} not translated "
                                "(add it with --set resources.<key>=... if the site supports it)")
    if o.get("array"):
        req.warnings.append(f"--array={o['array']}: job arrays are not translated; one job runs "
                            "(SLURM_ARRAY_TASK_ID is unset)")
    if o.get("image"):
        req.warnings.append(f"--image={o['image']} (Shifter) is not available through the IRI; "
                            "use --container to run the batch script in an image")
    return req


def slurm_export(spec: str, captured: dict[str, str], req: Request) -> dict[str, str]:
    """sbatch --export: ALL (default) = what the script exported; NONE; or a list (ALL,A=1 / A,B=2)."""
    items = parse_var_list(spec)
    head = items[0][0].upper() if items else "ALL"
    env = dict(captured) if head == "ALL" else {}
    for name, value in items:
        if name.upper() in ("ALL", "NONE", "NIL"):
            continue
        if value is None and name not in captured:
            req.warnings.append(f"--export {name}: not set by the script, so its value here is unknown")
            continue
        env[name] = captured[name] if value is None else value
    return env


def pbs_request(call: Call) -> Request:
    cli, rest = parse_pbs(call.argv)
    req = Request("pbs", submit_dir=call.cwd)
    if not call.batch and pbs_runs_command(call.argv):    # qsub -- COMMAND (a plain script's own -- is an argument)
        req.wrap, text = shlex.join(rest), ""
    else:
        req.script_name, req.script_path, text, req.args = _script(call, rest)
        if req.args and not call.batch:
            req.warnings.append("qsub passes no arguments to a batch script; the extra words are kept")
    req.script_text = text
    directives = parse_pbs(directive_tokens(text, "#PBS"))[0] if text else {"resources": {}}
    resources = {**directives.pop("resources"), **cli.pop("resources")}
    o, req.sources = _merged(cli, directives, "#PBS")

    sel = pbs_select(resources.pop("select", "1"))
    req.n_node = int(sel.get("nodes", 1))
    req.n_process_per_node = int(sel.get("mpiprocs", 1))
    req.n_core_per_node = int(sel["ncpus"]) if str(sel.get("ncpus", "")).isdigit() else None
    req.minutes = pbs_minutes(resources.pop("walltime")) if resources.get("walltime") else None
    for k, v in resources.items():                 # filesystems, place, ... go to the IRI as-is
        req.custom_attributes[k] = v
    req.queue, req.account, req.job_name = o.get("queue"), o.get("account"), o.get("job_name")
    env = dict(call.env) if o.get("export_all") else {}
    for name, value in parse_var_list(str(o.get("variables", ""))) if o.get("variables") else []:
        env[name] = call.env.get(name, "") if value is None else value
    req.env = env
    for key, flag in (("output", "-o"), ("error", "-e"), ("join", "-j")):
        if o.get(key):
            req.notes.append(f"{flag} {o[key]} replaced by GlobusIRI's stdout/stderr stage-out")
    if o.get("array"):
        req.warnings.append(f"-J {o['array']}: job arrays are not translated; one job runs")
    return req


def request_for(call: Call) -> Request:
    return slurm_request(call) if call.tool == "sbatch" else pbs_request(call)


# ======================================================================== where paths go

@dataclass
class Placement:
    """--map LOCAL=REMOTE (a copy that already exists on the facility) and --upload DIR (sent with
    the job; DIR becomes the run directory). Without either, paths are used as they are."""
    maps: list[tuple[str, str]] = field(default_factory=list)
    upload_dir: Path | None = None
    files: dict[str, str] = field(default_factory=dict)      # single files sent: local path -> name

    def _rules(self) -> list[tuple[str, str]]:
        rules = list(self.maps)
        if self.upload_dir:
            rules.append((str(self.upload_dir), _RUN_DIR_TOKEN))
        rules += [(path, f"{_RUN_DIR_TOKEN}/{name}") for path, name in self.files.items()]
        return sorted(rules, key=lambda r: -len(r[0]))          # longest prefix first

    def apply(self, text: str) -> str:
        for local, remote in self._rules():
            text = re.sub(re.escape(local.rstrip("/")) + r"(?=[/:\s\"']|$)", lambda _m: remote, text)  # noqa: B023 (called at once)
        return text

    def local_refs(self, texts: list[str], roots: list[str]) -> list[str]:
        """Paths under `roots` that remain unmapped (the job may not find them on the facility)."""
        found = set()
        for t in texts:
            for root in roots:
                if root and re.search(re.escape(root.rstrip("/")) + r"(?=[/:\s\"']|$)", t):
                    found.add(root)
        return sorted(found)


def sh_word(text: str) -> str:
    """Quote for bash; the run-directory marker becomes "$FERRET_RUN_DIR" (expanded in the job)."""
    if text == "":
        return "''"
    parts = text.split(_RUN_DIR_TOKEN)
    return f'"${RUN_DIR_VAR}"'.join(shlex.quote(p) if p else "" for p in parts)


def upload_files(upload_dir: Path, warnings: list[str]) -> dict[str, str]:
    """Top-level files of the upload directory (GlobusIRI inputs keep flat names)."""
    files, skipped = {}, []
    for f in sorted(upload_dir.iterdir()):
        if f.name.startswith("."):
            continue
        if f.is_file():
            files[f.name] = str(f)
        elif f.is_dir():
            skipped.append(f.name + "/")
    if skipped:
        warnings.append(f"--upload sends top-level files only; not sent: {', '.join(skipped)}")
    return files


# ======================================================================== optional container

@dataclass
class Container:
    """Run the batch script in an image. Off unless --container is given: many jobs need none, and
    jobs that do usually start their own (with the image they need) inside the script."""
    image: str                                 # "none" = no container (also for the atlas preset)
    binds: list[str] = field(default_factory=list)
    exe: str | None = None                     # apptainer/singularity; else the site's apptainer_paths, PATH
    swtype: str | None = None                  # ALRB --swtype (site batch script with ALRB only)
    setup: list = field(default_factory=list)  # SetupStep / str: before the script, inside (site batch script)
    interpreter: str | None = None             # how the site batch script starts the script ("python3 -u")


def _container_lines(c: Container, site: dict, placement: Placement, bin_var: str | None) -> tuple[list[str], str]:
    """Shell lines that find apptainer, and the prefix that runs a command in the image."""
    lines = ["# ---- container (ferret adopt --container) ----"]
    if c.exe:
        lines.append(f"FERRET_APPTAINER={shlex.quote(c.exe)}")
    else:
        paths = (site.get("software") or {}).get("apptainer_paths") or []
        lines += ['FERRET_APPTAINER=""',
                  f"for d in {' '.join(shlex.quote(p) for p in paths)}; do" if paths else "for d in; do",
                  '    [ -x "$d/apptainer" ] && FERRET_APPTAINER="$d/apptainer" && break',
                  "done",
                  '[ -n "$FERRET_APPTAINER" ] || FERRET_APPTAINER="$(command -v apptainer || command -v singularity || true)"']
    lines.append('[ -n "$FERRET_APPTAINER" ] || { ferret_log "no apptainer/singularity found"; exit 2; }')
    if bin_var:                                  # the srun stand-in must stay first on PATH inside
        lines.append(f'export APPTAINERENV_PREPEND_PATH="${bin_var}"')
    binds = [f'-B "${RUN_DIR_VAR}"'] + [f"-B {sh_word(placement.apply(b))}" for b in c.binds]
    return lines, f'"$FERRET_APPTAINER" exec {" ".join(binds)} {sh_word(c.image)} '


# ======================================================================== the job

def interpreter(script_text: str) -> list[str]:
    """The batch script's #! line (Slurm requires one); bash if it has none."""
    first = script_text.splitlines()[0] if script_text else ""
    return shlex.split(first[2:]) if first.startswith("#!") else ["bash"]


def write_command(job: dict, req: Request, cpus_per_task: int | None = None) -> None:
    """Write the job's command again, now that --set and the queue's defaults have settled its
    resources: the site batch script reads the final layout from it (tasks per node, CPUs per task)."""
    from .. import early_stop
    ctx = req.command_context
    # Ferret's batch script stops the tasks before the walltime ends (defaults.yaml walltime_stop)
    walltime_s = parse_duration(job["resources"].get("duration"), bare="m")
    req.stop = early_stop.plan(walltime_s, ctx.get("stop")) if ctx["call"].batch else None
    job["template_vars"]["command"] = command_text(req, ctx["call"], ctx["site"], ctx["placement"],
                                                   ctx["container"], ctx["inputs"], ctx["outputs"],
                                                   ctx["results"], layout=job["resources"],
                                                   cpus_per_task=cpus_per_task,
                                                   stop_lines=early_stop.export_lines(req.stop, walltime_s))


def site_launches_nodes(site: dict) -> bool:
    """Whether Ferret's site batch script starts the node leaders itself: the IRI runs it once
    (batch.script_runs once, Crux) and the profile says how (software.launch_nodes)."""
    return (site.get("batch") or {}).get("script_runs", "once") == "once" and \
        bool((site.get("software") or {}).get("launch_nodes"))


def leaders_from_iri(site: dict, req: Request, call: Call) -> bool:
    """Whether the IRI starts one copy of Ferret's site batch script per process (NERSC: srun), so
    the job asks it for one process per node: the node leader, which starts the node's tasks."""
    return bool(call.batch) and runs_per_task(site, req)


def task_layout(res: dict) -> tuple[int, int]:
    """(nodes, tasks per node) from a job's GlobusIRI resources."""
    return int(res.get("n_node") or 1), int(res.get("n_process_per_node") or 1)


def describe_tasks(site: dict, req: Request, res: dict, cpus_per_task: int | None) -> str | None:
    """For `adopt show`: how the tasks of a plain script are started; None for a single task.
    `res`: the resources before one_leader_per_node() (the tasks the person asked for)."""
    nodes, per_node = task_layout(res)
    if nodes * per_node == 1:
        return None
    count = f"{nodes * per_node} copies of the script ({per_node} per node on {nodes} node(s))"
    pinned = f", {cpus_per_task} CPUs each (taskset)" if cpus_per_task and per_node > 1 else ""
    where = "on the node" if req.env.get("FERRET_CONTAINER") == "none" else "inside its one container"
    inside = f"each node's tasks start side by side {where}{pinned}; FERRET_TASK 0..{nodes * per_node - 1}"
    if nodes == 1:
        return f"{count}: {inside}"
    if runs_per_task(site, req):
        return f"{count}: one node leader per node, started by the facility's IRI (srun); {inside}"
    if site_launches_nodes(site):
        return f"{count}: one node leader per node, started by the site batch script " \
               f"({site['software']['launch_nodes']}); {inside}"
    return f"{count} requested, but this site starts the script once and has no software.launch_nodes: " \
           "only the first node's tasks run"


def one_leader_per_node(job: dict, req: Request, call: Call, site: dict) -> None:
    """Where the IRI starts the batch script once per process, ask it for one per node (the leader
    starts the node's tasks; the command already holds the tasks per node: write_command())."""
    res = job["resources"]
    if leaders_from_iri(site, req, call) and int(res.get("n_process_per_node") or 1) > 1:
        req.tasks_per_node = int(res["n_process_per_node"])
        res["n_process_per_node"] = 1


def runs_per_task(site: dict, req: Request) -> bool:
    """Whether the site's IRI starts the job script once per task (NERSC: srun), not once."""
    return req.scheduler == "slurm" and (site.get("batch") or {}).get("script_runs") == "per_node"


def command_text(req: Request, call: Call, site: dict, placement: Placement,
                 container: Container | None, inputs: dict[str, str], outputs: dict,
                 results: dict | None = None, layout: dict | None = None,
                 cpus_per_task: int | None = None, stop_lines: list[str] | None = None) -> str:
    """template_vars.command for GlobusIRI's shell_job_template.sh (runs in the run directory).
    `outputs` (ferret.outputs.resolve()): stamping, Ferret's lines, record, scratch; `results`
    (jobscript.results_settings): pack what the job wrote into results.tgz at the end."""
    from .. import outputs as O
    record, label = bool(O.record_parts(outputs)), bool(outputs.get("log.stamp"))
    p = placement.apply
    per_task = runs_per_task(site, req) and not call.batch     # the site batch script has no srun
    from ..jobscript import (SCRATCH_VAR, TASK_LABEL_RE, finish_lines, header_lines, job_start_lines,
                             results_before_lines, run_labelled, term_lines, utc_now)
    written_at = utc_now()
    lines = [*header_lines(written_at),
             f"# ferret adopt: {call.tool} #{call.index} from {call.cwd}; the batch script runs unchanged",
             "set +eu                                  # the batch script decides its own shell options"]
    lines += job_start_lines([req.script_name] if req.script_name else sorted(inputs)[:1],
                             (site.get("storage") or {}).get("work_root"), label, written_at,
                             log_ferret=bool(outputs.get("log.ferret")))
    if call.batch and layout:                     # Ferret's site batch script starts the tasks from these
        nodes, per_node = task_layout(layout)
        lines.append("# ---- the job's layout, for the site batch script (Ferret's resource names) ----")
        lines.append(f"export FERRET_N_NODE={nodes} FERRET_N_TASK_PER_NODE={per_node} FERRET_N_TASK={nodes * per_node}"
                     + (f" FERRET_N_CPU_PER_TASK={int(cpus_per_task)}" if cpus_per_task else ""))
        # this copy's node: one copy per node where the IRI starts them (Slurm), else the first node
        lines.append('export FERRET_NODE="${SLURM_NODEID:-0}"')
        if nodes * per_node > 1:
            # the task starter prefixes each line with its task: the stamping filter reads it (ferret_label.pl)
            lines.append(f"export FERRET_LABEL_RANK_RE={shlex.quote(TASK_LABEL_RE)}")
    if req.env:
        lines.append("# ---- environment the submission exported ----")
        lines += [f"export {k}={sh_word(p(v))}" for k, v in sorted(req.env.items())]
    submit_dir = sh_word(p(req.submit_dir))
    submit_var = "SLURM_SUBMIT_DIR" if req.scheduler == "slurm" else "PBS_O_WORKDIR"
    if not call.batch:                            # a plain script has no submit directory of its own
        lines.append(f"[ -d {submit_dir} ] && export {submit_var}={submit_dir}")
    bin_var = None
    if per_task:
        bin_var = "FERRET_BIN"
        inputs[SRUN_STANDIN] = BUNDLE + SRUN_STANDIN
        lines += ["# ---- the IRI already runs one copy per task: srun in the batch script just runs its command ----",
                  f'FERRET_BIN="${SCRATCH_VAR}/bin.${{SLURM_PROCID:-0}}"',
                  f'mkdir -p "$FERRET_BIN" && cp "${RUN_DIR_VAR}/{SRUN_STANDIN}" "$FERRET_BIN/srun" && chmod +x "$FERRET_BIN/srun"',
                  'export PATH="$FERRET_BIN:$PATH"']
    prefix = ""
    if container:
        c_lines, prefix = _container_lines(container, site, placement, bin_var)
        lines += c_lines
    if req.scheduler == "slurm" and not call.batch:   # sbatch starts the script in the submit dir (or -D)
        start = sh_word(p(req.chdir)) if req.chdir else submit_dir
        lines.append(f'cd {start} 2>/dev/null || ferret_log "{req.chdir or req.submit_dir} not on this '
                     f'machine: the batch script starts in ${RUN_DIR_VAR}"')
    if record:
        from .. import record as R
        lines += R.before_lines()
    if results:
        lines += results_before_lines()
    lines += term_lines()
    lines += stop_lines or []                  # when the task starters stop the tasks (early_stop)
    lines.append("# ---- the job ----")
    if req.wrap:
        run = f"{prefix}/bin/sh -c {sh_word(p(req.wrap))}"
    else:
        interp = " ".join(shlex.quote(w) for w in interpreter(req.script_text))
        run = f'{prefix}{interp} "${RUN_DIR_VAR}/{req.script_name}"' + \
              "".join(" " + sh_word(p(a)) for a in req.args)
    lines += ['ferret_log "start: ' + run.replace('"', '\\"').replace("$", "\\$")[:300] + '"']
    lines += run_labelled(run)
    lines.append('ferret_log "batch script exit code $rc"')
    lines += finish_lines(site, results, sorted(inputs), record, keep=str(outputs.get("scratch.keep")))
    lines.append("exit $rc")
    return "\n".join(lines) + "\n"


def check_site(req: Request, call: Call, site: dict) -> None:
    sched = site.get("scheduler", "pbs")
    if sched != req.scheduler:
        raise AdoptError(f"{call.tool} #{call.index} is a {req.scheduler} submission, but site "
                         f"{site.get('profile', site.get('name'))} uses {sched}; pick the matching --site")


def review(req: Request, call: Call, site: dict, placement: Placement, container: Container | None) -> None:
    """Notes and warnings a person should read before submitting."""
    texts = list(req.args) + list(req.env.values()) + ([req.wrap] if req.wrap else [])
    if call.batch:
        req.notes.append(f"plain script: submitted through {req.script_name} (not run on this machine)")
        if placement.files and not placement.upload_dir and not placement.maps:
            req.notes.append("only the script itself is sent; --upload sends its directory, --map uses a copy "
                             "on the facility")
        texts = list(req.env.values())
    elif not placement.maps and not placement.upload_dir:
        roots = sorted({str(Path(call.cwd))} | ({str(Path(req.script_path).parent)} if req.script_path else set()))
        refs = placement.local_refs(texts + [req.submit_dir], roots)
        if refs:
            req.warnings.append(f"uses {', '.join(refs)} as on this machine; add --map {refs[0]}=<path on "
                                "the facility> or --upload if it is not there")
    names_container = any(t in " ".join(texts + [req.script_text]) for t in CONTAINER_TOOLS)
    if container and names_container:
        req.warnings.append("the job already starts a container itself; --container nests one more")
    if runs_per_task(site, req) and req.n_node * req.n_process_per_node > 1 and not req.wrap \
            and "srun" not in req.script_text and not call.batch:
        req.warnings.append(f"the batch script runs once per task ({req.n_node * req.n_process_per_node} "
                            "copies) on this site, and it has no srun to stand in for")


def resources(req: Request, site: dict) -> dict:
    """GlobusIRI resources: the submission's layout, then the site profile's defaults and extras."""
    batch = site.get("batch") or {}
    extras = dict(batch.get("resources") or {})
    if not req.minutes:
        req.warnings.append(NO_TIME_LIMIT)
    if not req.queue and site.get("default_queue"):
        req.notes.append(f"no queue/QOS in the submission; using the site default {site['default_queue']}")
    res = {"project": req.account or batch.get("account"),
           "queue": req.queue or site.get("default_queue"),
           "n_node": req.n_node,
           "n_process_per_node": req.n_process_per_node,
           "n_core_per_node": req.n_core_per_node or extras.get("n_core_per_node"),
           "duration": f"{req.minutes or 30}m"}
    if req.account and batch.get("account") and req.account != batch["account"]:
        req.notes.append(f"project {req.account} from {req.sources.get('account')} "
                         f"(site default {batch['account']})")
    if req.constraint:
        res["constraint"] = req.constraint
    for k, v in extras.items():
        if k not in LAYOUT_KEYS and k not in res:
            res[k] = v
    attrs = {**(batch.get("custom_attributes") or {}), **req.custom_attributes}
    if attrs:
        res["custom_attributes"] = attrs
    return {k: v for k, v in res.items() if v is not None}


def build(call: Call, site: dict, run_name: str, placement: Placement | None = None,
          container: Container | None = None, stageout: list[str] | None = None,
          *, results: dict | None = None, outputs: dict | None = None,
          stop: dict | None = None, payload_exit: dict | None = None) -> tuple[dict, Request]:
    """The GlobusIRI job dict for one captured submission (inputs under @bundle/ are written later).
    `outputs` (ferret.outputs.resolve()): what the job writes; `results`: the results.tgz limits
    (jobscript.results_settings), whether it is made at all is outputs["results"]. `payload_exit`
    (payload_exit.resolve()): plain scripts only, passed to the site batch script as FERRET_PAYLOAD_EXIT*."""
    from .. import outputs as O
    outputs = outputs if outputs is not None else O.resolve()
    parts, label = O.record_parts(outputs), bool(outputs.get("log.stamp"))
    placement = placement or Placement()
    req = request_for(call)
    check_site(req, call, site)
    inputs: dict[str, str] = {}
    if placement.upload_dir:
        inputs.update(upload_files(placement.upload_dir, req.warnings))
    inputs.update({name: path for path, name in placement.files.items()})
    if call.batch:                                # the site batch script starts the container itself
        if container:
            if container.image:                   # --swtype alone keeps the default image
                req.env["FERRET_CONTAINER"] = container.image
            if container.binds:
                req.env["FERRET_CONTAINER_BINDS"] = ",".join(container.binds)
            if container.swtype:
                req.env["FERRET_CONTAINER_SWTYPE"] = container.swtype
            if container.interpreter:
                req.env["FERRET_INTERPRETER"] = container.interpreter
            if container.setup:                   # commands and scripts, in order (adopt/setup.py)
                from .setup import SetupStep, missing_scripts, setup_lines
                steps = [s if isinstance(s, SetupStep) else SetupStep("command", s) for s in container.setup]
                missing = missing_scripts(steps)
                if missing:
                    raise AdoptError(f"--setup-script: no such file: {', '.join(missing)}")
                lines, req.setup_files = setup_lines(steps)
                req.env["FERRET_SETUP"] = "\n".join(lines)
            container = None
        if payload_exit is not None:              # the script's exit code: kept, or only recorded
            from .. import payload_exit as PE
            req.payload_exit = payload_exit
            req.env.update(PE.env(payload_exit))
        # what the submission exported goes into the container too (FERRET_* always does)
        own = sorted(k for k in req.env if not k.startswith("FERRET_"))
        if own:
            req.env["FERRET_PASS_ENV"] = ",".join(own)
    elif container and container.setup:
        req.warnings.append("--setup applies to plain scripts (Ferret's batch script) only; ignored")
        container = None if container.image in ("", "none") else container
    elif container and container.image == "none":
        container = None
    elif container and container.swtype:
        req.notes.append("--swtype applies to the site batch script's ALRB container only; ignored")
    if not call.batch and payload_exit is not None:
        from ..payload_exit import is_default
        if not is_default(payload_exit):
            req.warnings.append("--payload-exit / --payload-exit-file apply to plain scripts (Ferret's batch "
                                "script) only; this job's exit code stays its own")
    if req.script_name:                           # always sent: sbatch/qsub copy the script too
        if req.script_name in inputs and inputs[req.script_name] != req.script_path:
            req.script_name = "batch_" + req.script_name
        inputs[req.script_name] = req.script_path or BUNDLE + req.script_name
    review(req, call, site, placement, container)
    stageout = list(stageout or [])
    from ..jobscript import RESULTS_ARCHIVE, results_settings
    results = results_settings(site, {**(results or {}), "enabled": bool(outputs.get("results"))})
    if results["enabled"]:                        # the job's files come back, as before 0.3.0
        stageout.append(RESULTS_ARCHIVE)
        req.notes.append(f"results: files the job writes come back in {RESULTS_ARCHIVE} (up to "
                         f"{results['max_file_mb']} MB each, {results['max_total_mb']} MB in all; --output results=off)")
    else:
        results = None
    if parts:                                     # job-record parts on: collectors in, jobrecord.tgz out
        from .. import record as R
        inputs[R.SCRIPT] = BUNDLE + R.SCRIPT
        stageout.append(R.ARCHIVE)
        req.notes.append(f"job record ({R.ARCHIVE}): {', '.join(parts)}")
    n_job_inputs = len(inputs)                    # the job's own files (decides archive_inputs)
    for name in req.setup_files:                  # --setup-script files, sourced inside before the script
        inputs[name] = BUNDLE + name
    if label:                                     # the stamping filter travels as a file, never inlined
        from ..jobscript import LABEL_SCRIPT
        inputs[LABEL_SCRIPT] = BUNDLE + LABEL_SCRIPT
    req.command_context = {"call": call, "site": site, "placement": placement, "container": container,
                           "inputs": inputs, "outputs": outputs, "results": results, "stop": stop}
    command = command_text(req, call, site, placement, container, inputs, outputs, results)
    job = {
        "site": site["globusiri_site"],
        "name": run_name,
        "template_file": "shell_job_template.sh",        # GlobusIRI's generic job script
        "template_vars": {"command": command},
        "resources": resources(req, site),
        "inputs": inputs,
        "archive_inputs": n_job_inputs > 2,              # many files: one tar, rank 0 extracts
        "staging": {"e2e": {"enabled": False},
                    "https_stageout": {"stdout_stderr": True, "files": stageout}},
        "cleanup": {"remote_run_dir": False, "e2e_stagein": False},
    }
    return job, req


# ======================================================================== fitting the queue

def set_resource_keys(sets: list[str] | None) -> set[str]:
    """resources.<key> names given with --set (the person chose them: queue defaults never replace them)."""
    keys = set()
    for item in sets or []:
        key = item.partition("=")[0].strip()
        if key.startswith("resources."):
            keys.add(key[len("resources."):].split(".")[0])
    return keys


def duration_minutes(value) -> float | None:
    """GlobusIRI duration ('30m', '2h', '90s', 'HH:MM:SS', or plain minutes) -> minutes; None if unknown."""
    seconds = parse_duration(value, bare="m")
    return seconds / 60 if seconds is not None else None


def node_cpus(site: dict) -> int | None:
    """Scheduler CPUs of one node (cores x hardware threads), from the profile's node block."""
    node = site.get("node") or {}
    return int(node["cores"]) * int(node.get("smt") or 1) if node.get("cores") else None


def fit_queue(job: dict, req: Request, site: dict, sets: list[str] | None, own_cores: bool) -> None:
    """Make the GlobusIRI resources fit the queue (QOS) the job goes to, then check its limits.

    The site profile's `queues.<q>.resources` are the defaults for that queue (Perlmutter `shared`:
    half a node, not exclusive). They replace the site-wide defaults, but never a value chosen with
    --set, nor the cores a submission of your own asked for (own_cores). Runs after --set, since
    --set can choose the queue. Limits that the request still exceeds become warnings, so
    `adopt submit` stops here instead of the facility rejecting the job after the upload
    (Perlmutter 2026-11-25: 256 CPUs exclusive on `shared` -> sbatch "1.0 > 0.5", rejected 5 times).
    """
    from ..resources import to_ferret
    res = job["resources"]
    queue = res.get("queue")
    qp = (site.get("queues") or {}).get(queue) or {}
    chosen = set_resource_keys(sets)
    for key, value in (qp.get("resources") or {}).items():
        if key in chosen or (key == "n_core_per_node" and own_cores):
            continue
        if res.get(key) != value:
            shown = next(iter(to_ferret({key: value})))           # Ferret's name for the key
            req.notes.append(f"queue {queue}: {shown}={value} (the queue's default; "
                             f"--set resources.{shown}=... to change)")
            res[key] = value

    n_node = int(res.get("n_node") or 1)
    max_nodes = qp.get("max_nodes")
    cpus = node_cpus(site)
    if max_nodes is not None and float(max_nodes) < 1:               # a fraction of one node
        limit = int(float(max_nodes) * cpus) if cpus else None
        asked = res.get("n_core_per_node")
        if n_node > 1:
            req.warnings.append(f"queue {queue} allows {max_nodes} of a node, not {n_node} nodes")
        if limit and asked and float(asked) > limit:
            req.warnings.append(f"queue {queue} allows {max_nodes} of a node ({limit} of {cpus} CPUs); "
                                f"{asked} CPUs requested (--set resources.n_cpu_per_node={limit})")
        if res.get("exclusive_node_use", True) and "exclusive_node_use" in chosen:
            req.warnings.append(f"queue {queue} shares nodes; exclusive_node_use=true will be rejected")
    elif max_nodes is not None and n_node > int(max_nodes):
        req.warnings.append(f"queue {queue} allows at most {max_nodes} nodes; {n_node} requested")
    max_min, minutes = qp.get("max_walltime_min"), duration_minutes(res.get("duration", ""))
    if max_min and minutes and minutes > float(max_min):
        req.warnings.append(f"queue {queue} allows {max_min} min; {res.get('duration')} requested "
                            "(--set resources.walltime=...)")
    min_min = qp.get("min_walltime_min")
    if min_min and minutes and minutes < float(min_min):
        req.warnings.append(f"queue {queue} needs at least {min_min} min; {res.get('duration')} requested "
                            "(--set resources.walltime=...)")
    min_nodes = qp.get("min_nodes")
    if min_nodes and float(min_nodes) >= 1 and n_node < int(min_nodes):
        req.warnings.append(f"queue {queue} needs at least {min_nodes} nodes; {n_node} requested")
    if queue and site.get("queues") and not qp:
        req.warnings.append(f"queue {queue} is not in the {site.get('profile', 'site')} profile "
                            f"(known: {', '.join(site['queues'])}); its limits are not checked")


def apply_sets(job: dict, sets: list[str]) -> None:
    """--set key.sub=value on the GlobusIRI job (values read as YAML: 30m, 2, true, [a, b])."""
    import yaml
    for item in sets or []:
        key, eq, text = item.partition("=")
        if not eq:
            raise AdoptError(f"--set needs key=value, got '{item}'")
        node = job
        parts = key.strip().split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
            if not isinstance(node, dict):
                raise AdoptError(f"--set {key}: {part} is not a mapping")
        node[parts[-1]] = yaml.safe_load(text) if text.strip() else ""
