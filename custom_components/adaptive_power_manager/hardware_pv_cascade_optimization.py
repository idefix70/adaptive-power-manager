"""Read-only, held-out dynamic cascade policy comparison.

The surrogate models WP response and observed report timing, not physical
electrical/thermal safety or actual future PV. No HA commands, live runner,
guard writes, calibration promotion, or automatic policy selection.
"""
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from statistics import median
import json
import math
import sqlite3

from .const import PHASES
from .cascade import ShadowConfig
from .economic_comparison import Tariffs
from .hardware_pv_adaptive import load_adaptive_evidence
from .hardware_pv_cascade_live import (START_EVENT, POINT_EVENT, RESULT_EVENT, LEADS,
    RISE_W, HEADROOM, MAX_PAIR_SKEW, _events, _match_start, _verified_off,
    prepare_dynamic)
from .hardware_pv_dynamics import _load, _nominal
from .hardware_pv_response import Plant
from .parallel_response import observations_from_cycle
from .hardware_pv_test import TestPlan, FEEDBACK_WAIT, OFF_WAIT
from .live_config import LiveProfile, CONFIRMATIONS
from .live_runner import LiveFault

EVENT = "hardware_pv_cascade_optimization"
POLICIES = ("baseline", "restart", "voltage", "combined")
SCENARIOS = ("recorded", "slow_response", "voltage_rise", "voltage_limit", "meter_loss", "grid_loss")
MAX_REPORT_AGE = 10.
# Exploratory voltage planning only. Hard approved voltage and setpoint caps
# are unchanged. No claim that this adaptive allowance bounds future voltage.
VOLTAGE_HISTORY_S = 15.
VOLTAGE_MARGIN_FRACTION = .02


class ReadOnlyDB:
    def __init__(self, observer, calibration):
        self.observer = Path(observer).resolve()
        self.calibration = Path(calibration).resolve()

    def connect(self, path):
        return sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro", uri=True, timeout=5)


@dataclass(frozen=True)
class Sample:
    t: float
    gross: float
    voltage: tuple
    wp_stamps: tuple
    electrical: tuple
    grid: tuple
    measured_w: float


@dataclass(frozen=True)
class Cycle:
    lead: int
    samples: tuple
    actual: dict
    plateaus: tuple=()


@dataclass(frozen=True)
class Case:
    budget: float
    run_id: str
    plan: object
    profile: object
    evidence: object
    cycles: tuple


def _without_diagnostics(plan):
    return {k:v for k,v in plan.items() if k not in
            ("empirical_response_model","parallel_response_reference")}


def _cycle(batch,evidence=None,profile=None):
    point = batch["point"]
    rows = [r for r in batch["raw"] if r.get("cycle")==point["cycle"]]
    if len(rows)<20 or not _verified_off(batch):
        raise ValueError("unverified_cycle")
    first = rows[0];origin=float(first["wall"])
    samples=[];previous=-math.inf;old_electrical=None;old_grid=None
    for row in rows:
        wall=float(row["wall"]);t=wall-origin
        if abs(t-(float(row["mono"])-float(first["mono"])))>.05:
            raise ValueError("cycle_wall_mono_drift")
        gross=float(row["synthetic_surplus_w"]);actual=float(row["actual_heater_power_w"])
        if not all(math.isfinite(x) for x in (t,wall,gross,actual)) or gross<0 or actual<0:
            raise ValueError("invalid_cycle_row")
        if t<=previous or previous!=-math.inf and t-previous>2.5:
            raise ValueError("cycle_clock_gap")
        previous=t
        rr=row["readings"];vs=[];stamps=[];wp=[]
        for p in PHASES:
            for k in ("slp","ilp","wp","ap","vp"):
                z=rr[f"{k}{p}"];value=float(z["value"]);age=wall-float(z["reported"])
                if z["status"]!="fresh" or not math.isfinite(value) or not 0<=age<=MAX_REPORT_AGE:
                    raise ValueError("invalid_cycle_electrical")
                stamps.append(float(z["reported"])-origin)
                if k=="vp":
                    if value<=0:raise ValueError("invalid_voltage")
                    vs.append(value)
                if k=="wp":wp.append(float(z["reported"])-origin)
        if abs(actual-sum(float(rr[f"wp{p}"]["value"]) for p in PHASES))>1e-5:
            raise ValueError("inconsistent_total_wp")
        grid=tuple(float(s)-origin for s in row["actual_grid_reports"])
        if (row["actual_grid_reason"] is not None or len(grid) not in (1,2)
            or not all(math.isfinite(s) and 0<=t-s<=MAX_REPORT_AGE for s in grid)):
            raise ValueError("invalid_cycle_grid")
        stamps=tuple(stamps)
        # Differences below .001 s are rounding artifacts of wall/mono
        # conversion, never new reports.
        if old_electrical and any(a<b-.001 for a,b in zip(stamps,old_electrical)):
            raise ValueError("electrical_clock_regression")
        if old_grid and (len(grid)!=len(old_grid) or any(a<b-.001 for a,b in zip(grid,old_grid))):
            raise ValueError("grid_clock_regression")
        old_electrical=stamps;old_grid=grid
        samples.append(Sample(t,gross,tuple(vs),tuple(wp),stamps,grid,actual))
    metrics=point["metrics"]
    sums=Counter()
    for a,b in zip(samples,samples[1:]):
        dt=b.t-a.t
        # Validate archived usable/heat totals later using archived reserve.
        sums["heat"]+=a.measured_w*dt/3600.
    if abs(sums["heat"]-float(metrics["measured_heat_wh_estimate"]))>.02 or metrics["unknown_s"]!=0:
        raise ValueError("cycle_energy_mismatch")
    return Cycle(point["lead_phase"],tuple(samples),metrics,
        observations_from_cycle(batch,evidence,profile) if evidence is not None else ())


def load_cases(observer,calibration):
    """Match the two completed test tiers against earlier frozen evidence."""
    db=ReadOnlyDB(observer,calibration)
    original=_load(db.observer)
    if not original:raise ValueError("matching_original_training_required")
    _,archive,limit,margin,caps,reserve=original[1][1]
    d={k:True for k in CONFIRMATIONS}
    d.update({k:v for k,v in archive.items() if k!="limits"})
    for p,values in archive["limits"].items():
        d.update({k+p:v for k,v in values.items()})
    profile=LiveProfile.from_data(d)
    cases=[]
    with closing(db.connect(db.observer)) as con:
        con.execute("BEGIN")
        starts=_events(con,START_EVENT);points=_events(con,POINT_EVENT)
        results=_events(con,RESULT_EVENT)
        for tier in (750.,1000.):
            for rid,result in results:
                try:
                    if (result["status"]!="completed" or result["plan"]["model_budget_per_phase_w"]!=tier
                        or result["comparison"]["complete"] is not True
                        or result["comparison"]["coverage_passed"] is not True
                        or result["eligible_for_live_control"] is not False
                        or result["eligible_for_live_curve"] is not False or not _verified_off(result)):
                        continue
                    run=result["run_id"]
                    sid,start=next((i,s) for i,s in starts if i<rid and s["run_id"]==run)
                    if start["version"] not in ("0.3.27","0.3.28","0.3.29","0.3.30"):
                        continue
                    tariffs=start["plan"]["tariffs_eur_kwh"]
                    base=TestPlan.from_settings(ShadowConfig(caps=caps),reserve,
                        Tariffs(tariffs["import"],tariffs["export"]),profile,"variable_steps","adaptive_750")
                    ev=load_adaptive_evidence(db,base,profile,limit,margin)
                    plan=prepare_dynamic(db,base,profile,limit,margin,ev,tier)
                    if (result["plan"]!=start["plan"] or not _match_start(dict(start,plan=_without_diagnostics(start["plan"])),
                        profile,limit,margin,ev,_without_diagnostics(plan.metadata()))):
                        continue
                    batches=list(reversed([p for i,p in points if sid<i<rid and p["run_id"]==run]))
                    if (len(batches)!=4 or result["comparison"]["points"]!=[p["point"] for p in batches]
                        or [p["point"]["first_phase"] for p in batches]!=list(LEADS)
                        or not all(p["point"]["zero_dwell_confirmed"] is True for p in batches)):
                        continue
                    cycles=tuple(_cycle(b,ev,profile) for b in batches)
                    for cy in cycles:
                        available=sum(max(0.,a.gross-reserve)*(b.t-a.t)/3600.
                                      for a,b in zip(cy.samples,cy.samples[1:]))
                        if abs(available-cy.actual["usable_wh"])>.02:
                            raise ValueError("cycle_budget_mismatch")
                    cases.append(Case(tier,run,plan,profile,ev,cycles))
                    break
                except (KeyError,ValueError,TypeError,StopIteration,OverflowError,IndexError,LiveFault):
                    continue
            else:
                raise ValueError(f"matching_completed_dynamic_tier_{int(tier)}_required")
    return tuple(cases)


def _advanced(a,b):
    return len(a)==len(b) and all(x>y+.001 for x,y in zip(a,b))


def _gross(sample):
    return max(0.,sample.gross)


def _held_out_ratios(case,cycle):
    """Separate completed-cycle plateau model; never fit the evaluated cycle."""
    by={}
    for other in case.cycles:
        if other is cycle:continue
        for o in other.plateaus:
            nominal=_nominal(case.evidence.fits[o.phase-1].curve,o.level,230.)
            if nominal>=100:
                by.setdefault((o.phase-1,o.level),[]).append(o.power_230/nominal)
    return {k:median(v) for k,v in by.items()}


def _local_ratio(ratios,p,x):
    if (p,x) in ratios:return ratios[p,x]
    levels=sorted(k[1] for k in ratios if k[0]==p)
    lo=max((v for v in levels if v<x),default=None)
    hi=min((v for v in levels if v>x),default=None)
    if lo is None or hi is None or hi-lo>4.:return 1.
    return ratios[p,lo]+(ratios[p,hi]-ratios[p,lo])*(x-lo)/(hi-lo)


def simulate_cycle(case,cycle,policy,scenario,trace=False,plateau_model=False):
    """Simulate on the same recorded decision ticks and report deliveries.

    All decisions use only data delivered by the current tick. The recorded
    voltage trace is exogenous, not a counterfactual mains-voltage prediction.
    Actual grid load/temperature are NOT replayed as plant truth.
    """
    if policy not in POLICIES or scenario not in SCENARIOS:
        raise ValueError("invalid_comparison_mode")
    faster=policy in ("restart","combined")
    voltage_policy=policy in ("voltage","combined")
    ev=case.evidence;caps=case.plan.levels;reserve=case.plan.base.reserve
    maxv=tuple(case.profile.limits[p].max_voltage_v for p in PHASES)
    minv=tuple(case.profile.limits[p].min_voltage_v for p in PHASES)
    wait=max(g.reaction_s for g in ev.phases)
    ratios=_held_out_ratios(case,cycle) if plateau_model else {}
    plants=[Plant(f,"late" if scenario=="slow_response" else "typical")
            for f in ev.fits]
    levels=[0.]*3;active=[0.]*3;reports=[0.]*3
    history=[];commands=[];zero_trace=[];pending=None;zero=None
    # Both variants start with the same conservative verified-zero anchor.
    last_command=0.;fresh_after=0.;last_used=-math.inf
    last_electrical=None;last_grid=None;last_vector_used=None
    last_voltage=cycle.samples[0].voltage;last_electric_t=0.;last_grid_t=0.
    zero_confirmed_at=None;fault=None;last_budget=None;heated=False;first=None
    stats=Counter();order=tuple((cycle.lead-1+i)%3 for i in range(3))

    def issue(p,x,t,reason):
        nonlocal last_command,fresh_after
        # All positive commands are serialized and restricted to the same
        # exact shared support and approved experimental setpoint ceiling.
        if x>0 and (fault is not None or zero is not None or pending is not None
                    or not 0<x<=caps[p] or ev.clamp(p+1,x)!=x):
            raise AssertionError("invalid simulated positive request")
        commands.append({"t":round(t,4),"phase":p+1,"old":levels[p],"new":x,"reason":reason})
        levels[p]=x
        if x>0:plants[p].power_factor=_local_ratio(ratios,p,x)
        plants[p].command(t,x)
        last_command=t;fresh_after=t

    def all_off(t,reason):
        nonlocal pending,zero,zero_confirmed_at
        pending=None
        for p in range(3):issue(p,0.,t,reason)
        zero={"ack":t,"seen":None,"count":0};zero_confirmed_at=None
        stats["zero_requests"]+=1

    def watts(p,x,v):
        return ev.phases[p].upper(x,v)

    def target(p,budget,v):
        x=ev.clamp(p+1,ev.phases[p].level(max(0.,budget),v))
        return min(caps[p],x)

    samples=cycle.samples
    for i,s in enumerate(samples):
        t=s.t;duration=samples[i+1].t-t if i+1<len(samples) else 0.
        gross=_gross(s);budget=max(0.,gross-reserve)
        # Stress input changes actual and delivered voltages causally. The
        # original hard approved voltage ceiling is never raised.
        def voltage_at(p,stamp):
            v=s.voltage[p];m=maxv[p]
            if scenario=="voltage_limit" and 57<=stamp<62:return m+1.
            if scenario=="voltage_rise" and 75<=stamp<115:return v+6.
            return v
        actual_v=tuple(voltage_at(p,t) for p in range(3))
        physical=[plants[p].at(t)*(actual_v[p]/230.)**2 for p in range(3)]
        actual=max(0.,sum(physical))
        stats["available"]+=budget*duration/3600.;stats["heat"]+=actual*duration/3600.
        stats["useful"]+=min(actual,budget)*duration/3600.
        imp=max(0.,actual-gross)
        stats["import"]+=imp*duration/3600.;stats["import_s"]+=duration if imp>0 else 0.
        stats["peak_import"]=max(stats["peak_import"],imp)
        stats["peak_w"]=max(stats["peak_w"],actual)
        stats["reserve"]+=max(0.,min(actual,gross)-budget)*duration/3600.
        if budget>0 and actual<=2:stats["off_s"]+=duration
        if actual>2:heated=True
        if sum(w>2 for w in physical)==3:stats["triple_s"]+=duration

        meter_missing=scenario=="meter_loss" and 57<=t<82
        grid_missing=scenario=="grid_loss" and 57<=t<82
        electric_new=not meter_missing and (last_electrical is None or _advanced(s.electrical,last_electrical))
        grid_new=not grid_missing and (last_grid is None or _advanced(s.grid,last_grid))
        if electric_new:
            last_electrical=s.electrical;last_electric_t=min(s.electrical)
            last_voltage=tuple(voltage_at(p,s.electrical[p*5+4]) for p in range(3))
            # Delayed delivered WP, no access to the current unreported truth.
            reports=[plants[p].at(s.wp_stamps[p])*(voltage_at(p,s.wp_stamps[p])/230.)**2
                     for p in range(3)]
            history.append((t,last_voltage))
            history=[a for a in history if t-a[0]<=VOLTAGE_HISTORY_S]
        if grid_new:
            last_grid=s.grid;last_grid_t=min(s.grid)
        last_budget_value=last_budget;last_budget=budget
        stale=t-last_electric_t>=MAX_REPORT_AGE or t-last_grid_t>=MAX_REPORT_AGE
        if (fault is None and (stale or any(not lo<=v<=hi for lo,v,hi in zip(minv,last_voltage,maxv))
            or any(w>case.profile.limits[p+1].max_power_w for p,w in enumerate(reports)))):
            fault="modeled_missing_or_out_of_limit_report";all_off(t,"fault")
        # Full-off completion requires two wholly advancing post-command
        # modeled zero vectors. Keep the fresh-report anchor AFTER verification.
        if zero is not None:
            if electric_new and min(s.electrical)>zero["ack"] and all(abs(w)<=2 for w in reports):
                if zero["seen"] is None or _advanced(s.electrical,zero["seen"]):
                    zero["seen"]=s.electrical;zero["count"]+=1
                if zero["count"]>=2:
                    zero_trace.append({"last_zero_command":zero["ack"],"confirmed_at":t})
                    active=[0.]*3;zero=None;zero_confirmed_at=t;fresh_after=t
                    if not faster:last_command=t
            elif electric_new:
                zero["seen"]=None;zero["count"]=0
            if zero is not None and t-zero["ack"]>=OFF_WAIT:
                fault=fault or "modeled_zero_timeout"
            continue
        if fault is not None:continue
        if budget<=0:
            if last_budget_value!=0 or any(levels) or pending is not None:
                all_off(t,"zero_budget")
            continue
        measured=sum(reports)
        if measured>gross or (pending is not None and pending["new"]>pending["old"]
                             and last_budget_value is not None and budget<last_budget_value):
            all_off(t,"positive_budget_reset");continue
        if pending is not None:
            p=pending["p"];ack=pending["ack"];x=pending["new"]
            direction="up" if x>pending["old"] else "down"
            expected=_nominal(ev.fits[p].curve,x,last_voltage[p]) if x else 0.
            if electric_new and min(s.electrical)>ack:
                if x:
                    if (t-ack>=wait and s.wp_stamps[p]>=ack+ev.fits[p].shapes[direction]["typical"].settled
                        and reports[p]>2 and abs(reports[p]-expected)<=max(25.,.12*expected)):
                        active[p]=x;pending=None
                elif abs(reports[p])<=2:
                    pending["zeros"]+=1
                    if pending["zeros"]>=2:active[p]=0.;pending=None
                else:pending["zeros"]=0
            if pending is not None and t-ack>=(OFF_WAIT if not x else FEEDBACK_WAIT):
                fault="modeled_feedback_timeout";all_off(t,"fault")
            continue
        # Both planning variants retain the same sequential allocation,
        # maximum experimental setpoints, reserve, ramp limit and headroom.
        planning=maxv
        if voltage_policy and history:
            planning=tuple(min(maxv[p],last_voltage[p]+max(
                VOLTAGE_MARGIN_FRACTION*last_voltage[p],
                2*(max(v[p] for _,v in history)-min(v[p] for _,v in history))))
                for p in range(3))
        desired=[0.]*3;remaining=budget
        for p in order:
            bias=max(0.,reports[p]-watts(p,active[p],planning[p])) if active[p] else 0.
            desired[p]=target(p,remaining-bias,planning[p])
            remaining=max(0.,remaining-watts(p,desired[p],planning[p])-bias)
            if desired[p]<caps[p]:break
        drops=[p for p in reversed(order) if desired[p]<active[p]]
        if drops:
            p=drops[0];old=active[p];issue(p,desired[p],t,"reduce_tail")
            pending={"p":p,"old":old,"new":desired[p],"ack":t,"zeros":0}
            continue
        # Never reuse the confirmation vectors as a new post-zero pair.
        fresh=(not meter_missing and not grid_missing and last_electrical is not None and last_grid is not None and
            (last_vector_used is None or _advanced(last_electrical,last_vector_used)) and
            min(last_grid)>max(fresh_after,last_used) and min(last_electrical)>fresh_after
            and max(last_electrical)-min(last_electrical)<=2. and
            abs(min(last_grid)-min(last_electrical))<=MAX_PAIR_SKEW and
            t-min(last_grid)<MAX_REPORT_AGE and t-min(last_electrical)<MAX_REPORT_AGE)
        if fresh:last_used=min(last_grid);last_vector_used=last_electrical
        if not fresh or gross-measured<=reserve or t-last_command<wait-.001:
            continue
        for p in order:
            old=active[p]
            if desired[p]<=old:continue
            if any(active[q]!=caps[q] for q in order[:order.index(p)]):break
            committed=sum(max(reports[q],watts(q,active[q],planning[q])) for q in range(3))
            free=max(0.,budget-committed)
            allowed=min(watts(p,desired[p],planning[p]),watts(p,old,planning[p])+RISE_W,
                        watts(p,old,planning[p])+HEADROOM*free)
            x=target(p,allowed,planning[p])
            if x>old:
                issue(p,x,t,"rise");pending={"p":p,"old":old,"new":x,"ack":t,"zeros":0}
                if first is None:first=p+1
            break
    result={"available_wh":round(stats["available"],5),"useful_wh":round(stats["useful"],5),
            "heat_wh":round(stats["heat"],5),"capture_pct":round(100*stats["useful"]/stats["available"],3),
            "fictional_import_wh":round(stats["import"],5),"fictional_import_s":round(stats["import_s"],3),
            "reserve_breach_wh":round(stats["reserve"],5),"peak_import_w":round(stats["peak_import"],2),
            "peak_w":round(stats["peak_w"],2),"off_while_available_s":round(stats["off_s"],3),
            "triple_s":round(stats["triple_s"],3),"zero_requests":stats["zero_requests"],
            "positive_commands":sum(c["new"]>0 for c in commands),"first_phase":first,"fault":fault,
            "modeled_final_zero":zero is None and pending is None and not any(levels)
                and zero_confirmed_at is not None and all(w<=2 for w in reports),
            "modeled_heated":heated}
    if trace:result.update(trace=commands,zero_trace=zero_trace)
    return result


def _aggregate(rows):
    a=Counter()
    for r in rows:
        for k in ("available_wh","useful_wh","heat_wh","fictional_import_wh","fictional_import_s",
                  "reserve_breach_wh","off_while_available_s","triple_s","positive_commands","zero_requests"):
            a[k]+=r[k]
    return dict({k:round(v,5) for k,v in a.items()},
        capture_pct=round(100*a["useful_wh"]/a["available_wh"],3),
        peak_import_w=max(r["peak_import_w"] for r in rows),peak_w=max(r["peak_w"] for r in rows),
        modeled_final_zero=all(r["modeled_final_zero"] for r in rows),
        first_phases=[r["first_phase"] for r in rows],
        faults=[r["fault"] for r in rows if r["fault"]])


def _compact_recorded(r,baseline):
    keys=("capture_pct","useful_wh","fictional_import_wh","peak_import_w",
          "off_while_available_s","modeled_final_zero","first_phases","faults")
    return dict({k:r[k] for k in keys},
        delta_capture_pp=round(r["capture_pct"]-baseline["capture_pct"],3),
        delta_fictional_import_wh=round(r["fictional_import_wh"]-baseline["fictional_import_wh"],5))


def _compact_stress(trials):
    return {policy:{mode:{"capture_pct":r["capture_pct"],"fictional_import_wh":r["fictional_import_wh"],
             "peak_import_w":r["peak_import_w"],"modeled_final_zero":r["modeled_final_zero"],
             "fault_count":len(r["faults"])} for mode,r in data.items() if mode!="recorded"}
            for policy,data in trials.items()}


def compare_dynamic_optimization(observer,calibration):
    base={"schema":1,"algorithm_version":"0.3.30","mode":EVENT,"diagnostic_only":True,
          "no_hardware_commands":True,"eligible_for_live_control":False,"eligible_for_live_curve":False}
    try:cases=load_cases(observer,calibration)
    except (ValueError,LiveFault,sqlite3.Error) as exc:
        return dict(base,status="no_data",summary={"reason":str(exc)})
    summary={};details={}
    for case in cases:
        tag=str(int(case.budget));trials={};full={}
        for policy in POLICIES:
            trials[policy]={};full[policy]={}
            for scenario in SCENARIOS:
                rows=[simulate_cycle(case,c,policy,scenario) for c in case.cycles]
                trials[policy][scenario]=_aggregate(rows)
                full[policy][scenario]=rows
        held_out={}
        for policy in POLICIES:
            held_out[policy]={}
            for scenario in SCENARIOS:
                rows=[simulate_cycle(case,c,policy,scenario,plateau_model=True) for c in case.cycles]
                held_out[policy][scenario]=_aggregate(rows)
        measured={k:round(sum(c.actual[k] for c in case.cycles),5)
                  for k in ("usable_wh","useful_wh","measured_heat_wh_estimate","fictional_import_wh","reserve_breach_wh")}
        measured["capture_pct"]=round(100*measured["useful_wh"]/measured["usable_wh"],3)
        measured["peak_import_w"]=max(c.actual["peak_fictional_import_w"] for c in case.cycles)
        measured["peak_w"]=max(c.actual["peak_measured_w"] for c in case.cycles)
        baseline=trials["baseline"]["recorded"]
        error=round(baseline["capture_pct"]-measured["capture_pct"],3)
        # Baseline fidelity is diagnostic, not validation of physical behavior.
        suitable=abs(error)<=5 and not baseline["faults"] and baseline["modeled_final_zero"] and baseline["first_phases"]==list(LEADS)
        comparison={policy:_compact_recorded(t["recorded"],baseline) for policy,t in trials.items()}
        held_base=held_out["baseline"]["recorded"]
        held_error=round(held_base["capture_pct"]-measured["capture_pct"],3)
        held_comparable=abs(held_error)<=5 and not held_base["faults"] and held_base["modeled_final_zero"] and held_base["first_phases"]==list(LEADS)
        held_summary={policy:_compact_recorded(data["recorded"],held_base) for policy,data in held_out.items()}
        summary[tag]={"source_run_id":case.run_id,"measured":measured,"baseline_capture_error_pp":error,
            "held_out_plateau_baseline_error_pp":held_error,
            "held_out_plateau_baseline_import_error_wh":round(held_base["fictional_import_wh"]-measured["fictional_import_wh"],5),
            "held_out_plateau_baseline_peak_import_error_w":round(held_base["peak_import_w"]-measured["peak_import_w"],2),
            "held_out_plateau_comparable_within_5pp":held_comparable,
            "held_out_plateau_comparison":held_summary,
            "held_out_plateau_stress":_compact_stress(held_out),
            "baseline_comparable_within_5pp":suitable,"recorded_clock_comparison":comparison,
            "baseline_import_error_wh":round(baseline["fictional_import_wh"]-measured["fictional_import_wh"],5),
            "baseline_peak_import_error_w":round(baseline["peak_import_w"]-measured["peak_import_w"],2),
            "stress_details_in_database":True}
        details[tag]={"independent_single_phase_cycles":full,"independent_single_phase":trials,"held_out_plateau":held_out}
    return dict(base,status="limited",summary={"tiers":summary,
        "clock":"archived decision/report ticks; causal voltage replay; modeled WP plant",
        "voltage_margin":"max(2% of reported voltage, twice trailing 15s voltage range); capped at archived approved maximum",
        "restart":"unchanged reaction floor from simulated last zero command, two advancing modeled zero vectors plus newer pair",
        "reserve_caps_rise_headroom_unchanged":True,"no_automatic_strategy_selection":True,
        "plateau_model":"median voltage-normalized minimum WP ratios at observed or locally bracketed levels from other completed cycles; independent fit elsewhere",
        "voltage_replay_is_exogenous":True,"zero_is_simulated_not_hardware_confirmation":True,
        "no_model_of_ap_ilp_slp_thermal_or_physical_safety":True,
        "report_loss_assumes_simulated_zero_command_delivery":True,
        "stress_cycles_independent_no_restart_after_fault_within_cycle":True},details={"trials":details})
