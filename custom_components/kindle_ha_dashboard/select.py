"""Select entities for Kindle Lovelace view and pattern lock mode."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import WIFI_INTERVAL_MAP
from .coordinator import KindleConfigEntry, KindleCoordinator, get_ha_dashboards
from .entity import KindleEntity

LOCK_MODE_OPTIONS = ["off", "control", "full"]
UI_LANG_OPTIONS = ["en", "de"]
WIFI_INTERVAL_OPTIONS = list(WIFI_INTERVAL_MAP.keys())
WIFI_ROLE_OPTIONS = ["none", "router", "+x", "-x", "+y", "-y"]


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
            KindleWifiIntervalSelect(coordinator),
            KindleWifiPointSelect(coordinator),
            KindleWifiPointRoleSelect(coordinator),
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


class KindleWifiIntervalSelect(KindleEntity, SelectEntity):
    """Select normal-mode Wi-Fi 3D tracking interval (15s up to 60m)."""

    _attr_translation_key = "wifi_tracking_interval"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = WIFI_INTERVAL_OPTIONS
    _attr_icon = "mdi:timer-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "wifi_tracking_interval")

    @property
    def current_option(self) -> str | None:
        sec = (self.coordinator.data or {}).get("wifi_tracking_interval_sec")
        if sec is None:
            return "60s"
        try:
            iv = int(sec)
        except (TypeError, ValueError):
            return "60s"
        for lbl, val in WIFI_INTERVAL_MAP.items():
            if val == iv:
                return lbl
        return min(WIFI_INTERVAL_MAP.items(), key=lambda kv: abs(kv[1] - iv))[0]

    async def async_select_option(self, option: str) -> None:
        sec = WIFI_INTERVAL_MAP.get(option, 60)
        await self.coordinator.async_send_control({"action": "set_wifi_tracking", "interval_sec": sec})


class KindleWifiPointSelect(KindleEntity, SelectEntity):
    """Select which recorded Wi-Fi point to inspect/edit/delete on the device page."""

    _attr_translation_key = "wifi_point_select"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_icon = "mdi:map-marker-check-outline"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "wifi_point_select")

    @staticmethod
    def _format_pt(pt: dict) -> str:
        pid = str(pt.get("id") or "")
        name = str(pt.get("name") or pid)
        mode = str(pt.get("mode") or "simple")
        m_lbl = "4x90+H" if mode == "rotation_90_upright" else ("4x90" if mode == "rotation_90" else "Einfach")
        return f"{pid}: {name} [{m_lbl}]"

    @property
    def options(self) -> list[str]:
        pts = self.coordinator.get_wifi_points()
        return [self._format_pt(p) for p in pts] or ["—"]

    @property
    def current_option(self) -> str | None:
        pt = self.coordinator.get_selected_wifi_point()
        if pt is None:
            return "—"
        return self._format_pt(pt)

    async def async_select_option(self, option: str) -> None:
        pid = option.split(":", 1)[0].strip()
        if pid and pid != "—":
            self.coordinator.select_wifi_point(pid)


class KindleWifiPointRoleSelect(KindleEntity, SelectEntity):
    """Select role / floor-plan axis (none, router, +x, -x, +y, -y) for selected point."""

    _attr_translation_key = "wifi_point_role"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = WIFI_ROLE_OPTIONS
    _attr_icon = "mdi:axis-arrow"

    def __init__(self, coordinator: KindleCoordinator) -> None:
        super().__init__(coordinator, "wifi_point_role")

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.get_selected_wifi_point() is not None

    @property
    def current_option(self) -> str | None:
        pt = self.coordinator.get_selected_wifi_point()
        if pt is None:
            return "none"
        d = self.coordinator.wifi_point_draft
        if d.get("is_router", pt.get("is_router", False)):
            return "router"
        val = str(d.get("axis_lock", pt.get("axis_lock", "none")) or "none")
        return val if val in WIFI_ROLE_OPTIONS else "none"

    async def async_select_option(self, option: str) -> None:
        self.coordinator.set_wifi_point_role(option)
