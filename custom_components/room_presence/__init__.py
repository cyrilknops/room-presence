"""Room Presence: fast and stable room tracking for one BLE beacon."""

from __future__ import annotations

import logging
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, MAP_KEY
from .position import FloorMap
from .tracker import RoomTracker

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type RoomPresenceConfigEntry = ConfigEntry[RoomTracker]

_POINT = vol.All(vol.ExactSequence([vol.Coerce(float), vol.Coerce(float)]))
SET_MAP_SCHEMA = vol.Schema(
    {
        vol.Optional("version"): cv.string,
        vol.Required("floors"): {
            cv.string: vol.Schema(
                {
                    vol.Required("per_meter"): vol.All(vol.Coerce(float), vol.Range(min=0.001)),
                    vol.Required("rooms"): [
                        vol.Schema({vol.Required("area"): cv.string, vol.Required("points"): vol.Any(cv.string, [_POINT])})
                    ],
                    vol.Optional("proxies", default=[]): [
                        vol.Schema(
                            {vol.Required("mac"): cv.string, vol.Required("x"): vol.Coerce(float), vol.Required("y"): vol.Coerce(float)}
                        )
                    ],
                },
                extra=vol.ALLOW_EXTRA,
            )
        },
    }
)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """The floor plan is shared by all trackers: load it once and register set_map."""
    store: Store = Store(hass, 1, f"{DOMAIN}.map")
    floor_map = FloorMap()
    try:
        data = await store.async_load()
        if data and data.get("floors"):
            floor_map.set(data)
    except ValueError as err:
        _LOGGER.warning("The saved floor plan is not valid and is not used: %s", err)
    hass.data.setdefault(DOMAIN, {})[MAP_KEY] = floor_map

    async def set_map(call: ServiceCall) -> ServiceResponse:
        try:
            floor_map.set(dict(call.data))
        except ValueError as err:
            raise ServiceValidationError(str(err)) from err
        await store.async_save(floor_map.data)
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            entry.runtime_data.map_changed()
        _LOGGER.info("Floor plan saved: %s", floor_map.summary())
        return floor_map.summary()

    hass.services.async_register(
        DOMAIN, "set_map", set_map, schema=SET_MAP_SCHEMA, supports_response=SupportsResponse.OPTIONAL
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: RoomPresenceConfigEntry) -> bool:
    if "bluetooth" not in hass.config.components:
        raise ConfigEntryNotReady("Bluetooth is not loaded yet")
    tracker = RoomTracker(hass, entry)
    await tracker.async_start()
    entry.runtime_data = tracker
    entry.async_on_unload(tracker.async_stop)
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RoomPresenceConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload(hass: HomeAssistant, entry: RoomPresenceConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
