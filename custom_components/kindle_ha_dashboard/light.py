"""Frontlight entity for Kindle HA E-Ink Dashboard."""

from __future__ import annotations

from typing import Any

from homeassistant.components.light import ATTR_BRIGHTNESS, ColorMode, LightEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import ha_to_kindle_brightness, kindle_to_ha_brightness
from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle frontlight entity."""
    async_add_entities([KindleFrontlight(entry.runtime_data)])


class KindleFrontlight(KindleEntity, LightEntity):
    """Controls the Kindle PW2 frontlight (0..24 mapped to HA 0..255)."""

    _attr_translation_key = "frontlight"
    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_icon = "mdi:lightbulb-on-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "frontlight")
        self._last_nonzero_level = 12

    @property
    def _current_level(self) -> int:
        raw = (self.coordinator.data or {}).get("frontlight")
        try:
            lvl = int(raw) if raw is not None else 0
        except (TypeError, ValueError):
            lvl = 0
        if lvl > 0:
            self._last_nonzero_level = lvl
        return lvl

    @property
    def is_on(self) -> bool:
        return self._current_level > 0

    @property
    def brightness(self) -> int:
        return kindle_to_ha_brightness(self._current_level)

    async def async_turn_on(self, **kwargs: Any) -> None:
        if ATTR_BRIGHTNESS in kwargs:
            level = ha_to_kindle_brightness(int(kwargs[ATTR_BRIGHTNESS]))
        else:
            cur = self._current_level
            level = cur if cur > 0 else self._last_nonzero_level
        if level > 0:
            self._last_nonzero_level = level
        await self.coordinator.async_send_control({"action": "set_frontlight", "level": level})

    async def async_turn_off(self, **kwargs: Any) -> None:
        if self._current_level > 0:
            self._last_nonzero_level = self._current_level
        await self.coordinator.async_send_control({"action": "set_frontlight", "level": 0})
