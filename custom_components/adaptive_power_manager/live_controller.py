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
from .pressure import PressureConfig,inspect_pressure
from .live_guard import LiveGuard
from .live_runner import HALiveIO, LiveRunner, LiveFault
from .measurement import MeasurementTiming
from .hardware_pv_test import (HardwarePVTest,prepare_test,START_EVENT as TEST_START_EVENT,
                              PHASE_EVENT as TEST_PHASE_EVENT,RESULT_EVENT as TEST_RESULT_EVENT)
from .grid_source import read_grid
from .hardware_pv_parallel import (ParallelPlan,ParallelTest,COMBINATIONS,
    START_EVENT as PARALLEL_START,POINT_EVENT as PARALLEL_POINT,RESULT_EVENT as PARALLEL_RESULT)
from .hardware_pv_cascade_live import (DynamicPlan,DynamicCascadeTest,prepare_dynamic,LEADS,
    START_EVENT as CASCADE_LIVE_START,POINT_EVENT as CASCADE_LIVE_POINT,RESULT_EVENT as CASCADE_LIVE_RESULT)
from .hardware_pv_model import load_evidence,phase_metrics,summarize
from .hardware_pv_full_range import (FullRangePlan,FullRangeTest,prepare_full_range,
    START_EVENT as FULL_START,POINT_EVENT as FULL_POINT,RESULT_EVENT as FULL_RESULT)
from .hardware_pv_extended import (ExtendedPlan,ExtendedTest,prepare_extended,
    START_EVENT as EXTENDED_START,POINT_EVENT as EXTENDED_POINT,RESULT_EVENT as EXTENDED_RESULT)
from .hardware_pv_adaptive import load_adaptive_evidence,variant_name,adaptive_phase_metrics,adaptive_summary,compare_adaptive_pair


_LOGGER=logging.getLogger(__name__)
ARM_SECONDS=60

class LiveController:
    def __init__(self,manager,fingerprint):
        self.m=manager
        self.fingerprint=fingerprint
        self.guard=LiveGuard(manager.hass.config.path(DOMAIN,"live_guard.db"))
        self.marker=None
        self.guard_ok=False
        self.alarm=None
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
        self.armed_mode=None
        self.operation=None
        self.test_plan=None
        self.test_evidence=None
        self.test_preparing=False
        self.test_status="locked"
        self.test_shutdown="idle"
        self.test_error=""
        self.test_details={}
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
        return self.busy or self.test_preparing or self.marker is not None or not self.guard_ok

    def state(self):
        if self.marker and not self.busy:
            return "interlocked"
        if not self.guard_ok or self.profile is None:
            return "locked"
        if self.busy:
            if self.operation=="hardware_test":
                return "locked"
            return "running" if self.status=="running" else self.status
        if self.armed_until>time.monotonic():
            return "armed" if self.armed_mode=="calibration" else "locked"
        if self.status in ("completed","aborted","failed"):
            return self.status
        return "ready"

    def test_state(self):
        if self.marker and not self.busy:
            return "interlocked"
        if not self.guard_ok or self.profile is None:
            return "locked"
        if self.busy and self.operation!="hardware_test":
            return "locked"
        if self.busy and self.operation=="hardware_test":
            return self.test_status
        if self.armed_until>time.monotonic():
            return "armed" if self.armed_mode in ("hardware_test","parallel_test","dynamic_cascade_test","full_range_test","extended_range_test") else "locked"
        if self.test_status in ("completed","aborted","failed"):
            return self.test_status
        return "ready"

    def data(self):
        return dict(live_calibration=self.state(),live_stage=self.stage,live_shutdown=self.shutdown,
                    live_count=self.count,live_phase=self.phase,live_target=self.target,
                    live_error=self.error or self.profile_error,live_quality=self.quality,
                    live_fault_details=self.fault_details,
                    live_measurement_duration=self.measurement_duration,live_settling_duration=self.settling_duration,
                    live_configured=self.profile is not None,live_guard=self.marker,
                    live_alarm=self.alarm is not None,live_alarm_details=self.alarm or {},
                    hardware_pv_test=self.test_state(),hardware_pv_test_shutdown=self.test_shutdown,
                    hardware_pv_test_error=self.test_error,hardware_pv_test_details=self.test_details,
                    hardware_pv_test_energy=self.test_details.get("measured_heater_energy_wh_estimate"),
                    hardware_pv_test_cost=self.test_details.get("estimated_cost_if_all_grid_eur"))

    def publish(self):
        self.m._publish()

    def pressure_config(self):
        try:return PressureConfig.from_options(getattr(self.m.entry,"options",{}))
        except (ValueError,TypeError,OverflowError) as exc:raise LiveFault("invalid_pressure_options") from exc

    def pressure_check(self,expected=None):
        cfg=self.pressure_config()
        if expected is not None and cfg!=expected:raise LiveFault("pressure_configuration_changed")
        details=inspect_pressure(self.m.hass,cfg,time.time(),self.m.boot_wall)
        if details["status"] not in ("ok","not_configured"):
            raise LiveFault(details["status"],diagnostic=details)
        return details

    def io(self):
        try:expected=self.pressure_config()
        except LiveFault:expected=None
        return HALiveIO(self.m.hass,self.m.mapping,self.m.boot_wall,
                        self.profile.thermal_max_age_s if self.profile else self.m.temperature_max_age,
                        pressure_guard=lambda:self.pressure_check(expected),
                        stop_requested=lambda:self.stop_requested or self.m._closing or self.m._status=="database_error")

    def announce_alarm(self,reason,fault,run_id):
        # Notify immediately, without delaying the zero-only shutdown with a
        # storage operation. An outstanding ownership marker also survives a
        # crash before the alarm can be committed.
        timestamp=self.alarm.get("timestamp") if self.alarm and self.alarm.get("run_id")==run_id else time.time()
        self.alarm={"code":fault.get("code","live_shutdown_unconfirmed"),"reason":reason,
                    "fault_details":fault,"run_id":run_id,"timestamp":timestamp}
        self.publish()

    async def raise_alarm(self,reason,fault,run_id):
        self.announce_alarm(reason,fault,run_id)
        try:await self.m._db(self.guard.set_alarm,self.alarm)
        except Exception:
            self.guard_ok=False
            _LOGGER.exception("Persistent alarm unavailable; live control locked")
        self.publish()

    async def acknowledge_alarm(self):
        if not self.alarm or self.busy or self.test_preparing or self.marker or not self.guard_ok or self.sim_busy() or self.m._closing or not self.profile:
            return False
        # Quittierung is not rearming or permitting actual commands.
        try:
            self.armed_until=0;self.armed_mode=None;self.stop_requested=False
            if self.alarm.get("code") in ("pressure_high","invalid_pressure_data","pressure_configuration_changed","invalid_pressure_options") and not self.pressure_config().configured:
                raise LiveFault("pressure_configuration_required")
            self.runner().preflight()
            await self.m._db(self.guard.clear_alarm)
            self.alarm=None
            self.publish()
            return True
        except Exception as exc:
            self.error=str(exc)[:180];self.publish()
            return False

    def runner(self):
        return LiveRunner(self.io(),self.profile,self.m.limit,self.m.margin,
                          lambda:self.stop_requested or self.m._closing or self.m._status=="database_error")

    def sim_busy(self):
        return self.m._sim_task is not None and not self.m._sim_task.done()

    async def setup(self):
        try:
            await self.m._db(self.guard.initialize)
            self.marker=await self.m._db(self.guard.get)
            self.alarm=await self.m._db(self.guard.get_alarm)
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
            self.alarm={"code":"guard_unavailable","reason":self.error,"timestamp":time.time()}
            _LOGGER.exception("Live calibration interlock unavailable")

    def arm(self):
        if (self.profile is None or not self.guard_ok or self.marker or self.busy or self.test_preparing or self.sim_busy()
                or self.m._closing or self.reconfiguring or self.m._status!="monitoring"):
            return False
        try:
            self.stop_requested=False
            self.runner().preflight()
        except Exception as exc:
            self.error=str(exc)[:180];self.fault_details=getattr(exc,"diagnostic",None);self.armed_until=0;self.publish();return False
        self.error="";self.fault_details=None;self.armed_until=time.monotonic()+ARM_SECONDS
        self.armed_mode="calibration";self.test_plan=None;self.test_evidence=None
        self.status="ready"
        self.publish()
        return True

    def start(self):
        if (self.profile is None or not self.guard_ok or self.marker or self.busy or self.sim_busy()
                or self.m._closing or self.reconfiguring or self.armed_mode!="calibration"
                or self.armed_until<=time.monotonic() or self.m._status!="monitoring"):
            return False
        self.armed_until=0;self.stop_requested=False
        self.armed_mode=None;self.operation="calibration"
        self.status="running";self.error="";self.fault_details=None;self.shutdown="in_progress";self.count=0;self.quality=None;self.measurement_duration=None;self.settling_duration=None
        self.task=self.m.hass.async_create_task(self._run(),name=f"{DOMAIN} LIVE supervised calibration")
        self.publish()
        return True

    def abort(self):
        self.armed_until=0;self.armed_mode=None;self.stop_requested=True;self.publish()

    def _test_available(self,allow_preparing=False):
        pending=getattr(self.m,"_grid_search_task",None)
        return bool(self.profile and self.guard_ok and not self.marker and not self.busy and not self.sim_busy()
                    and (allow_preparing or not self.test_preparing)
                    and not self.m._closing and not self.reconfiguring and self.m._status=="monitoring"
                    and not getattr(self.m,"_analysis_running",False) and not (pending and not pending.done()))

    def _hardware_test(self,plan,evidence=None):
        def settings_ok():
            try:
                return prepare_test(self.m,self.profile,plan.profile_name,plan.strategy_name)==plan
            except Exception:
                return False
        def grid(wall):
            return read_grid(self.m.hass,plan.config,wall,self.m.boot_wall)
        def progress(data):
            self.test_details.update(data)
            self.publish()
        return HardwarePVTest(self.runner(),plan,grid,settings_ok,progress,evidence)

    def test_arm(self):
        if not self._test_available():
            return False
        # Separate, expiring authorization; does not initialize ownership
        # or issue any command. The calibration start button is not usable
        # with this authorization (and vice versa).
        self.armed_until=0
        self.armed_mode=None
        self.test_plan=None
        self.test_evidence=None
        self.stop_requested=False
        try:
            plan=prepare_test(self.m,self.profile)
            self._hardware_test(plan).preflight()
        except Exception as exc:
            self.test_error=str(exc)[:180]
            self.test_status="failed"
            self.test_details={"fault_details":getattr(exc,"diagnostic",{})}
            self.publish()
            return False
        self.test_plan=plan
        self.armed_mode="hardware_test"
        self.armed_until=time.monotonic()+ARM_SECONDS
        self.test_error=""
        self.test_status="ready"
        self.test_shutdown="idle"
        self.test_details={"plan":plan.metadata(),"variant":"reference_nominal"}
        self.publish()
        return True

    async def test_arm_measured(self,profile_name="reference_steps",strategy_name="default"):
        """Explicit alternative authorization; model is loaded off-loop only
        while no heater is owned. No silent nominal fallback or writes."""
        if not self._test_available():
            return False
        self.armed_until=0;self.armed_mode=None;self.test_plan=None;self.test_evidence=None
        self.test_preparing=True;self.stop_requested=False
        try:
            plan=prepare_test(self.m,self.profile,profile_name,strategy_name)
            loader=load_evidence if strategy_name=="default" else load_adaptive_evidence
            evidence=await self.m._db(loader,self.m.db,plan,self.profile,self.m.limit,self.m.margin)
            if (self.stop_requested or not self._test_available(allow_preparing=True) or
                    prepare_test(self.m,self.profile,plan.profile_name,plan.strategy_name)!=plan):
                raise LiveFault("test_preparation_cancelled_or_changed")
            self._hardware_test(plan,evidence).preflight()
            self.test_plan=plan;self.test_evidence=evidence
            self.armed_mode="hardware_test";self.armed_until=time.monotonic()+ARM_SECONDS
            self.test_status="ready";self.test_shutdown="idle";self.test_error=""
            self.test_details={"plan":plan.metadata(),"variant":variant_name(plan,evidence), "model":evidence.metadata()}
            return True
        except Exception as exc:
            self.test_status="failed";self.test_error=str(exc)[:180]
            self.test_details={"variant":("measured_variable_"+strategy_name if strategy_name!="default" else
                              "measured_feedback" if profile_name=="reference_steps" else "measured_variable"),"fault_details":getattr(exc,"diagnostic",{})}
            return False
        finally:
            self.test_preparing=False
            self.publish()

    def test_start(self):
        if (not self._test_available() or self.armed_mode!="hardware_test"
                or self.armed_until<=time.monotonic() or self.test_plan is None):
            return False
        plan=self.test_plan
        evidence=self.test_evidence
        self.armed_until=0
        self.armed_mode=None
        self.test_plan=None
        self.test_evidence=None
        try:
            if prepare_test(self.m,self.profile,plan.profile_name,plan.strategy_name)!=plan:
                raise LiveFault("test_settings_changed")
        except Exception as exc:
            self.test_error=str(exc)[:180]
            self.test_status="failed"
            self.publish()
            return False
        self.stop_requested=False
        self.operation="hardware_test"
        self.test_status="running"
        self.test_shutdown="in_progress"
        self.test_error=""
        self.test_details={"plan":plan.metadata(),"variant":variant_name(plan,evidence),
            "model":evidence.metadata() if evidence else None}
        self.task=self.m.hass.async_create_task(self._run_hardware_test(plan,evidence),name=f"{DOMAIN} supervised PV hardware test")
        self.publish()
        return True

    def test_abort(self):
        if self.test_preparing or (self.operation=="hardware_test" and self.busy) or self.armed_mode in ("hardware_test","parallel_test","dynamic_cascade_test","full_range_test","extended_range_test"):
            self.abort()

    def _parallel_test(self,plan,evidence):
        def settings_ok():
            try:
                return (prepare_test(self.m,self.profile,"variable_steps","adaptive_750")==plan.base
                    and (not isinstance(plan,(FullRangePlan,ExtendedPlan)) or self.pressure_config()==plan.pressure_config))
            except Exception:
                return False
        def grid(wall):
            return read_grid(self.m.hass,plan.base.config,wall,self.m.boot_wall)
        def progress(data):
            self.test_details.update(data)
            self.publish()
        cls=ExtendedTest if isinstance(plan,ExtendedPlan) else FullRangeTest if isinstance(plan,FullRangePlan) else DynamicCascadeTest if isinstance(plan,DynamicPlan) else ParallelTest
        return cls(self.runner(),plan,grid,settings_ok,progress,evidence)

    async def test_arm_parallel(self,dynamic_budget=None):
        if not self._test_available():
            return False
        self.armed_until=0;self.armed_mode=None;self.test_plan=None;self.test_evidence=None
        self.test_preparing=True;self.stop_requested=False
        try:
            base=prepare_test(self.m,self.profile,"variable_steps","adaptive_750")
            evidence=await self.m._db(load_adaptive_evidence,self.m.db,base,self.profile,self.m.limit,self.m.margin)
            if (self.stop_requested or not self._test_available(allow_preparing=True) or
                    prepare_test(self.m,self.profile,"variable_steps","adaptive_750")!=base):
                raise LiveFault("test_preparation_cancelled_or_changed")
            if dynamic_budget is None:
                plan=ParallelPlan.from_evidence(base,self.profile,evidence)
            else:
                plan=await self.m._db(prepare_dynamic,self.m.db,base,self.profile,self.m.limit,self.m.margin,
                                      evidence,dynamic_budget)
                if (self.stop_requested or not self._test_available(allow_preparing=True) or
                        prepare_test(self.m,self.profile,"variable_steps","adaptive_750")!=base):
                    raise LiveFault("test_preparation_cancelled_or_changed")
            self._parallel_test(plan,evidence).preflight()
            self.test_plan=plan;self.test_evidence=evidence
            self.armed_mode="parallel_test" if dynamic_budget is None else "dynamic_cascade_test"
            self.armed_until=time.monotonic()+ARM_SECONDS
            self.test_status="ready";self.test_shutdown="idle";self.test_error=""
            self.test_details={"plan":plan.metadata(),"variant":"parallel_comparison" if dynamic_budget is None else "dynamic_cascade"}
            return True
        except Exception as exc:
            self.test_status="failed";self.test_error=str(exc)[:180]
            self.test_details={"variant":"parallel_comparison" if dynamic_budget is None else "dynamic_cascade","fault_details":getattr(exc,"diagnostic",{})}
            return False
        finally:
            self.test_preparing=False
            self.publish()

    async def test_arm_full(self,extended=False):
        if not self._test_available() or self.alarm:return False
        self.armed_until=0;self.armed_mode=None;self.test_plan=None;self.test_evidence=None
        self.test_preparing=True;self.stop_requested=False
        try:
            pressure=self.pressure_config()
            if not (pressure.configured and pressure.hydraulic_confirmed and pressure.full_parallel_confirmed):
                raise LiveFault("full_range_approved_profile_and_pressure_required")
            self.pressure_check(pressure)
            base=prepare_test(self.m,self.profile,"variable_steps","adaptive_750")
            plan,evidence=await self.m._db(prepare_extended if extended else prepare_full_range,self.m.db,base,self.profile,
                                             self.m.limit,self.m.margin,pressure)
            if (self.stop_requested or not self._test_available(allow_preparing=True) or self.alarm
                or self.pressure_config()!=pressure or prepare_test(self.m,self.profile,"variable_steps","adaptive_750")!=base):
                raise LiveFault("test_preparation_cancelled_or_changed")
            self._parallel_test(plan,evidence).preflight()
            self.test_plan=plan;self.test_evidence=evidence;self.armed_mode="extended_range_test" if extended else "full_range_test"
            self.armed_until=time.monotonic()+ARM_SECONDS
            self.test_status="ready";self.test_shutdown="idle";self.test_error=""
            self.test_details={"plan":plan.status_metadata() if extended else plan.metadata(),"variant":"extended_dynamic_cascade" if extended else "full_range_characterization"}
            return True
        except Exception as exc:
            self.test_status="failed";self.test_error=str(exc)[:180]
            self.test_details={"variant":"extended_dynamic_cascade" if extended else "full_range_characterization","fault_details":getattr(exc,"diagnostic",{})}
            return False
        finally:
            self.test_preparing=False;self.publish()

    def test_start_full(self,extended=False):
        return self.test_start_parallel(full=not extended,extended=extended)

    def test_start_parallel(self,dynamic=False,full=False,extended=False):
        dynamic=dynamic or extended
        expected="extended_range_test" if extended else "full_range_test" if full else "dynamic_cascade_test" if dynamic else "parallel_test"
        if (not self._test_available() or (full or extended) and self.alarm or self.armed_mode!=expected
                or self.armed_until<=time.monotonic() or self.test_plan is None):
            return False
        plan,evidence=self.test_plan,self.test_evidence
        self.armed_until=0;self.armed_mode=None;self.test_plan=None;self.test_evidence=None
        try:
            if (prepare_test(self.m,self.profile,"variable_steps","adaptive_750")!=plan.base
                or (full or extended) and (not isinstance(plan,ExtendedPlan if extended else FullRangePlan) or self.pressure_config()!=plan.pressure_config)):
                raise LiveFault("test_settings_changed")
            if full or extended:self._parallel_test(plan,evidence).preflight()
        except Exception as exc:
            self.test_error=str(exc)[:180];self.test_status="failed";self.publish();return False
        self.stop_requested=False;self.operation="hardware_test";self.test_status="running"
        self.test_shutdown="in_progress";self.test_error=""
        self.test_details={"plan":plan.status_metadata() if extended else plan.metadata(),"variant":"extended_dynamic_cascade" if extended else "full_range_characterization" if full else "dynamic_cascade" if dynamic else "parallel_comparison"}
        self.test_details.update({"completed_full_steps":0,"total_full_steps":sum(2*len(x) for x in plan.up_levels)} if full else {"completed_cycles":0,"total_cycles":len(LEADS)} if dynamic else
            {"completed_combinations":0,"total_combinations":len(COMBINATIONS)})
        self.task=self.m.hass.async_create_task(self._run_parallel_test(plan,evidence),
            name=f"{DOMAIN} supervised parallel comparison")
        self.publish()
        return True

    async def _run_parallel_test(self,plan,evidence):
        dynamic=isinstance(plan,DynamicPlan);full=isinstance(plan,FullRangePlan);extended=isinstance(plan,ExtendedPlan)
        start_event,point_event,result_event=(EXTENDED_START,EXTENDED_POINT,EXTENDED_RESULT) if extended else (FULL_START,FULL_POINT,FULL_RESULT) if full else (CASCADE_LIVE_START,CASCADE_LIVE_POINT,CASCADE_LIVE_RESULT) if dynamic else (PARALLEL_START,PARALLEL_POINT,PARALLEL_RESULT)
        steps=(0,) if full else range(len(LEADS)) if dynamic else COMBINATIONS
        run_id=str(uuid.uuid4())
        self.test_details["run_id"]=run_id
        experiment=None;owned=False;started=False;cancelled=False
        status="failed";reason="";fault={};off_confirmed=False
        try:
            experiment=self._parallel_test(plan,evidence)
            experiment.preflight()
            await self.m._db(self.guard.reserve,run_id,self.fingerprint)
            owned=True
            self.marker={"run_id":run_id,"mapping":self.fingerprint,"state":"active","reason":""}
            await self.m._db(self.m.db.observer_event,time.time(),start_event,
                {"version":VERSION,"run_id":run_id,"plan":plan.metadata(),"model":evidence.metadata(),
                 "profile":self.profile.metadata(),"temperature_limit_c":self.m.limit,
                 "temperature_margin_c":self.m.margin,"eligible_for_live_control":False,
                 "eligible_for_live_curve":False})
            started=True
            experiment.preflight()
            await experiment.zero()
            for combo in steps:
                experiment._clock()
                experiment.authorize()
                self.test_details["cycle" if dynamic else "combination"]=combo+1 if dynamic else combo
                self.publish()
                result=await experiment.point(combo)
                await self.m._db(self.m.db.observer_event,time.time(),point_event,
                    {"run_id":run_id,"point":result,"energy":experiment.io.energy(),
                     "raw":experiment.io.rows,"commands":experiment.io.commands,
                     "shutdown":dict(experiment.runner.shutdown_result),
                     "eligible_for_live_control":False,"eligible_for_live_curve":False})
                experiment.io.rows=[];experiment.io.commands=[]
            experiment._clock()
            status="completed"
        except asyncio.CancelledError:
            status="aborted";reason="cancelled";cancelled=True
        except LiveFault as exc:
            status="aborted" if exc.code=="manual_abort" else "failed"
            reason=str(exc);fault={"code":exc.code,**exc.diagnostic}
            _LOGGER.warning("Parallel test stopped: %s",reason)
        except Exception as exc:
            reason=str(exc)[:180];fault={"code":"unexpected_error","type":type(exc).__name__}
            if owned and (full or extended):self.announce_alarm(reason,fault,run_id)
            _LOGGER.exception("Parallel test failed")
        finally:
            if owned and experiment is not None:
                try:
                    off_confirmed=await experiment.shutdown()
                except BaseException:
                    experiment.runner.shutdown_result={"status":"unconfirmed","reason":"cleanup_interrupted"}
                    _LOGGER.critical("Parallel shutdown interrupted; independent protection/manual shutdown required")
                if not off_confirmed:
                    status="failed";reason=(reason+"; " if reason else "")+"LIVE SHUTDOWN UNCONFIRMED"
                    _LOGGER.critical("Parallel zero unconfirmed; independent protection/manual shutdown required")
                if experiment.io.dropped:
                    status="failed";reason=(reason+"; " if reason else "")+"test_recording_failed"
                comparison=experiment.comparison()
                if (full or extended) and status=="completed" and not comparison["coverage_passed"]:
                    status="failed";reason="extended_range_coverage_incomplete" if extended else "full_range_coverage_incomplete"
                if started:
                    try:
                        await self.m._db(self.m.db.observer_event,time.time(),result_event,
                            {"run_id":run_id,"status":status,"reason":reason,"fault_details":fault,
                             "plan":plan.metadata(),"comparison":comparison,"energy":experiment.io.energy(),
                             "shutdown":dict(experiment.runner.shutdown_result),"raw":experiment.io.rows,
                             "commands":experiment.io.commands,"eligible_for_live_control":False,
                             "eligible_for_live_curve":False})
                    except Exception:
                        status="failed";reason="Parallel test database finalization failed"
                        _LOGGER.exception("Parallel test finalization failed")
                try:
                    if off_confirmed and started and status in ("completed","aborted") and not cancelled:
                        await self.m._db(self.guard.release,run_id,self.fingerprint)
                        self.marker=None
                    else:
                        await self.m._db(self.guard.latch,run_id,reason or "manual_inspection_required")
                        self.marker={"run_id":run_id,"mapping":self.fingerprint,"state":"latched","reason":reason}
                except Exception:
                    self.guard_ok=False;status="failed";reason="Persistent guard error; manual inspection required"
                    self.marker={"run_id":run_id,"mapping":self.fingerprint,"state":"latched","reason":"guard_io_error"}
                    _LOGGER.exception("Parallel test ownership finalization failed")
                self.test_shutdown="confirmed" if off_confirmed else "unconfirmed"
                self.test_details.update(experiment.io.energy(),comparison={k:v for k,v in comparison.items() if k!="points"} if (full or extended) else comparison,shutdown=dict(experiment.runner.shutdown_result))
                if full:self.test_details["completed_full_steps"]=len(experiment.completed_steps)
                else:self.test_details["completed_cycles" if dynamic else "completed_combinations"]=len(experiment.points)
            else:
                self.test_shutdown="idle"
                try:
                    self.marker=await self.m._db(self.guard.get)
                except Exception:
                    self.guard_ok=False
            self.test_status=status;self.test_error=reason
            self.test_details.update(fault_details=fault,combination=None,cycle=None)
            if owned and (status=="failed" and (full or extended or fault.get("code") in ("pressure_high","invalid_pressure_data","pressure_configuration_changed","invalid_pressure_options")) or not off_confirmed):
                await self.raise_alarm(reason,fault,run_id)
            self.publish()
        if cancelled:
            raise asyncio.CancelledError

    @staticmethod
    def _compact_test_comparison(comparison):
        # Full per-step evidence is kept in observer.db; avoid huge Recorder
        # state attributes when comparing three complete profiles.
        if comparison is None:return None
        compact=dict(comparison)
        for k in ("current","reference","previous_measured"):
            row=compact.get(k)
            if row:
                compact[k]=dict(row,phases=[{a:b for a,b in p.items() if a!="steps"} for p in row.get("phases",[])])
        return compact

    async def _run_hardware_test(self,plan,evidence=None):
        run_id=str(uuid.uuid4())
        self.test_details["run_id"]=run_id
        experiment=None
        owned=False
        started=False
        cancelled=False
        status="failed"
        reason=""
        fault={}
        off_confirmed=False
        metrics=[]
        comparison=None
        variant=variant_name(plan,evidence)
        try:
            experiment=self._hardware_test(plan,evidence)
            experiment.preflight()
            await self.m._db(self.guard.reserve,run_id,self.fingerprint)
            owned=True
            self.marker={"run_id":run_id,"mapping":self.fingerprint,"state":"active","reason":""}
            await self.m._db(self.m.db.observer_event,time.time(),TEST_START_EVENT,
                {"version":VERSION,"run_id":run_id,"mode":"supervised_hardware_test",
                 "plan":plan.metadata(),"variant":variant,"model":evidence.metadata() if evidence else None,
                 "profile":self.profile.metadata(),"temperature_limit_c":self.m.limit,
                 "temperature_margin_c":self.m.margin,"eligible_for_live_curve":False,
                 "eligible_for_live_control":False})
            started=True
            # Initial durable marker and start record are prerequisites to
            # *every* nonzero test command. Check again after awaited I/O.
            experiment.preflight()
            experiment.authorize()
            await experiment._zero("initial_confirmed_zero")
            for phase in (1,2,3):
                await experiment.run_phase(phase)
                # Only persist a phase batch when ALL phases have confirmed
                # zero. No database waits are introduced while a heater is
                # authorized nonzero. An error prevents the next phase.
                batch={"run_id":run_id,"phase":phase,"mode":"supervised_hardware_test","variant":variant,
                    "phase_start_mono":experiment.phase_start,"profile_name":plan.profile_name,
                    "eligible_for_live_curve":False,"eligible_for_live_control":False,
                    "completed_phases":list(experiment.completed),"energy":experiment.io.energy(),
                    "raw":experiment.io.rows,"commands":experiment.io.commands,"transitions":experiment.transitions}
                if plan.strategy_name!="default":
                    batch["strategy_name"]=plan.strategy_name
                    batch["profile_metrics"]=adaptive_phase_metrics(batch,plan)
                else:
                    batch["profile_metrics"]=phase_metrics(batch,plan)
                metrics.append(batch["profile_metrics"])
                await self.m._db(self.m.db.observer_event,time.time(),TEST_PHASE_EVENT,batch)
                experiment.io.rows=[]
                experiment.io.commands=[]
                experiment.transitions=[]
            experiment._clock()
            status="completed"
        except asyncio.CancelledError:
            status="aborted";reason="cancelled";cancelled=True
        except LiveFault as exc:
            status="aborted" if exc.code in ("manual_abort","test_energy_budget_reached") else "failed"
            reason=str(exc)
            fault={"code":exc.code,**exc.diagnostic}
            _LOGGER.warning("PV hardware test stopped: %s",reason)
        except Exception as exc:
            status="failed";reason=str(exc)[:180];fault={"code":"unexpected_error","type":type(exc).__name__}
            _LOGGER.exception("PV hardware test failed")
        finally:
            if owned and experiment is not None:
                try:
                    off_confirmed=await experiment.shutdown()
                except BaseException:
                    experiment.runner.shutdown_result={"status":"unconfirmed","reason":"cleanup_interrupted"}
                    _LOGGER.critical("PV test shutdown interrupted; independent protection/manual shutdown required")
                if not off_confirmed:
                    status="failed"
                    reason=(reason+"; " if reason else "")+"LIVE SHUTDOWN UNCONFIRMED"
                    _LOGGER.critical("PV test zero not confirmed; independent protection/manual shutdown required")
                if experiment.io.dropped:
                    status="failed"
                    reason=(reason+"; " if reason else "")+"test_recording_failed"
                if started:
                    try:
                        result=adaptive_summary(metrics) if plan.strategy_name!="default" else summarize(metrics)
                        result["profile_name"]=plan.profile_name
                        # Separate rapid-change profile is never compared as
                        # if it were the same synthetic energy opportunity.
                        baseline=evidence.baseline if evidence and plan.profile_name=="reference_steps" else None
                        prior=evidence.previous_measured if evidence and plan.profile_name=="reference_steps" else None
                        comparison={"current":result,"reference":baseline,"matched":False,
                                    "previous_measured":prior,"matched_previous_measured":False}
                        complete=status=="completed" and off_confirmed and result["complete"]
                        if complete and baseline and baseline["complete"] and baseline.get("profile_name","reference_steps")==plan.profile_name:
                            comparison.update(matched=True,capture_delta_percentage_points=round(result["capture_pct"]-baseline["capture_pct"],3),
                                fictional_import_delta_wh=round(result["fictional_import_wh"]-baseline["fictional_import_wh"],5))
                        if complete and prior and prior["complete"] and prior.get("profile_name","reference_steps")==plan.profile_name:
                            comparison.update(matched_previous_measured=True,
                                capture_delta_previous_measured_pp=round(result["capture_pct"]-prior["capture_pct"],3),
                                fictional_import_delta_previous_measured_wh=round(result["fictional_import_wh"]-prior["fictional_import_wh"],5))
                        if plan.profile_name=="variable_steps":comparison["reason"]="different_profile_not_directly_comparable"
                        if plan.strategy_name!="default":
                            comparison["adaptive_pair"]={"status":"current_incomplete"}
                            if complete:
                                # All three phases are already confirmed off.
                                # A reporting error must never cause a new
                                # command or silently turn into a match.
                                try:
                                    comparison["adaptive_pair"]=await self.m._db(compare_adaptive_pair,
                                        self.m.db,plan,self.profile,self.m.limit,self.m.margin,evidence,
                                        run_id,result,experiment.io.energy())
                                except Exception:
                                    comparison["adaptive_pair"]={"status":"comparison_unavailable"}
                                    _LOGGER.exception("Cannot compare completed adaptive test pair")
                        await self.m._db(self.m.db.observer_event,time.time(),TEST_RESULT_EVENT,
                            {"run_id":run_id,"mode":"supervised_hardware_test","status":status,"reason":reason,
                             "plan":plan.metadata(),"variant":variant,"model":evidence.metadata() if evidence else None,
                             "comparison":comparison,"fault_details":fault,"completed_phases":list(experiment.completed),
                             "shutdown":dict(experiment.runner.shutdown_result),"energy":experiment.io.energy(),
                             "raw":experiment.io.rows,"commands":experiment.io.commands,"transitions":experiment.transitions,
                             "eligible_for_live_control":False,"eligible_for_live_curve":False})
                    except Exception:
                        status="failed";reason="Test database finalization failed"
                        _LOGGER.exception("PV test finalization failed")
                try:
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
                    _LOGGER.exception("PV test ownership finalization failed")
                self.test_shutdown="confirmed" if off_confirmed else "unconfirmed"
            else:
                self.test_shutdown="idle"
                try:
                    self.marker=await self.m._db(self.guard.get)
                except Exception:
                    self.guard_ok=False
            self.test_status=status
            self.test_error=reason
            if experiment is not None:
                self.test_details.update(experiment.io.energy(),completed_phases=list(experiment.completed),
                    shutdown=dict(experiment.runner.shutdown_result),fault_details=fault,
                    requested_pct=0. if off_confirmed else None,phase=None,comparison=self._compact_test_comparison(comparison))
            if owned and (not off_confirmed or fault.get("code") in ("pressure_high","invalid_pressure_data","pressure_configuration_changed","invalid_pressure_options")):
                await self.raise_alarm(reason,fault,run_id)
            self.publish()
        if cancelled:
            raise asyncio.CancelledError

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
            if owned and (not off_confirmed or (self.fault_details or {}).get("code") in ("pressure_high","invalid_pressure_data","pressure_configuration_changed","invalid_pressure_options")):
                await self.raise_alarm(reason,self.fault_details or {},run_id)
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
