"""Diagnostic-only replay of Recorder net-power states; no live I/O or curves.

Recorder has state transitions, not every state_reported event. A bounded,
explicit hold assumption is necessary; unknown intervals are not zeroes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
import math
from .cascade import (Cascade, Model, ZERO, BASELINE_RESPONSE, FAST_RESPONSE,
                      MAX_GRID_AGE_S, HEAT_EVIDENCE_W, number, usable_surplus,
                      power_components)

EVENT = "historical_grid_replay"
MAX_HOURS = 24
MAX_OFFSET_HOURS = 8760
MAX_HOLD_S = 60
MAX_RECORDS = 150_000
MAX_ABS_GRID_W = 10_000_000  # numerical work bound, not a physical limit
MAX_RESERVE_W = 100_000  # replay only, not a setting or limit for live/shadow
TRACE_POINTS = 360
COMMIT_MARGIN_S = 60


@dataclass(frozen=True)
class ReplayOptions:
    hours: int = 24
    offset_hours: int = 0
    hold_s: int = MAX_GRID_AGE_S

    @classmethod
    def from_options(cls, options):
        values = []
        for key, default, lo, hi in (
            ("history_hours",24,1,MAX_HOURS),
            ("history_offset_hours",0,0,MAX_OFFSET_HOURS),
            ("history_hold_s",MAX_GRID_AGE_S,1,MAX_HOLD_S),
        ):
            raw=options.get(key,default)
            n=number(raw)
            if isinstance(raw,bool) or n is None or not lo<=n<=hi or n!=int(n):
                raise ValueError("invalid historical replay options")
            values.append(int(n))
        return cls(*values)

    def window(self,now):
        end=math.floor(now)-COMMIT_MARGIN_S-self.offset_hours*3600
        return end-self.hours*3600,end


class HistoryError(Exception):
    """Expected diagnostic failure with a stable, translatable description."""


def utc(ts):
    return datetime.fromtimestamp(ts,timezone.utc)


def export_value(raw,unit,sign):
    """Historical units at the recorded time, never substitute present unit."""
    n=number(raw)
    if (isinstance(raw,bool) or n is None or not isinstance(unit,str)
            or sign not in ("export_positive","export_negative")):
        return None
    scale={"w":1.,"kw":1000.}.get(unit.strip().casefold())
    if scale is None:
        return None
    v=n*scale
    if not math.isfinite(v) or abs(v)>MAX_ABS_GRID_W:
        return None
    return v if sign=="export_positive" else -v


def read_chunk(history,hass,entity,start,end):
    """Recorder worker; raw state history including attribute changes.

    No artificial preceding state at the query start. The adapter queries with
    a one-second overlap to recover exact boundary records; globally deduped.
    """
    states=history.get_significant_states(
        hass,utc(start-1),utc(end),entity_ids=[entity],
        include_start_time_state=False,significant_changes_only=False,
        minimal_response=False,no_attributes=False)
    result=[]
    for state in states.get(entity,()):
        # Full State/LazyState objects, not compressed/minimal dictionaries.
        updated=state.last_updated
        ts=updated.timestamp()
        if math.isfinite(ts) and start<=ts<end:
            result.append((ts,state.state,state.attributes.get("unit_of_measurement")))
            if len(result)>MAX_RECORDS:
                raise HistoryError("history_record_limit")
    return result


async def recorder_records(hass,entity,start,end,is_closing=lambda:False):
    """Lazy HA imports: Recorder can be absent, disabled or unavailable.
    Bounded hourly queries on its executor, calculation on HA's general
    executor. Never read or modify Recorder SQL files directly.
    """
    try:
        from homeassistant.components.recorder import get_instance, history
        recorder=get_instance(hass)
    except (ImportError,KeyError,AttributeError) as exc:
        raise HistoryError("recorder_unavailable") from exc
    rows=[]
    for begin in range(start,end,3600):
        if is_closing():
            raise HistoryError("history_cancelled")
        try:
            chunk=await recorder.async_add_executor_job(
                partial(read_chunk,history,hass,entity,begin,min(begin+3600,end)))
        except HistoryError:
            raise
        except Exception as exc:
            raise HistoryError("recorder_query_failed") from exc
        if len(rows)+len(chunk)>MAX_RECORDS:
            raise HistoryError("history_record_limit")
        rows.extend(chunk)
    return rows


@dataclass
class Variant:
    name: str
    reserve: float
    strategy: str
    period: int
    delay: int
    caps: tuple
    lead: int
    wait: int
    hysteresis: float
    hold_s: int
    model: Model = field(init=False)
    cascade: Cascade = field(init=False)
    energy: dict = field(init=False)
    heat_wh: list = field(default_factory=lambda:[0.]*3)
    peak_import: float = 0.
    peak_import_ts: int | None = None
    peak_reserve: float = 0.
    import_seconds: int = 0
    no_input_seconds: int = 0
    allocated_seconds: int = 0
    rotations: list = field(default_factory=list)
    interrupted_cycles: int = 0

    def __post_init__(self):
        self.model=Model(self.caps,strategy=self.strategy)
        self.cascade=Cascade(lead=self.lead)
        self.energy={k.removesuffix("_w")+"_wh":0. for k in power_components(0.,self.reserve,0.)}

    def gap(self):
        if self.cascade.active:
            self.interrupted_cycles+=1
        self.cascade.interrupt()
        self.model.off()

    def tick(self,t,actual,reported,stamp):
        if reported is None or stamp is None or t-stamp>=self.hold_s:
            self.no_input_seconds+=1
            if self.cascade.active:
                self.interrupted_cycles+=1
            self.cascade.interrupt()
            target,rotated=ZERO,False
        else:
            target,rotated=self.cascade.step(usable_surplus(reported,self.reserve),
                self.caps,stamp,self.model.confirmed_zero(),self.wait,self.hysteresis)
        # Missing delayed input whilst reference is valid: model commands zero,
        # still count its fictional residual power, unlike unknown reference gaps.
        power=self.model.step(target,t)
        self.cascade.record_power(power,self.model.levels)
        if rotated and len(self.rotations)<100:
            self.rotations.append({"ts":t,"next_lead":self.cascade.lead,
                                   "confirmed_peak_model_w":round(self.cascade.last_completed_peak_w,3)})
        self.allocated_seconds+=sum(target)>0
        for i,p in enumerate(power):
            self.heat_wh[i]+=p/3600
        components=power_components(actual,self.reserve,sum(power))
        for k,v in components.items():
            self.energy[k.removesuffix("_w")+"_wh"]+=v/3600
        extra=components["modeled_extra_import_w"]
        if extra>self.peak_import:
            self.peak_import,self.peak_import_ts=extra,t
        self.import_seconds+=extra>HEAT_EVIDENCE_W
        self.peak_reserve=max(self.peak_reserve,components["modeled_reserve_consumption_w"])
        return {"target_w":round(sum(target),2),"modeled_power_w":round(sum(power),2),
                "extra_import_w":round(extra,2),"lead":self.cascade.lead,
                "reported_export_w":reported if reported is not None and stamp is not None and t-stamp<self.hold_s else None}

    def summary(self):
        return {"strategy":self.strategy,"reserve_w":self.reserve,"added_report_period_s":self.period,
                "added_report_delay_s":self.delay,**{k:round(v,5) for k,v in self.energy.items()},
                "modeled_heat_wh_by_phase":[round(v,5) for v in self.heat_wh],
                "peak_modeled_extra_import_w":round(self.peak_import,3),
                "peak_import_ts":self.peak_import_ts,
                "seconds_modeled_extra_import_above_1w":self.import_seconds,
                "peak_modeled_reserve_consumption_w":round(self.peak_reserve,3),
                "unavailable_controller_input_seconds":self.no_input_seconds,
                "allocated_seconds":self.allocated_seconds,
                "rotations":self.cascade.cycles,"ignored_no_heat_cycles":self.cascade.ignored_no_heat_cycles,
                "interrupted_cycles":self.interrupted_cycles,
                "unfinished_cycle":self.cascade.active,"next_lead":self.cascade.lead}


def replay(records,start,end,config,reserve,opts,lead=1):
    """At each integer second use only preceding historical records.

    All variants share the same reference seconds and modeled plant. Holding a
    recorded value is an assumption, not true report freshness. Unknown
    reference gaps interrupt every variant and are excluded from energy;
    nothing is claimed about heat or import during gaps or after the window.
    """
    if (type(start) is not int or type(end) is not int or not 0<end-start<=MAX_HOURS*3600
            or not 1<=opts.hold_s<=MAX_HOLD_S or len(records)>MAX_RECORDS
            or lead not in (1,2,3) or number(reserve) is None or not 0<=reserve<=MAX_RESERVE_W
            or config.sign not in ("export_positive","export_negative")):
        raise ValueError("invalid replay inputs")
    values={}
    invalid_records=0
    duplicate_records=0
    for ts,raw,unit in records:
        if number(ts) is None or not start<=ts<end:
            continue
        if ts in values:
            duplicate_records+=1
        v=export_value(raw,unit,config.sign)
        invalid_records+=v is None
        values[ts]=v
    events=sorted(values.items())
    # No resort to current or live reserve history. All variants use explicitly
    # frozen counterfactual settings, including the zero-reserve comparison.
    high=min(MAX_RESERVE_W,reserve+max(50.,reserve))
    specs=[("baseline",reserve,BASELINE_RESPONSE,1,0),
           ("fast",reserve,FAST_RESPONSE,1,0),
           ("baseline_delayed",reserve,BASELINE_RESPONSE,2,4),
           ("fast_delayed",reserve,FAST_RESPONSE,2,4)]
    if reserve>0:
        specs.append(("fast_zero_reserve",0.,FAST_RESPONSE,1,0))
    if high>reserve:
        specs.append(("fast_higher_reserve",high,FAST_RESPONSE,1,0))
    variants=[Variant(*s,config.caps,lead,config.zero_wait_s,config.hysteresis_w,opts.hold_s) for s in specs]
    # At t, replay recorded history as of t. For the delayed controller,
    # use a separate cursor at the delayed, sampled time; no look-ahead.
    idx=0
    delayed_idx=0
    stamp=delayed_stamp=None
    actual=delayed=None
    valid_seconds=0
    usable_seconds=0
    exact_zero_seconds=0
    positive_seconds=0
    negative_seconds=0
    unknown_seconds=0
    segments=0
    invalid_seconds=0
    gap_seconds=0
    min_grid=max_grid=None
    last_valid=False
    segment_start_stamp=None
    raw_discontinuities=0
    trace=[]
    stride=max(1,math.ceil((end-start)/TRACE_POINTS))
    for t in range(start,end):
        while idx<len(events) and events[idx][0]<=t:
            new_stamp,new_value=events[idx];idx+=1
            if (last_valid and stamp is not None and
                    (new_stamp-stamp>opts.hold_s or actual is None or new_value is None)):
                # Also invalidate cycle evidence for an invalid/sub-second gap
                # between replay ticks, even when the next tick is covered.
                for v in variants:
                    v.gap()
                last_valid=False
                raw_discontinuities+=1
            stamp,actual=new_stamp,new_value
        # Delaying the recorded change stream by 4 s, additionally sampled
        # every 2 s. The evaluator's reference stays identical for all variants.
        delayed_time=start+((t-start-4)//2)*2
        while delayed_idx<len(events) and events[delayed_idx][0]<=delayed_time:
            delayed_stamp,delayed=events[delayed_idx];delayed_idx+=1
        valid=stamp is not None and t-stamp<opts.hold_s and actual is not None
        if not valid:
            unknown_seconds+=1
            if stamp is not None and t-stamp<opts.hold_s and actual is None:
                invalid_seconds+=1
            else:
                gap_seconds+=1
            if last_valid:
                for v in variants:
                    v.gap()
            last_valid=False
            if (t-start)%stride==0:
                trace.append({"ts":t,"reference_export_w":None,"variants":None})
            continue
        if not last_valid:
            segments+=1
            segment_start_stamp=stamp
        last_valid=True
        valid_seconds+=1
        usable_seconds+=actual>reserve
        exact_zero_seconds+=actual==0
        positive_seconds+=actual>0
        negative_seconds+=actual<0
        min_grid=actual if min_grid is None else min(min_grid,actual)
        max_grid=actual if max_grid is None else max(max_grid,actual)
        output={}
        for v in variants:
            value,st=(delayed,delayed_stamp) if v.delay else (actual,stamp)
            # Do not resume a stale held delayed input from before a reference
            # gap. Its report timestamp must fall in the current valid segment.
            if st is None or st<segment_start_stamp:
                value=None
            result=v.tick(t,actual,value,st)
            if (t-start)%stride==0:
                output[v.name]=result
        if (t-start)%stride==0:
            trace.append({"ts":t,"reference_export_w":actual,"reference_record_age_s":round(t-stamp,3),
                          "variants":output})
    results={v.name:v.summary() for v in variants}
    duration=end-start
    status="no_data" if not valid_seconds else "limited" if unknown_seconds or not usable_seconds else "completed"
    reason="no_usable_history" if not valid_seconds else "no_usable_surplus" if not usable_seconds else (
        "incomplete_coverage" if unknown_seconds else None)
    comparison={}
    for name,a,b in (("normal","baseline","fast"),("delayed","baseline_delayed","fast_delayed")):
        comparison[name]={"modeled_extra_import_reduction_wh":round(
            results[a]["modeled_extra_import_wh"]-results[b]["modeled_extra_import_wh"],5),
            "modeled_usable_capture_change_wh":round(
            results[b]["modeled_usable_capture_wh"]-results[a]["modeled_usable_capture_wh"],5)}
    summary={"period_start_utc":utc(start).isoformat(),"period_end_utc":utc(end).isoformat(),
        "requested_seconds":duration,"covered_seconds":valid_seconds,
        "coverage_pct":round(100*valid_seconds/duration,3),"excluded_seconds":unknown_seconds,
        "gap_or_unrecorded_seconds":gap_seconds,"invalid_state_seconds":invalid_seconds,
        "segments":segments,"record_discontinuities":raw_discontinuities,"history_records":len(events),"invalid_records":invalid_records,
        "duplicate_records":duplicate_records,"max_assumed_hold_s":opts.hold_s,
        "reference_positive_seconds":positive_seconds,"reference_negative_seconds":negative_seconds,
        "reference_zero_seconds":exact_zero_seconds,"above_current_reserve_seconds":usable_seconds,
        "min_reference_export_w":min_grid,"max_reference_export_w":max_grid,"current_reserve_w":reserve,
        "initial_virtual_lead":lead,"grid_sign":config.sign,"source":"recorder_full_state_history",
        "virtual_caps_w":list(config.caps),
        "zero_wait_s":config.zero_wait_s,"hysteresis_w":config.hysteresis_w,
        "status_reason":reason,"variants":results,"comparison":comparison}
    return {"schema":1,"status":status,"mode":"historical_grid_replay","diagnostic_only":True,
            "eligible_for_live_control":False,"eligible_for_live_curve":False,"summary":summary,
            "assumptions":["recorded net exchange includes historical household/heater loads",
                "additional fictional heating only; no reconstruction of unrestricted PV generation",
                "one-second causal hold of Recorder states, not proof of actual report freshness",
                "unknown reference seconds and tails outside the window excluded; models reset at gaps",
                "nominal fictional plants; matched reference, frozen settings and no actual thermal model",
                "added delay is a stress assumption, not measured network latency"],
            "trace_interval_s":stride,"trace":trace,
            "rotation_details":{v.name:v.rotations for v in variants}}

