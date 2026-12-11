"""Select entity for active Kindle Lovelace view."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle active view select entity."""
    async_add_entities([KindleViewSelect(entry.runtime_data)])


class KindleViewSelect(KindleEntity, SelectEntity):
    """Select active page/view displayed on the Kindle PW2."""

    _attr_translation_key = "active_view_select"
    _attr_icon = "mdi:book-open-page-variant"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "active_view_select")

    @property
    def options(self) -> list[str]:
        views = (self.coordinator.data or {}).get("views") or []
        opts = [str(v.get("title")) for v in views if isinstance(v, dict) and v.get("title")]
        return opts or ["Standard"]

    @property
    def current_option(self) -> str | None:
        val = (self.coordinator.data or {}).get("active_view")
        if val and val in self.options:
            return str(val)
        return self.options[0] if self.options else None

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_send_control({"action": "set_view", "title": option})
