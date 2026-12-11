"""Select entities for Kindle Lovelace view and pattern lock mode."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity

LOCK_MODE_OPTIONS = ["off", "control", "full"]
UI_LANG_OPTIONS = ["en", "de"]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle select entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            KindleViewSelect(coordinator),
            KindleLockModeSelect(coordinator),
            KindleLanguageSelect(coordinator),
        ]
    )


class KindleViewSelect(KindleEntity, SelectEntity):
    """Select active page/view displayed on the Kindle."""

    _attr_translation_key = "active_view_select"
    _attr_icon = "mdi:book-open-page-variant"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "active_view_select")

    @property
    def options(self) -> list[str]:
        views = (self.coordinator.data or {}).get("views") or []
        opts = [str(v.get("title")) for v in views if isinstance(v, dict) and v.get("title")]
        return opts or ["Default"]

    @property
    def current_option(self) -> str | None:
        val = (self.coordinator.data or {}).get("active_view")
        if val and val in self.options:
            return str(val)
        return self.options[0] if self.options else None

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_send_control({"action": "set_view", "title": option})


class KindleLockModeSelect(KindleEntity, SelectEntity):
    """Select 3x3 pattern lock mode (off, control, full)."""

    _attr_translation_key = "lock_mode"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = LOCK_MODE_OPTIONS
    _attr_icon = "mdi:shield-lock-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "lock_mode")

    @property
    def current_option(self) -> str | None:
        val = str((self.coordinator.data or {}).get("lock_mode") or "off")
        return val if val in LOCK_MODE_OPTIONS else "off"

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_send_control({"action": "set_config", "lock_mode": option})


class KindleLanguageSelect(KindleEntity, SelectEntity):
    """Select display language on the Kindle (en or de)."""

    _attr_translation_key = "ui_language"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = UI_LANG_OPTIONS
    _attr_icon = "mdi:translate"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "ui_language")

    @property
    def current_option(self) -> str | None:
        val = str((self.coordinator.data or {}).get("ui_lang") or "en")
        return val if val in UI_LANG_OPTIONS else "en"

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_send_control({"action": "set_config", "ui_lang": option})
