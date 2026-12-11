"""Switch entity for Kindle Upstart autostart flag."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle autostart switch entity."""
    async_add_entities([KindleAutostartSwitch(entry.runtime_data)])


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
