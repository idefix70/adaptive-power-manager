"""Explicit simulation controls and manually armed live calibration controls."""
from homeassistant.components.button import ButtonEntity
from .entity import APMEntity

class APMButton(APMEntity,ButtonEntity):
    def __init__(self,manager,key):
        super().__init__(manager,key)
        self._key=key

    async def async_press(self):
        if self._key=="simulation_start":
            await self.coordinator.start_simulation()
        elif self._key=="simulation_abort":
            await self.coordinator.abort_simulation()
        elif self._key=="simulation_overtemperature":
            await self.coordinator.start_simulation("overtemperature")
        elif self._key=="simulation_communication_loss":
            await self.coordinator.start_simulation("communication_loss")
        elif self._key=="drift_history_start":
            await self.coordinator.run_drift_analysis("history")
        elif self._key=="drift_model_simulate":
            await self.coordinator.run_drift_analysis("simulation")
        elif self._key=="virtual_feedback_start":
            await self.coordinator.run_drift_analysis("feedback")
        elif self._key=="virtual_cascade_start":
            await self.coordinator.run_drift_analysis("cascade")
        elif self._key=="grid_history_start":
            await self.coordinator.run_drift_analysis("grid_history")
        elif self._key=="grid_search_start":
            self.coordinator.start_grid_search()
        elif self._key=="optimization_start":
            self.coordinator.start_grid_search("optimization")
        elif self._key=="closed_loop_start":
            self.coordinator.start_grid_search("closed_loop")
        elif self._key=="response_quality_start":
            self.coordinator.start_grid_search("response_quality")
        elif self._key=="economics_start":
            self.coordinator.start_grid_search("economics")
        elif self._key=="hardware_cascade_optimization_start":
            self.coordinator.start_grid_search("hardware_cascade_optimization")
        elif self._key=="hardware_cascade_start":
            self.coordinator.start_grid_search("hardware_cascade")
        elif self._key=="hardware_reductions_start":
            self.coordinator.start_grid_search("hardware_reductions")
        elif self._key=="hardware_response_start":
            self.coordinator.start_grid_search("hardware_response")
        elif self._key=="hardware_dynamics_start":
            self.coordinator.start_grid_search("hardware_dynamics")
        elif self._key=="hardware_pv_test_arm":
            self.coordinator.live.test_arm()
        elif self._key=="hardware_pv_test_measured_arm":
            await self.coordinator.live.test_arm_measured()
        elif self._key=="hardware_pv_test_variable_arm":
            await self.coordinator.live.test_arm_measured("variable_steps")
        elif self._key=="hardware_pv_test_adaptive_750_arm":
            await self.coordinator.live.test_arm_measured("variable_steps","adaptive_750")
        elif self._key=="hardware_pv_test_adaptive_1000_arm":
            await self.coordinator.live.test_arm_measured("variable_steps","adaptive_1000")
        elif self._key=="hardware_pv_parallel_arm":
            await self.coordinator.live.test_arm_parallel()
        elif self._key=="hardware_pv_cascade_live_arm":
            await self.coordinator.live.test_arm_parallel(750.)
        elif self._key=="hardware_pv_cascade_live_high_arm":
            await self.coordinator.live.test_arm_parallel(1000.)
        elif self._key=="hardware_pv_full_range_arm":
            await self.coordinator.live.test_arm_full()
        elif self._key=="hardware_pv_full_range_start":
            self.coordinator.live.test_start_full()
        elif self._key=="hardware_pv_extended_arm":
            await self.coordinator.live.test_arm_full(extended=True)
        elif self._key=="hardware_pv_extended_start":
            self.coordinator.live.test_start_full(extended=True)
        elif self._key=="live_alarm_ack":
            await self.coordinator.live.acknowledge_alarm()
        elif self._key=="hardware_pv_cascade_live_start":
            self.coordinator.live.test_start_parallel(dynamic=True)
        elif self._key=="hardware_pv_parallel_start":
            self.coordinator.live.test_start_parallel()
        elif self._key=="hardware_pv_test_start":
            self.coordinator.live.test_start()
        elif self._key=="hardware_pv_test_abort":
            self.coordinator.live.test_abort()
        elif self._key=="live_arm":
            self.coordinator.live.arm()
        elif self._key=="live_start":
            self.coordinator.live.start()
        elif self._key=="live_abort":
            self.coordinator.live.abort()
        elif self._key=="live_recover":
            self.coordinator.live.recover()

async def async_setup_entry(hass,entry,async_add_entities):
    async_add_entities([APMButton(entry.runtime_data,key) for key in ("simulation_start","simulation_abort","simulation_overtemperature","simulation_communication_loss","drift_history_start","drift_model_simulate","virtual_feedback_start","virtual_cascade_start","grid_history_start","grid_search_start","optimization_start","closed_loop_start","response_quality_start","economics_start","hardware_dynamics_start","hardware_response_start","hardware_reductions_start","hardware_cascade_start","hardware_cascade_optimization_start","hardware_pv_test_arm","hardware_pv_test_measured_arm","hardware_pv_test_variable_arm","hardware_pv_test_adaptive_750_arm","hardware_pv_test_adaptive_1000_arm","hardware_pv_cascade_live_arm","hardware_pv_cascade_live_high_arm","hardware_pv_full_range_arm","hardware_pv_full_range_start","hardware_pv_extended_arm","hardware_pv_extended_start","live_alarm_ack","hardware_pv_cascade_live_start","hardware_pv_parallel_arm","hardware_pv_parallel_start","hardware_pv_test_start","hardware_pv_test_abort","live_arm","live_start","live_abort","live_recover")])
