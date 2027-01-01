"""Offline multiphase thought experiment, no actuator or HA interfaces.

Single-heater measured response curves are used only within their common
observed support. Parallel electrical/thermal behavior is NOT established.
"""
from dataclasses import dataclass
from statistics import median
from contextlib import closing
from pathlib import Path
import sqlite3
import json
import math
from .const import PHASES
from .hardware_pv_dynamics import _load, _nominal
from .hardware_pv_response import load_runs, fit, Plant
from .hardware_pv_reductions import _adaptive_archives
from .hardware_pv_test import ADAPTIVE_TEST_POLICIES

EVENT="hardware_pv_cascade_comparison"
DT=.25
ZERO_WAIT=15.
GAP_LIMIT=10.
CONFIRM_LIMIT=15.
MODES=("typical","slow","hypothetical_sag","grid_loss","meter_loss")


@dataclass(frozen=True)
class Evidence:
    guards: tuple
    fits: tuple
    caps: tuple
    reserve: float
    voltage: tuple
    grid_s: tuple  # median, upper observed percentile
    heat_s: tuple
    run_ids: tuple
    training_ids: tuple
    grid_timing_source: str="hardware_test_report_clock"
    grid_cadence_signature: str | None=None


def _periods(cases,key):
    intervals=[]
    for c in cases:
        vals=[key(t) for t in c.ticks]
        stamps=sorted(set(vals))
        intervals.extend(b-a for a,b in zip(stamps,stamps[1:]) if b-a>.01)
    if len(intervals)<10 or max(intervals)>GAP_LIMIT:
        raise ValueError("insufficient healthy report timing")
    a=sorted(intervals)
    return (median(a),a[math.ceil(.95*len(a))-1])


def _grid_cadence(path,expected_signature=None):
    """Use a ready measured grid cadence, never an unrelated configured fallback."""
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as con:
        for j, in con.execute("SELECT details_json FROM observer_runs WHERE event_type="
                               "'grid_report_cadence' ORDER BY id DESC LIMIT 100"):
            try:
                d=json.loads(j);sig=d.get("source_signature")
                if expected_signature is not None and sig!=expected_signature:
                    continue
                if not sig or d["status"]!="ready" or d["eligible_for_cadence_matched_model"] is not True:
                    continue
                stats=d["paired_progress"];a,b=float(stats["median_s"]),float(stats["p95_s"])
                if (stats["interval_count"]>=30 and .1<=a<=b<GAP_LIMIT
                        and stats.get("gaps_over_10s")==0):
                    return ((a,b),sig)
            except (ValueError,TypeError,KeyError,OverflowError):
                continue
    return None


def evidence(path,expected_signature=None):
    legacy=_load(path)
    if not legacy:
        raise ValueError("matching_original_training_required")
    training=[r for r in load_runs(path,legacy) if r.run_id!=legacy[1][0] and r.profile=="reference_steps"]
    if len(training)<2 or len({r.run_id for r in training})!=len(training):
        raise ValueError("independent_response_training_required")
    fits=tuple(fit([r.traces[p-1] for r in training]) for p in PHASES)
    pair=_adaptive_archives(path,legacy,fits)
    if not pair:
        raise ValueError("matching_completed_adaptive_pair_required")
    cases=[c for a in pair for c in a[2]]
    archived_grid=_periods(cases,lambda t:min(t.stamps[5:]))
    cadence=_grid_cadence(path,expected_signature)
    return Evidence(tuple(c.model for c in pair[0][2]),fits,pair[0][2][0].plan.caps,
        pair[0][2][0].plan.reserve,
        tuple(median([t.voltage for c in cases if c.phase==p for t in c.ticks]) for p in PHASES),
        cadence[0] if cadence else archived_grid,_periods(cases,lambda t:t.stamps[2]),
        tuple(a[0] for a in pair),tuple(r.run_id for r in training),
        "recorded_grid_cadence" if cadence else "hardware_test_report_clock",cadence[1] if cadence else None)


def profiles(caps,reserve):
    """Accelerated FICTIONAL surplus profiles, never real day forecasts."""
    total=sum(caps)
    def plateaus(*parts):
        return tuple(v for v,n in parts for _ in range(n))
    def ramps(a,b,n):
        return tuple(a+(b-a)*i/max(1,n-1) for i in range(n))
    # Three distinct heating cycles followed by verified zero; plateau
    # profiles are sized to exceed even the configured full phase caps.
    rot=plateaus((-150,25),(.19*total+reserve,55),(.42*total+reserve,60),
        (total+reserve,75),(.34*total+reserve,45),(-100,35),
        (total+reserve,90),(-100,35),(total+reserve,90),(-100,40))
    sun=plateaus((-100,20))+ramps(reserve,1.05*total+reserve,180)+plateaus(
        (1.05*total+reserve,90))+ramps(1.05*total+reserve,reserve,120)+plateaus((-150,40))
    cloud=plateaus((-100,20),(.85*total+reserve,70),(.15*total+reserve,30),
        (.75*total+reserve,65),(-500,12),(.95*total+reserve,70),
        (.33*total+reserve,30),(-200,40))
    return {"rotating_plateaus":rot,"compressed_sunny_day":sun,"cloud_and_house_load":cloud}


def simulate(ev,values,strategy,mode,trace=False):
    if strategy not in ADAPTIVE_TEST_POLICIES or mode not in MODES:
        raise ValueError("unknown offline policy")
    up,headroom=ADAPTIVE_TEST_POLICIES[strategy]
    slow=mode!="typical"
    gp,hp=ev.grid_s[int(slow)],ev.heat_s[int(slow)]
    if not all(.1<=x<GAP_LIMIT for x in (gp,hp)):
        raise ValueError("unusable report period")
    plants=[Plant(f,"late" if slow else "typical",
        power_factor=f.power_factors[2 if slow else 1]) for f in ev.fits]
    support=[(math.ceil(2*max(g.first_positive_level,f.curve.first_positive_level))/2.,
              math.floor(2*min(g.max_level,f.curve.max_level))/2.) for g,f in zip(ev.guards,ev.fits)]
    if any(not 0<a<=b<=100 for a,b in support):
        raise ValueError("no shared positive support")
    levels=[0.]*3;ack=[-math.inf]*3;pending=[False]*3;zero_counts=[0]*3
    confirmed=[False]*3;directions=["zero"]*3
    voltage=list(ev.voltage);reports=[0.]*3
    last_heat=last_grid=-math.inf;next_heat=next_grid=0.
    paired_heat_stamp=-math.inf;net=None;paired_total=0.
    last_command=-math.inf;last_rise_grid=-math.inf
    lead=0;rotations=[];zero_since=None;heated=False;fault=None
    commands=[];sectors=[0.]*4;phase_wh=[0.]*3
    peak=0.;peak_import=0.;import_wh=useful_wh=heat_wh=usable_wh=reserve_wh=import_s=0.
    min_voltage=list(ev.voltage);max_voltage=list(ev.voltage)
    loss_start=105.;loss_end=130.
    rise_block_count=0

    def request(p,level,t,reason):
        nonlocal last_command,last_rise_grid
        if level==levels[p]:return
        if level>0:
            assert fault is None and not any(pending) and support[p][0]<=level<=support[p][1]
            assert net is not None and net>=0
            if level>levels[p]:last_rise_grid=last_grid
        direction="zero" if not level else "up" if level>levels[p] else "down"
        commands.append({"t":t,"phase":p+1,"old":levels[p],"new":level,
                         "reason":reason,"learned_grid_stamp":last_grid,
                         "grid_net_w":net,"lead_phase":lead+1})
        plants[p].command(t,level);levels[p]=level
        directions[p]=direction;ack[p]=t;pending[p]=True
        confirmed[p]=False;zero_counts[p]=0
        last_command=t

    def max_level(p,v):
        g=ev.guards[p]
        upper=min(support[p][1],g.level(ev.caps[p],v))
        return upper if upper>=support[p][0] else 0.

    def target(p,budget,v):
        g=ev.guards[p];x=min(max_level(p,v),g.level(max(0.,budget),v))
        return x if x>=support[p][0] else 0.

    for step in range(round(len(values)/DT)):
        t=step*DT;gross=values[min(len(values)-1,int(t))]
        # Hypothetical voltage sensitivity ONLY, not a model of measured
        # multiphase coupling: 1% less voltage per additional active command.
        sag=(.01*max(0,sum(x>0 for x in levels)-1)) if mode=="hypothetical_sag" else 0.
        v=[x*(1-sag) for x in ev.voltage]
        truth=[max(0.,plant.at(t))*(vp/230.)**2 for plant,vp in zip(plants,v)]
        total=sum(truth);active=sum(x>2. for x in truth)
        sectors[active]+=DT;peak=max(peak,total)
        min_voltage=[min(a,b) for a,b in zip(min_voltage,v)];max_voltage=[max(a,b) for a,b in zip(max_voltage,v)]
        if active and not fault:heated=True
        for p,w in enumerate(truth):phase_wh[p]+=w*DT/3600.
        available=max(0.,gross-ev.reserve)
        usable_wh+=available*DT/3600.;useful_wh+=min(available,total)*DT/3600.
        heat_wh+=total*DT/3600.
        imp=max(0.,total-max(0.,gross));import_wh+=imp*DT/3600.
        if imp>1e-8:import_s+=DT
        peak_import=max(peak_import,imp)
        reserve_wh+=max(0.,min(total,max(0.,gross))-available)*DT/3600.
        grid_missing=mode=="grid_loss" and loss_start<=t<loss_end
        heat_missing=mode=="meter_loss" and loss_start<=t<loss_end
        if t+1e-8>=next_heat:
            while next_heat<=t+1e-8:next_heat+=hp
            if not heat_missing:
                reports=truth.copy();voltage=v.copy();last_heat=t
                for p in range(3):
                    if levels[p]==0:
                        if last_heat>ack[p] and reports[p]<=2.:
                            zero_counts[p]=min(2,zero_counts[p]+1)
                            if zero_counts[p]>=2:pending[p]=False;confirmed[p]=True
                        else:zero_counts[p]=0;confirmed[p]=False
                    elif pending[p]:
                        f=ev.fits[p];expected=_nominal(f.curve,levels[p],voltage[p])
                        delay=max(f.confirmation[1],f.shapes[directions[p]]["typical"].settled)
                        if t>=ack[p]+delay and abs(reports[p]-expected)<=max(25.,.12*expected):
                            pending[p]=False;confirmed[p]=True
        if t+1e-8>=next_grid:
            while next_grid<=t+1e-8:next_grid+=gp
            if not grid_missing:
                net=gross-total;last_grid=t
                # Causal nearest previous delivered WP vector, never a
                # future or unreported plant reading. Pair is frozen here.
                paired_total=sum(reports);paired_heat_stamp=last_heat
        fresh_grid=t-last_grid<GAP_LIMIT
        fresh_heat=t-last_heat<GAP_LIMIT
        valid_pair=(net is not None and fresh_grid and fresh_heat
                    and 0<=last_grid-paired_heat_stamp<=hp+DT+.001)
        if not fault and ((t>=GAP_LIMIT and (not fresh_grid or not fresh_heat))
                           or any(x and t-a>=CONFIRM_LIMIT for x,a in zip(pending,ack))):
            fault="modeled_missing_or_unconfirmed_feedback"
        budget=max(0.,net+paired_total-ev.reserve) if valid_pair else 0.
        order=tuple((lead+i)%3 for i in range(3))
        if fault or not valid_pair or budget<=0 or net<0:
            # Latch model faults, all-phase zero on unknown data. Report loss
            # assumes zero delivery, not proof of actual emergency switching.
            for p in reversed(order):
                if levels[p]>0:request(p,0.,t,"fault" if fault else "reported_zero_or_import")
            if fault or not valid_pair or budget>0:
                zero_since=None
            elif all(confirmed) and not any(pending):
                # Rotate only after a HEATED cycle with confirmed all-off
                # and a continuous reported zero budget, not after a dropout.
                if zero_since is None:zero_since=t
                if heated and t-zero_since>=ZERO_WAIT:
                    previous=lead;lead=(lead+1)%3;heated=False
                    rotations.append({"t":t,"previous":previous+1,"next":lead+1})
            continue
        zero_since=None
        if any(pending):
            continue
        # Compute sequential targets from conservative model upper estimates.
        # Bias from higher-than-modeled reported WP is carried forward.
        remain=budget;wanted=[0.]*3
        for p in order:
            g=ev.guards[p];current=g.upper(levels[p],voltage[p])
            bias=max(0.,reports[p]-current) if levels[p] else 0.
            maxp=max_level(p,voltage[p])
            x=target(p,remain-bias,voltage[p]);wanted[p]=x
            remain=max(0.,remain-g.upper(x,voltage[p])-bias)
            if not maxp or x<maxp:break
        # Reduce the tail before allowing new rises; never overlap nonzero
        # commands. Zero commands can override outstanding requests above.
        reductions=[p for p in reversed(order) if wanted[p]<levels[p]]
        if reductions:
            p=reductions[0];request(p,wanted[p],t,"reduce_tail");continue
        # Every global rise uses a *new* paired report after last command.
        # No unobserved positive steps on other phases.
        if (net<=ev.reserve or not all(confirmed) or last_grid<=max(last_rise_grid,last_command)
                or paired_heat_stamp<=last_command or t-last_command<max(g.reaction_s for g in ev.guards)):
            rise_block_count+=1;continue
        for p in order:
            if wanted[p]<=levels[p]:continue
            if any(levels[q]!=max_level(q,voltage[q]) or not confirmed[q] for q in order[:order.index(p)]):
                break
            g=ev.guards[p]
            current=g.upper(levels[p],voltage[p])
            committed=sum(max(reports[q],ev.guards[q].upper(levels[q],voltage[q])) for q in range(3))
            free=max(0.,budget-committed)
            allowed=min(g.upper(wanted[p],voltage[p]),current+up,current+headroom*free)
            x=target(p,allowed,voltage[p])
            if x>levels[p]:request(p,x,t,"rise")
            break
    result={"capture_pct":round(100*useful_wh/usable_wh,3) if usable_wh else None,
        "usable_wh":round(usable_wh,5),"useful_heat_wh":round(useful_wh,5),
        "heater_wh":round(heat_wh,5),"fictional_import_wh":round(import_wh,5),
        "fictional_import_s":round(import_s,3),"fictional_import_peak_w":round(peak_import,2),
        "reserve_consumption_wh":round(reserve_wh,5),"peak_total_heater_w":round(peak,2),
        "simultaneous_seconds":{str(i):round(x,3) for i,x in enumerate(sectors)},
        "maximum_concurrent":max(i for i,s in enumerate(sectors) if s>0),
        "phase_heater_wh":{str(i+1):round(w,5) for i,w in enumerate(phase_wh)},
        "positive_commands":sum(c["new"]>0 for c in commands),"rotations":rotations,
        "final_zero_confirmed":not any(levels) and not any(pending) and all(confirmed)
                               and all(plant.at(len(values))==0. for plant in plants),
        "fault":fault,"rise_wait_ticks":rise_block_count,
        "hypothetical_voltage_range_v":{str(i+1):[round(a,2),round(b,2)]
                                       for i,(a,b) in enumerate(zip(min_voltage,max_voltage))}}
    if trace:result["commands"]=commands
    return result


def compare_cascade(path,expected_signature=None):
    base={"schema":1,"algorithm_version":"0.3.25","mode":EVENT,"diagnostic_only":True,
          "no_hardware_commands":True,"eligible_for_live_control":False,"eligible_for_live_curve":False}
    try:ev=evidence(path,expected_signature)
    except ValueError as exc:
        return dict(base,status="no_data",summary={"reason":str(exc)})
    trials={}
    for strategy in ADAPTIVE_TEST_POLICIES:
        trials[strategy]={}
        for name,values in profiles(ev.caps,ev.reserve).items():
            trials[strategy][name]={mode:simulate(ev,values,strategy,mode) for mode in MODES}
    summary={"training_run_ids":ev.training_ids,"measured_pair_ids":ev.run_ids,
        "archived_reserve_w":ev.reserve,"archived_caps_w":ev.caps,
        "grid_report_period_s":ev.grid_s,"wp_report_period_s":ev.heat_s,
        "grid_timing_source":ev.grid_timing_source,"grid_cadence_signature":ev.grid_cadence_signature,
        "periods":"median,p95 observed intervals; regularized simulated clocks",
        "voltage_single_phase_medians_v":ev.voltage,"hypothetical_sag_per_additional_phase_pct":1.,
        "configured_full_range_not_extrapolated":True,
        "shared_max_setpoint_pct":{str(p):math.floor(2*min(g.max_level,f.curve.max_level))/2.
                                  for p,g,f in zip(PHASES,ev.guards,ev.fits)},
        "zero_budget_wait_s":ZERO_WAIT,"parallel_model_validated":False,
        "no_model_of_thermal_or_total_circuit_limits":True,
        "report_loss_assumes_zero_command_delivery":True,"not_a_live_recommendation":True,
        "no_automatic_strategy_selection":True,
        "typical":{s:{p:rows["typical"] for p,rows in cases.items()} for s,cases in trials.items()},
        "sensitivity":{s:{p:{m:{k:r[k] for k in ("capture_pct","fictional_import_wh","maximum_concurrent","final_zero_confirmed","fault")}
                            for m,r in rows.items()} for p,rows in cases.items()} for s,cases in trials.items()}}
    return dict(base,status="limited",summary=summary,details={"trials":trials})
