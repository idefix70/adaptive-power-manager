"""Pure rotating virtual power allocation and synthetic feedback. No HA/device IO."""
from dataclasses import dataclass, field
import math
from .virtual_feedback import PHASES, VirtualPlant, clamp, nominal_power, nominal_level, RATE_PP_S

DEFAULT_ZERO_WAIT_S = 15
DEFAULT_HYSTERESIS_W = 25.
SYNTHETIC_RESERVE_W = 100.  # fictional test setting, never a fallback for a real helper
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
    reserve_entity: str = ""

    @classmethod
    def from_options(cls, options):
        caps = tuple(number(options.get(f"virtual_cap_w{p}", DEFAULT_CAPS[p-1])) for p in PHASES)
        wait = number(options.get("zero_wait_s", DEFAULT_ZERO_WAIT_S))
        hysteresis = number(options.get("cascade_hysteresis_w", DEFAULT_HYSTERESIS_W))
        enabled = options.get("shadow_enabled", False) is True
        entity = options.get("grid_entity") or ""
        sign = options.get("grid_sign", "unconfigured")
        reserve_entity = options.get("reserve_entity") or ""
        if (any(v is None or not 1 <= v <= 100000 for v in caps)
                or wait is None or not 0 <= wait <= 600 or int(wait) != wait
                or hysteresis is None or not 0 <= hysteresis <= 500
                or not isinstance(entity, str)
                or (entity and not entity.startswith("sensor."))
                or not isinstance(reserve_entity,str)
                or (reserve_entity and (not reserve_entity.startswith("input_number.")
                                        or not reserve_entity.split(".",1)[1]))
                or sign not in ("unconfigured", "export_positive", "export_negative")
                or (enabled and (not entity or sign == "unconfigured"))):
            raise ValueError("invalid shadow options")
        # Legacy enabled options lacking a helper are accepted for migration;
        # the shadow runner explicitly pauses, never assuming a zero reserve.
        return cls(enabled,entity,sign,caps,int(wait),hysteresis,reserve_entity)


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


def reserve_w(raw,unit):
    """Validate a user-set numeric parameter, not streaming telemetry.

    A number helper can legitimately remain unchanged for days; do not apply
    the grid report-age limit. Missing/invalid state must not become zero.
    """
    value = number(raw)
    if (isinstance(raw,bool) or value is None or value < 0
            or not isinstance(unit,str) or unit.strip().casefold()!="w"):
        return None
    return value


def usable_surplus(export,reserve):
    """Signed net export minus the user-selected reserve, clipped at zero."""
    export,reserve = number(export),number(reserve)
    if export is None or reserve is None or reserve<0:
        return None
    return max(0.,export-reserve)


def power_components(export,reserve,power):
    """Instantaneous model accounting in watts; not physical measurements.

    Capture is hypothetical reduction of positive export. Distinguish the
    portion within the usable budget, reserve erosion, and additional import.
    """
    positive=max(0.,export)
    usable=usable_surplus(export,reserve)
    capture=min(positive,power)
    usable_capture=min(usable,capture)
    return {
        "export_w":positive,
        "usable_surplus_w":usable,
        "modeled_capture_w":capture,
        "modeled_usable_capture_w":usable_capture,
        "modeled_reserve_consumption_w":max(0.,capture-usable_capture),
        "modeled_extra_import_w":max(0.,power-positive),
    }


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
    reserve = SYNTHETIC_RESERVE_W
    totals = {k.removesuffix("_w")+"_wh":0. for k in power_components(0.,reserve,0.)}
    duration = 0
    for cycle in range(4):
        # Surplus: small, then cross both stages, then brief dip, then decline
        # and a long genuine zero interval. Fourth cycle returns to L1.
        starts.append(cascade.lead)
        # The final export is positive but covered by the reserve; short
        # above/below-reserve excursions must not create spurious cycles.
        profile = [(650.,45),(2400.,45),(5100.,45),(6800.,40),
                   (reserve,min(3,max(1,wait//2))), (3000.,40),(700.,45),(reserve/2,stop)]
        for segment, (export, seconds) in enumerate(profile):
            surplus=usable_surplus(export,reserve)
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
                for key,value in power_components(export,reserve,total).items():
                    totals[key.removesuffix("_w")+"_wh"] += value/3600
                if t%5 == 0 or rotated:
                    trace.append({"t_s":t,"cycle":cycle+1,"lead":cascade.lead,"order":cascade.order,
                                  "grid_export_w":export,"reserve_w":reserve,"surplus_w":surplus,
                                  "modeled_remaining_grid_export_w":export-total,
                                  "target_w":target,"model_power_w":power,
                                  "model_cap_w":caps,"model_level_pct":tuple(model.levels),"rotated":rotated})
    # Explicit invalid-data/restart checks independent of the four-cycle result.
    probe = Cascade(lead=2)
    probe.step(2000.,DEFAULT_CAPS,0,False,wait,hysteresis)
    invalid, rotated = probe.step(None,DEFAULT_CAPS,1,False,wait,hysteresis)
    _, after_invalid = probe.step(0.,DEFAULT_CAPS,wait+2,True,wait,hysteresis)
    restarted = Cascade(lead=probe.lead,cycles=probe.cycles)
    _, after_restart = restarted.step(0.,DEFAULT_CAPS,wait+3,True,wait,hysteresis)
    # Companion probes for a winter near-zero data sequence, changing the
    # reserve while charged, and a missing helper during an active cycle.
    winter=Cascade()
    for t,export in enumerate((0.,-50.,10.,76.8,99.,100.,0.)):
        winter.step(usable_surplus(export,reserve),DEFAULT_CAPS,t,True,wait,hysteresis)
    changing=Cascade()
    before,_=changing.step(usable_surplus(500.,100.),DEFAULT_CAPS,0,False,wait,hysteresis)
    after,_=changing.step(usable_surplus(500.,250.),DEFAULT_CAPS,1,False,wait,hysteresis)
    stopped,early=changing.step(usable_surplus(500.,600.),DEFAULT_CAPS,2,False,wait,hysteresis)
    _,at_zero=changing.step(usable_surplus(500.,600.),DEFAULT_CAPS,3,True,wait,hysteresis)
    _,at_end=changing.step(usable_surplus(500.,600.),DEFAULT_CAPS,3+wait,True,wait,hysteresis)
    broken=Cascade()
    broken.step(usable_surplus(500.,100.),DEFAULT_CAPS,0,False,wait,hysteresis)
    invalid_target,invalid_rotate=broken.step(usable_surplus(500.,None),DEFAULT_CAPS,1,False,wait,hysteresis)
    _,recovered_zero=broken.step(usable_surplus(50.,100.),DEFAULT_CAPS,2+wait,True,wait,hysteresis)
    checks = {"start_sequence": starts == [1,2,3,1],
              "winter_no_spurious_cycles": not winter.active and winter.cycles==0,
              "reserve_change_immediate": sum(before)==400. and sum(after)==250. and stopped==ZERO and not early,
              "usable_zero_rotation_after_confirmation": (at_zero if wait==0 else at_end) and changing.lead==2 and changing.cycles==1,
              "invalid_reserve_no_rotation": invalid_target==ZERO and not invalid_rotate and not recovered_zero and broken.lead==1,
              "reserve_respected_by_targets": all(sum(r["target_w"])<=r["surplus_w"]+1e-6 for r in trace),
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
                       "zero_wait_s":wait,"hysteresis_w":hysteresis,"synthetic_reserve_w":reserve,
                       "nominal_model_caps_w":DEFAULT_CAPS},
            "trace":trace}
