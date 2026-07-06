"""Climate (thermostat) support for WaterFurnace geothermal systems."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityDescription,
    ClimateEntityFeature,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import ConfigType, DiscoveryInfoType

from . import DOMAIN, UPDATE_TOPIC, WaterFurnaceData

_LOGGER = logging.getLogger(__name__)

WF_MODE_TO_HVAC = {
    0: HVACMode.OFF,
    2: HVACMode.COOL,
    3: HVACMode.HEAT,
}
HVAC_TO_WF_MODE = {mode: num for num, mode in WF_MODE_TO_HVAC.items()}


def setup_platform(
    hass: HomeAssistant,
    config: ConfigType,
    add_entities: AddEntitiesCallback,
    discovery_info: DiscoveryInfoType | None = None,
) -> None:
    """Set up the Waterfurnace climate platform."""
    if discovery_info is None:
        return

    data_hub: WaterFurnaceData = hass.data[DOMAIN]

    add_entities(
        WaterFurnaceClimate(data_hub, description)
        for description in _entity_descriptions(data_hub.client.locations)
    )


def _entity_descriptions(locations) -> list[ClimateEntityDescription]:
    """Build one thermostat description per gateway, or per IZ2 zone if zoned."""
    descriptions = []
    for location in locations:
        for gateway in location["gateways"]:
            if gateway.get("tstat_names") is not None:
                for zoneindex in range(gateway["iz2_max_zones"]):
                    zonenum = zoneindex + 1
                    descriptions.append(
                        ClimateEntityDescription(
                            key=f"{gateway['gwid']}-z{zonenum}",
                            name=gateway["tstat_names"][f"z{zonenum}"],
                        )
                    )
            else:
                descriptions.append(
                    ClimateEntityDescription(
                        key=gateway["gwid"],
                        name=gateway["description"],
                    )
                )
    return descriptions


class WaterFurnaceClimate(ClimateEntity):
    """A WaterFurnace thermostat: the whole system, or one IZ2 zone."""

    _attr_should_poll = False
    _attr_temperature_unit = UnitOfTemperature.FAHRENHEIT
    _attr_hvac_modes = [HVACMode.HEAT, HVACMode.COOL, HVACMode.OFF]
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _attr_hvac_mode: HVACMode | None = None

    def __init__(
        self, data_hub: WaterFurnaceData, description: ClimateEntityDescription
    ) -> None:
        """Initialize the thermostat."""
        self.data_hub = data_hub
        self.entity_description = description

        # key is either "<gwid>" or "<gwid>-z<n>" for an IZ2 zone
        self.gwid, _, self.zone = description.key.partition("-")

        self._attr_unique_id = description.key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, description.key)},
            name=description.name,
            manufacturer="WaterFurnace",
        )

    async def async_added_to_hass(self) -> None:
        """Register callbacks."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                f"{UPDATE_TOPIC}-{self.gwid}",
                self.async_update_callback,
            )
        )

    def set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is None:
            return

        field = self._setpoint_field("write")
        if field is None:
            _LOGGER.warning(
                "Cannot set temperature on %s while HVAC mode is off",
                self.entity_id,
            )
            return

        self.data_hub.client.write({field: temperature}, gwid=self.gwid)
        self._attr_target_temperature = temperature
        self.schedule_update_ha_state()

    def set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new HVAC mode."""
        if self.zone:
            field = f"iz2_{self.zone}_activemode_write"
        else:
            field = "activemode_write"

        self.data_hub.client.write(
            {field: HVAC_TO_WF_MODE.get(hvac_mode, 0)}, gwid=self.gwid
        )
        self._attr_hvac_mode = hvac_mode
        self.schedule_update_ha_state()

    @callback
    def async_update_callback(self) -> None:
        """Pull the latest reading for this gateway from the data hub."""
        data = self.data_hub.datas.get(self.gwid)
        if data is None:
            return

        if self.zone:
            zone = data.zones.get(self.zone)
            if zone is None:
                return
            self._attr_current_temperature = zone.get("roomtemp")
            self._attr_hvac_mode = WF_MODE_TO_HVAC.get(
                zone.get(f"iz2_{self.zone}_activemode"), HVACMode.OFF
            )
            sp_field = self._setpoint_field("read")
            self._attr_target_temperature = (
                zone.get(sp_field) if sp_field is not None else None
            )
        else:
            self._attr_current_temperature = data.tstatroomtemp
            self._attr_hvac_mode = WF_MODE_TO_HVAC.get(
                data.activemode, HVACMode.OFF
            )
            self._attr_target_temperature = data.tstatactivesetpoint

        self.async_write_ha_state()

    def _setpoint_field(self, modifier: str) -> str | None:
        """Return the API field for the current mode's setpoint, or None if off."""
        if self._attr_hvac_mode == HVACMode.HEAT:
            field = f"heatingsp_{modifier}"
        elif self._attr_hvac_mode == HVACMode.COOL:
            field = f"coolingsp_{modifier}"
        else:
            return None

        if self.zone:
            return f"iz2_{self.zone}_{field}"
        return field
