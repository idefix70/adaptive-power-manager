"""Virtual-only calibration sequencer and fault-injection laboratory.

No Home Assistant state access, service API, network transport, real actuator
adapter or runtime setting for enabling physical operation exists here. Limits
below belong to the synthetic plant, NOT to any electrical installation.
"""
from __future__ import annotations

import math
from .calibration import SETTLE_S, WINDOW_S, synthetic_phase_sample
from .const import PHASES, REQUIRED_PHASE
from .measurement import Acquisition, MAX_POINT_S

SCENARIOS = ("normal", "overtemperature", "communication_loss")
# Virtual test fixtures only; not safe limits or defaults for a real plant.
VIRTUAL_POWER_MAX = 2500.0
VIRTUAL_CURRENT_MAX = 12.0
VIRTUAL_VOLTAGE_RANGE = (210.0, 250.0)
FEEDBACK_TIMEOUT = 10
ZERO_ATTEMPTS = 3
ZERO_WINDOW = 8
ZERO_REQUIRED = 2


class VirtualFault(Exception):
    """A synthetic safety or measurement failure."""
    def __init__(self, code, detail=""):
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class VirtualAbort(VirtualFault):
    def __init__(self):
        super().__init__("manual_abort")


class VirtualPlant:
    """All commands change only a private in-memory simulation dictionary."""
    def __init__(self, scenario="normal", limit=95, margin=2):
        if scenario not in SCENARIOS:
            raise ValueError("Invalid simulation scenario")
        self.scenario = scenario
        self.limit = limit
        self.margin = margin
        self.clock = 0
        self.levels = {p: 0. for p in PHASES}
        self.commands = []
        self._active_since = None
        self.fault_injected = False

    def command(self, phase, value):
        self.commands.append((self.clock, phase, value))
        if self.fault_injected and self.scenario == "communication_loss":
            raise VirtualFault("communication_loss", "virtual command unavailable")
        if phase not in PHASES or not math.isfinite(value) or not 0 <= value <= 100:
            raise VirtualFault("invalid_command")
        self.levels[phase] = float(value)
        self._active_since = self.clock if value >= 20 else self._active_since
        if not any(self.levels.values()):
            self._active_since = None
        return self.clock

    def sample(self):
        self.clock += 1
        if (self.scenario != "normal" and not self.fault_injected
                and self._active_since is not None
                and self.clock - self._active_since >= 20):
            self.fault_injected = True
        if self.fault_injected and self.scenario == "communication_loss":
            raise VirtualFault("communication_loss", "virtual telemetry unavailable")
        top = self.limit - self.margin if self.fault_injected and self.scenario == "overtemperature" else 65.
        rows = {}
        for p in PHASES:
            x = self.levels[p]
            voltage = 230 + .15*math.sin(self.clock/9)
            rows[p] = synthetic_phase_sample(p,x,self.clock,voltage,45.,top)
        return rows


class VirtualCalibrationRunner:
    """Execute the proposed workflow with virtual feedback and bounded cleanup.

    Deliberately constructs/accepts only the virtual fixture. Do not bind this
    code to real hardware: thermal/electrical limits, independent shutdown,
    verified feedback timing and safe device behavior are not established.
    """
    def __init__(self, limit, margin, scenario="normal", *, fixture=None):
        self.plant = fixture if fixture is not None else VirtualPlant(scenario, limit, margin)
        if not isinstance(self.plant, VirtualPlant):
            raise TypeError("Only a virtual simulation fixture is supported")
        self.limit = limit
        self.margin = margin
        self.scenario = self.plant.scenario
        self.shutdown_result = {"status":"not_checked", "attempts":0}
        self.zero_confirmations = 0
        self.timing=None
        self.last_attempt=None
        self.fault = None

    @staticmethod
    def _off_values(r):
        return (abs(r["slp"]) <= .01 and abs(r["ilp"]) <= .05
                and abs(r["wp"]) <= 2 and abs(r["ap"]) <= .02)

    def _electrical(self, rows, after=None, *, enforce_virtual_limits=True):
        if set(rows) != set(PHASES):
            raise VirtualFault("missing_phase")
        for p,r in rows.items():
            if r.get("mode") != "simulation":
                raise VirtualFault("non_virtual_sample")
            t = r.get("t")
            if not isinstance(t,(int,float)) or not math.isfinite(t) or t != self.plant.clock:
                raise VirtualFault("invalid_timestamp",f"L{p}")
            for k in REQUIRED_PHASE:
                v = r.get(k); report = r.get("reports",{}).get(k)
                if (not isinstance(v,(int,float)) or not math.isfinite(v)
                        or not isinstance(report,(int,float)) or not math.isfinite(report)
                        or not 0 <= t-report <= 8 or after is not None and report <= after):
                    raise VirtualFault("stale_or_invalid_electrical",f"L{p}/{k}")
            if not (0 <= r["slp"] <= 100 and 0 <= r["ilp"] <= 100):
                raise VirtualFault("invalid_feedback",f"L{p}")
            if enforce_virtual_limits and (not -2 <= r["wp"] <= VIRTUAL_POWER_MAX
                    or not -.02 <= r["ap"] <= VIRTUAL_CURRENT_MAX
                    or not VIRTUAL_VOLTAGE_RANGE[0] <= r["vp"] <= VIRTUAL_VOLTAGE_RANGE[1]):
                raise VirtualFault("virtual_electrical_limit",f"L{p}")

    def _thermal(self, rows):
        # Both temperature readings must be valid; the fixture provides one
        # report per virtual second. This timing is NOT a real safety limit.
        for k in ("bottom","top"):
            r = rows[1]
            v = r.get(k); report = r.get("reports",{}).get(k)
            if (not isinstance(v,(int,float)) or not math.isfinite(v)
                    or not -10 <= v <= 120 or not isinstance(report,(int,float))
                    or not math.isfinite(report) or not 0 <= r["t"]-report <= 8):
                raise VirtualFault("stale_or_invalid_temperature",k)
            if v >= self.limit-self.margin:
                raise VirtualFault("overtemperature",k)

    def _guard(self, rows, target=None, command_time=None, *, confirmed=False):
        self._electrical(rows, command_time)
        self._thermal(rows)
        for p,r in rows.items():
            if target is None or p != target.phase:
                if not self._off_values(r):
                    raise VirtualFault("unexpected_active_phase",f"L{p}")
            else:
                x = target.percentage
                if r["slp"] > x+.011 or r["ilp"] > x+.05:
                    raise VirtualFault("unexpected_feedback",f"L{p}")
                if confirmed and (abs(r["slp"]-x)>.011 or abs(r["ilp"]-x)>.05):
                    raise VirtualFault("feedback_lost",f"L{p}")
                if x == 0 and not self._off_values(r):
                    raise VirtualFault("zero_target_not_off",f"L{p}")

    def _check_abort(self, stop_requested):
        if stop_requested():
            raise VirtualAbort()

    def shutdown(self):
        """Always try zero on each phase, even if another zero command fails.

        Require consecutive independently timestamped post-command reports of
        zero setpoint, feedback, power and current. Hot temperatures do not
        prevent virtual cleanup. No acknowledgement is never called success.
        """
        last_error = "zero_not_confirmed"
        # Each call requires entirely new post-command evidence.
        for attempt in range(1, ZERO_ATTEMPTS+1):
            after=self.plant.clock
            command_failed=False
            for p in PHASES:
                try:
                    self.plant.command(p,0)
                except VirtualFault as exc:
                    command_failed=True
                    last_error=str(exc)
            previous=None
            good=0
            for _ in range(ZERO_WINDOW):
                try:
                    rows=self.plant.sample()
                    # A voltage bound or hot tank must not prevent reporting
                    # that all virtual outputs are actually off.
                    self._electrical(rows,after,enforce_virtual_limits=False)
                    stamps=tuple(rows[p]["reports"][k] for p in PHASES for k in REQUIRED_PHASE)
                    if not all(self._off_values(r) for r in rows.values()):
                        good=0;previous=None;last_error="zero_not_confirmed"
                        continue
                    if previous is not None and not all(a>b for a,b in zip(stamps,previous)):
                        good=0;previous=None;last_error="repeated_zero_feedback"
                        continue
                    previous=stamps
                    good+=1
                    if good>=ZERO_REQUIRED and not command_failed:
                        self.zero_confirmations+=1
                        self.shutdown_result={"status":"confirmed","attempts":attempt,
                                              "virtual_t":self.plant.clock,"reason":None}
                        return True
                except VirtualFault as exc:
                    last_error=str(exc);good=0;previous=None
        self.shutdown_result={"status":"unconfirmed","attempts":ZERO_ATTEMPTS,
                              "virtual_t":self.plant.clock,"reason":last_error}
        return False

    def measure(self,target,stop_requested,boundary=False):
        """One virtual point: off check, command, feedback, settle, sample, off."""
        self.last_attempt={"phase":target.phase,"stage":target.stage,"target":target.percentage,
                           "raw":[],"details":{"maximum_point_s":MAX_POINT_S}}
        self._check_abort(stop_requested)
        if not self.shutdown():
            raise VirtualFault("shutdown_unconfirmed",self.shutdown_result["reason"])
        self._check_abort(stop_requested)
        # Recheck thermal/electric state immediately before the virtual command.
        self._guard(self.plant.sample())
        command_time=self.plant.command(target.phase,target.percentage)
        self.last_attempt["details"]["command_t"]=command_time
        confirmed_time=None
        for _ in range(FEEDBACK_TIMEOUT):
            self._check_abort(stop_requested)
            rows=self.plant.sample()
            self._guard(rows,target,command_time)
            r=rows[target.phase]
            if abs(r["slp"]-target.percentage)<=.011 and abs(r["ilp"]-target.percentage)<=.05:
                confirmed_time=self.plant.clock
                break
        if confirmed_time is None:
            raise VirtualFault("feedback_timeout",f"L{target.phase}")
        # Full settle time after confirmed feedback, not merely after sending.
        while self.plant.clock < confirmed_time+SETTLE_S:
            self._check_abort(stop_requested)
            rows=self.plant.sample()
            self._guard(rows,target,command_time,confirmed=True)
        self.last_attempt["details"]["feedback_confirmed_t"]=confirmed_time
        window=self.timing.begin(target,boundary) if self.timing else None
        acquisition=Acquisition(window)
        self.last_attempt["raw"]=acquisition.rows
        try:
            while self.plant.clock-command_time<MAX_POINT_S:
                self._check_abort(stop_requested)
                if acquisition.add(rows[target.phase],self.plant.clock):
                    break
                rows=self.plant.sample()
                self._guard(rows,target,command_time,confirmed=True)
            if acquisition.selected is None:
                raise VirtualFault("measurement_stability_timeout",f"L{target.phase} {target.percentage:g}%")
        finally:
            self.last_attempt["details"].update(acquisition.diagnostics())
        if not self.shutdown():
            raise VirtualFault("shutdown_unconfirmed",self.shutdown_result["reason"])
        measured=acquisition.selected
        safety={"feedback_confirmed_t":confirmed_time,
            "measurement_start_t":measured[0]["t"],"measurement_end_t":measured[-1]["t"],
            "shutdown":dict(self.shutdown_result)}
        if window is not None:
            meta=acquisition.metadata()
            meta["settling_duration_s"]=measured[0]["t"]-confirmed_time
            safety["measurement_window"]=meta
            self.last_attempt["details"]["measurement_window"]=meta
        return measured,command_time,safety

    def details(self):
        return {"scenario":self.scenario,"virtual_seconds":self.plant.clock,
                "fault_injected":self.plant.fault_injected,"zero_confirmations":self.zero_confirmations,
                "shutdown":dict(self.shutdown_result),"fault":self.fault}
