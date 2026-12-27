"""The only two control buttons manage a simulation, never physical loads."""
from homeassistant.components.button import ButtonEntity
from .entity import APMEntity

class APMButton(APMEntity,ButtonEntity):
    def __init__(self,manager,key):
        super().__init__(manager,key)
        self._key=key

    async def async_press(self):
        if self._key=="simulation_start":
            await self.coordinator.start_simulation()
        else:
            await self.coordinator.abort_simulation()

async def async_setup_entry(hass,entry,async_add_entities):
    async_add_entities([APMButton(entry.runtime_data,key) for key in ("simulation_start","simulation_abort")])
