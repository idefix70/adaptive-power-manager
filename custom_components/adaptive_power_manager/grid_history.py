"""Diagnostic-only replay of Recorder net-power states; no live I/O or curves.

Recorder has state transitions, not every state_reported event. A bounded,
explicit hold assumption is necessary; unknown intervals are not zeroes.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
import math
from .grid_source import PairProgress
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
    scan_days: int = 7

    @classmethod
    def from_options(cls, options):
        values = []
        for key, default, lo, hi in (
            ("history_hours",24,1,MAX_HOURS),
            ("history_offset_hours",0,0,MAX_OFFSET_HOURS),
            ("history_hold_s",MAX_GRID_AGE_S,1,MAX_HOLD_S),
            ("history_scan_days",7,1,10),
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


async def recorder_records(hass,entity,start,end,is_closing=lambda:False,chunk_seconds=3600):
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
    for begin in range(start,end,chunk_seconds):
        if is_closing():
            raise HistoryError("history_cancelled")
        try:
            chunk=await recorder.async_add_executor_job(
                partial(read_chunk,history,hass,entity,begin,min(begin+chunk_seconds,end)))
        except HistoryError:
            raise
        except Exception as exc:
            raise HistoryError("recorder_query_failed") from exc
        if len(rows)+len(chunk)>MAX_RECORDS:
            raise HistoryError("history_record_limit")
        rows.extend(chunk)
    return rows


@dataclass(frozen=True,slots=True)
class Frame:
    t: int
    net: float | None
    age_stamp: float | None
    progress_stamp: float | None
    segment: int
    quality: str
    feed_in: float | None
    import_w: float | None
    historical_net: float | None = None
    fictional_pv_w: float = 0.


@dataclass
class Reference:
    start: int
    end: int
    frames: list
    metadata: dict


def normalized_records(records,start,end,sign,nonnegative=False):
    if len(records)>MAX_RECORDS:
        raise ValueError("too many history records")
    values={}
    invalid=duplicates=0
    for ts,raw,unit in records:
        ts=number(ts)
        if ts is None or not start<=ts<end:
            continue
        v=export_value(raw,unit,sign)
        if nonnegative and v is not None and v<0:
            v=None
        invalid+=v is None
        duplicates+=ts in values
        values[ts]=v
    return sorted(values.items()),invalid,duplicates


class ChannelCursor:
    """One historical state stream. Unchanged values aren't fresh reports."""
    def __init__(self,events,hold_s):
        self.events=events
        self.hold_s=hold_s
        self.idx=0
        self.stamp=self.value=None
        self.covered=0

    def at(self,t):
        discontinuity=False
        while self.idx<len(self.events) and self.events[self.idx][0]<=t:
            stamp,value=self.events[self.idx];self.idx+=1
            if self.stamp is not None and (stamp-self.stamp>self.hold_s
                    or self.value is None or value is None):
                discontinuity=True
            self.stamp,self.value=stamp,value
        recent=self.stamp is not None and t-self.stamp<self.hold_s
        quality="gap" if not recent else "invalid" if self.value is None else "valid"
        self.covered+=quality=="valid"
        return self.value if quality=="valid" else None,self.stamp,quality,discontinuity


def build_reference(records,start,end,config,opts,import_records=None):
    """Align independent Recorder channels causally, without extending either
    one's valid hold when the other reports. All reference frames are 1 s;
    missing/invalid values and subsecond discontinuities break segments.
    """
    if (type(start) is not int or type(end) is not int or not 0<end-start<=MAX_HOURS*3600
            or not 1<=opts.hold_s<=MAX_HOLD_S or config.sign not in ("export_positive","export_negative")):
        raise ValueError("invalid reference inputs")
    split=bool(config.import_entity)
    if split and config.sign!="export_positive":
        raise ValueError("split sensors require positive directional values")
    a,ai,ad=normalized_records(records,start,end,config.sign,split)
    b,bi,bd=normalized_records(import_records or [],start,end,"export_positive",True) if split else ([],0,0)
    ca=ChannelCursor(a,opts.hold_s)
    cb=ChannelCursor(b,opts.hold_s) if split else None
    frames=[]
    progress=PairProgress()
    previous_valid=False
    segments=discontinuities=0
    for t in range(start,end):
        value,at,aq,disc=ca.at(t)
        if split:
            imported,bt,bq,bdisc=cb.at(t)
            disc=disc or bdisc
            quality="valid" if aq==bq=="valid" else "invalid" if "invalid" in (aq,bq) else "gap"
            net=value-imported if quality=="valid" else None
            feed_in=value
            stamps=(at,bt)
        else:
            quality=aq
            net=value
            imported=max(0.,net*-1) if net is not None else None
            feed_in=max(0.,net) if net is not None else None
            stamps=(at,)
        valid=quality=="valid"
        if previous_valid and disc:
            discontinuities+=1
            previous_valid=False
            progress.reset()
        if not valid:
            progress.reset()
            frame=Frame(t,None,None,None,0,quality,feed_in,imported)
        else:
            if not previous_valid:
                segments+=1
                progress.reset()
            paired_stamp=progress.update(stamps)
            frame=Frame(t,net,min(stamps),paired_stamp,segments,quality,feed_in,imported,net)
        previous_valid=valid
        frames.append(frame)
    metadata={"history_records":len(a)+len(b),"invalid_records":ai+bi,"duplicate_records":ad+bd,
              "segments":segments,"record_discontinuities":discontinuities,
              "grid_source_mode":"split_export_import" if split else "single_signed",
              "export_or_signed_records":len(a),"export_or_signed_covered_seconds":ca.covered,
              "import_records":len(b) if split else None,
              "import_covered_seconds":cb.covered if split else None,
              "export_or_signed_invalid_records":ai,"import_invalid_records":bi if split else None}
    return Reference(start,end,frames,metadata)


def reference_metrics(ref,reserve):
    covered=[f for f in ref.frames if f.net is not None]
    secs=len(covered)
    duration=ref.end-ref.start
    return {**ref.metadata,"period_start_utc":utc(ref.start).isoformat(),
        "period_end_utc":utc(ref.end).isoformat(),
        "requested_seconds":duration,"covered_seconds":secs,
        "coverage_pct":round(100*secs/duration,3),"excluded_seconds":duration-secs,
        "gap_or_unrecorded_seconds":sum(f.quality=="gap" for f in ref.frames),
        "invalid_state_seconds":sum(f.quality=="invalid" for f in ref.frames),
        "reference_positive_seconds":sum(f.net>0 for f in covered),
        "reference_negative_seconds":sum(f.net<0 for f in covered),
        "reference_zero_seconds":sum(f.net==0 for f in covered),
        "above_current_reserve_seconds":sum(f.net>reserve for f in covered),
        "min_reference_export_w":min((f.net for f in covered),default=None),
        "max_reference_export_w":max((f.net for f in covered),default=None),
        "reference_net_import_wh":round(sum(max(0.,-f.net) for f in covered)/3600,5),
        "reference_net_export_wh":round(sum(max(0.,f.net) for f in covered)/3600,5),
        "reference_usable_surplus_wh":round(sum(max(0.,f.net-reserve) for f in covered)/3600,5)}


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

    def tick(self,t,actual,reported,stamp,progress_stamp=None):
        if reported is None or stamp is None or t-stamp>=self.hold_s:
            self.no_input_seconds+=1
            if self.cascade.active:
                self.interrupted_cycles+=1
            self.cascade.interrupt()
            target,rotated=ZERO,False
        else:
            target,rotated=self.cascade.step(usable_surplus(reported,self.reserve),
                self.caps,progress_stamp if progress_stamp is not None else stamp,
                self.model.confirmed_zero(),self.wait,self.hysteresis)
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


def replay(records,start,end,config,reserve,opts,lead=1,import_records=None):
    """Replay the common covered reference; no control or curve eligibility."""
    ref=build_reference(records,start,end,config,opts,import_records)
    return replay_reference(ref,config,reserve,opts,lead)


def replay_reference(ref,config,reserve,opts,lead=1,synthetic_profile=None):
    """Causal one-second reference and optional delayed sample. Every variant
    uses the same reference seconds and modeled plant. Neither coverage nor
    controller updates infer true device report freshness from history.
    """
    if (lead not in (1,2,3) or number(reserve) is None or not 0<=reserve<=MAX_RESERVE_W):
        raise ValueError("invalid replay inputs")
    start,end=ref.start,ref.end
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
    trace=[]
    stride=max(1,math.ceil((end-start)/TRACE_POINTS))
    last_segment=0
    for i,frame in enumerate(ref.frames):
        t=frame.t
        if frame.net is None:
            if last_segment:
                for v in variants:
                    v.gap()
            last_segment=0
            if i%stride==0:
                trace.append({"ts":t,"reference_export_w":None,"variants":None})
            continue
        if last_segment and last_segment!=frame.segment:
            for v in variants:
                v.gap()
        last_segment=frame.segment
        # The delayed controller sees only preceding *reference* frames,
        # not future values or samples preceding an unknown segment.
        delayed_i=((i-4)//2)*2
        delayed=ref.frames[delayed_i] if delayed_i>=0 else None
        output={}
        for v in variants:
            source=delayed if v.delay else frame
            if source is None or source.segment!=frame.segment or source.net is None:
                result=v.tick(t,frame.net,None,None)
            else:
                result=v.tick(t,frame.net,source.net,source.age_stamp,source.progress_stamp)
            if i%stride==0:
                output[v.name]=result
        if i%stride==0:
            details={"ts":t,"reference_export_w":frame.net,
                     "reference_record_age_s":round(t-frame.age_stamp,3),
                     "feed_in_w":frame.feed_in,"import_w":frame.import_w,"variants":output}
            if synthetic_profile:
                details.update(historical_net_export_w=frame.historical_net,
                               fictional_additional_pv_w=frame.fictional_pv_w)
            trace.append(details)
    results={v.name:v.summary() for v in variants}
    metrics=reference_metrics(ref,reserve)
    valid_seconds=metrics["covered_seconds"]
    usable_seconds=metrics["above_current_reserve_seconds"]
    for row in results.values():
        row["modeled_total_net_import_wh"]=round(metrics["reference_net_import_wh"]+row["modeled_extra_import_wh"],5)
    status="no_data" if not valid_seconds else "limited" if metrics["excluded_seconds"] or not usable_seconds else "completed"
    reason="no_usable_history" if not valid_seconds else "no_usable_surplus" if not usable_seconds else (
        "incomplete_coverage" if metrics["excluded_seconds"] else None)
    comparison={}
    for name,a,b in (("normal","baseline","fast"),("delayed","baseline_delayed","fast_delayed")):
        comparison[name]={"modeled_extra_import_reduction_wh":round(
            results[a]["modeled_extra_import_wh"]-results[b]["modeled_extra_import_wh"],5),
            "modeled_usable_capture_change_wh":round(
            results[b]["modeled_usable_capture_wh"]-results[a]["modeled_usable_capture_wh"],5)}
    summary={**metrics,"max_assumed_hold_s":opts.hold_s,"current_reserve_w":reserve,
        "initial_virtual_lead":lead,"grid_sign":config.sign,
        "source":"synthetic_overlay_on_recorder_reference" if synthetic_profile else "recorder_full_state_history",
        "synthetic_profile":synthetic_profile,"virtual_caps_w":list(config.caps),
        "zero_wait_s":config.zero_wait_s,"hysteresis_w":config.hysteresis_w,
        "status_reason":reason,"variants":results,"comparison":comparison}
    return {"schema":2,"status":status,"mode":"synthetic_history_overlay" if synthetic_profile else "historical_grid_replay",
            "diagnostic_only":True,"eligible_for_live_control":False,"eligible_for_live_curve":False,"summary":summary,
            "assumptions":["recorded net exchange includes historical household/heater loads",
                "additional fictional heating only; no reconstruction of unrestricted PV generation",
                "one-second causal hold of Recorder states, not proof of actual report freshness",
                "split channels must both be covered; paired progress advances only after both recorded timestamps advance",
                "unknown reference seconds and tails outside the window excluded; models reset at gaps",
                "nominal fictional plants; matched reference, frozen settings and no actual thermal model",
                "added delay is a stress assumption, not measured network latency",
                "synthetic overlay, if selected, adds fictional PV power to covered historical net exchange, not measured generation"],
            "trace_interval_s":stride,"trace":trace,
            "rotation_details":{v.name:v.rotations for v in variants}}
