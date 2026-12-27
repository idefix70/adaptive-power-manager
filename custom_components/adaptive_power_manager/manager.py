"""Native HA polling and local asynchronous lifecycle; no actuator service calls."""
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
from .telemetry import reading, preflight
from .calibration import CalibrationPlanner, SimulatedPlant

_LOGGER=logging.getLogger(__name__)

class Manager(DataUpdateCoordinator):
    def __init__(self,hass:HomeAssistant,entry):
        super().__init__(hass,_LOGGER,name=DOMAIN,config_entry=entry)
        self.entry=entry
        self.mapping=dict(entry.data["entities"])
        # Preserve on update/reinstall; isolate datasets if channel mapping changes.
        fingerprint=hashlib.sha256(json.dumps(self.mapping,sort_keys=True).encode()).hexdigest()[:16]
        self.db=Database(hass.config.path(DOMAIN,fingerprint))
        self.observer=Observer()
        self.boot_wall=time.time()
        self.limit=float(entry.data["temperature_limit_c"])
        self.margin=float(entry.data["temperature_margin_c"])
        # v0.1.0 entries need no reconfiguration or database-path change.
        self.temperature_max_age=int(entry.data.get("temperature_max_age_s",DEFAULT_TEMPERATURE_MAX_AGE))
        self.calibration_error_w=float(entry.data.get("calibration_error_w",DEFAULT_CALIBRATION_ERROR_W))
        self._poll_lock=asyncio.Lock()
        self._db_lock=asyncio.Lock()
        self._pending=None
        self._unsub=None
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
        self._last_ages={"bottom":None,"top":None}
        self._temperature_status={"bottom":"waiting_for_report","top":"waiting_for_report"}
        self._sim_run_id=None

    async def _db(self,func,*args):
        async with self._db_lock:
            return await self.hass.async_add_executor_job(func,*args)

    async def start(self):
        await self._db(self.db.initialize)
        await self._db(self.db.observer_event,time.time(),"startup",{"version":VERSION,
            "source_count":len(self.mapping),"live_calibration_supported":LIVE_CALIBRATION_SUPPORTED,
            "electric_max_age_s":ELECTRIC_MAX_AGE,"temperature_max_age_s":self.temperature_max_age,
            "calibration_error_w":self.calibration_error_w})
        await self._poll(None)
        self._unsub=async_track_time_interval(self.hass,self._poll,timedelta(seconds=POLL_SECONDS))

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
            calibration_quality_status=(self._sim_quality["status"] if self._sim_status=="completed" and self._sim_quality
                                        else "idle" if self._sim_status=="idle" else "incomplete"),
            calibration_error_w=self.calibration_error_w,temperature_max_age_s=self.temperature_max_age,
            live_calibration="locked"))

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
            self._publish()

    async def start_simulation(self):
        if self._closing or self._sim_task is not None and not self._sim_task.done():
            return False
        self._stop_sim=False
        self._sim_status="running"; self._sim_count=0; self._sim_stage="coarse"
        self._sim_phase=None; self._sim_target=None; self._sim_error=""; self._sim_quality=None
        self._publish()
        self._sim_task=self.hass.async_create_task(self._run_simulation(),name=f"{DOMAIN} simulation")
        return True

    async def abort_simulation(self):
        self._stop_sim=True

    async def _run_simulation(self):
        run_id=str(uuid.uuid4())
        self._sim_run_id=run_id
        started=False
        planner=CalibrationPlanner(error_w=self.calibration_error_w)
        def details():
            return {"version":VERSION,"algorithm":"measured_midpoint_v1","quality":planner.quality()}
        plant=SimulatedPlant()
        try:
            await self._db(self.db.begin_simulation,run_id,time.time(),details())
            started=True
            while not self._stop_sim and (target:=planner.next_target()) is not None:
                rows,command=plant.window(target,self.limit,self.margin)
                point=planner.accept(target,rows,command)
                await self._db(self.db.simulation_point,run_id,target.phase,target.stage,target.percentage,point,rows)
                self._sim_count+=1; self._sim_phase=target.phase
                self._sim_stage=target.stage; self._sim_target=target.percentage
                self._publish()
                # Yield so the observer and abort button remain responsive. Virtual time only.
                await asyncio.sleep(.035)
            plant.off()
            if self._stop_sim:
                await self._db(self.db.end_simulation,run_id,time.time(),"aborted","Manual stop or unload",None,details())
                self._sim_status="aborted"
            else:
                await self._db(self.db.end_simulation,run_id,time.time(),"completed","",planner.curves(),details())
                self._sim_status="completed"
        except asyncio.CancelledError:
            if started:
                await self._db(self.db.end_simulation,run_id,time.time(),"aborted","Cancelled",None,details())
            self._sim_status="aborted"
            raise
        except Exception as exc:
            self._sim_status="failed"
            self._sim_error=str(exc)[:180]
            if started:
                try:
                    await self._db(self.db.end_simulation,run_id,time.time(),"failed",self._sim_error,None,details())
                except Exception:
                    _LOGGER.exception("Could not finalize simulated calibration")
            _LOGGER.exception("Simulation failed")
        finally:
            self._sim_quality=planner.quality()
            self._sim_stage="idle"; self._sim_phase=None; self._sim_target=None
            self._publish()

    async def stop(self):
        self._closing=True
        if self._unsub:
            self._unsub()
            self._unsub=None
        self._stop_sim=True
        if self._sim_task and not self._sim_task.done():
            await self._sim_task
        async with self._poll_lock:
            try:
                await self._flush_pending()
                await self._db(self.db.observer_event,time.time(),"shutdown",{"version":VERSION})
            except Exception:
                _LOGGER.exception("Unable to persist observer shutdown")
