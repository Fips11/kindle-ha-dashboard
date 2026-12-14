"""The Kindle HA E-Ink Dashboard integration."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import async_register_admin_service

from .const import (
    ATTR_ACTIVATE,
    ATTR_DEVICE_ID,
    ATTR_HA_DASHBOARD_PATH,
    ATTR_HA_TOKEN,
    ATTR_HA_URL,
    DOMAIN,
    EVENT_COVER,
    EVENT_GESTURE,
    EVENT_TELEMETRY,
    SERVICE_DELETE_GESTURE,
    SERVICE_EXPORT_GESTURES,
    SERVICE_IMPORT_GESTURES,
    SERVICE_PUSH_HA_PROFILE,
    SERVICE_UPSERT_GESTURE,
)
from .coordinator import KindleConfigEntry, KindleCoordinator, async_resolve_default_ha_url

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.EVENT,
    Platform.LIGHT,
    Platform.SELECT,
    Platform.NUMBER,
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

SERVICE_UPSERT_GESTURE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): str,
        vol.Optional("item_type", default="template"): vol.In(["template", "slider"]),
        vol.Required("item"): dict,
    }
)

SERVICE_DELETE_GESTURE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): str,
        vol.Required("gesture_id"): str,
    }
)

SERVICE_IMPORT_GESTURES_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): str,
        vol.Required("store"): dict,
    }
)

SERVICE_EXPORT_GESTURES_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): str,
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

    async def _handle_upsert_gesture(call: ServiceCall) -> None:
        coordinator = _resolve_coordinator(hass, call.data.get(ATTR_DEVICE_ID))
        await coordinator.async_upsert_gesture(
            item_type=str(call.data.get("item_type", "template")),
            item=dict(call.data["item"]),
        )

    async def _handle_delete_gesture(call: ServiceCall) -> None:
        coordinator = _resolve_coordinator(hass, call.data.get(ATTR_DEVICE_ID))
        await coordinator.async_delete_gesture(str(call.data["gesture_id"]))

    async def _handle_import_gestures(call: ServiceCall) -> None:
        coordinator = _resolve_coordinator(hass, call.data.get(ATTR_DEVICE_ID))
        await coordinator.async_import_gestures(dict(call.data["store"]))

    async def _handle_export_gestures(call: ServiceCall) -> dict[str, object]:
        coordinator = _resolve_coordinator(hass, call.data.get(ATTR_DEVICE_ID))
        store = await coordinator.async_export_gestures()
        return {"store": store}

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_UPSERT_GESTURE,
        _handle_upsert_gesture,
        schema=SERVICE_UPSERT_GESTURE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_DELETE_GESTURE,
        _handle_delete_gesture,
        schema=SERVICE_DELETE_GESTURE_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_IMPORT_GESTURES,
        _handle_import_gestures,
        schema=SERVICE_IMPORT_GESTURES_SCHEMA,
    )
    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_EXPORT_GESTURES,
        _handle_export_gestures,
        schema=SERVICE_EXPORT_GESTURES_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )


async def async_setup_entry(hass: HomeAssistant, entry: KindleConfigEntry) -> bool:
    """Set up Kindle HA E-Ink Dashboard from a config entry."""
    coordinator = KindleCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    entry.async_on_unload(
        hass.bus.async_listen(EVENT_TELEMETRY, coordinator.async_handle_telemetry_event)
    )
    entry.async_on_unload(
        hass.bus.async_listen(EVENT_COVER, coordinator.async_handle_cover_event)
    )
    entry.async_on_unload(
        hass.bus.async_listen(EVENT_GESTURE, coordinator.async_handle_gesture_event)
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
        for srv in (
            SERVICE_PUSH_HA_PROFILE,
            SERVICE_UPSERT_GESTURE,
            SERVICE_DELETE_GESTURE,
            SERVICE_IMPORT_GESTURES,
            SERVICE_EXPORT_GESTURES,
        ):
            if hass.services.has_service(DOMAIN, srv):
                hass.services.async_remove(DOMAIN, srv)
    return unloaded
