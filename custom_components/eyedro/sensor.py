"""Sensor platform for Eyedro."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    CONF_PORT,
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import AggregateReading, ChannelReading, format_host_for_url
from .const import DEFAULT_NAME, DOMAIN
from .coordinator import EyedroCoordinator
from .identity import stable_device_id


@dataclass(frozen=True, kw_only=True)
class EyedroChannelDescription(SensorEntityDescription):
    """Description for a per-channel sensor."""

    value_fn: Callable[[ChannelReading], float]


# Per-channel values match the Node-RED flow shared in the community
# thread (PF ratio, V, A, kW), with two unit choices made for Home
# Assistant: power in W instead of kW, and power factor in % instead of
# a 0-1 ratio (the YAML average power factor is also %). Home Assistant
# can display either in the other unit from the entity settings.
CHANNEL_DESCRIPTIONS: tuple[EyedroChannelDescription, ...] = (
    EyedroChannelDescription(
        key="power",
        name="Power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        value_fn=lambda reading: reading.power_w,
    ),
    EyedroChannelDescription(
        key="voltage",
        name="Voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=1,
        value_fn=lambda reading: reading.voltage_v,
    ),
    EyedroChannelDescription(
        key="current",
        name="Current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        suggested_display_precision=2,
        value_fn=lambda reading: reading.current_a,
    ),
    EyedroChannelDescription(
        key="power_factor",
        name="Power factor",
        device_class=SensorDeviceClass.POWER_FACTOR,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        value_fn=lambda reading: reading.power_factor * 100.0,
    ),
)


@dataclass(frozen=True, kw_only=True)
class EyedroAggregateDescription(SensorEntityDescription):
    """Description for a whole-device aggregate sensor."""

    value_fn: Callable[[AggregateReading], float]


# The aggregate entities from the community YAML workaround, generalised
# from its hard-coded 2 channels to any channel count. Total power is in
# W here where the YAML used kW (1.92 kW = 1920 W); Home Assistant can
# show it in kW from the entity settings if preferred.
AGGREGATE_DESCRIPTIONS: tuple[EyedroAggregateDescription, ...] = (
    EyedroAggregateDescription(
        key="total_power",
        name="Total power",
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfPower.WATT,
        suggested_display_precision=0,
        value_fn=lambda aggregate: aggregate.total_power_w,
    ),
    EyedroAggregateDescription(
        key="total_current",
        name="Total current",
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        suggested_display_precision=2,
        value_fn=lambda aggregate: aggregate.total_current_a,
    ),
    EyedroAggregateDescription(
        key="average_voltage",
        name="Average voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=1,
        value_fn=lambda aggregate: aggregate.average_voltage_v,
    ),
    EyedroAggregateDescription(
        key="average_power_factor",
        name="Average power factor",
        device_class=SensorDeviceClass.POWER_FACTOR,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=2,
        value_fn=lambda aggregate: aggregate.average_power_factor_percent,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Eyedro sensors, adding channels if the row count grows."""
    coordinator: EyedroCoordinator = hass.data[DOMAIN][entry.entry_id]
    known_channels: set[int] = set()

    @callback
    def _add_new_channels() -> None:
        if not coordinator.data:
            return
        new_entities: list[SensorEntity] = []
        for index in range(len(coordinator.data)):
            if index in known_channels:
                continue
            known_channels.add(index)
            new_entities.extend(
                EyedroChannelSensor(coordinator, entry, index, description)
                for description in CHANNEL_DESCRIPTIONS
            )
        if new_entities:
            async_add_entities(new_entities)

    _add_new_channels()
    async_add_entities(
        [
            *(
                EyedroAggregateSensor(coordinator, entry, description)
                for description in AGGREGATE_DESCRIPTIONS
            ),
            EyedroEnergySensor(coordinator, entry, kind="imported"),
            EyedroEnergySensor(coordinator, entry, kind="exported"),
            EyedroEnergySensor(coordinator, entry, kind="total"),
            EyedroLastUpdateSensor(coordinator, entry),
        ]
    )
    entry.async_on_unload(coordinator.async_add_listener(_add_new_channels))


class EyedroBaseSensor(CoordinatorEntity[EyedroCoordinator], SensorEntity):
    """Common device grouping for Eyedro entities."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: EyedroCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._device_id = stable_device_id(
            entry.data, entry.unique_id, entry.entry_id
        )
        name = entry.data.get(CONF_NAME, DEFAULT_NAME)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, self._device_id)},
            name=name,
            manufacturer="Eyedro",
            model="Energy Monitor",
            configuration_url=(
                f"http://{format_host_for_url(entry.data[CONF_HOST])}"
                f":{entry.data[CONF_PORT]}"
            ),
        )


class EyedroChannelSensor(EyedroBaseSensor):
    """One measurement from one current sensor (channel)."""

    entity_description: EyedroChannelDescription

    def __init__(
        self,
        coordinator: EyedroCoordinator,
        entry: ConfigEntry,
        channel_index: int,
        description: EyedroChannelDescription,
    ) -> None:
        super().__init__(coordinator, entry)
        self.entity_description = description
        self._channel_index = channel_index
        self._attr_unique_id = (
            f"{self._device_id}_channel_{channel_index + 1}_{description.key}"
        )
        self._attr_name = f"Channel {channel_index + 1} {description.name}"

    @property
    def available(self) -> bool:
        return (
            super().available
            and self.coordinator.data is not None
            and self._channel_index < len(self.coordinator.data)
        )

    @property
    def native_value(self) -> float | None:
        if not self.available:
            return None
        reading = self.coordinator.data[self._channel_index]
        return self.entity_description.value_fn(reading)


class EyedroAggregateSensor(EyedroBaseSensor):
    """A whole-device aggregate: total power/current, average V/PF."""

    entity_description: EyedroAggregateDescription

    def __init__(
        self,
        coordinator: EyedroCoordinator,
        entry: ConfigEntry,
        description: EyedroAggregateDescription,
    ) -> None:
        super().__init__(coordinator, entry)
        self.entity_description = description
        # Prefix with the stable device_id, not the current address, so
        # Reconfigure keeps the same entity registry entries and history.
        self._attr_unique_id = f"{self._device_id}_{description.key}"
        self._attr_name = description.name

    @property
    def native_value(self) -> float | None:
        if not self.coordinator.last_update_success:
            return None
        aggregate = self.coordinator.aggregates
        if aggregate is None:
            return None
        return self.entity_description.value_fn(aggregate)


class EyedroEnergySensor(EyedroBaseSensor, RestoreSensor):
    """Imported, exported, or net total energy, from total power.

    Imported/exported only increase (``total_increasing``) and are the
    Energy-dashboard pair. Total energy is the YAML workaround's
    Riemann-sum sensor: signed (net) energy, so it falls while
    exporting and must be ``total``, not ``total_increasing``.

    Totals restore across Home Assistant restarts. Offline gaps are not
    counted (see energy.py).
    """

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def __init__(
        self,
        coordinator: EyedroCoordinator,
        entry: ConfigEntry,
        *,
        kind: str,
    ) -> None:
        super().__init__(coordinator, entry)
        if kind not in ("imported", "exported", "total"):
            raise ValueError(f"unknown energy kind: {kind}")
        self._kind = kind
        if kind == "total":
            self._attr_name = "Total energy"
            self._attr_unique_id = f"{self._device_id}_total_energy"
            self._attr_state_class = SensorStateClass.TOTAL
            # The YAML Riemann sensor used round: 2. Display rounds to
            # 2 decimals here too; the stored value keeps full precision.
            self._attr_suggested_display_precision = 2
        else:
            self._attr_name = f"Energy {kind}"
            self._attr_unique_id = f"{self._device_id}_energy_{kind}"
            self._attr_state_class = SensorStateClass.TOTAL_INCREASING
            self._attr_suggested_display_precision = 3

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_sensor_data()
        if last_state is not None and last_state.native_value is not None:
            try:
                value = float(last_state.native_value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                value = None
            if value is not None:
                if self._kind == "imported":
                    self.coordinator.energy.restore(imported_kwh=value)
                elif self._kind == "exported":
                    self.coordinator.energy.restore(exported_kwh=value)
                else:
                    self.coordinator.energy.restore(net_kwh=value)

    @property
    def available(self) -> bool:
        # Unavailable while the device is unreachable, like every other
        # entity here. The total itself is preserved and resumes from
        # where it left off; the outage is not counted as energy.
        return self.coordinator.last_update_success

    @property
    def native_value(self) -> float:
        energy = self.coordinator.energy
        if self._kind == "imported":
            return energy.imported_kwh
        if self._kind == "exported":
            return energy.exported_kwh
        return energy.net_kwh


class EyedroLastUpdateSensor(EyedroBaseSensor):
    """When the device last answered successfully (diagnostic).

    The one diagnostic entity, on purpose: when readings look stuck,
    this answers "is it the device or is it just steady?" at a glance,
    without opening logs. A separate connection-status entity would
    only duplicate the unavailable state every other entity already
    shows, so there isn't one.

    Always available, even while the device is unreachable — that is
    exactly when it matters. Its value simply stops advancing.
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self, coordinator: EyedroCoordinator, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_name = "Last successful update"
        self._attr_unique_id = f"{self._device_id}_last_successful_update"

    @property
    def available(self) -> bool:
        return True

    @property
    def native_value(self):
        return self.coordinator.last_success_time
