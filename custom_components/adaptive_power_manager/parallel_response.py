"""Empirical response diagnostics for supervised dynamic cascade tests only.

Evidence is obtained from independently verified completed nominal cycles.
This never changes allocation, the upper response bound, electrical or
thermal limits, freshness, zero detection, or other hardware guards.
"""
from dataclasses import dataclass
from statistics import median
import math

from .const import PHASES
from .hardware_pv_dynamics import _nominal
from .hardware_pv_test import SLP_TOL, ILP_TOL, FEEDBACK_WAIT

REFERENCE_DRIFT = .05
MIN_RATIO = .80
REFERENCE_VECTORS = 3
REFERENCE_SPAN_S = 1.95
MAX_INTERPOLATION_GAP_PCT = 4.
LIVE_VECTORS = 4
LIVE_SPAN_S = 3.
LIVE_MAX_GAP = 3.5


@dataclass(frozen=True)
class Plateau:
    phase: int
    level: float
    power_230: float
    active_count: int
    run_id: str
    cycle: int
    vectors: int


@dataclass(frozen=True)
class ResponseModel:
    observations: tuple

    def metadata(self):
        return {
            "scope": "supervised_dynamic_test_lower_response_only",
            "source_completed_cycles": sorted({(o.run_id, o.cycle) for o in self.observations}),
            "supported_setpoints_pct": {str(p): sorted({o.level for o in self.observations if o.phase == p}) for p in PHASES},
            "plateaus": len(self.observations),
            "minimum_power_230v_w": {str(p): {str(x): min(o.power_230 for o in self.observations
                if o.phase == p and o.level == x) for x in sorted({o.level for o in self.observations if o.phase == p})}
                for p in PHASES},
            "additional_downward_reference_margin_fraction": REFERENCE_DRIFT,
            "absolute_nominal_ratio_floor": MIN_RATIO,
            "maximum_interpolation_gap_pct": MAX_INTERPOLATION_GAP_PCT,
            "minimum_live_vectors": LIVE_VECTORS,
            "minimum_live_span_s": LIVE_SPAN_S,
            "upper_model_and_allocation_unchanged": True,
            "not_a_calibration_or_production_model": True,
        }

    def lower(self, phase, level, voltage, expected):
        """Pool measured contexts conservatively, without extrapolation.

        The exact point or both locally bracketing points must be supported
        by actual nominal-confirmed measurements. Cross-context pooling is
        not a claim that parallel operation caused the observed variation.
        """
        if not (math.isfinite(level) and math.isfinite(voltage) and math.isfinite(expected)
                and voltage > 0 and expected >= 100):
            return None
        obs = [o for o in self.observations if o.phase == phase]
        levels = sorted({o.level for o in obs})
        if level in levels:
            bracket = (level, level)
        else:
            lo = max((x for x in levels if x < level), default=None)
            hi = min((x for x in levels if x > level), default=None)
            if lo is None or hi is None or hi - lo > MAX_INTERPOLATION_GAP_PCT:
                return None
            bracket = (lo, hi)
        supporting = [o for o in obs if o.level in bracket]
        a, b = (min(o.power_230 for o in supporting if o.level == x) for x in bracket)
        power = a if bracket[0] == bracket[1] else a + (b-a)*(level-bracket[0])/(bracket[1]-bracket[0])
        lower = max(MIN_RATIO*expected, power*(voltage/230.)**2*(1.-REFERENCE_DRIFT))
        return {"lower_w": lower, "source_bracket_pct": bracket,
                "observed_active_counts": sorted({o.active_count for o in supporting}),
                "source_cycles": sorted({(o.run_id, o.cycle) for o in supporting}),
                "supporting_plateaus": len(supporting)}


def _stable(powers, currents):
    return (max(powers)-min(powers) <= max(5., .025*median(powers))
        and max(currents)-min(currents) <= max(.05, .025*median(currents)))


def observations_from_cycle(batch, evidence, profile):
    """Reconstruct coherent plateaus after acknowledged nominal transitions.

    Caller checks archive identity, completion and independently measured
    final zero. Do not learn from a corrected cycle, invalid feedback,
    a command ramp, duplicate reports, or raw samples from a failed batch.
    """
    point = batch["point"]
    if (not point["zero_dwell_confirmed"] or batch.get("eligible_for_live_control") is not False
            or batch.get("eligible_for_live_curve") is not False):
        return ()
    by_phase = {p: [] for p in PHASES}
    for t in point["transitions"]:
        ack, confirmed, p = float(t["ack_wall"]), float(t["confirmed_wall"]), t["phase"]
        if (p not in PHASES or not 0 < confirmed-ack <= FEEDBACK_WAIT
                or t.get("confirmation_mode", "nominal") not in ("nominal", "measured_zero")):
            return ()
        by_phase[p].append(t)
    commands = batch["commands"]
    recent = {}; index = 0; previous = None; context = None; segment = []; observations = []

    def flush():
        if len(segment) < REFERENCE_VECTORS or segment[-1][0]-segment[0][0] < REFERENCE_SPAN_S:
            return
        levels = segment[0][1]
        count = sum(x > 0 for x in levels)
        for p in PHASES:
            if not levels[p-1]:
                continue
            powers = [row[2][p-1][0] for row in segment]
            currents = [row[2][p-1][1] for row in segment]
            ratios = [row[2][p-1][2] for row in segment]
            normalized = [row[2][p-1][3] for row in segment]
            if _stable(powers, currents) and min(ratios) >= MIN_RATIO:
                observations.append(Plateau(p, levels[p-1], min(normalized), count,
                                            batch["run_id"], point["cycle"], len(segment)))

    for row in batch["raw"]:
        wall = float(row["wall"])
        while index < len(commands) and float(commands[index]["ack_wall"]) <= wall:
            cmd = commands[index]; recent[cmd["phase"]] = cmd; index += 1
        good = row.get("stage") == "cascade_profile" and set(recent) == set(PHASES)
        stamps = []; values = []; levels = []; keys = []
        if good:
            for p in PHASES:
                cmd = recent[p]; ack = float(cmd["ack_wall"]); x = float(cmd["percentage"])
                levels.append(x); keys.append(ack)
                if x:
                    if evidence.clamp(p,x) != x:
                        good = False; break
                    matches = [t for t in by_phase[p] if abs(float(t["ack_wall"])-ack) <= .01]
                    trans = matches[0] if len(matches) == 1 else None
                    if trans is None or trans["new_pct"] != x:
                        good = False; break
                    direction = "up" if x > trans["old_pct"] else "down"
                    settled = evidence.fits[p-1].shapes[direction]["typical"].settled
                    # A nominal confirmation must actually exist, and the raw
                    # reports used must be beyond the fitted settling floor.
                    if wall < max(ack+settled, float(trans["confirmed_wall"])-1.):
                        good = False; break
                r = row["readings"]; vs = {}; limit = profile.limits[p]
                for k in ("slp", "ilp", "wp", "ap", "vp"):
                    z = r[f"{k}{p}"]; value = float(z["value"]); stamp = float(z["reported"])
                    if (z["status"] != "fresh" or not math.isfinite(value) or
                            not ack < stamp <= wall or wall-stamp > 10.):
                        good = False; break
                    vs[k] = value; stamps.append(stamp)
                if not good: break
                if (abs(vs["slp"]-x) > SLP_TOL or abs(vs["ilp"]-x) > ILP_TOL
                        or not limit.min_voltage_v <= vs["vp"] <= limit.max_voltage_v
                        or vs["wp"] > limit.max_power_w or vs["ap"] > limit.max_current_a):
                    good = False; break
                if x:
                    expected = _nominal(evidence.fits[p-1].curve, x, vs["vp"])
                    if (expected < 100 or vs["wp"] <= 2 or vs["ap"] <= .02
                            or vs["wp"] > expected + max(25., .12*expected)
                            or r[f"wp{p}"]["reported"] < ack+settled):
                        good = False; break
                    values.append((vs["wp"], vs["ap"], vs["wp"]/expected, vs["wp"]*(230./vs["vp"])**2))
                else:
                    if abs(vs["wp"]) > 2 or abs(vs["ap"]) > .02:
                        good = False; break
                    values.append((0., 0., 0., 0.))
        if not good or len(stamps) != 15 or max(stamps)-min(stamps) > 2.:
            flush(); segment = []; previous = None; context = None; continue
        if tuple(keys) != context:
            flush(); segment = []; previous = None; context = tuple(keys)
        if previous is not None:
            if any(a < b for a,b in zip(stamps,previous)) or min(stamps)-min(previous) > LIVE_MAX_GAP:
                flush(); segment = []; previous = None
            elif not all(a > b for a,b in zip(stamps,previous)):
                continue
        segment.append((min(stamps), tuple(levels), tuple(values))); previous = tuple(stamps)
    flush()
    return tuple(observations)


def observe_under_response(samples, all_stamps, wall, ack, expected, wp, ap, old_wp, old_ap,
                           old_expected, lower, direction="up"):
    """Four advancing stable whole vectors, with real WP and AP response."""
    sign = 1. if direction == "up" else -1.
    meaningful = max(2., .10*abs(expected-old_expected))
    if (not all(math.isfinite(x) for x in (expected, wp, ap, old_wp, old_ap, lower, old_expected))
        or not lower <= wp < expected-max(25., .12*expected)
        or sign*(wp-old_wp) < meaningful or sign*(ap-old_ap) <= .02 or ap <= .02
        or len(all_stamps) != 15 or not all(math.isfinite(s) for s in all_stamps) or min(all_stamps) <= ack or max(all_stamps) > wall
        or max(all_stamps)-min(all_stamps) > 2.):
        samples.clear(); return False
    if samples:
        previous = samples[-1][0]
        if any(a < b for a,b in zip(all_stamps,previous)) or min(all_stamps)-min(previous) > LIVE_MAX_GAP:
            samples.clear()
        elif not all(a > b for a,b in zip(all_stamps,previous)):
            return False
    samples.append((tuple(all_stamps), wp, ap))
    if len(samples) > LIVE_VECTORS: samples.pop(0)
    if len(samples) < LIVE_VECTORS or min(samples[-1][0])-min(samples[0][0]) < LIVE_SPAN_S-.05:
        return False
    return _stable([s[1] for s in samples], [s[2] for s in samples])
