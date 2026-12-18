"""Binary sensor platform for Eyedro: high-power alert.

The local equivalent of a MyEyedro cloud alert profile. Created only
when the user set a high-power threshold in options; with no
threshold there is no dead entity. Crossing the threshold also fires
an ``eyedro_high_power`` event (see coordinator.py) for automations.
"""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_NAME, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import format_host_for_url
from .const import DEFAULT_NAME, DOMAIN
from .coordinator import EyedroCoordinator
from .identity import stable_device_id


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the high-power binary sensor if a threshold is set."""
    coordinator: EyedroCoordinator = hass.data[DOMAIN][entry.entry_id]
    if coordinator.threshold.enabled:
        async_add_entities([EyedroHighPowerSensor(coordinator, entry)])


class EyedroHighPowerSensor(
    CoordinatorEntity[EyedroCoordinator], BinarySensorEntity
):
    """On while total power is above the user's threshold.

    Turns off only 5% below the threshold (hysteresis), so a load
    hovering at the line does not flap. Unavailable while the device
    is unreachable, like every other entity here.
    """

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.POWER
    _attr_name = "High power"

    def __init__(
        self, coordinator: EyedroCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._device_id = stable_device_id(
            entry.data, entry.unique_id, entry.entry_id
        )
        self._attr_unique_id = f"{self._device_id}_high_power"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._device_id)},
            name=entry.data.get(CONF_NAME, DEFAULT_NAME),
            manufacturer="Eyedro",
            model="Energy Monitor",
            configuration_url=(
                f"http://{format_host_for_url(entry.data[CONF_HOST])}"
                f":{entry.data[CONF_PORT]}"
            ),
        )

    @property
    def is_on(self) -> bool:
        return self.coordinator.threshold.is_on

    @property
    def extra_state_attributes(self) -> dict[str, float]:
        return {
            "threshold_w": self.coordinator.threshold.threshold_w,
            "clears_below_w": round(
                self.coordinator.threshold.clear_below_w, 1
            ),
        }
