"""Offline v0.3.16 energy ledger and transparent tariff-weighted comparison.

No actuator, runtime-policy or real heating-cost inference. Prices are
scenario input; pooling mutually exclusive trials is not a household forecast.
"""
from dataclasses import dataclass
import math

from .closed_loop import simulate, timings, Scenario
from .response_comparison import CANDIDATES, quality_cases, aggregate
from .response_policy import CAPTURE_STRATEGIES, RESPONSE_MODELS

EVENT = "virtual_pv_economic_comparison"
CANDIDATES = (*CANDIDATES, *CAPTURE_STRATEGIES)
DEFAULT_IMPORT_EUR_KWH = .33
DEFAULT_EXPORT_EUR_KWH = .082
BASELINE = "matched_feedback"


@dataclass(frozen=True)
class Tariffs:
    import_eur_kwh: float = DEFAULT_IMPORT_EUR_KWH
    export_eur_kwh: float = DEFAULT_EXPORT_EUR_KWH

    def __post_init__(self):
        # This comparison assumes nonnegative flat tariffs, prices in EUR/kWh.
        for value in (self.import_eur_kwh,self.export_eur_kwh):
            if isinstance(value,bool) or not isinstance(value,(int,float)) or not math.isfinite(value) or not 0<=value<=10:
                raise ValueError("invalid_economic_tariffs")

    @classmethod
    def from_options(cls, options):
        return cls(options.get("economic_import_eur_kwh",DEFAULT_IMPORT_EUR_KWH),
                   options.get("economic_export_eur_kwh",DEFAULT_EXPORT_EUR_KWH))


def economic_cases(config,reserve):
    cap=sum(config.caps)
    # Independent fictional validation cases without sharp terminal step.
    # Not historical PV measurements or a forecast.
    def ramp(a,b,n):
        return [reserve+cap*(a+(b-a)*i/max(1,n-1)) for i in range(n)]
    day=Scenario("long_solar_window",tuple([0.]*20+ramp(.05,.70,90)
           +[reserve+.7*cap]*220+ramp(.7,.12,100)+ramp(.12,-.06,50)))
    pulses=[reserve+cap*(.62-(.53 if i%48 in range(18,25) else 0.)) for i in range(240)]
    loads=Scenario("repeated_household_changes",tuple([0.]*20+pulses+ramp(.62,.0,70)+[0.]*30))
    return (*quality_cases(config,reserve),day,loads)


def ledger(rows,tariffs):
    rows=list(rows)
    out=aggregate(rows)
    # power_components partitions modeled heat: usable PV + reserve erosion
    # + *additional* import. The actual simulated pre-heater net export,
    # including reserve, is the counterfactual revenue base.
    keys=("export_wh","modeled_capture_wh","modeled_heat_wh",
          "reference_net_import_wh","persistent_extra_import_wh","persistent_extra_import_seconds")
    sums={k:round(sum(r[k] for r in rows),5) for k in keys}
    pv=sums["modeled_capture_wh"]
    usable=out["modeled_usable_capture_wh"]
    imported=out["modeled_extra_import_wh"]
    heat=sums["modeled_heat_wh"]
    remaining=max(0.,sums["export_wh"]-pv)
    import_cost=imported*tariffs.import_eur_kwh/1000
    forgone=pv*tariffs.export_eur_kwh/1000
    # Priority index, not profit: use the tariff ratio to penalize additional
    # imports more than capturing usable PV, without rewarding reserve erosion.
    # It is scaled in EUR for convenience, but is NOT income or savings.
    index=(usable*tariffs.export_eur_kwh-imported*tariffs.import_eur_kwh)/1000
    out.update(sums,remaining_export_wh=round(remaining,5),
        incremental_import_cost_eur=round(import_cost,8),
        forgone_feed_in_eur=round(forgone,8),
        heat_opportunity_cost_eur=round(import_cost+forgone,8),
        heat_opportunity_cost_eur_kwh=round((import_cost+forgone)*1000/heat,6) if heat>0 else None,
        tariff_weighted_capture_index=round(index,8),
        longest_extra_import_above_10w_s=max(r["longest_extra_import_above_10w_s"] for r in rows))
    return out


def _comparison(ledgers):
    """Display-oriented compact summaries, relative to the unchanged reference."""
    base=ledgers[BASELINE]
    ranking=sorted((name for name,v in ledgers.items() if v["invariant_ok"]),
        key=lambda n:(-ledgers[n]["tariff_weighted_capture_index"],
                      -ledgers[n]["modeled_usable_capture_wh"],
                      ledgers[n]["persistent_extra_import_wh"],
                      ledgers[n]["modeled_reserve_consumption_wh"],n))
    result={}
    for name,v in ledgers.items():
        heat=v["modeled_heat_wh"]-base["modeled_heat_wh"]
        delta_cost=v["heat_opportunity_cost_eur"]-base["heat_opportunity_cost_eur"]
        result[name]={k:v[k] for k in ("usable_capture_pct","modeled_usable_capture_wh","modeled_extra_import_wh",
            "remaining_export_wh","modeled_reserve_consumption_wh","steady_positive_extra_import_wh",
            "persistent_extra_import_wh","longest_extra_import_above_10w_s","incremental_import_cost_eur",
            "forgone_feed_in_eur","heat_opportunity_cost_eur_kwh","tariff_weighted_capture_index","invariant_ok")}
        result[name].update(rank=ranking.index(name)+1 if name in ranking else None,
            delta_usable_pv_wh=round(v["modeled_usable_capture_wh"]-base["modeled_usable_capture_wh"],4),
            delta_extra_import_wh=round(v["modeled_extra_import_wh"]-base["modeled_extra_import_wh"],4),
            delta_heat_wh=round(heat,5),delta_heat_opportunity_cost_eur=round(delta_cost,8),
            incremental_heat_break_even_eur_kwh=round(delta_cost*1000/heat,6) if heat>1e-5 else None)
    return ranking,result


def compare_economics(config,reserve,profile,tariffs,progress=lambda done,total:None):
    ts=timings(profile,bool(config.import_entity))
    cases=economic_cases(config,reserve)
    total=len(ts)*len(cases)*len(CANDIDATES)*len(RESPONSE_MODELS)
    chosen="measured_recent" if any(t.name=="measured_recent" for t in ts) else "2s"
    results={}
    timing_comparison={}
    model_comparison={}
    chosen_comparison={}
    done=0
    all_passed=True
    for timing in ts:
        by_model={}
        results[timing.name]=by_model
        for model in RESPONSE_MODELS:
            comparisons={}
            by_model[model]=comparisons
            for strategy in CANDIDATES:
                rows={}
                for case in cases:
                    trace=(timing.name==chosen and case.name in ("constant_surplus","repeated_household_changes"))
                    rows[case.name]=simulate(config,reserve,timing,case,strategy,trace=trace,response=model)
                    done+=1
                comparisons[strategy]={"scenarios":rows,"aggregate":ledger(rows.values(),tariffs)}
                progress(done,total)
        pooled={strategy:ledger([r for m in by_model.values()
                 for r in m[strategy]["scenarios"].values()],tariffs) for strategy in CANDIDATES}
        ranks,comp=_comparison(pooled)
        all_passed=all_passed and all(v["invariant_ok"] for v in pooled.values())
        # Keep HA state attributes bounded. Full scenario/response results
        # and tariff ledgers for ALL timings remain in SQLite.
        timing_comparison[timing.name]={"ranking":ranks,
            "capture_index":{n:v["tariff_weighted_capture_index"] for n,v in pooled.items()}}
        if timing.name==chosen:
            chosen_comparison=comp
            for model,m in by_model.items():
                rank,comparison=_comparison({n:x["aggregate"] for n,x in m.items()})
                model_comparison[model]={"ranking":rank,
                    "capture_index":{n:x["tariff_weighted_capture_index"] for n,x in comparison.items()}}
    matched=chosen=="measured_recent"
    return {"schema":1,"status":"failed" if not all_passed else "completed" if matched else "limited",
        "mode":EVENT,"diagnostic_only":True,"eligible_for_live_control":False,"eligible_for_live_curve":False,
        "summary":{"algorithm_version":"0.3.16","reserve_w":reserve,"virtual_caps_w":config.caps,
            "tariffs_eur_kwh":{"import":tariffs.import_eur_kwh,"export":tariffs.export_eur_kwh},
            "price_ratio":round(tariffs.import_eur_kwh/tariffs.export_eur_kwh,4) if tariffs.export_eur_kwh else None,
            "scenario_count":len(cases),"candidate_count":len(CANDIDATES),"response_model_count":len(RESPONSE_MODELS),
            "trial_count":total,"comparison_timing":chosen,"measured_recent_timing":matched,"invariant_ok":all_passed,
            "baseline":BASELINE,"priority_index_is_not_profit":True,
            "persistent_import_definition":{"threshold_w":10,"after_continuous_s":20},
            "comparison":chosen_comparison,"timing_comparison":timing_comparison,"response_model_comparison":model_comparison},
        "timings":{t.name:{"interval_pattern_s":t.intervals,"delivery_skew_s":t.skew_s,"basis":t.basis} for t in ts},
        "scenarios":{c.name:{"seconds":len(c.values),"grid_delay_s":c.grid_delay,"heater_delay_s":c.heat_delay,
            "missing":c.missing,"gap_s":c.gap,"plant":c.plant} for c in cases},
        "response_models":{p.name:{"up_tau_s":p.up_tau_s,"down_tau_s":p.down_tau_s,"fictional_only":True}
            for p in RESPONSE_MODELS.values()},
        "cadence_snapshot":profile,"results":results,
        "assumptions":["user-configurable nonnegative flat prices in EUR/kWh; no pellet heat price or boiler efficiency assumed",
            "actual opportunity cost = extra imported energy cost + feed-in revenue forgone on all PV consumed including reserve",
            "capture index = usable captured PV kWh * feed-in price minus additional imported kWh * import price; preference proxy, not income/profit or savings",
            "persistent extra import counts energy after 20 continuous s above 10 W, not pre-existing household import; observed import still immediately commands virtual zero",
            "all PV/load, heater curves and response profiles are synthetic; recent HA timing is only a report timing input",
            "alternative response models and scenarios pooled equally for comparison; energy and cost totals are not household forecasts",
            "all candidates are diagnostics only; no automatic activation, no live control and no reserve, guard, calibration or shadow rotation changes"]}
