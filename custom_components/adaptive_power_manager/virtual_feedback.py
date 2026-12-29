"""Deterministic offline experiment, without HA, real curves or actuator interfaces.

All levels, power readings, faults and watchdog delays are fictional. The
controller is an experiment against these models, NOT a live-control profile.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from statistics import mean

PHASES = (1, 2, 3)
DURATION_S = 480
FAULT_AT = 160
RECOVER_AT = 205
VIRTUAL_WATCHDOG_S = 12
RATE_PP_S = 4.0
GAIN_PP_PER_W = 0.005
EVALUATION_DELAY_S = 30
TRACE_INTERVAL_S = 5
SCENARIOS = ("nominal", "drift", "voltage_and_drift", "unreachable",
             "communication_recovered", "communication_persistent", "invalid_feedback", "stale_feedback")
FAULTS = SCENARIOS[4:]


def clamp(value, lower=0., upper=100.):
    return min(upper, max(lower, value))


def nominal_power(phase, level):
    """Three distinct invented static curves with dead zones and saturation."""
    fraction = clamp((level - (12 + 3 * phase)) / (77 - 2 * phase), 0., 1.)
    return (1800 + 100 * phase) * fraction**2 * (3 - 2 * fraction)


def nominal_level(phase, target):
    """Inverse of the nominal model; do not assume any real SSR curve."""
    if target <= 0:
        return 0.
    if target >= nominal_power(phase, 100):
        return 100.
    lo, hi = 0., 100.
    for _ in range(24):
        mid = (lo + hi) / 2
        if nominal_power(phase, mid) < target:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


@dataclass
class VirtualRegulator:
    phase: int
    feedback: bool = True
    level: float = 0.
    last_target: float = 0.

    def step(self, target, measured, locked=False):
        """One synthetic second; integrate error on a bounded output, not on
        an unbounded accumulator. Zero bypasses the simulated slew limit.
        """
        if (locked or not math.isfinite(target) or target <= 0
                or measured is None or not math.isfinite(measured) or measured < 0):
            self.level = self.last_target = 0.
            return self.level
        if not self.feedback or target != self.last_target:
            desired = nominal_level(self.phase, target)
        else:
            desired = self.level + GAIN_PP_PER_W * (target - measured)
        self.last_target = target
        self.level = clamp(clamp(desired, self.level - RATE_PP_S, self.level + RATE_PP_S))
        return self.level


@dataclass
class VirtualPlant:
    phase: int
    applied: float = 0.
    power: float = 0.

    def disturb(self, scenario, t):
        drift = 1.
        voltage = 230.
        if scenario in ("drift", "voltage_and_drift"):
            # Increasing and decreasing response, independent of fixed bands
            # of the actuator range. Starts smoothly after virtual second 65.
            drift += (-.23, .17, -.32)[self.phase-1] * clamp((t-65)/340, 0., 1.)
        if scenario == "voltage_and_drift":
            voltage += (7., -9., 5.)[self.phase-1] * math.sin(t/43 + self.phase)
            if 240 <= t < 335:
                voltage -= 7.
        return drift, voltage

    def advance(self, scenario, t):
        drift, voltage = self.disturb(scenario, t)
        expected = nominal_power(self.phase, self.applied) * drift * (voltage/230)**2
        # First-order fictional response with different time constants.
        self.power += (expected - self.power) / (2 + self.phase)
        if self.applied == 0 and self.power < .01:
            self.power = 0.
        return voltage, drift


def targets(scenario, t):
    if t < 15 or t >= 440:
        return (0., 0., 0.)
    if t < 120:
        return (630., 920., 380.)
    if t < 235:
        return (1200., 480., 1300.)
    if t < 335:
        return (450., 1450., 780.)
    return (2600., 2500., 2700.) if scenario == "unreachable" else (1100., 820., 1430.)


def metric(rows):
    """Use fictional physical power for evaluation, never as controller input
    during a fault. Distinguish step transients from steady tracking."""
    active = [r for r in rows if r["target_w"] > 0 and not r["latched"]]
    settled = [r for r in active if r["target_age_s"] >= EVALUATION_DELAY_S]
    supported = [r for r in settled if r["target_w"] <= r["available_w"]]
    errors = [abs(r["target_w"] - r["plant_w"]) for r in active]
    stable_errors = [abs(r["target_w"] - r["plant_w"]) for r in settled]
    feasible_errors = [abs(r["target_w"] - r["plant_w"]) for r in supported]
    return {
        "active_seconds": len(active),
        "evaluated_seconds": len(settled),
        "feasible_evaluated_seconds": len(supported),
        "mae_w": round(mean(errors), 2) if errors else None,
        "steady_mae_w": round(mean(stable_errors), 2) if stable_errors else None,
        "feasible_steady_mae_w": round(mean(feasible_errors), 2) if feasible_errors else None,
        "max_tracking_error_w": round(max(errors), 2) if errors else None,
        "max_overshoot_w": round(max([0.] + [r["plant_w"] - r["target_w"] for r in active]), 2),
        "saturated_seconds": sum(r["request_pct"] >= 99.99 for r in active),
        "unreachable_seconds": len(settled) - len(supported),
        "virtual_energy_wh": round(sum(r["plant_w"] for r in rows)/3600, 3),
    }


def simulate(scenario, feedback=True):
    """A fully deterministic virtual clock. A total communication loss means
    the request cannot be delivered; the simulated independent watchdog acts
    only after its fictional timeout. A fresh zero vector is required before
    an OFF confirmation, even if the simulator knows its hidden plant is off.
    A latched fault never resumes control when updates return.
    """
    if scenario not in SCENARIOS:
        raise ValueError("unknown virtual feedback scenario")
    plants = [VirtualPlant(p) for p in PHASES]
    regs = [VirtualRegulator(p, feedback) for p in PHASES]
    rows = {str(p): [] for p in PHASES}
    last_targets = (0., 0., 0.)
    target_since = [0]*3
    latched = False
    fault_at = confirmed_at = watchdog_at = None
    zero_streak = 0
    fault_reason = None
    last_good_l2 = None
    for t in range(DURATION_S):
        target = targets(scenario, t)
        comm = not (scenario in ("communication_recovered", "communication_persistent")
                    and t >= FAULT_AT and (scenario == "communication_persistent" or t < RECOVER_AT))
        invalid = scenario == "invalid_feedback" and FAULT_AT <= t < RECOVER_AT
        # Observation precedes this tick's output. Missing or invalid input is
        # represented as None; cached or hidden plant values are not reused.
        stale = scenario == "stale_feedback" and FAULT_AT <= t < RECOVER_AT
        raw = [(round(plant.power), plant.applied, t) if comm and not (
                invalid and plant.phase == 2) else (None, None, None) for plant in plants]
        if stale:
            raw[1] = last_good_l2
        else:
            last_good_l2 = raw[1]
        # At a 1 s synthetic report cadence a duplicate timestamp is stale.
        observed = [value if stamp == t else None for value, applied, stamp in raw]
        observed_levels = [applied if stamp == t else None for value, applied, stamp in raw]
        if not all(value is not None for value in observed) and not latched:
            latched = True
            fault_at = t
            fault_reason = ("communication_loss" if not comm else
                            "stale_feedback" if stale else "invalid_feedback")
        if latched and all(value is not None and value <= 1 for value in observed) and all(
                level == 0 for level in observed_levels):
            zero_streak += 1
            if zero_streak >= 3 and confirmed_at is None:
                confirmed_at = t
        else:
            zero_streak = 0
        # With no command communication, retain the last applied output
        # until the modeled independent watchdog acts; request != applied.
        if not comm and t - fault_at >= VIRTUAL_WATCHDOG_S:
            if watchdog_at is None:
                watchdog_at = t
            for plant in plants:
                plant.applied = 0.
        for i, (plant, reg) in enumerate(zip(plants, regs)):
            if target[i] != last_targets[i]:
                target_since[i] = t
            request = reg.step(target[i], observed[i], latched)
            if comm:
                plant.applied = request
            voltage, drift = plant.advance(scenario, t)
            available = nominal_power(plant.phase, 100) * drift * (voltage/230)**2
            rows[str(plant.phase)].append({
                "t_s": t, "target_w": target[i], "target_age_s": t-target_since[i],
                "request_pct": round(request, 5), "applied_pct": round(plant.applied, 5),
                "feedback_w": observed[i], "reported_w": raw[i][0],
                "report_t_s": raw[i][2], "reported_applied_pct": raw[i][1],
                "plant_w": round(plant.power, 3),
                "available_w": round(available, 3), "voltage_v": round(voltage, 3),
                "drift_factor": round(drift, 6), "communication": comm,
                "latched": latched,
            })
        last_targets = target
    fault = None
    if scenario in FAULTS:
        after = [r for phase in rows.values() for r in phase if r["t_s"] >= FAULT_AT]
        fault = {
            "reason": fault_reason, "detected_s": fault_at, "virtual_watchdog_s": watchdog_at,
            "zero_confirmed_s": confirmed_at,
            "shutdown": "confirmed" if confirmed_at is not None else "unconfirmed",
            "all_zero_requests_after_fault": all(r["request_pct"] == 0 for r in after),
            "no_auto_restart": all(r["latched"] and r["request_pct"] == 0 for r in after),
            "hidden_plant_off_at_end": all(p.applied == 0 and p.power <= 1 for p in plants),
        }
        should_confirm = scenario != "communication_persistent"
        expected_reason = scenario if scenario in ("invalid_feedback", "stale_feedback") else "communication_loss"
        fault["passed"] = (fault_at == FAULT_AT and fault_reason == expected_reason
                           and fault["all_zero_requests_after_fault"] and fault["no_auto_restart"]
                           and fault["hidden_plant_off_at_end"]
                           and (confirmed_at is not None) == should_confirm
                           and (not should_confirm or confirmed_at >= RECOVER_AT)
                           and (watchdog_at == FAULT_AT+VIRTUAL_WATCHDOG_S
                                if scenario.startswith("communication") else watchdog_at is None))
    # Keep one trace per five virtual seconds and all important transitions.
    markers = {0, 15, 120, 235, 335, 440, DURATION_S-1}
    if fault:
        markers.update(t for t in (fault_at, watchdog_at, confirmed_at, RECOVER_AT) if t is not None)
    return {
        "phases": {p: metric(rs) for p, rs in rows.items()},
        "fault": fault,
        "trace": {p: [r for r in rs if r["t_s"] % TRACE_INTERVAL_S == 0 or r["t_s"] in markers]
                  for p, rs in rows.items()},
    }


def virtual_feedback_test():
    report = {}
    summary = {}
    for scenario in SCENARIOS:
        closed = simulate(scenario, True)
        # Compare with the same target, plant and disturbance without feedback.
        open_loop = None if scenario in FAULTS else simulate(scenario, False)
        report[scenario] = {"feedback": closed, "open_loop": open_loop}
        phases = {}
        for p, metrics in closed["phases"].items():
            baseline = open_loop["phases"][p]["steady_mae_w"] if open_loop else None
            final = metrics["steady_mae_w"]
            phases[p] = {
                "feedback_steady_mae_w": final, "open_loop_steady_mae_w": baseline,
                "improvement_w": round(baseline-final, 2) if baseline is not None and final is not None else None,
                "feedback_feasible_mae_w": metrics["feasible_steady_mae_w"],
                "open_loop_feasible_mae_w": open_loop["phases"][p]["feasible_steady_mae_w"] if open_loop else None,
                "saturated_seconds": metrics["saturated_seconds"],
                "unreachable_seconds": metrics["unreachable_seconds"],
            }
        summary[scenario] = {"phases": phases, "fault": closed["fault"]}
    passed = all(summary[s]["fault"]["passed"] for s in FAULTS)
    return {
        "status": "completed" if passed else "failed",
        "mode": "synthetic_only",
        "eligible_for_live_curve": False, "eligible_for_live_control": False,
        "summary": {"scenarios": summary, "fault_tests_passed": passed,
                    "virtual_duration_per_scenario_s": DURATION_S,
                    "evaluation_delay_s": EVALUATION_DELAY_S},
        "model": {"algorithm": "nominal_inverse_bounded_integral_v1",
                  "sample_period_s": 1, "slew_pp_per_s": RATE_PP_S,
                  "gain_pp_per_w_per_tick": GAIN_PP_PER_W,
                  "virtual_watchdog_timeout_s": VIRTUAL_WATCHDOG_S,
                  "trace_interval_s": TRACE_INTERVAL_S,
                  "zero_confirmation": "three fresh complete virtual vectors with applied zero and <=1 W",
                  "samples": "feedback observed before tick, plant power after tick"},
        "scenarios": report,
    }
