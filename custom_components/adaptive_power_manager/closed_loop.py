"""Offline-only closed-loop PV comparison; no HA, hardware or real writes.

The hidden reference is net export WITHOUT the fictional heaters. Each plant's
actual fictional power changes the sampled net meter value. A controller sees
only delivered, timestamp-matched grid and heater observations, never truth.
All acquisition, heater curves and delays are assumptions, not hardware tests.
"""
from collections import defaultdict, deque
from dataclasses import dataclass
import heapq
import math

from .cascade import Cascade, ZERO, MAX_GRID_AGE_S, power_components, usable_surplus
from .grid_cadence import MIN_INTERVALS, percentile
from .strategy_cadence import AdaptiveRiseGate
from .strategy_optimization import Trend, Parameters, limit_targets
from .virtual_feedback import PHASES, VirtualPlant, clamp, nominal_power, nominal_level
from .response_policy import FeedbackPolicy, FEEDBACK_STRATEGIES, RESPONSE_MODELS, shortened_age_limit

EVENT = "virtual_closed_loop_comparison"
DT = .2
PARAMS = Parameters(1, 4., 4.)
STRATEGIES = {"net_only_comparison": (False, 0), "matched_feedback": (True, 0),
              "adaptive_2s": (True, 2), "adaptive_4s": (True, 4),
              "adaptive_guarded": (True, 2), "guarded_nominal_ceiling": (True, 2)}
INVARIANTS = ("nonzero_command_on_reported_import_ticks", "nonzero_command_on_stale_input_ticks",
              "target_budget_exceeded_ticks", "allocation_order_violations",
              "unqualified_level_increase_ticks")


@dataclass(frozen=True)
class Timing:
    name: str
    intervals: tuple
    skew_s: float = .02
    basis: str = "fictional_fixed_interval"


def timings(profile, split):
    """Use recent *paired* HA report intervals, not a long mixed-rate p95.
    Matching packets share fictional acquisition time; HA skew is represented
    as delivery skew only. Actual device sample times are unknown.
    """
    out = [Timing(f"{n}s", (float(n),), .02 if split else 0.) for n in (1, 2, 3, 6)]
    recent = profile.get("recent_paired_progress", {})
    skew = profile.get("recent_component_skew_s", {})
    med, hi = recent.get("median_s"), recent.get("p95_s")
    offset = skew.get("median_s") if split else 0.
    if (profile.get("eligible_for_cadence_matched_model") and
        recent.get("window_count", 0) >= MIN_INTERVALS and
        isinstance(med, (int,float)) and isinstance(hi, (int,float)) and
        .2 <= med <= hi <= MAX_GRID_AGE_S and hi <= med*1.4 and
        isinstance(offset, (int,float)) and 0 <= offset < med and
        (not split or skew.get("window_count",0)>=MIN_INTERVALS)):
        out.append(Timing("measured_recent", (med, med, hi, med, med), offset,
                          "recent_ha_report_statistics_fictional_values"))
    return out


@dataclass(frozen=True)
class Scenario:
    name: str
    values: tuple
    grid_delay: float = 0.
    heat_delay: float = .15
    missing: str = ""
    gap: tuple = (0.,0.)
    plant: str = "nominal"


def scenarios(config, reserve):
    cap = sum(config.caps)
    tail=max(55, config.zero_wait_s+30)
    def steps(*parts):
        return [v for v,n in parts for _ in range(n)]
    def ramp(a,b,n):
        return [a+(b-a)*i/max(1,n-1) for i in range(n)]
    def case(name, values, **kwargs):
        return Scenario(name, tuple(reserve+cap*v for v in values), **kwargs)
    return (
        case("rotating_plateaus", steps((-.12,25),(.35,70),(.75,55),(-.12,tail),
            (.55,80),(-.09,tail),(.82,85),(-.13,tail),(.30,65),(-.12,tail))),
        case("cloud_ramps", steps((-.1,20))+ramp(.15,.92,80)+ramp(.92,.10,35)
             +[.45+.32*math.sin(i/6) for i in range(90)]+steps((.8,45),(-.1,tail)),
             plant="voltage_and_drift"),
        case("abrupt_house_load", steps((-.12,20),(.85,90),(-.30,9),(.7,70),
             (.04,9),(.9,70),(-.20,tail))),
        case("delayed_feedback", steps((-.1,20),(.6,85),(.25,45),(.85,70),(-.15,tail)),
             grid_delay=1.5, heat_delay=2.2, plant="drift"),
        case("import_or_net_dropout", steps((-.1,20),(.8,170),(-.15,tail)),
             missing="grid", gap=(100,126)),
        case("heater_feedback_dropout", steps((-.1,20),(.75,170),(-.15,tail)),
             missing="heat", gap=(100,126)),
    )


def simulate(config, reserve, timing, scenario, strategy, trace=False, response="legacy"):
    model_response=RESPONSE_MODELS[response]
    policy=FeedbackPolicy(strategy) if strategy in FEEDBACK_STRATEGIES else None
    reconstruct, dwell = (True,0) if policy else STRATEGIES[strategy]
    guarded=strategy in ("adaptive_guarded","guarded_nominal_ceiling")
    nominal_ceiling=strategy=="guarded_nominal_ceiling"
    cascade = Cascade()
    gate = AdaptiveRiseGate(dwell, False) if dwell else None
    trend = Trend()
    plants = [VirtualPlant(p) for p in PHASES]
    levels, last_targets = [0.]*3, [0.]*3
    # Arrival queue items contain an acquisition timestamp and a component.
    # No sample can be consumed before its simulated delivery.
    queue, partial = [], {}
    next_sample, sample_no = 0., 0
    last_complete, latest_import = None, None
    last_used_stamp = None
    learned_stamp = None
    learned_intervals = deque(maxlen=40)
    totals = defaultdict(float)
    counters = defaultdict(int)
    traces, rotations = [], []
    previous_active = False
    totals["guard_withheld_budget_wh"]=0.
    last_valid = False
    peak = peak_reserve = steady_peak = 0.
    last_truth=None
    steady_since=0.
    totals["steady_extra_import_wh"]=0.
    totals["steady_reference_usable_wh"]=0.
    totals["steady_usable_capture_wh"]=0.
    totals["steady_positive_extra_import_wh"]=0.
    totals["steady_positive_reserve_consumption_wh"]=0.
    steady_positive_peak=0.
    # Evaluation only: sustained modeled incremental import above 10 W.
    # Accumulate energy after 20 continuous seconds, not isolated spikes
    # or the household's pre-existing net import.
    import_streak=longest_import_streak=0
    totals["persistent_extra_import_wh"]=0.
    persistent_import_ticks=0
    split=bool(config.import_entity)
    def enqueue(arrival, stamp, role, value):
        heapq.heappush(queue, (arrival, stamp, role, value))
    for k in range(round(len(scenario.values)/DT)):
        t=k*DT
        truth=scenario.values[min(int(t+1e-8),len(scenario.values)-1)]
        if last_truth is None or truth!=last_truth:
            steady_since=t
        last_truth=truth
        steady=t-steady_since>=20.
        hidden_heat=tuple(p.power for p in plants)
        # Exact fractional report schedule, sampled at the next integration
        # tick (<= DT quantization). All same-packet values share acquisition.
        while next_sample <= t+1e-8:
            stamp=t
            net=truth-sum(hidden_heat)
            drop=scenario.gap[0]<=t<scenario.gap[1]
            if split:
                enqueue(t+scenario.grid_delay, stamp, "export", max(0.,net))
                if not (drop and scenario.missing=="grid"):
                    enqueue(t+scenario.grid_delay+timing.skew_s, stamp, "import", max(0.,-net))
            elif not (drop and scenario.missing=="grid"):
                enqueue(t+scenario.grid_delay, stamp, "net", net)
            if not (drop and scenario.missing=="heat"):
                enqueue(t+scenario.heat_delay, stamp, "heat", (hidden_heat,tuple(levels)))
            next_sample+=timing.intervals[sample_no%len(timing.intervals)]
            sample_no+=1
        roles={"export","import","heat"} if split else {"net","heat"}
        while queue and queue[0][0] <= t+1e-8:
            _,stamp,role,value=heapq.heappop(queue)
            if role in ("import","net") and (latest_import is None or stamp>=latest_import[0]):
                latest_import=(stamp,value>0 if role=="import" else value<0)
            if last_complete is not None and stamp<=last_complete[0]:
                continue
            bundle=partial.setdefault(stamp,{})
            bundle[role]=value
            if roles<=bundle.keys():
                net=bundle["export"]-bundle["import"] if split else bundle["net"]
                heat,applied=bundle["heat"]
                last_complete=(stamp,net,heat,applied)
        partial={s:v for s,v in partial.items() if t-s<MAX_GRID_AGE_S and
                 (last_complete is None or s>last_complete[0])}
        # Only the guarded experiment tightens age based on earlier complete
        # report intervals. Never exceed the existing absolute model age.
        # Learn independent of rise qualification/short-age withholding so
        # a genuine 2->6s cadence change can be recognized after a pause.
        if last_complete is not None and (learned_stamp is None or last_complete[0]>learned_stamp):
            new_stamp=last_complete[0]
            if learned_stamp is not None:
                gap=new_stamp-learned_stamp
                if gap<=MAX_GRID_AGE_S:
                    learned_intervals.append(gap)
                else:
                    learned_intervals.clear()
            learned_stamp=new_stamp
        learned=percentile(learned_intervals,.5) if (guarded or policy) and len(learned_intervals)>=5 else None
        age_limit=min(MAX_GRID_AGE_S,max(2.,1.5*learned+1.)) if learned and guarded else MAX_GRID_AGE_S
        age_limit=shortened_age_limit(strategy,learned,age_limit)
        valid=last_complete is not None and t-last_complete[0]<age_limit
        reported_import=bool(latest_import and latest_import[1])
        targets=ZERO
        budget=0.
        gross=net=None
        observed=ZERO
        allow_up=False
        advancing_feedback=False
        if not valid:
            counters["unavailable_input_ticks"]+=1
            if last_valid:
                counters["interrupted_cycles"]+=int(cascade.active)
            cascade.interrupt()
            trend=Trend()
            if gate:
                gate.reset()
            if policy:
                policy.reset()
        else:
            stamp,net,observed,applied=last_complete
            advancing_feedback=last_used_stamp is None or stamp>last_used_stamp
            gross=net+sum(observed) if reconstruct else net
            raw=usable_surplus(gross,reserve)
            trend.observe(stamp,gross)
            budget=trend.budget(raw,PARAMS)
            if guarded:
                # The helper reserve remains unchanged; separate fictional
                # prediction/uncertainty withholding, not a new real setting.
                extra=max(.03*raw,trend.falling_w_s*max(0.,(learned or 1.)-1.))
                budget=max(0.,budget-extra)
                totals["guard_withheld_budget_wh"]+=min(raw,extra)*DT/3600
            old_engaged=cascade.engaged
            if stamp!=last_used_stamp:
                cascade.record_power(observed,applied)
            targets,rotated=cascade.step(raw,config.caps,stamp,
                all(p<=1 and a==0 for p,a in zip(observed,applied)),
                config.zero_wait_s,config.hysteresis_w)
            if rotated:
                rotations.append({"t_s":round(t,3),"next_phase":cascade.lead})
            allow_up=True
            if gate:
                budget,allow_up=gate.step(stamp,budget,MAX_GRID_AGE_S)
            if policy:
                budget,allow_up=policy.budget(t,stamp,net,observed,levels,applied,raw,
                    trend.falling_w_s,learned,config.caps,reserve)
            if reported_import or net<0:
                # Any delivered newer import report can stop the commands
                # before its companion arrives. It cannot authorize a rise.
                budget=0.
                allow_up=False
                reported_import=True
                if gate:
                    gate.qualification.reset()
                if policy:
                    policy.pending=None
            targets=limit_targets(targets,cascade.order,budget,old_engaged,config.hysteresis_w)
            cascade.engaged=sum(x>0 for x in targets)
            last_used_stamp=stamp
        last_valid=valid
        before=tuple(levels)
        over_budget=sum(observed)>sum(targets)+1.
        for i,p in enumerate(plants):
            target=targets[i]
            base=nominal_power(p.phase,100.)
            if target<=0:
                level=0.
            elif policy:
                level=nominal_level(p.phase,target/config.caps[i]*base)
                if not allow_up:
                    level=min(level,levels[i])
            else:
                ff=nominal_level(p.phase,target/config.caps[i]*base)
                if target==last_targets[i]:
                    last_ff=ff
                else:
                    last_ff=nominal_level(p.phase,last_targets[i]/config.caps[i]*base)
                desired=levels[i]+ff-last_ff+.004*DT*(target-observed[i])
                if target<last_targets[i]:
                    level=clamp(min(levels[i],ff,desired))
                else:
                    level=clamp(clamp(desired,levels[i]-4*DT,levels[i]+((2 if guarded else 4)*DT if allow_up else 0.)))
                if over_budget or not allow_up:
                    level=min(level,levels[i])
                if nominal_ceiling:
                    # Comparison: do not let lagged integral feedback push
                    # the virtual command above the fictional nominal curve.
                    level=min(level,ff)
            levels[i]=p.applied=level
            last_targets[i]=target
            drift,voltage=p.disturb(scenario.plant,t)
            expected=nominal_power(p.phase,level)/base*config.caps[i]*drift*(voltage/230)**2
            # Same time constant as legacy 1s fictional model (at DT=1).
            p.power=model_response.advance(p.power,expected,p.phase,DT)
            if level==0 and p.power<.01:
                p.power=0.
        if policy:
            policy.command(t,before,levels,observed,config.caps)
        heat=sum(p.power for p in plants)
        parts=power_components(truth,reserve,heat)
        for key,value in parts.items():
            totals[key.removesuffix("_w")+"_wh"]+=value*DT/3600
        totals["modeled_heat_wh"]+=heat*DT/3600
        totals["reference_net_import_wh"]+=max(0.,-truth)*DT/3600
        peak=max(peak,parts["modeled_extra_import_w"])
        peak_reserve=max(peak_reserve,parts["modeled_reserve_consumption_w"])
        # Evaluation only; never supplied to a policy. Stable-reference
        # seconds start 20s after an external reference change.
        if steady:
            totals["steady_extra_import_wh"]+=parts["modeled_extra_import_w"]*DT/3600
            totals["steady_reference_usable_wh"]+=parts["usable_surplus_w"]*DT/3600
            totals["steady_usable_capture_wh"]+=parts["modeled_usable_capture_w"]*DT/3600
            counters["steady_import_ticks"]+=parts["modeled_extra_import_w"]>1.
            steady_peak=max(steady_peak,parts["modeled_extra_import_w"])
            if truth>reserve:
                totals["steady_positive_extra_import_wh"]+=parts["modeled_extra_import_w"]*DT/3600
                totals["steady_positive_reserve_consumption_wh"]+=parts["modeled_reserve_consumption_w"]*DT/3600
                steady_positive_peak=max(steady_positive_peak,parts["modeled_extra_import_w"])
                counters["steady_positive_import_ticks"]+=parts["modeled_extra_import_w"]>1.
        counters["extra_import_ticks"]+=parts["modeled_extra_import_w"]>1.
        if parts["modeled_extra_import_w"]>10.:
            import_streak+=1
            longest_import_streak=max(longest_import_streak,import_streak)
            if import_streak*DT>20.:
                totals["persistent_extra_import_wh"]+=parts["modeled_extra_import_w"]*DT/3600
                persistent_import_ticks+=1
        else:
            import_streak=0
        active=sum(targets)>0
        counters["target_starts"]+=active and not previous_active
        previous_active=active
        counters["nonzero_command_on_reported_import_ticks"]+=reported_import and any(levels)
        counters["nonzero_command_on_stale_input_ticks"]+=not valid and any(levels)
        counters["target_budget_exceeded_ticks"]+=sum(targets)>budget+1e-7
        ordered=[targets[p-1] for p in cascade.order]
        counters["allocation_order_violations"]+=any(ordered[i]>0 and
            any(ordered[j]<config.caps[cascade.order[j]-1]-1e-7 for j in range(i)) for i in (1,2))
        counters["unqualified_level_increase_ticks"]+=not allow_up and any(a>b+1e-8 for a,b in zip(levels,before))
        counters["rise_without_new_feedback_ticks"]+=bool(policy) and not advancing_feedback and any(a>b+1e-8 for a,b in zip(levels,before))
        if trace and k%25==0:
            traces.append({"t_s":round(t,3),"reference_without_heaters_w":round(truth,3),
                "net_meter_w":round(truth-sum(hidden_heat),3),
                "sample_stamp_s":round(last_complete[0],3) if valid else None,
                "received_net_w":round(net,3) if net is not None else None,
                "received_heater_w":round(sum(observed),3) if valid else None,
                "estimated_budget_before_reserve_w":round(gross,3) if gross is not None else None,
                "budget_w":round(budget,3),"targets_w":[round(x,3) for x in targets],
                "levels_pct":[round(x,4) for x in levels],
                "plant_w":round(heat,3),"valid":valid,"reported_import":reported_import,
                "lead":cascade.lead})
    return {**{k:round(v,5) for k,v in totals.items()},**dict(counters),
            "peak_modeled_extra_import_w":round(peak,3),"peak_reserve_erosion_w":round(peak_reserve,3),
            "steady_peak_extra_import_w":round(steady_peak,3),"steady_import_seconds":round(counters["steady_import_ticks"]*DT,3),
            "steady_positive_peak_extra_import_w":round(steady_positive_peak,3),
            "steady_positive_import_seconds":round(counters["steady_positive_import_ticks"]*DT,3),
            "extra_import_seconds":round(counters["extra_import_ticks"]*DT,3),
            "longest_extra_import_above_10w_s":round(longest_import_streak*DT,3),
            "persistent_extra_import_seconds":round(persistent_import_ticks*DT,3),
            "unavailable_input_seconds":round(counters["unavailable_input_ticks"]*DT,3),
            "rotations":rotations,"initial_phase":1,"invariant_ok":not any(counters[k] for k in (*INVARIANTS,"rise_without_new_feedback_ticks")),
            "adaptive_confirmation":gate.diagnostics() if gate else None,
            "learned_complete_interval_median_s":percentile(learned_intervals,.5),
            "response_profile":response,"feedback_policy":policy.diagnostics() if policy else None,"trace":traces}


def compare_closed_loop(config,reserve,profile,progress=lambda done,total:None):
    ts=timings(profile,bool(config.import_entity))
    cases=scenarios(config,reserve)
    results={}
    compact={}
    count=0
    total=len(ts)*len(cases)*len(STRATEGIES)
    for timing in ts:
        results[timing.name]={}
        compact[timing.name]={}
        for strategy in STRATEGIES:
            rows={case.name:simulate(config,reserve,timing,case,strategy,
                 trace=timing.name in ("2s","measured_recent")) for case in cases}
            results[timing.name][strategy]=rows
            vals=list(rows.values())
            keys=("modeled_usable_capture_wh","usable_surplus_wh","modeled_extra_import_wh",
                  "modeled_reserve_consumption_wh","extra_import_seconds","target_starts","unavailable_input_seconds","guard_withheld_budget_wh")
            a={k:round(sum(r[k] for r in vals),4) for k in keys}
            a.update(usable_capture_pct=round(100*a["modeled_usable_capture_wh"]/a["usable_surplus_wh"],3)
                     if a["usable_surplus_wh"] else None,
                     peak_modeled_extra_import_w=max(r["peak_modeled_extra_import_w"] for r in vals),
                     invariant_ok=all(r["invariant_ok"] for r in vals))
            compact[timing.name][strategy]=a
            count+=len(cases)
            progress(count,total)
    passed=all(v["invariant_ok"] for timing in compact.values() for v in timing.values())
    matched=any(t.name=="measured_recent" for t in ts)
    return {"schema":1,"status":"failed" if not passed else "completed" if matched else "limited",
            "mode":EVENT,"diagnostic_only":True,"eligible_for_live_control":False,"eligible_for_live_curve":False,
            "summary":{"algorithm_version":"0.3.14","reserve_w":reserve,"virtual_caps_w":config.caps,
                       "scenario_count":len(cases),"trial_count":total,"measured_recent_timing":matched,
                       "invariant_ok":passed,"timing_comparison":compact},
            "timings":{t.name:{"interval_pattern_s":t.intervals,"delivery_skew_s":t.skew_s,
                             "basis":t.basis} for t in ts},
            "scenarios":{c.name:{"seconds":len(c.values),"grid_delay_s":c.grid_delay,
                                 "heater_delay_s":c.heat_delay,"missing":c.missing,"gap_s":c.gap,
                                 "plant":c.plant} for c in cases},
            "cadence_snapshot":profile,"results":results,
            "assumptions":["fictional pre-heater net reference, curves, load and communications",
                "grid sample includes simulated heater load; restored budget uses same-acquisition reported virtual heat only",
                "paired HA cadence estimates report timing, not physical measurement or transport latency",
                "common acquisition assumed; fractional schedule quantized at next 0.2 s model tick",
                "reported import and stale complete packets force virtual zero; plant may still consume during response",
                "guarded variant: 2 pp/s upward limit, additional withholding max(3% of usable budget, extra prediction from median), age tightened from earlier report intervals; all experimental only",
                "nominal-ceiling variant additionally caps commands at fictional nominal inverse; may underuse surplus with drift",
                "all strategies compared; no automatic selection or live control, actual zero import not proven"]}
