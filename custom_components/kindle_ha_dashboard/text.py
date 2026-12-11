"""Text configuration entity for Kindle target Lovelace dashboard path."""

from __future__ import annotations

import re

from homeassistant.components.text import TextEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity

DASHBOARD_PATH_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle dashboard path text entity."""
    async_add_entities([KindleDashboardPathText(entry.runtime_data)])


class KindleDashboardPathText(KindleEntity, TextEntity):
    """Configures HA Lovelace dashboard url_path rendered by the Kindle."""

    _attr_translation_key = "dashboard_path"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min = 1
    _attr_native_max = 64
    _attr_pattern = r"^[A-Za-z0-9_-]{1,64}$"
    _attr_icon = "mdi:view-dashboard-edit-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "dashboard_path")

    @property
    def native_value(self) -> str | None:
        val = (self.coordinator.data or {}).get("ha_dashboard_path")
        return str(val) if val is not None else None

    async def async_set_value(self, value: str) -> None:
        clean = value.strip()
        if not DASHBOARD_PATH_RE.fullmatch(clean):
            raise ServiceValidationError(
                "Invalid dashboard path: only 1-64 characters [A-Za-z0-9_-] allowed"
            )
        await self.coordinator.async_send_control(
            {"action": "set_config", "ha_dashboard_path": clean}
        )
