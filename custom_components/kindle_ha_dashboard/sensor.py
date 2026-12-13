"""Sensor entities for Kindle HA E-Ink Dashboard."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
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
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfInformation,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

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
        key="battery_mah",
        translation_key="battery_mah",
        json_key="battery_mah",
        native_unit_of_measurement="mAh",
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:battery-heart-variant",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    KindleSensorDescription(
        key="battery_temp_c",
        translation_key="battery_temp",
        json_key="battery_temp_c",
        device_class=SensorDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        state_class=SensorStateClass.MEASUREMENT,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    KindleSensorDescription(
        key="battery_cycles",
        translation_key="battery_cycles",
        json_key="battery_cycles",
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:battery-sync-outline",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    KindleSensorDescription(
        key="storage_free_mb",
        translation_key="storage_free",
        json_key="storage_free_mb",
        device_class=SensorDeviceClass.DATA_SIZE,
        native_unit_of_measurement=UnitOfInformation.MEGABYTES,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:harddisk",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    KindleSensorDescription(
        key="memory_used_pct",
        translation_key="memory_used",
        json_key="memory_used_pct",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:memory",
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
    KindleSensorDescription(
        key="uptime_sec",
        translation_key="uptime",
        json_key="uptime_sec",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.SECONDS,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:timer-outline",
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


PERSISTENT_BATTERY_KEYS = frozenset({"battery_pct", "battery_mv", "battery_ma", "battery_mah", "battery_temp_c"})


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle sensor entities."""
    coordinator = entry.runtime_data
    entities: list[SensorEntity] = [
        KindleSensor(coordinator, desc) for desc in SENSOR_DESCRIPTIONS
    ]
    entities.append(KindleLastSeenSensor(coordinator))
    entities.append(KindleOperatingModeSensor(coordinator))
    async_add_entities(entities)


class KindleSensor(KindleEntity, SensorEntity, RestoreEntity):
    """Representation of a Kindle telemetry sensor."""

    entity_description: KindleSensorDescription

    def __init__(
        self,
        coordinator: KindleCoordinator,
        description: KindleSensorDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description
        self._restored_value: Any = None
        self._persist_during_sleep = description.key in PERSISTENT_BATTERY_KEYS

    async def async_added_to_hass(self) -> None:
        """Restore last battery reading across Home Assistant restarts."""
        await super().async_added_to_hass()
        if not self._persist_during_sleep:
            return
        last = await self.async_get_last_state()
        if last is None or last.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
            return
        try:
            if self.entity_description.key == "battery_temp_c":
                self._restored_value = round(float(last.state), 1)
            else:
                self._restored_value = int(round(float(last.state)))
        except (TypeError, ValueError):
            self._restored_value = None

    @property
    def available(self) -> bool:
        """Keep battery telemetry permanently visible even while Kindle is sleeping."""
        if self._persist_during_sleep and self.native_value is not None:
            return True
        return super().available

    @property
    def native_value(self) -> Any:
        val = (self.coordinator.data or {}).get(self.entity_description.json_key)
        if val not in (None, ""):
            return val
        if self._persist_during_sleep:
            return self._restored_value
        return None


class KindleLastSeenSensor(KindleEntity, SensorEntity, RestoreEntity):
    """Timestamp of the last successful poll or Sleep-wakeup telemetry push."""

    _attr_translation_key = "last_seen"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:clock-check-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "last_seen")
        self._restored_dt: datetime | None = None

    async def async_added_to_hass(self) -> None:
        """Restore last seen timestamp across Home Assistant restarts."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None or last.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
            return
        parsed = dt_util.parse_datetime(last.state)
        if parsed is not None:
            self._restored_dt = dt_util.as_utc(parsed)
            if self.coordinator.last_seen is None:
                self.coordinator.last_seen = self._restored_dt

    @property
    def available(self) -> bool:
        """Stay available whenever a last connection timestamp is known."""
        return self.native_value is not None

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_seen or self._restored_dt


OPERATING_MODE_OPTIONS = ["interactive", "sleep", "offline"]


class KindleOperatingModeSensor(KindleEntity, SensorEntity, RestoreEntity):
    """Persistent enum sensor (interactive | sleep | offline) for battery-vs-mode HA history."""

    _attr_translation_key = "operating_mode"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = OPERATING_MODE_OPTIONS
    _attr_icon = "mdi:state-machine"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "operating_mode")
        self._restored_mode: str | None = None

    async def async_added_to_hass(self) -> None:
        """Restore last known operating mode across Home Assistant restarts."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None and last.state in OPERATING_MODE_OPTIONS:
            self._restored_mode = last.state

    @property
    def available(self) -> bool:
        """Stay available across sleep and offline periods for continuous HA history."""
        return self.native_value is not None

    @property
    def native_value(self) -> str | None:
        data = self.coordinator.data
        if not self.coordinator.last_update_success:
            if self.coordinator.desired_sleep_mode:
                return "sleep"
            if data is not None or self._restored_mode is not None:
                return "offline"
            return None
        if isinstance(data, dict):
            if data.get("dashboard_active") is True:
                return "interactive"
            if data.get("dashboard_active") is False or self.coordinator.desired_sleep_mode:
                return "sleep"
        return self._restored_mode or "offline"
