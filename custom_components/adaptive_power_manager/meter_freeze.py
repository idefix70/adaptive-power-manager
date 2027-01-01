"""Passive exact-vector repeat diagnostic, not a sensor-health certificate."""
from dataclasses import dataclass
import math
from .const import PHASES

KEYS=tuple(f"{k}{p}" for p in PHASES for k in ("wp","ap","vp"))
MIN_SECONDS=15.
MIN_VECTORS=8
MAX_VECTOR_GAP=3.5


@dataclass
class MeterFreezeMonitor:
    minimum_seconds: float=MIN_SECONDS
    values: tuple | None=None
    stamps: tuple | None=None
    first_mono: float | None=None
    first_wall: float | None=None
    last_mono: float | None=None
    vectors: int=0
    status: str="collecting"
    incidents: int=0
    last_incident: dict | None=None

    def _details(self,wall,mono,reason):
        return {"first_observed":self.first_wall,"last_observed":wall,
                "duration_s":round(max(0.,mono-self.first_mono),3),
                "advancing_vectors":self.vectors,"values":dict(zip(KEYS,self.values)),
                "reason":reason,"diagnostic_only":True,"not_proof_of_frozen_meter":True}

    def _event(self,wall,kind,details):
        return {"ts":wall,"key":"meter_group","kind":kind,"details":details}

    def _end(self,wall,mono,reason):
        if self.status!="suspected":
            return []
        # Use the last verified observation, not time spent without data.
        details=self._details(wall,min(mono,self.last_mono),reason)
        self.last_incident=details
        return [self._event(wall,"meter_group_changed" if reason=="value_changed"
                            else "meter_group_interrupted",details)]

    def _reset(self):
        self.values=self.stamps=None
        self.first_mono=self.first_wall=self.last_mono=None
        self.vectors=0
        self.status="collecting"

    def process(self,readings,wall,mono):
        group=[readings.get(key) for key in KEYS]
        if any(r is None or not r.fresh or r.value is None or r.reported is None
               or not math.isfinite(r.value) or not math.isfinite(r.reported) for r in group):
            events=self._end(wall,mono,"invalid_or_stale")
            self._reset()
            self.status="unavailable"
            return events
        values=tuple(r.value for r in group)
        stamps=tuple(r.reported for r in group)
        events=[]
        if self.last_mono is not None and (mono<self.last_mono or mono-self.last_mono>MAX_VECTOR_GAP
                or any(a<b for a,b in zip(stamps,self.stamps))):
            events=self._end(wall,mono,"report_gap_or_clock")
            self._reset()
        if self.values is not None and values!=self.values:
            events+=self._end(wall,mono,"value_changed")
            # A changed (even partial) vector terminates the identical-value
            # streak. Keep the report clock so duplicates cannot count as new.
            self.values=values
            self.first_mono=mono
            self.first_wall=wall
            self.vectors=0
            self.status="monitoring"
        if self.stamps is not None and not all(a>b for a,b in zip(stamps,self.stamps)):
            return events
        if self.values is None:
            self.values=values
            self.first_mono=mono
            self.first_wall=wall
        self.stamps=stamps
        self.last_mono=mono
        self.vectors+=1
        if self.status!="suspected":
            self.status="monitoring"
            if self.vectors>=MIN_VECTORS and mono-self.first_mono>=self.minimum_seconds:
                self.status="suspected"
                self.incidents+=1
                self.last_incident=self._details(wall,mono,"unchanged_with_new_reports")
                events.append(self._event(wall,"meter_group_unchanged",self.last_incident))
        return events

    def data(self):
        # No one-second attributes in Home Assistant's recorder.
        return {"status":self.status,"suspected_incidents_session":self.incidents,
                "last_incident":self.last_incident,"minimum_duration_s":self.minimum_seconds,
                "minimum_advancing_vectors":MIN_VECTORS,"channels":KEYS,
                "diagnostic_only":True,"eligible_for_live_control":False,
                "not_proof_of_frozen_meter":True}
