"""Pure event-based observer: 22 electrical values, temperature context only."""
from dataclasses import dataclass, field
from decimal import Decimal
from .const import PHASES, THRESHOLDS, STABILITY_SECONDS, HEARTBEAT_SECONDS
from .telemetry import temperature_context
from .drift import DriftMonitor
from .meter_freeze import MeterFreezeMonitor


def different(a, b):
    # Decimal(str(...)) prevents an exactly 0.01 percentage-point change from
    # slipping below the threshold due to binary float subtraction.
    return any(abs(Decimal(str(a[k]))-Decimal(str(b[k]))) >= Decimal(str(threshold))
               for k,threshold in THRESHOLDS.items())


@dataclass
class PhaseState:
    stored: dict | None = None
    candidate: dict | None = None
    candidate_since: float | None = None
    stable_written: bool = False
    last_reports: tuple | None = None
    last_fresh_mono: float | None = None
    fresh_vectors: int = 0


@dataclass
class Observer:
    phases: dict = field(default_factory=lambda: {p:PhaseState() for p in PHASES})
    source_status: dict = field(default_factory=dict)
    source_stamps: dict = field(default_factory=dict)
    snapshots: int = 0
    observed_report_advances: int = 0
    next_heartbeat: float = 0
    sample_count: int = 0
    drift: DriftMonitor = field(default_factory=DriftMonitor)
    meter_freeze: MeterFreezeMonitor = field(default_factory=MeterFreezeMonitor)

    def process(self, readings, wall, mono):
        self.snapshots += 1
        diagnostics = []
        samples = []
        for key,r in readings.items():
            previous = self.source_status.get(key)
            if r.status != previous:
                if r.status != "fresh" or previous not in (None,"fresh"):
                    diagnostics.append(dict(ts=wall,key=key,kind="recovered" if r.fresh else r.status,
                                            details={"previous":previous,"age_s":r.age,"value":r.value}))
                self.source_status[key]=r.status
            if r.reported is not None and r.reported > self.source_stamps.get(key, float("-inf")):
                self.source_stamps[key]=r.reported
                self.observed_report_advances+=1
        for p in PHASES:
            state=self.phases[p]
            phase={k:readings.get(f"{k}{p}") for k in THRESHOLDS}
            if any(r is None or not r.fresh for r in phase.values()):
                state.candidate=None; state.candidate_since=None
                state.stable_written=False; state.last_reports=None
                state.last_fresh_mono=None; state.fresh_vectors=0
                continue
            values={k:r.value for k,r in phase.items()}
            stamps=tuple(r.reported for r in phase.values())
            # Relevant electrical activity includes negative nonzero power/current,
            # preserving unusual readings for diagnosis instead of silently dropping them.
            active=any(v!=0 for v in values.values())
            was_active=state.stored is not None and any(v!=0 for v in state.stored.values())
            reason=None
            if not active:
                if was_active:
                    reason="off"
                state.candidate=None; state.candidate_since=None
                state.stable_written=False; state.last_reports=None
                state.last_fresh_mono=None; state.fresh_vectors=0
            else:
                if not was_active:
                    reason="activation"
                elif different(values,state.stored):
                    reason="value_change"
                if (state.candidate is None or different(values,state.candidate)
                        or state.last_fresh_mono is not None and mono-state.last_fresh_mono>10):
                    state.candidate=values.copy(); state.candidate_since=mono
                    state.stable_written=False; state.fresh_vectors=0; state.last_reports=None
                # A fresh vector needs new reports for every one of the four phase values.
                if state.last_reports is None or all(a>b for a,b in zip(stamps,state.last_reports)):
                    state.last_reports=stamps
                    state.last_fresh_mono=mono
                    state.fresh_vectors+=1
                if (reason is None and not state.stable_written and state.candidate_since is not None
                        and mono-state.candidate_since>=STABILITY_SECONDS and state.fresh_vectors>=7
                        and state.last_fresh_mono is not None and mono-state.last_fresh_mono<=2):
                    reason="stable"; state.stable_written=True
            if reason:
                context=temperature_context(readings)
                v=readings.get(f"vp{p}")
                samples.append(dict(ts=wall,phase=p,reason=reason,**values,
                    voltage_v=v.value if v and v.fresh else None,
                    voltage_reported=v.reported if v else None,
                    **context,source_reports={k:r.reported for k,r in phase.items()}))
                state.stored=values.copy()
        diagnostics.extend(self.drift.process(readings,wall,mono))
        diagnostics.extend(self.meter_freeze.process(readings,wall,mono))
        self.sample_count+=len(samples)
        electrical=[r for k,r in readings.items() if k not in ("bottom","top")]
        thermal=[r for k,r in readings.items() if k in ("bottom","top")]
        heartbeat=None
        summary=dict(snapshots=self.snapshots, observed_report_advances=self.observed_report_advances,
                     electric_total=len(electrical),electric_fresh=sum(r.fresh for r in electrical),
                     thermal_total=len(thermal),thermal_fresh=sum(r.fresh for r in thermal),
                     samples=self.sample_count, phase_drift=self.drift.data(),
                     meter_freeze=self.meter_freeze.status,meter_freeze_details=self.meter_freeze.data())
        if mono>=self.next_heartbeat:
            self.next_heartbeat=mono+HEARTBEAT_SECONDS
            # Completed segments are already journaled; do not repeat them in idle heartbeats.
            heartbeat_summary=dict(summary,phase_drift={p:{"status":d["status"],"current":d["current"]}
                                   for p,d in summary["phase_drift"].items()})
            heartbeat=dict(ts=wall,**heartbeat_summary,
                 temperature_status={k:{"status":readings[k].status,"age_s":readings[k].age}
                                     for k in ("bottom","top") if k in readings})
        return samples, diagnostics, heartbeat, summary
