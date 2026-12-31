"""Read-only, causal capture_fast shadow comparison on reported real grid values.

The real heaters must be idle. Grid values are counterfactual pre-heater input.
WP, SLP, ILP, plant and response remain fictional. No live-control API.
"""
from collections import deque
from dataclasses import dataclass
import json
import logging
import uuid

from .cascade import (Cascade, ZERO, MAX_GRID_AGE_S, power_components, usable_surplus)
from .grid_cadence import percentile
from .response_policy import FeedbackPolicy, RESPONSE_MODELS, shortened_age_limit, nominal_watts
from .strategy_optimization import Trend, limit_targets
from .virtual_feedback import PHASES, nominal_power, nominal_level

EVENT="shadow_capture_fast_sample"
ROTATION="shadow_capture_fast_rotation"
SEED="shadow_capture_fast_seed"
MODEL="legacy"
STRATEGY="capture_fast"
_LOGGER=logging.getLogger(__name__)


@dataclass(frozen=True)
class ShadowObservation:
    export: float
    stamps: tuple
    paired_stamps: tuple
    reserve: float
    reference_power: tuple
    actual_import: bool
    capture_wall: float | None = None
    capture_mono: float | None = None


@dataclass(frozen=True)
class Frame:
    t: float
    power: tuple
    levels: tuple


@dataclass(frozen=True)
class Packet:
    wall_stamp: float
    t: float
    gross: float
    power: tuple
    applied: tuple


class ComparisonEnergy:
    """Common valid intervals, left-held previous grid and model powers.

    No energy extrapolated across unknown/blocked intervals; no claim that
    power or energy was measured between HA state reports.
    """
    def __init__(self):
        self.covered_s=0.
        self.surplus_s=0.
        self.intervals=0
        self.legs={name:{**{k.removesuffix("_w")+"_wh":0. for k in power_components(0.,0.,0.)},
                    "modeled_heat_wh":0.,"peak_extra_import_w":0.,
                    "extra_import_s":0.,"persistent_extra_import_wh":0.,
                    "longest_extra_import_above_10w_s":0.}
                   for name in ("reference","capture_fast")}
        self.streak={name:0. for name in self.legs}

    def gap(self):
        for name in self.streak:
            self.streak[name]=0.

    def add(self,dt,gross,reserve,reference,fast):
        if not 0<dt<=2.5:
            return
        self.covered_s+=dt
        self.surplus_s+=dt if gross>reserve else 0.
        self.intervals+=1
        for name,power in (("reference",reference),("capture_fast",fast)):
            leg=self.legs[name]
            parts=power_components(gross,reserve,sum(power))
            for k,v in parts.items():
                leg[k.removesuffix("_w")+"_wh"]+=v*dt/3600.
            leg["modeled_heat_wh"]+=sum(power)*dt/3600.
            extra=parts["modeled_extra_import_w"]
            leg["peak_extra_import_w"]=max(leg["peak_extra_import_w"],extra)
            leg["extra_import_s"]+=dt if extra>1. else 0.
            if extra>10.:
                previous=self.streak[name]
                self.streak[name]+=dt
                leg["longest_extra_import_above_10w_s"]=max(leg["longest_extra_import_above_10w_s"],self.streak[name])
                sustained=max(0.,self.streak[name]-20.)-max(0.,previous-20.)
                leg["persistent_extra_import_wh"]+=extra*sustained/3600.
            else:
                self.streak[name]=0.

    def data(self):
        legs={}
        for name,leg in self.legs.items():
            legs[name]={k:round(v,5) for k,v in leg.items()}
            usable=leg["usable_surplus_wh"]
            legs[name]["usable_capture_pct"]=round(100*leg["modeled_usable_capture_wh"]/usable,3) if usable else None
            legs[name]["remaining_export_wh"]=round(max(0.,leg["export_wh"]-leg["modeled_capture_wh"]),5)
        return {"covered_s":round(self.covered_s,3),"surplus_s":round(self.surplus_s,3),
            "intervals":self.intervals,"legs":legs,"delta_usable_pv_wh":round(
                self.legs["capture_fast"]["modeled_usable_capture_wh"]-self.legs["reference"]["modeled_usable_capture_wh"],5),
            "delta_extra_import_wh":round(
                self.legs["capture_fast"]["modeled_extra_import_wh"]-self.legs["reference"]["modeled_extra_import_wh"],5)}


class FastShadowCore:
    """One pure model driven by observed HA report timestamps, never future truth."""
    def __init__(self,config,cascade):
        self.config=config
        self.cascade=cascade
        self.policy=FeedbackPolicy(STRATEGY)
        self.trend=Trend()
        self.cadence=deque(maxlen=40)
        # 40 one-second tick snapshots exceed the 10s maximum report age.
        self.history=deque(maxlen=40)
        self.power=ZERO
        self.levels=ZERO
        self.targets=ZERO
        self.packet=None
        self.last_pair=None
        self.last_pair_wall=None
        self.clock=None
        self.previous_eval=None
        self.energy=ComparisonEnergy()
        self.status="waiting_for_data"
        self.reason="waiting_for_post_start_pair"
        self.accepted_pairs=0
        self.rejected_pairs=0
        self.gaps=0
        self.reported_import=False
        self.sample_fresh=False
        self.actual_gross=None
        self.reserve=None
        self.reference_power=ZERO

    def interrupt(self):
        # Lost intervals are not simulated as measured zero loads. Drop
        # model state and invalidate coverage; a later pair begins anew.
        if self.clock is not None:
            self.gaps+=1
        self.cascade.interrupt()
        self.policy.reset()
        self.trend=Trend()
        self.history.clear()
        self.cadence.clear()
        self.power=self.levels=self.targets=ZERO
        self.packet=self.last_pair=self.last_pair_wall=self.clock=self.previous_eval=None
        self.energy.gap()
        self.sample_fresh=self.reported_import=False
        self.actual_gross=None
        self.reference_power=ZERO

    def _advance(self,power,levels,dt):
        result=tuple(RESPONSE_MODELS[MODEL].advance(w,expected,p,dt)
                     for p,w,expected in zip(PHASES,power,nominal_watts(self.config.caps,levels)))
        return tuple(0. if l==0 and w<.01 else w for w,l in zip(result,levels))

    def _feedback_at(self,t):
        # Only commands and model state at or before the reported timestamp
        # can form feedback. Never use a command issued after that report.
        for f in reversed(self.history):
            if f.t<=t:
                return self._advance(f.power,f.levels,t-f.t),f.levels
        return None

    def _zero(self,reason):
        self.cascade.interrupt()
        self.policy.reset()
        self.trend=Trend()
        self.levels=self.targets=ZERO
        self.previous_eval=None
        self.energy.gap()
        self.status="waiting_for_data"
        self.reason=reason

    def _learned(self):
        return percentile(self.cadence,.5) if len(self.cadence)>=5 else None

    def step(self,obs,wall,mono):
        self.sample_fresh=False
        self.reported_import=bool(obs.actual_import or obs.export<0)
        self.actual_gross=obs.export
        self.reserve=obs.reserve
        self.reference_power=obs.reference_power
        dt=0.
        if self.clock is not None:
            old_wall,old_mono=self.clock
            dt=mono-old_mono
            # A wall-clock correction, large polling gap or backward
            # monotonic clock cannot support a real-time comparison interval.
            if not 0<dt<=2.5 or abs((wall-old_wall)-dt)>.5:
                self.interrupt()
                dt=0.
            else:
                self.power=self._advance(self.power,self.levels,dt)
        if not self.history:
            self.history.append(Frame(mono,self.power,self.levels))
        self.clock=(wall,mono)
        self.actual_gross=obs.export
        self.reference_power=obs.reference_power
        self.reported_import=bool(obs.actual_import or obs.export<0)
        # PairProgress in the reference checks regressions per component;
        # here independently require a wholly advanced pair for any rise.
        pair=obs.paired_stamps
        # An HA report stamp is not a physical meter acquisition stamp.
        # Deliberately reject future timestamps and excessive component skew.
        if any(s>wall for s in obs.stamps):
            self._zero("future_grid_report")
            self.packet=None
        elif pair and pair==obs.stamps and pair!=self.last_pair:
            advanced=self.last_pair is None or all(n>o for n,o in zip(pair,self.last_pair))
            if advanced:
                pair_wall=min(pair)
                if self.last_pair_wall is not None:
                    interval=pair_wall-self.last_pair_wall
                    if 0<interval<=MAX_GRID_AGE_S:
                        self.cadence.append(interval)
                    elif interval>MAX_GRID_AGE_S:
                        self.cadence.clear()
                self.last_pair,self.last_pair_wall=pair,pair_wall
                t=mono-(wall-pair_wall)
                learned=self._learned()
                skew=max(pair)-min(pair)
                # Independent of the actual hardware; avoid mixing clearly
                # separated report times in the new shadow-only experiment.
                max_skew=max(.5,min(2.,(learned or 2.)*.5))
                sample=self._feedback_at(t)
                if (skew<=max_skew and sample is not None
                        and (self.packet is None or t>self.packet.t)):
                    self.packet=Packet(pair_wall,t,obs.export,*sample)
                    self.accepted_pairs+=1
                    self.sample_fresh=True
                else:
                    self.rejected_pairs+=1
                    self.packet=None
                    self._zero("unmatched_or_old_feedback")
            else:
                self.interrupt()
                self.clock=(wall,mono)
                self.history.append(Frame(mono,self.power,self.levels))
                self.rejected_pairs+=1
                self._zero("grid_report_regressed")
        learned=self._learned()
        age_limit=shortened_age_limit(STRATEGY,learned,MAX_GRID_AGE_S)
        packet=self.packet
        if packet is None or not 0<=mono-packet.t<age_limit:
            if packet is not None:
                self._zero("adaptive_pair_stale")
            else:
                self._zero(self.reason or "waiting_for_post_start_pair")
            rotated=False
        else:
            # Packet gross = actual observed unheated net; synthesize the
            # net meter including hypothetical load using the sampled model.
            net=packet.gross-sum(packet.power)
            raw=usable_surplus(net+sum(packet.power),obs.reserve)
            self.trend.observe(packet.t,net+sum(packet.power))
            prior_engaged=self.cascade.engaged
            if self.sample_fresh:
                self.cascade.record_power(packet.power,packet.applied)
            targets,rotated=self.cascade.step(raw,self.config.caps,packet.t,
                all(p<=1. and l==0 for p,l in zip(packet.power,packet.applied)),
                self.config.zero_wait_s,self.config.hysteresis_w)
            budget,up=self.policy.budget(mono,packet.t,net,packet.power,self.levels,
                packet.applied,raw,self.trend.falling_w_s,learned,self.config.caps,obs.reserve)
            # A new partial grid update may only reduce, never authorize
            # a rise. A reported import immediately zeros the virtual command.
            budget=min(budget,usable_surplus(obs.export,obs.reserve))
            up=bool(up and self.sample_fresh)
            self.reported_import=bool(self.reported_import or net<0)
            if self.reported_import:
                budget=0.
                up=False
                self.policy.pending=None
            self.targets=limit_targets(targets,self.cascade.order,budget,prior_engaged,self.config.hysteresis_w)
            self.cascade.engaged=sum(x>0 for x in self.targets)
            before=self.levels
            levels=tuple(nominal_level(p,w/self.config.caps[p-1]*nominal_power(p,100.))
                         for p,w in zip(PHASES,self.targets))
            self.levels=levels if up else tuple(min(a,b) for a,b in zip(levels,before))
            self.policy.command(mono,before,self.levels,packet.power,self.config.caps)
            if not up and any(a>b+1e-8 for a,b in zip(self.levels,before)):
                raise RuntimeError("unqualified virtual increase")
            if self.reported_import and any(self.levels):
                raise RuntimeError("nonzero virtual command on reported import")
            if sum(self.targets)>budget+1e-6:
                raise RuntimeError("virtual target exceeded budget")
            self.status="active" if raw>0 and obs.export>obs.reserve else "zero_wait" if self.cascade.active else "idle"
            self.reason=None
            # Evaluate previous left-held paired grid observation and both
            # model outputs only on common uninterrupted, valid poll intervals.
            if self.previous_eval is not None and dt>0:
                self.energy.add(dt,*self.previous_eval)
            self.previous_eval=(packet.gross,obs.reserve,obs.reference_power,self.power)
        self.history.append(Frame(mono,self.power,self.levels))
        return rotated

    def data(self,mono):
        packet=self.packet
        learned=self._learned()
        return {"mode":"shadow_model_only","strategy":STRATEGY,"response_model":MODEL,
            "feedback_is_simulated":True,"eligible_for_live_control":False,"eligible_for_live_curve":False,
            "reason":self.reason,"lead_phase":self.cascade.lead,"activation_order":list(self.cascade.order),
            "rotation_count":self.cascade.cycles,"cycle_active":self.cascade.active,"cycle_heated":self.cascade.cycle_heated,
            "last_cycle_result":self.cascade.last_cycle_result,
            "real_reported_net_w":self.actual_gross,"reserve_w":self.reserve,"assumed_model_caps_w":list(self.config.caps),
            "paired_report_net_without_heaters_w":packet.gross if packet else None,
            "paired_modeled_net_w":round(packet.gross-sum(packet.power),3) if packet else None,
            "paired_model_wp_w":list(packet.power) if packet else None,
            "paired_report_age_s":round(mono-packet.t,3) if packet else None,
            "paired_report_median_s":round(learned,3) if learned else None,
            "virtual_pair_age_limit_s":round(shortened_age_limit(STRATEGY,learned,MAX_GRID_AGE_S),3),
            "accepted_pairs":self.accepted_pairs,"rejected_pairs":self.rejected_pairs,"interrupted_segments":self.gaps,
            "virtual_import_reported":self.reported_import,
            "virtual_target_w":{str(p):round(self.targets[p-1],3) for p in PHASES},
            "modeled_output_pct":{str(p):round(self.levels[p-1],4) for p in PHASES},
            "modeled_power_w":{str(p):round(self.power[p-1],3) for p in PHASES},
            "reference_modeled_power_w":{str(p):round(self.reference_power[p-1],3) for p in PHASES},
            "feedback_policy":self.policy.diagnostics(),"comparison_energy":self.energy.data()}


def restore_fast_rotation(db):
    with db.connect(db.observer) as con:
        row=con.execute("SELECT details_json FROM observer_runs WHERE event_type IN (?,?) ORDER BY id DESC LIMIT 1",
                        (SEED,ROTATION)).fetchone()
    if row is None:
        return None
    d=json.loads(row[0]);lead,cycles=d["next_lead"],d["rotation_count"]
    if type(lead) is not int or type(cycles) is not int or cycles<0 or lead!=cycles%3+1:
        raise ValueError("invalid persisted capture-fast rotation")
    return lead,cycles


class FastShadowExperiment:
    """Adapter reads one validated reference snapshot; storage isolated by event type."""
    def __init__(self):
        self.cascade=Cascade()
        self.core=None
        self.config=None
        self.reserve=None
        self.session_id=uuid.uuid4().hex
        self.seeded=False
        self.storage_error=False
        self.last_log=None
        self.status="disabled"
        self.summary=self._empty("not_enabled")
        self.public_summary=self.summary
        self.last_publish=None
        self.vectors=deque(maxlen=120)
        self.dropped_vectors=0

    def _empty(self,reason):
        return {"mode":"shadow_model_only","strategy":STRATEGY,"feedback_is_simulated":True,
                "eligible_for_live_control":False,"eligible_for_live_curve":False,"reason":reason,
                "lead_phase":self.cascade.lead,"rotation_count":self.cascade.cycles,
                "virtual_target_w":{str(p):0. for p in PHASES},
                "modeled_output_pct":{str(p):0. for p in PHASES},"session_id":self.session_id}

    async def restore(self,manager):
        try:
            state=await manager._db(restore_fast_rotation,manager.db)
            if state is not None:
                self.cascade.lead,self.cascade.cycles=state
                self.seeded=True
            else:
                # The first experiment begins at the existing shadow lead.
                # It then persists and rotates independently of the reference.
                self.cascade.lead,self.cascade.cycles=manager.shadow.cascade.lead,manager.shadow.cascade.cycles
        except Exception:
            self.storage_error=True
            self.status="storage_error"
            self.summary=self._empty("rotation_storage_unavailable")
            self.public_summary=self.summary
            _LOGGER.exception("Cannot restore capture-fast shadow rotation")

    async def flush(self,manager,wall,mono,end_reason=None):
        if self.storage_error:
            return
        data=dict(self.summary,status=self.status,
                  paired_vectors=list(self.vectors),dropped_paired_vectors=self.dropped_vectors)
        if end_reason:
            data["session_end"]=end_reason
        await manager._db(manager.db.observer_event,wall,EVENT,data)
        self.vectors.clear()
        self.dropped_vectors=0
        self.last_log=mono

    def _trace(self,wall):
        c=self.core
        p=c.packet
        if not (c.sample_fresh and p and c.status!="waiting_for_data"
                and (p.gross>c.reserve or c.cascade.active or sum(c.power)>1.)):
            return
        if len(self.vectors)==self.vectors.maxlen:
            self.dropped_vectors+=1
        self.vectors.append({"report_wall":round(p.wall_stamp,6),"poll_wall":round(wall,6),
            "reported_unheated_net_w":round(p.gross,3),"modeled_net_at_report_w":round(p.gross-sum(p.power),3),
            "virtual_wp_at_report_w":[round(w,3) for w in p.power],
            "virtual_pct_at_report":[round(x,4) for x in p.applied],
            "target_w":[round(w,3) for w in c.targets],"virtual_command_pct":[round(x,4) for x in c.levels],
            "modeled_power_w":[round(w,3) for w in c.power],"reference_power_w":[round(w,3) for w in c.reference_power],
            "modeled_or_actual_import":c.reported_import,"lead_phase":c.cascade.lead})

    async def update(self,manager,shadow,wall,mono):
        if self.storage_error:
            return
        old_status=self.status
        old_reason=self.summary.get("reason")
        old_virtual_on=any(self.summary.get("modeled_output_pct",{}).values())
        old_lead,old_cycles=self.cascade.lead,self.cascade.cycles
        rotation_saved=False
        rotated=False
        settings_changed=False
        try:
            config=shadow.config
            obs=shadow.observation
            if obs is not None and obs.capture_wall is not None and obs.capture_mono is not None:
                # The reference's one-second tick may await a database write
                # before reading the grid. Timestamp the actual read, not
                # the earlier tick, when projecting virtual report feedback.
                wall,mono=obs.capture_wall,obs.capture_mono
            if config!=self.config or (obs is not None and obs.reserve!=self.reserve):
                settings_changed=True
                if self.core:
                    if self.core.energy.covered_s or self.vectors:
                        await self.flush(manager,wall,mono,"settings_changed")
                    self.core.interrupt()
                self.config=config
                self.reserve=obs.reserve if obs is not None else None
                self.core=FastShadowCore(config,self.cascade) if config else None
                self.session_id=uuid.uuid4().hex
                self.last_log=None
            if obs is None:
                if self.core:
                    self.core.interrupt()
                self.status=shadow.status
                self.summary=self._empty(shadow.reason)
                if self.core:
                    self.summary["comparison_energy"]=self.core.energy.data()
            else:
                if not self.seeded:
                    await manager._db(manager.db.observer_event,wall,SEED,{
                        "mode":"shadow_model_only","next_lead":old_lead,"rotation_count":old_cycles})
                    self.seeded=True
                rotated=self.core.step(obs,wall,mono)
                if rotated:
                    await manager._db(manager.db.observer_event,wall,ROTATION,{
                        "mode":"shadow_model_only","previous_lead":old_lead,"next_lead":self.cascade.lead,
                        "rotation_count":self.cascade.cycles,"confirmed_peak_model_w":self.cascade.last_completed_peak_w,
                        "session_id":self.session_id})
                    rotation_saved=True
                self.status=self.core.status
                self.summary=dict(self.core.data(mono),session_id=self.session_id)
                self._trace(wall)
            changed=(self.status!=old_status or self.summary.get("reason")!=old_reason or rotated or settings_changed)
            if self.last_log is None or changed or mono-self.last_log>=60:
                await self.flush(manager,wall,mono)
            # Avoid a Home Assistant Recorder write for every idle tick;
            # full model and SQLite evidence are independent of this display.
            virtual_on=any(self.summary.get("modeled_output_pct",{}).values())
            display_period=10 if self.status in ("active","zero_wait") else 60
            if (self.last_publish is None or changed or old_virtual_on!=virtual_on
                    or mono-self.last_publish>=display_period):
                self.public_summary=self.summary
                self.last_publish=mono
        except Exception:
            if not rotation_saved:
                self.cascade.lead,self.cascade.cycles=old_lead,old_cycles
            if self.core:
                self.core.interrupt()
            self.storage_error=True
            self.status="storage_error"
            self.summary=self._empty("shadow_capture_update_failed")
            self.public_summary=self.summary
            _LOGGER.exception("Capture-fast shadow suspended")
