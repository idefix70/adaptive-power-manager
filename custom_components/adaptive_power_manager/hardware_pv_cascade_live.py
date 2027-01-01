"""Finite supervised dynamic cascade. NOT automatic PV control.

The surplus trace is fictional; actual meter/grid reports and all hard guards
remain real. Separate manual authorization and verified-off archive required.
"""
from dataclasses import dataclass
from contextlib import closing
from pathlib import Path
import sqlite3
import math
import json

from .const import PHASES
from .hardware_pv_parallel import ParallelPlan, ParallelTest, COMBINATIONS
from .hardware_pv_test import (SAMPLE_WAIT, FEEDBACK_WAIT, OFF_WAIT, SLP_TOL,
                              ILP_TOL, ACTIVE_FREEZE_SECONDS)
from .hardware_pv_model import valid_energy
from .live_runner import LiveFault
from .meter_freeze import MeterFreezeMonitor
from .hardware_pv_dynamics import _nominal
from .parallel_response import ResponseModel,observations_from_cycle,observe_under_response

START_EVENT="hardware_cascade_live_started"
POINT_EVENT="hardware_cascade_live_cycle"
RESULT_EVENT="hardware_cascade_live_result"
LEADS=(1,2,3,1)
STEPS=((25,.27),(30,.61),(40,1.15),(25,.90),(25,.64),(25,.40),(25,.24),(30,0.))
LAST_STEPS=((30,.38),(30,0.))
ZERO_DWELL=15.
RISE_W=750.
HEADROOM=.90
MAX_PAIR_SKEW=3.5


def _normalized(x):
    return json.loads(json.dumps(x,allow_nan=False))


def _verified_off(batch):
    """Independently verify two fresh post-zero advancing electrical vectors."""
    if batch.get("shutdown",{}).get("status")!="confirmed" or not valid_energy(batch):
        return False
    acks={}
    for c in batch.get("commands",[]):
        if c.get("error") or c.get("phase") not in PHASES:
            return False
        p=c["phase"]
        if c["percentage"]==0:
            acks[p]=float(c["ack_wall"])
        else:
            acks.pop(p,None)
    if set(acks)!=set(PHASES):
        return False
    previous=None;good=0
    for row in batch.get("raw",[]):
        if row["wall"]<=max(acks.values()):
            continue
        r=row["readings"]
        kinds=(("slp",.01),("ilp",.01),("wp",2.),("ap",.02),("vp",None))
        stamps=[]
        for p in PHASES:
            for k,tol in kinds:
                z=r[f"{k}{p}"];stamp=float(z["reported"]);value=float(z["value"])
                if (z["status"]!="fresh" or not math.isfinite(value) or
                        not acks[p]<stamp<=row["wall"] or row["wall"]-stamp>10. or
                        (tol is not None and abs(value)>tol)):
                    stamps=[];break
                stamps.append(stamp)
            if not stamps:break
        if len(stamps)!=15:
            good=0;previous=None;continue
        if previous is None or all(a>b for a,b in zip(stamps,previous)):
            good+=1;previous=stamps
    return good>=2


@dataclass(frozen=True)
class DynamicPlan:
    parallel: ParallelPlan
    parallel_run_id: str
    upper_w: tuple
    low_run_id: str | None=None
    response: ResponseModel | None=None

    @property
    def base(self):return self.parallel.base
    @property
    def levels(self):return self.parallel.levels

    def metadata(self):
        meta=self.parallel.metadata()
        meta.pop("combinations",None)
        meta.pop("measurement_window_s",None)
        if self.response is not None:
            meta["empirical_response_model"]=self.response.metadata()
        return dict(meta,scope="supervised_dynamic_cascade",no_synthetic_surplus=False,
            parallel_reference_run_id=self.parallel_run_id,low_dynamic_reference_run_id=self.low_run_id,
            upper_model_w_at_approved_max_voltage=self.upper_w,lead_sequence=LEADS,
            synthetic_usable_steps_fraction=STEPS,final_cycle_steps_fraction=LAST_STEPS,
            zero_dwell_s=ZERO_DWELL,rise_limit_w=RISE_W,headroom_fraction=HEADROOM,
            no_automatic_restart=True,eligible_for_live_control=False)

    def steps(self,cycle):
        return LAST_STEPS if cycle==3 else STEPS

    def gross(self,cycle,elapsed):
        for seconds,fraction in self.steps(cycle):
            if elapsed<seconds:
                return self.base.reserve+sum(self.upper_w)*fraction if fraction else 0.
            elapsed-=seconds
        return 0.


def _events(con,event):
    return [(i,json.loads(v)) for i,v in con.execute(
        "select id,details_json from observer_runs where event_type=? order by id desc limit 60",(event,))]


def _match_start(start,profile,limit,margin,evidence,meta):
    return (start.get("plan")==_normalized(meta) and start.get("profile")==profile.metadata()
            and start.get("temperature_limit_c")==limit and start.get("temperature_margin_c")==margin
            and start.get("model")==_normalized(evidence.metadata())
            and start.get("eligible_for_live_control") is False
            and start.get("eligible_for_live_curve") is False)


def prepare_dynamic(db,base,profile,limit,margin,evidence,budget_w=750.):
    """Read-only matching of actual fixed-combination and lower-tier evidence."""
    if budget_w not in (750.,1000.):
        raise LiveFault("cascade_invalid_tier")
    if base.max_seconds<3*sum(s for s,_ in STEPS)+sum(s for s,_ in LAST_STEPS)+30.:
        raise LiveFault("cascade_profile_duration_too_short")
    low=ParallelPlan.from_evidence(base,profile,evidence)
    selected=None
    with closing(sqlite3.connect(Path(db.observer).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as con:
        con.execute("BEGIN")
        starts=_events(con,"hardware_parallel_test_started")
        points=_events(con,"hardware_parallel_test_point")
        for rid,result in _events(con,"hardware_parallel_test_result"):
            try:
                run=result["run_id"]
                sid,start=next((i,s) for i,s in starts if i<rid and s["run_id"]==run)
                if (start["version"] not in ("0.3.26","0.3.27","0.3.28","0.3.29","0.3.30","0.3.31","0.3.32","0.3.33","0.3.34","0.3.35") or not _match_start(start,profile,limit,margin,evidence,low.metadata())
                        or result["plan"]!=start["plan"] or result["status"]!="completed"
                        or result["eligible_for_live_control"] is not False or result["eligible_for_live_curve"] is not False
                        or result["comparison"]["complete"] is not True or not _verified_off(result)):
                    continue
                batch=list(reversed([p for i,p in points if sid<i<rid and p["run_id"]==run]))
                if ([tuple(p["point"]["combination"]) for p in batch]!=list(COMBINATIONS)
                        or result["comparison"]["points"]!=[p["point"] for p in batch]):
                    continue
                for b in batch:
                    pt=b["point"];combo=pt["combination"]
                    if (not _verified_off(b) or pt["vectors"]<10 or pt["observed_duration_s"]<15
                        or pt["levels_pct"]!={str(p):low.levels[p-1] for p in combo}
                        or not all(math.isfinite(pt["phases"][str(p)]["wp"]) and
                                   pt["phases"][str(p)]["wp"]>2 and pt["phases"][str(p)]["ap"]>.02 for p in combo)):
                        raise ValueError("unverified combination")
                selected=run;break
            except (KeyError,ValueError,TypeError,StopIteration,OverflowError):
                continue
        if not selected:
            raise LiveFault("cascade_matching_parallel_reference_required")
        def plan_for(parallel,previous=None,response=None):
            return DynamicPlan(parallel,selected,tuple(evidence.phases[p-1].upper(
                parallel.levels[p-1],profile.limits[p].max_voltage_v) for p in PHASES),previous,response)
        if budget_w==750.:
            return plan_for(low)
        # Higher tier NEVER starts from a mere fixed-combination run.
        low_plan=plan_for(low)
        low_start=_events(con,START_EVENT)
        low_points=_events(con,POINT_EVENT)
        for rid,result in _events(con,RESULT_EVENT):
            try:
                run=result["run_id"]
                sid,start=next((i,s) for i,s in low_start if i<rid and s["run_id"]==run)
                if (start["version"] not in ("0.3.27","0.3.28","0.3.29","0.3.30","0.3.31","0.3.32","0.3.33","0.3.34","0.3.35") or not _match_start(start,profile,limit,margin,evidence,low_plan.metadata())
                        or result["plan"]!=start["plan"] or result["status"]!="completed"
                        or result["comparison"]["coverage_passed"] is not True or not _verified_off(result)):
                    continue
                cycles=list(reversed([p for i,p in low_points if sid<i<rid and p["run_id"]==run]))
                if ([p["point"]["first_phase"] for p in cycles]!=list(LEADS)
                    or result["comparison"]["points"]!=[p["point"] for p in cycles]
                    or not all(_verified_off(p) for p in cycles)
                    or not all(p["point"]["maximum_concurrent"]==3 and p["point"]["settled_triple_seconds"]>=10
                               for p in cycles[:3])):
                    continue
                high=ParallelPlan.from_evidence(base,profile,evidence,1000.)
                if not all(a>b for a,b in zip(high.levels,low.levels)):
                    raise LiveFault("cascade_higher_support_unavailable")
                strict=plan_for(high,run)
                reference=_load_response_model(con,strict,low_plan,profile,limit,margin,evidence)
                return plan_for(high,run,reference)
            except (KeyError,ValueError,TypeError,StopIteration,OverflowError):
                continue
        raise LiveFault("cascade_completed_lower_tier_required")


def _load_response_model(con,strict,low,profile,limit,margin,evidence):
    """Build from matching completed nominal cycles only, never failed raw data."""
    starts=_events(con,START_EVENT);points=_events(con,POINT_EVENT)
    observations=[]
    for rid,result in reversed(_events(con,RESULT_EVENT)):
        try:
            run=result["run_id"]
            sid,start=next((i,s) for i,s in starts if i<rid and s["run_id"]==run)
            plan=dict(start["plan"])
            # Prior diagnostic metadata is not part of the underlying plan.
            # The cycle itself must have exclusively nominal/zero confirmations.
            plan.pop("parallel_response_reference",None)
            plan.pop("empirical_response_model",None)
            if (start["version"] not in ("0.3.27","0.3.28","0.3.29","0.3.30","0.3.31","0.3.32","0.3.33","0.3.34","0.3.35")
                or not any(_match_start(dict(start,plan=plan),profile,limit,margin,evidence,m.metadata())
                           for m in (strict,low))
                or result["plan"]!=start["plan"] or not _verified_off(result)
                or result["eligible_for_live_control"] is not False or result["eligible_for_live_curve"] is not False
                or not (result["status"]=="completed" or (result["status"]=="failed" and
                    result["fault_details"]["code"] in ("feedback_timeout","cascade_power_model_deviation")))):
                continue
            cycles=list(reversed([p for i,p in points if sid<i<rid and p["run_id"]==run]))
            if (not cycles or len(cycles)>4 or result["comparison"]["points"]!=[p["point"] for p in cycles]
                or [p["point"]["first_phase"] for p in cycles]!=list(LEADS[:len(cycles)])
                or not all(_verified_off(p) for p in cycles)):
                continue
            if result["status"]=="completed" and (len(cycles)!=4 or not result["comparison"]["coverage_passed"]):
                continue
            for batch in cycles:
                observations.extend(observations_from_cycle(batch,evidence,profile))
        except (KeyError,ValueError,TypeError,StopIteration,OverflowError,IndexError):
            continue
    return ResponseModel(tuple(observations)) if observations else None


class DynamicCascadeTest(ParallelTest):
    def __init__(self,runner,plan,grid_reader,settings_ok,progress,evidence):
        super().__init__(runner,plan.parallel,grid_reader,settings_ok,progress,evidence)
        self.dynamic_plan=plan
        self.pending=None
        self.last_ack=-math.inf
        self.last_vector=None
        self.last_grid_used=-math.inf
        self.lead=1
        self.rotations=[]

    def _checked_dynamic(self):
        self._clock()
        wall,r=self.io.read()
        stamp,paired,_,age_limit=self._grid(wall)
        for key in ("bottom","top"):
            v=self.runner._require(r.get(key),key)
            if v>=self.runner.limit-self.runner.margin:
                raise LiveFault("temperature_high",key,{"source":key,"value":v})
        vals={}
        for p in PHASES:
            v=vals[p]=self.runner._phase(r,p)
            x=self.active.get(p,0.)
            if self.pending is not None and p==self.pending["phase"]:
                target=self.pending["new"]
                if (min(abs(v["slp"]-x),abs(v["slp"]-target))>SLP_TOL or v["ilp"]>max(x,target)+ILP_TOL):
                    raise LiveFault("unexpected_feedback",f"L{p}",{"values":v,"previous":x,"target":target})
            elif not x:
                if not self.runner._is_off(v):
                    raise LiveFault("unexpected_active_phase",f"L{p}",{"values":v})
            elif (abs(v["slp"]-x)>SLP_TOL or abs(v["ilp"]-x)>ILP_TOL):
                raise LiveFault("feedback_lost",f"L{p}",{"values":v,"target":x})
            elif v["wp"]<=2 or v["ap"]<=.02:
                raise LiveFault("parallel_active_response_lost",f"L{p}")
        if self.active or self.pending:
            self.monitor.process(r,wall,self.io.mono())
            if self.monitor.status=="suspected":
                raise LiveFault("meter_group_unchanged_60s",diagnostic=self.monitor.last_incident)
        stamps=tuple(s for p in PHASES for s in self.runner._stamps(r,p))
        if self.last_vector is not None and any(a<b for a,b in zip(stamps,self.last_vector)):
            raise LiveFault("cascade_report_regressed")
        fresh=(paired and stamp>max(self.last_ack,self.last_grid_used)
               and min(stamps)>self.last_ack and max(stamps)-min(stamps)<=2.
               and abs(stamp-min(stamps))<=MAX_PAIR_SKEW
               and (self.last_vector is None or all(a>b for a,b in zip(stamps,self.last_vector))))
        if fresh:
            self.last_grid_used=stamp;self.last_vector=stamps
        elif self.active and self.pending is None and wall-max(self.last_ack,self.last_grid_used)>=age_limit:
            raise LiveFault("cascade_feedback_pair_stale")
        return wall,r,vals,fresh

    def _upper(self,p,level):
        return self.evidence.phases[p-1].upper(level,self.runner.profile.limits[p].max_voltage_v)

    def _target_level(self,p,budget):
        model=self.evidence.phases[p-1]
        x=self.evidence.clamp(p,model.level(max(0.,budget),self.runner.profile.limits[p].max_voltage_v))
        return min(x,self.dynamic_plan.levels[p-1])

    def _desired(self,budget,vals):
        order=tuple((self.lead-1+i)%3+1 for i in range(3))
        desired={p:0. for p in PHASES};remaining=budget
        for p in order:
            x=self.active.get(p,0.)
            bias=max(0.,vals[p]["wp"]-self._upper(p,x)) if x else 0.
            desired[p]=self._target_level(p,remaining-bias)
            remaining=max(0.,remaining-self._upper(p,desired[p])-bias)
            if desired[p]<self.dynamic_plan.levels[p-1]:
                break
        return order,desired

    async def _request(self,p,x,reason,vals):
        old=self.active.get(p,0.)
        if (not self.io.permitted or self.pending or p not in PHASES or x==old
            or not 0<=x<=self.dynamic_plan.levels[p-1] or self.evidence.clamp(p,x)!=x):
            raise LiveFault("cascade_unauthorized_command")
        self.io.phase=p
        await self.io.command(p,x)
        ack=self.io.wall()
        self.pending={"phase":p,"old":old,"new":x,"ack":ack,"reason":reason,
                      "before_wp":vals[p]["wp"],"before_ap":vals[p]["ap"],"before_vp":vals[p]["vp"],
                      "under_samples":[],
                      "deadline":self.io.mono()+(OFF_WAIT if x==0 else FEEDBACK_WAIT),"zeros":0,"stamps":None}
        self.last_ack=ack

    def _confirm(self,wall,r,vals):
        c=self.pending;p=c["phase"];x=c["new"];v=vals[p]
        stamps=self.runner._stamps(r,p)
        post=all(s>c["ack"] for s in stamps)
        confirmed=False;mode="measured_zero";diagnostic={}
        if not x:
            if post and self.runner._is_off(v):
                if c["stamps"] is None or all(a>b for a,b in zip(stamps,c["stamps"])):
                    c["zeros"]+=1;c["stamps"]=stamps
                    confirmed=c["zeros"]>=2
            else:
                c["zeros"]=0;c["stamps"]=None
        else:
            direction="up" if x>c["old"] else "down"
            position=post and abs(v["slp"]-x)<=SLP_TOL and abs(v["ilp"]-x)<=ILP_TOL
            ready_time=wall-c["ack"]>=self.evidence.phases[p-1].reaction_s
            fit=self.evidence.fits[p-1]
            expected=_nominal(fit.curve,x,v["vp"])
            old_expected=_nominal(fit.curve,c["old"],c["before_vp"])
            sign=1. if direction=="up" else -1.
            directional=(post and sign*(v["wp"]-c["before_wp"])>=max(2.,.10*abs(expected-old_expected))
                         and sign*(v["ap"]-c["before_ap"])>.02)
            nominal_ready=position and ready_time and v["ap"]>.02 and self.evidence.wp_ready(
                p,x,v["vp"],v["wp"],r[f"wp{p}"].reported,c["ack"],direction)
            diagnostic={"phase":p,"target_pct":x,"slp_pct":v["slp"],"ilp_pct":v["ilp"],
                "wp_w":v["wp"],"ap_a":v["ap"],"voltage_v":v["vp"],"expected_nominal_w":expected,
                "nominal_min_w":expected-max(25.,.12*expected),"nominal_max_w":expected+max(25.,.12*expected),
                "position_confirmed":position,"post_ack_reports":post,"directional_response_observed":directional,
                "elapsed_s":wall-c["ack"],
                "before_wp_w":c["before_wp"],"before_ap_a":c["before_ap"]}
            if nominal_ready:
                confirmed=True;mode="nominal"
            else:
                # Only a locally measured setpoint range can corroborate an
                # under-response. No extrapolation or upper-bound relaxation.
                model=self.dynamic_plan.response
                support=model.lower(p,x,v["vp"],expected) if model else None
                if support:
                    lower=support["lower_w"]
                    diagnostic.update(reference_min_w=lower,response_support=support)
                    all_stamps=tuple(s for q in PHASES for s in self.runner._stamps(r,q))
                    others_valid=True
                    for q in PHASES:
                        if q==p:continue
                        qv=vals[q];qx=self.active.get(q,0.)
                        if not qx:
                            if not self.runner._is_off(qv):others_valid=False
                            continue
                        qe=_nominal(self.evidence.fits[q-1].curve,qx,qv["vp"])
                        qt=max(25.,.12*qe)
                        qs=model.lower(q,qx,qv["vp"],qe)
                        qlower=min(qe-qt,qs["lower_w"]) if qs else qe-qt
                        if (not qlower<=qv["wp"]<=qe+qt or qv["ap"]<=.02 or
                            abs(qv["slp"]-qx)>SLP_TOL or abs(qv["ilp"]-qx)>ILP_TOL):
                            others_valid=False
                    diagnostic["other_phases_within_reference"]=others_valid
                    if (others_valid and position and ready_time and
                        r[f"wp{p}"].reported>=c["ack"]+fit.shapes[direction]["typical"].settled):
                        if observe_under_response(c["under_samples"],all_stamps,wall,c["ack"],expected,
                            v["wp"],v["ap"],c["before_wp"],c["before_ap"],old_expected,lower,direction):
                            confirmed=True;mode="empirical_under_response"
                    else:c["under_samples"].clear()
                    diagnostic["reference_vectors"]=len(c["under_samples"])
                else:c["under_samples"].clear()
        if confirmed:
            if x:self.active[p]=x
            else:self.active.pop(p,None)
            transition={"phase":p,"old_pct":c["old"],"new_pct":x,"reason":c["reason"],
                         "ack_wall":c["ack"],"confirmed_wall":wall,"confirmation_mode":mode}
            if mode=="empirical_under_response":
                transition["response_diagnostic"]=diagnostic
            self.transitions.append(transition)
            self.pending=None
        elif self.io.mono()>=c["deadline"]:
            if x and diagnostic.get("position_confirmed"):
                code=("cascade_power_model_deviation" if diagnostic["directional_response_observed"] and v["wp"]>2 and v["ap"]>.02 and
                      not diagnostic["nominal_min_w"]<=v["wp"]<=diagnostic["nominal_max_w"]
                      else "cascade_power_response_unconfirmed")
                raise LiveFault(code,f"L{p}",diagnostic)
            raise LiveFault("feedback_timeout",f"L{p}",diagnostic)

    async def zero(self):
        self.io.permitted=False
        self.io.context=dict(self.io.context,stage="cascade_shutdown")
        if not await self.runner.shutdown():
            raise LiveFault("shutdown_unconfirmed",self.runner.shutdown_result.get("reason") or "")
        self.active.clear();self.pending=None;self.io.phase=None
        self.monitor=MeterFreezeMonitor(minimum_seconds=ACTIVE_FREEZE_SECONDS)
        self.last_ack=self.io.wall();self.last_vector=None

    def _metrics(self,cycle):
        usable_wh=heat_wh=useful_wh=fictional_import_wh=reserve_wh=covered=unknown=0.
        peak=0.;peak_import=0.
        rows=[r for r in self.io.rows if r.get("cycle")==cycle+1]
        for a,b in zip(rows,rows[1:]):
            dt=b["mono"]-a["mono"]
            if dt<=0:continue
            w=a.get("actual_heater_power_w")
            if dt>2.5 or w is None or b.get("actual_heater_power_w") is None:
                unknown+=dt;continue
            gross=max(0.,a["synthetic_surplus_w"]);usable=max(0.,gross-self.plan.reserve)
            covered+=dt;peak=max(peak,w);peak_import=max(peak_import,max(0.,w-gross))
            usable_wh+=usable*dt/3600.;heat_wh+=w*dt/3600.
            useful_wh+=min(w,usable)*dt/3600.
            fictional_import_wh+=max(0.,w-gross)*dt/3600.
            reserve_wh+=max(0.,min(w,gross)-usable)*dt/3600.
        return {"usable_wh":round(usable_wh,5),"measured_heat_wh_estimate":round(heat_wh,5),
                "useful_wh":round(useful_wh,5),"fictional_import_wh":round(fictional_import_wh,5),
                "reserve_breach_wh":round(reserve_wh,5),"peak_measured_w":round(peak,2),
                "peak_fictional_import_w":round(peak_import,2),"covered_s":round(covered,3),
                "unknown_s":round(unknown,3),"capture_pct":round(100*useful_wh/usable_wh,3) if usable_wh else None}

    async def point(self,cycle):
        if not self.io.permitted or self.active or self.pending or cycle!=len(self.points) or self.lead!=LEADS[cycle]:
            raise LiveFault("cascade_not_authorized_or_not_zero")
        start=self.io.mono()
        duration=sum(s for s,_ in self.dynamic_plan.steps(cycle))
        first=None;peak=0;devices=set();zero_since=None;heated=False
        last_usable=None;transitions_start=len(self.transitions)
        settled_triple_s=0.;triple_run=0.;last_triple=None
        while self.io.mono()-start<duration:
            elapsed=self.io.mono()-start
            gross=self.dynamic_plan.gross(cycle,elapsed)
            usable=max(0.,gross-self.plan.reserve)
            self.io.context={"stage":"cascade_profile","cycle":cycle+1,"lead_phase":self.lead,
                             "synthetic_surplus_w":gross,"elapsed_s":round(elapsed,3)}
            wall,r,vals,fresh=self._checked_dynamic()
            measured=sum(max(0.,v["wp"]) for v in vals.values())
            n=sum(v["wp"]>2 and v["ap"]>.02 for v in vals.values())
            peak=max(peak,n);devices.add(n)
            if n:heated=True
            if n==3 and self.pending is None and all(self.active.get(p)==self.dynamic_plan.levels[p-1] for p in PHASES):
                now=self.io.mono()
                if last_triple is not None and 0<now-last_triple<=2.5:triple_run+=now-last_triple
                else:triple_run=0.
                settled_triple_s=max(settled_triple_s,triple_run)
                last_triple=now
            else:last_triple=None;triple_run=0.
            if not usable:
                if last_usable!=0 or self.active or self.pending:
                    # Any fictional zero/import clears ALL phases immediately.
                    await self.zero()
                    zero_since=self.io.mono()
                last_usable=0.
                await self.io.sleep(SAMPLE_WAIT)
                continue
            zero_since=None
            if self.pending:
                # A falling step must not wait behind an unconfirmed rise.
                if measured>gross or (last_usable is not None and usable<last_usable and self.pending["new"]>self.pending["old"]):
                    await self.zero()
                    self.authorize()
                else:
                    self._confirm(wall,r,vals)
                last_usable=usable
                await self.io.sleep(SAMPLE_WAIT)
                continue
            if measured>gross:
                # Fictional grid import is distinct from ACTUAL grid import.
                await self.zero()
                self.authorize()
                last_usable=usable
                await self.io.sleep(SAMPLE_WAIT)
                continue
            if not self.io.permitted:
                raise LiveFault("cascade_not_authorized")
            order,wanted=self._desired(usable,vals)
            drops=[p for p in reversed(order) if wanted[p]<self.active.get(p,0.)]
            if drops:
                p=drops[0]
                await self._request(p,wanted[p],"reduce_tail",vals)
            elif fresh and gross-measured>self.plan.reserve and wall-self.last_ack>=max(g.reaction_s for g in self.evidence.phases):
                for i,p in enumerate(order):
                    old=self.active.get(p,0.)
                    if wanted[p]<=old:continue
                    if any(self.active.get(q,0.)!=self.dynamic_plan.levels[q-1] for q in order[:i]):break
                    committed=sum(max(vals[q]["wp"],self._upper(q,self.active.get(q,0.))) for q in PHASES)
                    free=max(0.,usable-committed)
                    allowed=min(self._upper(p,wanted[p]),self._upper(p,old)+RISE_W,
                                self._upper(p,old)+HEADROOM*free)
                    target=self._target_level(p,allowed)
                    # Allow rounding to the supported maximum only if the
                    # conservative budget AND the headroom bound suffice.
                    if target>old:
                        await self._request(p,target,"rise",vals)
                        if first is None:first=p
                    break
            last_usable=usable
            await self.io.sleep(SAMPLE_WAIT)
        if self.active or self.pending or zero_since is None or self.io.mono()-zero_since<ZERO_DWELL or not heated:
            raise LiveFault("cascade_cycle_zero_or_heat_not_confirmed")
        await self.zero()
        transitions=self.transitions[transitions_start:]
        result={"cycle":cycle+1,"lead_phase":self.lead,"first_phase":first,"maximum_concurrent":peak,
                "observed_concurrent_counts":sorted(devices),"duration_s":round(self.io.mono()-start,3),
                "settled_triple_seconds":round(settled_triple_s,3),
                "reductions":sum(t["new_pct"]<t["old_pct"] for t in transitions),
                "nonzero_reductions":sum(0<t["new_pct"]<t["old_pct"] for t in transitions),
                "empirical_response_confirmations":sum(t.get("confirmation_mode") in ("matched_parallel_under_response","empirical_under_response") for t in transitions),
                "transitions":transitions,"zero_dwell_confirmed":True,"metrics":self._metrics(cycle)}
        if cycle<3:
            next_lead=self.lead%3+1
            self.rotations.append({"previous":self.lead,"next":next_lead})
            self.lead=next_lead
        self.points.append(result)
        self.progress({"completed_cycles":len(self.points),"total_cycles":4,
                       "next_lead_phase":self.lead,**self.io.energy()})
        return result

    def comparison(self):
        ok=(len(self.points)==4 and [p["first_phase"] for p in self.points]==list(LEADS)
            and all(p["maximum_concurrent"]==3 and p["settled_triple_seconds"]>=10 for p in self.points[:3])
            and all(p["zero_dwell_confirmed"] for p in self.points)
            and sum(p["reductions"] for p in self.points[:3])>=3
            and all(p["metrics"]["unknown_s"]==0 for p in self.points))
        return {"complete":len(self.points)==4,"coverage_passed":ok,"points":self.points,
                "rotations":self.rotations,"descriptive_only":True,"not_thermal_validation":True}
