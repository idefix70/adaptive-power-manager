"""v0.3.15 offline comparison; no promotion or alteration of runtime control."""
from .closed_loop import simulate, timings, scenarios, Scenario
from .response_policy import QUALITY_STRATEGIES, RESPONSE_MODELS

EVENT="virtual_response_quality_comparison"
CANDIDATES=("matched_feedback","adaptive_2s",*QUALITY_STRATEGIES)
SUM_KEYS=("modeled_usable_capture_wh","usable_surplus_wh","modeled_extra_import_wh",
          "modeled_reserve_consumption_wh","extra_import_seconds","target_starts",
          "unavailable_input_seconds","steady_positive_extra_import_wh",
          "steady_positive_reserve_consumption_wh","steady_positive_import_seconds",
          "steady_reference_usable_wh","steady_usable_capture_wh")


def quality_cases(config,reserve):
    cap=sum(config.caps)
    # Dedicated long constant positive surplus (no terminal drop) avoids
    # conflating controller-induced overshoot with an external PV collapse.
    plateau=Scenario("constant_surplus",tuple([0.]*20+[reserve+.35*cap]*75+[reserve+.75*cap]*180))
    # Small steps close to the configured reserve, with pauses and sustained
    # low budgets. Synthetic only, scaled independently of real hardware.
    edge=Scenario("near_reserve",tuple([0.]*20+[reserve+.015*cap]*50+
        [reserve+.005*cap]*35+[reserve+.025*cap]*65+[reserve]*30+
        [reserve+.012*cap]*50+[0.]*50))
    return (*scenarios(config,reserve),plateau,edge)


def aggregate(rows):
    vals=list(rows)
    out={k:round(sum(r[k] for r in vals),4) for k in SUM_KEYS}
    out.update(usable_capture_pct=round(100*out["modeled_usable_capture_wh"]/out["usable_surplus_wh"],3)
               if out["usable_surplus_wh"] else None,
               steady_capture_pct=round(100*out["steady_usable_capture_wh"]/out["steady_reference_usable_wh"],3)
               if out["steady_reference_usable_wh"] else None,
               peak_modeled_extra_import_w=max(r["peak_modeled_extra_import_w"] for r in vals),
               steady_positive_peak_extra_import_w=max(r["steady_positive_peak_extra_import_w"] for r in vals),
               invariant_ok=all(r["invariant_ok"] for r in vals))
    return out


def _compact(a):
    # Bound sensor attributes. Full per-model and scenario metrics remain in
    # SQLite. Do not select or rank any parameter as live-ready.
    return {k:a[k] for k in ("usable_capture_pct","modeled_extra_import_wh",
        "peak_modeled_extra_import_w","steady_positive_extra_import_wh",
        "steady_positive_peak_extra_import_w","steady_capture_pct","target_starts","invariant_ok")}


def compare_response_quality(config,reserve,profile,progress=lambda done,total:None):
    ts=timings(profile,bool(config.import_entity))
    cases=quality_cases(config,reserve)
    total=len(ts)*len(cases)*len(CANDIDATES)*len(RESPONSE_MODELS)
    done=0
    results={}
    compact={}
    chosen_timing="measured_recent" if any(t.name=="measured_recent" for t in ts) else "2s"
    model_comparison={}
    for timing in ts:
        by_model={}
        compact[timing.name]={}
        results[timing.name]=by_model
        for model in RESPONSE_MODELS:
            comparisons={}
            by_model[model]=comparisons
            for strategy in CANDIDATES:
                rows={}
                for case in cases:
                    trace=(timing.name==chosen_timing and case.name in
                           ("constant_surplus","abrupt_house_load"))
                    rows[case.name]=simulate(config,reserve,timing,case,strategy,trace=trace,response=model)
                    done+=1
                comparisons[strategy]={"scenarios":rows,"aggregate":aggregate(rows.values())}
                progress(done,total)
        # Explicitly pool identical fictional scenarios across *alternative
        # model assumptions*; totals are comparison scores, not energy use.
        for strategy in CANDIDATES:
            all_rows=[r for m in by_model.values() for r in m[strategy]["scenarios"].values()]
            compact[timing.name][strategy]=_compact(aggregate(all_rows))
        if timing.name==chosen_timing:
            model_comparison={model:{name:_compact(info["aggregate"]) for name,info in m.items()}
                              for model,m in by_model.items()}
    passed=all(v["invariant_ok"] for timing in compact.values() for v in timing.values())
    matched=chosen_timing=="measured_recent"
    return {"schema":1,"status":"failed" if not passed else "completed" if matched else "limited",
            "mode":EVENT,"diagnostic_only":True,"eligible_for_live_control":False,"eligible_for_live_curve":False,
            "summary":{"algorithm_version":"0.3.15","reserve_w":reserve,"virtual_caps_w":config.caps,
                "scenario_count":len(cases),"candidate_count":len(CANDIDATES),"response_model_count":len(RESPONSE_MODELS),
                "trial_count":total,"measured_recent_timing":matched,"comparison_timing":chosen_timing,
                "invariant_ok":passed,"timing_comparison":compact,"response_model_comparison":model_comparison},
            "timings":{t.name:{"interval_pattern_s":t.intervals,"delivery_skew_s":t.skew_s,"basis":t.basis} for t in ts},
            "response_models":{p.name:{"up_tau_s":p.up_tau_s,"down_tau_s":p.down_tau_s,
                "legacy_discrete_fraction_1s":p.name=="legacy","fictional_only":True} for p in RESPONSE_MODELS.values()},
            "scenarios":{c.name:{"seconds":len(c.values),"grid_delay_s":c.grid_delay,
                "heater_delay_s":c.heat_delay,"missing":c.missing,"gap_s":c.gap,"plant":c.plant} for c in cases},
            "cadence_snapshot":profile,"results":results,
            "assumptions":["all PV/load, heater curves, dynamic responses, and report latency except matched cadence statistics are fictional",
                "three alternative response models: instantaneous, legacy first-order, slower asymmetric; not water thermal response",
                "same-acquisition virtual grid/WP observations; no physical synchronization or plant latency inferred from HA timestamps",
                "new strategies use nominal-W increments only on advancing feedback, wait for reported response or distinct stable observations, reserve nominal unobserved power, brake before configured reserve is breached",
                "uncertainty variant adds a decaying buffer from prior observed gross-export decreases, separate from fixed helper reserve",
                "20 s unchanged positive reference defines steady-positive accounting; abrupt losses and residual simulated load are separate",
                "model-internal invariant success does not prove zero import, hardware behavior, or live readiness",
                "no automatic selection or live control; aggregate comparison scores pool mutually exclusive hypothetical trials"]}
