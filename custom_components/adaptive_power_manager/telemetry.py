"""Pure source-state validation. No Home Assistant dependency or actuator services."""
from __future__ import annotations

from dataclasses import dataclass
import math
from .const import ELECTRIC_MAX_AGE, DEFAULT_TEMPERATURE_MAX_AGE, TEMPERATURE_KEYS

UNITS = {"slp": {"%"}, "ilp": {"%"}, "wp": {"w"}, "ap": {"a"},
         "vp": {"v"}, "rp": {"var"}, "lfp": {"", "1", "%"}, "freq": {"hz"},
         "bottom": {"°c"}, "top": {"°c"}}


@dataclass(frozen=True)
class Reading:
    value: float | None
    reported: float | None
    unit: str | None
    status: str
    age: float | None

    @property
    def fresh(self) -> bool:
        return self.status == "fresh"


def finite(value):
    """Treat unavailable states, NaN and infinity as invalid, never as 0."""
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (ValueError, TypeError, OverflowError):
        return None


def source_kind(key):
    return key[:-1] if key[-1:].isdigit() else key


def reading(key, raw, unit, reported, now, first_after=None,
            temperature_max_age=DEFAULT_TEMPERATURE_MAX_AGE):
    value = finite(raw)
    stamp = finite(reported)
    age = None if stamp is None else now - stamp
    if raw is None or raw == "unavailable":
        status = "unavailable"
    elif raw == "unknown":
        status = "unknown"
    elif value is None:
        status = "invalid_value"
    elif (unit or "").strip().casefold() not in UNITS[source_kind(key)]:
        status = "invalid_unit"
    elif key in TEMPERATURE_KEYS and not -10 <= value <= 120:
        status = "implausible"
    elif key.startswith(("slp", "ilp")) and not 0 <= value <= 100:
        status = "implausible"
    elif key.startswith("vp") and value < 0:
        status = "implausible"
    elif key.startswith("ap") and value < -0.02:
        status = "implausible"
    elif stamp is None or first_after is not None and stamp <= first_after:
        status = "waiting_for_report"
    elif age < -2:
        status = "future_report"
    elif age > (temperature_max_age if key in TEMPERATURE_KEYS else ELECTRIC_MAX_AGE):
        status = "stale_report"
    else:
        status = "fresh"
    return Reading(value, stamp, unit, status, age)


def temperature_context(readings):
    """Do not present stale numeric data as a contemporaneous measurement."""
    out = {}
    for key in TEMPERATURE_KEYS:
        r = readings.get(key)
        out[key] = r.value if r and r.fresh else None
        out[f"{key}_reported"] = r.reported if r else None
        out[f"{key}_status"] = r.status if r else "missing"
    b,t = out["bottom"],out["top"]
    out["delta"] = t-b if b is not None and t is not None else None
    return out


def preflight(readings, limit, margin):
    """Read-only check, not hardware safety or permission to energize."""
    for p in (1,2,3):
        for k in ("slp", "ilp", "wp", "ap", "vp"):
            key = f"{k}{p}"
            r = readings.get(key)
            if r is None or not r.fresh:
                return "telemetry_invalid", key
            if k in ("slp","ilp","wp","ap") and abs(r.value) > {"slp":.01,"ilp":.01,"wp":2,"ap":.02}[k]:
                return "not_zero", key
            if k=="vp" and r.value <= 0:
                return "telemetry_invalid", key
    for key in TEMPERATURE_KEYS:
        r = readings.get(key)
        if r is None or not r.fresh:
            return "temperature_invalid", key
        if r.value >= limit-margin:
            return "temperature_high", key
    return "telemetry_ok", None
