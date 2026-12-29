"""Passive characterization of constant-command power drift; never a safety or control input."""
from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal
from math import isfinite
from statistics import median

from .const import DEFAULT_CALIBRATION_ERROR_W, PHASES

KEYS = ("slp", "ilp", "wp", "ap", "vp")
SETTLE_S = 15
WINDOW_S = 60
MAX_GAP_S = 10
MAX_SKEW_S = 2
PUBLISH_S = 15
MIN_VECTORS = 10
REFERENCE_V = 230
STATES = ("idle", "invalid_data", "waiting_feedback", "collecting",
          "falling", "rising", "no_clear_trend")


def _different(a, b):
    return any(abs(Decimal(str(x)) - Decimal(str(y))) >= Decimal("0.01")
               for x, y in zip(a, b))


@dataclass(frozen=True)
class Vector:
    mono: float
    wall: float
    wp: float
    normalized: float
    ap: float
    vp: float
    bottom: float | None
    top: float | None


def _context(readings, key):
    r = readings.get(key)
    return r.value if r and r.fresh and r.value is not None and isfinite(r.value) else None


def _median(rows, attr):
    return median(getattr(x, attr) for x in rows)


def _round(x):
    return round(x, 2) if x is not None and isfinite(x) else None


@dataclass
class PhaseDrift:
    phase: int
    threshold_w: float
    state: str = "idle"
    pair: tuple | None = None
    started_mono: float | None = None
    started_wall: float | None = None
    last_mono: float | None = None
    stamps: tuple | None = None
    rows: deque = field(default_factory=deque)
    baseline: list = field(default_factory=list)
    count: int = 0
    next_publish: float = 0
    first_sample_mono: float | None = None
    current: dict | None = None
    last_segment: dict | None = None

    def _report(self):
        if not self.rows:
            return None
        rows = list(self.rows)
        first, last = rows[0], rows[-1]
        span = last.mono - first.mono
        first_third = [r for r in rows if r.mono <= first.mono + span / 3]
        last_third = [r for r in rows if r.mono >= last.mono - span / 3]
        latest = last_third if span >= WINDOW_S else rows
        norm_delta = raw_rate = norm_rate = None
        status = "collecting"
        if (span >= WINDOW_S and len(rows) >= MIN_VECTORS
                and min(len(first_third), len(last_third)) >= 3):
            dt = _median(last_third, "mono") - _median(first_third, "mono")
            if dt > 0:
                norm_delta = _median(last_third, "normalized") - _median(first_third, "normalized")
                raw_rate = 60 * (_median(last_third, "wp") - _median(first_third, "wp")) / dt
                norm_rate = 60 * norm_delta / dt
                status = ("falling" if norm_delta < -self.threshold_w else
                          "rising" if norm_delta > self.threshold_w else "no_clear_trend")
        return {
            "status": status, "phase": self.phase, "slp": self.pair[0], "ilp": self.pair[1],
            "segment_started_ts": self.started_wall, "last_vector_ts": last.wall,
            "observed_s": _round(last.mono - self.first_sample_mono),
            "segment_s": _round(last.mono - self.started_mono),
            "vectors": self.count, "window_vectors": len(rows), "window_s": _round(span),
            "raw_w_per_min": _round(raw_rate), "normalized_w_per_min": _round(norm_rate),
            "window_median_delta_w_230v": _round(norm_delta),
            "trend_threshold_w": self.threshold_w, "reference_voltage_v": REFERENCE_V,
            "baseline_wp_w": _round(_median(self.baseline, "wp")),
            "baseline_wp_230v_w": _round(_median(self.baseline, "normalized")),
            "baseline_vectors": len(self.baseline),
            "latest_wp_w": _round(_median(latest, "wp")),
            "latest_wp_230v_w": _round(_median(latest, "normalized")),
            "window_spread_w_230v": _round(max(r.normalized for r in rows) - min(r.normalized for r in rows)),
            "latest_current_a": _round(_median(latest, "ap")),
            "latest_voltage_v": _round(_median(latest, "vp")),
            "initial_buffer_bottom_c": self.baseline[0].bottom,
            "initial_buffer_top_c": self.baseline[0].top,
            "latest_buffer_bottom_c": last.bottom, "latest_buffer_top_c": last.top,
        }

    def finish(self, wall, reason):
        report = self._report()
        event = None
        if report is not None:
            self.last_segment = dict(report, end_reason=reason, ended_ts=wall)
            event = {"ts": wall, "key": f"drift_l{self.phase}", "kind": "drift_segment_end",
                     "details": self.last_segment.copy()}
        self.pair = self.started_mono = self.started_wall = self.last_mono = self.stamps = None
        self.rows.clear()
        self.baseline.clear()
        self.count = 0
        self.first_sample_mono = None
        self.current = None
        self.next_publish = 0
        self.state = "idle"
        return event

    def step(self, readings, wall, mono):
        relevant = [readings.get(f"{k}{self.phase}") for k in KEYS]
        event = None
        # Reject unavailable/stale values as well as physically unusable normalization.
        if any(r is None or not r.fresh or r.value is None or r.reported is None
               or not isfinite(r.value) or not isfinite(r.reported) for r in relevant):
            event = self.finish(wall, "invalid_data")
            self.state = "invalid_data"
            return event
        slp, ilp, wp, ap, vp = (r.value for r in relevant)
        stamps = tuple(r.reported for r in relevant)
        if vp <= 0 or wp < 0 or ap < 0:
            event = self.finish(wall, "invalid_data")
            self.state = "invalid_data"
            return event
        if slp == ilp == 0:
            event = self.finish(wall, "zero_command")
            self.state = "idle"
            return event
        if slp <= 0 or abs(Decimal(str(slp)) - Decimal(str(ilp))) > Decimal("0.02"):
            event = self.finish(wall, "feedback_mismatch")
            self.state = "waiting_feedback"
            return event
        if self.pair is not None:
            reason = None
            if _different(self.pair, (slp, ilp)):
                reason = "command_change"
            elif mono < self.last_mono or mono - self.last_mono > MAX_GAP_S:
                reason = "report_gap"
            elif any(x < y for x, y in zip(stamps, self.stamps)):
                reason = "report_time_reversal"
            if reason:
                event = self.finish(wall, reason)
        # A new sample must contain independently renewed, near-contemporaneous
        # reports from all five sources. Never manufacture samples by polling.
        if max(stamps) - min(stamps) > MAX_SKEW_S or (
                self.stamps is not None and not all(x > y for x, y in zip(stamps, self.stamps))):
            if self.pair is None:
                self.state = "collecting"
            return event
        try:
            norm = wp * (REFERENCE_V / vp) ** 2
        except (OverflowError, ZeroDivisionError):
            norm = float("nan")
        if not isfinite(norm):
            invalid = self.finish(wall, "invalid_data")
            self.state = "invalid_data"
            return invalid or event
        if self.pair is None:
            self.pair = (slp, ilp)
            self.started_mono, self.started_wall = mono, wall
            self.state = "collecting"
        self.last_mono, self.stamps = mono, stamps
        if mono - self.started_mono < SETTLE_S:
            return event
        if self.first_sample_mono is None:
            self.first_sample_mono = mono
        vector = Vector(mono, wall, wp, norm, ap, vp,
                        _context(readings, "bottom"), _context(readings, "top"))
        self.rows.append(vector)
        self.count += 1
        if mono - self.first_sample_mono < SETTLE_S:
            self.baseline.append(vector)
        # Retain one vector at or just before the 60 s boundary. Report gaps
        # are bounded; storage does not grow with an hours-long plateau.
        while len(self.rows) > 1 and self.rows[1].mono <= mono - WINDOW_S:
            self.rows.popleft()
        if mono >= self.next_publish:
            self.current = self._report()
            self.state = self.current["status"]
            self.next_publish = mono + PUBLISH_S
        return event

    def data(self):
        return {"status": self.state, "current": self.current, "last_segment": self.last_segment}


class DriftMonitor:
    """Three independent finite-memory trackers. No actuator APIs, no global enable."""
    def __init__(self, threshold_w=DEFAULT_CALIBRATION_ERROR_W):
        self.phases = {p: PhaseDrift(p, max(1.0, float(threshold_w))) for p in PHASES}

    def process(self, readings, wall, mono):
        return [event for phase in self.phases.values()
                if (event := phase.step(readings, wall, mono)) is not None]

    def finish_all(self, wall, reason):
        return [event for phase in self.phases.values()
                if (event := phase.finish(wall, reason)) is not None]

    def data(self):
        return {str(p): phase.data() for p, phase in self.phases.items()}
