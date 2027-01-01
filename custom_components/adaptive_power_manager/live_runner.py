"""Supervised real calibration, separate from the virtual fixture.

Software checks are NOT independent safety protection. All nonzero commands
must be gated by the manager's persisted ownership marker and local manual
authorization. No automatic regulation, no raw Modbus writes.
"""
from __future__ import annotations
import asyncio
import math
import time
from .const import PHASES, REQUIRED_PHASE, ELECTRIC_MAX_AGE
from .calibration import SETTLE_S
from .telemetry import reading
from .measurement import Acquisition, MAX_POINT_S, MAX_ACCEPTED_GAP_S

COMMAND_WAIT=4
FEEDBACK_WAIT=15
OFF_ATTEMPTS=3
OFF_WAIT=12
SAMPLE_WAIT=1
SLP_TOL=.011
ILP_TOL=.05

class LiveFault(Exception):
    def __init__(self,code,detail="",diagnostic=None):
        self.code=code
        self.diagnostic=diagnostic or {}
        super().__init__(f"{code}: {detail}" if detail else code)

class HALiveIO:
    """Only HA number entities explicitly mapped as SLP may be commanded."""
    def __init__(self,hass,mapping,boot_wall,thermal_age,pressure_guard=None,stop_requested=None):
        self.hass=hass
        self.mapping=dict(mapping)
        self.boot_wall=boot_wall
        self.thermal_age=thermal_age
        self.ambiguous_nonzero=False
        self.pressure_guard=pressure_guard
        self.stop_requested=stop_requested
        self.last_pressure=None

    def wall(self):
        return time.time()

    def mono(self):
        return time.monotonic()

    async def sleep(self,seconds):
        await asyncio.sleep(seconds)

    def read(self):
        wall=self.wall()
        result={}
        for key in [f"{k}{p}" for p in PHASES for k in REQUIRED_PHASE]+["bottom","top"]:
            state=self.hass.states.get(self.mapping.get(key,""))
            ts=getattr(state,"last_reported",None)
            result[key]=reading(key,state.state if state else None,
                state.attributes.get("unit_of_measurement") if state else None,
                ts.timestamp() if ts else None,wall,self.boot_wall,
                temperature_max_age=self.thermal_age)
        return wall,result

    def check_pressure(self):
        if self.pressure_guard is not None:
            self.last_pressure=self.pressure_guard()
        return self.last_pressure

    def validate_commands(self):
        ids=[self.mapping.get(f"slp{p}") for p in PHASES]
        if len(set(ids))!=3 or any(not isinstance(e,str) or not e.startswith("number.") for e in ids):
            raise LiveFault("invalid_actuator_mapping")
        if not self.hass.services.has_service("number","set_value"):
            raise LiveFault("number_service_unavailable")
        for p,e in zip(PHASES,ids):
            state=self.hass.states.get(e)
            attrs=state.attributes if state else {}
            try:
                lo,hi,step=(float(attrs[k]) for k in ("min","max","step"))
                if not all(math.isfinite(x) for x in (lo,hi,step)):
                    raise ValueError()
                if (lo!=0 or hi!=100 or step<=0 or
                        abs(.5/step-round(.5/step))>1e-6 or
                        attrs.get("unit_of_measurement")!="%"):
                    raise ValueError()
            except (ValueError,TypeError,KeyError,OverflowError):
                raise LiveFault("incompatible_setpoint_range",f"L{p}")

    async def command(self,p,value):
        if (p not in PHASES or not math.isfinite(value) or not 0<=value<=100
                or abs(value*2-round(value*2))>1e-8):
            raise LiveFault("invalid_command")
        entity=self.mapping.get(f"slp{p}")
        if not isinstance(entity,str) or not entity.startswith("number."):
            raise LiveFault("invalid_actuator_mapping",f"L{p}")
        if value!=0:
            if self.stop_requested is not None and self.stop_requested():raise LiveFault("manual_abort")
            self.check_pressure()
        # A failed/timeout nonzero service call is ambiguous: a delayed write
        # may still reach hardware. Never claim a confirmed final shutdown in
        # this run in that case, even if subsequent telemetry appears zero.
        try:
            await asyncio.wait_for(self.hass.services.async_call("number","set_value",
                {"entity_id":entity,"value":float(value)},blocking=True),COMMAND_WAIT)
        except (Exception,asyncio.CancelledError):
            if value!=0:
                self.ambiguous_nonzero=True
            raise

class LiveRunner:
    def __init__(self,io,profile,limit,margin,stop_requested):
        self.io=io
        self.profile=profile
        self.limit=limit
        self.margin=margin
        self.stop_requested=stop_requested
        self.started=io.mono()
        self.start_wall=io.wall()
        self.shutdown_result={"status":"not_checked"}
        self.zero_confirmations=0
        self.timing=None
        self.last_attempt=None

    def _clock(self):
        elapsed=self.io.mono()-self.started
        if abs((self.io.wall()-self.start_wall)-elapsed)>2:
            raise LiveFault("clock_changed")
        if self.stop_requested():
            raise LiveFault("manual_abort")
        check=getattr(self.io,"check_pressure",None)
        if check is not None:check()
        if elapsed>=self.profile.max_run_minutes*60:
            raise LiveFault("run_timeout")
        return elapsed

    @staticmethod
    def _require(r,key):
        if r is None or not r.fresh or r.value is None or not math.isfinite(r.value) or r.reported is None:
            raise LiveFault("invalid_or_stale_telemetry",key,
                {"source":key,"status":r.status if r else "missing",
                 "value":r.value if r else None,"age_s":r.age if r else None,
                 "unit":r.unit if r else None})
        return r.value

    def _phase(self,readings,p,*,limits=True):
        values={k:self._require(readings.get(f"{k}{p}"),f"{k}{p}") for k in REQUIRED_PHASE}
        if not 0<=values["slp"]<=100 or not 0<=values["ilp"]<=100:
            raise LiveFault("invalid_feedback",f"L{p}")
        if limits:
            l=self.profile.limits[p]
            for key,lo,hi,unit in (("vp",l.min_voltage_v,l.max_voltage_v,"V"),
                                  ("ap",-.02,l.max_current_a,"A"),
                                  ("wp",-2,l.max_power_w,"W")):
                val=values[key]
                if not lo<=val<=hi:
                    raise LiveFault("electrical_limit",
                        f"L{p} {key.upper()}={val:g} {unit}, allowed {lo:g}..{hi:g} {unit}",
                        {"phase":p,"source":f"{key}{p}","value":val,"unit":unit,
                         "min":lo,"max":hi,"violated":"min" if val<lo else "max"})
        return values

    @staticmethod
    def _is_off(v):
        return (abs(v["slp"])<=.01 and abs(v["ilp"])<=.01 and
                abs(v["wp"])<=2 and abs(v["ap"])<=.02)

    def _guard(self,readings,target=None,confirmed=False):
        for k in ("bottom","top"):
            v=self._require(readings.get(k),k)
            if v>=self.limit-self.margin:
                raise LiveFault("temperature_high",f"{k}={v:g} °C, limit {self.limit-self.margin:g} °C",
                    {"source":k,"value":v,"unit":"°C","max_exclusive":self.limit-self.margin})
        for p in PHASES:
            v=self._phase(readings,p)
            if target is None or p!=target.phase:
                if not self._is_off(v):
                    raise LiveFault("unexpected_active_phase",f"L{p}",{"phase":p,"values":v})
            else:
                x=target.percentage
                if v["slp"]>x+SLP_TOL or v["ilp"]>x+ILP_TOL:
                    raise LiveFault("unexpected_feedback",f"L{p}",{"phase":p,"target":x,"values":v})
                if confirmed and (abs(v["slp"]-x)>SLP_TOL or abs(v["ilp"]-x)>ILP_TOL):
                    raise LiveFault("feedback_lost",f"L{p}",{"phase":p,"target":x,"values":v})
                if x==0 and not self._is_off(v):
                    raise LiveFault("zero_target_not_off",f"L{p}",{"phase":p,"target":x,"values":v})

    def preflight(self):
        self._clock()
        self.io.validate_commands()
        _,r=self.io.read()
        self._guard(r)

    @staticmethod
    def _stamps(r,p):
        return tuple(r[f"{k}{p}"].reported for k in REQUIRED_PHASE)

    async def shutdown(self):
        """Best effort zero to EVERY phase, followed by new measured feedback.

        Runs despite abort, thermal/electrical limit, deadline or missing
        telemetry. Does not claim independence from HA/communication.
        """
        for attempt in range(1,OFF_ATTEMPTS+1):
            after={}
            errors=[]
            for p in PHASES:
                after[p]=self.io.wall()
                try:
                    await self.io.command(p,0)
                    after[p]=self.io.wall()
                except Exception as exc:
                    errors.append(f"L{p}: {type(exc).__name__}")
            deadline=self.io.mono()+OFF_WAIT
            previous=None
            good=0
            reason="zero_not_confirmed"
            while self.io.mono()<deadline:
                try:
                    _,r=self.io.read()
                    all_off=all(self._is_off(self._phase(r,p,limits=False)) for p in PHASES)
                    stamps=tuple(t for p in PHASES for t in self._stamps(r,p))
                    if not all_off or not all(t>after[p] for p in PHASES for t in self._stamps(r,p)):
                        previous=None;good=0
                    elif previous is None or all(a>b for a,b in zip(stamps,previous)):
                        previous=stamps;good+=1
                        if good>=2 and not errors:
                            if self.io.ambiguous_nonzero:
                                self.shutdown_result={"status":"unconfirmed","reason":"ambiguous_nonzero_write",
                                    "attempts":attempt,"zero_feedback_observed":True}
                                return False
                            self.zero_confirmations+=1
                            self.shutdown_result={"status":"confirmed","attempts":attempt,"reason":None,
                                                  "verified_at":self.io.wall()}
                            return True
                except Exception as exc:
                    previous=None;good=0;reason=str(exc)
                await self.io.sleep(SAMPLE_WAIT)
            if errors:
                reason="; ".join(errors)
        self.shutdown_result={"status":"unconfirmed","attempts":OFF_ATTEMPTS,"reason":reason}
        return False

    async def measure(self,target,boundary=False):
        self.last_attempt={"phase":target.phase,"stage":target.stage,"target":target.percentage,
                           "raw":[],"details":{"maximum_point_s":MAX_POINT_S}}
        self._clock()
        # Already zero from initial preflight / previous completed point.
        # Check before issuing any command: never silently take over heating.
        _,r=self.io.read()
        self._guard(r)
        if not await self.shutdown():
            raise LiveFault("shutdown_unconfirmed",self.shutdown_result["reason"])
        self.preflight()
        command_wall=self.io.wall()
        command_mono=self.io.mono()
        self.last_attempt["details"]["command_t"]=command_wall
        try:
            await self.io.command(target.phase,target.percentage)
            acknowledged_wall=self.io.wall()
        except Exception as exc:
            raise LiveFault("command_failed",type(exc).__name__) from exc
        deadline=self.io.mono()+FEEDBACK_WAIT
        confirmed=None
        while self.io.mono()<deadline:
            self._clock()
            _,r=self.io.read()
            self._guard(r,target)
            v=self._phase(r,target.phase)
            if (abs(v["slp"]-target.percentage)<=SLP_TOL and abs(v["ilp"]-target.percentage)<=ILP_TOL
                    and all(t>acknowledged_wall for t in self._stamps(r,target.phase))):
                confirmed=self.io.mono()
                break
            await self.io.sleep(SAMPLE_WAIT)
        if confirmed is None:
            raise LiveFault("feedback_timeout",f"L{target.phase}")
        self.last_attempt["details"]["feedback_confirmed_t"]=self.io.wall()
        while self.io.mono()-confirmed<SETTLE_S:
            self._clock()
            _,r=self.io.read()
            self._guard(r,target,confirmed=True)
            await self.io.sleep(SAMPLE_WAIT)
        window=self.timing.begin(target,boundary) if self.timing else None
        acquisition=Acquisition(window)
        self.last_attempt["raw"]=acquisition.rows
        previous=None
        # Maximum time from the original command, including feedback and
        # minimum settling time. No automatic re-command/retry. All guards
        # continue to run on every poll until the all-phase zero request.
        deadline=command_mono+MAX_POINT_S
        try:
            while self.io.mono()<deadline:
                self._clock()
                wall,r=self.io.read()
                self._guard(r,target,confirmed=True)
                stamps=self._stamps(r,target.phase)
                if previous is None or all(a>b for a,b in zip(stamps,previous)):
                    if all(t>command_wall and 0<=wall-t<=8 for t in stamps):
                        v=self._phase(r,target.phase)
                        row=dict(t=wall,**v,bottom=r["bottom"].value,top=r["top"].value,
                                 reports={k:r[f"{k}{target.phase}"].reported for k in REQUIRED_PHASE},
                                 thermal_reports={k:r[k].reported for k in ("bottom","top")},mode="live")
                        if acquisition.rows and not 0<wall-acquisition.rows[-1]["t"]<=MAX_ACCEPTED_GAP_S:
                            acquisition.rows.append(row)
                            raise LiveFault("measurement_data_gap",f"L{target.phase}")
                        previous=stamps
                        if acquisition.add(row,self.io.mono()):
                            break
                await self.io.sleep(SAMPLE_WAIT)
            if acquisition.selected is None:
                diag=acquisition.diagnostics()
                assessment=diag["last_full_window"]
                if assessment is not None:
                    raise LiveFault("measurement_stability_timeout",
                        f"L{target.phase} {target.percentage:g}%, spread {assessment['power_spread_w']:.2f} W, trend {assessment['power_half_median_delta_w']:.2f} W",diag)
                raise LiveFault("measurement_window_timeout",f"L{target.phase} {target.percentage:g}%",diag)
        finally:
            self.last_attempt["details"].update(acquisition.diagnostics())
        if not await self.shutdown():
            raise LiveFault("shutdown_unconfirmed",self.shutdown_result["reason"])
        safety={"shutdown":dict(self.shutdown_result)}
        if window is not None:
            meta=acquisition.metadata()
            meta["settling_duration_s"]=acquisition.monotonic[acquisition.start_index]-confirmed
            safety["measurement_window"]=meta
            self.last_attempt["details"]["measurement_window"]=meta
        return acquisition.selected,command_wall,safety
