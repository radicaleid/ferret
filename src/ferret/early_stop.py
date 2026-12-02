"""Stopping a job's tasks before the requested walltime ends (defaults.yaml `walltime_stop`).

The job script exports when to stop (FERRET_STOP_AT, seconds since the epoch, worked out on the
facility from the job's start), with what signal and grace; each node's task starter (the site
batch script) waits for that moment, signals every task and what it started, and notes the stop
in the job record (jobinfo/stop.txt). The rest of the walltime goes to Ferret's end of the job:
codes, record, archives. Defaults follow the PanDA pilot: SIGTERM, reason REACHEDMAXTIME (1213).
"""
from __future__ import annotations

import signal as _signal

from .timeutil import parse_duration

SETTINGS_KEY = "walltime_stop"
DEFAULTS = {"before": "5m", "at_most": "10%", "signal": "TERM", "grace": "60s",
            "reason": {"code": 1213, "name": "REACHEDMAXTIME", "text": "Reached batch system time limit"},
            "pilot_signal_codes": {"TERM": 1201, "QUIT": 1202, "SEGV": 1203, "XCPU": 1204, "BUS": 1206,
                                   "USR1": 1207, "INT": 1208}}


def settings(overrides: dict | None = None) -> dict:
    """defaults.yaml `walltime_stop` over DEFAULTS, then per-job overrides (None values ignored)."""
    from .site import defaults
    out = {**DEFAULTS, **(defaults().get(SETTINGS_KEY) or {})}
    out.update({k: v for k, v in (overrides or {}).items() if v is not None})
    return out


def signal_name(value) -> str:
    """'TERM', 'SIGTERM', 'sigterm' or 15 -> 'TERM'; ValueError for an unknown signal."""
    text = str(value).strip().upper()
    if text.isdigit():
        try:
            return _signal.Signals(int(text)).name.removeprefix("SIG")
        except ValueError:
            pass
    name = text.removeprefix("SIG")
    if f"SIG{name}" not in _signal.Signals.__members__:
        raise ValueError(f"walltime_stop: unknown signal '{value}'")
    return name


def _seconds(value, walltime_s: float) -> float:
    """'5m' / '90s' / 300 -> seconds; '10%' -> that share of the walltime."""
    text = str(value).strip()
    if text.endswith("%"):
        return walltime_s * float(text[:-1]) / 100
    secs = parse_duration(text, bare="s")
    if secs is None:
        raise ValueError(f"walltime_stop: cannot read '{value}' as a duration")
    return float(secs)


def plan(walltime_s: float | None, overrides: dict | None = None) -> dict | None:
    """When and how to stop a job of this walltime: {before_s, signal, grace_s, reason, signal_code};
    None when it is off (before 0) or the walltime is unknown."""
    cfg = settings(overrides)
    if not walltime_s:
        return None
    before = min(_seconds(cfg["before"], walltime_s), _seconds(cfg["at_most"], walltime_s))
    if before <= 0:
        return None
    if before >= walltime_s:
        raise ValueError(f"walltime_stop: stopping {int(before)} s before a {int(walltime_s)} s walltime "
                         "leaves the tasks no time (--stop-before, or walltime_stop.before in defaults)")
    sig = signal_name(cfg["signal"])
    return {"before_s": int(before), "signal": sig, "grace_s": int(_seconds(cfg["grace"], walltime_s)),
            "reason": dict(cfg["reason"] or {}),
            "signal_code": (cfg.get("pilot_signal_codes") or {}).get(sig)}


def export_lines(stop: dict | None, walltime_s: float | None) -> list[str]:
    """The job script's lines that tell the task starters when and how to stop (nothing when off)."""
    if not stop:
        return []
    reason = stop["reason"]
    return [f"# ---- stop the tasks {stop['before_s']} s before the walltime ({int(walltime_s)} s) ends, "
            f"with SIG{stop['signal']} (defaults.yaml walltime_stop) ----",
            f"export FERRET_STOP_AT=$(( $(date +%s) + {int(walltime_s) - stop['before_s']} ))"
            f" FERRET_STOP_SIGNAL={stop['signal']} FERRET_STOP_GRACE_S={stop['grace_s']}",
            f"export FERRET_STOP_REASON='{reason.get('code', '')} {reason.get('name', '')}'"]


def describe(stop: dict | None) -> str:
    """One line for `adopt show`."""
    if not stop:
        return "walltime stop: off"
    reason = stop["reason"]
    return (f"walltime stop: SIG{stop['signal']} to every task {stop['before_s']} s before the walltime ends, "
            f"SIGKILL {stop['grace_s']} s later; recorded as {reason.get('name')} ({reason.get('code')})")
