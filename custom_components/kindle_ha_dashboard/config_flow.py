"""Config flow for Kindle HA E-Ink Dashboard (Zeroconf + manual + reconfigure)."""

from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_HOST, CONF_PORT
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo

from .const import (
    ATTR_ACTIVATE,
    ATTR_HA_DASHBOARD_PATH,
    ATTR_HA_TOKEN,
    ATTR_HA_URL,
    DEFAULT_DASHBOARD_PATH,
    DEFAULT_PORT,
    DOMAIN,
    normalize_ha_url,
    validate_dashboard_path,
)
from .coordinator import KindleCoordinator, async_fetch_kindle_status, async_resolve_default_ha_url

PORT_VALIDATOR = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))


def _clean_host(raw: Any) -> str:
    """Normalize user-supplied host/IP by stripping accidental scheme and slashes."""
    host = str(raw or "").strip()
    for prefix in ("http://", "https://"):
        if host.lower().startswith(prefix):
            host = host[len(prefix) :]
            break
    return host.split("/", 1)[0].strip()


class KindleDashboardConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Kindle HA E-Ink Dashboard."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual setup."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = _clean_host(user_input[CONF_HOST])
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            token = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            try:
                status = await async_fetch_kindle_status(self.hass, host, port)
            except HomeAssistantError:
                errors["base"] = "cannot_connect"
            else:
                device_id = str(status["device_id"])
                await self.async_set_unique_id(device_id)
                self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})
                name = str(status.get("name") or "Kindle")
                return self.async_create_entry(
                    title=f"{name} ({host})",
                    data={CONF_HOST: host, CONF_PORT: port, CONF_ACCESS_TOKEN: token},
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_PORT, default=DEFAULT_PORT): PORT_VALIDATOR,
                vol.Optional(CONF_ACCESS_TOKEN, default=""): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle mDNS/Zeroconf discovery of a Kindle device."""
        host = discovery_info.host
        port = int(discovery_info.port or DEFAULT_PORT)

        try:
            status = await async_fetch_kindle_status(self.hass, host, port)
        except HomeAssistantError:
            return self.async_abort(reason="cannot_connect")

        device_id = str(status["device_id"])
        name = str(status.get("name") or "Kindle")

        await self.async_set_unique_id(device_id)
        self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})

        self._discovered = {
            CONF_HOST: host,
            CONF_PORT: port,
            "device_id": device_id,
            "name": name,
        }
        self.context["title_placeholders"] = {"name": f"{name} ({host})"}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm adding the Zeroconf-discovered Kindle device."""
        host = str(self._discovered.get(CONF_HOST, ""))
        port = int(self._discovered.get(CONF_PORT, DEFAULT_PORT))
        name = str(self._discovered.get("name") or "Kindle")

        if user_input is not None:
            token = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            return self.async_create_entry(
                title=f"{name} ({host})",
                data={CONF_HOST: host, CONF_PORT: port, CONF_ACCESS_TOKEN: token},
            )

        schema = vol.Schema({vol.Optional(CONF_ACCESS_TOKEN, default=""): str})
        return self.async_show_form(
            step_id="zeroconf_confirm",
            data_schema=schema,
            description_placeholders={"name": name, "host": host, "port": str(port)},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow updating host, port, or optional API token."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = _clean_host(user_input[CONF_HOST])
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            token = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            try:
                status = await async_fetch_kindle_status(self.hass, host, port)
            except HomeAssistantError:
                errors["base"] = "cannot_connect"
            else:
                await self.async_set_unique_id(str(status["device_id"]))
                self._abort_if_unique_id_mismatch()
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={CONF_HOST: host, CONF_PORT: port, CONF_ACCESS_TOKEN: token},
                )

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=entry.data.get(CONF_HOST, "")): str,
                vol.Required(CONF_PORT, default=entry.data.get(CONF_PORT, DEFAULT_PORT)): PORT_VALIDATOR,
                vol.Optional(CONF_ACCESS_TOKEN, default=entry.data.get(CONF_ACCESS_TOKEN, "")): str,
            }
        )
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return options flow for pushing this HA server profile to the Kindle."""
        return KindleDashboardOptionsFlow()


class KindleDashboardOptionsFlow(OptionsFlow):
    """Push a Home Assistant URL, access token, and dashboard path to the Kindle."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show form and push profile to Kindle without storing the token in HA options."""
        errors: dict[str, str] = {}
        coordinator: KindleCoordinator | None = getattr(self.config_entry, "runtime_data", None)
        target_host = str(self.config_entry.data.get(CONF_HOST, ""))
        suggested_url = await async_resolve_default_ha_url(self.hass, target_host)
        cur_dash = str(
            ((coordinator.data or {}).get("ha_dashboard_path") if coordinator else None)
            or DEFAULT_DASHBOARD_PATH
        )

        if user_input is not None:
            raw_url = str(user_input.get(ATTR_HA_URL, "") or "").strip()
            raw_token = str(user_input.get(ATTR_HA_TOKEN, "") or "").strip()
            raw_dash = str(user_input.get(ATTR_HA_DASHBOARD_PATH, "") or "").strip()
            activate = bool(user_input.get(ATTR_ACTIVATE, True))

            try:
                clean_url = normalize_ha_url(raw_url)
            except ValueError:
                errors[ATTR_HA_URL] = "invalid_url"
                clean_url = raw_url

            if not raw_token:
                errors[ATTR_HA_TOKEN] = "missing_token"

            try:
                clean_dash = validate_dashboard_path(raw_dash)
            except ValueError:
                errors[ATTR_HA_DASHBOARD_PATH] = "invalid_dashboard_path"
                clean_dash = raw_dash

            if not errors:
                if coordinator is None:
                    errors["base"] = "cannot_connect"
                else:
                    try:
                        await coordinator.async_push_ha_profile(
                            ha_url=clean_url,
                            ha_token=raw_token,
                            dashboard_path=clean_dash,
                            activate=activate,
                        )
                    except HomeAssistantError:
                        errors["base"] = "cannot_connect"
                    else:
                        # Do not persist ha_token inside Home Assistant's config_entries storage
                        return self.async_create_entry(title="", data={})

            suggested_url = raw_url or suggested_url
            cur_dash = raw_dash or cur_dash

        schema = vol.Schema(
            {
                vol.Required(ATTR_HA_URL, default=suggested_url): str,
                vol.Required(ATTR_HA_TOKEN, default=""): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Required(ATTR_HA_DASHBOARD_PATH, default=cur_dash): str,
                vol.Required(ATTR_ACTIVATE, default=True): bool,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
