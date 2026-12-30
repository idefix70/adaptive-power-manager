"""Offline-only, causal comparison of virtual PV cascade response parameters.

The reference is used for accounting, never for prediction. The frozen user
reserve is identical in every candidate. No candidate can configure a live or
shadow controller; the report contains diagnostic results only.
"""
from dataclasses import dataclass, replace
from datetime import datetime
import json
import math
from .cascade import (Cascade, Model, ZERO, HEAT_EVIDENCE_W, power_components,
                      usable_surplus)
from .virtual_feedback import clamp
from .grid_history import (Frame, Reference, reference_metrics, build_reference,
                           recorder_records, HistoryError, export_value)
from .grid_search import EVENT as SEARCH_EVENT, overlay

EVENT = "virtual_strategy_optimization"
MODE = "virtual_strategy_optimization"


@dataclass(frozen=True)
class Parameters:
    horizon_s: float
    min_up_pp_s: float
    max_up_pp_s: float

    @property
    def name(self):
        return f"h{self.horizon_s}_up{self.min_up_pp_s:g}-{self.max_up_pp_s:g}"


BASELINE = Parameters(0, 4., 4.)
CANDIDATES = tuple(Parameters(h, lo, hi) for h in (0, 1, 3, 5)
                   for lo, hi in ((4., 4.), (1.5, 4.), (2., 8.)))


@dataclass
class Trend:
    stamp: float | None = None
    value: float | None = None
    falling_w_s: float = 0.
    movement_w_s: float = 0.

    def observe(self, stamp, value):
        # Delayed/held samples never become additional observations. Reset
        # on backward stamps or missing input; no trend through a gap.
        if self.stamp is None or stamp < self.stamp:
            self.falling_w_s = self.movement_w_s = 0.
        elif stamp == self.stamp:
            return
        else:
            dt = stamp-self.stamp
            slope = (value-self.value)/dt
            self.falling_w_s = max(0., -slope, self.falling_w_s*.6**dt)
            self.movement_w_s = max(abs(slope), self.movement_w_s*.6**dt)
        self.stamp, self.value = stamp, value

    def budget(self, available, params):
        return max(0., available-params.horizon_s*self.falling_w_s)

    def up_rate(self, budget, power, capacity, params):
        # Scale the upward rate by remaining headroom and recent variation.
        # All quantities are modeled or previously reported.
        if params.min_up_pp_s == params.max_up_pp_s:
            return params.max_up_pp_s
        scale = .08*capacity
        factor = clamp((budget-power)/scale, 0., 1.) * clamp(1-self.movement_w_s/scale, 0., 1.)
        return params.min_up_pp_s+(params.max_up_pp_s-params.min_up_pp_s)*factor


@dataclass(frozen=True)
class Case:
    name: str
    role: str
    source: str
    ref: Reference
    period: int = 1
    delay: int = 0
    scenario: str = "nominal"
    reported_frames: list | None = None
    report_model: dict | None = None


def synthetic_reference(values):
    return Reference(0, len(values), [
        Frame(i, v, i, i, 1, "valid", max(0., v), max(0., -v), v)
        for i, v in enumerate(values)], {})


def synthetic_cases(config, reserve):
    """Fixed, distinct tuning and holdout profiles; not actual weather."""
    cap=sum(config.caps)
    def steps(*parts):
        return [v for v, n in parts for _ in range(n)]
    def ramp(a,b,n):
        return [a+(b-a)*i/max(1,n-1) for i in range(n)]
    def ref(values):
        return synthetic_reference([reserve+cap*v for v in values])
    tail=max(50,config.zero_wait_s+30)
    train={
        "steps":steps((-.08,20),(.85,55),(.24,40),(.67,60),(-.13,tail)),
        "ramp_cloud":ramp(0,.95,85)+ramp(.95,.11,38)+ramp(.11,.7,80)+ramp(.7,-.08,70)+steps((-.08,tail)),
        "flicker":steps((0.,15),(.72,40))+[.48+.31*math.sin(i*.27) for i in range(150)]+steps((.92,45),(-.1,tail)),
    }
    holdout={
        "hard_zero":steps((0.,19),(1.05,70),(-.25,tail),(.55,60),(-.1,tail)),
        "mixed_clouds":ramp(0,.81,63)+steps((.09,19),(.95,29),(.34,24),(.64,45),(.02,17),(.61,45),(-.12,tail)),
        "steady_and_jitter":ramp(0,.6,110)+[.6+.07*math.sin(i*.71)+.13*math.sin(i*.09) for i in range(105)]+ramp(.83,-.11,65)+steps((-.11,tail)),
    }
    cases=[]
    for role,profiles in (("tuning",train),("validation",holdout)):
        for name,values in profiles.items():
            reference=ref(values)
            for period,delay in ((1,0),(2,4)):
                cases.append(Case(f"{name}_{delay}s",role,"synthetic",reference,period,delay,
                                  "voltage_and_drift" if name in ("flicker","mixed_clouds") else "nominal"))
    return cases


def limit_targets(targets, order, budget, old_engaged, hysteresis):
    """Only reduce the ordinary sequential allocation, never add a phase."""
    result=[0.]*3
    for i,p in enumerate(order):
        if budget<=1e-8 or (i>0 and i>=old_engaged and budget<hysteresis):
            break
        result[p-1]=min(budget,targets[p-1])
        budget-=result[p-1]
    return tuple(result)


def run_trial(case, config, reserve, hold_s, params, gate=None):
    model=Model(config.caps)
    cascade=Cascade()
    trend=Trend()
    totals={k.removesuffix("_w")+"_wh":0. for k in power_components(0.,reserve,0.)}
    peak=peak_reserve=heat=withheld=0.
    seconds=unavailable=interruptions=allocated=covered=0
    last_segment=0
    rates=[]
    gate_withheld=0.
    gate_seconds=blocked_upward=unqualified_increases=target_starts=0
    import_reports=import_nonzero_targets=import_nonzero_levels=0
    budget_exceeded=zero_budget_nonzero_levels=0
    last_allocated=False
    if gate is not None:
        gate.reset()
    controller_frames=case.reported_frames if case.reported_frames is not None else case.ref.frames
    for i,frame in enumerate(case.ref.frames):
        if frame.net is None or (last_segment and last_segment!=frame.segment):
            if last_segment:
                interruptions+=int(cascade.active)
                cascade.interrupt()
                model.off()
                trend=Trend()
                if gate is not None:
                    gate.reset()
                last_allocated=False
            last_segment=0
            if frame.net is None:
                continue
        last_segment=frame.segment
        covered+=1
        j=((i-case.delay)//case.period)*case.period
        source=controller_frames[j] if j>=0 else None
        if (source is None or source.net is None or source.segment!=frame.segment
                or source.age_stamp is None or frame.t-source.age_stamp>=hold_s):
            unavailable+=1
            interruptions+=int(cascade.active)
            cascade.interrupt()
            trend=Trend()
            if gate is not None:
                gate.reset()
            targets=ZERO
            rate=0. if gate is not None else params.min_up_pp_s
            allow_up=False
            reported_import=False
            available=0.
        else:
            reported_import=source.net<0.
            available=usable_surplus(source.net,reserve)
            # Synthetic overlays have new fictional one-second values, but
            # their rotation still requires original reference progress.
            stamp=source.progress_stamp if case.source=="historical_real" or case.reported_frames is not None else source.t
            if stamp is not None:
                trend.observe(stamp,source.net)
            budget=trend.budget(available,params)
            old_engaged=cascade.engaged
            targets,_=cascade.step(available,config.caps,source.progress_stamp,
                                   model.confirmed_zero(),config.zero_wait_s,config.hysteresis_w)
            if budget<available:
                original=sum(targets)
                targets=limit_targets(targets,cascade.order,budget,old_engaged,config.hysteresis_w)
                cascade.engaged=sum(x>0 for x in targets)
                withheld+=(original-sum(targets))/3600
            allow_up=True
            if gate is not None:
                # The gate requires the actual reference report-progress stamp
                # even for fictional PV overlays. A changed held value can
                # reduce a budget, never invent a newly confirming report.
                permitted,allow_up=gate.step(source.progress_stamp,budget,hold_s)
                before=sum(targets)
                if permitted<before:
                    targets=limit_targets(targets,cascade.order,permitted,old_engaged,config.hysteresis_w)
                    cascade.engaged=sum(x>0 for x in targets)
                    gate_withheld+=(before-sum(targets))/3600
                    gate_seconds+=1
                blocked_upward+=not allow_up and budget>0
                # Explicit zero command on reported net import. The unchanged
                # model can still have residual heat after that command.
                if reported_import:
                    targets=ZERO
                    allow_up=False
            rate=trend.up_rate(sum(targets),sum(p.power for p in model.plants),sum(config.caps),params) if allow_up else 0.
            rates.append(rate)
        # Rotation always uses the observed budget, never the predicted cut.
        # Evaluate residual power during missing controller input but exclude
        # unknown reference seconds entirely.
        previous_levels=tuple(model.levels)
        now_allocated=sum(targets)>0
        target_starts+=int(now_allocated and not last_allocated)
        last_allocated=now_allocated
        import_reports+=reported_import
        import_nonzero_targets+=bool(reported_import and now_allocated)
        budget_exceeded+=sum(targets)>available+1e-8
        powers=model.step(targets,frame.t-case.ref.start if case.scenario!="nominal" else frame.t,
                          case.scenario,up_rate=rate)
        import_nonzero_levels+=bool(reported_import and any(level>0 for level in model.levels))
        zero_budget_nonzero_levels+=bool(available<=0 and any(level>0 for level in model.levels))
        if gate is not None and not allow_up:
            unqualified_increases+=any(a>b+1e-8 for a,b in zip(model.levels,previous_levels))
        cascade.record_power(powers,model.levels)
        p=sum(powers)
        heat+=p/3600
        allocated+=sum(targets)>0
        components=power_components(frame.net,reserve,p)
        for k,v in components.items():
            totals[k.removesuffix("_w")+"_wh"]+=v/3600
        peak=max(peak,components["modeled_extra_import_w"])
        peak_reserve=max(peak_reserve,components["modeled_reserve_consumption_w"])
        seconds+=components["modeled_extra_import_w"]>HEAT_EVIDENCE_W
    return {**totals,"modeled_heat_wh":heat,"peak_modeled_extra_import_w":peak,
            "peak_modeled_reserve_consumption_w":peak_reserve,
            "seconds_modeled_extra_import_above_1w":seconds,"covered_seconds":covered,
            "unavailable_controller_input_seconds":unavailable,"allocated_seconds":allocated,
            "rotations":cascade.cycles,"interrupted_cycles":interruptions,
            "ignored_no_heat_cycles":cascade.ignored_no_heat_cycles,
            "prediction_withheld_target_wh":withheld,
            "stability_withheld_target_wh":gate_withheld,
            "stability_budget_limited_seconds":gate_seconds,
            "upward_inhibited_seconds":blocked_upward,
            "unqualified_command_increase_seconds":unqualified_increases,
            "modeled_target_starts":target_starts,
            "reported_net_import_seconds":import_reports,
            "nonzero_target_on_reported_import_seconds":import_nonzero_targets,
            "nonzero_command_on_reported_import_seconds":import_nonzero_levels,
            "target_budget_exceeded_seconds":budget_exceeded,
            "nonzero_command_at_zero_usable_budget_seconds":zero_budget_nonzero_levels,
            "min_used_up_rate_pp_s":min(rates,default=None),"max_used_up_rate_pp_s":max(rates,default=None),
            **({"adaptive_confirmation":gate.diagnostics()} if gate is not None and hasattr(gate,"diagnostics") else {})}


def aggregate(rows):
    return {k:(max((r[k] for r in rows),default=0.) if k.startswith("peak_") else sum(r[k] for r in rows))
            for k in ("modeled_usable_capture_wh","modeled_extra_import_wh","modeled_heat_wh",
                      "modeled_reserve_consumption_wh","peak_modeled_extra_import_w",
                      "seconds_modeled_extra_import_above_1w","covered_seconds")}


def rounded(row):
    return {k:round(v,5) if isinstance(v,float) else v for k,v in row.items()}


def optimize(config,reserve,opts,extra_cases=(),history_status="no_previous_search"):
    cases=synthetic_cases(config,reserve)+list(extra_cases)
    results={}
    for params in CANDIDATES:
        rows={c.name:run_trial(c,config,reserve,opts.hold_s,params) for c in cases}
        results[params.name]={"parameters":dict(horizon_s=params.horizon_s,
                min_up_pp_s=params.min_up_pp_s,max_up_pp_s=params.max_up_pp_s),
            "cases":rows,
            "tuning":aggregate([rows[c.name] for c in cases if c.role=="tuning"]),
            "validation":aggregate([rows[c.name] for c in cases if c.role=="validation" and c.source=="synthetic"]),
            "historical_real":aggregate([rows[c.name] for c in cases if c.source=="historical_real"]),
            "synthetic_history_overlay":aggregate([rows[c.name] for c in cases if c.source=="synthetic_history_overlay"])}
    base=results[BASELINE.name]
    baseline_capture=base["tuning"]["modeled_usable_capture_wh"]
    for row in results.values():
        for group in ("tuning","validation","historical_real","synthetic_history_overlay"):
            b=base[group]["modeled_usable_capture_wh"]
            row[group]["capture_retention_pct"]=100*row[group]["modeled_usable_capture_wh"]/b if b>0 else None
    choices={}
    for threshold in (90,95,98,100):
        eligible=[name for name,r in results.items() if r["tuning"]["modeled_usable_capture_wh"]+1e-9>=baseline_capture*threshold/100]
        choices[str(threshold)]=min(eligible,key=lambda name:(
            results[name]["tuning"]["modeled_extra_import_wh"],
            results[name]["tuning"]["peak_modeled_extra_import_w"],
            -results[name]["tuning"]["modeled_usable_capture_wh"],name))
    selected=choices["95"]
    def validation_flags(name):
        return [c.name for c in cases if c.role=="validation" and
                (results[name]["cases"][c.name]["modeled_extra_import_wh"]>
                 base["cases"][c.name]["modeled_extra_import_wh"]+1e-8
                 or results[name]["cases"][c.name]["peak_modeled_extra_import_w"]>
                 base["cases"][c.name]["peak_modeled_extra_import_w"]+1e-8)]
    def compact_row(r):
        return {k:rounded(r[k]) for k in ("parameters","tuning","validation","historical_real","synthetic_history_overlay")}
    metadata={c.name:{"role":c.role,"source":c.source,"period_s":c.period,"delay_s":c.delay,
                     "model_scenario":c.scenario,**reference_metrics(c.ref,reserve)} for c in cases}
    real=[m for m in metadata.values() if m["source"]=="historical_real" and m["delay_s"]==0]
    real_usable=sum(m["above_current_reserve_seconds"] for m in real)
    return {"schema":1,"status":"completed" if real_usable and all(m["excluded_seconds"]==0 for m in real) else "limited",
            "mode":MODE,"diagnostic_only":True,"eligible_for_live_control":False,"eligible_for_live_curve":False,
            "summary":{"reserve_w":reserve,"virtual_caps_w":list(config.caps),"hold_s":opts.hold_s,
                "candidate_count":len(CANDIDATES),"baseline":BASELINE.name,
                "selection":"tuning only: minimum additional import Wh, then peak W, then higher capture",
                "capture_retention_thresholds_pct":[90,95,98,100],"options_by_retention":choices,
                "illustrative_selection_95_pct":selected,"selected_parameters":results[selected]["parameters"],
                "baseline_metrics":compact_row(base),"selected_metrics":compact_row(results[selected]),
                "validation_cases_with_higher_import_or_peak":validation_flags(selected),
                "history_status":history_status,"real_validation_usable_seconds":real_usable,
                "case_count":len(cases),"automatic_application":False},
            "cases":metadata,"candidates":{n:{**compact_row(r),"cases":{k:rounded(v) for k,v in r["cases"].items()},
                                            "validation_cases_with_higher_import_or_peak":validation_flags(n)}
                                            for n,r in results.items()},
            "assumptions":["all candidates start at L1, identical frozen reserve, fictional plant and common reference",
                "historical hold is an assumption, not live report evidence; unknown intervals excluded",
                "downward prediction uses available samples only; no prediction of abrupt unseen loss",
                "95 percent tuning retention is an illustrative comparison, not an accepted operating limit",
                "historical overlays are fictional PV and directional patterns are not measured net exchange",
                "no recommendation asserted for real operation; no automatic parameter application"]}


def prior_search(db):
    """Only inspect the latest existing search report; no data changes."""
    with db.connect(db.observer) as con:
        row=con.execute("SELECT details_json FROM observer_runs WHERE event_type=? ORDER BY id DESC LIMIT 1",
                        (SEARCH_EVENT,)).fetchone()
    return json.loads(row[0]).get("summary") if row else None


async def history_cases(hass, config, opts, previous, is_closing=lambda:False):
    """Re-query at most two prior selected UTC hours with current sensors."""
    if not previous:
        return [],"no_previous_search"
    cases=[]
    errors=[]
    for label,key,basis in (
        ("real","best_real_window","paired_net" if config.import_entity else "configured_single_signal"),
        ("overlay","synthetic_selected_window",previous.get("synthetic_basis"))):
        window=previous.get(key)
        if not window:
            continue
        try:
            begin=int(datetime.fromisoformat(window["period_start_utc"]).timestamp())
            end=int(datetime.fromisoformat(window["period_end_utc"]).timestamp())
            if end-begin!=3600:
                raise ValueError("not a complete hour")
            cfg=config
            if basis in ("paired_net","configured_single_signal"):
                rows=await recorder_records(hass,config.grid_entity,begin,end,is_closing)
                imports=await recorder_records(hass,config.import_entity,begin,end,is_closing) if config.import_entity else None
            elif label=="overlay" and basis in ("export_pattern_only","import_pattern_only") and config.import_entity:
                entity=config.import_entity if basis=="import_pattern_only" else config.grid_entity
                raw=await recorder_records(hass,entity,begin,end,is_closing)
                rows=[(ts,v,u) if (x:=export_value(v,u,"export_positive")) is not None and x>=0
                      else (ts,"unavailable",u) for ts,v,u in raw]
                cfg=replace(config,import_entity="",sign="export_negative" if basis=="import_pattern_only" else "export_positive")
                imports=None
            else:
                raise ValueError("incompatible reference basis")
            ref=await hass.async_add_executor_job(build_reference,rows,begin,end,cfg,opts,imports)
            if not any(f.net is not None for f in ref.frames):
                errors.append(label+":no_covered_reference")
                continue
            profiles=[("recorded",ref,"historical_real")] if label=="real" else [
                (p,overlay(ref,p,config.caps,basis),"synthetic_history_overlay") for p in ("smooth","cloud_steps")]
            for profile,r,source in profiles:
                for period,delay in ((1,0),(2,4)):
                    cases.append(Case(f"{label}_{profile}_{delay}s","validation",source,r,period,delay))
        except (HistoryError,ValueError,TypeError,KeyError,OverflowError) as exc:
            if is_closing():
                raise HistoryError("history_cancelled") from exc
            errors.append(label+":"+type(exc).__name__)
    return cases,("partial:"+",".join(errors) if errors else "available" if cases else "no_selected_windows")
