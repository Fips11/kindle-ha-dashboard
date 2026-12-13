"""The Kindle HA E-Ink Dashboard integration."""

from __future__ import annotations

from pathlib import Path

import voluptuous as vol

from homeassistant.components.http import StaticPathConfig
from homeassistant.components.lovelace import LOVELACE_DATA
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import async_register_admin_service

from .const import (
    ATTR_ACTIVATE,
    ATTR_AXIS_LOCK,
    ATTR_DEVICE_ID,
    ATTR_DISTANCE_M,
    ATTR_HA_DASHBOARD_PATH,
    ATTR_HA_TOKEN,
    ATTR_HA_URL,
    ATTR_IS_ROUTER,
    ATTR_NAME,
    ATTR_POINT_ID,
    ATTR_X,
    ATTR_Y,
    ATTR_Z,
    DOMAIN,
    EVENT_TELEMETRY,
    SERVICE_DELETE_WIFI_POINT,
    SERVICE_PUSH_HA_PROFILE,
    SERVICE_UPDATE_WIFI_POINT,
)
from .coordinator import KindleConfigEntry, KindleCoordinator, async_resolve_default_ha_url

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.LIGHT,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.TEXT,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.UPDATE,
]

SERVICE_PUSH_HA_PROFILE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): str,
        vol.Optional(ATTR_HA_URL): str,
        vol.Required(ATTR_HA_TOKEN): str,
        vol.Optional(ATTR_HA_DASHBOARD_PATH): str,
        vol.Optional(ATTR_ACTIVATE, default=True): bool,
    }
)

SERVICE_UPDATE_WIFI_POINT_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): str,
        vol.Required(ATTR_POINT_ID): str,
        vol.Optional(ATTR_NAME): str,
        vol.Optional(ATTR_X): vol.Coerce(float),
        vol.Optional(ATTR_Y): vol.Coerce(float),
        vol.Optional(ATTR_Z): vol.Coerce(float),
        vol.Optional(ATTR_DISTANCE_M): vol.Coerce(float),
        vol.Optional(ATTR_AXIS_LOCK): vol.In(["none", "+x", "-x", "+y", "-y"]),
        vol.Optional(ATTR_IS_ROUTER): bool,
    }
)

SERVICE_DELETE_WIFI_POINT_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): str,
        vol.Required(ATTR_POINT_ID): str,
    }
)


def _resolve_coordinator(hass: HomeAssistant, device_id: str | None) -> KindleCoordinator:
    """Resolve the target KindleCoordinator from device_id or single loaded entry."""
    loaded_entries: list[KindleConfigEntry] = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED and getattr(entry, "runtime_data", None) is not None
    ]
    if not loaded_entries:
        raise HomeAssistantError("No active Kindle HA E-Ink Dashboard integration found")

    if device_id:
        dev_reg = dr.async_get(hass)
        device = dev_reg.async_get(device_id)
        if device is None:
            raise HomeAssistantError(f"Unknown Kindle device_id: {device_id}")
        for entry in loaded_entries:
            if entry.entry_id in device.config_entries:
                return entry.runtime_data
        raise HomeAssistantError(f"Device {device_id} is not associated with an active Kindle entry")

    if len(loaded_entries) == 1:
        return loaded_entries[0].runtime_data
    raise HomeAssistantError("Multiple Kindle devices configured; please specify device_id")


def _register_services(hass: HomeAssistant) -> None:
    """Register domain services once."""
    if hass.services.has_service(DOMAIN, SERVICE_PUSH_HA_PROFILE):
        return

    async def _handle_push_ha_profile(call: ServiceCall) -> None:
        coordinator = _resolve_coordinator(hass, call.data.get(ATTR_DEVICE_ID))
        ha_url = str(call.data.get(ATTR_HA_URL) or "").strip()
        if not ha_url:
            ha_url = await async_resolve_default_ha_url(hass, coordinator.host)
        if not ha_url:
            raise HomeAssistantError("Could not determine Home Assistant URL; specify ha_url explicitly")
        try:
            await coordinator.async_push_ha_profile(
                ha_url=ha_url,
                ha_token=str(call.data[ATTR_HA_TOKEN]),
                dashboard_path=call.data.get(ATTR_HA_DASHBOARD_PATH),
                activate=bool(call.data.get(ATTR_ACTIVATE, True)),
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_PUSH_HA_PROFILE,
        _handle_push_ha_profile,
        schema=SERVICE_PUSH_HA_PROFILE_SCHEMA,
    )

    async def _handle_update_wifi_point(call: ServiceCall) -> None:
        coordinator = _resolve_coordinator(hass, call.data.get(ATTR_DEVICE_ID))
        await coordinator.async_update_wifi_point(
            point_id=str(call.data[ATTR_POINT_ID]),
            name=call.data.get(ATTR_NAME),
            x=call.data.get(ATTR_X),
            y=call.data.get(ATTR_Y),
            z=call.data.get(ATTR_Z),
            distance_m=call.data.get(ATTR_DISTANCE_M),
            axis_lock=call.data.get(ATTR_AXIS_LOCK),
            is_router=call.data.get(ATTR_IS_ROUTER),
        )

    async def _handle_delete_wifi_point(call: ServiceCall) -> None:
        coordinator = _resolve_coordinator(hass, call.data.get(ATTR_DEVICE_ID))
        await coordinator.async_delete_wifi_point(point_id=str(call.data[ATTR_POINT_ID]))

    if not hass.services.has_service(DOMAIN, SERVICE_UPDATE_WIFI_POINT):
        hass.services.async_register(
            DOMAIN,
            SERVICE_UPDATE_WIFI_POINT,
            _handle_update_wifi_point,
            schema=SERVICE_UPDATE_WIFI_POINT_SCHEMA,
        )
    if not hass.services.has_service(DOMAIN, SERVICE_DELETE_WIFI_POINT):
        hass.services.async_register(
            DOMAIN,
            SERVICE_DELETE_WIFI_POINT,
            _handle_delete_wifi_point,
            schema=SERVICE_DELETE_WIFI_POINT_SCHEMA,
        )


CARD_STATIC_URL = "/kindle_ha_dashboard_static"
CARD_RESOURCE_URL = f"{CARD_STATIC_URL}/kindle-3d-map-card.js?v=1"


async def _async_register_lovelace_card(hass: HomeAssistant) -> None:
    """Serve kindle-3d-map-card.js statically and auto-register it as a Lovelace resource."""
    if hass.data.get(f"{DOMAIN}_card_registered"):
        return
    www_dir = Path(__file__).resolve().parent / "www"
    if not www_dir.is_dir():
        return
    try:
        if hasattr(hass, "http") and hass.http is not None:
            await hass.http.async_register_static_paths(
                [StaticPathConfig(CARD_STATIC_URL, str(www_dir), cache_headers=False)]
            )
    except Exception:
        return
    hass.data[f"{DOMAIN}_card_registered"] = True

    try:
        lovelace = hass.data.get(LOVELACE_DATA)
        resources = getattr(lovelace, "resources", None)
        if resources is not None and hasattr(resources, "async_items") and hasattr(resources, "async_create_item"):
            existing = [str(item.get("url") or "") for item in resources.async_items()]
            if not any("kindle-3d-map-card.js" in u for u in existing):
                await resources.async_create_item({"res_type": "module", "url": CARD_RESOURCE_URL})
    except Exception:
        pass


async def async_setup_entry(hass: HomeAssistant, entry: KindleConfigEntry) -> bool:
    """Set up Kindle HA E-Ink Dashboard from a config entry."""
    await _async_register_lovelace_card(hass)
    coordinator = KindleCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    entry.async_on_unload(
        hass.bus.async_listen(EVENT_TELEMETRY, coordinator.async_handle_telemetry_event)
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _register_services(hass)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: KindleConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    remaining = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.entry_id != entry.entry_id and e.state is ConfigEntryState.LOADED
    ]
    if unloaded and not remaining:
        for svc in (SERVICE_PUSH_HA_PROFILE, SERVICE_UPDATE_WIFI_POINT, SERVICE_DELETE_WIFI_POINT):
            if hass.services.has_service(DOMAIN, svc):
                hass.services.async_remove(DOMAIN, svc)
    return unloaded
