"""Shared native entity metadata."""
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.helpers.device_registry import DeviceInfo
from .const import DOMAIN,NAME,VERSION

class APMEntity(CoordinatorEntity):
    _attr_has_entity_name=True
    def __init__(self,manager,key):
        super().__init__(manager)
        self._attr_unique_id=f"{manager.entry.entry_id}_{key}"
        self._attr_translation_key=key
        self._attr_device_info=DeviceInfo(identifiers={(DOMAIN,manager.entry.entry_id)},
            name=NAME,manufacturer="Adaptive Power Manager",model="Local controller preview",sw_version=VERSION)
