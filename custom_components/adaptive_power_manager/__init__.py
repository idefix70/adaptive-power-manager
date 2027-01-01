"""Adaptive Power Manager native Home Assistant integration."""
from homeassistant.const import Platform
from homeassistant.exceptions import ConfigEntryNotReady
from .manager import Manager

PLATFORMS=(Platform.SENSOR,Platform.BUTTON,Platform.BINARY_SENSOR)

async def async_setup_entry(hass,entry) -> bool:
    manager=Manager(hass,entry)
    entry.runtime_data=manager
    try:
        await manager.start()
    except Exception as exc:
        await manager.stop()
        raise ConfigEntryNotReady("Cannot initialize the local observer") from exc
    try:
        await hass.config_entries.async_forward_entry_setups(entry,PLATFORMS)
    except Exception:
        await manager.stop()
        raise
    return True

async def async_unload_entry(hass,entry) -> bool:
    await entry.runtime_data.stop()
    await hass.config_entries.async_unload_platforms_or_raise(entry,PLATFORMS)
    return True
