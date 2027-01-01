"""Explicit, supervised, single-phase-at-a-time hardware PV experiment.

Only the deliberately fictional surplus is injected into the test policy.
Real WP, all electrical/thermal checks and actual grid reports remain real.
The existing LiveRunner guard, number command and all-phase shutdown are
reused. No publication of test data as a real calibration curve.
"""
from collections import deque
from dataclasses import dataclass
import math
from statistics import median

from .calibration import Target
from .cascade import ShadowConfig, MAX_GRID_AGE_S, reserve_w, usable_surplus
from .const import PHASES, REQUIRED_PHASE
from .economic_comparison import Tariffs
from .grid_cadence import percentile
from .grid_source import PairProgress, read_grid
from .live_runner import LiveFault, COMMAND_WAIT, FEEDBACK_WAIT, OFF_ATTEMPTS, OFF_WAIT, SLP_TOL, ILP_TOL, SAMPLE_WAIT
from .response_policy import FeedbackPolicy, nominal_watts, shortened_age_limit
from .strategy_optimization import Trend
from .virtual_feedback import nominal_power
from .meter_freeze import MeterFreezeMonitor

START_EVENT="hardware_pv_test_started"
PHASE_EVENT="hardware_pv_test_phase"
RESULT_EVENT="hardware_pv_test_result"
ENERGY_LIMIT_WH=10000.
MAX_TEST_SECONDS=900.
MAX_RECORDS=2400
ACTIVE_FREEZE_SECONDS=60.
# Fictional requested surplus relative to each phase's configured model
# cap. A deliberate zero interval precedes/follows each phase; no concurrent
# active phases in this first experiment.
STEPS=((10,0.),(30,.20),(35,.55),(35,.80),(30,.35),(20,0.))
PHASE_SECONDS=sum(x[0] for x in STEPS)
# Optional, separately armed test. Same length, lower maximum fictional
# budget than the reference, with a zero interruption and 10–20 s plateaus.
# Neither profile is provided to the regulator ahead of the current time.
VARIABLE_STEPS=((10,0.),(15,.20),(12,.50),(10,.25),(14,.65),(10,.30),
                (12,.55),(10,0.),(15,.40),(12,.65),(10,.25),(10,.45),(20,0.))
TEST_PROFILES={"reference_steps":STEPS,"variable_steps":VARIABLE_STEPS}
# Fixed, explicitly armed comparison policies, never a production setting.
ADAPTIVE_TEST_POLICIES={"adaptive_750":(750.,.90),"adaptive_1000":(1000.,.95)}


@dataclass(frozen=True)
class TestPlan:
    config: ShadowConfig
    reserve: float
    tariffs: Tariffs
    caps: tuple
    envelope_w: float
    max_seconds: float
    cleanup_seconds: float
    profile_name: str="reference_steps"
    strategy_name: str="default"

    @property
    def steps(self):
        return TEST_PROFILES[self.profile_name]

    @property
    def phase_seconds(self):
        return sum(x[0] for x in self.steps)

    @classmethod
    def from_settings(cls,config,reserve,tariffs,profile,profile_name="reference_steps",strategy_name="default"):
        if profile_name not in TEST_PROFILES:
            raise LiveFault("test_profile_invalid")
        if strategy_name!="default" and (strategy_name not in ADAPTIVE_TEST_POLICIES or profile_name!="variable_steps"):
            raise LiveFault("test_strategy_invalid")
        if not math.isfinite(reserve) or not 0<=reserve<=100000:
            raise LiveFault("test_reserve_invalid")
        caps=tuple(min(config.caps[p-1],profile.limits[p].max_power_w) for p in PHASES)
        # Conservative planning envelope, not a physical guarantee. Use all
        # phases' approved W and voltage*current limits, even though only one
        # phase at a time will be commanded. Reserve time for zero retries
        # and the operator-confirmed independent watchdog.
        power=sum(max(l.max_power_w,l.max_voltage_v*l.max_current_a) for l in profile.limits.values())
        max_seconds=min(MAX_TEST_SECONDS,profile.max_run_minutes*60.)
        cleanup=profile.watchdog_timeout_s+OFF_ATTEMPTS*(3*COMMAND_WAIT+OFF_WAIT)+COMMAND_WAIT
        if max_seconds<3*sum(s[0] for s in TEST_PROFILES[profile_name])+60:
            raise LiveFault("test_profile_duration_too_short")
        if not math.isfinite(power) or power<=0 or power*(max_seconds+cleanup)/3600>=ENERGY_LIMIT_WH:
            raise LiveFault("test_energy_envelope_too_large")
        return cls(config,reserve,tariffs,caps,power,max_seconds,cleanup,profile_name,strategy_name)

    def metadata(self):
        meta={"energy_ceiling_wh":ENERGY_LIMIT_WH,"planned_power_envelope_w":self.envelope_w,
                "planned_upper_wh":round(self.envelope_w*(self.max_seconds+self.cleanup_seconds)/3600,3),
                "max_test_seconds":self.max_seconds,"cleanup_allowance_seconds":self.cleanup_seconds,
                "profile_name":self.profile_name,"synthetic_phase_seconds":self.phase_seconds,"synthetic_steps":list(self.steps),
                "reserve_w":self.reserve,"virtual_caps_w":self.caps,
                "tariffs_eur_kwh":{"import":self.tariffs.import_eur_kwh,"export":self.tariffs.export_eur_kwh},
                "concurrent_phases":1,"energy_is_estimate":True,
                "physical_energy_cap_not_guaranteed":True}
        if self.strategy_name!="default":
            rise,headroom=ADAPTIVE_TEST_POLICIES[self.strategy_name]
            meta["strategy"]={"name":self.strategy_name,"rise_limit_w":rise,"observed_headroom_fraction":headroom,
                              "existing_reaction_wait_is_minimum":True,"wp_response_gate":True}
        return meta

    def gross(self,p,elapsed):
        for seconds,fraction in self.steps:
            if elapsed<seconds:
                return self.reserve+fraction*self.caps[p-1] if fraction>0 else 0.
            elapsed-=seconds
        return 0.


def prepare_test(manager,profile,profile_name="reference_steps",strategy_name="default"):
    """Snapshot only valid, existing local options; never change settings."""
    try:
        options=dict(getattr(manager.entry,"options",{}))
        config=ShadowConfig.from_options(options)
        tariffs=Tariffs.from_options(options)
    except (ValueError,TypeError) as exc:
        raise LiveFault("test_options_invalid") from exc
    if (not config.grid_entity or config.sign=="unconfigured" or
            any(e and e in manager.mapping.values() for e in (config.grid_entity,config.import_entity))):
        raise LiveFault("test_grid_not_configured")
    helper=manager.hass.states.get(config.reserve_entity) if config.reserve_entity else None
    reserve=reserve_w(helper.state if helper else None,helper.attributes.get("unit_of_measurement") if helper else None)
    if reserve is None:
        raise LiveFault("test_reserve_invalid")
    return TestPlan.from_settings(config,reserve,tariffs,profile,profile_name,strategy_name)


class RecordingIO:
    """Wrap existing LiveIO. Logging may never obstruct any zero command/read.

    Only owner-authorized nonzero commands for the current phase are passed
    through to the existing explicitly mapped HALiveIO number service.
    """
    def __init__(self,base,grid_reader,plan):
        self.base=base
        self.grid_reader=grid_reader
        self.plan=plan
        self.permitted=False
        self.phase=None
        self.context={"stage":"preflight","synthetic_surplus_w":0.}
        self.grid=None
        self.rows=[]
        self.commands=[]
        self.dropped=0
        self.energy_wh=0.
        self.energy_covered_s=0.
        self.energy_unknown_s=0.
        self.previous=None

    def __getattr__(self,key):
        return getattr(self.base,key)

    def read(self):
        wall,r=self.base.read()
        t=self.base.mono()
        try:
            self.grid=self.grid_reader(wall)
        except Exception:
            self.grid=(None,(),{},"test_grid_read_failed")
        try:
            wp=[r.get(f"wp{p}") for p in PHASES]
            valid=all(x is not None and x.fresh and x.value is not None and math.isfinite(x.value) for x in wp)
            value=sum(max(0.,x.value) for x in wp) if valid else None
            if self.previous is not None:
                last,old=self.previous
                dt=t-last
                if 0<dt<=2.5 and old is not None and value is not None:
                    self.energy_wh+=old*dt/3600.
                    self.energy_covered_s+=dt
                elif dt>0:
                    self.energy_unknown_s+=dt
            self.previous=(t,value)
            def val(x):
                return {"value":x.value,"reported":x.reported,"status":x.status} if x else None
            row={"wall":wall,"mono":t,"phase":self.phase,**self.context,
                 "actual_grid_net_w":self.grid[0],"actual_grid_reports":self.grid[1],
                 "actual_grid_reason":self.grid[3],"actual_grid_components":self.grid[2],"actual_heater_power_w":value,
                 "pressure":getattr(self.base,"last_pressure",None),
                 "readings":{k:val(r.get(k)) for k in (*[f"{a}{p}" for p in PHASES for a in REQUIRED_PHASE],"bottom","top")}}
            if len(self.rows)<MAX_RECORDS:
                self.rows.append(row)
            else:
                self.dropped+=1
        except Exception:
            # Unknown accounting is a fault for continuation, but may
            # never prevent the underlying guard's zero verification.
            self.dropped+=1
        return wall,r

    async def command(self,p,value):
        if value!=0 and (not self.permitted or p!=self.phase):
            raise LiveFault("test_command_not_authorized")
        event={"wall":self.wall(),"mono":self.mono(),"phase":p,"percentage":value}
        self.commands.append(event)
        try:
            await self.base.command(p,value)
            event["ack_wall"]=self.wall()
        except BaseException as exc:
            event["error"]=type(exc).__name__
            raise

    def energy(self):
        return {"measured_heater_energy_wh_estimate":round(self.energy_wh,5),
                "covered_seconds":round(self.energy_covered_s,3),"unknown_seconds":round(self.energy_unknown_s,3),
                "estimated_cost_if_all_grid_eur":round(self.energy_wh*self.plan.tariffs.import_eur_kwh/1000.,5),
                "dropped_records":self.dropped}


class HardwarePVTest:
    """Guarded test adapter; single-phase capture_fast with real WP feedback.

    Command confirmation is serialized; during downward transitions the
    original guard checks the higher authorized old/new target envelope,
    then requires fresh exact feedback at the new target. For a zero
    decision, the original all-phase confirmed shutdown is mandatory.
    """
    def __init__(self,runner,plan,grid_reader,settings_ok=lambda:True,progress=lambda data:None,evidence=None):
        self.runner=runner
        self.plan=plan
        self.evidence=evidence
        self.adaptive=evidence if plan.strategy_name!="default" else None
        if plan.strategy_name!="default" and (plan.strategy_name not in ADAPTIVE_TEST_POLICIES
                or plan.profile_name!="variable_steps" or not getattr(evidence,"adaptive_test_only",False)):
            raise LiveFault("test_adaptive_evidence_required")
        self.last_direction="up"
        self.confirmation_lags=deque(maxlen=4)
        self.model=None
        self.model_ack=None
        self.io=RecordingIO(runner.io,grid_reader,plan)
        runner.io=self.io
        self.settings_ok=settings_ok
        self.progress=progress
        self.grid_progress=PairProgress()
        self.cadence=deque(maxlen=40)
        self.last_grid_pair=None
        self.phase=None
        self.level=0.
        self.pending=None
        self.policy=None
        self.trend=None
        self.last_feedback=None
        self.last_vector_stamps=None
        self.last_vector_grid=None
        self.completed=[]
        self.transitions=[]
        self.phase_start=None
        self.not_before_wall=None
        self.active_freeze=MeterFreezeMonitor(minimum_seconds=ACTIVE_FREEZE_SECONDS)

    def _clock(self):
        elapsed=self.runner._clock()
        if elapsed>=self.plan.max_seconds:
            raise LiveFault("test_time_limit")
        if (self.plan.envelope_w*(elapsed+self.plan.cleanup_seconds)/3600>=ENERGY_LIMIT_WH or
                self.io.energy_wh+self.plan.envelope_w*self.plan.cleanup_seconds/3600>=ENERGY_LIMIT_WH):
            raise LiveFault("test_energy_budget_reached")
        if self.io.dropped:
            raise LiveFault("test_recording_failed")
        if not self.settings_ok():
            raise LiveFault("test_settings_changed")
        return elapsed

    def _grid(self,wall):
        net,stamps,context,reason=self.io.grid
        if net is None or reason or not stamps or any(s is None or s>wall for s in stamps):
            raise LiveFault("test_grid_invalid",reason or "future_or_missing_report")
        stamp=self.grid_progress.update(stamps)
        if stamp is None:
            raise LiveFault("test_grid_regressed")
        if self.last_grid_pair is None or stamp>self.last_grid_pair:
            if self.last_grid_pair is not None:
                gap=stamp-self.last_grid_pair
                if not 0<gap<=MAX_GRID_AGE_S:
                    raise LiveFault("test_grid_gap")
                self.cadence.append(gap)
            self.last_grid_pair=stamp
        learned=percentile(self.cadence,.5) if len(self.cadence)>=5 else None
        age_limit=shortened_age_limit("capture_fast",learned,MAX_GRID_AGE_S)
        if not 0<=wall-stamp<age_limit:
            raise LiveFault("test_grid_pair_stale")
        return stamp,stamps==self.grid_progress.last_pair,learned,age_limit

    def preflight(self):
        self._clock()
        self.runner.preflight()
        wall,_=self.io.read()
        self._grid(wall)

    def authorize(self):
        """Called only after durable controller ownership and start record."""
        self.io.permitted=True

    def _target(self,value):
        return Target(self.phase,value,"hardware_test") if value else None

    def _freeze_guard(self,r,wall):
        if self.level>0 or self.pending is not None:
            self.active_freeze.process(r,wall,self.io.mono())
            if self.active_freeze.status=="suspected":
                raise LiveFault("meter_group_unchanged_60s",diagnostic=self.active_freeze.last_incident)
        else:
            self.active_freeze=MeterFreezeMonitor(minimum_seconds=ACTIVE_FREEZE_SECONDS)

    def _guard(self,r,wall):
        if self.pending is None:
            self.runner._guard(r,self._target(self.level),confirmed=True)
            self._freeze_guard(r,wall)
            return
        prev,new,ack,deadline=self.pending
        self.runner._guard(r,self._target(max(prev,new)),confirmed=False)
        v=self.runner._phase(r,self.phase)
        if min(abs(v["slp"]-prev),abs(v["slp"]-new))>SLP_TOL:
            raise LiveFault("test_unexpected_setpoint",f"L{self.phase}")
        if (abs(v["slp"]-new)<=SLP_TOL and abs(v["ilp"]-new)<=ILP_TOL
                and all(s>ack for s in self.runner._stamps(r,self.phase))):
            self.runner._guard(r,self._target(new),confirmed=True)
            self.transitions.append({"phase":self.phase,"old_pct":prev,"new_pct":new,"ack_wall":ack,
                                     "feedback_confirmed_wall":wall})
            if self.adaptive:
                self.confirmation_lags.append(wall-ack)
            self.pending=None
        elif self.io.mono()>=deadline:
            raise LiveFault("feedback_timeout",f"L{self.phase}")
        self._freeze_guard(r,wall)

    def _levels(self,value):
        return tuple(value if p==self.phase else 0. for p in PHASES)

    async def _zero(self,reason):
        # Even if the measured feedback looks off, actual zero is verified
        # using the original all-phase shutdown, including post-command WP/AP.
        self.io.context={"stage":"shutdown","synthetic_surplus_w":0.,"reason":reason}
        self.io.permitted=False
        if not await self.runner.shutdown():
            raise LiveFault("shutdown_unconfirmed",self.runner.shutdown_result.get("reason") or "")
        self.level=0.
        self.pending=None
        self.active_freeze=MeterFreezeMonitor(minimum_seconds=ACTIVE_FREEZE_SECONDS)
        self.model_ack=None
        self.confirmation_lags.clear()
        self.last_direction="up"
        if self.policy:
            self.policy.reset()
        self.trend=Trend()
        self.last_feedback=None
        self.last_vector_stamps=None
        self.last_vector_grid=None
        self.not_before_wall=self.io.wall()
        # Continue only with explicit run ownership still held.
        self.io.permitted=True

    def _quantized_level(self,budget):
        # The nominal inverse is approximate: choose the largest permitted
        # half-percent grid point directly to avoid decrementing a held
        # command because of bisection rounding. Never command a dead zone.
        if budget<=0:
            return 0.
        p=self.phase
        cap=self.plan.caps[p-1]
        def watts(level):
            return cap*nominal_power(p,level)/nominal_power(p,100.)
        lo,hi=0,200
        while lo<hi:
            mid=(lo+hi+1)//2
            if watts(mid/2.)<=budget+1e-8:
                lo=mid
            else:
                hi=mid-1
        return lo/2. if watts(lo/2.)>0 else 0.

    def _modeled_power(self,level,voltage):
        if self.model:
            return self.model.upper(level,voltage)
        return sum(nominal_watts(self.plan.caps,self._levels(level)))

    def _supported_level(self,budget,voltage):
        level=self.model.level(budget,voltage)
        return self.adaptive.clamp(self.phase,level) if self.adaptive else level

    def _model_budget(self,raw,measured,voltage,wall,fresh,wp_stamp=None):
        """Use measured knots and actual WP, never spend unobserved power.

        Only positive model bias is carried forward; lower-than-model WP
        cannot lower the model estimate or authorize beyond measured range.
        A single bounded rise follows a fully advancing, post-ack vector.
        """
        current=self.model.upper(self.level,voltage)
        bias=max(0.,measured-current) if self.level else 0.
        budget=max(0.,raw-bias)
        if measured>raw:
            return min(self.level,self._supported_level(budget,voltage))
        wait=self.model.reaction_s
        # First real A/B comparison preserves the old pacing minimum; slow
        # measured confirmations can lengthen it, never shorten it. The
        # independent electrical/thermal, feedback and stale limits are unchanged.
        if self.adaptive and self.confirmation_lags:
            wait=max(wait,median(self.confirmation_lags))
        if (not fresh or (self.model_ack is not None and wall-self.model_ack<wait)
                or self.adaptive and not self.adaptive.wp_ready(self.phase,self.level,voltage,measured,
                                                                wp_stamp,self.model_ack,self.last_direction)):
            return min(self.level,self._supported_level(budget,voltage))
        # Cap a rise in predicted watts and by observed reserve headroom.
        # Do not consume the 50 W (or other configured) reserve itself.
        rise,headroom=ADAPTIVE_TEST_POLICIES.get(self.plan.strategy_name,(500.,.8))
        budget=min(budget,current+rise,current+headroom*max(0.,raw-measured))
        return self._supported_level(budget,voltage)

    async def _command(self,new,observed):
        self._clock()
        if new==self.level:
            return
        if new<=0:
            await self._zero("zero_target")
            return
        if self.pending is not None:
            raise LiveFault("test_command_overlap")
        if self.adaptive and new!=self.adaptive.clamp(self.phase,new):
            raise LiveFault("test_adaptive_target_outside_support")
        old=self.level
        issue=self.io.mono()
        self.io.context["requested_pct"]=new
        # Recheck real conditions immediately before any nonzero request.
        wall,r=self.io.read()
        grid_stamp,complete,_,age_limit=self._grid(wall)
        self.runner._guard(r,self._target(old),confirmed=True)
        self._clock()
        v=self.runner._phase(r,self.phase)
        measured=max(0.,v["wp"])
        gross=self.plan.gross(self.phase,self.io.mono()-self.phase_start)
        raw=usable_surplus(gross,self.plan.reserve)
        if measured>gross or raw<=0:
            if old>0:
                await self._zero("newer_zero_or_import")
            return
        modeled=self._modeled_power(new,v["vp"])
        current=self._modeled_power(old,v["vp"])
        bias=max(0.,measured-current) if self.model and old else 0.
        if modeled+bias>raw+1e-8:
            if old>0:
                await self._zero("newer_surplus_drop")
            return
        if new>old and (not complete or grid_stamp!=self.last_vector_grid or
                        measured>observed[self.phase-1]+1e-8):
            # The decision was made on an earlier full vector. Defer a
            # rise if fresh evidence changed before the service request.
            return
        if self.adaptive and new>old:
            # Recheck the extra WP-response gate and rise/headroom cap
            # immediately before a larger request. Never delay a reduction
            # or zero for this additional readiness test.
            stamps=(*self.runner._stamps(r,self.phase),grid_stamp)
            fresh=(complete and min(stamps)>self.not_before_wall and 0<=wall-min(stamps)<age_limit
                   and self.last_vector_stamps is not None
                   and all(a>=b for a,b in zip(stamps,self.last_vector_stamps)))
            if (new!=self.adaptive.clamp(self.phase,new)
                    or new>self._model_budget(min(raw,self.plan.caps[self.phase-1]),measured,v["vp"],
                                               wall,fresh,r[f"wp{self.phase}"].reported)+1e-8):
                return
        try:
            await self.io.command(self.phase,new)
        except Exception as exc:
            raise LiveFault("command_failed",type(exc).__name__) from exc
        ack=self.io.wall()
        if self.model:
            self.last_direction="up" if new>old else "down"
            self.model_ack=ack
            # Both grid and heater report streams must advance beyond the
            # service acknowledgement before the next increase is possible.
            self.not_before_wall=ack
        else:
            self.policy.command(issue,self._levels(old),self._levels(new),observed,self.plan.caps)
        self.level=new
        self.pending=(old,new,ack,self.io.mono()+FEEDBACK_WAIT)

    def _summary(self,gross=None,wp=None):
        elapsed=self.io.mono()-self.runner.started
        return {"phase":self.phase,"requested_pct":self.level,"pending_feedback":self.pending is not None,
                "synthetic_surplus_w":gross,"real_phase_wp_w":wp,
                "actual_grid_net_w":self.io.grid[0] if self.io.grid else None,"completed_phases":list(self.completed),
                "elapsed_s":round(elapsed,2),
                "conservative_elapsed_envelope_wh":round(self.plan.envelope_w*elapsed/3600.,3),
                **self.io.energy()}

    async def run_phase(self,p):
        if p not in PHASES or p in self.completed or not self.io.permitted:
            raise LiveFault("test_phase_not_authorized")
        self.phase=p
        self.io.phase=p
        self.model=self.evidence.phases[p-1] if self.evidence else None
        self.model_ack=None
        self.confirmation_lags.clear()
        self.last_direction="up"
        self.policy=FeedbackPolicy("capture_fast")
        self.trend=Trend()
        self.grid_progress.reset()
        self.last_grid_pair=None
        self.cadence.clear()
        self.last_feedback=self.last_vector_stamps=self.last_vector_grid=None
        self.level=0.
        self.pending=None
        self.phase_start=self.io.mono()
        self.not_before_wall=self.io.wall()
        self.preflight()
        while self.io.mono()-self.phase_start<self.plan.phase_seconds:
            self._clock()
            now=self.io.mono()
            gross=self.plan.gross(p,now-self.phase_start)
            self.io.context={"stage":"profile","synthetic_surplus_w":gross,"requested_pct":self.level}
            wall,r=self.io.read()
            grid_stamp,complete,learned,age_limit=self._grid(wall)
            self._guard(r,wall)
            v=self.runner._phase(r,p)
            measured=max(0.,v["wp"])
            wp=tuple(measured if a==p else 0. for a in PHASES)
            stamp_values=self.runner._stamps(r,p)
            stamps=(*stamp_values,grid_stamp)
            fresh=(complete and min(stamps)>self.not_before_wall and
                    (self.last_vector_stamps is None or
                     all(a>b for a,b in zip(stamps,self.last_vector_stamps))))
            raw_now=usable_surplus(gross,self.plan.reserve)
            current=self._modeled_power(self.level,v["vp"])
            # An actual import is expected in this separately armed test.
            # Only the fictional surplus minus real measured WP forms the
            # test regulator's net. The actual grid meter is still required
            # and logged; the real guard is never fed synthetic telemetry.
            if self.level>0 and (raw_now<=0 or measured>gross or
                    self.pending is not None and current>raw_now+1e-6):
                await self._zero("synthetic_zero_or_import")
            elif self.pending is None and self.model:
                # Always brake on the current budget; rising decisions use
                # only full advancing post-command evidence and its age.
                decision_raw=raw_now
                up=False
                if fresh:
                    stamp=now-(wall-min(stamps))
                    if not 0<=now-stamp<age_limit:
                        raise LiveFault("test_feedback_vector_stale")
                    sample_gross=self.plan.gross(p,max(0.,stamp-self.phase_start))
                    decision_raw=min(raw_now,usable_surplus(sample_gross,self.plan.reserve))
                    self.last_feedback=stamp
                    self.last_vector_stamps=stamps
                    self.last_vector_grid=grid_stamp
                    up=True
                elif self.level>0 and (self.last_feedback is None or now-self.last_feedback>=age_limit):
                    # Do not declare a response stale simply because the
                    # command acknowledgement is newer than the last vector;
                    # however its post-ack age remains bounded by the same
                    # pre-existing freshness limit, not the learned wait.
                    if self.model_ack is None or wall-self.model_ack>=age_limit:
                        raise LiveFault("test_feedback_vector_stale")
                desired=self._model_budget(min(decision_raw,self.plan.caps[p-1]),measured,v["vp"],wall,up,
                                           r[f"wp{p}"].reported)
                if desired!=self.level:
                    await self._command(desired,wp)
            elif self.pending is None:
                budget=min(current,raw_now)
                up=False
                if fresh:
                    stamp=now-(wall-min(stamps))
                    if not 0<=now-stamp<age_limit:
                        raise LiveFault("test_feedback_vector_stale")
                    sample_gross=self.plan.gross(p,max(0.,stamp-self.phase_start))
                    self.trend.observe(stamp,sample_gross)
                    net=sample_gross-measured
                    budget,up=self.policy.budget(now,stamp,net,wp,self._levels(self.level),
                        self._levels(self.level),usable_surplus(sample_gross,self.plan.reserve),
                        self.trend.falling_w_s,learned,self.plan.caps,self.plan.reserve)
                    self.last_feedback=stamp
                    self.last_vector_stamps=stamps
                    self.last_vector_grid=grid_stamp
                    if net<0:
                        budget=0.
                        up=False
                elif self.level>0 and (self.last_feedback is None or now-self.last_feedback>=age_limit):
                    raise LiveFault("test_feedback_vector_stale")
                budget=min(budget,raw_now,self.plan.caps[p-1])
                desired=self._quantized_level(budget)
                if not up:
                    desired=min(desired,self.level)
                if desired!=self.level:
                    await self._command(desired,wp)
            self.progress(self._summary(gross,measured))
            await self.io.sleep(SAMPLE_WAIT)
        await self._zero("phase_complete")
        self.completed.append(p)
        self.progress(self._summary(0.,0.))

    async def shutdown(self):
        self.io.permitted=False
        self.io.context={"stage":"final_shutdown","synthetic_surplus_w":0.}
        return await self.runner.shutdown()
