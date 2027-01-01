"""Read-only fall-response experiment on the two completed adaptive test clocks."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3

from .const import PHASES, VERSION
from .hardware_pv_dynamics import _load, _plan, _case, _test_only, _aggregate, STRATEGIES
from .hardware_pv_model import PhaseModel, valid_energy, summarize
from .hardware_pv_response import load_runs, fit, _fit_summary, simulate_response
from .hardware_pv_adaptive import normalized

EVENT="hardware_pv_reduction_comparison"
MODES=("zero_first","direct_supported","reserve_first_zero")
VARIANTS=("adaptive_750","adaptive_1000")
SCENARIOS=(("typical","typical","typical",False),
           ("early","early","typical",False),
           ("late_high","late","high",False),
           ("late_low","late","low",False),
           ("report_loss","late","high",True))


def _adaptive_archives(path,legacy,fits):
    """Match the frozen v0.3.23 evidence and recompute actual profile coverage."""
    old_model,profile,limit,margin,caps,reserve=legacy[1][1]
    expected_fit={}
    for p,f in zip(PHASES,fits):
        import math
        m=old_model["phases"][str(p)]
        guard=PhaseModel.validated(m["knots_230v"],m["reaction_wait_s"])
        support=(math.ceil(2*max(guard.first_positive_level,f.curve.first_positive_level))/2.,
                 math.floor(2*min(guard.max_level,f.curve.max_level))/2.)
        expected_fit[str(p)]=dict(_fit_summary(f),shared_support_pct=support)
    expected=normalized(dict(old_model,adaptive_response={"version":"0.3.22",
        "held_out_variable_run_id":legacy[1][0],"fit":expected_fit,"test_only":True,
        "existing_reaction_wait_is_minimum":True,"no_extrapolation":True,
        "wp_timing_not_physical_switching":True}))
    found={k:[] for k in VARIANTS}
    with closing(sqlite3.connect(Path(path).resolve().as_uri()+"?mode=ro",uri=True,timeout=5)) as con:
        con.execute("BEGIN")
        for rid,j in con.execute("SELECT id,details_json FROM observer_runs WHERE event_type="
                                 "'hardware_pv_test_result' ORDER BY id DESC LIMIT 20"):
            try:
                d=json.loads(j);run=d["run_id"];name=d["variant"].removeprefix("measured_variable_")
                if (name not in VARIANTS or not _test_only(d) or d["status"]!="completed"
                        or not valid_energy(d) or d["completed_phases"]!=list(PHASES)
                        or d["shutdown"]["status"]!="confirmed" or d["model"]!=expected
                        or not d["comparison"]["current"]["complete"]):
                    continue
                plan=_plan(d["plan"])
                rise,headroom=(750.,.9) if name=="adaptive_750" else (1000.,.95)
                if (plan.profile_name!="variable_steps" or plan.caps!=caps or plan.reserve!=reserve
                    or d["plan"]["strategy"]!={"name":name,"rise_limit_w":rise,
                        "observed_headroom_fraction":headroom,"existing_reaction_wait_is_minimum":True,
                        "wp_response_gate":True}):
                    continue
                match=con.execute("SELECT id,details_json FROM observer_runs WHERE event_type="
                    "'hardware_pv_test_started' AND id<? AND json_extract(details_json,'$.run_id')=? "
                    "ORDER BY id DESC LIMIT 1",(rid,run)).fetchone()
                if not match:
                    continue
                sid,start=match[0],json.loads(match[1])
                if (not _test_only(start) or start["version"] not in ("0.3.23","0.3.24","0.3.25","0.3.26","0.3.27","0.3.28","0.3.29","0.3.30","0.3.31","0.3.32","0.3.33","0.3.34","0.3.35")
                        or start["variant"]!=d["variant"] or start["plan"]!=d["plan"]
                        or start["model"]!=expected or start["profile"]!=profile
                        or start["temperature_limit_c"]!=limit or start["temperature_margin_c"]!=margin):
                    continue
                batches=[json.loads(r[0]) for r in con.execute("SELECT details_json FROM observer_runs WHERE "
                    "event_type='hardware_pv_test_phase' AND id>? AND id<? AND json_extract(details_json,'$.run_id')=? "
                    "ORDER BY id",(sid,rid,run))]
                if [b["phase"] for b in batches]!=list(PHASES) or not all(
                        _test_only(b) and valid_energy(b) and b["variant"]==d["variant"]
                        and b["strategy_name"]==name and b["profile_name"]==plan.profile_name
                        and b["completed_phases"]==list(range(1,b["phase"]+1)) for b in batches):
                    continue
                cases=[]
                for p,b in zip(PHASES,batches):
                    m=old_model["phases"][str(p)]
                    cases.append(_case(b,plan,PhaseModel.validated(m["knots_230v"],m["reaction_wait_s"])))
                observed=summarize([c.measured for c in cases])
                if not observed["complete"] or any(abs(observed[k]-d["comparison"]["current"][k])>.02
                        for k in ("usable_wh","useful_heat_wh","heater_wh","fictional_import_wh")):
                    continue
                signature={k:v for k,v in d["plan"].items() if k!="strategy"}
                found[name].append((run,signature,cases,observed))
            except (ValueError,TypeError,KeyError,AttributeError,IndexError,StopIteration,OverflowError):
                continue
    for a in found[VARIANTS[0]]:
        for b in found[VARIANTS[1]]:
            if a[1]==b[1] and a[0]!=b[0]:
                return (a,b)
    return ()


def compare_reductions(path):
    base={"schema":1,"algorithm_version":"0.3.24","mode":EVENT,"diagnostic_only":True,
          "eligible_for_live_control":False,"eligible_for_live_curve":False,
          "no_hardware_commands":True}
    legacy=_load(path)
    if not legacy:
        return dict(base,status="no_data",summary={"reason":"matching_original_training_required"})
    training=[r for r in load_runs(path,legacy) if r.run_id!=legacy[1][0] and r.profile=="reference_steps"]
    if len(training)<2 or len({r.run_id for r in training})!=len(training):
        return dict(base,status="no_data",summary={"reason":"independent_response_training_required"})
    try:
        fits=tuple(fit([r.traces[p-1] for r in training]) for p in PHASES)
    except ValueError:
        return dict(base,status="no_data",summary={"reason":"insufficient_response_training"})
    pair=_adaptive_archives(path,legacy,fits)
    if not pair:
        return dict(base,status="no_data",summary={"reason":"matching_completed_adaptive_pair_required"})
    # Cross both observed report clocks with both rise policies. No fitting
    # to the new A/B outcomes. Do not compare actual runs to a modeled
    # candidate as if the two had the same unobserved conditions.
    trials={}
    for name in VARIANTS:
        strategy=next(s for s in STRATEGIES if s.name==name)
        trials[name]={}
        for mode in MODES:
            trials[name][mode]={}
            for scenario,timing,power,loss in SCENARIOS:
                clocks={}
                for clock,arch in zip(VARIANTS,pair):
                    rows=[]
                    for case in arch[2]:
                        try:
                            result=simulate_response(case,strategy,fits[case.phase-1],timing,power=power,
                                report_loss=loss,trace=True,reduction_mode=mode,keep_min_wait=True)
                        except ValueError:
                            return dict(base,status="no_data",summary={"reason":"insufficient_model_support"})
                        counts={kind:sum(c["reason"]==kind for c in result["command_trace"])
                                for kind in ("direct_supported_reduction","falling_reserve_breach","zero_or_import")}
                        result.pop("command_trace");result.pop("confirmation_trace")
                        rows.append(dict(result,phase=case.phase,**counts))
                    clocks[clock]=dict(_aggregate(rows),phases=rows)
                trials[name][mode][scenario]=clocks
    comparisons={}
    for name in VARIANTS:
        comparisons[name]={}
        for mode in MODES[1:]:
            delta=[]
            for scenario,_,_,loss in SCENARIOS:
                for clock in VARIANTS:
                    a=trials[name][mode][scenario][clock]
                    b=trials[name]["zero_first"][scenario][clock]
                    if not loss:
                        delta.append((a["capture_pct"]-b["capture_pct"],
                                      a["fictional_import_wh"]-b["fictional_import_wh"],
                                      a["fictional_import_s"]-b["fictional_import_s"]))
            checks=all(r["all_zero_confirmed"] and r["faults"]==(3 if sc=="report_loss" else 0)
                   for sc,clocks in trials[name][mode].items() for r in clocks.values())
            comparisons[name][mode]={"min_capture_delta_pp":round(min(x[0] for x in delta),3),
                "max_capture_delta_pp":round(max(x[0] for x in delta),3),
                "min_import_delta_wh":round(min(x[1] for x in delta),5),
                "max_import_delta_wh":round(max(x[1] for x in delta),5),
                "max_import_duration_delta_s":round(max(x[2] for x in delta),3),
                "modeled_off_and_loss_checks":checks}
    measured={name:dict(run_id=a[0],**{k:a[3][k] for k in ("capture_pct","useful_heat_wh",
                  "fictional_import_wh","fictional_import_s","heater_wh")})
              for name,a in zip(VARIANTS,pair)}
    typical={name:{mode: {clock:{k:v for k,v in row.items() if k!="phases"}
                        for clock,row in trials[name][mode]["typical"].items()}
                   for mode in MODES} for name in VARIANTS}
    summary={"measured":measured,"typical_modeled":typical,"paired_sensitivity":comparisons,
        "source_training_runs":[r.run_id for r in training],"grid_report_clock_only":True,
        "scoring_uses_fictional_profile":True,"existing_rise_wait_is_minimum":True,
        "positive_down_timing_proxy":any(f.counts["down"]<3 for f in fits),
        "not_a_live_recommendation":True,"no_automatic_strategy_selection":True,
        "report_loss_assumes_zero_command_delivery":True}
    return dict(base,status="limited",summary=summary,details={"trials":trials})
