"""Persistent latched live-operation diagnostic alarm."""
from homeassistant.components.binary_sensor import BinarySensorEntity,BinarySensorDeviceClass
from .entity import APMEntity

class APMAlarm(APMEntity,BinarySensorEntity):
    _attr_device_class=BinarySensorDeviceClass.PROBLEM

    def __init__(self,manager):
        super().__init__(manager,"live_alarm")

    @property
    def is_on(self):
        return bool((self.coordinator.data or {}).get("live_alarm",False))

    @property
    def extra_state_attributes(self):
        return (self.coordinator.data or {}).get("live_alarm_details",{})

async def async_setup_entry(hass,entry,async_add_entities):
    async_add_entities([APMAlarm(entry.runtime_data)])
