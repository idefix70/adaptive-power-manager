"""HA lifecycle for supervised real calibration.

Persistent ownership is committed before the first write. The software is
not an emergency stop; external independent hardware protection is required.
"""
from __future__ import annotations
import asyncio
import logging
import time
import uuid
from .const import VERSION, DOMAIN
from .calibration import CalibrationPlanner
from .live_config import LiveProfile
from .live_guard import LiveGuard
from .live_runner import HALiveIO, LiveRunner, LiveFault
from .measurement import MeasurementTiming

_LOGGER=logging.getLogger(__name__)
ARM_SECONDS=60

class LiveController:
    def __init__(self,manager,fingerprint):
        self.m=manager
        self.fingerprint=fingerprint
        self.guard=LiveGuard(manager.hass.config.path(DOMAIN,"live_guard.db"))
        self.marker=None
        self.guard_ok=False
        self.profile=None
        self.profile_error=None
        try:
            if manager.entry.data.get("live_enabled") is True:
                self.profile=LiveProfile.from_data(manager.entry.data.get("live_profile"))
                if not 25<=manager.limit<=95 or not 1<=manager.margin<=10 or manager.limit-manager.margin<20:
                    raise ValueError("Invalid temperature settings")
        except (ValueError,TypeError,KeyError,OverflowError) as exc:
            self.profile=None;self.profile_error=str(exc)
        self.task=None
        self.armed_until=0
        self.reconfiguring=False
        self.stop_requested=False
        self.status="locked"
        self.error=""
        self.shutdown="idle"
        self.count=0
        self.phase=None
        self.target=None
        self.stage="idle"
        self.quality=None
        self.measurement_duration=None
        self.settling_duration=None
        self.fault_details=None

    @property
    def busy(self):
        return self.task is not None and not self.task.done()

    @property
    def reconfigure_blocked(self):
        return self.busy or self.marker is not None or not self.guard_ok

    def state(self):
        if self.marker and not self.busy:
            return "interlocked"
        if not self.guard_ok or self.profile is None:
            return "locked"
        if self.busy:
            return "running" if self.status=="running" else self.status
        if self.armed_until>time.monotonic():
            return "armed"
        if self.status in ("completed","aborted","failed"):
            return self.status
        return "ready"

    def data(self):
        return dict(live_calibration=self.state(),live_stage=self.stage,live_shutdown=self.shutdown,
                    live_count=self.count,live_phase=self.phase,live_target=self.target,
                    live_error=self.error or self.profile_error,live_quality=self.quality,
                    live_fault_details=self.fault_details,
                    live_measurement_duration=self.measurement_duration,live_settling_duration=self.settling_duration,
                    live_configured=self.profile is not None,live_guard=self.marker)

    def publish(self):
        self.m._publish()

    def io(self):
        return HALiveIO(self.m.hass,self.m.mapping,self.m.boot_wall,
                        self.profile.thermal_max_age_s if self.profile else self.m.temperature_max_age)

    def runner(self):
        return LiveRunner(self.io(),self.profile,self.m.limit,self.m.margin,
                          lambda:self.stop_requested or self.m._closing or self.m._status=="database_error")

    def sim_busy(self):
        return self.m._sim_task is not None and not self.m._sim_task.done()

    async def setup(self):
        try:
            await self.m._db(self.guard.initialize)
            self.marker=await self.m._db(self.guard.get)
            self.guard_ok=True
            if self.marker:
                self.status="interlocked";self.shutdown="unconfirmed"
                self.error="Prior live run requires manual inspection"
                # A known outstanding ownership marker is the ONLY case in
                # which startup may issue zero-only shutdown commands.
                if self.marker["mapping"]==self.fingerprint:
                    self.task=self.m.hass.async_create_task(self._recover(clear=False),name=f"{DOMAIN} interrupted zero")
        except Exception:
            self.guard_ok=False;self.error="Live guard unavailable"
            _LOGGER.exception("Live calibration interlock unavailable")

    def arm(self):
        if (self.profile is None or not self.guard_ok or self.marker or self.busy or self.sim_busy()
                or self.m._closing or self.reconfiguring or self.m._status!="monitoring"):
            return False
        try:
            self.stop_requested=False
            self.runner().preflight()
        except Exception as exc:
            self.error=str(exc)[:180];self.fault_details=getattr(exc,"diagnostic",None);self.armed_until=0;self.publish();return False
        self.error="";self.fault_details=None;self.armed_until=time.monotonic()+ARM_SECONDS
        self.status="ready"
        self.publish()
        return True

    def start(self):
        if (self.profile is None or not self.guard_ok or self.marker or self.busy or self.sim_busy()
                or self.m._closing or self.reconfiguring or self.armed_until<=time.monotonic() or self.m._status!="monitoring"):
            return False
        self.armed_until=0;self.stop_requested=False
        self.status="running";self.error="";self.fault_details=None;self.shutdown="in_progress";self.count=0;self.quality=None;self.measurement_duration=None;self.settling_duration=None
        self.task=self.m.hass.async_create_task(self._run(),name=f"{DOMAIN} LIVE supervised calibration")
        self.publish()
        return True

    def abort(self):
        self.armed_until=0;self.stop_requested=True;self.publish()

    async def _run(self):
        runner=self.runner()
        planner=CalibrationPlanner(error_w=self.m.calibration_error_w,mode="live")
        timing=MeasurementTiming(self.m.calibration_error_w,self.m.adaptive_measurement)
        runner.timing=timing
        def quality():
            return timing.combined_quality(planner.quality())
        run_id=str(uuid.uuid4())
        owned=False;started=False;cancelled=False
        status="failed";reason="";curves=None
        def details():
            return {"version":VERSION,"algorithm":"measured_midpoint_v1","mode":"live",
                    "profile":self.profile.metadata(),"temperature_limit_c":self.m.limit,
                    "temperature_margin_c":self.m.margin,"shutdown":dict(runner.shutdown_result),
                    "zero_confirmations":runner.zero_confirmations,"quality":quality(),
                    "fault_details":self.fault_details}
        try:
            runner.preflight()
            await self.m._db(self.guard.reserve,run_id,self.fingerprint)
            owned=True
            self.marker={"run_id":run_id,"mapping":self.fingerprint,"state":"active","reason":""}
            await self.m._db(self.m.db.begin_live,run_id,time.time(),details())
            started=True
            while (target:=planner.next_target()) is not None:
                self.phase=target.phase;self.target=target.percentage;self.stage=target.stage
                self.publish()
                rows,command,safety=await runner.measure(target,planner.reference_boundary(target))
                measurement=safety.pop("measurement_window")
                point=planner.accept(target,rows,command,measurement)
                point["live_safety"]=safety
                await self.m._db(self.m.db.live_point,run_id,target.phase,target.stage,target.percentage,point,rows,runner.last_attempt)
                runner.last_attempt=None
                timing.record(target,measurement)
                self.quality=quality()
                self.measurement_duration=round(measurement["duration_s"],1)
                self.settling_duration=round(measurement["settling_duration_s"],1)
                self.count+=1
                self.publish()
            runner._clock()
            curves=planner.curves()
            status="completed"
        except asyncio.CancelledError:
            status="aborted";reason="cancelled";cancelled=True
        except LiveFault as exc:
            status="aborted" if exc.code=="manual_abort" else "failed";reason=str(exc)
            self.fault_details={"code":exc.code,**exc.diagnostic}
            _LOGGER.warning("Live calibration stopped: %s",reason)
        except Exception as exc:
            status="failed";reason=str(exc)[:180];self.fault_details={"code":"unexpected_error","type":type(exc).__name__};_LOGGER.exception("Live calibration failed")
        finally:
            off_confirmed=False
            if owned:
                try:
                    off_confirmed=await runner.shutdown()
                except BaseException:
                    # Even cancellation cannot justify advertising zero.
                    runner.shutdown_result={"status":"unconfirmed","reason":"cleanup_interrupted"}
                    _LOGGER.critical("Live shutdown interrupted; independent protection/manual shutdown required")
                if not off_confirmed:
                    status="failed";reason=(reason+"; " if reason else "")+"LIVE SHUTDOWN UNCONFIRMED"
                    _LOGGER.critical("Live shutdown unconfirmed; independent/manual shutdown required")
                if started:
                    if runner.last_attempt is not None:
                        self.fault_details=dict(self.fault_details or {},measurement_phase=runner.last_attempt["phase"],
                                                measurement_target=runner.last_attempt["target"],measurement_stage=runner.last_attempt["stage"])
                        runner.last_attempt["details"].update(fault_details=self.fault_details,shutdown=dict(runner.shutdown_result))
                        try:
                            await self.m._db(self.m.db.failed_attempt,run_id,runner.last_attempt,
                                             "aborted" if status=="aborted" else "failed",reason)
                        except Exception:
                            _LOGGER.exception("Could not save rejected live measurement")
                    try:
                        await self.m._db(self.m.db.end_live,run_id,time.time(),status,reason,
                            curves if status=="completed" else None,details())
                    except Exception:
                        status="failed";reason="Database finalization failed"
                        _LOGGER.exception("Live calibration finalization failed")
                try:
                    # Even a confirmed zero after an unexpected failure
                    # requires deliberate operator recovery before rearming.
                    if off_confirmed and started and status in ("completed","aborted") and not cancelled:
                        await self.m._db(self.guard.release,run_id,self.fingerprint)
                        self.marker=None
                    else:
                        await self.m._db(self.guard.latch,run_id,reason or "manual_inspection_required")
                        self.marker={"run_id":run_id,"mapping":self.fingerprint,"state":"latched","reason":reason}
                except Exception:
                    self.guard_ok=False
                    self.marker={"run_id":run_id,"mapping":self.fingerprint,"state":"latched","reason":"guard_io_error"}
                    status="failed";reason="Persistent guard error; manual inspection required"
                    _LOGGER.exception("Failed to update live guard")
                self.shutdown="confirmed" if off_confirmed else "unconfirmed"
            else:
                self.shutdown="idle"
                # Reserve may have failed with an existing marker. Never
                # overwrite it, nor issue zero commands without ownership.
                try:
                    self.marker=await self.m._db(self.guard.get)
                except Exception:
                    self.guard_ok=False
            self.status=status;self.error=reason;self.quality=quality()
            self.phase=None;self.target=None;self.stage="idle"
            self.publish()
        if cancelled:
            raise asyncio.CancelledError

    def recover(self):
        # This is deliberately labelled as a post-manual-inspection action,
        # not automatic hardware re-enable. Only zero commands are possible.
        if (not self.guard_ok or not self.marker or self.marker["mapping"]!=self.fingerprint
                or self.busy or self.sim_busy() or self.m._closing):
            return False
        self.armed_until=0
        self.task=self.m.hass.async_create_task(self._recover(clear=True),name=f"{DOMAIN} supervised zero recovery")
        return True

    async def _recover(self,clear):
        self.status="interlocked";self.shutdown="in_progress";self.publish()
        runner=self.runner()
        try:
            ok=await runner.shutdown()
            self.shutdown="confirmed" if ok else "unconfirmed"
            if ok and clear:
                await self.m._db(self.guard.release,self.marker["run_id"],self.fingerprint)
                self.marker=None;self.status="ready";self.error="";self.fault_details=None
            else:
                self.error="Manual inspection required" if ok else "LIVE SHUTDOWN UNCONFIRMED"
                if not ok:
                    _LOGGER.critical("Live recovery shutdown unconfirmed; independent/manual shutdown required")
        except BaseException:
            self.shutdown="unconfirmed";self.error="Recovery failed; manual shutdown required"
            _LOGGER.exception("Live recovery failed")
        finally:
            self.publish()

    async def stop(self):
        self.armed_until=0;self.stop_requested=True
        if self.busy:
            try:
                await self.task
            except asyncio.CancelledError:
                pass
