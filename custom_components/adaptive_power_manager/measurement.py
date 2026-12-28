"""Empirical adaptive measurement windows, independent of actuator/safety code.

A short window is a candidate for stable measurement, not a safety limit or
proof of long-term stability. References compare a frozen early prefix against
a full window at the same setpoint. No hardware-specific setpoint bands.
"""
from __future__ import annotations

import math
from statistics import median
from .const import PHASES
from .calibration_core import stable

MIN_WINDOW_S=15
MIN_VECTORS=10
MAX_SHORT_GAP_S=3
FULL_WINDOW_S=60
FULL_SPREAD_W=20
MAX_POINT_S=180
MAX_ACCEPTED_GAP_S=10
REFERENCE_SHORT_INTERVAL=4
REQUIRED=("slp","ilp","wp","ap","vp")


def normalized(row):
    return row["wp"]*(230/row["vp"])**2


def early_assessment(rows,error_w):
    """Use the entire observed prefix, not a cherry-picked quiet subwindow."""
    spread_limit=min(FULL_SPREAD_W,error_w/2)
    trend_limit=min(FULL_SPREAD_W/3,error_w/4)
    out={"eligible":False,"spread_limit_w":spread_limit,"trend_limit_w":trend_limit}
    if len(rows)<MIN_VECTORS or rows[-1]["t"]-rows[0]["t"]<MIN_WINDOW_S:
        return out
    try:
        # Distinct source reports, not simply repeated HA state reads.
        for a,b in zip(rows,rows[1:]):
            if not 0<b["t"]-a["t"]<=MAX_SHORT_GAP_S or any(
                    b["reports"][k]<=a["reports"][k] for k in REQUIRED):
                return out
        power=[normalized(r) for r in rows]
        current=[r["ap"] for r in rows]
        feedback=[r["ilp"] for r in rows]
        if not all(math.isfinite(v) for v in power+current+feedback):
            return out
        third=max(1,len(rows)//3)
        trend=abs(median(power[-third:])-median(power[:third]))
        # Compare separate parts of the prefix to catch residual ramps.
        drift_a=abs(median(current[-third:])-median(current[:third]))
        drift_ilp=abs(median(feedback[-third:])-median(feedback[:third]))
        spread=max(power)-min(power)
        eligible=(stable(rows,MIN_WINDOW_S,MIN_VECTORS,spread_limit)
                  and trend<=trend_limit and drift_a<=.05 and drift_ilp<=.02)
        out.update(eligible=eligible,normalized_median_w=median(power),
                   spread_w=spread,trend_w=trend,current_median_a=median(current),
                   current_trend_a=drift_a,feedback_median=median(feedback),
                   feedback_trend=drift_ilp,duration_s=rows[-1]["t"]-rows[0]["t"],count=len(rows))
    except (ValueError,TypeError,KeyError,ZeroDivisionError,OverflowError):
        pass
    return out


class MeasurementTiming:
    """Per-run independent phase history; record only persisted measurements."""
    def __init__(self,error_w,enabled=True):
        if not math.isfinite(error_w) or error_w<=0:
            raise ValueError("Invalid measurement tolerance")
        self.error_w=float(error_w)
        self.enabled=bool(enabled)
        self.phases={p:dict(points=0,short=0,full=0,references=0,reference_passed=0,
                            reference_failed=0,reference_not_eligible=0,short_since_reference=0,
                            validated=False,backoff=False,suspect_short_points=0,stage=None,
                            current_seen=False,power_seen=False,measurement_seconds=0.,
                            accepted_window_seconds=0.,extended_points=0,discarded_vectors=0,
                            max_reference_error_w=None) for p in PHASES}

    def begin(self,target,boundary=False):
        q=self.phases[target.phase]
        if not self.enabled:reason="fixed_mode"
        elif q["backoff"]:reason="phase_backoff"
        elif q["points"]==0:reason="first_phase_point"
        elif target.stage!=q["stage"]:reason="stage_change"
        elif boundary:reason="stage_boundary"
        elif not q["validated"]:reason="validation_required"
        elif q["short_since_reference"]>=REFERENCE_SHORT_INTERVAL:reason="periodic_reference"
        else:reason=None
        return WindowPlan(self.error_w,reason,q["current_seen"],q["power_seen"])

    def record(self,target,meta):
        q=self.phases[target.phase]
        q["points"]+=1
        q["stage"]=target.stage
        q["measurement_seconds"]+=meta.get("acquisition_duration_s",meta["duration_s"])
        q["accepted_window_seconds"]+=meta["duration_s"]
        q["extended_points"]+=int(meta.get("discarded_vectors",0)>0)
        q["discarded_vectors"]+=meta.get("discarded_vectors",0)
        q["current_seen"] |= meta["current_seen"]
        q["power_seen"] |= meta["power_seen"]
        if meta["decision"]=="short":
            q["short"]+=1;q["short_since_reference"]+=1
            return
        q["full"]+=1
        if not self.enabled or q["backoff"]:
            return
        q["references"]+=1;q["short_since_reference"]=0
        result=meta["reference_result"]
        err=meta.get("reference_error_w")
        if err is not None:
            old=q["max_reference_error_w"]
            q["max_reference_error_w"]=err if old is None else max(old,err)
        if result=="passed":
            q["reference_passed"]+=1;q["validated"]=True
        elif result=="failed":
            # Never silently replace the active curve after a failed temporal
            # reference with earlier shortened points. Keep all raw evidence.
            q["reference_failed"]+=1;q["validated"]=False;q["backoff"]=True
            q["suspect_short_points"]=q["short"]
        else:
            q["reference_not_eligible"]+=1;q["validated"]=False

    def details(self):
        points=sum(q["points"] for q in self.phases.values())
        seconds=sum(q["measurement_seconds"] for q in self.phases.values())
        suspect=sum(q["suspect_short_points"] for q in self.phases.values())
        return {"enabled":self.enabled,"minimum_window_s":MIN_WINDOW_S,
                "minimum_vectors":MIN_VECTORS,"maximum_short_gap_s":MAX_SHORT_GAP_S,
                "full_window_s":FULL_WINDOW_S,"maximum_point_s":MAX_POINT_S,
                "extended_points":sum(q["extended_points"] for q in self.phases.values()),
                "discarded_vectors":sum(q["discarded_vectors"] for q in self.phases.values()),
                "accepted_window_seconds":sum(q["accepted_window_seconds"] for q in self.phases.values()),"reference_after_short_points":REFERENCE_SHORT_INTERVAL,
                "reference_error_limit_w":min(FULL_SPREAD_W/3,self.error_w/4),
                "short_points":sum(q["short"] for q in self.phases.values()),
                "full_points":sum(q["full"] for q in self.phases.values()),
                "measurement_seconds":seconds,"fixed_baseline_seconds":points*FULL_WINDOW_S,
                "saved_measurement_seconds":points*FULL_WINDOW_S-seconds,
                "suspect_short_points":suspect,
                "status":"limited" if suspect else "no_detected_failure",
                "phases":{str(p):dict(q) for p,q in self.phases.items()}}

    def combined_quality(self,base):
        # A temporal validation failure affects curve eligibility, not the
        # measurement/observer safety limits or the requested interpolation test.
        quality=dict(base)
        quality["measurement_timing"]=self.details()
        phases={k:dict(v) for k,v in base["phases"].items()}
        for p,q in self.phases.items():
            phases[str(p)]["suspect_short_points"]=q["suspect_short_points"]
            if q["suspect_short_points"] and phases[str(p)]["status"]=="checked":
                phases[str(p)]["status"]="limited"
        quality["phases"]=phases
        if quality["status"]=="checked" and any(q["suspect_short_points"] for q in self.phases.values()):
            quality["status"]="limited"
        return quality


class WindowPlan:
    def __init__(self,error_w,reason,current_seen,power_seen):
        self.error_w=error_w
        self.reason=reason
        self.current_seen=current_seen
        self.power_seen=power_seen
        self.observed_current=False
        self.observed_power=False
        self.candidate=None

    def consider(self,rows):
        """Called only for newly accepted reports; freeze earliest candidate."""
        r=rows[-1]
        self.observed_current |= abs(r["ap"])>.02
        self.observed_power |= abs(r["wp"])>=1
        if self.reason is None:
            if self.observed_power and not self.power_seen:
                self.reason="first_measured_power"
            elif self.observed_current and not self.current_seen:
                self.reason="first_measured_current"
        if self.candidate is None and rows[-1]["t"]-rows[0]["t"]<FULL_WINDOW_S:
            assessment=early_assessment(rows,self.error_w)
            if assessment["eligible"]:
                self.candidate=assessment
        # An early candidate that later becomes a reference stays frozen.
        return (self.reason is None and self.candidate is not None
                and early_assessment(rows,self.error_w)["eligible"])

    def finish(self,rows):
        duration=rows[-1]["t"]-rows[0]["t"]
        short=duration<FULL_WINDOW_S
        if short and (self.reason is not None or not early_assessment(rows,self.error_w)["eligible"]):
            raise ValueError("Short measurement without verified stability")
        meta=dict(decision="short" if short else "full",
                  reason="stable_prefix" if short else self.reason or "early_stability_not_reached",
                  duration_s=duration,count=len(rows),current_seen=self.observed_current,
                  power_seen=self.observed_power,early_candidate=self.candidate,
                  reference_result="not_applicable",reference_error_w=None,
                  reference_error_limit_w=min(FULL_SPREAD_W/3,self.error_w/4))
        if not short and self.reason not in ("fixed_mode","phase_backoff"):
            if self.candidate is None:
                meta["reference_result"]="not_eligible"
            else:
                err=abs(median(normalized(r) for r in rows)-self.candidate["normalized_median_w"])
                drift_a=abs(median(r["ap"] for r in rows)-self.candidate["current_median_a"])
                drift_ilp=abs(median(r["ilp"] for r in rows)-self.candidate["feedback_median"])
                passed=err<=meta["reference_error_limit_w"] and drift_a<=.05 and drift_ilp<=.02
                meta.update(reference_result="passed" if passed else "failed",
                            reference_error_w=err,reference_current_error_a=drift_a,
                            reference_feedback_error=drift_ilp)
        return meta


def full_assessment(rows):
    """Explain precisely which unchanged full-window criteria are satisfied."""
    if not rows:
        return {"eligible":False,"count":0}
    power=[normalized(r) for r in rows]
    half=len(rows)//2
    duration=rows[-1]["t"]-rows[0]["t"]
    gaps=[b["t"]-a["t"] for a,b in zip(rows,rows[1:])]
    spread=max(power)-min(power)
    trend=abs(median(power[:half])-median(power[half:])) if half else None
    current=max(r["ap"] for r in rows)-min(r["ap"] for r in rows)
    feedback=max(r["ilp"] for r in rows)-min(r["ilp"] for r in rows)
    return dict(eligible=stable(rows,FULL_WINDOW_S,7,FULL_SPREAD_W)
                and all(0<g<=MAX_ACCEPTED_GAP_S for g in gaps),
                count=len(rows),duration_s=duration,power_min_w=min(power),power_max_w=max(power),
                power_spread_w=spread,power_spread_limit_w=FULL_SPREAD_W,
                power_half_median_delta_w=trend,power_half_median_limit_w=FULL_SPREAD_W/3,
                current_spread_a=current,current_spread_limit_a=.15,
                feedback_spread=feedback,feedback_spread_limit=.02,
                max_gap_s=max(gaps,default=0))


class Acquisition:
    """Keep every fresh post-settle vector. Short windows use only the initial
    prefix; if the full prefix is unstable, require a complete stable rolling
    60-second window. Caller enforces the monotonic command deadline and guards.
    """
    def __init__(self,window=None):
        self.window=window
        self.rows=[]
        self.monotonic=[]
        self.selected=None
        self.start_index=None
        self.last_assessment=None

    def add(self,row,mono):
        self.rows.append(row)
        self.monotonic.append(mono)
        rows=self.rows
        elapsed=mono-self.monotonic[0]
        if self.window is not None:
            can_shorten=self.window.consider(rows)
            if (can_shorten and elapsed>=MIN_WINDOW_S
                    and rows[-1]["t"]-rows[0]["t"]<FULL_WINDOW_S):
                self.start_index=0
                self.selected=list(rows)
                return True
        if elapsed<FULL_WINDOW_S or rows[-1]["t"]-rows[0]["t"]<FULL_WINDOW_S:
            return False
        # Latest possible start still providing a full 60 s on both clocks.
        start=0
        while (start+1<len(rows)
                and mono-self.monotonic[start+1]>=FULL_WINDOW_S
                and row["t"]-rows[start+1]["t"]>=FULL_WINDOW_S):
            start+=1
        candidate=rows[start:]
        self.last_assessment=full_assessment(candidate)
        if self.last_assessment["eligible"]:
            self.start_index=start
            self.selected=candidate
            return True
        return False

    def diagnostics(self):
        return dict(acquired_vectors=len(self.rows),
                    acquisition_duration_s=self.rows[-1]["t"]-self.rows[0]["t"] if self.rows else 0,
                    last_full_window=self.last_assessment,
                    maximum_point_s=MAX_POINT_S)

    def metadata(self):
        if self.selected is None or self.window is None:
            raise ValueError("No selected measurement")
        meta=self.window.finish(self.selected)
        meta.update(acquisition_duration_s=self.rows[-1]["t"]-self.rows[0]["t"],
                    discarded_vectors=self.start_index,
                    additional_settle_s=self.monotonic[self.start_index]-self.monotonic[0],
                    accepted_start_index=self.start_index,
                    selection="extended_full_window" if self.start_index else "initial_window",
                    full_assessment=self.last_assessment)
        return meta
