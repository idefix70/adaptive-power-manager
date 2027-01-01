"""Experimental, direction-aware extended cascade. Local measured archives only.

The staircase is not a calibration or proof of a physical power bound.
Keep the historical test settings for validation, use the CURRENT caps
for new commands, never change the independent live profile.
"""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from statistics import median
import math
import sqlite3

from .const import PHASES
from .cascade import ShadowConfig
from .economic_comparison import Tariffs
from .hardware_pv_test import TestPlan, SLP_TOL, ILP_TOL, FEEDBACK_WAIT, OFF_WAIT
from .hardware_pv_model import valid_energy, number
from .hardware_pv_full_range import (plan_from_case, START_EVENT as FULL_START,
    POINT_EVENT as FULL_POINT, RESULT_EVENT as FULL_RESULT, MIN_HOLD_VECTORS)
from .hardware_pv_cascade_live import (DynamicPlan, DynamicCascadeTest, RISE_W, LEADS,
    _events, _normalized, _verified_off, _match_start)
from .hardware_pv_cascade_optimization import load_cases
from .hardware_pv_dynamics import _load, _nominal
from .hardware_pv_parallel import ParallelPlan
from .pressure import PressureConfig
from .live_runner import LiveFault

START_EVENT = "hardware_extended_cascade_started"
POINT_EVENT = "hardware_extended_cascade_cycle"
RESULT_EVENT = "hardware_extended_cascade_result"
# Three rotated main cycles and a short fourth restart check; 837 s of
# profile, leaving 63 s for verified zero and persistence inside 900 s.
STEPS = ((25,.25),(35,.58),(110,1.20),(25,.96),(25,.80),(37,0.))
LAST_STEPS = ((30,.38),(36,0.))
K = ("slp","ilp","wp","ap","vp")


def _same(a,b):
    if abs(number(a)-number(b))>1e-5:
        raise ValueError("extended_archive_measurement_mismatch")


def _flags(d):
    return (d["eligible_for_live_control"] is False
            and d["eligible_for_live_curve"] is False
            and valid_energy(d))


def _snapshot_index(rows):
    by=defaultdict(list)
    for row in rows:
        try:
            if row["stage"] not in ("full_range_step","full_range_all_100"):
                continue
            stamps=tuple(number(row["readings"][k+str(p)]["reported"]) for p in PHASES for k in K)
            by[min(stamps)].append((row,stamps))
        except (KeyError,ValueError,TypeError):
            continue
    return by


def _verify_vectors(vectors,index,profile,limit,margin,levels,ack,end,stage):
    """Match saved plateau vectors back to actual raw telemetry and time."""
    previous=None;prev_grid=None
    for v in vectors:
        stamp=number(v["report_wall"])
        matched=False
        for row,stamps in index[stamp]:
            try:
                wall=number(row["wall"])
                grid=tuple(number(x) for x in row["actual_grid_reports"])
                if (row["stage"]!=stage or not ack<stamp<=wall<=end+.01
                    or max(stamps)>wall or max(stamps)-stamp>2.
                    or wall-stamp>10 or not grid or max(grid)>wall
                    or abs(min(grid)-stamp)>3.5 or row["actual_grid_reason"] is not None
                    or (previous and not all(a>b for a,b in zip(stamps,previous)))
                    or (prev_grid and min(grid)<=prev_grid)):
                    continue
                for p,x in zip(PHASES,levels):
                    r=v["phases"][str(p)];l=profile.limits[p]
                    for k in K:
                        z=row["readings"][k+str(p)]
                        if z["status"]!="fresh":raise ValueError("stale")
                        _same(r[k],z["value"])
                    if (abs(r["slp"]-x)>SLP_TOL or abs(r["ilp"]-x)>ILP_TOL
                        or not l.min_voltage_v<=r["vp"]<=l.max_voltage_v
                        or not -.02<=r["ap"]<=l.max_current_a or not -2<=r["wp"]<=l.max_power_w
                        or (x and (r["wp"]<=2 or r["ap"]<=.02))
                        or (not x and (abs(r["wp"])>2 or abs(r["ap"])>.02))):
                        raise ValueError("invalid plateau")
                    _same(r["wp_230v"],r["wp"]*(230./r["vp"])**2)
                for k in ("top","bottom"):
                    _same(v["temperature_c"][k],row["readings"][k]["value"])
                    if row["readings"][k]["status"]!="fresh" or v["temperature_c"][k]>=limit-margin:
                        raise ValueError("temperature")
                pressure=v["pressure"]
                if (pressure!=row["pressure"] or pressure["status"]!="ok"
                    or not 0<number(pressure["pressure_bar"])<number(pressure["cutoff_bar"])):
                    raise ValueError("pressure")
                _same(pressure["cutoff_bar"],pressure["maximum_bar"]-.2)
                matched=True;previous=stamps;prev_grid=min(grid);break
            except (KeyError,TypeError,ValueError):
                continue
        if not matched:raise ValueError("extended_archive_raw_vector_missing")
    return [v["report_wall"] for v in vectors]


@dataclass(frozen=True)
class DirectionPoint:
    level: float
    up: tuple
    down: tuple

    def metadata(self):
        return {"pct":self.level,"up_230v_w":median(self.up),
                "down_230v_w":median(self.down) if self.down else None,
                "observed_min_w":min(self.up+self.down),
                "observed_max_w":max(self.up+self.down)}


@dataclass(frozen=True)
class ExtendedModel:
    reference_run: str
    phases: tuple
    low: object
    full_230v_w: tuple

    def metadata(self):
        return {"source_full_range_run_id":self.reference_run,
                "source_lower_model":self.low.metadata(),
                "phase_points":{str(p):[x.metadata() for x in self.phases[p-1]] for p in PHASES},
                "full_parallel_230v_w":self.full_230v_w,
                "direction_is_observed_context_not_causal_hysteresis":True,
                "exact_upper_setpoints_only":True,"test_only":True,
                "no_calibration_promotion":True,"not_physical_upper_bound":True}

    def knots(self,p):
        pts=self.phases[p-1];g=self.low.phases[p-1]
        # Prior confirmed support below the first new knot; only 0.5%
        # quantization of the old fitted curve is allowed there.
        lo,hi=self.low.support(p)
        lower=tuple(x/2. for x in range(math.ceil(lo*2),math.floor(hi*2)+1)
                    if x/2.<pts[0].level)
        return (0.,*lower,*(x.level for x in pts))

    def point(self,p,x):
        return next((a for a in self.phases[p-1] if a.level==x),None)

    def upper(self,p,x,voltage):
        if not x:return 0.
        if x not in self.knots(p):raise ValueError("extended_unsupported_setpoint")
        g=self.low.phases[p-1]
        old=g.upper(min(x,self.low.support(p)[1]),voltage)
        # Running maximum prevents a small measured plateau/reversal from
        # creating an artificial increase in budget. Keep old upper in
        # overlap; above it retain the largest earlier upper.
        high=max((max(a.up+a.down)*(voltage/230.)**2 for a in self.phases[p-1] if a.level<=x),default=0.)
        return max(old,high+max(10.,.05*high) if high else 0.)

    def target(self,p,budget,voltage,cap=100.):
        return max((x for x in self.knots(p) if x<=cap and self.upper(p,x,voltage)<=budget+1e-8),default=0.)

    def band(self,p,x,voltage,direction):
        a=self.point(p,x)
        if a is None:return None
        scale=(voltage/230.)**2
        all_values=a.up+a.down
        observed= a.up if direction=="up" or not a.down else a.down
        # Direction-specific center, pooled measured context envelope:
        # only one sweep in each direction and different concurrent loads.
        low=min(all_values)*scale;high=max(all_values)*scale
        return max(2.,low-max(25.,.05*low)),high+max(25.,.05*high),median(observed)*scale


def validated_model(db,profile,limit,margin):
    archive=_load(db.observer)
    if not archive or archive[1][1][2:4]!=(limit,margin):
        raise LiveFault("extended_matching_temperature_archive_required")
    _,case=load_cases(db.observer,db.calibration)
    if case.profile!=profile:raise LiveFault("extended_matching_approved_profile_required")
    with closing(sqlite3.connect(Path(db.observer).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as con:
        con.execute("BEGIN")
        starts=_events(con,FULL_START);points=_events(con,FULL_POINT)
        for rid,result in _events(con,FULL_RESULT):
            try:
                run=result["run_id"]
                sid,start=next((i,s) for i,s in starts if i<rid and s["run_id"]==run)
                meta=start["plan"]
                pressure=meta["pressure"]
                cfg=PressureConfig("sensor.archive_pressure","sensor.archive_maximum",
                                  pressure["max_age_s"],pressure["hydraulic_confirmed"],pressure["full_parallel_confirmed"])
                tariffs=meta["tariffs_eur_kwh"]
                base=TestPlan.from_settings(ShadowConfig(caps=tuple(meta["virtual_caps_w"])),meta["reserve_w"],
                     Tariffs(tariffs["import"],tariffs["export"]),profile,"variable_steps","adaptive_750")
                plan=plan_from_case(case,base,profile,cfg)
                comp=result["comparison"]
                if (start["version"] not in ("0.3.33","0.3.34","0.3.35")
                    or not _match_start(start,profile,limit,margin,case.evidence,plan.metadata())
                    or result["plan"]!=meta or result["status"]!="completed" or not _flags(result)
                    or not comp["complete"] or not comp["coverage_passed"] or not comp["full_parallel_confirmed"]
                    or not _verified_off(result)):
                    continue
                matches=[b for i,b in points if sid<i<rid and b["run_id"]==run]
                if len(matches)!=1:continue
                batch=matches[0];pt=batch["point"]
                if (not _flags(batch) or not _verified_off(batch) or not pt["zero_confirmed"]
                    or comp["points"]!=[pt]):continue
                expected=[(p,x) for p in PHASES for x in plan.up_levels[p-1]]
                expected += [(p,x) for p in reversed(PHASES) for x in reversed((0.,*plan.up_levels[p-1][:-1]))]
                steps=pt["completed_steps"]
                if ([(s["phase"],s["target_pct"]) for s in steps]!=expected
                    or len(steps)!=pt["step_count"] or comp["completed_steps"]!=len(steps)
                    or comp["total_steps"]!=len(steps)):continue
                cmds=batch["commands"];index=_snapshot_index(batch["raw"]);levels=[0.]*3
                source=[{} for _ in PHASES];last_end=-math.inf
                for s in steps:
                    p=s["phase"];x=s["target_pct"];old=s["old_pct"];ack=number(s["ack_wall"]);end=number(s["confirmed_wall"])
                    if (old!=levels[p-1] or not last_end<=ack<end or end-ack>(FEEDBACK_WAIT if x else OFF_WAIT)+1
                        or len([a for a in cmds if a["phase"]==p and a["percentage"]==x
                            and abs(a["ack_wall"]-ack)<.02 and not a.get("error")])!=1):
                        raise ValueError("extended_archive_step_invalid")
                    levels[p-1]=x;last_end=end
                    rows=s["measured_vectors"]
                    stamps=_verify_vectors(rows,index,profile,limit,margin,levels,ack,end,"full_range_step")
                    values=tuple(number(v["phases"][str(p)]["wp_230v"]) for v in rows)
                    _same(s["wp_230v_median"],median(values))
                    if x:
                        if len(stamps)!=4 or stamps[-1]-stamps[0]<2.9 or median(values)<=2 or max(values)-min(values)>max(15.,.05*median(values)):
                            raise ValueError("extended_archive_unstable_step")
                        d=source[p-1].setdefault(x,{})
                        d["up" if x>old else "down"]=values
                    elif len(stamps)<2:raise ValueError("extended_archive_unconfirmed_zero")
                hold=pt["full_hold"];vectors=hold["vectors"]
                if len(vectors)<MIN_HOLD_VECTORS:continue
                stamps=_verify_vectors(vectors,index,profile,limit,margin,(100.,)*3,
                    steps[sum(len(a) for a in plan.up_levels)-1]["confirmed_wall"],
                    steps[sum(len(a) for a in plan.up_levels)]["ack_wall"],"full_range_all_100")
                if stamps[-1]-stamps[0]<15. or any(b-a>3.5 for a,b in zip(stamps,stamps[1:])):continue
                _same(hold["duration_s"],stamps[-1]-stamps[0])
                _same(hold["total_wp_median_w"],median(sum(v["phases"][str(p)]["wp"] for p in PHASES) for v in vectors))
                _same(comp["full_parallel_power_w"],hold["total_wp_median_w"])
                full=[]
                for p in PHASES:
                    vals=tuple(v["phases"][str(p)]["wp_230v"] for v in vectors)
                    if max(vals)-min(vals)>max(15.,.05*median(vals)):raise ValueError("extended_archive_unstable_triple")
                    full.append(median(vals));source[p-1][100.]["up"]+=vals
                curves=tuple(tuple(DirectionPoint(x,d["up"],d.get("down",())) for x,d in sorted(m.items())) for m in source)
                return ExtendedModel(run,curves,case.evidence,tuple(full)),case
            except (ValueError,KeyError,TypeError,IndexError,StopIteration,OverflowError,LiveFault):
                continue
    raise LiveFault("extended_verified_full_range_archive_required")


@dataclass(frozen=True)
class ExtendedPlan(DynamicPlan):
    extended: ExtendedModel | None=None
    pressure_config: PressureConfig | None=None

    def steps(self,cycle):
        return LAST_STEPS if cycle==3 else STEPS

    def metadata(self):
        return dict(super().metadata(),scope="supervised_extended_dynamic_cascade",
                    model=self.extended.metadata(),pressure=self.pressure_config.metadata(),
                    synthetic_usable_steps_fraction=STEPS,final_cycle_steps_fraction=LAST_STEPS,
                    no_automatic_restart=True,eligible_for_live_control=False,
                    upper_at_approved_max_voltage=True,no_unmeasured_upper_interpolation=True,
                    below_model_reduction_policy={"only_positive_downward_setpoint":True,
                        "minimum_advancing_vectors":4,"minimum_span_s":2.9,
                        "wp_and_ap_decrease_required":True,"voltage_normalized_decrease_required":True,
                        "unchanged_upper_planning_and_timeout":True,
                        "diagnostic_only_no_model_learning":True})

    def status_metadata(self):
        # HA Recorder state attributes should remain compact. The detailed
        # model and all supporting measurements stay in the archive.
        d=self.metadata()
        d.pop("empirical_response_model",None)
        d["model"]={"source_full_range_run_id":self.extended.reference_run,
                    "measured_points_per_phase":tuple(len(x) for x in self.extended.phases),
                    "full_parallel_230v_w":self.extended.full_230v_w,
                    "detail_in_observer_db":True}
        return d


def make_plan(base,profile,pressure,model,case):
    if not pressure.configured or not pressure.hydraulic_confirmed or not pressure.full_parallel_confirmed:
        raise LiveFault("full_range_approved_profile_and_pressure_required")
    levels=[];upper=[]
    for p in PHASES:
        v=profile.limits[p].max_voltage_v
        budget=min(base.caps[p-1],profile.limits[p].max_power_w)
        x=model.target(p,budget,v)
        if x<=case.plan.levels[p-1]:raise LiveFault("extended_higher_support_unavailable",f"L{p}")
        # Ensure a sequence of supported steps can get there at the old rise limit.
        old=0.
        while old<x:
            nxt=model.target(p,model.upper(p,old,v)+RISE_W,v,x)
            if nxt<=old:raise LiveFault("extended_ramp_gap",f"L{p}")
            old=nxt
        levels.append(x);upper.append(model.upper(p,x,v))
    if base.max_seconds<3*sum(s for s,_ in STEPS)+sum(s for s,_ in LAST_STEPS)+30:
        raise LiveFault("extended_profile_duration_too_short")
    parallel=ParallelPlan(base,tuple(levels),max(base.caps))
    return ExtendedPlan(parallel,case.plan.parallel_run_id,tuple(upper),case.run_id,
                        case.plan.response,model,pressure)


def prepare_extended(db,base,profile,limit,margin,pressure):
    model,case=validated_model(db,profile,limit,margin)
    return make_plan(base,profile,pressure,model,case),case.evidence


class ExtendedTest(DynamicCascadeTest):
    def _upper(self,p,level):
        return self.dynamic_plan.extended.upper(p,level,self.runner.profile.limits[p].max_voltage_v)

    def _target_level(self,p,budget):
        return self.dynamic_plan.extended.target(p,max(0.,budget),
            self.runner.profile.limits[p].max_voltage_v,self.dynamic_plan.levels[p-1])

    async def _request(self,p,x,reason,vals):
        old=self.active.get(p,0.)
        model=self.dynamic_plan.extended
        if (not self.io.permitted or self.pending or p not in PHASES or x==old
            or x not in model.knots(p) or x>self.dynamic_plan.levels[p-1]
            or x>old and self._upper(p,x)-self._upper(p,old)>RISE_W+1e-8):
            raise LiveFault("extended_unauthorized_command")
        self.io.phase=p
        await self.io.command(p,x)
        ack=self.io.wall()
        self.pending={"phase":p,"old":old,"new":x,"ack":ack,"reason":reason,
                      "before_wp":vals[p]["wp"],"before_ap":vals[p]["ap"],"before_vp":vals[p]["vp"],
                      "under_samples":[],"extended_samples":[],"reduction_samples":[],
                      "deadline":self.io.mono()+(OFF_WAIT if x==0 else FEEDBACK_WAIT),"zeros":0,"stamps":None}
        self.last_ack=ack

    def _band(self,p,x,voltage,direction):
        band=self.dynamic_plan.extended.band(p,x,voltage,direction)
        if band:return band
        # The old fit can describe a supported low target, never the
        # preceding high setpoint. Keep its original response bounds.
        center=_nominal(self.evidence.fits[p-1].curve,x,voltage)
        tol=max(25.,.12*center)
        model=self.dynamic_plan.response
        ref=model.lower(p,x,voltage,center) if model else None
        return min(center-tol,ref["lower_w"]) if ref else center-tol,center+tol,center

    def _confirm_below_model_reduction(self,wall,r,vals,band):
        """Confirm physical downward response, not agreement with the model.

        Called after the existing live electrical/thermal/pressure and
        feedback checks. Never applies to rises, zero, or over-response.
        Require four jointly advancing electrical and grid report vectors,
        measurable WP and AP declines even after voltage normalization,
        a stable plateau, and other phases within their existing bands.
        Neither budgeting nor training incorporates the lower readings.
        """
        c=self.pending;p=c["phase"];x=c["new"];v=vals[p]
        if not 0<x<c["old"]:return False
        lo,hi,center=band
        samples=c["reduction_samples"]
        stamps=tuple(s for q in PHASES for s in self.runner._stamps(r,q))
        grid=tuple(self.io.grid[1])
        before_wp,before_ap,before_vp=c["before_wp"],c["before_ap"],c["before_vp"]
        scale=(230./v["vp"])**2;old_scale=(230./before_vp)**2
        # A voltage decrease alone must not qualify as a verified response.
        # At least 10% of a modeled meaningful reduction plus the existing
        # minimum 2 W/0.02 A directional evidence, in both raw and scaled WP.
        delta=max(2.,.10*max(0.,before_wp-center))
        ready=(bool(grid)
               and min(stamps)>c["ack"] and max(stamps)<=wall
               and max(stamps)-min(stamps)<=2. and min(grid)>c["ack"]
               and max(grid)<=wall and abs(min(grid)-min(stamps))<=3.5
               and wall-c["ack"]>=self.evidence.phases[p-1].reaction_s
               and abs(v["slp"]-x)<=SLP_TOL and abs(v["ilp"]-x)<=ILP_TOL
               and 2.<v["wp"]<=hi and v["ap"]>.02
               and before_wp-v["wp"]>=delta
               and before_ap-v["ap"]>.02
               and before_wp*old_scale-v["wp"]*scale>=max(2.,delta*old_scale)
               and before_ap*(230./before_vp)-v["ap"]*(230./v["vp"])>.02)
        for q,qx in self.active.items():
            if q==p:continue
            qv=vals[q]
            qlo,qhi,_=self._band(q,qx,qv["vp"],"up")
            if not (abs(qv["slp"]-qx)<=SLP_TOL and abs(qv["ilp"]-qx)<=ILP_TOL
                    and qlo<=qv["wp"]<=qhi and qv["ap"]>.02):
                ready=False
        if not ready:
            # Contradictory electrical measurements reset the window even
            # if a grid pair has only partially advanced.
            samples.clear()
            return False
        if grid!=self.grid_progress.last_pair:return False
        if samples:
            prev=samples[-1]
            if (min(stamps)-min(prev[0])>3.5 or any(a<b for a,b in zip(stamps,prev[0]))
                    or any(a<b for a,b in zip(grid,prev[1]))):
                samples.clear()
            elif not (all(a>b for a,b in zip(stamps,prev[0])) and all(a>b for a,b in zip(grid,prev[1]))):
                return False
        samples.append((stamps,grid,v["wp"],v["ap"],lo,v["vp"]));samples[:]=samples[-4:]
        if (len(samples)!=4 or min(samples[-1][0])-min(samples[0][0])<2.9
            or not any(a[2]<a[4] for a in samples)):
            return False
        powers=[a[2] for a in samples];currents=[a[3] for a in samples]
        if (max(powers)-min(powers)>max(15.,.05*median(powers))
            or max(currents)-min(currents)>max(.05,.05*median(currents))):
            return False
        self.active[p]=x
        self.transitions.append({"phase":p,"old_pct":c["old"],"new_pct":x,"reason":c["reason"],
            "ack_wall":c["ack"],"confirmed_wall":wall,
            "confirmation_mode":"extended_reduction_below_model",
            "model_conformance":False,"direction_expected_w":center,"observed_context_band_w":[lo,hi],
            "before_wp_w":before_wp,"before_ap_a":before_ap,"before_vp_v":before_vp,
            "measured_wp_w":median(powers),"measured_ap_a":median(currents),
            "measured_wp_range_w":[min(powers),max(powers)],
            "minimum_observed_wp_230v_w":min(a[2]*(230./a[5])**2 for a in samples),
            "minimum_observed_ap_a":min(currents),"vectors":len(samples),
            "not_a_model_validation_or_new_training_point":True})
        self.pending=None
        return True

    def _confirm(self,wall,r,vals):
        c=self.pending;p=c["phase"];x=c["new"];v=vals[p]
        direction="up" if x>c["old"] else "down"
        band=self.dynamic_plan.extended.band(p,x,v["vp"],direction)
        # Keep the older, independently validated rise model and measured
        # zero checks unchanged where no new exact point was measured.
        if not x:return super()._confirm(wall,r,vals)
        legacy=(band is None and c["old"]<=self.evidence.fits[p-1].curve.max_level
                and all(qx<=self.evidence.fits[q-1].curve.max_level for q,qx in self.active.items()))
        if legacy and direction=="up":return super()._confirm(wall,r,vals)
        if not band:band=self._band(p,x,v["vp"],direction)
        # Physical confirmation is separate from model conformance. The
        # original confirmation path still handles all nominal readings.
        if direction=="down" and self._confirm_below_model_reduction(wall,r,vals,band):
            self.progress({"below_model_reductions":sum(t.get("confirmation_mode")==
                "extended_reduction_below_model" for t in self.transitions)})
            return
        if legacy:return super()._confirm(wall,r,vals)
        lo,hi,center=band
        stamps=tuple(s for q in PHASES for s in self.runner._stamps(r,q))
        grid=min(self.io.grid[1])
        samples=c["extended_samples"]
        sign=1 if direction=="up" else -1
        before=c["before_wp"]
        change=sign*(center-before)
        # When the measured direction-specific center predicts a real
        # change, require WP movement, not only a matching setpoint.
        moving=(sign*(v["wp"]-before)>=max(2.,.10*change)
                if change>max(25.,.05*before) else
                sign*(v["wp"]-before)>=-max(15.,.05*before))
        ready=(min(stamps)>c["ack"] and max(stamps)<=wall
               and max(stamps)-min(stamps)<=2. and grid>c["ack"] and abs(grid-min(stamps))<=3.5
               and wall-c["ack"]>=self.evidence.phases[p-1].reaction_s
               and abs(v["slp"]-x)<=SLP_TOL and abs(v["ilp"]-x)<=ILP_TOL
               and lo<=v["wp"]<=hi and v["ap"]>.02
               and moving)
        for q,qx in self.active.items():
            if q==p:continue
            qv=vals[q]
            qb=self.dynamic_plan.extended.band(q,qx,qv["vp"],"up")
            if qb and not qb[0]<=qv["wp"]<=qb[1]:
                ready=False
        if ready:
            if samples and (min(stamps)-min(samples[-1][0])>3.5 or any(a<b for a,b in zip(stamps,samples[-1][0]))):
                samples.clear()
            if not samples or (all(a>b for a,b in zip(stamps,samples[-1][0])) and grid>samples[-1][1]):
                samples.append((stamps,grid,v["wp"],v["ap"]));samples[:]=samples[-4:]
        else:samples.clear()
        if (len(samples)==4 and min(samples[-1][0])-min(samples[0][0])>=2.9
            and max(a[2] for a in samples)-min(a[2] for a in samples)<=max(15.,.05*median(a[2] for a in samples))
            and max(a[3] for a in samples)-min(a[3] for a in samples)<=max(.05,.05*median(a[3] for a in samples))):
            self.active[p]=x
            self.transitions.append({"phase":p,"old_pct":c["old"],"new_pct":x,"reason":c["reason"],
                "ack_wall":c["ack"],"confirmed_wall":wall,"confirmation_mode":"extended_measured_context",
                "direction_expected_w":center,"observed_context_band_w":[lo,hi],"vectors":len(samples)})
            self.pending=None
        elif self.io.mono()>=c["deadline"]:
            raise LiveFault("extended_response_unconfirmed",f"L{p}",{"target_pct":x,"direction":direction,
                "direction_expected_w":center,"observed_context_band_w":[lo,hi],"values":v,"vectors":len(samples)})

    async def point(self,cycle):
        result=await super().point(cycle)
        deviations=[t for t in result["transitions"] if t.get("confirmation_mode")=="extended_reduction_below_model"]
        result["below_model_reductions"]=len(deviations)
        result["reduction_model_conformance_passed"]=not deviations
        return result

    def comparison(self):
        c=super().comparison()
        deviations=[t for t in self.transitions if t.get("confirmation_mode")=="extended_reduction_below_model"]
        # A completed test must actually use the newly supported range,
        # not just spend time at some old low-load combination.
        high={p:any(t["phase"]==p and t["new_pct"]==self.dynamic_plan.levels[p-1]
                    and t["confirmation_mode"]=="extended_measured_context"
                    for cy in self.points for t in cy["transitions"]) for p in PHASES}
        return dict(c,coverage_passed=c["coverage_passed"] and all(high.values()),
                    extended_phase_coverage=high,approved_voltage_limited_levels_pct=self.dynamic_plan.levels,
                    below_model_reductions=len(deviations),reduction_model_conformance_passed=not deviations,
                    below_model_reduction_diagnostics=deviations,
                    not_continuous_operation_validation=True)
