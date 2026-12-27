"""Read-only status and diagnostic entities."""
from homeassistant.components.sensor import SensorEntity,SensorDeviceClass
from homeassistant.const import EntityCategory
from .entity import APMEntity

ENUMS={
 "observer_status":["starting","monitoring","database_error"],
 "temperature_bottom_status":["waiting_for_report","unknown","unavailable","invalid_value","invalid_unit","implausible","future_report","stale_report","fresh"],
 "temperature_top_status":["waiting_for_report","unknown","unavailable","invalid_value","invalid_unit","implausible","future_report","stale_report","fresh"],
 "preflight":["telemetry_invalid","not_zero","temperature_invalid","temperature_high","telemetry_ok"],
 "calibration_status":["idle","running","completed","aborted","failed"],
 "calibration_stage":["idle","coarse","check","refine","fine","half"],
 "calibration_quality_status":["idle","incomplete","checked","limited"],
 "calibration_shutdown":["idle","in_progress","confirmed","unconfirmed"],
 "calibration_fault_test_result":["idle","in_progress","passed","failed","incomplete"],
 "live_calibration":["locked"],
}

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
        return (self.coordinator.data or {}).get(self._key)

    @property
    def extra_state_attributes(self):
        data=self.coordinator.data or {}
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
        if self._key=="live_calibration":
            return {"reason":"no_physical_actuator_path",
                    "required_before_release":["independent_automatic_thermal_cutoff",
                       "verified_communication_failure_behavior","verified_electrical_limits",
                       "independent_emergency_shutdown_and_interlock"]}
        if self._key in ("temperature_bottom_status","temperature_top_status"):
            return {"max_report_age_s":data.get("temperature_max_age_s")}
        return None

async def async_setup_entry(hass,entry,async_add_entities):
    m=entry.runtime_data
    keys=["observer_status","electric_fresh","electric_total","thermal_fresh",
          "thermal_total","stored_phase_samples","temperature_bottom_status","temperature_top_status",
          "temperature_bottom_age","temperature_top_age","preflight","live_calibration",
          "calibration_status","calibration_stage","calibration_count","calibration_phase","calibration_target","calibration_quality_status","calibration_shutdown","calibration_fault_test_result"]
    async_add_entities([APMSensor(m,k,"s" if k.endswith("_age") else "%" if k=="calibration_target" else None,
        diag=k not in ("calibration_status","calibration_stage","calibration_count","calibration_phase","calibration_target","calibration_quality_status","calibration_shutdown","calibration_fault_test_result","live_calibration"))
        for k in keys])
