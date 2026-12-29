"""Pure rotating virtual power allocation and synthetic feedback. No HA/device IO."""
from dataclasses import dataclass, field
import math
from .virtual_feedback import PHASES, VirtualPlant, clamp, nominal_power, nominal_level, RATE_PP_S

DEFAULT_ZERO_WAIT_S = 15
DEFAULT_HYSTERESIS_W = 25.
DEFAULT_CAPS = tuple(nominal_power(p, 100.) for p in PHASES)
ZERO = (0., 0., 0.)
MAX_GRID_AGE_S = 10
ROTATION_EVENT = "shadow_cascade_rotation"
SAMPLE_EVENT = "shadow_cascade_sample"


def number(value):
    try:
        v = float(value)
        return v if math.isfinite(v) else None
    except (ValueError, TypeError, OverflowError):
        return None


@dataclass(frozen=True)
class ShadowConfig:
    enabled: bool = False
    grid_entity: str = ""
    sign: str = "unconfigured"
    caps: tuple = DEFAULT_CAPS
    zero_wait_s: int = DEFAULT_ZERO_WAIT_S
    hysteresis_w: float = DEFAULT_HYSTERESIS_W

    @classmethod
    def from_options(cls, options):
        caps = tuple(number(options.get(f"virtual_cap_w{p}", DEFAULT_CAPS[p-1])) for p in PHASES)
        wait = number(options.get("zero_wait_s", DEFAULT_ZERO_WAIT_S))
        hysteresis = number(options.get("cascade_hysteresis_w", DEFAULT_HYSTERESIS_W))
        enabled = options.get("shadow_enabled", False) is True
        entity = options.get("grid_entity") or ""
        sign = options.get("grid_sign", "unconfigured")
        if (any(v is None or not 1 <= v <= 100000 for v in caps)
                or wait is None or not 0 <= wait <= 600 or int(wait) != wait
                or hysteresis is None or not 0 <= hysteresis <= 500
                or not isinstance(entity, str)
                or (entity and not entity.startswith("sensor."))
                or sign not in ("unconfigured", "export_positive", "export_negative")
                or (enabled and (not entity or sign == "unconfigured"))):
            raise ValueError("invalid shadow options")
        return cls(enabled,entity,sign,caps,int(wait),hysteresis)


def grid_export(raw, unit, reported, now, first_after, sign):
    """Signed actual export in W (negative = import). Never replace missing by 0."""
    value, stamp = number(raw), number(reported)
    if (value is None or stamp is None or stamp <= first_after
            or stamp > now + 2 or now-stamp > MAX_GRID_AGE_S
            or sign not in ("export_positive", "export_negative")):
        return None
    unit = (unit or "").strip().casefold()
    if unit == "kw":
        value *= 1000
    elif unit != "w":
        return None
    return (value if sign == "export_positive" else -value) if math.isfinite(value) else None


@dataclass
class Cascade:
    lead: int = 1
    cycles: int = 0
    active: bool = False
    engaged: int = 0
    zero_since: float | None = None
    last_stamp: float | None = None

    @property
    def order(self):
        return tuple((self.lead - 1 + i) % 3 + 1 for i in range(3))

    def interrupt(self):
        """A missing interval, fault or restart is not a regular end of cycle."""
        self.active = False
        self.engaged = 0
        self.zero_since = None
        self.last_stamp = None

    def step(self, surplus, caps, stamp, confirmed_zero, wait=DEFAULT_ZERO_WAIT_S,
             hysteresis=DEFAULT_HYSTERESIS_W):
        """Allocate watts, in order; an additional phase requires spare margin.
        Rotation requires a regular active cycle and advancing, confirmed zero
        reports. The lead is persisted by the caller before publishing a rotation.
        """
        if (number(surplus) is None or number(stamp) is None
                or len(caps)!=3 or any(number(c) is None or c<=0 for c in caps)
                or self.last_stamp is not None and stamp < self.last_stamp):
            self.interrupt()
            return ZERO, False
        fresh = self.last_stamp is None or stamp > self.last_stamp
        self.last_stamp = stamp
        if surplus <= 0:
            self.engaged = 0
            if not confirmed_zero:
                self.zero_since = None
            elif self.active and fresh:
                if self.zero_since is None:
                    self.zero_since = stamp
                if stamp - self.zero_since >= wait:
                    self.lead = self.lead % 3 + 1
                    self.cycles += 1
                    self.interrupt()
                    # Keep last zero report so duplicate messages cannot advance.
                    self.last_stamp = stamp
                    return ZERO, True
            return ZERO, False
        self.zero_since = None
        self.active = True
        rest = float(surplus)
        targets = [0., 0., 0.]
        count = 0
        for i, p in enumerate(self.order):
            if rest <= 1e-8:
                break
            if i > 0 and i >= self.engaged and rest < hysteresis:
                break
            targets[p-1] = min(rest, caps[p-1])
            rest -= targets[p-1]
            count += 1
        self.engaged = count
        return tuple(targets), False


@dataclass
class Model:
    """One bounded virtual feedback experiment, scaled by assumed capacities."""
    caps: tuple = DEFAULT_CAPS
    plants: list = field(default_factory=lambda: [VirtualPlant(p) for p in PHASES])
    levels: list = field(default_factory=lambda: [0.]*3)
    last_targets: list = field(default_factory=lambda: [0.]*3)

    def off(self):
        self.plants = [VirtualPlant(p) for p in PHASES]
        self.levels = [0.]*3
        self.last_targets = [0.]*3

    def confirmed_zero(self):
        return all(p.power <= 1. and p.applied == 0. for p in self.plants)

    def available(self, t, scenario):
        vals = []
        for i,p in enumerate(self.plants):
            d,v = p.disturb(scenario,t)
            # Known only inside this fictional model: never a real inferred limit.
            vals.append(self.caps[i] * d * (v/230)**2)
        return tuple(vals)

    def step(self, targets, t, scenario="nominal"):
        available = self.available(t,scenario)
        powers = []
        for i, p in enumerate(self.plants):
            target = targets[i]
            base = nominal_power(p.phase, 100.)
            if target <= 0:
                level = 0.
            else:
                # Nominal feedforward change plus bounded integral correction.
                # No hardware gains or real power measurements.
                ff = nominal_level(p.phase, target / self.caps[i] * base)
                last_ff = nominal_level(p.phase, self.last_targets[i] / self.caps[i] * base)
                desired = self.levels[i] + ff-last_ff + .004*(target-p.power)
                level = clamp(clamp(desired,self.levels[i]-RATE_PP_S,self.levels[i]+RATE_PP_S))
            p.applied = self.levels[i] = level
            self.last_targets[i] = target
            expected = nominal_power(p.phase,level)/base*available[i]
            p.power += (expected-p.power)/(2+p.phase)
            if level == 0 and p.power < .01:
                p.power = 0.
            powers.append(p.power)
        return tuple(powers)


def virtual_cascade_test(wait=DEFAULT_ZERO_WAIT_S,hysteresis=DEFAULT_HYSTERESIS_W):
    """Four complete synthetic cycles, short dips and interrupted data.
    Simulated runs never read or write the persistent shadow lead.
    """
    # Ensure configured delays up to 600 s have time to confirm a regular stop.
    stop = wait + 50
    cascade = Cascade()
    model = Model()
    starts, rotations, trace = [], [], []
    phase_seconds = [0]*3
    energy = [0.]*3
    totals = {"export_wh":0., "modeled_capture_wh":0., "modeled_extra_import_wh":0.}
    duration = 0
    for cycle in range(4):
        # Surplus: small, then cross both stages, then brief dip, then decline
        # and a long genuine zero interval. Fourth cycle returns to L1.
        starts.append(cascade.lead)
        profile = [(650.,45),(2400.,45),(5100.,45),(6800.,40),
                   (0.,min(3,max(1,wait//2))), (3000.,40),(700.,45),(0.,stop)]
        for segment, (surplus, seconds) in enumerate(profile):
            for _ in range(seconds):
                t = duration
                duration += 1
                caps = tuple(min(a,b) for a,b in zip(model.caps,model.available(t,"voltage_and_drift")))
                target, rotated = cascade.step(surplus,caps,t,model.confirmed_zero(),wait,hysteresis)
                power = model.step(target,t,"voltage_and_drift")
                if rotated:
                    rotations.append({"t_s":t,"next_lead":cascade.lead,"cycle":cycle+1,"segment":segment})
                for i in range(3):
                    phase_seconds[i] += target[i] > 0
                    energy[i] += power[i]/3600
                total = sum(power)
                totals["export_wh"] += surplus/3600
                totals["modeled_capture_wh"] += min(surplus,total)/3600
                totals["modeled_extra_import_wh"] += max(0,total-surplus)/3600
                if t%5 == 0 or rotated:
                    trace.append({"t_s":t,"cycle":cycle+1,"lead":cascade.lead,"order":cascade.order,
                                  "surplus_w":surplus,"target_w":target,"model_power_w":power,
                                  "model_cap_w":caps,"model_level_pct":tuple(model.levels),"rotated":rotated})
    # Explicit invalid-data/restart checks independent of the four-cycle result.
    probe = Cascade(lead=2)
    probe.step(2000.,DEFAULT_CAPS,0,False,wait,hysteresis)
    invalid, rotated = probe.step(None,DEFAULT_CAPS,1,False,wait,hysteresis)
    _, after_invalid = probe.step(0.,DEFAULT_CAPS,wait+2,True,wait,hysteresis)
    restarted = Cascade(lead=probe.lead,cycles=probe.cycles)
    _, after_restart = restarted.step(0.,DEFAULT_CAPS,wait+3,True,wait,hysteresis)
    checks = {"start_sequence": starts == [1,2,3,1],
              "only_regular_zero_rotated": len(rotations)==4 and all(r["segment"]==7 for r in rotations),
              "following_lead": cascade.lead==2,
              "invalid_zero_without_rotation": invalid==ZERO and not rotated and not after_invalid and probe.lead==2,
              "restart_zero_without_rotation": not after_restart and restarted.lead==2,
              "final_model_zero": model.confirmed_zero()}
    # A short drop to zero may be truly zero only when the model decays; model
    # zero confirmation must be from the virtual applied output AND power.
    return {"status":"completed" if all(checks.values()) else "failed",
            "mode":"synthetic_only","eligible_for_live_control":False,"eligible_for_live_curve":False,
            "summary":{"start_sequence":starts,"rotations":rotations,"checks":checks,"duration_s":duration,
                       "next_lead":cascade.lead,"active_seconds_by_phase":phase_seconds,
                       "virtual_energy_wh_by_phase":[round(v,3) for v in energy],
                       **{k:round(v,3) for k,v in totals.items()},
                       "zero_wait_s":wait,"hysteresis_w":hysteresis,"nominal_model_caps_w":DEFAULT_CAPS},
            "trace":trace}
