"""Switch entities for Kindle autostart and low-power Sleep Display mode."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle switch entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            KindleSleepModeSwitch(coordinator),
            KindleAutostartSwitch(coordinator),
            KindleWifiTrackingSwitch(coordinator),
            KindleWifiTrackingSleepSwitch(coordinator),
        ]
    )


class KindleSleepModeSwitch(KindleEntity, SwitchEntity, RestoreEntity):
    """Controls desired Sleep Display mode (pulled by Kindle on wakeup even while asleep)."""

    _attr_translation_key = "sleep_mode"
    _attr_icon = "mdi:sleep"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "sleep_mode")

    async def async_added_to_hass(self) -> None:
        """Restore desired sleep state and wakeup settings across HA restarts."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None:
            return
        self.coordinator.desired_sleep_mode = last.state == STATE_ON
        attrs = last.attributes or {}
        try:
            if attrs.get("kindle_sleep_updated_ts"):
                self.coordinator.desired_sleep_updated_ts = int(attrs["kindle_sleep_updated_ts"])
        except (TypeError, ValueError):
            pass
        if attrs.get("kindle_sleep_dashboard"):
            self.coordinator.desired_sleep_dashboard = str(attrs["kindle_sleep_dashboard"]).strip()
        try:
            if attrs.get("kindle_sleep_interval_sec") is not None:
                self.coordinator.desired_sleep_interval_sec = int(attrs["kindle_sleep_interval_sec"])
        except (TypeError, ValueError):
            pass
        try:
            if attrs.get("kindle_sleep_settings_ts"):
                self.coordinator.desired_sleep_settings_ts = int(attrs["kindle_sleep_settings_ts"])
        except (TypeError, ValueError):
            pass
        self.async_write_ha_state()

    @property
    def available(self) -> bool:
        """Stay available while Kindle is in deep sleep so user/automations can toggle wakeup."""
        return True

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.desired_sleep_mode)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "kindle_device_id": self.coordinator.device_id,
            "kindle_sleep_updated_ts": self.coordinator.desired_sleep_updated_ts,
            "kindle_sleep_dashboard": self.coordinator.desired_sleep_dashboard,
            "kindle_sleep_interval_sec": self.coordinator.desired_sleep_interval_sec,
            "kindle_sleep_settings_ts": self.coordinator.desired_sleep_settings_ts,
        }

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.set_desired_sleep_mode(True)
        try:
            await self.coordinator.async_send_control({"action": "start_sleep_display"})
        except HomeAssistantError:
            # Kindle may already be sleeping; desired state is saved in HA.
            pass

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.set_desired_sleep_mode(False)


class KindleAutostartSwitch(KindleEntity, SwitchEntity):
    """Toggles /mnt/us/extensions/ha_dashboard/autostart on the Kindle."""

    _attr_translation_key = "autostart"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:power-settings"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "autostart")

    @property
    def is_on(self) -> bool | None:
        val = (self.coordinator.data or {}).get("autostart")
        return None if val is None else bool(val)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_send_control({"action": "set_autostart", "enabled": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_send_control({"action": "set_autostart", "enabled": False})


class KindleWifiTrackingSwitch(KindleEntity, SwitchEntity):
    """Toggles periodic on-device 3D Wi-Fi tracking on the Kindle."""

    _attr_translation_key = "wifi_tracking"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:radar"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "wifi_tracking")

    @property
    def is_on(self) -> bool | None:
        val = (self.coordinator.data or {}).get("wifi_tracking_enabled")
        return None if val is None else bool(val)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_send_control({"action": "set_wifi_tracking", "enabled": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_send_control({"action": "set_wifi_tracking", "enabled": False})


class KindleWifiTrackingSleepSwitch(KindleEntity, SwitchEntity):
    """Toggles burst5_tsf Wi-Fi position scan during Sleep Display RTC wakeups."""

    _attr_translation_key = "wifi_tracking_sleep"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:wifi-arrow-up-down"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "wifi_tracking_sleep")

    @property
    def is_on(self) -> bool | None:
        val = (self.coordinator.data or {}).get("wifi_tracking_sleep")
        return None if val is None else bool(val)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_send_control({"action": "set_wifi_tracking", "sleep_enabled": True})

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_send_control({"action": "set_wifi_tracking", "sleep_enabled": False})
