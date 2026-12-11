"""Sensor entities for Kindle HA E-Ink Dashboard."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity


@dataclass(frozen=True, kw_only=True)
class KindleSensorDescription(SensorEntityDescription):
    """Describes a Kindle telemetry sensor."""

    json_key: str


SENSOR_DESCRIPTIONS: tuple[KindleSensorDescription, ...] = (
    KindleSensorDescription(
        key="battery_pct",
        translation_key="battery",
        json_key="battery_pct",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    KindleSensorDescription(
        key="battery_mv",
        translation_key="battery_voltage",
        json_key="battery_mv",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.MILLIVOLT,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    KindleSensorDescription(
        key="battery_ma",
        translation_key="battery_current",
        json_key="battery_ma",
        device_class=SensorDeviceClass.CURRENT,
        native_unit_of_measurement=UnitOfElectricCurrent.MILLIAMPERE,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    KindleSensorDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        json_key="wifi_signal",
        icon="mdi:wifi",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    KindleSensorDescription(
        key="active_view",
        translation_key="active_view",
        json_key="active_view",
        icon="mdi:tablet-dashboard",
    ),
    KindleSensorDescription(
        key="ha_sync_str",
        translation_key="last_sync",
        json_key="ha_sync_str",
        icon="mdi:sync",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    KindleSensorDescription(
        key="ip",
        translation_key="ip_address",
        json_key="ip",
        icon="mdi:ip-network",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle sensor entities."""
    coordinator = entry.runtime_data
    async_add_entities(KindleSensor(coordinator, desc) for desc in SENSOR_DESCRIPTIONS)


class KindleSensor(KindleEntity, SensorEntity):
    """Representation of a Kindle telemetry sensor."""

    entity_description: KindleSensorDescription

    def __init__(
        self,
        coordinator: KindleCoordinator,
        description: KindleSensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        val = (self.coordinator.data or {}).get(self.entity_description.json_key)
        return val if val != "" else None
