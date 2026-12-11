"""Number configuration entities for Kindle refresh and lock timeout intervals."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle number configuration entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            KindleRefreshIntervalNumber(coordinator),
            KindleSleepIntervalNumber(coordinator),
            KindleLockTimeoutNumber(coordinator),
        ]
    )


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


class KindleSleepIntervalNumber(KindleEntity, NumberEntity):
    """Configures rtcwake sleep interval in seconds for Sleep Display mode."""

    _attr_translation_key = "sleep_interval"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 60.0
    _attr_native_max_value = 86400.0
    _attr_native_step = 60.0
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:timer-sand"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "sleep_interval")

    @property
    def available(self) -> bool:
        """Allow updating sleep interval while Kindle is asleep (pulled on wakeup)."""
        return True

    @property
    def native_value(self) -> float | None:
        if self.coordinator.desired_sleep_interval_sec is not None:
            return float(self.coordinator.desired_sleep_interval_sec)
        val = (self.coordinator.data or {}).get("sleep_interval_sec")
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        iv = int(value)
        self.coordinator.set_desired_sleep_settings(interval_sec=iv)
        try:
            await self.coordinator.async_send_control(
                {"action": "set_config", "sleep_interval_sec": iv}
            )
        except HomeAssistantError:
            # Kindle may be asleep; new interval will be pulled on wakeup.
            pass


class KindleLockTimeoutNumber(KindleEntity, NumberEntity):
    """Configures temporary unlock timeout in seconds for the 3x3 pattern lock."""

    _attr_translation_key = "lock_timeout"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min_value = 15.0
    _attr_native_max_value = 600.0
    _attr_native_step = 15.0
    _attr_native_unit_of_measurement = UnitOfTime.SECONDS
    _attr_mode = NumberMode.BOX
    _attr_icon = "mdi:lock-clock"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "lock_timeout")

    @property
    def native_value(self) -> float | None:
        val = (self.coordinator.data or {}).get("lock_timeout_sec")
        try:
            return float(val) if val is not None else None
        except (TypeError, ValueError):
            return None

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_send_control(
            {"action": "set_config", "lock_timeout_sec": int(value)}
        )
