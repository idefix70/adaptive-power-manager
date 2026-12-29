"""Offline empirical time-dependent power characterization.

No actuator, runtime control, live curve publication or safety decisions.
Historical and synthetic results are separate diagnostics, not a controller model.
"""
from collections import defaultdict
from contextlib import closing
from datetime import datetime
import json
import math
from pathlib import Path
import sqlite3
from statistics import median, linear_regression

from .const import PHASES
from .calibration import synthetic_phase_sample
from .measurement import full_assessment, FULL_WINDOW_S

EVENTS = {"history": "historical_drift_analysis", "simulation": "virtual_drift_analysis"}
STATES = ("idle", "running", "completed", "limited", "no_data", "failed")
BIN_S = 30
MAX_AGE_S = 600
MAX_ATTEMPTS = 512
MAX_OBSERVER_ROWS = 20000
MAX_GAP_S = 10
KEYS = ("slp", "ilp", "wp", "ap", "vp")


def _number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _round(x):
    return round(x, 2) if _number(x) else None


def _timestamp(s):
    try:
        dt = datetime.fromisoformat(s)
        return dt.timestamp() if dt.tzinfo is not None else None
    except (TypeError, ValueError, OverflowError):
        return None


def _read_only(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1)


def _json(raw, kind):
    try:
        data = json.loads(raw)
        return data if isinstance(data, kind) else None
    except (ValueError, TypeError):
        return None


def _valid(row, target, mode):
    if not isinstance(row, dict) or row.get("mode") != mode:
        return None
    if not all(_number(row.get(k)) for k in ("t", *KEYS)):
        return None
    if not 0 <= target <= 100 or not all(0 <= row[k] <= 100 for k in ("slp", "ilp")):
        return None
    if abs(row["slp"]-target) > .010001 or abs(row["ilp"]-target) > .050001:
        return None
    if row["wp"] < 0 or row["ap"] < 0 or row["vp"] <= 0:
        return None
    reports = row.get("reports")
    if not isinstance(reports, dict) or not all(_number(reports.get(k)) for k in KEYS):
        return None
    stamps = tuple(reports[k] for k in KEYS)
    if max(stamps)-min(stamps) > 2 or any(not -2 <= row["t"]-s <= 10 for s in stamps):
        return None
    try:
        norm = row["wp"]*(230/row["vp"])**2
    except (OverflowError, ZeroDivisionError):
        return None
    if not _number(norm):
        return None
    return dict(row, normalized=norm, stamps=stamps)


def _parts(rows, target, mode):
    """Do not bridge gaps, invalid data, repeated report clocks or discontinuities."""
    part=[]
    for row in rows:
        v=_valid(row,target,mode)
        if v is None:
            if part:
                yield part
                part=[]
            continue
        if part:
            old=part[-1]
            if not (0 < v["t"]-old["t"] <= MAX_GAP_S and
                    all(a>b for a,b in zip(v["stamps"],old["stamps"])) and
                    abs(v["slp"]-part[0]["slp"]) < .009999 and
                    abs(v["ilp"]-part[0]["ilp"]) < .009999):
                yield part
                part=[]
        part.append(v)
    if part:
        yield part


def _describe(part, meta, command):
    start,end=part[0]["t"],part[-1]["t"]
    # Legacy accepted windows do not necessarily start at the actual command.
    anchored=_number(command) and command <= start
    origin=command if anchored else start
    basis="command" if anchored else "first_vector"
    bins=defaultdict(list)
    for r in part:
        age=r["t"]-origin
        if 0 <= age < MAX_AGE_S:
            bins[int(age//BIN_S)*BIN_S].append(r)
    cells=[]
    for age,q in sorted(bins.items()):
        if len(q)<3:
            continue
        norm=[r["normalized"] for r in q]
        cells.append({"age_start_s":age,"age_end_s":age+BIN_S,"vectors":len(q),
                      "first_age_s":_round(q[0]["t"]-origin),"last_age_s":_round(q[-1]["t"]-origin),
                      "median_wp_w":_round(median(r["wp"] for r in q)),
                      "median_wp_230v_w":_round(median(norm)),
                      "min_wp_230v_w":_round(min(norm)),"max_wp_230v_w":_round(max(norm))})
    raw_slope=norm_slope=None
    duration=end-start
    if len(part)>=10 and duration>=30:
        times=[(r["t"]-start)/60 for r in part]
        raw_slope=_round(linear_regression(times,[r["wp"] for r in part]).slope)
        norm_slope=_round(linear_regression(times,[r["normalized"] for r in part]).slope)
    def temp(r,k):
        value=r.get(k)
        report=r.get("thermal_reports",{}).get(k) if isinstance(r.get("thermal_reports"),dict) else None
        # The source already filtered temperature values by its configured age.
        return _round(value) if _number(report) and _number(value) else None
    checks=None
    # Reuse the unchanged descriptive full-window assessment on dense data,
    # never on the sparse, change-triggered observer evidence. No point is
    # accepted/promoted here, and windows beyond the live deadline are offline.
    if meta["source"]!="observer_events" and duration>=FULL_WINDOW_S:
        first_end=next(i for i,r in enumerate(part) if r["t"]-start>=FULL_WINDOW_S)
        last_start=max(i for i,r in enumerate(part) if end-r["t"]>=FULL_WINDOW_S)
        def check(q):
            a=full_assessment(q)
            return {"criteria_met":a["eligible"],"duration_s":_round(a["duration_s"]),
                    "spread_w":_round(a["power_spread_w"]),
                    "median_half_delta_w":_round(a["power_half_median_delta_w"]),
                    "spread_limit_w":a["power_spread_limit_w"],
                    "median_half_delta_limit_w":_round(a["power_half_median_limit_w"])}
        checks={"first_full":check(part[:first_end+1]),"last_full":check(part[last_start:])}
    return dict(meta,age_basis=basis,started_ts=start,ended_ts=end,observed_s=_round(duration),
                first_age_s=_round(start-origin),last_age_s=_round(end-origin),vectors=len(part),
                first_wp_w=part[0]["wp"],last_wp_w=part[-1]["wp"],
                raw_w_per_min=raw_slope,normalized_w_per_min=norm_slope,
                offline_window_checks=checks,
                initial_buffer_bottom_c=temp(part[0],"bottom"),
                final_buffer_bottom_c=temp(part[-1],"bottom"),
                initial_buffer_top_c=temp(part[0],"top"),
                final_buffer_top_c=temp(part[-1],"top"),bins=cells,
                age_bins_truncated=end-origin>=MAX_AGE_S)


def analyze(segments, kind, limits=None):
    """Compare only like provenance and time origin; never fill missing cells."""
    if kind not in EVENTS:
        raise ValueError("Invalid analysis kind")
    results=[]
    skipped=0
    for meta,rows,command in segments:
        mode = {"attempt":"live","legacy_point":"live","observer_events":"observer",
                "synthetic":"simulation"}.get(meta["source"])
        if mode is None or (kind=="simulation") != (mode=="simulation"):
            continue
        parts=list(_parts(rows,meta["target"],mode))
        usable=[q for q in parts if len(q)>=3]
        if not usable:
            skipped+=1
            continue
        # Keep each contiguous part separate. Never pretend a restart is continuous.
        for q in usable:
            results.append(_describe(q,meta,command))
    cells=defaultdict(list)
    for s in results:
        # Keep event-sampled observer, full acquisition, legacy windows and
        # synthetic profiles separate. Do not mix command time and first vector.
        for b in s["bins"]:
            key=(s["phase"],s["target"],s["source"],s["age_basis"],s.get("profile"),b["age_start_s"])
            cells[key].append((s["segment_id"],b["median_wp_230v_w"]))
    grouped=[]
    for (phase,target,source,basis,profile,age),items in sorted(cells.items(),key=lambda x:repr(x[0])):
        # Multiple disjoint fragments of one attempt are not independent repeats.
        repetitions=defaultdict(list)
        for seg,value in items:
            if value is not None:
                repetitions[seg].append(value)
        medians=[median(v) for v in repetitions.values()]
        if not medians:
            continue
        grouped.append({"phase":phase,"target":target,"source":source,"age_basis":basis,
                        "profile":profile,"age_start_s":age,"age_end_s":age+BIN_S,
                        "independent_segments":len(medians),"median_wp_230v_w":_round(median(medians)),
                        "min_segment_median_w":_round(min(medians)),
                        "max_segment_median_w":_round(max(medians))})
    phases={}
    for p in PHASES:
        relevant=[s for s in results if s["phase"]==p]
        slopes=[s for s in relevant if s["normalized_w_per_min"] is not None]
        worst=max(slopes,key=lambda s:abs(s["normalized_w_per_min"]),default=None)
        phases[str(p)]={"segments":len(relevant),"targets":sorted({s["target"] for s in relevant}),
                        "segments_with_trend":len(slopes),
                        "last_full_criteria_not_met":sum(s["offline_window_checks"] is not None and not s["offline_window_checks"]["last_full"]["criteria_met"] for s in relevant),
                        "max_observed_s":max((s["observed_s"] for s in relevant),default=0),
                        "strongest_observed_trend":({k:worst[k] for k in
                           ("target","source","age_basis","normalized_w_per_min","raw_w_per_min",
                            "observed_s","profile") if k in worst} if worst else None)}
    status=("no_data" if not results else "completed" if kind=="simulation" else
            # Observations are descriptive even if every phase has data.
            "limited")
    return {"schema":1,"kind":kind,"status":status,"diagnostic_only":True,
            "eligible_for_live_curve":False,"reference_voltage_v":230,"bin_width_s":BIN_S,
            "summary":{"phases":phases,"segments":len(results),"skipped_segments":skipped,
                       "cells":len(grouped),"limits":limits or {}},
            "segments":results,"age_cells":grouped}


def historical_analysis(calibration_path,observer_path):
    segments=[]
    with closing(_read_only(calibration_path)) as db:
        # Full acquisitions (including rejected attempts), then older accepted
        # windows ONLY where no full attempt has already been saved.
        query="""SELECT a.run_id,a.phase,a.target,a.status,a.details_json,a.raw_json,'attempt',r.started_utc
            FROM calibration_attempts a JOIN calibration_runs r ON r.id=a.run_id
            WHERE r.mode='live' AND r.status!='running'
            UNION ALL
            SELECT p.run_id,p.phase,p.target,'accepted',p.summary_json,p.raw_json,'legacy_point',r.started_utc
            FROM calibration_points p JOIN calibration_runs r ON r.id=p.run_id
            WHERE r.mode='live' AND r.status!='running' AND NOT EXISTS
              (SELECT 1 FROM calibration_attempts a WHERE a.run_id=p.run_id AND a.phase=p.phase AND a.target=p.target)
            ORDER BY 8 DESC,2,3 LIMIT ?"""
        records=db.execute(query,(MAX_ATTEMPTS+1,)).fetchall()
        live_times=[(_timestamp(a),_timestamp(b)) for a,b in db.execute(
            "SELECT started_utc,ended_utc FROM calibration_runs WHERE mode='live'")]
    for run,p,target,status,details,raw,source,_ in records[:MAX_ATTEMPTS]:
        rows=_json(raw,list) or []
        if p not in PHASES or not _number(target):
            continue
        details=_json(details,dict) or {}
        command=details.get("command_t") if source=="attempt" else None
        segments.append((dict(phase=p,target=target,source=source,attempt_status=status,
                              segment_id=f"{run}/{p}/{target}"),rows,command))
    with closing(_read_only(observer_path)) as db:
        events=db.execute("""SELECT phase,details_json FROM phase_samples ORDER BY id DESC LIMIT ?""",
                          (MAX_OBSERVER_ROWS+1,)).fetchall()
    # Observer samples are change-triggered, not periodic. Only analyze
    # segments OUTSIDE live calibration runs, preventing double-counting.
    active={}
    def close(p):
        if p in active:
            target,rows=active.pop(p)
            if rows:
                segments.append((dict(phase=p,target=target,source="observer_events",
                                      attempt_status="observed",segment_id=f"observer/{p}/{rows[0]['t']}"),
                                 rows,None))
    for p,raw in reversed(events[:MAX_OBSERVER_ROWS]):
        if p not in PHASES:
            continue
        r=_json(raw,dict) or {}
        t=r.get("ts");target=r.get("slp")
        if not _number(t) or not _number(target) or target<=0 or any(
                a is not None and a<=t and (b is None or t<=b) for a,b in live_times):
            close(p);continue
        reports=r.get("source_reports")
        if not isinstance(reports,dict):
            close(p);continue
        row=dict(t=t,slp=target,ilp=r.get("ilp"),wp=r.get("wp"),ap=r.get("ap"),vp=r.get("voltage_v"),
                 reports=dict(reports,vp=r.get("voltage_reported")),
                 bottom=r.get("bottom"),top=r.get("top"),
                 thermal_reports={k:r.get(k+"_reported") for k in ("bottom","top")},mode="observer")
        if _valid(row,target,"observer") is None:
            close(p);continue
        if p in active:
            old,prev=active[p]
            if abs(old-target)>=.009999 or t-prev[-1]["t"]>MAX_GAP_S or t<=prev[-1]["t"]:
                close(p)
        if p not in active:
            active[p]=(target,[])
        active[p][1].append(row)
    for p in list(active):
        close(p)
    return analyze(segments,"history",{"attempt_limit":MAX_ATTEMPTS,
        "attempts_truncated":len(records)>MAX_ATTEMPTS,"observer_row_limit":MAX_OBSERVER_ROWS,
        "observer_rows_truncated":len(events)>MAX_OBSERVER_ROWS,"age_bin_limit_s":MAX_AGE_S})


def virtual_analysis():
    """Entirely synthetic example trajectories, not derived from real hardware.

    Every phase, 0 to 100%, two fictitious prior-load conditions, 300 s each.
    Virtual clock and values are independent of HA readings and actuator code.
    """
    segments=[]
    for p in PHASES:
        for target in range(0,101,5):
            for profile in ("initial","preconditioned"):
                rows=[]
                for t in range(15,301):
                    row=synthetic_phase_sample(p,target,t,230+1.5*math.sin(t/27),45,65)
                    # Distinct bounded curves: falling asymptotic, rising
                    # asymptotic, slow decline. Illustrative, not a fitted model.
                    scale=(target/100)**2*(1 if profile=="initial" else .45)
                    response=(-(1-math.exp(-t/90))*.22 if p==1 else
                              (1-math.exp(-t/55))*.15 if p==2 else -min(t/300,1)*.18)
                    factor=1+scale*response
                    row["wp"]*=factor
                    row["ap"]*=math.sqrt(factor)
                    row["thermal_reports"]={"bottom":t,"top":t}
                    rows.append(row)
                segments.append((dict(phase=p,target=target,source="synthetic",profile=profile,
                                      attempt_status="synthetic",segment_id=f"virtual/{p}/{target}/{profile}"),
                                 rows,0))
    return analyze(segments,"simulation",{"synthetic_only":True,"age_bin_limit_s":MAX_AGE_S,
                                           "profiles":["initial","preconditioned"]})
