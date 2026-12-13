"""Text entity for renaming the selected Wi-Fi calibration point in HA."""

from __future__ import annotations

from homeassistant.components.text import TextEntity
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
    """Set up Kindle text entities."""
    coordinator = entry.runtime_data
    async_add_entities([KindleWifiPointNameText(coordinator)])


class KindleWifiPointNameText(KindleEntity, TextEntity):
    """Editable name for the currently selected Wi-Fi calibration point."""

    _attr_translation_key = "wifi_point_name"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_native_min = 1
    _attr_native_max = 48
    _attr_icon = "mdi:tag-edit-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "wifi_point_name")

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.get_selected_wifi_point() is not None

    @property
    def native_value(self) -> str | None:
        pt = self.coordinator.get_selected_wifi_point()
        if pt is None:
            return None
        val = self.coordinator.wifi_point_draft.get("name", pt.get("name", ""))
        return str(val or "")

    async def async_set_value(self, value: str) -> None:
        self.coordinator.set_wifi_point_draft(name=str(value).strip()[:48])
