"""Read-only, bounded measurement of HA grid-entity report cadence.

Process state_changed AND state_reported, not just Recorder state changes.
Intervals describe HA state writes, not physical meter acquisition or transport.
Never alter source states, the shadow controller, reserve or real safeguards.
"""
from collections import deque
from dataclasses import dataclass, field
import hashlib
import json
import logging
import math
import time
from .cascade import MAX_GRID_AGE_S, ShadowConfig, grid_export
from .grid_source import PairProgress

EVENT="grid_report_cadence"
WINDOW=600
RECENT_WINDOW=60
MIN_INTERVALS=30
MIN_SPAN_S=120
LOG_INTERVAL_S=60
_LOGGER=logging.getLogger(__name__)


def percentile(values,q):
    if not values:
        return None
    data=sorted(values)
    i=(len(data)-1)*q
    a=int(i)
    b=min(a+1,len(data)-1)
    return data[a]+(data[b]-data[a])*(i-a)


def _round(value):
    return round(value,4) if value is not None else None


@dataclass
class IntervalStats:
    intervals: deque=field(default_factory=lambda:deque(maxlen=WINDOW))
    count: int=0
    long_gaps: int=0
    maximum: float=0.

    def add(self,delta):
        if math.isfinite(delta) and delta>0:
            self.intervals.append(delta)
            self.count+=1
            self.long_gaps+=delta>MAX_GRID_AGE_S
            self.maximum=max(self.maximum,delta)

    def recent(self):
        values=list(self.intervals)[-RECENT_WINDOW:]
        return {"window_count":len(values),"median_s":_round(percentile(values,.5)),
                "p95_s":_round(percentile(values,.95)),"max_s":_round(max(values,default=None))}

    def summary(self):
        p50=percentile(self.intervals,.5)
        p95=percentile(self.intervals,.95)
        return {"interval_count":self.count,"window_count":len(self.intervals),
                "median_s":_round(p50),"p95_s":_round(p95),
                "p99_s":_round(percentile(self.intervals,.99)),
                "min_s":_round(min(self.intervals,default=None)),
                "max_s":_round(max(self.intervals,default=None)),
                "max_since_start_s":_round(self.maximum) if self.count else None,
                "p95_to_median":_round(p95/p50) if p50 and p95 is not None else None,
                "gaps_over_10s":self.long_gaps}


@dataclass
class Channel:
    last: float|None=None
    valid: bool=False
    reports: int=0
    changed: int=0
    unchanged: int=0
    polled: int=0
    invalid: int=0
    duplicates: int=0
    regressed: int=0
    bad_stamp: int=0
    all_intervals: IntervalStats=field(default_factory=IntervalStats)
    valid_intervals: IntervalStats=field(default_factory=IntervalStats)

    def note(self,stamp,valid,kind,now,start):
        """Return True on a new report. Invalid reports break valid intervals."""
        if (stamp is None or not math.isfinite(stamp) or stamp<start or stamp>now+2):
            self.bad_stamp+=1
            self.valid=False
            return False
        if self.last is not None and stamp<self.last:
            self.regressed+=1
            self.valid=False
            return False
        if self.last is not None and stamp==self.last:
            if kind!="poll":
                self.duplicates+=1
            return False
        if self.last is not None:
            self.all_intervals.add(stamp-self.last)
            if self.valid and valid:
                self.valid_intervals.add(stamp-self.last)
        self.last=stamp
        self.valid=valid
        self.reports+=1
        self.changed+=kind=="changed"
        self.unchanged+=kind=="reported"
        self.polled+=kind=="poll"
        self.invalid+=not valid
        return True

    def current(self,now):
        return bool(self.valid and self.last is not None and -2<=now-self.last<=MAX_GRID_AGE_S)

    def summary(self,now):
        return {"reports":self.reports,"changed_events":self.changed,
                "unchanged_report_events":self.unchanged,"polled_advances":self.polled,
                "invalid_reports":self.invalid,"duplicate_events":self.duplicates,
                "regressed_timestamps":self.regressed,"invalid_timestamps":self.bad_stamp,
                "last_age_s":_round(now-self.last) if self.last is not None else None,
                "current_valid_and_fresh":self.current(now),
                "all_report_intervals":self.all_intervals.summary(),
                "valid_report_intervals":self.valid_intervals.summary(),
                "recent_valid_report_intervals":self.valid_intervals.recent()}


class CadenceTracker:
    """One configured source session. No history bridges across restarts."""
    def __init__(self,roles,start,source_mode):
        self.roles=tuple(roles)
        self.start=start
        self.source_mode=source_mode
        self.channels={role:Channel() for role in self.roles}
        self.progress=PairProgress()
        self.pair_intervals=IntervalStats()
        self.pair_count=0
        self.recent_pair=IntervalStats()
        self.recent_skew=deque(maxlen=RECENT_WINDOW)
        self.pair_last=None
        self.pair_interruptions=0

    def invalidate_pair(self):
        if self.pair_last is not None:
            self.pair_interruptions+=1
            self.recent_pair=IntervalStats()
            self.recent_skew.clear()
        self.progress.reset()
        self.pair_last=None

    def report(self,role,stamp,valid,kind,now):
        if role not in self.channels:
            return
        ch=self.channels[role]
        ch.note(stamp,valid,kind,now,self.start)
        self.update_pair(now)

    def update_pair(self,now):
        if not all(c.current(now) for c in self.channels.values()):
            self.invalidate_pair()
            return
        stamp=self.progress.update(tuple(self.channels[r].last for r in self.roles))
        if stamp is None:
            self.invalidate_pair()
        elif self.pair_last is None or stamp>self.pair_last:
            if self.pair_last is not None:
                self.pair_intervals.add(stamp-self.pair_last)
                self.recent_pair.add(stamp-self.pair_last)
            self.pair_count+=1
            stamps=self.progress.last_pair
            if len(stamps)>1:
                self.recent_skew.append(max(stamps)-min(stamps))
            self.pair_last=stamp

    def snapshot(self,now):
        self.update_pair(now)
        chans={r:c.summary(now) for r,c in self.channels.items()}
        pair=self.pair_intervals.summary()
        ready=(now-self.start>=MIN_SPAN_S and pair["window_count"]>=MIN_INTERVALS
               and all(c["valid_report_intervals"]["window_count"]>=MIN_INTERVALS
                       and c["current_valid_and_fresh"] for c in chans.values())
               and self.pair_last is not None and -2<=now-self.pair_last<=MAX_GRID_AGE_S)
        if not all(c["current_valid_and_fresh"] for c in chans.values()):
            status="waiting_for_data"
        elif not ready:
            status="collecting"
        else:
            status="ready" if self.source_mode=="ha_events" else "limited"
        return {"status":status,"source_mode":self.source_mode,"session_seconds":_round(max(0.,now-self.start)),
                "channels":chans,"paired_progress":dict(pair,report_count=self.pair_count,
                    interruptions=self.pair_interruptions,last_age_s=_round(now-self.pair_last)
                    if self.pair_last is not None else None),
                "recent_paired_progress":self.recent_pair.recent(),
                "recent_component_skew_s":{"window_count":len(self.recent_skew),
                    "median_s":_round(percentile(self.recent_skew,.5)),
                    "p95_s":_round(percentile(self.recent_skew,.95)),
                    "max_s":_round(max(self.recent_skew,default=None))},
                "min_intervals":MIN_INTERVALS,"min_session_seconds":MIN_SPAN_S,
                "window_intervals":WINDOW,"existing_max_age_s":MAX_GRID_AGE_S,
                "eligible_for_cadence_matched_model":status=="ready",
                "diagnostic_only":True,"eligible_for_live_control":False}


def _stamp(value):
    try:
        return value.timestamp()
    except (AttributeError,ValueError,TypeError,OverflowError,OSError):
        return None


def source_signature(config):
    return hashlib.sha256(json.dumps([config.grid_entity,config.import_entity,config.sign]).encode()).hexdigest()[:16]


class GridCadenceMonitor:
    """HA adapter. Subscribe to exact configured entities; fallback is labelled."""
    def __init__(self,hass):
        self.hass=hass
        self.signature=None
        self.mapping={}
        self.config=None
        self.tracker=None
        self.unsubs=[]
        self.generation=0
        self.last_written_mono=None
        self.last_attempt_mono=None
        self.summary={"status":"not_configured","diagnostic_only":True}
        self.closed=False

    def unsubscribe(self):
        self.generation+=1
        for unsubscribe in self.unsubs:
            try:
                unsubscribe()
            except Exception:
                _LOGGER.exception("Cannot remove grid-report diagnostic listener")
        self.unsubs=[]

    def close(self):
        self.closed=True
        self.unsubscribe()

    def configure(self,options,heating_entities,now):
        if self.closed:
            return
        try:
            config=ShadowConfig.from_options(options)
            configured=bool(config.grid_entity and config.sign!="unconfigured"
                        and not any(e and e in heating_entities for e in (config.grid_entity,config.import_entity)))
        except (ValueError,TypeError):
            config=None
            configured=False
        signature=source_signature(config) if configured else None
        if signature==self.signature:
            return
        self.unsubscribe()
        self.signature=signature
        self.config=config if configured else None
        self.last_written_mono=None
        self.last_attempt_mono=None
        self.tracker=None
        if not configured:
            self.mapping={}
            self.summary={"status":"not_configured","diagnostic_only":True}
            return
        self.mapping={config.grid_entity:"feed_in" if config.import_entity else "net"}
        if config.import_entity:
            self.mapping[config.import_entity]="import"
        # Separate unchanged reports from actual state changes. Both helpers
        # are filtered by entity IDs; use a tuple so unsubscription is reliable.
        mode="ha_events"
        try:
            from homeassistant.core import callback
            from homeassistant.helpers.event import async_track_state_change_event, async_track_state_report_event
            generation=self.generation
            @callback
            def changed(event):
                if generation==self.generation and not self.closed:
                    self._event(event,"changed")
            @callback
            def reported(event):
                if generation==self.generation and not self.closed:
                    self._event(event,"reported")
            self.unsubs.append(async_track_state_change_event(self.hass,tuple(self.mapping),changed))
            self.unsubs.append(async_track_state_report_event(self.hass,tuple(self.mapping),reported))
        except Exception:
            self.unsubscribe()
            mode="poll_last_reported"
            _LOGGER.info("Grid cadence: filtered report helpers unavailable; using labelled polling approximation")
        self.tracker=CadenceTracker(self.mapping.values(),now,mode)
        self.summary=self.snapshot(now)

    def _valid(self,role,state,stamp,now):
        if state is None:
            return False
        sign=self.config.sign if role=="net" else "export_positive"
        v=grid_export(getattr(state,"state",None),getattr(state,"attributes",{}).get("unit_of_measurement"),stamp,now,self.tracker.start,sign)
        return v is not None and (role=="net" or v>=0)

    def _event(self,event,kind):
        if not self.tracker or not self.config:
            return
        role=self.mapping.get(event.data.get("entity_id"))
        if role is None:
            return
        now=time.time()
        state=event.data.get("new_state")
        # In unchanged reports the State object may already have been updated
        # again by delivery time; the event's timestamp is immutable.
        stamp=_stamp(event.data.get("last_reported")) if kind=="reported" else _stamp(getattr(state,"last_updated",None))
        if kind=="changed" and stamp is None:
            if state is None:
                self.tracker.channels[role].valid=False
                self.tracker.invalidate_pair()
                return
            stamp=_stamp(getattr(state,"last_reported",None))
        self.tracker.report(role,stamp,self._valid(role,state,stamp,now),kind,now)

    def sample(self,now):
        if self.tracker is None:
            return
        if self.tracker.source_mode=="poll_last_reported":
            for entity,role in self.mapping.items():
                state=self.hass.states.get(entity)
                stamp=_stamp(getattr(state,"last_reported",None))
                if stamp is None:
                    self.tracker.channels[role].valid=False
                    self.tracker.invalidate_pair()
                elif stamp>=self.tracker.start:
                    self.tracker.report(role,stamp,self._valid(role,state,stamp,now),"poll",now)
        # When the last-report timestamp cannot advance, this checks expiry
        # without inventing reports or extending source freshness.
        self.tracker.update_pair(now)

    def snapshot(self,now):
        if self.tracker is None:
            return {"status":"not_configured","diagnostic_only":True,"eligible_for_cadence_matched_model":False}
        return dict(self.tracker.snapshot(now),source_signature=self.signature,
                    grid_source_mode="split_export_import" if self.config.import_entity else "single_signed")

    def due(self,mono,snapshot):
        return self.tracker is not None and (self.last_attempt_mono is None
            or mono-self.last_attempt_mono>=LOG_INTERVAL_S)

    async def publish_if_due(self,manager,now,mono,force=False):
        snap=self.snapshot(now)
        if self.tracker is None:
            self.summary=snap
            return snap
        if force or self.due(mono,snap):
            signature=self.signature
            self.last_attempt_mono=mono
            await manager._db(manager.db.observer_event,now,EVENT,snap)
            if signature==self.signature:
                self.summary=snap
                self.last_written_mono=mono
        elif self.summary.get("status")!="error" and snap["status"]!=self.summary.get("status"):
            # Publish status changes immediately, but write aggregate rows at
            # most once a minute (except explicit snapshots/shutdown).
            self.summary=snap
        return snap
