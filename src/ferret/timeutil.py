"""Times and durations, in one place.

Ferret meets times in several spellings (GlobusIRI and the IRI API: ISO 8601; PBS: 'Fri Nov 20
07:03:30 2026'; Slurm: '2026-11-23T18:00:00') and durations in more ('30m', 'HH:MM:SS', Slurm's
'D-HH:MM:SS', PBS seconds). Every parser here returns None for what it cannot read, rather than
raising, so a record with one odd field still reads. All times are UTC: the job collects scheduler
views with TZ=UTC0, and a time without a zone is taken as UTC.

Part of Ferret's library API (see "Library use" in docs/reference.md); __all__ is the contract.
"""
from __future__ import annotations

import math
import re
from datetime import datetime, timezone

__all__ = [
    # now and stamps
    "now", "utc_stamp", "run_stamp",
    # points in time
    "parse_iso", "iso_epoch", "epoch_iso", "pbs_epoch", "slurm_epoch",
    # durations
    "seconds_between", "parse_duration", "pbs_seconds", "slurm_seconds", "slurm_minutes",
    "span_hms", "span_rough",
]

UTC_STAMP = "%Y-%m-%d %H:%M:%S UTC"          # in logs and notes people read
UTC_STAMP_MINUTES = "%Y-%m-%d %H:%M UTC"
RUN_STAMP = "%Y%m%d-%H%M%S"                  # in run ids and file names
PBS_TIME = "%a %b %d %H:%M:%S %Y"            # qstat -f times
SLURM_NO_TIME = ("Unknown", "None", "N/A")   # Slurm's words for "no time yet"
SLURM_NO_LIMIT = ("UNLIMITED", "INFINITE", "PARTITION_LIMIT", "NONE")
UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


# ======================================================================== now and stamps

def now() -> datetime:
    return datetime.now(timezone.utc)


def utc_stamp(seconds: bool = True) -> str:
    """'2026-11-28 12:03:22 UTC' (or without the seconds)."""
    return now().strftime(UTC_STAMP if seconds else UTC_STAMP_MINUTES)


def run_stamp() -> str:
    """'20261128-120322': the time part of run ids and file names."""
    return now().strftime(RUN_STAMP)


# ======================================================================== points in time

def parse_iso(value) -> datetime | None:
    """ISO 8601 ('2026-11-28T12:03:22Z', '+00:00', or no zone = UTC) -> an aware datetime."""
    if not value:
        return None
    try:
        t = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def iso_epoch(value) -> float | None:
    """ISO 8601 -> seconds since the epoch."""
    t = parse_iso(value)
    return t.timestamp() if t else None


def epoch_iso(t: float | None) -> str | None:
    """Seconds since the epoch -> '2026-11-28T12:03:22.000Z'."""
    if t is None:
        return None
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def pbs_epoch(value) -> float | None:
    """A PBS time ('Fri Nov 20 07:03:30 2026', collected in UTC) -> seconds since the epoch."""
    if not value:
        return None
    try:
        return datetime.strptime(str(value).strip(), PBS_TIME).replace(tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def slurm_epoch(value) -> float | None:
    """A Slurm time ('2026-11-23T18:00:00', collected in UTC; 'Unknown' = none) -> epoch seconds."""
    if not value or str(value) in SLURM_NO_TIME:
        return None
    return iso_epoch(value)


# ======================================================================== durations

def seconds_between(start: float | None, end: float | None) -> float | None:
    """end - start in seconds (3 decimals); None if either is missing."""
    return round(end - start, 3) if start is not None and end is not None else None


def parse_duration(value, bare: str = "s") -> float | None:
    """A duration people type -> seconds: '90s', '30m', '2h', '1d', '1.5h'; a plain number is in
    the `bare` unit ('s' for token lifetimes, 'm' for GlobusIRI job durations); clock forms
    ('HH:MM:SS', Slurm's 'D-HH:MM:SS') too."""
    text = str(value).strip().lower() if value is not None else ""
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([smhd]?)", text)
    if m:
        return float(m.group(1)) * UNIT_SECONDS[m.group(2) or bare]
    return slurm_seconds(text) if ":" in text or "-" in text else None


def pbs_seconds(value) -> float | None:
    """A PBS duration ('HH:MM:SS', hours may pass 24; or plain seconds) -> seconds."""
    if value is None:
        return None
    text = str(value).strip()
    if text.isdigit():
        return int(text)
    m = re.fullmatch(r"(\d+):(\d{2}):(\d{2})", text)
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else None


def slurm_seconds(value) -> float | None:
    """A Slurm duration -> seconds. Slurm's forms: MM, MM:SS, HH:MM:SS, D-HH, D-HH:MM, D-HH:MM:SS
    (a plain number is minutes). 'UNLIMITED' and the like -> None."""
    text = str(value).strip() if value is not None else ""
    if not text or text.upper() in SLURM_NO_LIMIT:
        return None
    days, _, clock = text.rpartition("-") if "-" in text else ("0", "", text)
    try:
        parts = [int(p) for p in clock.split(":")]
        days = int(days)
    except ValueError:
        return None
    if "-" in text:                               # after a day count: HH[:MM[:SS]]
        h, m, s = (parts + [0, 0])[:3]
    elif len(parts) == 1:                         # MM
        h, m, s = 0, parts[0], 0
    elif len(parts) == 2:                         # MM:SS
        h, m, s = 0, parts[0], parts[1]
    elif len(parts) == 3:                         # HH:MM:SS
        h, m, s = parts
    else:
        return None
    return days * 86400 + h * 3600 + m * 60 + s


def slurm_minutes(value) -> int | None:
    """A Slurm duration -> whole minutes, rounded up (as sbatch --time counts)."""
    s = slurm_seconds(value)
    return math.ceil(s / 60) if s is not None else None


def span_hms(seconds) -> str:
    """3725 -> '1h2m5s'; None -> '?'."""
    if seconds is None:
        return "?"
    s = int(seconds)
    return (f"{s // 3600}h" if s >= 3600 else "") + (f"{s % 3600 // 60}m" if s >= 60 else "") + f"{s % 60}s"


def span_rough(seconds) -> str:
    """For quick reading: '35 s' under 2 minutes, '14 m' under 2 hours, else '2.1 h'."""
    if seconds is None:
        return "?"
    s = max(0.0, float(seconds))
    return f"{s:.0f} s" if s < 120 else f"{s / 60:.0f} m" if s < 7200 else f"{s / 3600:.1f} h"
