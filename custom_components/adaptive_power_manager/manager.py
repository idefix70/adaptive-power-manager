"""Native observer, virtual simulations and separately gated live controller."""
from __future__ import annotations
import asyncio
from datetime import timedelta
import hashlib
import json
import logging
import time
import uuid
from homeassistant.core import HomeAssistant
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from .const import (DOMAIN, POLL_SECONDS, LIVE_CALIBRATION_SUPPORTED, VERSION,
                    DEFAULT_TEMPERATURE_MAX_AGE, DEFAULT_CALIBRATION_ERROR_W,
                    ELECTRIC_MAX_AGE)
from .database import Database
from .observer import Observer
from .drift import DriftMonitor
from .telemetry import reading, preflight
from .calibration import CalibrationPlanner
from .calibration_runner import VirtualCalibrationRunner, VirtualFault, VirtualAbort, SCENARIOS
from .live_controller import LiveController
from .measurement import MeasurementTiming
from .history_analysis import EVENTS as DRIFT_EVENTS, historical_analysis, virtual_analysis
from .virtual_feedback import virtual_feedback_test
from .cascade import virtual_cascade_test, ShadowConfig, reserve_w
from .grid_history import (EVENT as GRID_HISTORY_EVENT, ReplayOptions, HistoryError,
                           MAX_RESERVE_W, recorder_records, replay)
from .grid_search import EVENT as GRID_SEARCH_EVENT, search_history
from .shadow import ShadowCascade
from .shadow_fast import FastShadowExperiment
from .shadow_guarded import GuardedShadow
from .strategy_optimization import EVENT as OPTIMIZATION_EVENT, prior_search, history_cases
from .strategy_cadence import optimize_cadence
from .closed_loop import EVENT as CLOSED_LOOP_EVENT, compare_closed_loop
from .response_comparison import EVENT as RESPONSE_QUALITY_EVENT, compare_response_quality
from .economic_comparison import EVENT as ECONOMIC_EVENT, Tariffs, compare_economics
from .grid_cadence import GridCadenceMonitor, source_signature
from .hardware_pv_dynamics import EVENT as DYNAMICS_EVENT, compare_dynamics
from .hardware_pv_response import EVENT as RESPONSE_VALIDATION_EVENT, compare_response
from .hardware_pv_reductions import EVENT as REDUCTION_EVENT, compare_reductions
from .hardware_pv_cascade import EVENT as CASCADE_COMPARISON_EVENT, compare_cascade
from .hardware_pv_cascade_optimization import EVENT as CASCADE_OPTIMIZATION_EVENT, compare_dynamic_optimization

EVENTS = {**DRIFT_EVENTS, "feedback": "virtual_feedback_test", "cascade": "virtual_cascade_test",
          "grid_history":GRID_HISTORY_EVENT,"grid_search":GRID_SEARCH_EVENT,"optimization":OPTIMIZATION_EVENT,"closed_loop":CLOSED_LOOP_EVENT,"response_quality":RESPONSE_QUALITY_EVENT,"economics":ECONOMIC_EVENT,"hardware_dynamics":DYNAMICS_EVENT,"hardware_response":RESPONSE_VALIDATION_EVENT,"hardware_reductions":REDUCTION_EVENT,"hardware_cascade":CASCADE_COMPARISON_EVENT,"hardware_cascade_optimization":CASCADE_OPTIMIZATION_EVENT}

_LOGGER=logging.getLogger(__name__)

class Manager(DataUpdateCoordinator):
    def __init__(self,hass:HomeAssistant,entry):
        super().__init__(hass,_LOGGER,name=DOMAIN,config_entry=entry)
        self.entry=entry
        self.mapping=dict(entry.data["entities"])
        # Preserve on update/reinstall; isolate datasets if channel mapping changes.
        fingerprint=hashlib.sha256(json.dumps(self.mapping,sort_keys=True).encode()).hexdigest()[:16]
        self.db=Database(hass.config.path(DOMAIN,fingerprint))
        self.boot_wall=time.time()
        self.limit=float(entry.data["temperature_limit_c"])
        self.margin=float(entry.data["temperature_margin_c"])
        # v0.1.0 entries need no reconfiguration or database-path change.
        self.temperature_max_age=int(entry.data.get("temperature_max_age_s",DEFAULT_TEMPERATURE_MAX_AGE))
        self.calibration_error_w=float(entry.data.get("calibration_error_w",DEFAULT_CALIBRATION_ERROR_W))
        self.adaptive_measurement=entry.data.get("adaptive_measurement",True) is True
        self.observer=Observer(drift=DriftMonitor(self.calibration_error_w))
        self._poll_lock=asyncio.Lock()
        self._db_lock=asyncio.Lock()
        self._pending=None
        self._unsub=None
        self._stop_unsub=None
        self._closing=False
        self._sim_task=None
        self._stop_sim=False
        self._stored=0
        self._details={}
        self._summary={}
        self._status="starting"
        self._preflight="telemetry_invalid"
        self._preflight_detail=None
        self._sim_status="idle"
        self._sim_stage="idle"
        self._sim_count=0
        self._sim_phase=None
        self._sim_target=None
        self._sim_error=""
        self._sim_quality=None
        self._sim_measurement_duration=None
        self._sim_settling_duration=None
        self._sim_scenario="normal"
        self._sim_shutdown="idle"
        self._sim_safety=None
        self._sim_test_result="idle"
        self._last_ages={"bottom":None,"top":None}
        self._temperature_status={"bottom":"waiting_for_report","top":"waiting_for_report"}
        self._sim_run_id=None
        self._analysis_running=False
        self._grid_search_task=None
        self._analysis={kind:{"status":"idle","summary":None,"error":None} for kind in EVENTS}
        self.live=LiveController(self,fingerprint)
        self.shadow=ShadowCascade()
        self.shadow_fast=FastShadowExperiment()
        self.shadow_guarded=GuardedShadow()
        self.grid_cadence=GridCadenceMonitor(hass)

    async def _db(self,func,*args):
        async with self._db_lock:
            return await self.hass.async_add_executor_job(func,*args)

    async def start(self):
        await self._db(self.db.initialize)
        await self.shadow.restore(self)
        await self.shadow_fast.restore(self)
        await self.shadow_guarded.restore(self)
        await self._db(self.db.observer_event,time.time(),"startup",{"version":VERSION,
            "source_count":len(self.mapping),"live_calibration_supported":LIVE_CALIBRATION_SUPPORTED,
            "electric_max_age_s":ELECTRIC_MAX_AGE,"temperature_max_age_s":self.temperature_max_age,
            "calibration_error_w":self.calibration_error_w,"adaptive_measurement":self.adaptive_measurement})
        await self._poll(None)
        await self.live.setup()
        self._publish()
        self._unsub=async_track_time_interval(self.hass,self._poll,timedelta(seconds=POLL_SECONDS))
        bus=getattr(self.hass,"bus",None)
        if bus is not None:
            self._stop_unsub=bus.async_listen_once("homeassistant_stop",self._on_ha_stop)

    async def _on_ha_stop(self,_event):
        await self.stop()

    def _publish(self):
        # Exposed attributes deliberately avoid raw entity IDs and per-second report ages.
        self.async_set_updated_data(dict(self._summary,observer_status=self._status,
            stored_phase_samples=self._stored,temperature_bottom_status=self._temperature_status["bottom"],
            temperature_top_status=self._temperature_status["top"],
            temperature_bottom_age=self._last_ages["bottom"],temperature_top_age=self._last_ages["top"],
            preflight=self._preflight,preflight_detail=self._preflight_detail,
            calibration_status=self._sim_status,calibration_stage=self._sim_stage,
            calibration_count=self._sim_count,calibration_phase=self._sim_phase,
            calibration_target=self._sim_target,calibration_error=self._sim_error,
            calibration_quality=self._sim_quality,
            calibration_measurement_duration=self._sim_measurement_duration,calibration_settling_duration=self._sim_settling_duration,
            calibration_scenario=self._sim_scenario,
            calibration_virtual_safety=self._sim_safety,
            calibration_shutdown=self._sim_shutdown,
            calibration_fault_test_result=self._sim_test_result,
            calibration_quality_status=(self._sim_quality["status"] if self._sim_status=="completed" and self._sim_quality
                                        else "idle" if self._sim_status=="idle" else "incomplete"),
            calibration_error_w=self.calibration_error_w,temperature_max_age_s=self.temperature_max_age,
            drift_analysis=self._analysis.copy(),
            shadow_cascade=self.shadow.status,shadow_details=self.shadow.summary,
            shadow_capture_fast=self.shadow_fast.status,shadow_capture_details=self.shadow_fast.public_summary,
            shadow_guarded=self.shadow_guarded.status,shadow_guarded_details=self.shadow_guarded.public_summary,
            grid_report_cadence=self.grid_cadence.summary.get("status"),grid_cadence_details=self.grid_cadence.summary,
            **self.live.data()))

    async def _flush_pending(self):
        if self._pending is None:
            return
        s,d,h=self._pending
        await self._db(self.db.observe,s,d,h)
        self._stored+=len(s)
        self._pending=None

    async def _poll(self,_now):
        if self._closing or self._poll_lock.locked():
            return
        async with self._poll_lock:
            wall=time.time()
            mono=time.monotonic()
            readings={}
            for key,entity in self.mapping.items():
                state=self.hass.states.get(entity)
                stamp=getattr(state,"last_reported",None)
                readings[key]=reading(key,state.state if state else None,
                    state.attributes.get("unit_of_measurement") if state else None,
                    stamp.timestamp() if stamp else None,wall,self.boot_wall,
                    temperature_max_age=self.temperature_max_age)
            self._preflight,self._preflight_detail=preflight(readings,self.limit,self.margin)
            for k in ("bottom","top"):
                self._temperature_status[k]=readings[k].status
            try:
                # A failed batch is retained. Pause recording rather than silently dropping it
                # or continuously creating an unbounded queue.
                await self._flush_pending()
                samples,diagnostics,heartbeat,summary=self.observer.process(readings,wall,mono)
                self._summary=summary
                if heartbeat:
                    for k in ("bottom","top"):
                        age=readings[k].age
                        self._last_ages[k]=round(age,1) if age is not None else None
                if samples or diagnostics or heartbeat:
                    self._pending=(samples,diagnostics,heartbeat)
                    await self._flush_pending()
                self._status="monitoring"
                if heartbeat:
                    _LOGGER.info("APM %s: snapshots=%d, electrical=%d/%d, thermal=%d/%d, saved=%d",
                        VERSION,summary["snapshots"],summary["electric_fresh"],summary["electric_total"],
                        summary["thermal_fresh"],summary["thermal_total"],self._stored)
            except Exception:
                if self._status!="database_error":
                    _LOGGER.exception("Observer database write failed; recording paused until retry succeeds")
                self._status="database_error"
            # Pure report-cadence diagnostic, independent of heater status,
            # PV production, and the enabled/disabled shadow experiment.
            try:
                cadence_wall=time.time()
                self.grid_cadence.configure(getattr(self.entry,"options",{}),self.mapping.values(),cadence_wall)
                self.grid_cadence.sample(cadence_wall)
                await self.grid_cadence.publish_if_due(self,cadence_wall,time.monotonic())
            except Exception:
                if self.grid_cadence.summary.get("status")!="error":
                    _LOGGER.exception("Grid report-cadence diagnostic unavailable")
                self.grid_cadence.summary={"status":"error","diagnostic_only":True}
            await self.shadow.update(self,readings,wall,mono,
                                     observation_clock=lambda:(time.time(),time.monotonic()))
            await self.shadow_fast.update(self,self.shadow,wall,mono)
            await self.shadow_guarded.update(self,self.shadow,readings,wall,mono)
            self._publish()

    def start_grid_search(self,kind="grid_search"):
        if kind not in ("grid_search","optimization","closed_loop","response_quality","economics","hardware_dynamics","hardware_response","hardware_reductions","hardware_cascade","hardware_cascade_optimization"):
            return False
        if (self._closing or self._analysis_running or self.live.busy
                or self._sim_task is not None and not self._sim_task.done()
                or self._grid_search_task is not None and not self._grid_search_task.done()):
            return False
        self._grid_search_task=self.hass.async_create_task(
            self.run_drift_analysis(kind),name=f"{DOMAIN} {kind}")
        return True

    async def run_drift_analysis(self,kind):
        # Independent offline diagnostics; do not arm or call real calibration.
        if (kind not in EVENTS or self._closing or self._analysis_running
                or self.live.busy or self._sim_task is not None and not self._sim_task.done()):
            return False
        self._analysis_running=True
        self._analysis[kind]={"status":"running","summary":None,"error":None}
        self._publish()
        try:
            if kind=="history":
                report=await self.hass.async_add_executor_job(
                    historical_analysis,self.db.calibration,self.db.observer)
            elif kind=="simulation":
                report=await self.hass.async_add_executor_job(virtual_analysis)
            elif kind=="feedback":
                report=await self.hass.async_add_executor_job(virtual_feedback_test)
            elif kind=="hardware_cascade_optimization":
                report=await self.hass.async_add_executor_job(compare_dynamic_optimization,self.db.observer,self.db.calibration)
            elif kind=="hardware_cascade":
                signature=None
                try:
                    config=ShadowConfig.from_options(getattr(self.entry,"options",{}))
                    if config.grid_entity:signature=source_signature(config)
                except (ValueError,TypeError):
                    pass
                report=await self.hass.async_add_executor_job(compare_cascade,self.db.observer,signature)
            elif kind=="hardware_reductions":
                report=await self.hass.async_add_executor_job(compare_reductions,self.db.observer)
            elif kind=="hardware_response":
                report=await self.hass.async_add_executor_job(compare_response,self.db.observer)
            elif kind=="hardware_dynamics":
                # Only the mapping-scoped archived events, no current helper,
                # live profile, grid telemetry, or command interface needed.
                report=await self.hass.async_add_executor_job(compare_dynamics,self.db.observer)
            elif kind in ("grid_history","grid_search","optimization","closed_loop","response_quality","economics"):
                options=dict(getattr(self.entry,"options",{}))
                try:
                    config=ShadowConfig.from_options(options)
                    replay_opts=ReplayOptions.from_options(options) if kind not in ("closed_loop","response_quality","economics") else None
                except (ValueError,TypeError) as exc:
                    raise HistoryError("history_options_invalid") from exc
                if (not config.grid_entity or any(e and e in self.mapping.values()
                        for e in (config.grid_entity,config.import_entity))
                        or config.sign not in ("export_positive","export_negative")):
                    raise HistoryError("history_grid_not_configured")
                helper=self.hass.states.get(config.reserve_entity) if config.reserve_entity else None
                reserve=reserve_w(helper.state if helper else None,
                                  helper.attributes.get("unit_of_measurement") if helper else None)
                if reserve is None or reserve>MAX_RESERVE_W:
                    raise HistoryError("history_reserve_invalid")
                # Always start all comparisons at L1. Independent of and never
                # assigned to the persisted real-time shadow rotation.
                if kind=="grid_search":
                    def progress(done,total):
                        self._analysis[kind]["progress"]={"windows_scanned":done,"windows_total":total}
                        if not self._closing:
                            self._publish()
                    report=await search_history(self.hass,config,replay_opts,reserve,time.time(),
                                                lambda:self._closing or self.live.busy,progress)
                elif kind in ("optimization","closed_loop","response_quality","economics"):
                    # Freeze a read-only current-session snapshot for the
                    # additional cadence-matched fictional profiles. Never
                    # borrow stale timing from another entity mapping.
                    cadence_wall=time.time()
                    try:
                        self.grid_cadence.configure(options,self.mapping.values(),cadence_wall)
                        self.grid_cadence.sample(cadence_wall)
                        cadence=await self.grid_cadence.publish_if_due(self,cadence_wall,time.monotonic(),force=True)
                    except Exception:
                        _LOGGER.exception("Cannot capture optional grid-cadence snapshot")
                        cadence={"status":"error","eligible_for_cadence_matched_model":False}
                    if cadence.get("status")!="error" and cadence.get("source_signature")!=source_signature(config):
                        cadence={"status":"not_configured","eligible_for_cadence_matched_model":False}
                    if kind=="optimization":
                        previous=await self._db(prior_search,self.db)
                        cases,history_status=await history_cases(self.hass,config,replay_opts,previous,
                                                               lambda:self._closing or self.live.busy)
                    if self._closing or self.live.busy:
                        return False
                    loop=asyncio.get_running_loop()
                    def publish_progress(done,total):
                        if not self._closing and self._analysis[kind].get("status")=="running":
                            self._analysis[kind]["progress"]=({"trials_tested":done,"trials_total":total}
                                if kind in ("closed_loop","response_quality","economics") else {"candidates_tested":done,"candidates_total":total})
                            self._publish()
                    def progress(done,total):
                        loop.call_soon_threadsafe(publish_progress,done,total)
                    if kind=="closed_loop":
                        report=await self.hass.async_add_executor_job(compare_closed_loop,config,reserve,cadence,progress)
                    elif kind=="response_quality":
                        report=await self.hass.async_add_executor_job(compare_response_quality,config,reserve,cadence,progress)
                    elif kind=="economics":
                        try:
                            tariffs=Tariffs.from_options(options)
                        except (ValueError,TypeError) as exc:
                            raise HistoryError("invalid_economic_tariffs") from exc
                        report=await self.hass.async_add_executor_job(compare_economics,config,reserve,cadence,tariffs,progress)
                    else:
                        report=await self.hass.async_add_executor_job(
                            optimize_cadence,config,reserve,replay_opts,cases,history_status,progress,cadence)
                else:
                    start,end=replay_opts.window(time.time())
                    rows=await recorder_records(self.hass,config.grid_entity,start,end,lambda:self._closing)
                    imports=(await recorder_records(self.hass,config.import_entity,start,end,lambda:self._closing)
                             if config.import_entity else None)
                    if self._closing:
                        return False
                    report=await self.hass.async_add_executor_job(replay,rows,start,end,config,reserve,replay_opts,1,imports)
            else:
                config=ShadowConfig.from_options(getattr(self.entry,"options",{}))
                report=await self.hass.async_add_executor_job(virtual_cascade_test,config.zero_wait_s,config.hysteresis_w)
            if self._closing:
                return False
            ts=time.time()
            # Full diagnostic report only in observer_runs; never calibration_curves.
            await self._db(self.db.observer_event,ts,EVENTS[kind],report)
            self._analysis[kind]={"status":report["status"],"summary":report["summary"],
                                  "error":None,"created_ts":ts,"event_type":EVENTS[kind]}
            return True
        except HistoryError as exc:
            self._analysis[kind]={"status":"failed","summary":None,"error":str(exc)}
            if not self._closing:
                _LOGGER.warning("Historical grid diagnostic unavailable: %s",exc)
                try:
                    ts=time.time()
                    await self._db(self.db.observer_event,ts,EVENTS[kind],
                        {"schema":1,"status":"failed","mode":EVENTS[kind],
                         "eligible_for_live_control":False,"eligible_for_live_curve":False,
                         "diagnostic_only":True,"error":str(exc),"summary":None})
                    self._analysis[kind].update(created_ts=ts,event_type=EVENTS[kind])
                except Exception:
                    _LOGGER.exception("Cannot store historical grid diagnostic failure")
            return False
        except Exception:
            _LOGGER.exception("Offline diagnostic analysis failed")
            self._analysis[kind]={"status":"failed","summary":None,"error":"analysis_failed"}
            return False
        finally:
            self._analysis_running=False
            if not self._closing:
                self._publish()

    async def start_simulation(self,scenario="normal"):
        if scenario not in SCENARIOS or self._closing or self.live.busy or self._sim_task is not None and not self._sim_task.done():
            return False
        self.live.armed_until=0
        self._stop_sim=False
        self._sim_status="running"; self._sim_count=0; self._sim_stage="coarse"
        self._sim_phase=None; self._sim_target=None; self._sim_error=""; self._sim_quality=None
        self._sim_scenario=scenario; self._sim_safety=None; self._sim_measurement_duration=None; self._sim_settling_duration=None
        self._sim_shutdown="in_progress"
        self._sim_test_result="idle" if scenario=="normal" else "in_progress"
        self._publish()
        self._sim_task=self.hass.async_create_task(self._run_simulation(scenario),name=f"{DOMAIN} simulation")
        return True

    async def abort_simulation(self):
        self._stop_sim=True

    async def _run_simulation(self,scenario):
        run_id=str(uuid.uuid4())
        self._sim_run_id=run_id
        started=False
        planner=CalibrationPlanner(error_w=self.calibration_error_w)
        runner=VirtualCalibrationRunner(self.limit,self.margin,scenario)
        # Keep the existing, deterministic fault scenarios on full windows.
        timing=MeasurementTiming(self.calibration_error_w,self.adaptive_measurement and scenario=="normal")
        runner.timing=timing
        def quality():
            return timing.combined_quality(planner.quality())
        def details():
            return {"version":VERSION,"algorithm":"measured_midpoint_v1","quality":quality(),
                    "virtual_safety":runner.details(),"fault_test_result":self._sim_test_result}
        status="failed"
        reason=""
        fault_code=None
        cancelled=False
        curves=None
        try:
            await self._db(self.db.begin_simulation,run_id,time.time(),details())
            started=True
            while not self._stop_sim and (target:=planner.next_target()) is not None:
                self._sim_phase=target.phase;self._sim_stage=target.stage;self._sim_target=target.percentage
                self._publish()
                rows,command,safety=runner.measure(target,lambda:self._stop_sim or self._closing,
                                                    planner.reference_boundary(target))
                measurement=safety.pop("measurement_window")
                point=planner.accept(target,rows,command,measurement)
                point["virtual_safety"]=safety
                await self._db(self.db.simulation_point,run_id,target.phase,target.stage,target.percentage,point,rows,runner.last_attempt)
                runner.last_attempt=None
                timing.record(target,measurement)
                self._sim_measurement_duration=round(measurement["duration_s"],1)
                self._sim_settling_duration=round(measurement["settling_duration_s"],1)
                self._sim_quality=quality()
                self._sim_count+=1
                self._publish()
                # Yield to the real, read-only observer. All sequencer ticks
                # were virtual and no HA actuator API was involved.
                await asyncio.sleep(.035)
            if self._stop_sim or self._closing:
                raise VirtualAbort()
            curves=planner.curves()
            status="completed"
        except asyncio.CancelledError:
            status="aborted";reason="Cancelled";fault_code="cancelled";cancelled=True
        except VirtualAbort as exc:
            status="aborted";reason=str(exc);fault_code=exc.code
        except VirtualFault as exc:
            status="failed";reason=str(exc);fault_code=exc.code
        except Exception as exc:
            status="failed";reason=str(exc)[:180];fault_code="simulation_error"
            _LOGGER.exception("Simulation failed")
        finally:
            # Final all-phase zero attempt even after timeout, cancellation,
            # failed measurement or database error. Pure virtual operations.
            runner.fault=fault_code
            try:
                off_confirmed=runner.shutdown()
            except Exception:
                off_confirmed=False
                runner.shutdown_result={"status":"unconfirmed","reason":"virtual_cleanup_error"}
                _LOGGER.exception("Virtual cleanup failed")
            if not off_confirmed:
                status="failed"
                reason=(reason+"; " if reason else "")+"Shutdown unconfirmed (simulation)"
            if scenario != "normal":
                expected={"overtemperature":("overtemperature",True),
                          "communication_loss":("communication_loss",False)}[scenario]
                if fault_code in ("manual_abort","cancelled"):
                    self._sim_test_result="incomplete"
                elif fault_code==expected[0] and off_confirmed==expected[1] and runner.plant.fault_injected:
                    self._sim_test_result="passed"
                else:
                    self._sim_test_result="failed"
            if started:
                if runner.last_attempt is not None:
                    runner.last_attempt["details"].update(fault_code=fault_code,shutdown=dict(runner.shutdown_result))
                    try:
                        await self._db(self.db.failed_attempt,run_id,runner.last_attempt,
                                       "aborted" if status=="aborted" else "failed",reason)
                    except Exception:
                        _LOGGER.exception("Could not save rejected virtual measurement")
                try:
                    await self._db(self.db.end_simulation,run_id,time.time(),status,reason,
                                   curves if status=="completed" else None,details())
                except Exception:
                    status="failed";reason="Database finalization failed"
                    if scenario!="normal":
                        self._sim_test_result="failed"
                    _LOGGER.exception("Could not finalize simulated calibration")
            self._sim_error=reason[:180];self._sim_status=status
            self._sim_shutdown="confirmed" if off_confirmed else "unconfirmed"
            self._sim_safety=runner.details()
            self._sim_quality=quality()
            self._sim_stage="idle"; self._sim_phase=None; self._sim_target=None
            self._publish()
        if cancelled:
            raise asyncio.CancelledError

    async def stop(self):
        if self._closing:
            # Shutdown/reload callbacks can overlap; let the owned task finish.
            await self.live.stop()
            return
        self._closing=True
        self.grid_cadence.close()
        if self._stop_unsub:
            self._stop_unsub()
            self._stop_unsub=None
        if self._unsub:
            self._unsub()
            self._unsub=None
        self._stop_sim=True
        await self.live.stop()
        if self._grid_search_task and not self._grid_search_task.done():
            self._grid_search_task.cancel()
            try:
                await self._grid_search_task
            except asyncio.CancelledError:
                pass
        if self._sim_task and not self._sim_task.done():
            await self._sim_task
        async with self._poll_lock:
            try:
                await self._flush_pending()
                try:
                    await self.grid_cadence.publish_if_due(self,time.time(),time.monotonic(),force=True)
                except Exception:
                    _LOGGER.exception("Unable to persist grid-cadence shutdown diagnostic")
                try:
                    await self.shadow_fast.flush(self,time.time(),time.monotonic(),"shutdown")
                except Exception:
                    _LOGGER.exception("Unable to persist capture-fast shadow shutdown diagnostic")
                try:
                    await self.shadow_guarded.flush(self,time.time(),time.monotonic(),"shutdown")
                except Exception:
                    _LOGGER.exception("Unable to persist guarded shadow shutdown diagnostic")
                await self._db(self.db.observer_event,time.time(),"shutdown",{"version":VERSION})
                events=self.observer.drift.finish_all(time.time(),"observer_shutdown")
                if events:
                    await self._db(self.db.observe,[],events,None)
            except Exception:
                _LOGGER.exception("Unable to persist observer shutdown")
