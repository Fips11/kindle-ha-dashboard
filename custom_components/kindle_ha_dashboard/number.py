"""Number configuration entity for Kindle refresh interval."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle refresh interval number entity."""
    async_add_entities([KindleRefreshIntervalNumber(entry.runtime_data)])


class KindleRefreshIntervalNumber(KindleEntity, NumberEntity):
    """Configures automatic HA refresh interval in seconds."""

    _attr_translation_key = "refresh_interval"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 30.0
    _attr_native_max_value = 3600.0
    _attr_native_step = 30.0
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:timer-refresh-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "refresh_interval")

    @property
    def native_value(self) -> float | None:
        val = (self.coordinator.data or {}).get("refresh_interval_sec")
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_send_control(
            {"action": "set_config", "refresh_interval_sec": int(value)}
        )
