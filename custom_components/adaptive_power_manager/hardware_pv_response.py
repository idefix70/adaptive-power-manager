"""Offline empirical WP-report response, held-out command replay and strategy review.

No service/actuator access. Separate inferred electrical-report response from
SLP/ILP confirmation. Observed report timing is not physical switching timing.
"""
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from statistics import median
import json
import math
import sqlite3

from .const import PHASES
from .hardware_pv_model import PhaseModel, number, valid_energy
from .hardware_pv_dynamics import (PROFILES, TEST_PROFILES, KEYS, STRATEGIES,
    MAX_AGE, FEEDBACK_DEADLINE, _load, _test_only, _nominal, _aggregate)
from .response_policy import shortened_age_limit

EVENT="hardware_pv_response_validation"


@dataclass(frozen=True)
class Report:
    seen: float
    stamp: float
    wp: float
    voltage: float
    level: float
    returned: float

    @property
    def normalized(self):
        return self.wp*(230./self.voltage)**2


@dataclass(frozen=True)
class Command:
    issue: float
    ack: float
    level: float
    confirmation: float | None


@dataclass(frozen=True)
class Trace:
    run_id: str
    phase: int
    reports: tuple
    commands: tuple


@dataclass(frozen=True)
class ArchivedRun:
    run_id: str
    version: str
    profile: str
    traces: tuple


def _trace(batch):
    """Validate archived all-phase shutdown and advancing real WP reports.

    Legacy v0.3.18 has no exact synthetic phase-origin timestamp. This
    validation uses the recorded command/report clock, not a reconstructed
    fictional surplus profile for those runs.
    """
    raw=batch["raw"];p=batch["phase"]
    if not 2<=len(raw)<=2400 or len(batch["commands"])>2400:
        raise ValueError("invalid batch size")
    origin=number(raw[0]["wall"])
    mono_origin=number(raw[0]["mono"])
    reports=[];prev_wall=-math.inf;prev_stamp=-math.inf
    for row in raw:
        wall=number(row["wall"])-origin
        mono=number(row["mono"])-mono_origin
        if wall<prev_wall or wall-prev_wall>2.5 and prev_wall!=-math.inf or abs(wall-mono)>.1:
            raise ValueError("sample clock gap")
        prev_wall=wall
        r=row["readings"]
        for q in PHASES:
            for k in KEYS:
                v=r[f"{k}{q}"]
                val=number(v["value"]);stamp=number(v["reported"])-origin
                if v["status"]!="fresh" or not 0<=wall-stamp<=MAX_AGE:
                    raise ValueError("incomplete electrical vector")
                if q!=p and k in ("slp","ilp","wp","ap") and abs(val)>{
                        "slp":.01,"ilp":.01,"wp":2.,"ap":.02}[k]:
                    raise ValueError("concurrent phase evidence")
        if (row["actual_grid_reason"] is not None or not row["actual_grid_reports"]
                or row["actual_grid_net_w"] is None):
            raise ValueError("incomplete grid evidence")
        wp=r[f"wp{p}"];vp=r[f"vp{p}"]["value"]
        stamp=number(wp["reported"])-origin
        if stamp<prev_stamp or not 0<vp<=300 or wp["value"] < -2:
            raise ValueError("invalid WP report")
        if stamp==prev_stamp:
            continue
        if prev_stamp!=-math.inf and stamp-prev_stamp>2.5:
            raise ValueError("WP report gap")
        reports.append(Report(wall,stamp,max(0.,number(wp["value"])),number(vp),
                              number(r[f"slp{p}"]["value"]),number(r[f"ilp{p}"]["value"])))
        prev_stamp=stamp
    if (len(reports)<10 or reports[0].wp>2 or abs(reports[0].level)>.01 or
            abs(reports[0].returned)>.01):
        raise ValueError("no verified initial zero")
    final_acks={};commands=[];previous_ack=-math.inf
    matched=set()
    for c in batch["commands"]:
        issue=number(c["wall"])-origin;ack=number(c["ack_wall"])-origin
        level=number(c["percentage"]);q=c["phase"]
        if (q not in PHASES or not 0<=level<=100 or "error" in c or
                not issue<=ack<=prev_wall or issue<-.1 or ack<previous_ack or
                (level>0 and q!=p)):
            raise ValueError("invalid archived command")
        previous_ack=ack
        if level==0:
            final_acks[q]=ack
        if q!=p:
            continue
        confirmation=None
        if level>0:
            matching=[(i,t) for i,t in enumerate(batch["transitions"])
                       if t["phase"]==p and t["new_pct"]==level
                       and abs(number(t["ack_wall"])-origin-ack)<.1]
            if len(matching)>1:
                raise ValueError("ambiguous confirmation")
            if matching:
                i,t=matching[0];matched.add(i)
                confirmation=number(t["feedback_confirmed_wall"])-origin-ack
                if not 0<confirmation<=FEEDBACK_DEADLINE:
                    raise ValueError("invalid confirmation lag")
        commands.append(Command(issue,ack,level,confirmation))
    if len(matched)!=len(batch["transitions"]) or not commands or set(final_acks)!=set(PHASES):
        raise ValueError("unmatched confirmation or missing zero")
    # Require two complete, advancing all-phase vectors following the last
    # zero commands. Do not equate reported SLP with electrical off.
    good=0;previous=None
    for row in raw:
        if row["wall"]-origin<=max(final_acks.values()):
            continue
        r=row["readings"]
        if not all(abs(r[f"{k}{q}"]["value"])<=tol and
                   r[f"{k}{q}"]["reported"]-origin>final_acks[q]
                   for q in PHASES for k,tol in (("slp",.01),("ilp",.01),("wp",2),("ap",.02))):
            good=0;previous=None
            continue
        stamps=tuple(r[f"{k}{q}"]["reported"] for q in PHASES for k in KEYS)
        if previous is None or all(a>b for a,b in zip(stamps,previous)):
            good+=1;previous=stamps
    if good<2:
        raise ValueError("final off not verified")
    return Trace(batch["run_id"],p,tuple(reports),tuple(commands))


def load_runs(path,pair):
    """Read only, select compatible completed test runs, not calibration data."""
    signature=pair[0][1]
    _,profile,limit,margin,caps,reserve=signature
    selected={r[0] for r in pair}
    out=[]
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as con:
        con.execute("BEGIN")
        for rid,s in con.execute("SELECT id,details_json FROM observer_runs WHERE event_type="
                                 "'hardware_pv_test_result' ORDER BY id DESC LIMIT 20"):
            try:
                d=json.loads(s);run=d["run_id"]
                if (not _test_only(d) or d["status"]!="completed" or not valid_energy(d) or
                        d["completed_phases"]!=list(PHASES) or d["shutdown"]["status"]!="confirmed"):
                    continue
                match=con.execute("SELECT id,details_json FROM observer_runs WHERE event_type="
                    "'hardware_pv_test_started' AND id<? AND json_extract(details_json,'$.run_id')=? "
                    "ORDER BY id DESC LIMIT 1",(rid,run)).fetchone()
                if not match:
                    continue
                sid,start=match[0],json.loads(match[1]);version=start["version"];plan=start["plan"]
                name=plan.get("profile_name","reference_steps")
                if (version not in ("0.3.18","0.3.19","0.3.20") or not _test_only(start)
                        or (version=="0.3.20" and run not in selected) or start["profile"]!=profile
                        or start["temperature_limit_c"]!=limit or start["temperature_margin_c"]!=margin
                        or d["plan"]!=plan or name not in PROFILES or
                        plan["synthetic_steps"]!=[list(s) for s in TEST_PROFILES[name]]
                        or tuple(plan["virtual_caps_w"])!=caps or plan["reserve_w"]!=reserve
                        or plan["concurrent_phases"]!=1):
                    continue
                if version!="0.3.18" and (start["model"]!=d["model"] or
                        start["model"].get("test_only") is not True or start["variant"]!=d["variant"]):
                    continue
                batches=[json.loads(r[0]) for r in con.execute("SELECT details_json FROM observer_runs "
                    "WHERE event_type='hardware_pv_test_phase' AND id>? AND id<? "
                    "AND json_extract(details_json,'$.run_id')=? ORDER BY id",(sid,rid,run))]
                if [b["phase"] for b in batches]!=list(PHASES) or not all(
                    valid_energy(b) and _test_only(b) and b["completed_phases"]==list(range(1,b["phase"]+1))
                    and b.get("profile_name",name)==name for b in batches):
                    continue
                traces=tuple(_trace(b) for b in batches)
                out.append(ArchivedRun(run,version,name,traces))
            except (ValueError,TypeError,KeyError,IndexError,StopIteration,OverflowError):
                continue
    return tuple(reversed(out)) if selected<=set(r.run_id for r in out) else ()


@dataclass(frozen=True)
class Observation:
    level: float
    stable_w: float
    direction: str | None
    # Interval-censored response to 10% and 90% of measured WP change,
    # expressed on the WP report clock relative to command acknowledgement.
    # A report proves the observed reading, not the physical switching time.
    t10: tuple | None
    t90: tuple | None


def observations(trace):
    out=[]
    for i,c in enumerate(trace.commands):
        stop=trace.commands[i+1].issue if i+1<len(trace.commands) else trace.reports[-1].seen+.01
        before=[r for r in trace.reports if r.seen<=c.issue]
        post=[r for r in trace.reports if c.ack<r.stamp and c.ack<=r.seen<stop]
        stable=[r for r in post if abs(r.level-c.level)<=.01 and abs(r.returned-c.level)<=.02][-5:]
        if len(stable)<3 or stable[-1].stamp-stable[0].stamp<1.8:
            continue
        vals=[r.normalized for r in stable];target=median(vals)
        if max(vals)-min(vals)>max(12.,.03*target) or (c.level==0 and target>2) or (c.level>0 and target<=5):
            continue
        if c.level==0:
            target=0.
        direction=None;t10=t90=None
        if before:
            prior=before[-1].normalized
            delta=target-prior
            if abs(delta)>=max(20.,.04*max(target,prior)):
                # For timing, use first measured threshold passage and the
                # preceding WP report. Analysis is retrospective, never used
                # to make a past control decision.
                def crossing(frac):
                    last=max(0.,before[-1].stamp-c.ack)
                    for r in post:
                        t=r.stamp-c.ack
                        if (r.normalized-prior)/delta>=frac:
                            return (min(last,t),t)
                        last=t
                    return None
                t10,t90=crossing(.1),crossing(.9)
                if t10 and t90:
                    direction="zero" if c.level==0 else "up" if delta>0 else "down"
        out.append(Observation(c.level,target,direction,t10,t90))
    return tuple(out)


def _isotonic(points):
    """Equal-weight PAVA on per-level medians. Train only within observed support."""
    blocks=[]
    for x,y in points:
        blocks.append(([x],y,1))
        while len(blocks)>1 and blocks[-2][1]>blocks[-1][1]:
            xs,a,n=blocks.pop();ys,b,m=blocks.pop()
            blocks.append((ys+xs,(a*n+b*m)/(n+m),n+m))
    return tuple((x,y) for levels,y,_ in blocks for x in levels)


@dataclass(frozen=True)
class Shape:
    onset: float
    settled: float


@dataclass(frozen=True)
class Fit:
    curve: PhaseModel
    initial_model: dict
    shapes: dict
    confirmation: tuple
    power_factors: tuple
    counts: dict
    run_ids: tuple

    def shape(self,direction,scenario,reference=False):
        if reference:
            delay=self.initial_model[direction]
            return Shape(delay,delay)
        return self.shapes[direction][scenario]


def fit(traces):
    """No held-out data or frozen historical control-model curves used here."""
    all_observations=[o for trace in traces for o in observations(trace)]
    by_level=defaultdict(list)
    for o in all_observations:
        if o.level>0:by_level[o.level].append(o.stable_w)
    if len(by_level)<3:
        raise ValueError("insufficient stable positive knots")
    points=_isotonic(sorted((x,median(y)) for x,y in by_level.items()))
    curve=PhaseModel.validated(((0.,0.),*points))
    by_dir={d:[o for o in all_observations if o.direction==d] for d in ("up","down","zero")}
    if min(len(by_dir["up"]),len(by_dir["zero"]))<3:
        raise ValueError("insufficient rise/zero timing")
    lags=[c.confirmation for t in traces for c in t.commands if c.confirmation is not None]
    if len(lags)<3:
        raise ValueError("insufficient command confirmations")
    shapes={}
    for direction,obs in by_dir.items():
        # Nonzero reductions are often unidentifiable (few such requests).
        # Use zero-transition evidence as an explicitly unvalidated proxy.
        data=obs if len(obs)>=3 else by_dir["zero"]
        lo=Shape(min(o.t10[0] for o in data),min(o.t90[0] for o in data))
        typical=Shape(median(sum(o.t10)/2 for o in data),median(sum(o.t90)/2 for o in data))
        hi=Shape(max(o.t10[1] for o in data),max(o.t90[1] for o in data))
        shapes[direction]={"early":lo,"typical":typical,"late":hi}
    # Old simplified model tied WP to full confirmation for positive
    # commands; for zero, used the first zero report rather than SLP.
    wait=median(lags)
    initial={"up":wait,"down":wait,"zero":median(o.t90[1] for o in by_dir["zero"])}
    ratios=[o.stable_w/_nominal(curve,o.level,230.)
            for o in all_observations if o.level>0]
    if not ratios or not all(.5<=r<=1.5 for r in ratios):
        raise ValueError("inconsistent training power")
    return Fit(curve,initial,shapes,(min(lags),wait,max(lags)),
               (min(1.,min(ratios)),1.,max(1.,max(ratios))),
               {d:len(v) for d,v in by_dir.items()},tuple(sorted({t.run_id for t in traces})))


class Plant:
    """Continuous *hypothesis* evaluated on a recorded WP-report clock.

    Unknown targets outside training support remain unknown until a subsequent
    supported change has reached its inferred endpoint. No extrapolation.
    """
    def __init__(self,fitted,scenario="typical",reference=False,power_factor=1.):
        self.fit=fitted;self.scenario=scenario;self.reference=reference;self.power_factor=power_factor
        self.level=0.;self.source=0.;self.target=0.;self.ack=-math.inf;self.shape=Shape(0.,0.)

    def at(self,t):
        elapsed=t-self.ack
        if elapsed>=self.shape.settled:
            return self.target
        if self.source is None or self.target is None:
            return None
        if elapsed<=self.shape.onset:
            return self.source
        progress=(elapsed-self.shape.onset)/(self.shape.settled-self.shape.onset)
        return self.source+(self.target-self.source)*progress

    def command(self,t,level):
        old=self.at(t)
        direction="zero" if level==0 else "up" if level>=self.level else "down"
        try:
            target=_nominal(self.fit.curve,level,230.)*self.power_factor
        except ValueError:
            target=None
        self.source=old;self.target=target;self.ack=t;self.level=level
        self.shape=self.fit.shape(direction,self.scenario,self.reference)


def _predict(trace,model,reference):
    plant=Plant(model,reference=reference)
    i=0;predictions=[]
    for r in trace.reports:
        while i<len(trace.commands) and trace.commands[i].ack<=r.stamp:
            c=trace.commands[i];plant.command(c.ack,c.level);i+=1
        val=plant.at(r.stamp)
        predictions.append(None if val is None else val*(r.voltage/230.)**2)
    return predictions


def validate_trace(trace,model):
    """Compare two models on identical held-out advancing report intervals."""
    baseline=_predict(trace,model,True);updated=_predict(trace,model,False)
    covered=total=transient=0.
    sums={name:dict(abs=0.,square=0.,bias=0.,energy=0.,transient_abs=0.) for name in ("reference","empirical")}
    measured=0.;all_measured=0.
    for i,(r,nxt) in enumerate(zip(trace.reports,trace.reports[1:])):
        dt=nxt.stamp-r.stamp
        if not 0<dt<=2.5:
            continue
        total+=dt;all_measured+=r.wp*dt/3600.
        if any(series[i] is None or series[i+1] is None for series in (baseline,updated)):
            continue
        covered+=dt;measured+=r.wp*dt/3600.
        is_transient=any(0<=r.stamp-c.ack<=5 for c in trace.commands)
        if is_transient:transient+=dt
        for name,series in (("reference",baseline),("empirical",updated)):
            pred=series[i];err=pred-r.wp;s=sums[name]
            s["abs"]+=abs(err)*dt;s["square"]+=err*err*dt;s["bias"]+=err*dt;s["energy"]+=pred*dt/3600.
            if is_transient:s["transient_abs"]+=abs(err)*dt
    if covered<=0:
        raise ValueError("no common held-out support")
    return {"phase":trace.phase,"covered_s":covered,"total_s":total,"coverage_pct":100*covered/total,
            "transient_s":transient,"measured_wh_on_coverage":measured,"measured_wh_full":all_measured,
            **{name:{"mae_w":s["abs"]/covered,"rmse_w":math.sqrt(s["square"]/covered),
                      "bias_w":s["bias"]/covered,"heater_wh":s["energy"],
                      "energy_error_wh":s["energy"]-measured,
                      "transient_mae_w":s["transient_abs"]/transient if transient else None}
               for name,s in sums.items()}}


def aggregate_validation(rows):
    covered=sum(r["covered_s"] for r in rows);total=sum(r["total_s"] for r in rows)
    trans=sum(r["transient_s"] for r in rows)
    return {"coverage_pct":round(100*covered/total,3),"covered_s":round(covered,3),
            "total_s":round(total,3),"measured_wh_on_coverage":round(sum(r["measured_wh_on_coverage"] for r in rows),5),
            **{name:{"mae_w":round(sum(r[name]["mae_w"]*r["covered_s"] for r in rows)/covered,3),
                     "rmse_w":round(math.sqrt(sum(r[name]["rmse_w"]**2*r["covered_s"] for r in rows)/covered),3),
                     "bias_w":round(sum(r[name]["bias_w"]*r["covered_s"] for r in rows)/covered,3),
                     "energy_error_wh":round(sum(r[name]["energy_error_wh"] for r in rows),5),
                     "transient_mae_w":round(sum((r[name]["transient_mae_w"] or 0.)*r["transient_s"] for r in rows)/trans,3)
                         if trans else None}
               for name in ("reference","empirical")}}


def _fit_summary(model):
    return {"training_run_ids":model.run_ids,"stable_knots_230v":model.curve.knots,
            "observations":model.counts,"positive_down_timing_proxy":model.counts["down"]<3,
            "positive_confirmation_s":{"min":model.confirmation[0],"median":model.confirmation[1],"max":model.confirmation[2]},
            "training_power_factors":{"low":model.power_factors[0],"typical":model.power_factors[1],"high":model.power_factors[2]},
            "wp_response_intervals_s":{d:{s:{"onset":v.onset,"settled":v.settled}
                                           for s,v in shapes.items()} for d,shapes in model.shapes.items()}}


def simulate_response(case,strategy,fitted,scenario="typical",*,power="typical",report_loss=False,trace=False,
                      reduction_mode=None,keep_min_wait=False):
    """Counterfactual on held-out profile clock; distinct virtual WP and confirmation.

    The real guard/test remains unchanged. Model commands never cross the
    intersection of the historical controller support and train-only support.
    """
    if reduction_mode not in (None,"zero_first","direct_supported","reserve_first_zero"):
        raise ValueError("unknown offline reduction mode")
    plan,p,guard=case.plan,case.phase,case.model
    plant=Plant(fitted,scenario,power_factor=fitted.power_factors[{"low":0,"typical":1,"high":2}[power]])
    # A common support for all strategies (including the old ramp policy).
    lower=max(guard.first_positive_level,fitted.curve.first_positive_level)
    upper=min(guard.max_level,fitted.curve.max_level)
    lower=math.ceil(lower*2)/2.;upper=math.floor(upper*2)/2.
    if upper<lower:
        raise ValueError("no common positive support")
    confirmation_delay=fitted.confirmation[{"early":0,"typical":1,"late":2}[scenario]]
    pending=None;level=0.;ack=-math.inf;not_before=0.;wp=0.;truth=0.;voltage=case.ticks[0].voltage
    last_direction="up"
    last_vector=None;last_fresh=0.;grid_last=None;gaps=[];zero_previous=None;zero_good=0
    confirmed_lags=[];fault=None;last=0.;rest=0;was_on=False
    observed_raw=previous_raw=0.;falling=False
    commands=[];confirmations=[]
    # Future physical samples are never inputs to current decisions. A
    # separate modeled plant value for scoring remains available even if
    # the virtual observation stream drops out (zero delivery assumed).
    metrics={k:0. for k in ("usable_wh","useful_heat_wh","heater_wh","fictional_import_wh",
        "fictional_import_s","fictional_import_peak_w","reserve_breach_wh")}
    boundaries=[];total=0.
    for duration,_ in TEST_PROFILES[plan.profile_name]:
        total+=duration;boundaries.append(total)

    def integrate(end):
        nonlocal last
        for stop in [b for b in boundaries if last<b<end]+[end]:
            dt=stop-last
            if dt<=0:continue
            raw=plan.usable(p,last+dt/2);gross=plan.gross(p,last+dt/2);imp=max(0.,truth-gross)
            for k,v in (("usable_wh",raw),("useful_heat_wh",min(raw,truth)),("heater_wh",truth),
                        ("fictional_import_wh",imp),("reserve_breach_wh",max(0.,truth-raw))):
                metrics[k]+=v*dt/3600.
            metrics["fictional_import_s"]+=dt if imp>0 else 0.
            metrics["fictional_import_peak_w"]=max(metrics["fictional_import_peak_w"],imp)
            last=stop

    def desired(budget):
        wanted=min(guard.level(budget,voltage),upper)
        return wanted if wanted>=lower else 0.

    def issue(t,wanted,reason):
        nonlocal level,pending,ack,not_before,zero_previous,zero_good,rest,was_on,last_direction
        assert wanted==0 or (pending is None and not fault and lower<=wanted<=upper)
        if level==0 and wanted>0:
            rest+=int(was_on);was_on=True
        commands.append({"t":t,"level":wanted,"reason":reason,"usable_w":plan.usable(p,t),"wp":wp})
        last_direction="zero" if wanted==0 else "up" if wanted>=level else "down"
        level=wanted;ack=t;not_before=t;pending=wanted
        plant.command(t,wanted);zero_previous=None;zero_good=0

    # Store virtual WP reports chronologically. The sampled report timestamp
    # can precede the previous virtual command: preserve its old model value,
    # rather than asking the mutable plant to evaluate its past after a new command.
    history=[]
    history.append((0.,plant.source,plant.target,plant.ack,plant.shape))
    truth_stamp=seen_wp_stamp=-math.inf
    def past_power(stamp):
        _,source,target,t,shape=next(x for x in reversed(history) if x[0]<=max(0.,stamp))
        elapsed=stamp-t
        if elapsed>=shape.settled:return target
        if source is None or target is None:raise AssertionError("unsupported plant target")
        if elapsed<=shape.onset:return source
        return source+(target-source)*(elapsed-shape.onset)/(shape.settled-shape.onset)

    for tick in case.ticks:
        t=tick.t;integrate(t);missing=report_loss and 52<=t<66
        stamps=tick.stamps;grid_stamp=min(stamps[len(KEYS):]);voltage=tick.voltage if not missing else voltage
        # Both controller observations and scoring use the delayed WP report
        # hypothesis; during loss, score virtual plant separately, no read
        # from a missing report is exposed to the controller.
        if stamps[2]>truth_stamp+.0001:
            truth=past_power(stamps[2])*(voltage/230.)**2
            truth_stamp=stamps[2]
        if not missing:
            if stamps[2]>seen_wp_stamp+.0001:
                wp=truth
                seen_wp_stamp=stamps[2]
            if grid_last is None or grid_stamp>grid_last+.0001:
                if grid_last is not None:gaps.append(grid_stamp-grid_last);gaps=gaps[-30:]
                grid_last=grid_stamp
        age_limit=shortened_age_limit("capture_fast",median(gaps) if len(gaps)>=5 else None,MAX_AGE)
        valid=not missing and 0<=t-min(stamps)+1e-6<age_limit
        fresh=valid and min(stamps)>not_before+1e-5 and (last_vector is None or
            all(a>b+.0001 for a,b in zip(stamps,last_vector)))
        if fresh:last_vector=stamps;last_fresh=min(stamps)
        just_zero=False
        if pending==0:
            # SLP/ILP confirmation AND measured WP modeled zero remain
            # distinct requirements. Require two complete post-ack vectors,
            # then a new vector after the zero confirmation before rising.
            if (not valid or min(tick.all_phase_stamps)<=ack+1e-5 or wp>2
                    or t<ack+confirmation_delay):
                zero_previous=None;zero_good=0
            elif zero_previous is None or all(a>b+.0001 for a,b in zip(tick.all_phase_stamps,zero_previous)):
                zero_previous=tick.all_phase_stamps;zero_good+=1
            if zero_good>=2:
                confirmations.append({"t":t,"level":0.});pending=None;just_zero=True
                not_before=t;last_vector=None;last_fresh=t
        elif pending is not None and fresh and t>=ack+confirmation_delay:
            confirmations.append({"t":t,"level":pending});confirmed_lags.append(t-ack);pending=None
        raw=plan.usable(p,t);gross=plan.gross(p,t);current=guard.upper(level,voltage)
        if reduction_mode is not None:
            # Only fictional surplus at the last paired grid-report time is
            # visible to the offline controller; the true current profile
            # remains exclusively in the scoring integral.
            if valid:
                observed_raw=plan.usable(p,max(0.,grid_stamp))
                if observed_raw!=previous_raw:
                    falling=observed_raw<previous_raw
                    previous_raw=observed_raw
            raw=observed_raw
            gross=raw+plan.reserve if raw>0 else 0.
        if not fault and ((pending is not None and t-ack>=FEEDBACK_DEADLINE)
                or level>0 and t-max(last_fresh,ack)>=age_limit
                or missing and (grid_last is None or t-grid_last>=age_limit)
                or not valid and not missing):
            fault="modeled_feedback_stale"
        wanted=level;reason=None
        if fault or (level>0 and (raw<=0 or wp>gross or pending is not None and current>raw+1e-6)):
            if level>0:
                wanted=0.;reason="fault" if fault else "zero_or_import"
                if (reduction_mode=="direct_supported" and not fault and raw>0
                        and pending is None and valid and fresh and wp>gross):
                    # An earlier supported nonzero reduction instead of a
                    # zero/restart cycle, only as a model hypothesis. Never
                    # overlap positive commands or avoid zero on fault/zero.
                    budget=max(0.,raw-max(0.,wp-current))
                    lower_target=desired(budget)
                    if 0<lower_target<level:
                        wanted=lower_target;reason="direct_supported_reduction"
        elif (reduction_mode=="reserve_first_zero" and level>0 and falling
                and wp>raw):
            wanted=0.;reason="falling_reserve_breach"
        elif pending is None and not just_zero:
            budget_raw=min(raw,plan.usable(p,max(0.,min(stamps)))) if fresh else raw
            bias=max(0.,wp-current) if level else 0.;budget=max(0.,budget_raw-bias)
            wait=guard.reaction_s
            if strategy.adaptive_wait and confirmed_lags:
                wait=(max(wait,median(confirmed_lags[-4:])) if keep_min_wait
                      else max(1.,min(wait,median(confirmed_lags[-4:]))))
            # The positive-confirmation channel is independent, AND a new
            # rise waits for the modeled WP report to have reached the last
            # command's endpoint. No inferred response time authorizes an
            # overlapping request; actual report-age checks remain.
            # Same causal rule for all response/power scenarios. Do not
            # read the virtual plant's actual hidden scenario/response time.
            expected=_nominal(fitted.curve,level,voltage)
            wp_settled=(level==0 or (
                stamps[2]>=ack+fitted.shapes[last_direction]["typical"].settled
                and abs(wp-expected)<=max(25.,.12*expected)))
            if wp>budget_raw or not fresh or t-ack<wait or not wp_settled:
                wanted=min(level,desired(budget))
            else:
                wanted=desired(min(budget,current+strategy.rise_w,
                                    current+strategy.headroom*max(0.,budget_raw-wp)))
            if wanted!=level:reason="rise" if wanted>level else "reduce"
        if reason is not None:
            issue(t,wanted,reason)
            history.append((t,plant.source,plant.target,plant.ack,plant.shape))
    integrate(plan.duration)
    metrics["capture_pct"]=100*metrics["useful_heat_wh"]/metrics["usable_wh"]
    metrics.update(positive_commands=sum(c["level"]>0 for c in commands),restarts=rest,
                   confirmed_zero=level==0 and pending is None and plant.at(plan.duration)==0,
                   fault=fault,supported_levels=(lower,upper))
    if trace:metrics.update(command_trace=commands,confirmation_trace=confirmations)
    return metrics


def compare_response(path):
    base={"schema":1,"algorithm_version":"0.3.22","mode":EVENT,"diagnostic_only":True,
          "eligible_for_live_control":False,"eligible_for_live_curve":False,"no_hardware_commands":True}
    pair=_load(path)
    if not pair:
        return dict(base,status="no_data",summary={"reason":"matching_v0320_profiles_required"})
    runs=load_runs(path,pair)
    # At least three distinct complete compatible runs; one entire run held out.
    if len(runs)<3 or len({r.run_id for r in runs})!=len(runs):
        return dict(base,status="no_data",summary={"reason":"at_least_three_complete_matching_archives_required"})
    folds={};fitted={};all_rows=[]
    for held in runs:
        try:
            models={p:fit([r.traces[p-1] for r in runs if r.run_id!=held.run_id]) for p in PHASES}
            rows=[validate_trace(held.traces[p-1],models[p]) for p in PHASES]
        except ValueError:
            return dict(base,status="limited",summary={"reason":"insufficient_independent_response_support",
                                                        "held_out_run_id":held.run_id})
        fitted[held.run_id]=models;all_rows.extend(rows)
        folds[held.run_id]={"version":held.version,"profile":held.profile,"validation":aggregate_validation(rows),
                            "phases":rows,"fit":{str(p):_fit_summary(models[p]) for p in PHASES}}
    validation=aggregate_validation(all_rows)
    trials={}
    scenarios=[("typical" if t==w=="typical" else f"{t}_{w}",t,w)
               for t in ("typical","early","late") for w in ("typical","low","high")]
    scenarios.append(("report_loss","late","high"))
    for strategy in STRATEGIES:
        trials[strategy.name]={}
        for scenario,timing,power in scenarios:
            result={}
            for profile,r in zip(PROFILES,pair):
                try:
                    rows=[dict(simulate_response(c,strategy,fitted[r[0]][c.phase],
                        timing,power=power,report_loss=scenario=="report_loss"),
                        phase=c.phase) for c in r[2]]
                except ValueError:
                    return dict(base,status="limited",summary={"reason":"insufficient_shared_candidate_support"})
                result[profile]=dict(_aggregate(rows),phases=rows)
            trials[strategy.name][scenario]=result
    ref=trials["reference_500"];comparisons={}
    for name in trials:
        if name=="reference_500":continue
        diffs=[]
        for scenario,_,_ in scenarios:
            if scenario=="report_loss":continue
            for profile in PROFILES:
                a,b=trials[name][scenario][profile],ref[scenario][profile]
                diffs.append((a["capture_pct"]-b["capture_pct"],a["fictional_import_wh"]-b["fictional_import_wh"]))
        comparisons[name]={"min_gain_pp":round(min(x[0] for x in diffs),3),
                           "max_additional_fictional_import_wh":round(max(x[1] for x in diffs),5),
                           "modeled_off_and_gap_checks":all(r["all_zero_confirmed"] and
                              r["faults"]==(3 if sc=="report_loss" else 0)
                              for sc,v in trials[name].items() for r in v.values())}
    measured_fit={profile:{
        "capture_error_pp":round(ref["typical"][profile]["capture_pct"]-r[3]["capture_pct"],3),
        "fictional_import_error_wh":round(ref["typical"][profile]["fictional_import_wh"]-r[3]["fictional_import_wh"],5)}
        for profile,r in zip(PROFILES,pair)}
    summary={"run_count":len(runs),"held_out_runs":{i:dict(v["validation"],profile=v["profile"],version=v["version"])
             for i,v in folds.items()},"aggregate_held_out":validation,
             "measured_profiles":{profile:{k:r[3][k] for k in ("capture_pct","fictional_import_wh","heater_wh","usable_wh")}
                                  for profile,r in zip(PROFILES,pair)},
             "typical_modeled":{s:{p:{k:v for k,v in r.items() if k!="phases"}
                                  for p,r in t["typical"].items()} for s,t in trials.items()},
             "modeled_reference_fit":measured_fit,
             "paired_sensitivity":comparisons,"regular_scenarios":len(scenarios)-1,
             "nonzero_reduction_limited":any(m.counts["down"]<3 for fm in fitted.values() for m in fm.values()),
             "no_automatic_strategy_selection":True,"wp_report_timing_not_physical_switching":True,
             "report_loss_assumes_zero_command_delivery":True}
    return dict(base,status="limited",summary=summary,details={"folds":folds,"trials":trials})
