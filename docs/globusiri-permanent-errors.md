# Proposal for GlobusIRI: do not retry a submit the scheduler refuses for good

**Seen (NERSC Perlmutter, 2026-11-25/26).** `sbatch` refused the job and the IRI API answered HTTP 400.
Two cases:
- `More resources requested than allowed for logical queue shared_milan_ss11 (1.0 requested core-equivalents > 0.5)`
- `Job cost estimated at 0.33 node hours, your balance is 0.00 node hours (Repo: 0.00 node hours). Cannot proceed`

Each time, GlobusIRI submitted the same job 5 times, one monitor pass apart, before marking the run failed. The answer could not change.

**Why.** `workflow.FATAL = (ConfigError, ValidationFailed, JobFailed)` ends a run at once; everything
else is retried up to `options.max_attempts`. `jobs.launch()` calls `iri.launch_job(...)` without a
try/except, so the IRI client's HTTP error reaches the retry loop as an ordinary (transient) exception.

**Proposed change.** In the IRI client (or around `iri.launch_job` in `jobs.launch`), turn a
*submission* answer of HTTP 400, 403, 404 or 422 into `JobFailed` (or a new `SubmitRejected(JobFailed)`), keeping the
facility's `detail` text as the message. Keep retrying 401 (token refresh can fix it), 408, 429 and
5xx. A finer rule, if wanted: fatal only when `detail` contains the scheduler's own `sbatch: error:` /
`qsub:` line, since that is the batch system's final answer.

**Until then, Ferret does this itself** (`ferret/stopping.py`). When a run is retrying its *submit*
step with an error Ferret's hints mark `final: true`, Ferret calls `GlobusIRI.cancel(run_id)` and
records why in `ferret_stopped.json` in the run's directory. No job exists at that point.
`ferret retry RUN` (GlobusIRI's reopen) or `--keep-retrying` at submit gives the retries back.
