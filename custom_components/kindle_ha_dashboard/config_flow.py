"""Config flow for Kindle HA E-Ink Dashboard (Zeroconf + manual + reconfigure)."""

from __future__ import annotations

import asyncio
from typing import Any

import voluptuous as vol
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser

from homeassistant.components import zeroconf as ha_zeroconf
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_DEVICE, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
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
    MANUAL_DEVICE_KEY,
    ZEROCONF_SERVICE_TYPE,
    normalize_ha_url,
    validate_dashboard_path,
)
from .coordinator import (
    KindleCoordinator,
    async_fetch_kindle_status,
    async_resolve_default_ha_url,
    get_ha_dashboards,
)

PORT_VALIDATOR = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))
PASSWORD_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
)
DISCOVERY_SCAN_SECONDS = 1.5


def _clean_host(raw: Any) -> str:
    """Normalize user-supplied host/IP by stripping accidental scheme and slashes."""
    host = str(raw or "").strip()
    for prefix in ("http://", "https://"):
        if host.lower().startswith(prefix):
            host = host[len(prefix) :]
            break
    return host.split("/", 1)[0].strip()


def _manual_entry_label(language: str | None) -> str:
    """Return localized label for manual IP entry fallback in the device picker."""
    if str(language or "").lower().startswith("de"):
        return "IP-Adresse manuell eingeben..."
    return "Enter IP address manually..."


async def async_discover_kindles(
    hass: HomeAssistant,
    exclude_ids: set[str | None] | None = None,
    timeout: float = DISCOVERY_SCAN_SECONDS,
) -> dict[str, dict[str, Any]]:
    """Briefly browse mDNS for unconfigured Kindle dashboards on the local network."""
    excluded = {str(x).upper() for x in (exclude_ids or set()) if x}
    found_names: set[str] = set()
    try:
        aiozc = await ha_zeroconf.async_get_async_instance(hass)
    except Exception:
        return {}

    def _on_service_state_change(
        zeroconf: Any,
        service_type: str,
        name: str,
        state_change: ServiceStateChange,
    ) -> None:
        if state_change in (ServiceStateChange.Added, ServiceStateChange.Updated):
            found_names.add(name)

    browser = AsyncServiceBrowser(
        aiozc.zeroconf,
        [ZEROCONF_SERVICE_TYPE],
        handlers=[_on_service_state_change],
    )
    try:
        await asyncio.sleep(timeout)
    finally:
        await browser.async_cancel()

    devices: dict[str, dict[str, Any]] = {}
    for name in sorted(found_names):
        try:
            info = await aiozc.async_get_service_info(ZEROCONF_SERVICE_TYPE, name, timeout=1000)
        except Exception:
            continue
        if info is None:
            continue
        addresses = info.parsed_scoped_addresses()
        ipv4 = [addr for addr in addresses if ":" not in addr]
        host = ipv4[0] if ipv4 else (addresses[0] if addresses else "")
        if not host:
            continue
        port = int(info.port or DEFAULT_PORT)
        props = info.decoded_properties or {}
        dev_id = str(props.get("id") or "").strip().upper()
        if dev_id and dev_id in excluded:
            continue
        model = str(props.get("model") or "Kindle").strip()
        key = f"{host}:{port}"
        devices[key] = {
            CONF_HOST: host,
            CONF_PORT: port,
            "name": model,
            "device_id": dev_id,
            "label": f"{model} ({host}:{port})",
        }
    return devices


class KindleDashboardConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Kindle HA E-Ink Dashboard."""

    VERSION = 1

    def __init__(self) -> None:
        self._discovered: dict[str, Any] = {}
        self._discovered_devices: dict[str, dict[str, Any]] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Scan mDNS for Kindles on the LAN or fall through to manual IP entry."""
        errors: dict[str, str] = {}

        if user_input is not None:
            choice = str(user_input.get(CONF_DEVICE, MANUAL_DEVICE_KEY))
            if choice == MANUAL_DEVICE_KEY or choice not in self._discovered_devices:
                return await self.async_step_manual()
            picked = self._discovered_devices[choice]
            host = str(picked[CONF_HOST])
            port = int(picked[CONF_PORT])
            token = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            try:
                status = await async_fetch_kindle_status(self.hass, host, port)
            except HomeAssistantError:
                errors["base"] = "cannot_connect"
            else:
                device_id = str(status["device_id"])
                await self.async_set_unique_id(device_id)
                self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})
                name = str(status.get("name") or picked.get("name") or "Kindle")
                return self.async_create_entry(
                    title=f"{name} ({host})",
                    data={CONF_HOST: host, CONF_PORT: port, CONF_ACCESS_TOKEN: token},
                )
        else:
            self._discovered_devices = await async_discover_kindles(
                self.hass, exclude_ids=self._async_current_ids()
            )
            if not self._discovered_devices:
                return await self.async_step_manual()

        options = {key: item["label"] for key, item in self._discovered_devices.items()}
        options[MANUAL_DEVICE_KEY] = _manual_entry_label(self.hass.config.language)
        default_key = next(iter(self._discovered_devices))
        schema = vol.Schema(
            {
                vol.Required(CONF_DEVICE, default=default_key): vol.In(options),
                vol.Optional(CONF_ACCESS_TOKEN, default=""): PASSWORD_SELECTOR,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle manual host/IP entry (e.g. across VPN or non-mDNS networks)."""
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
                vol.Optional(CONF_ACCESS_TOKEN, default=""): PASSWORD_SELECTOR,
            }
        )
        return self.async_show_form(step_id="manual", data_schema=schema, errors=errors)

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

        schema = vol.Schema({vol.Optional(CONF_ACCESS_TOKEN, default=""): PASSWORD_SELECTOR})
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
            raw_token = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            token = raw_token if raw_token else str(entry.data.get(CONF_ACCESS_TOKEN, "") or "").strip()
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
                vol.Optional(CONF_ACCESS_TOKEN, default=""): PASSWORD_SELECTOR,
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
        ha_dashboards = get_ha_dashboards(self.hass)
        known_paths = [path for path, _label in ha_dashboards]
        kindle_dash = str(
            ((coordinator.data or {}).get("ha_dashboard_path") if coordinator else None)
            or DEFAULT_DASHBOARD_PATH
        )
        if kindle_dash in known_paths:
            cur_dash = kindle_dash
        elif DEFAULT_DASHBOARD_PATH in known_paths:
            cur_dash = DEFAULT_DASHBOARD_PATH
        elif known_paths:
            cur_dash = known_paths[0]
        else:
            cur_dash = kindle_dash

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

        dash_options: list[selector.SelectOptionDict] = [
            selector.SelectOptionDict(value=path, label=label)
            for path, label in ha_dashboards
        ]
        if cur_dash and cur_dash not in known_paths:
            dash_options.append(selector.SelectOptionDict(value=cur_dash, label=cur_dash))

        schema = vol.Schema(
            {
                vol.Required(ATTR_HA_URL, default=suggested_url): str,
                vol.Required(ATTR_HA_TOKEN, default=""): PASSWORD_SELECTOR,
                vol.Required(ATTR_HA_DASHBOARD_PATH, default=cur_dash): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=dash_options,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                        custom_value=True,
                    )
                ),
                vol.Required(ATTR_ACTIVATE, default=True): bool,
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema, errors=errors)
