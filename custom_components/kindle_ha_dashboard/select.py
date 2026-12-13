"""Select entities for Kindle Lovelace view and pattern lock mode."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator, get_ha_dashboards
from .entity import KindleEntity

LOCK_MODE_OPTIONS = ["off", "control", "full"]
UI_LANG_OPTIONS = ["en", "de"]
ON_CHARGE_START_OPTIONS = ["wake_interactive", "sync_only", "ignore"]
ON_CHARGE_END_OPTIONS = ["wake_interactive", "sync_only", "sleep", "ignore"]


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
            KindleDashboardSelect(coordinator),
            KindleSleepDashboardSelect(coordinator),
            KindleLockModeSelect(coordinator),
            KindleLanguageSelect(coordinator),
            KindleOnChargeStartSelect(coordinator),
            KindleOnChargeEndSelect(coordinator),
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


class KindleDashboardSelect(KindleEntity, SelectEntity):
    """Select which Home Assistant Lovelace dashboard the Kindle renders."""

    _attr_translation_key = "dashboard_select"
    _attr_icon = "mdi:view-dashboard-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "dashboard_select")

    @property
    def options(self) -> list[str]:
        opts = [path for path, _label in get_ha_dashboards(self.hass)]
        cur = str((self.coordinator.data or {}).get("ha_dashboard_path") or "").strip()
        if cur and cur not in opts:
            opts.append(cur)
        return opts or ["lovelace"]

    @property
    def current_option(self) -> str | None:
        cur = str((self.coordinator.data or {}).get("ha_dashboard_path") or "").strip()
        if cur:
            return cur
        return self.options[0] if self.options else None

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_send_control(
            {"action": "set_config", "ha_dashboard_path": option}
        )


class KindleSleepDashboardSelect(KindleEntity, SelectEntity):
    """Select the 2nd Home Assistant dashboard rendered in low-power Sleep Display mode."""

    _attr_translation_key = "sleep_dashboard_select"
    _attr_icon = "mdi:weather-night"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "sleep_dashboard_select")

    @property
    def available(self) -> bool:
        """Allow updating sleep dashboard while Kindle is asleep (pulled on wakeup)."""
        return True

    @property
    def options(self) -> list[str]:
        opts = [path for path, _label in get_ha_dashboards(self.hass)]
        cur = (
            self.coordinator.desired_sleep_dashboard
            or str((self.coordinator.data or {}).get("sleep_dashboard_path") or "").strip()
        )
        if cur and cur not in opts:
            opts.append(cur)
        return opts or ["lovelace"]

    @property
    def current_option(self) -> str | None:
        if self.coordinator.desired_sleep_dashboard:
            return self.coordinator.desired_sleep_dashboard
        cur = str((self.coordinator.data or {}).get("sleep_dashboard_path") or "").strip()
        if cur:
            return cur
        return self.options[0] if self.options else None

    async def async_select_option(self, option: str) -> None:
        self.coordinator.set_desired_sleep_settings(dashboard=option)
        try:
            await self.coordinator.async_send_control(
                {"action": "set_config", "sleep_dashboard_path": option}
            )
        except HomeAssistantError:
            # Kindle may be asleep; new dashboard will be pulled on wakeup.
            pass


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


class KindleOnChargeStartSelect(KindleEntity, SelectEntity):
    """Select how Sleep Display responds when charging starts."""

    _attr_translation_key = "on_charge_start"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = ON_CHARGE_START_OPTIONS
    _attr_icon = "mdi:battery-plus-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "on_charge_start")

    @property
    def current_option(self) -> str | None:
        val = str((self.coordinator.data or {}).get("on_charge_start") or "wake_interactive")
        return val if val in ON_CHARGE_START_OPTIONS else "wake_interactive"

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_send_control(
            {"action": "set_config", "on_charge_start": option}
        )


class KindleOnChargeEndSelect(KindleEntity, SelectEntity):
    """Select how the Kindle responds when charging ends / is unplugged."""

    _attr_translation_key = "on_charge_end"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = ON_CHARGE_END_OPTIONS
    _attr_icon = "mdi:battery-minus-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "on_charge_end")

    @property
    def current_option(self) -> str | None:
        val = str((self.coordinator.data or {}).get("on_charge_end") or "wake_interactive")
        return val if val in ON_CHARGE_END_OPTIONS else "wake_interactive"

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_send_control(
            {"action": "set_config", "on_charge_end": option}
        )
