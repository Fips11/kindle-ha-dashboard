"""Event entities for Kindle HA E-Ink Dashboard."""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity


class KindleGestureEventEntity(KindleEntity, EventEntity):
    """Emits discrete gesture and continuous slider events from the Kindle."""

    _attr_translation_key = "gesture"
    _attr_event_types = ["gesture", "slider"]

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "gesture")

    async def async_added_to_hass(self) -> None:
        """Subscribe to coordinator gesture events."""
        await super().async_added_to_hass()

        @callback
        def _on_gesture(event_type: str, attrs: dict[str, Any]) -> None:
            self._trigger_event(event_type, attrs)
            self.async_write_ha_state()

        self.async_on_remove(self.coordinator.async_register_gesture_listener(_on_gesture))


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle gesture event entities."""
    coordinator: KindleCoordinator = entry.runtime_data
    async_add_entities([KindleGestureEventEntity(coordinator)])
