"""Read-only comparison on actual grid/electrical reports, fictional heater feedback.

No HA actuator API, no production curve, no live guard writes. The two legs
have independent virtual state and rotation. Missing evidence is a pause,
not an assertion that real or virtual heating stopped.
"""
from collections import deque
from copy import copy
from dataclasses import dataclass, replace
import logging
import math
import uuid

from .cascade import Cascade, ZERO, power_components
from .const import PHASES
from .hardware_pv_cascade_live import RISE_W, HEADROOM, MAX_PAIR_SKEW
from .hardware_pv_cascade_optimization import (StableSurplus, MAX_REPORT_AGE,
    VOLTAGE_HISTORY_S, VOLTAGE_MARGIN_FRACTION, _advanced, _held_out_ratios, _local_ratio, load_cases)
from .hardware_pv_dynamics import _load, _nominal
from .hardware_pv_response import Plant
from .hardware_pv_test import FEEDBACK_WAIT, OFF_WAIT
from .live_config import LiveProfile
from .live_runner import LiveFault

EVENT="shadow_guarded_sample"
ROTATION="shadow_guarded_rotation"
POLICIES=("restart","adaptive_guarded")
_LOGGER=logging.getLogger(__name__)


@dataclass(frozen=True)
class Vector:
    t: float
    gross: float
    reserve: float
    voltage: tuple
    electrical: tuple
    grid: tuple
    actual_import: bool=False

    @property
    def budget(self):
        return 0. if self.actual_import else max(0.,self.gross-self.reserve)


def load_shadow_evidence(db,profile,temp_limit,margin,caps):
    """Match both completed tiers and current approved profile; use upper tier only."""
    archive=_load(db.observer)
    if not archive or archive[1][1][2:4]!=(temp_limit,margin):
        raise ValueError("temperature_settings_differ_from_archive")
    low,high=load_cases(db.observer,db.calibration)
    if high.profile!=profile or low.profile!=profile:
        raise ValueError("profile_differs_from_archive")
    # Validate the archive under its own original settings, then constrain
    # the virtual experiment to the CURRENT budget without extending the
    # proven dynamic support. Higher virtual caps cannot release new levels.
    levels=[];upper=[]
    for p in PHASES:
        g=high.evidence.phases[p-1];v=profile.limits[p].max_voltage_v
        budget=min(caps[p-1],profile.limits[p].max_power_w)
        x=min(high.plan.levels[p-1],high.evidence.clamp(p,g.level(budget,v)))
        if x<=0:raise ValueError("current_virtual_cap_below_supported_range")
        levels.append(x);upper.append(g.upper(x,v))
    if tuple(levels)==high.plan.levels:return high
    constrained=replace(high.plan,parallel=replace(high.plan.parallel,levels=tuple(levels)),upper_w=tuple(upper))
    return replace(high,plan=constrained)


class Leg:
    def __init__(self,case,policy,reserve,lead=1,cycles=0):
        self.case=case;self.policy=policy;self.ev=case.evidence
        self.caps=case.plan.levels
        self.maxv=tuple(case.profile.limits[p].max_voltage_v for p in PHASES)
        self.wait=max(g.reaction_s for g in self.ev.phases)
        self.ratios=_held_out_ratios(case,None)
        self.gate=StableSurplus(reserve,self.wait,True)
        self.cascade=Cascade(lead,cycles)
        self.reset()
        self.stats=dict(covered_s=0.,usable_surplus_wh=0.,modeled_usable_capture_wh=0.,
            modeled_extra_import_wh=0.,modeled_reserve_consumption_wh=0.,modeled_heat_wh=0.,
            peak_extra_import_w=0.,qualified_s=0.,adaptive_rises=0,positive_commands=0,
            interruptions=0,feedback_timeouts=0,scope_limited_s=0.)

    def reset(self):
        self.cascade.interrupt()
        self.plants=[Plant(f) for f in self.ev.fits]
        self.plant_history=[deque([copy(p)]) for p in self.plants]
        self.gate=StableSurplus(self.gate.reserve,self.wait,True)
        self.levels=list(ZERO);self.active=list(ZERO);self.power=ZERO;self.reports=ZERO
        self.pending=None;self.zero=None;self.anchor=None
        self.last_pair=None;self.last_seen=None;self.last_t=None;self.last_budget=None;self.last_eval=None
        self.last_command=-math.inf;self.fresh_after=-math.inf
        self.history=deque();self.planning=self.maxv;self.last_voltage=None
        self.qualified=False;self.reason="waiting_for_fresh_zero_anchor"
        self.last_action=None;self.actions=[];self.fault=None

    def interrupt(self):
        if self.last_t is not None:self.stats["interruptions"]+=1
        self.reset()

    def watts(self,p,x,v):
        return self.ev.phases[p].upper(x,v)

    def target(self,p,w,v):
        return min(self.caps[p],self.ev.clamp(p+1,self.ev.phases[p].level(max(0.,w),v)))

    def plant_at(self,p,t):
        # A late HA report must never use a future virtual command.
        for plant in reversed(self.plant_history[p]):
            if plant.ack<=t:return plant
        raise ValueError("report_before_retained_model_history")

    def at(self,p,t):
        return self.plant_at(p,t).at(t)

    def issue(self,p,x,t,reason):
        old=self.levels[p]
        if x>0 and (self.pending is not None or self.zero is not None or self.fault
                    or self.ev.clamp(p+1,x)!=x or x>self.caps[p]):
            raise ValueError("invalid_virtual_command")
        if x>old and self.watts(p,x,self.maxv[p])-self.watts(p,old,self.maxv[p])>RISE_W+1e-6:
            raise ValueError("virtual_rise_limit")
        self.levels[p]=x
        if x>0:self.plants[p].power_factor=_local_ratio(self.ratios,p,x)
        self.plants[p].command(t,x)
        h=self.plant_history[p];h.append(copy(self.plants[p]))
        while len(h)>1 and h[1].ack<t-2*MAX_REPORT_AGE:h.popleft()
        self.last_command=self.fresh_after=t
        self.last_action={"phase":p+1,"old_pct":old,"new_pct":x,"reason":reason,
                          "adaptive_voltage":self.qualified and x>old}
        self.actions.append(self.last_action)
        if x>0:self.stats["positive_commands"]+=1
        if x>old and self.qualified:self.stats["adaptive_rises"]+=1

    def off(self,t,reason):
        self.pending=None
        for p in range(3):self.issue(p,0.,t,reason)
        self.zero={"ack":t,"count":0}
        self.anchor=None
        self.reason=reason

    def energy(self,v):
        if self.last_eval is not None:
            t,gross,reserve,power,qualified,scope=self.last_eval
            dt=v.t-t
            if 0<dt<=2.5:
                self.stats["covered_s"]+=dt
                for k,amount in power_components(gross,reserve,power).items():
                    name=k.removesuffix("_w")+"_wh"
                    if name in self.stats:self.stats[name]+=amount*dt/3600.
                self.stats["modeled_heat_wh"]+=power*dt/3600.
                self.stats["peak_extra_import_w"]=max(self.stats["peak_extra_import_w"],max(0.,power-max(0.,gross)))
                self.stats["qualified_s"]+=dt if qualified else 0.
                self.stats["scope_limited_s"]+=dt if scope else 0.
        scope=v.budget>sum(self.watts(p,x,self.maxv[p]) for p,x in enumerate(self.caps))
        # Counterfactual energy uses the actually reported signed net; an
        # import flag prevents rises independently of the net accounting.
        self.last_eval=(v.t,v.gross,v.reserve,sum(self.power),self.qualified,scope)

    def step(self,v,zero_wait):
        t=v.t;budget=v.budget
        pair=v.electrical+v.grid
        self.last_action=None;self.actions=[]
        if self.last_t is not None and (not 0<t-self.last_t<=2.5 or
                len(pair)!=len(self.last_seen) or any(a<b-.001 for a,b in zip(pair,self.last_seen))):
            self.interrupt()
        new=self.last_pair is None or _advanced(pair,self.last_pair)
        self.last_t=t;self.last_seen=pair
        self.power=tuple(self.plants[p].at(t)*(v.voltage[p]/230.)**2 for p in range(3))
        if new:
            self.last_pair=pair
            self.reports=tuple(self.at(p,v.electrical[p*5+2])*(v.voltage[p]/230.)**2 for p in range(3))
            self.history.append((t,v.voltage));self.last_voltage=v.voltage
        while self.history and t-self.history[0][0]>VOLTAGE_HISTORY_S:self.history.popleft()
        qualified=self.gate.update(t,budget,v.electrical,v.grid,not self.fault)
        self.qualified=bool(self.policy=="adaptive_guarded" and qualified and self.history)
        self.planning=tuple(min(self.maxv[p],self.last_voltage[p]+max(
            VOLTAGE_MARGIN_FRACTION*self.last_voltage[p],2*(max(x[p] for _,x in self.history)-min(x[p] for _,x in self.history))))
            for p in range(3)) if self.qualified else self.maxv
        if not self.fault:self.energy(v)
        if new:
            self.cascade.record_power(self.reports,tuple(self.plant_at(p,v.electrical[p*5+2]).level for p in range(3)))
        prior=self.last_budget;self.last_budget=budget
        rotated=False
        if self.fault:
            self.reason=self.fault;return rotated
        if any(not 0<=w<=self.case.profile.limits[p].max_power_w for p,w in zip(PHASES,self.reports)):
            self.off(t,"modeled_power_limit");self.fault="modeled_power_limit"
            return rotated
        if self.zero is not None:
            z=self.zero
            if new and min(v.electrical)>z["ack"] and max(self.reports)<=2.:
                z["count"]+=1
                if z["count"]>=2:
                    self.zero=None;self.active=list(ZERO);self.anchor=t;self.fresh_after=t
            elif new:z["count"]=0
            if self.zero is not None:
                if t-z["ack"]>=OFF_WAIT:
                    self.fault="modeled_zero_timeout";self.stats["feedback_timeouts"]+=1
                self.reason=self.fault or "waiting_for_modeled_zero"
                return rotated
        # First use also requires two fully advancing verified idle report pairs.
        if self.anchor is None:
            self.reason="waiting_for_fresh_zero_anchor"
            if new:self.off(t,"initial_virtual_zero")
            return rotated
        if budget<=0:
            if any(self.levels) or self.pending:
                self.off(t,"zero_budget")
            else:
                _,rotated=self.cascade.step(0.,(1.,)*3,min(pair),True,zero_wait,0.)
                self.reason="zero_budget"
            return rotated
        self.cascade.zero_since=None
        self.cascade.active=True
        if sum(self.reports)>max(0.,v.gross) or (self.pending and self.pending["new"]>self.pending["old"]
                                               and prior is not None and budget<prior):
            self.off(t,"positive_budget_reset");return rotated
        if self.pending:
            p=self.pending["p"];ack=self.pending["ack"];x=self.pending["new"]
            direction="up" if x>self.pending["old"] else "down"
            if new and min(v.electrical)>ack:
                if x:
                    expected=_nominal(self.ev.fits[p].curve,x,v.voltage[p])
                    if (t-ack>=self.wait and v.electrical[p*5+2]>=ack+self.ev.fits[p].shapes[direction]["typical"].settled
                            and self.reports[p]>2 and abs(self.reports[p]-expected)<=max(25.,.12*expected)):
                        self.active[p]=x;self.pending=None
                elif self.reports[p]<=2.:
                    self.pending["zeros"]+=1
                    if self.pending["zeros"]>=2:self.active[p]=0.;self.pending=None
                else:self.pending["zeros"]=0
            if self.pending and t-ack>=(OFF_WAIT if not x else FEEDBACK_WAIT):
                self.stats["feedback_timeouts"]+=1
                self.off(t,"modeled_feedback_timeout")
                self.fault="modeled_feedback_timeout"
            self.reason=self.fault or "waiting_for_modeled_feedback"
            return rotated
        order=tuple(p-1 for p in self.cascade.order)
        desired=list(ZERO);remaining=budget
        for p in order:
            bias=max(0.,self.reports[p]-self.watts(p,self.active[p],self.planning[p])) if self.active[p] else 0.
            desired[p]=self.target(p,remaining-bias,self.planning[p])
            remaining=max(0.,remaining-self.watts(p,desired[p],self.planning[p])-bias)
            if desired[p]<self.caps[p]:break
        drops=[p for p in reversed(order) if desired[p]<self.active[p]]
        if drops:
            p=drops[0];old=self.active[p];x=desired[p]
            self.issue(p,x,t,"reduce_tail")
            self.pending={"p":p,"old":old,"new":x,"ack":t,"zeros":0}
            self.reason="reduce_tail";return rotated
        self.reason="stable_voltage_planning" if self.qualified else "conservative_voltage_planning"
        if not new or min(pair)<=self.fresh_after or v.gross-sum(self.reports)<=v.reserve or t-self.last_command<self.wait-.001:
            return rotated
        for p in order:
            old=self.active[p]
            if desired[p]<=old:continue
            if any(self.active[q]!=self.caps[q] for q in order[:order.index(p)]):break
            committed=sum(max(self.reports[q],self.watts(q,self.active[q],self.planning[q])) for q in range(3))
            allowed=min(self.watts(p,desired[p],self.planning[p]),self.watts(p,old,self.planning[p])+RISE_W,
                        self.watts(p,old,self.planning[p])+HEADROOM*max(0.,budget-committed))
            x=min(self.target(p,allowed,self.planning[p]),self.target(p,self.watts(p,old,self.maxv[p])+RISE_W,self.maxv[p]))
            if x>old:
                self.issue(p,x,t,"rise");self.pending={"p":p,"old":old,"new":x,"ack":t,"zeros":0}
            break
        return rotated

    def data(self):
        usable=self.stats["usable_surplus_wh"]
        return {"lead_phase":self.cascade.lead,"rotation_count":self.cascade.cycles,
            "qualified":self.qualified,"window_s":self.gate.window,"downside_memory_s":self.gate.downside_memory,
            "planning_voltage_v":list(self.planning),"modeled_output_pct":list(self.levels),
            "modeled_power_w":list(self.power),"modeled_report_wp_w":list(self.reports),
            "reason":self.reason,"fault":self.fault,"last_action":self.last_action,"actions":self.actions,
            "modeled_zero_confirmed":self.anchor is not None and self.zero is None and self.pending is None and not any(self.levels) and not any(self.active) and max(self.reports)<=2.,
            "metrics":dict({k:round(v,5) for k,v in self.stats.items()},
                capture_pct=round(100*self.stats["modeled_usable_capture_wh"]/usable,3) if usable else None)}


def valid_vector(v,case):
    pair=v.electrical+v.grid
    return (len(v.electrical)==15 and len(v.grid) in (1,2) and len(v.voltage)==3
        and all(math.isfinite(x) and 0<=v.t-x<MAX_REPORT_AGE for x in pair)
        and max(v.electrical)-min(v.electrical)<=2. and max(v.grid)-min(v.grid)<=2.
        and abs(min(v.electrical)-min(v.grid))<=MAX_PAIR_SKEW
        and all(case.profile.limits[p].min_voltage_v<=v.voltage[p-1]<=case.profile.limits[p].max_voltage_v for p in PHASES)
        and math.isfinite(v.gross) and math.isfinite(v.reserve) and v.reserve>=0.)


class GuardedShadow:
    def __init__(self):
        self.status="disabled";self.summary=self.public_summary=self.empty("not_enabled")
        self.case=None;self.legs={};self.signature=None;self.reserve=None
        self.last_attempt=None;self.last_log=None;self.last_publish=None
        self.session=uuid.uuid4().hex;self.storage_error=False
        self.rows=deque(maxlen=120);self.wall_mono=None;self.clock_offset=None
        self.rotation={p:(1,0) for p in POLICIES}

    @staticmethod
    def empty(reason):
        return {"schema":1,"algorithm_version":"0.3.32","diagnostic_only":True,"no_hardware_commands":True,"eligible_for_live_control":False,
            "eligible_for_live_curve":False,"mode":"real_grid_virtual_heaters","reason":reason}

    async def restore(self,manager):
        def read():
            import json
            with manager.db.connect(manager.db.observer) as con:
                row=con.execute("SELECT details_json FROM observer_runs WHERE event_type=? ORDER BY id DESC LIMIT 1",(ROTATION,)).fetchone()
            if row is None:return
            d=json.loads(row[0])
            for p in POLICIES:
                lead,cycles=d["rotation"][p]
                if type(lead)!=int or type(cycles)!=int or cycles<0 or lead!=cycles%3+1:raise ValueError("invalid shadow rotation")
                self.rotation[p]=(lead,cycles)
        try:await manager._db(read)
        except Exception:
            self.storage_error=True;self.status="storage_error"
            self.summary=self.public_summary=self.empty("rotation_storage_unavailable")
            _LOGGER.exception("Guarded shadow rotation unavailable")

    async def flush(self,manager,wall,mono,end=None):
        if self.storage_error:return
        await manager._db(manager.db.observer_event,wall,EVENT,
            dict(self.summary,status=self.status,session_id=self.session,paired_vectors=list(self.rows),session_end=end))
        self.rows.clear();self.last_log=mono

    def pause(self,status,reason):
        for leg in self.legs.values():leg.interrupt()
        self.wall_mono=None;self.clock_offset=None
        self.status=status
        self.summary=dict(self.empty(reason),strategies={p:l.data() for p,l in self.legs.items()})

    async def update(self,manager,shadow,readings,wall,mono):
        if self.storage_error:return
        old=(self.status,self.summary.get("reason"),
             self.summary.get("strategies",{}).get("adaptive_guarded",{}).get("qualified"))
        try:
            obs=shadow.observation;cfg=shadow.config;rotated=False
            if manager.live.busy or (manager._sim_task is not None and not manager._sim_task.done()):
                self.pause("blocked","other_operation_active")
            elif obs is None:
                self.pause(shadow.status,shadow.reason)
            else:
                if obs.capture_wall is not None:wall,mono=obs.capture_wall,obs.capture_mono
                try:profile=LiveProfile.from_data(manager.entry.data.get("live_profile"))
                except (ValueError,TypeError,KeyError):
                    self.pause("waiting_for_evidence","approved_profile_required")
                    self.public_summary=self.summary
                    if old[0]!=self.status or self.last_log is None or mono-self.last_log>=60:
                        await self.flush(manager,wall,mono)
                    return
                signature=(cfg,profile.metadata(),manager.limit,manager.margin)
                if signature!=self.signature:
                    if self.legs:await self.flush(manager,wall,mono,"configuration_changed")
                    self.signature=signature;self.case=None;self.legs={};self.reserve=None;self.last_attempt=None
                if self.case is None and (self.last_attempt is None or mono-self.last_attempt>=300):
                    self.last_attempt=mono
                    try:
                        self.case=await manager._db(load_shadow_evidence,manager.db,profile,manager.limit,manager.margin,cfg.caps)
                    except (ValueError,KeyError,TypeError,LiveFault):
                        self.case=None
                    # Loading archives may take seconds. Never use a snapshot
                    # acquired before this blocking diagnostic work.
                    self.pause("waiting_for_evidence" if self.case is None else "waiting_for_data",
                               "matching_completed_tests_required" if self.case is None else "awaiting_new_snapshot")
                elif self.case is None:self.pause("waiting_for_evidence","matching_completed_tests_required")
                else:
                    if obs.reserve!=self.reserve or not self.legs:
                        if self.legs:await self.flush(manager,wall,mono,"reserve_changed")
                        self.reserve=obs.reserve;self.session=uuid.uuid4().hex
                        self.legs={p:Leg(self.case,p,obs.reserve,*self.rotation[p]) for p in POLICIES}
                        self.wall_mono=None;self.clock_offset=None
                    # Convert both acquisition clocks to the same monotonic axis.
                    if self.clock_offset is None:self.clock_offset=mono-wall
                    def stamp(s):return s+self.clock_offset
                    v=Vector(mono,obs.export,obs.reserve,tuple(readings[f"vp{p}"].value for p in PHASES),
                        tuple(stamp(readings[f"{k}{p}"].reported) for p in PHASES for k in ("slp","ilp","wp","ap","vp")),
                        tuple(stamp(s) for s in obs.stamps),obs.actual_import)
                    valid=valid_vector(v,self.case)
                    if self.wall_mono is not None:
                        a,b=self.wall_mono
                        valid=valid and 0<mono-b<=2.5 and abs((wall-a)-(mono-b))<=.5 and abs((mono-wall)-self.clock_offset)<=.5
                    if not valid:self.pause("waiting_for_data","unpaired_stale_or_out_of_limit_reports")
                    else:
                        self.wall_mono=(wall,mono)
                        rotated=False
                        if not any(l.fault for l in self.legs.values()):
                            for leg in self.legs.values():rotated=leg.step(v,max(15,cfg.zero_wait_s)) or rotated
                            if any(l.fault for l in self.legs.values()):
                                rotated=False
                                for leg in self.legs.values():
                                    reason=leg.fault or "other_comparison_leg_fault"
                                    leg.interrupt()
                                    leg.fault=leg.reason=reason
                                    leg.cascade.lead,leg.cascade.cycles=self.rotation[leg.policy]
                        if rotated:
                            new={p:(l.cascade.lead,l.cascade.cycles) for p,l in self.legs.items()}
                            await manager._db(manager.db.observer_event,wall,ROTATION,{"rotation":new,"mode":"virtual_only"})
                            self.rotation=new
                        self.status=("model_fault" if any(l.fault for l in self.legs.values()) else "active" if v.budget>0
                                     else "zero_wait" if any(l.zero or l.cascade.active or max(l.power)>2. for l in self.legs.values()) else "idle")
                        self.summary=dict(self.empty(None),source_run_id=self.case.run_id,model_tier_w=self.case.budget,
                            model="independent_single_phase_fit_with_completed_cycle_plateau_ratios",
                            report_clock_not_physical_acquisition=True,voltage_exogenous=True,
                            tested_max_levels_pct=list(self.case.plan.levels),reported_net_w=v.gross,
                            actual_heater_wp_w=[readings[f"wp{p}"].value for p in PHASES],
                            reported_voltage_v=list(v.voltage),reserve_w=v.reserve,usable_surplus_w=v.budget,
                            actual_import_reported=v.actual_import,
                            strategies={p:l.data() for p,l in self.legs.items()})
                        if v.budget>0 or any(any(l.levels) or max(l.power)>2 or l.zero for l in self.legs.values()):
                            self.rows.append(dict(wall=wall,mono=v.t,grid=v.grid,electrical=v.electrical,
                                gross=v.gross,reserve=v.reserve,voltage=v.voltage,actual_import=v.actual_import,actual_wp=self.summary["actual_heater_wp_w"],
                                strategies={p:{k:d[k] for k in ("qualified","reason","modeled_output_pct","modeled_report_wp_w","actions")}
                                            for p,d in self.summary["strategies"].items()}))
            current=(self.status,self.summary.get("reason"),
                     self.summary.get("strategies",{}).get("adaptive_guarded",{}).get("qualified"))
            changed=current!=old or rotated
            if changed or self.last_log is None or mono-self.last_log>=60:
                await self.flush(manager,wall,mono)
            if changed or self.last_publish is None or mono-self.last_publish>=(10 if self.status=="active" else 60):
                self.public_summary=dict(self.summary,session_id=self.session)
                self.last_publish=mono
        except Exception:
            self.pause("storage_error","shadow_update_failed")
            self.storage_error=True;self.public_summary=self.summary
            _LOGGER.exception("Guarded shadow suspended")
