"""Bounded read-only historical search and separately labelled PV stress overlays."""
from dataclasses import replace
import math
from .grid_history import (Reference, build_reference, reference_metrics, replay_reference,
                           recorder_records, HistoryError, COMMIT_MARGIN_S, utc)

EVENT="historical_grid_search"
WINDOW_S=3600
DAY_S=86400
PROFILES=("smooth","cloud_steps")


def partition(records,start,end):
    buckets=[[] for _ in range((end-start)//WINDOW_S)]
    for row in records:
        ts=row[0]
        if start<=ts<end:
            buckets[int((ts-start)//WINDOW_S)].append(row)
    return buckets


def day_candidates(rows,imports,start,end,config,opts,reserve):
    """Rank complete UTC-hour blocks. Each starts from its own recorded states,
    not an artificial preceding state. Only retain the best references.
    """
    a=partition(rows,start,end)
    b=partition(imports or [],start,end)
    summaries=[]
    best_real=best_synthetic=None
    for i,rec in enumerate(a):
        begin=start+i*WINDOW_S
        ref=build_reference(rec,begin,begin+WINDOW_S,config,opts,b[i] if config.import_entity else None)
        m=reference_metrics(ref,reserve)
        rank=(m["reference_usable_surplus_wh"],m["above_current_reserve_seconds"],m["covered_seconds"],begin)
        summaries.append(m)
        if m["covered_seconds"] and (best_real is None or rank>best_real[0]):
            best_real=(rank,ref,m)
        # For a synthetic stress pattern prefer more recorded reference time.
        # If paired data are sparse, a direction-only pattern can still be
        # used as explicitly fictional net reference, never a real replay.
        alternatives=[("paired_net" if config.import_entity else "configured_single_signal",ref,m)]
        if config.import_entity:
            for basis,records,sign in (("export_pattern_only",rec,"export_positive"),
                                      ("import_pattern_only",b[i],"export_negative")):
                # Reject negative directional records before replaying a signed
                # pattern; raw components must be finite nonnegative magnitudes.
                from .grid_history import export_value
                valid_records=[(ts,raw,unit) if (value:=export_value(raw,unit,"export_positive")) is not None
                               and value>=0 else (ts,"unavailable",unit)
                               for ts,raw,unit in records]
                single=replace(config,import_entity="",sign=sign)
                candidate=build_reference(valid_records,begin,begin+WINDOW_S,single,opts)
                cm=reference_metrics(candidate,reserve)
                alternatives.append((basis,candidate,cm))
        for basis,candidate,cm in alternatives:
            score=(cm["covered_seconds"],basis=="paired_net",begin)
            if cm["covered_seconds"] and (best_synthetic is None or score>best_synthetic[0]):
                best_synthetic=(score,candidate,cm,basis)
    return summaries,best_real,best_synthetic


def overlay(ref,profile,caps,basis):
    """Fictitious added PV on a historical pattern. No gap filling; preserve
    original age, segment and report-advancement evidence. A direction-only
    fallback is a synthetic assumption, not measured net exchange.
    """
    if profile not in PROFILES:
        raise ValueError("unknown synthetic PV profile")
    amplitude=sum(caps)
    duration=ref.end-ref.start
    output=[]
    for f in ref.frames:
        if f.net is None:
            output.append(f)
            continue
        x=(f.t-ref.start)/max(1,duration-1)
        smooth=amplitude*max(0.,math.sin(math.pi*x))
        if profile=="cloud_steps":
            # Repeatable abrupt irradiance changes, not actual weather data.
            factors=(1.,.18,.92,.35,1.,.08,.75,1.)
            smooth*=factors[min(len(factors)-1,int(x*len(factors)))]
        output.append(replace(f,net=f.net+smooth,historical_net=f.net,fictional_pv_w=smooth))
    meta=dict(ref.metadata,synthetic_basis=basis)
    return Reference(ref.start,ref.end,output,meta)


def compact(report):
    if report is None:
        return None
    s=report["summary"]
    metrics=("modeled_usable_capture_wh","modeled_extra_import_wh",
             "peak_modeled_extra_import_w","seconds_modeled_extra_import_above_1w",
             "rotations","ignored_no_heat_cycles")
    return {"mode":report["mode"],"status":report["status"],"coverage_pct":s["coverage_pct"],
            "covered_seconds":s["covered_seconds"],"max_reference_export_w":s["max_reference_export_w"],
            "reference_usable_surplus_wh":s["reference_usable_surplus_wh"],
            "reference_net_import_wh":s["reference_net_import_wh"],
            "baseline":{k:s["variants"]["baseline"][k] for k in metrics},
            "fast":{k:s["variants"]["fast"][k] for k in metrics},
            "fast_delayed":{k:s["variants"]["fast_delayed"][k] for k in metrics},
            "comparison":s["comparison"]}


def finish_search(summaries,best_real,best_synthetic,config,opts,reserve,start,end):
    top=sorted(summaries,key=lambda m:(m["reference_usable_surplus_wh"],m["above_current_reserve_seconds"],
               m["covered_seconds"],m["period_start_utc"]),reverse=True)
    real=replay_reference(best_real[1],config,reserve,opts) if best_real else None
    synthetic={}
    basis=None
    if best_synthetic:
        _,reference,selected,basis=best_synthetic
        for profile in PROFILES:
            stress=overlay(reference,profile,config.caps,basis)
            params={"name":profile,"addition_peak_parameter_w":sum(config.caps),
                    "basis":basis,"is_actual_pv_measurement":False}
            synthetic[profile]=replay_reference(stress,config,reserve,opts,synthetic_profile=params)
    status=("no_data" if not real and not synthetic else
            "completed" if real and real["status"]=="completed" else "limited")
    return {"schema":1,"status":status,"mode":"historical_grid_search","diagnostic_only":True,
            "eligible_for_live_control":False,"eligible_for_live_curve":False,
            "summary":{"scan_start_utc":utc(start).isoformat(),"scan_end_utc":utc(end).isoformat(),
                "scan_days":opts.scan_days,"window_seconds":WINDOW_S,"windows_scanned":len(summaries),
                "windows_with_covered_reference":sum(m["covered_seconds"]>0 for m in summaries),
                "windows_with_usable_surplus":sum(m["above_current_reserve_seconds"]>0 for m in summaries),
                "current_reserve_w":reserve,"max_assumed_hold_s":opts.hold_s,
                "ranking":"covered usable surplus Wh, above-reserve seconds, coverage, latest start",
                "grid_source_mode":"split_export_import" if config.import_entity else "single_signed",
                "best_real_window":best_real[2] if best_real else None,
                "real_replay":compact(real),"top_five_real_windows":top[:5],
                "synthetic_basis":basis,"synthetic_selected_window":best_synthetic[2] if best_synthetic else None,
                "synthetic_profiles":{k:compact(v) for k,v in synthetic.items()}},
            "historical_replay":real,"synthetic_replays":synthetic,
            "assumptions":["hourly windows ranked on recorded covered net reference, never extrapolated energy",
                         "fictional extra PV added to a historical pattern, not a reconstruction of generation",
                         "direction-only pattern fallback is not the measured signed grid exchange; no real results inferred",
                         "all unknown intervals remain unknown, no safety or real-control eligibility"]}


async def search_history(hass,config,opts,reserve,now,is_closing=lambda:False,progress=lambda done,total:None):
    """Search the selected number of complete UTC days ending at a complete
    hour (offset supported). Six-hour Recorder queries limit per-call work;
    only one day's records and two best windows retained, all CPU work off-loop.
    """
    end=(math.floor(now)-COMMIT_MARGIN_S-opts.offset_hours*3600)//WINDOW_S*WINDOW_S
    start=end-opts.scan_days*DAY_S
    summaries=[]
    best_real=best_synthetic=None
    for day in range(start,end,DAY_S):
        if is_closing():
            raise HistoryError("history_cancelled")
        rows=await recorder_records(hass,config.grid_entity,day,day+DAY_S,is_closing,21600)
        imp=(await recorder_records(hass,config.import_entity,day,day+DAY_S,is_closing,21600)
             if config.import_entity else None)
        ms,real,synthetic=await hass.async_add_executor_job(
            day_candidates,rows,imp,day,day+DAY_S,config,opts,reserve)
        summaries.extend(ms)
        if real and (best_real is None or real[0]>best_real[0]):
            best_real=real
        if synthetic and (best_synthetic is None or synthetic[0]>best_synthetic[0]):
            best_synthetic=synthetic
        progress(len(summaries),opts.scan_days*24)
    if is_closing():
        raise HistoryError("history_cancelled")
    return await hass.async_add_executor_job(finish_search,summaries,best_real,best_synthetic,
                                             config,opts,reserve,start,end)
