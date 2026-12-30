"""v0.3.12: offline, conservative rise qualification and strategy comparison.

Neither this module nor the gate can access a real actuator, the shadow
controller, HA helpers or calibration curves. A reference is used only for
evaluation and the explicitly sampled/delayed controller stream.
"""
from collections import deque
from dataclasses import dataclass, field, replace
import math
from .strategy_optimization import (BASELINE, Parameters, Case, synthetic_cases,
                                    synthetic_reference, run_trial, aggregate, rounded, MODE)
from .grid_history import reference_metrics

MAX_CONFIRMATION_GAP_S=5
REFERENCE=Parameters(1,4.,4.)
PRIOR_AUTOMATIC=Parameters(1,2.,8.)
RETENTION=(85,90,95,98,100)
GROUPS=("tuning","validation","regression","historical_real","synthetic_history_overlay")
INVARIANTS=("nonzero_target_on_reported_import_seconds","nonzero_command_on_reported_import_seconds",
            "unqualified_command_increase_seconds","target_budget_exceeded_seconds",
            "nonzero_command_at_zero_usable_budget_seconds")


@dataclass
class RiseGate:
    """A rolling minimum of strictly advancing positive budget observations.

    The minimum over a qualified window allows a rising budget only as far
    as its supported lower envelope. A single held/high sample is not more
    evidence. Every decrease, observed zero or missing signal acts immediately.
    Requalification after a gap is separate from cascade cycle qualification.
    """
    dwell_s: float
    fresh_up_only: bool
    max_confirmation_gap_s: float=MAX_CONFIRMATION_GAP_S
    samples: deque = field(default_factory=deque,init=False)
    authorized: float = field(default=0.,init=False)

    def reset(self):
        self.samples.clear()
        self.authorized=0.

    def step(self, stamp, budget, hold_s):
        if (stamp is None or not math.isfinite(stamp) or not math.isfinite(budget)
                or budget<=0):
            self.reset()
            return 0.,False
        if self.samples and (stamp<self.samples[-1][0]
                or stamp-self.samples[-1][0]>min(hold_s,self.max_confirmation_gap_s)):
            self.reset()
        fresh=not self.samples or stamp>self.samples[-1][0]
        if fresh:
            self.samples.append((stamp,budget))
            cutoff=stamp-self.dwell_s
            # Keep the last observation at/before the window start, not
            # arbitrary older history. No future samples can enter the window.
            while len(self.samples)>1 and self.samples[1][0]<=cutoff:
                self.samples.popleft()
            if len(self.samples)>=2 and stamp-self.samples[0][0]>=self.dwell_s:
                self.authorized=min(v for _,v in self.samples)
            else:
                self.authorized=min(self.authorized,budget)
        else:
            # One component or a modeled overlay may change while the paired
            # progress timestamp is unchanged. Reduce immediately, but never
            # use this as a fresh confirmation or increase the authorized cap.
            self.samples[-1]=(stamp,min(self.samples[-1][1],budget))
        self.authorized=min(self.authorized,budget)
        allow_up=self.authorized>0 and (fresh or not self.fresh_up_only)
        return self.authorized,allow_up


@dataclass(frozen=True)
class Spec:
    params: Parameters
    dwell_s: float=0.
    fresh_up_only: bool=False
    selectable: bool=True

    @property
    def name(self):
        base=self.params.name
        return base if self.dwell_s==0 else f"{base}_stable{self.dwell_s:g}_{'fresh' if self.fresh_up_only else 'budget'}"

    def gate(self):
        return RiseGate(self.dwell_s,self.fresh_up_only) if self.dwell_s else None

    def info(self):
        return {"horizon_s":self.params.horizon_s,"min_up_pp_s":self.params.min_up_pp_s,
                "max_up_pp_s":self.params.max_up_pp_s,"rise_confirmation_s":self.dwell_s,
                "fresh_up_only":self.fresh_up_only,"selectable":self.selectable}


SPECS=(
    Spec(BASELINE), Spec(REFERENCE), Spec(PRIOR_AUTOMATIC,selectable=False),
    *(Spec(Parameters(h,4.,4.)) for h in (.5,1.5,2)),
    Spec(Parameters(1,1.5,4.)),
    *(Spec(REFERENCE,dwell,fresh) for dwell in (2,4,6) for fresh in (False,True)),
    *(Spec(Parameters(h,4.,4.),4) for h in (.5,1.5,2)),
    Spec(Parameters(1,1.5,4.),4),
)


def new_cases(config,reserve):
    """New training and independent holdout profiles not used in v0.3.11."""
    cap=sum(config.caps)
    tail=max(50,config.zero_wait_s+30)
    def steps(*parts):
        return [v for v,n in parts for _ in range(n)]
    def ramp(a,b,n):
        return [a+(b-a)*i/max(1,n-1) for i in range(n)]
    def ref(parts):
        return synthetic_reference([reserve+cap*x for x in parts])
    # Positive pulses separated by longer below-reserve intervals, then
    # stable useful surplus. The second profile covers interrupted recovery.
    spikes=steps((-.08,20))
    for n,amp in ((1,.1),(2,.6),(3,.22),(4,.9),(5,.12)):
        spikes+=steps((amp,n),(-.06,12))
    spikes+=steps((.36,95),(-.08,tail))
    recovery=steps((-.1,15),(.8,80),(.04,12),(.85,3),(.11,9),(.6,25),(-.05,9),
                   (.47,5),(-.04,7),(.75,90),(-.12,tail))
    # Independent pulse shapes, a mixed falling edge and gaps where no
    # controller evidence can be accumulated. Gaps remain excluded.
    pulses=steps((-.04,17))
    for n,amp in ((2,.85),(1,.06),(3,.5),(1,.9),(4,.14),(3,.28)):
        pulses+=steps((amp,n),(-.1,14))
    pulses+=ramp(.08,.72,50)+steps((.70,65),(-.13,tail),(.26,45),(-.08,tail))
    storm=steps((-.06,18),(.77,72))+ramp(.77,.15,18)+steps((-.22,35),(.55,48),
                       (.13,9),(.79,65),(-.11,tail))
    gap_values=steps((-.05,18),(.6,65),(.95,12),(.48,35),(-.08,tail),(.75,70),(-.05,tail))
    g=ref(gap_values)
    gaps=((79,88),(96,110))
    seg=1
    frames=[]
    was_gap=False
    for f in g.frames:
        missing=any(a<=f.t<b for a,b in gaps)
        if missing:
            frames.append(replace(f,net=None,age_stamp=None,progress_stamp=None,
                                  segment=0,quality="gap",feed_in=None,import_w=None,historical_net=None))
        else:
            if was_gap:
                seg+=1
            frames.append(replace(f,segment=seg))
        was_gap=missing
    g=replace(g,frames=frames)
    scenarios=(
        ("short_spikes","tuning",ref(spikes),"nominal"),
        ("interrupted_recovery","tuning",ref(recovery),"voltage_and_drift"),
        ("new_pulse_sequence","validation",ref(pulses),"nominal"),
        ("new_storm_edge","validation",ref(storm),"voltage_and_drift"),
        ("new_missing_reports","validation",g,"nominal"),
    )
    return [Case(f"{name}_{delay}s",role,"synthetic",r,period,delay,scenario)
            for name,role,r,scenario in scenarios for period,delay in ((1,0),(2,4),(3,6))]


def comparison_cases(config,reserve,extra_cases):
    # The v0.3.11 verification cases and selected historical hours are
    # familiar from the last experiment. Do not call them independent
    # v0.3.12 holdouts now. Newly constructed synthetic holdouts are separate.
    old=[replace(c,role="regression") if c.role=="validation" else c
         for c in synthetic_cases(config,reserve)]
    return old+new_cases(config,reserve)+[replace(c,role="regression") for c in extra_cases]


def group_for(case):
    return case.source if case.source!="synthetic" else case.role


def metrics(rows):
    data=aggregate(rows)
    for k in ("stability_withheld_target_wh","stability_budget_limited_seconds",
              "upward_inhibited_seconds","unqualified_command_increase_seconds",
              "modeled_target_starts","reported_net_import_seconds",
              "nonzero_target_on_reported_import_seconds","nonzero_command_on_reported_import_seconds",
              "target_budget_exceeded_seconds","nonzero_command_at_zero_usable_budget_seconds"):
        data[k]=sum(r[k] for r in rows)
    return data


def worsened(results,name,base,cases):
    return [c.name for c in cases if
            any(results[name]["cases"][c.name][key]>results[base]["cases"][c.name][key]+1e-8
                for key in ("modeled_extra_import_wh","peak_modeled_extra_import_w"))]


def optimize_refined(config,reserve,opts,extra_cases=(),history_status="no_previous_search",progress=lambda done,total:None,
                     *,specs=None,cases_override=None,algorithm_version="0.3.12",extra_assumptions=(),controller_hold_s=None):
    specs=SPECS if specs is None else specs
    cases=comparison_cases(config,reserve,extra_cases) if cases_override is None else cases_override
    hold=opts.hold_s if controller_hold_s is None else controller_hold_s
    results={}
    for i,spec in enumerate(specs):
        rows={}
        for c in cases:
            rows[c.name]=run_trial(c,config,reserve,hold,spec.params,spec.gate())
        results[spec.name]={"parameters":spec.info(),"cases":rows,
            **{group:metrics([rows[c.name] for c in cases if group_for(c)==group]) for group in GROUPS}}
        progress(i+1,len(specs))
    ref=results[REFERENCE.name]
    train=[c for c in cases if c.role=="tuning"]
    validate=[c for c in cases if c.role=="validation"]
    regression=[c for c in cases if c.role=="regression"]
    for name,row in results.items():
        row["tuning_cases_with_higher_import_or_peak"]=worsened(results,name,REFERENCE.name,train)
        row["validation_cases_with_higher_import_or_peak"]=worsened(results,name,REFERENCE.name,validate)
        row["regression_cases_with_higher_import_or_peak"]=worsened(results,name,REFERENCE.name,regression)
        row["validation_cases_worse_than_original"]=worsened(results,name,BASELINE.name,validate+regression)
        row["invariant_ok"]=all(not any(v[k] for k in INVARIANTS) for v in row["cases"].values())
        for group in GROUPS:
            base=ref[group]["modeled_usable_capture_wh"]
            row[group]["capture_retention_pct"]=100*row[group]["modeled_usable_capture_wh"]/base if base>0 else None
    def rank(name):
        r=results[name]
        t=r["tuning"]
        return (len(r["tuning_cases_with_higher_import_or_peak"]),t["modeled_extra_import_wh"],
                t["peak_modeled_extra_import_w"],t["seconds_modeled_extra_import_above_1w"],
                -t["modeled_usable_capture_wh"],name)
    # Tune-only, relative to the conservative 1s/4pp reference. The reference
    # is always an option. No zero-heat or previously rejected 2–8pp entry
    # can win by simply suppressing useful capture.
    base_capture=ref["tuning"]["modeled_usable_capture_wh"]
    choices={}
    energy_choices={}
    stability_choices={}
    def energy_rank(name):
        r=results[name]
        t=r["tuning"]
        return (t["modeled_extra_import_wh"],t["peak_modeled_extra_import_w"],
                t["seconds_modeled_extra_import_above_1w"],
                len(r["tuning_cases_with_higher_import_or_peak"]),-t["modeled_usable_capture_wh"],name)
    peak_cap=ref["tuning"]["peak_modeled_extra_import_w"]
    for threshold in RETENTION:
        eligible=[n for n,r in results.items() if r["parameters"]["selectable"]
            and all(not any(r["cases"][c.name][k] for k in INVARIANTS) for c in train)
            and r["tuning"]["modeled_usable_capture_wh"]+1e-9>=base_capture*threshold/100]
        choices[str(threshold)]=min(eligible,key=rank) if eligible and base_capture>0 else None
        capped=[n for n in eligible if results[n]["tuning"]["peak_modeled_extra_import_w"]<=peak_cap+1e-8]
        energy_choices[str(threshold)]=min(capped,key=energy_rank) if capped and base_capture>0 else None
        stable=[n for n in eligible if results[n]["parameters"]["rise_confirmation_s"]>0]
        stability_choices[str(threshold)]=min(stable,key=rank) if stable and base_capture>0 else None
    selected=choices["95"]
    energy_selected=energy_choices["95"]
    def compact_row(r):
        return {k:rounded(r[k]) for k in ("parameters",*GROUPS)}
    # Only compact aggregates in sensor attributes. The full row metrics
    # remain in the database report (including all invariant counters).
    summary_fields=("modeled_usable_capture_wh","modeled_extra_import_wh",
        "peak_modeled_extra_import_w","seconds_modeled_extra_import_above_1w",
        "modeled_reserve_consumption_wh","modeled_heat_wh","covered_seconds",
        "capture_retention_pct","modeled_target_starts","stability_withheld_target_wh")
    def summary_row(r):
        return {"parameters":r["parameters"],**{g:rounded({k:r[g][k] for k in summary_fields}) for g in GROUPS}}
    metadata={}
    for c in cases:
        m=reference_metrics(c.ref,reserve)
        if c.source=="synthetic":
            m.pop("period_start_utc",None)
            m.pop("period_end_utc",None)
        metadata[c.name]={"role":c.role,"source":c.source,"period_s":c.period,
                          "delay_s":c.delay,"model_scenario":c.scenario,**m,**({"report_model":c.report_model} if c.report_model else {})}
    real=[m for m in metadata.values() if m["source"]=="historical_real" and m["delay_s"]==0]
    real_usable=sum(m["above_current_reserve_seconds"] for m in real)
    status="failed" if not all(r["invariant_ok"] for r in results.values()) else (
        "completed" if real_usable and all(m["excluded_seconds"]==0 for m in real) else "limited")
    chosen=results[selected] if selected else None
    energy_option=results[energy_selected] if energy_selected else None
    details=("tuning_cases_with_higher_import_or_peak","validation_cases_with_higher_import_or_peak",
             "regression_cases_with_higher_import_or_peak","validation_cases_worse_than_original","invariant_ok")
    return {"schema":2,"status":status,"mode":MODE,"diagnostic_only":True,
            "eligible_for_live_control":False,"eligible_for_live_curve":False,
            "summary":{"algorithm_version":algorithm_version,"reserve_w":reserve,
                "virtual_caps_w":list(config.caps),"hold_s":opts.hold_s,"controller_hold_s":hold,
                "candidate_count":len(specs),"baseline":BASELINE.name,"reference":REFERENCE.name,
                "previous_automatic_comparator":PRIOR_AUTOMATIC.name,
                "selection":"tuning only: require capture floor; minimize number of cases with worsened extra import Wh or peak W; then total extra import Wh, peak W, duration and maximize capture",
                "capture_retention_basis":REFERENCE.name,"capture_retention_thresholds_pct":list(RETENTION),
                "options_by_retention":choices,"illustrative_selection_95_pct":selected,
                "energy_priority_options_at_reference_peak_by_retention":energy_choices,
                "stability_only_options_by_retention":stability_choices,
                "energy_priority_reference_peak_cap_w":round(peak_cap,5),
                "illustrative_energy_priority_95_pct":energy_selected,
                "energy_priority_metrics":summary_row(energy_option) if energy_option else None,
                "energy_priority_worsened_cases":({k:energy_option[k] for k in details if k!="invariant_ok"}
                                                 if energy_option else None),
                "selected_parameters":chosen["parameters"] if chosen else None,
                "baseline_metrics":summary_row(results[BASELINE.name]),
                "reference_metrics":summary_row(ref),
                "selected_metrics":summary_row(chosen) if chosen else None,
                **{k:chosen[k] if chosen else None for k in details},
                "tuning_case_count":len(train),"new_validation_case_count":len(validate),
                "regression_case_count":len(regression),"history_status":history_status,
                "real_validation_usable_seconds":real_usable,"case_count":len(cases),
                "automatic_application":False},
            "cases":metadata,"candidates":{n:{**compact_row(r),**{k:r[k] for k in details},
                "cases":{k:rounded(v) for k,v in r["cases"].items()}} for n,r in results.items()},
            "assumptions":["all cases use the same frozen helper reserve, fictional plants and initial lead L1",
                "1s prediction and 4 pp/s reference chosen from v0.3.11, 2–8pp comparator excluded from selection",
                "fixed-gap comparator: rolling minimum of advancing paired report stamps for 2/4/6 seconds; confirmation resets on missing input, zero or gap exceeding min(5s, historical hold)",
                "fresh-only variant inhibits upward command steps on held input; budget variant permits continuing a previously confirmed budget until it shrinks",
                "positive-target qualification never defines cycle end; regular observed zero and modeled heat evidence remain required",
                "negative reported net export forces modeled commands zero; residual modeled power and unseen grid changes can still cause extra import",
                "new validation profiles are independent of tuning; prior validation scenarios and historic hours are regression checks, not new holdouts",
                "historical gaps excluded, paired progress is not proof of actual live data freshness; fictional overlays are not measured PV",
                "additional energy-priority ranking uses only the pooled tuning peak cap of the reference; individual cases may worsen",
                "95 percent energy retention is illustrative, no physical eligibility, no automatic application",*extra_assumptions]}
