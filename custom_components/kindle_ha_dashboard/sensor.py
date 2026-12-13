"""Sensor entities for Kindle HA E-Ink Dashboard."""

from __future__ import annotations

import math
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
    UnitOfLength,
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


PERSISTENT_BATTERY_KEYS = frozenset({"battery_pct", "battery_mv", "battery_ma"})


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
    entities.extend(
        [
            KindleWifiPosSensor(coordinator, "position_x", "x", "mdi:axis-x-arrow"),
            KindleWifiPosSensor(coordinator, "position_y", "y", "mdi:axis-y-arrow"),
            KindleWifiPosSensor(coordinator, "position_z", "z", "mdi:axis-z-arrow"),
            KindleWifiPosSensor(coordinator, "position_deviation", "deviation_m", "mdi:map-marker-radius"),
            KindleWifiTrackingStatusSensor(coordinator),
            KindleWifiPointModeSensor(coordinator),
        ]
    )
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


class KindleWifiPosSensor(KindleEntity, SensorEntity, RestoreEntity):
    """On-device 3D Wi-Fi coordinate (x, y, z) or deviation (±m) relative to Router (0,0,0)."""

    _attr_native_unit_of_measurement = UnitOfLength.METERS
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: KindleCoordinator, key: str, field: str, icon: str) -> None:
        super().__init__(coordinator, key)
        self._attr_translation_key = key
        self._attr_icon = icon
        self._field = field
        self._restored_value: float | None = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None or last.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, ""):
            return
        try:
            self._restored_value = round(float(last.state), 2)
        except (TypeError, ValueError):
            self._restored_value = None

    @property
    def available(self) -> bool:
        if self.native_value is not None:
            return True
        return super().available

    @property
    def native_value(self) -> float | None:
        pos = (self.coordinator.data or {}).get("wifi_pos")
        if isinstance(pos, dict) and pos.get(self._field) is not None:
            try:
                return round(float(pos[self._field]), 2)
            except (TypeError, ValueError):
                return None
        return self._restored_value

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        pos = (self.coordinator.data or {}).get("wifi_pos")
        if not isinstance(pos, dict):
            return {}
        return {
            "calibrated": bool(pos.get("calibrated", False)),
            "calibration_level": pos.get("calibration_level", "uncalibrated"),
            "router_dist_m": pos.get("router_dist_m"),
            "motion": pos.get("motion"),
            "nearest_point": pos.get("nearest_point"),
        }


class KindleWifiTrackingStatusSensor(KindleEntity, SensorEntity):
    """Exposes 3D Wi-Fi calibration status and full list of recorded points (incl. mode/type)."""

    _attr_translation_key = "wifi_tracking_status"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:wifi-marker"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "wifi_tracking_status")

    @property
    def native_value(self) -> str:
        data = self.coordinator.data or {}
        if not data.get("wifi_tracking_enabled"):
            return "off"
        pos = data.get("wifi_pos")
        if isinstance(pos, dict) and pos.get("calibration_level"):
            return str(pos["calibration_level"])
        return "uncalibrated"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        pts = data.get("wifi_points")
        pos = data.get("wifi_pos") if isinstance(data.get("wifi_pos"), dict) else {}
        return {
            "points_count": len(pts) if isinstance(pts, list) else 0,
            "calibrated": bool(pos.get("calibrated", False)),
            "points": pts if isinstance(pts, list) else [],
            "links": data.get("wifi_links") if isinstance(data.get("wifi_links"), list) else [],
            "checklist": data.get("wifi_checklist") or {},
            "device_char": data.get("wifi_device_char") or {},
        }


class KindleWifiPointModeSensor(KindleEntity, SensorEntity):
    """Displays the capture type (simple, rotation, upright) and router distance of the selected point."""

    _attr_translation_key = "wifi_point_mode"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:compass-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "wifi_point_mode")

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.get_selected_wifi_point() is not None

    @property
    def native_value(self) -> str | None:
        pt = self.coordinator.get_selected_wifi_point()
        if pt is None:
            return None
        return str(pt.get("mode") or "simple")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        pt = self.coordinator.get_selected_wifi_point()
        if pt is None:
            return {}
        x = pt.get("x")
        y = pt.get("y")
        z = pt.get("z") if pt.get("z") is not None else 0.0
        dist = None
        if x is not None and y is not None:
            dist = round(math.sqrt(float(x) ** 2 + float(y) ** 2 + float(z) ** 2), 2)
        return {
            "point_id": pt.get("id"),
            "name": pt.get("name"),
            "router_dist_m": dist,
            "bursts": pt.get("bursts"),
            "prototypes": pt.get("prototypes"),
        }
