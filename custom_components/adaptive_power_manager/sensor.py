"""Read-only status and diagnostic entities."""
from homeassistant.components.sensor import SensorEntity,SensorDeviceClass
from homeassistant.const import EntityCategory
from .entity import APMEntity
from .const import PHASES
from .drift import STATES
from .history_analysis import STATES as ANALYSIS_STATES

ENUMS={
 "shadow_cascade":["disabled","waiting_for_reserve","waiting_for_data","blocked","active","zero_wait","idle","storage_error","config_error"],
 "shadow_guarded":["disabled","waiting_for_reserve","waiting_for_data","waiting_for_evidence","blocked","active","zero_wait","idle","storage_error","config_error","model_fault"],
 "shadow_capture_fast":["disabled","waiting_for_reserve","waiting_for_data","blocked","active","zero_wait","idle","storage_error","config_error"],
 "observer_status":["starting","monitoring","database_error"],
 "meter_freeze":["collecting","monitoring","suspected","unavailable"],
 "grid_report_cadence":["not_configured","waiting_for_data","collecting","ready","limited","error"],
 "temperature_bottom_status":["waiting_for_report","unknown","unavailable","invalid_value","invalid_unit","implausible","future_report","stale_report","fresh"],
 "temperature_top_status":["waiting_for_report","unknown","unavailable","invalid_value","invalid_unit","implausible","future_report","stale_report","fresh"],
 "preflight":["telemetry_invalid","not_zero","temperature_invalid","temperature_high","telemetry_ok"],
 "calibration_status":["idle","running","completed","aborted","failed"],
 "calibration_stage":["idle","coarse","check","refine","fine","half"],
 "calibration_quality_status":["idle","incomplete","checked","limited"],
 "calibration_shutdown":["idle","in_progress","confirmed","unconfirmed"],
 "calibration_fault_test_result":["idle","in_progress","passed","failed","incomplete"],
 "live_calibration":["locked","ready","armed","running","completed","aborted","failed","interlocked"],
 "hardware_pv_test":["locked","ready","armed","running","completed","aborted","failed","interlocked"],
 "hardware_pv_test_shutdown":["idle","in_progress","confirmed","unconfirmed"],
 "live_stage":["idle","coarse","check","refine"],
 "live_shutdown":["idle","in_progress","confirmed","unconfirmed"],
}

ENUMS.update({f"drift_l{p}":list(STATES) for p in PHASES})

ANALYSES={"drift_history": "history", "drift_model": "simulation", "virtual_feedback": "feedback", "virtual_cascade": "cascade", "grid_history": "grid_history", "grid_search": "grid_search", "optimization": "optimization", "closed_loop": "closed_loop", "response_quality": "response_quality", "economics": "economics", "hardware_dynamics": "hardware_dynamics", "hardware_response": "hardware_response", "hardware_reductions": "hardware_reductions", "hardware_cascade": "hardware_cascade", "hardware_cascade_optimization": "hardware_cascade_optimization"}
ENUMS.update({k:list(ANALYSIS_STATES) for k in ANALYSES})

class APMSensor(APMEntity,SensorEntity):
    def __init__(self,manager,key,unit=None,diag=False):
        super().__init__(manager,key)
        self._key=key
        if key in ENUMS:
            self._attr_device_class=SensorDeviceClass.ENUM
            self._attr_options=ENUMS[key]
        if unit is not None:
            self._attr_native_unit_of_measurement=unit
        if diag:
            self._attr_entity_category=EntityCategory.DIAGNOSTIC

    @property
    def native_value(self):
        data=self.coordinator.data or {}
        if self._key in ANALYSES:
            return data.get("drift_analysis",{}).get(ANALYSES[self._key],{}).get("status")
        if self._key.startswith("drift_l"):
            return data.get("phase_drift",{}).get(self._key[-1],{}).get("status")
        return data.get(self._key)

    @property
    def extra_state_attributes(self):
        data=self.coordinator.data or {}
        if self._key in ANALYSES:
            info=data.get("drift_analysis",{}).get(ANALYSES[self._key],{})
            if self._key in ("grid_history","grid_search","optimization","closed_loop","response_quality","economics","hardware_dynamics","hardware_response","hardware_reductions","hardware_cascade","hardware_cascade_optimization"):
                return dict(info,diagnostic_only=True,eligible_for_live_curve=False,
                            eligible_for_live_control=False,mode={"grid_search":"historical_grid_search","grid_history":"historical_grid_replay",
                                  "optimization":"virtual_strategy_optimization","closed_loop":"virtual_closed_loop_comparison","response_quality":"virtual_response_quality_comparison","economics":"virtual_pv_economic_comparison","hardware_dynamics":"hardware_pv_dynamic_comparison","hardware_response":"hardware_pv_response_validation","hardware_reductions":"hardware_pv_reduction_comparison","hardware_cascade":"hardware_pv_cascade_comparison","hardware_cascade_optimization":"hardware_pv_cascade_optimization"}[self._key])
            return dict(info,diagnostic_only=True,eligible_for_live_curve=False,
                        **({"eligible_for_live_control":False,"mode":"synthetic_only"}
                           if self._key in ("virtual_feedback","virtual_cascade") else {}))
        if self._key=="meter_freeze":
            return data.get("meter_freeze_details",{})
        if self._key=="grid_report_cadence":
            return dict(data.get("grid_cadence_details",{}),diagnostic_only=True,eligible_for_live_control=False)
        if self._key=="shadow_cascade":
            return dict(data.get("shadow_details",{}),diagnostic_only=True)
        if self._key=="shadow_guarded":
            return dict(data.get("shadow_guarded_details",{}),diagnostic_only=True,eligible_for_live_control=False)
        if self._key=="shadow_capture_fast":
            return dict(data.get("shadow_capture_details",{}),diagnostic_only=True)
        if self._key.startswith("drift_l"):
            drift=data.get("phase_drift",{}).get(self._key[-1],{})
            return {"current":drift.get("current"),"last_segment":drift.get("last_segment"),
                    "diagnostic_only":True}
        if self._key=="preflight":
            return {"source_key":data.get("preflight_detail")}
        if self._key=="calibration_status":
            return {"error":data.get("calibration_error") or None,"mode":"simulation",
                    "requested_interpolation_error_w":data.get("calibration_error_w"),
                    "quality":data.get("calibration_quality"),
                    "scenario":data.get("calibration_scenario"),
                    "virtual_safety":data.get("calibration_virtual_safety")}
        if self._key=="calibration_shutdown":
            return {"mode":"simulation","details":data.get("calibration_virtual_safety")}
        if self._key=="calibration_fault_test_result":
            return {"mode":"simulation","scenario":data.get("calibration_scenario")}
        if self._key=="hardware_pv_test":
            return dict(data.get("hardware_pv_test_details",{}),
                error=data.get("hardware_pv_test_error"),guard=data.get("live_guard"),
                shutdown=data.get("hardware_pv_test_shutdown"),
                eligible_for_live_control=False,eligible_for_live_curve=False)
        if self._key=="hardware_pv_test_energy":
            return {"estimated":True,"energy_ceiling_wh":10000}
        if self._key=="hardware_pv_test_cost":
            return {"estimated":True,"assumption":"all measured heater energy purchased from grid"}
        if self._key=="live_calibration":
            return {"configured":data.get("live_configured"),"error":data.get("live_error"),
                    "guard":data.get("live_guard"),"quality":data.get("live_quality"),
                    "fault_details":data.get("live_fault_details")}
        if self._key in ("temperature_bottom_status","temperature_top_status"):
            return {"max_report_age_s":data.get("temperature_max_age_s")}
        return None

async def async_setup_entry(hass,entry,async_add_entities):
    m=entry.runtime_data
    keys=["observer_status","meter_freeze","electric_fresh","electric_total","thermal_fresh",
          "thermal_total","stored_phase_samples","temperature_bottom_status","temperature_top_status",
          "temperature_bottom_age","temperature_top_age","preflight","live_calibration",
          "calibration_status","calibration_stage","calibration_count","calibration_phase","calibration_target","calibration_quality_status","calibration_shutdown","calibration_fault_test_result","live_stage","live_shutdown","live_count","live_phase","live_target","live_measurement_duration","calibration_measurement_duration","live_settling_duration","calibration_settling_duration"]
    keys.extend(f"drift_l{p}" for p in PHASES)
    keys.extend(ANALYSES)
    keys.extend(("shadow_cascade","shadow_capture_fast","shadow_guarded","grid_report_cadence","hardware_pv_test","hardware_pv_test_shutdown","hardware_pv_test_energy","hardware_pv_test_cost"))
    async_add_entities([APMSensor(m,k,"Wh" if k=="hardware_pv_test_energy" else "EUR" if k=="hardware_pv_test_cost" else "s" if k.endswith(("_age","_duration")) else "%" if k in ("calibration_target","live_target") else None,
        diag=k not in ("calibration_status","calibration_stage","calibration_count","calibration_phase","calibration_target","calibration_quality_status","calibration_shutdown","calibration_fault_test_result","live_calibration","live_stage","live_shutdown","live_count","live_phase","live_target","live_measurement_duration","calibration_measurement_duration","live_settling_duration","calibration_settling_duration"))
        for k in keys])
