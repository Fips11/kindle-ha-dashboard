"""Binary sensor entities for Kindle HA E-Ink Dashboard."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity


@dataclass(frozen=True, kw_only=True)
class KindleBinarySensorDescription(BinarySensorEntityDescription):
    """Describes a Kindle binary sensor."""

    json_key: str


BINARY_SENSOR_DESCRIPTIONS: tuple[KindleBinarySensorDescription, ...] = (
    KindleBinarySensorDescription(
        key="charging",
        translation_key="charging",
        json_key="charging",
        device_class=BinarySensorDeviceClass.BATTERY_CHARGING,
    ),
    KindleBinarySensorDescription(
        key="dashboard_active",
        translation_key="dashboard_active",
        json_key="dashboard_active",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    KindleBinarySensorDescription(
        key="unlocked",
        translation_key="unlocked",
        json_key="unlocked",
        device_class=BinarySensorDeviceClass.LOCK,
    ),
    KindleBinarySensorDescription(
        key="cover_open",
        translation_key="cover_open",
        json_key="cover_open",
        device_class=BinarySensorDeviceClass.OPENING,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle binary sensor entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        KindleBinarySensor(coordinator, desc) for desc in BINARY_SENSOR_DESCRIPTIONS
    )


class KindleBinarySensor(KindleEntity, BinarySensorEntity):
    """Representation of a Kindle binary sensor."""

    entity_description: KindleBinarySensorDescription

    def __init__(
        self,
        coordinator: KindleCoordinator,
        description: KindleBinarySensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def is_on(self) -> bool | None:
        val = (self.coordinator.data or {}).get(self.entity_description.json_key)
        return None if val is None else bool(val)
