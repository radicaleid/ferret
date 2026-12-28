"""ferret adopt (alias: ferry): submit the jobs your own scripts submit, unchanged, through GlobusIRI.

    capture   run your submit script on this machine with sbatch/qsub stand-ins; one Call per job
              (a batch script with #SBATCH/#PBS lines is taken directly instead of being run)
    batch     a plain script (neither) is the job itself: never run here, submitted through the
              site's ready-made batch script (network, presets such as atlas, /cvmfs, optional container)
    job       each Call -> a GlobusIRI job: GlobusIRI's shell_job_template.sh runs your batch script,
              which travels with the job as an input; resources come from the sbatch/qsub options
    options   sbatch / srun / qsub command lines and #SBATCH / #PBS directives

A script with its own batch directives, or one that calls sbatch/qsub, is submitted as it is: Ferret
adds no container unless --container asks for one, and jobs that run in a container keep starting
their own. A plain script goes through the site's batch script, which adds what the site and the
--output settings ask for (environment presets, /cvmfs, the job record, line stamps).

    adopted = plan(script, args, site, ...)     # capture + translate; nothing written or submitted
    write(adopted, out_root)                    # bundles: globusiri_job.yaml, workflow_summary.json, ...
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .. import __version__
from ..jobscript import LABEL_SCRIPT, label_script_text
from ..site import require_settings, require_shared
from . import batch as site_batch
from .capture import Call, CaptureError, capture, direct
from .job import (
    BUNDLE,
    NO_TIME_LIMIT,
    SRUN_STANDIN,
    AdoptError,
    Container,
    Placement,
    Request,
    apply_sets,
    build,
    describe_tasks,
    fit_queue,
    one_leader_per_node,
    set_resource_keys,
    task_layout,
    write_command,
)
from .options import SLURM_VALUE_LONG, SLURM_VALUE_SHORT

__all__ = ["Adopted", "AdoptError", "CaptureError", "Container", "Placement", "plan", "write", "describe"]


@dataclass
class Adopted:
    """One job ready to write: the captured call, what it asked for, and the GlobusIRI job."""
    call: Call
    request: Request
    job: dict
    run_name: str
    source: str                               # the script you gave
    extra_files: dict[str, str] = field(default_factory=dict)   # name -> text, written into the bundle
    placement: Placement = field(default_factory=Placement)      # for showing paths as the job sees them
    outputs: dict = field(default_factory=dict)  # what the job writes (ferret.outputs.resolve())


def run_name_for(req: Request, call: Call, source: Path) -> str:
    """Job name (-J / -N), else the batch script's name, else the submit script's; GlobusIRI-safe."""
    if call.batch:                                 # a plain script: named after the script itself
        base = req.job_name or Path(call.argv[0]).stem
    else:
        base = req.job_name or (Path(req.script_name).stem if req.script_name else source.stem)
    return re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-")[:60] or "adopted"


def srun_standin() -> str:
    from ..templating import env as _env
    return _env().get_template("adopt_srun.sh.j2").render(
        value_long=sorted(SLURM_VALUE_LONG), value_short="".join(sorted(SLURM_VALUE_SHORT)))


def plan(script: str | Path, args: list[str] | None, site: dict, *, cwd: str | None = None,
         placement: Placement | None = None, container: Container | None = None,
         stageout: list[str] | None = None, sets: list[str] | None = None,
         only: list[int] | None = None, mode: str = "auto",
         batch_file: str | None = None, presets: list[str] | None = None,
         record: bool = False, label: bool = True,
         results: dict | None = None, outputs: dict | None = None,
         stop: dict | None = None, payload_exit: dict | None = None) -> tuple[list[Adopted], str]:
    """Capture (or read) the submissions and build their GlobusIRI jobs.
    mode: auto | capture | direct | payload (auto: see batch.classify; only `capture` runs the script here).
    outputs: what the jobs write (ferret.outputs.resolve()); without it, the configured outputs with
    the older switches on top (record = level full, label=False = no line stamping,
    results={"enabled": False} = no results.tgz). `results` also carries the results.tgz limits.
    stop: per-job changes to defaults.yaml walltime_stop ({"before": "0"} turns it off).
    payload_exit: what happens to the script's exit code (ferret.payload_exit.resolve()); None = propagate."""
    from .. import outputs as O
    from .. import resources as RN
    sets = RN.translate_sets(sets)                 # --set resources.<Ferret name> -> GlobusIRI's key
    if outputs is None:
        outputs = O.resolve(O.shortcuts(record=record, no_label=not label,
                                        no_results=(results or {}).get("enabled") is False))
    source = Path(script).expanduser().resolve()
    if not source.is_file():
        raise CaptureError(f"{source}: no such script")
    mode = site_batch.classify(source) if mode == "auto" else mode
    if mode == "direct":
        calls, output = [direct(source, args)], ""
    elif mode == "payload":
        sched = site.get("scheduler", "pbs")
        calls, output = [Call(tool="sbatch" if sched == "slurm" else "qsub", argv=[str(source)] + list(args or []),
                              cwd=str(source.parent), batch=site_batch.load(site, batch_file, presets, outputs))], ""
        if placement is None or not (placement.maps or placement.upload_dir):
            placement = Placement(maps=list(placement.maps) if placement else [],
                                  files={str(source): source.name})      # send the script itself
    else:
        calls, output = capture(source, args, cwd=cwd)
    if only:
        bad = [i for i in only if not 1 <= i <= len(calls)]
        if bad:
            raise AdoptError(f"--only {bad}: the script made {len(calls)} submission(s)")
        calls = [c for c in calls if c.index in only]
    from collections import Counter

    from .job import request_for
    names = [run_name_for(request_for(c), c, source) for c in calls]
    repeated = Counter(names)
    adopted = []
    for call, name in zip(calls, names, strict=True):
        if repeated[name] > 1:                    # a loop that submits several jobs of one name
            name = f"{name}-{call.index:02d}"
        job, req = build(call, site, name, placement, container, stageout, results=results, outputs=outputs,
                         stop=stop, payload_exit=payload_exit)
        apply_sets(job, sets or [])
        if "duration" in set_resource_keys(sets):    # the walltime came with --set after all
            req.warnings = [w for w in req.warnings if w != NO_TIME_LIMIT]
        cpus_per_task = RN.apply_cpus_per_task(job["resources"], set_resource_keys(sets))   # -> per node
        # the scheduler account: the job's own (-A, --set resources.project) or GlobusIRI's, never Ferret's
        require_shared(site, "job_defaults.project", "submitting a job (the scheduler account)",
                       job["resources"].get("project"))
        # the project's own paths the profile cannot ship (required_settings), unless the job runs on the node
        if req.env.get("FERRET_CONTAINER") != "none":
            require_settings(site, "a job in a container")
        # cores the person asked for themselves (their own sbatch/qsub script or --batch file), as
        # opposed to the defaults written into the site's ready-made batch script
        own_cores = req.n_core_per_node is not None and not (call.batch and not batch_file)
        fit_queue(job, req, site, sets, own_cores)
        write_command(job, req, cpus_per_task)    # the command with the final layout
        tasks = describe_tasks(site, req, job["resources"], cpus_per_task) if call.batch else None
        if tasks:
            req.notes.append(f"tasks: {tasks}")
        # how /cvmfs is mounted and where its cache goes (cvmfs: block), for jobs that mount it themselves
        from ..cvmfs_config import describe as describe_cvmfs
        from ..cvmfs_config import resolve as resolve_cvmfs
        cv = resolve_cvmfs(site)
        if call.batch and not batch_file and cv["exe"] and req.env.get("FERRET_CONTAINER") != "none":
            per_node = task_layout(job["resources"])[1]
            lines = describe_cvmfs(cv, per_node)
            req.notes += [f"cvmfs: {line}" for line in lines if not line.startswith("WARNING: ")]
            req.warnings += [f"cvmfs: {line[len('WARNING: '):]}" for line in lines if line.startswith("WARNING: ")]
        one_leader_per_node(job, req, call, site)   # after the command took the tasks per node
        if call.batch and not batch_file:          # Ferret's batch script: say where and how the script runs
            req.container = site_batch.describe_container(site, presets, req.env)
            req.interpreter = site_batch.describe_interpreter(script, site, req.env)
        if job["resources"].get("project") != (req.account or job["resources"].get("project")):
            req.notes = [n for n in req.notes if not n.startswith("project ")]   # --set replaced it
        extra = {}
        parts = O.record_parts(outputs)
        if parts:
            from .. import record as R
            extra[R.SCRIPT] = R.collectors(site, name, parts)
        if SRUN_STANDIN in job["inputs"]:
            extra[SRUN_STANDIN] = srun_standin()
        if LABEL_SCRIPT in job["inputs"]:
            extra[LABEL_SCRIPT] = label_script_text()
        for input_name, path in req.setup_files.items():   # --setup-script: a copy goes with the job
            extra[input_name] = Path(path).read_text()
        if job["inputs"].get(req.script_name or "", "").startswith(BUNDLE):
            extra[req.script_name] = req.script_text          # a batch script that came on stdin
        adopted.append(Adopted(call, req, job, name, str(source), extra, placement or Placement(), outputs))
    return adopted, output


class _Literal(str):
    """Multi-line strings (the job command) as YAML block scalars, for a readable job file."""


yaml.SafeDumper.add_representer(_Literal, lambda d, s: d.represent_scalar("tag:yaml.org,2002:str", s, style="|"))


def write(a: Adopted, bundle: str | Path, invocation: dict | None = None) -> Path:
    """The bundle `ferret submit` takes: globusiri_job.yaml, workflow_summary.json, captured.json,
    plus the srun stand-in or a piped batch script when the job needs them.
    `invocation`: {"argv": [...], "cwd": ...} of the ferret command that rendered it, kept in
    workflow_summary.json so a stale bundle can say how to render it again."""
    from ..jobscript import JOB_FORMAT, utc_now
    from ..provenance import build_id
    bundle = Path(bundle).expanduser().resolve()
    bundle.mkdir(parents=True, exist_ok=True)
    for name, text in a.extra_files.items():
        f = bundle / name
        f.write_text(text)
        f.chmod(0o755)
    job = json.loads(json.dumps(a.job))
    job["inputs"] = {k: (str(bundle / v[len(BUNDLE):]) if v.startswith(BUNDLE) else v)
                     for k, v in job["inputs"].items()}
    job["template_vars"]["command"] = _Literal(job["template_vars"]["command"])
    header = (f"# GlobusIRI job adopted by ferret {build_id()} (job format {JOB_FORMAT}) from {a.source}\n"
              f"# {a.call.tool} #{a.call.index}: {' '.join(a.call.argv)[:300]}\n"
              f"#   ferret submit {bundle}    (or: globusiri submit --job {bundle}/globusiri_job.yaml)\n")
    (bundle / "globusiri_job.yaml").write_text(header + yaml.safe_dump(job, sort_keys=False, width=200))
    (bundle / "captured.json").write_text(json.dumps(
        {"tool": a.call.tool, "argv": a.call.argv, "cwd": a.call.cwd, "env": a.call.env,
         "index": a.call.index, "source": a.source}, indent=2))
    summary = {"run_name": a.run_name, "kind": "adopted", "source": a.source, "site": job["site"],
               "batch_script": a.request.script_path or a.request.script_name, "wrap": a.request.wrap,
               "resources": job["resources"], "notes": a.request.notes, "warnings": a.request.warnings,
               "ferret_version": __version__,
               "outputs": _public_outputs(a.outputs),
               "rendered_by": {"ferret": build_id(), "job_format": JOB_FORMAT, "at": utc_now(),
                               **(invocation or {})}}
    (bundle / "workflow_summary.json").write_text(json.dumps(summary, indent=2, default=str))
    return bundle


def _public_outputs(out: dict) -> dict | None:
    from ..outputs import public
    return public(out) if out else None


def describe(a: Adopted) -> list[str]:
    """What will be submitted for one job, for people."""
    r, req = a.job["resources"], a.request
    from ..resources import to_ferret
    f = to_ferret(r)                                         # Ferret's names, as you type them
    per_node = req.tasks_per_node or f.get("n_task_per_node")
    leader = " (the IRI starts 1 leader per node)" if req.tasks_per_node else ""
    layout = (f"n_node={f.get('n_node')} x n_task_per_node={per_node}{leader}"
              + (f", n_cpu_per_node={f['n_cpu_per_node']}" if f.get("n_cpu_per_node") else "")
              + f", queue={f.get('queue')}, walltime={f.get('walltime')}, project={f.get('project')}")
    extra = {k: v for k, v in f.items() if k not in ("n_node", "n_task_per_node", "n_cpu_per_node",
                                                     "queue", "walltime", "project")}
    shown = lambda t: a.placement.apply(t).replace("\x00RUN_DIR\x00", "$FERRET_RUN_DIR")   # noqa: E731
    what = shown(f"--wrap {req.wrap}" if req.wrap else f"{req.script_name} {' '.join(req.args)}")
    lines = [f"job {a.call.index}: {a.run_name}  ({a.call.tool}, submitted from {a.call.cwd})",
             f"  runs    : {what.strip()[:400]}",
             f"  layout  : {layout}"]
    if extra:
        lines.append(f"  also    : {', '.join(f'{k}={v}' for k, v in extra.items())}")
    if req.env:
        lines.append(f"  env     : {', '.join(f'{k}={shown(v)}' for k, v in sorted(req.env.items()))[:400]}")
    if a.outputs:
        from ..outputs import describe_line
        lines.append(f"  outputs : {describe_line(a.outputs)}")
    if req.stop is not None or req.command_context.get("call") and req.command_context["call"].batch:
        from ..early_stop import describe as describe_stop
        lines.append(f"  stop    : {describe_stop(req.stop)}")
    if req.payload_exit is not None:
        from ..payload_exit import describe as describe_payload_exit
        lines.append(f"  exit    : {describe_payload_exit(req.payload_exit)}")
    if req.container:
        lines.append(f"  container: {req.container}")
    if req.interpreter:
        lines.append(f"  starts  : {req.interpreter}")
    if req.env.get("FERRET_SETUP"):                    # where: with the script, inside its container
        where = "on the node" if (req.container or "").startswith("none") else "inside the container"
        lines.append(f"  setup   : {where}, before the script, one line each:")
        lines += [f"              {line}" for line in req.env["FERRET_SETUP"].splitlines()]
    lines.append(f"  inputs  : {', '.join(a.job['inputs']) or '-'}"
                 + ("  (one archive)" if a.job.get("archive_inputs") else ""))
    lines += [f"  note    : {n}" for n in req.notes]
    lines += [f"  WARNING : {w}" for w in req.warnings]
    return lines
