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

from . import pairing_crypto
from .const import (
    ATTR_HA_TOKEN,
    ATTR_HA_URL,
    DEFAULT_DASHBOARD_PATH,
    DEFAULT_PORT,
    DOMAIN,
    MANUAL_DEVICE_KEY,
    ZEROCONF_SERVICE_TYPE,
    normalize_ha_url,
)
from .coordinator import (
    KindleAuthError,
    KindleCoordinator,
    KindleForbiddenIpError,
    KindlePairingError,
    async_fetch_kindle_status,
    async_pair_kindle_with_pin,
    async_push_ha_profile_direct,
    async_resolve_default_ha_url,
    async_verify_kindle_token,
)

PORT_VALIDATOR = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))
PIN_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
)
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
        self._pending_entry: dict[str, Any] = {}

    async def _async_authenticate_secret(
        self, host: str, port: int, raw_secret: str
    ) -> tuple[str, dict[str, Any]]:
        """Authenticate with either a 6-digit SPEKE Pairing PIN or a direct API Bearer token."""
        if pairing_crypto.is_pairing_pin(raw_secret):
            return await async_pair_kindle_with_pin(self.hass, host, port, raw_secret)
        status = await async_verify_kindle_token(self.hass, host, port, raw_secret)
        return raw_secret, status

    @staticmethod
    def _auth_error_key(err: KindleAuthError) -> str:
        if isinstance(err, KindlePairingError) and err.reason in (
            "pairing_not_active",
            "invalid_pin",
            "pairing_locked",
            "pairing_ip_mismatch",
        ):
            return err.reason
        return "invalid_auth"

    async def _async_finish_or_step_ha_profile(
        self,
        *,
        host: str,
        port: int,
        api_token: str,
        status: dict[str, Any],
        fallback_name: str = "Kindle",
    ) -> ConfigFlowResult:
        """Create entry immediately if HA token exists on Kindle, else offer optional Step 2."""
        device_id = str(status["device_id"])
        await self.async_set_unique_id(device_id)
        self._abort_if_unique_id_configured(updates={CONF_HOST: host, CONF_PORT: port})
        name = str(status.get("name") or fallback_name or "Kindle")

        if status.get("ha_token_configured") is False:
            self._pending_entry = {
                CONF_HOST: host,
                CONF_PORT: port,
                CONF_ACCESS_TOKEN: api_token,
                "name": name,
                "ha_dashboard_path": str(status.get("ha_dashboard_path") or DEFAULT_DASHBOARD_PATH),
            }
            return await self.async_step_ha_profile()

        return self.async_create_entry(
            title=f"{name} ({host})",
            data={CONF_HOST: host, CONF_PORT: port, CONF_ACCESS_TOKEN: api_token},
        )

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
            raw_secret = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            if not raw_secret:
                errors[CONF_ACCESS_TOKEN] = "missing_token"
            else:
                try:
                    api_token, status = await self._async_authenticate_secret(host, port, raw_secret)
                except KindleAuthError as err:
                    errors["base"] = self._auth_error_key(err)
                except KindleForbiddenIpError:
                    errors["base"] = "forbidden_ip"
                except HomeAssistantError:
                    errors["base"] = "cannot_connect"
                else:
                    return await self._async_finish_or_step_ha_profile(
                        host=host,
                        port=port,
                        api_token=api_token,
                        status=status,
                        fallback_name=str(picked.get("name") or "Kindle"),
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
                vol.Optional(CONF_ACCESS_TOKEN, default=""): PIN_SELECTOR,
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
            raw_secret = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            if not raw_secret:
                errors[CONF_ACCESS_TOKEN] = "missing_token"
            else:
                try:
                    api_token, status = await self._async_authenticate_secret(host, port, raw_secret)
                except KindleAuthError as err:
                    errors["base"] = self._auth_error_key(err)
                except KindleForbiddenIpError:
                    errors["base"] = "forbidden_ip"
                except HomeAssistantError:
                    errors["base"] = "cannot_connect"
                else:
                    return await self._async_finish_or_step_ha_profile(
                        host=host,
                        port=port,
                        api_token=api_token,
                        status=status,
                    )

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_PORT, default=DEFAULT_PORT): PORT_VALIDATOR,
                vol.Required(CONF_ACCESS_TOKEN): PIN_SELECTOR,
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
        errors: dict[str, str] = {}

        if user_input is not None:
            raw_secret = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            if not raw_secret:
                errors[CONF_ACCESS_TOKEN] = "missing_token"
            else:
                try:
                    api_token, status = await self._async_authenticate_secret(host, port, raw_secret)
                except KindleAuthError as err:
                    errors["base"] = self._auth_error_key(err)
                except KindleForbiddenIpError:
                    errors["base"] = "forbidden_ip"
                except HomeAssistantError:
                    errors["base"] = "cannot_connect"
                else:
                    return await self._async_finish_or_step_ha_profile(
                        host=host,
                        port=port,
                        api_token=api_token,
                        status=status,
                        fallback_name=name,
                    )

        schema = vol.Schema({vol.Required(CONF_ACCESS_TOKEN): PIN_SELECTOR})
        return self.async_show_form(
            step_id="zeroconf_confirm",
            data_schema=schema,
            errors=errors,
            description_placeholders={"name": name, "host": host, "port": str(port)},
        )

    async def async_step_ha_profile(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Optional Step 2: push HA Long-Lived Access Token to the freshly paired Kindle."""
        pending = self._pending_entry
        host = str(pending.get(CONF_HOST) or "")
        port = int(pending.get(CONF_PORT) or DEFAULT_PORT)
        api_token = str(pending.get(CONF_ACCESS_TOKEN) or "")
        name = str(pending.get("name") or "Kindle")
        errors: dict[str, str] = {}

        suggested_url = await async_resolve_default_ha_url(self.hass, host)
        needs_manual_url = not bool(suggested_url)
        cur_dash = str(pending.get("ha_dashboard_path") or DEFAULT_DASHBOARD_PATH)

        if user_input is not None:
            raw_url = str(user_input.get(ATTR_HA_URL, suggested_url) or "").strip()
            raw_ha_token = str(user_input.get(ATTR_HA_TOKEN, "") or "").strip()

            if not raw_ha_token:
                # User skipped pushing HA token for now; finish creating entry
                return self.async_create_entry(
                    title=f"{name} ({host})",
                    data={CONF_HOST: host, CONF_PORT: port, CONF_ACCESS_TOKEN: api_token},
                )

            try:
                clean_url = normalize_ha_url(raw_url)
            except ValueError:
                errors[ATTR_HA_URL] = "invalid_url"
                needs_manual_url = True
                clean_url = raw_url

            if not errors:
                try:
                    await async_push_ha_profile_direct(
                        self.hass,
                        host=host,
                        port=port,
                        api_token=api_token,
                        ha_url=clean_url,
                        ha_token=raw_ha_token,
                        dashboard_path=cur_dash,
                        activate=True,
                    )
                except KindleForbiddenIpError:
                    errors["base"] = "forbidden_ip"
                except HomeAssistantError:
                    errors["base"] = "cannot_connect"
                else:
                    # Never store ha_token inside HA config_entries
                    return self.async_create_entry(
                        title=f"{name} ({host})",
                        data={CONF_HOST: host, CONF_PORT: port, CONF_ACCESS_TOKEN: api_token},
                    )

            suggested_url = raw_url or suggested_url

        fields: dict[Any, Any] = {}
        if needs_manual_url:
            fields[vol.Required(ATTR_HA_URL, default=suggested_url)] = str
        fields[vol.Optional(ATTR_HA_TOKEN, default="")] = PASSWORD_SELECTOR

        return self.async_show_form(
            step_id="ha_profile",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={
                "name": name,
                "host": host,
                "ha_url": suggested_url or "-",
            },
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow updating host, port, or re-pairing via 6-digit PIN / API token."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            host = _clean_host(user_input[CONF_HOST])
            port = int(user_input.get(CONF_PORT, DEFAULT_PORT))
            raw_secret = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            existing_token = str(entry.data.get(CONF_ACCESS_TOKEN, "") or "").strip()
            try:
                if raw_secret:
                    token, status = await self._async_authenticate_secret(host, port, raw_secret)
                else:
                    status = await async_verify_kindle_token(self.hass, host, port, existing_token)
                    token = existing_token
            except KindleAuthError as err:
                errors["base"] = self._auth_error_key(err)
            except KindleForbiddenIpError:
                errors["base"] = "forbidden_ip"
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
                vol.Optional(CONF_ACCESS_TOKEN, default=""): PIN_SELECTOR,
            }
        )
        return self.async_show_form(step_id="reconfigure", data_schema=schema, errors=errors)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return unified options flow for Kindle pairing (PIN) and HA profile push."""
        return KindleDashboardOptionsFlow()


class KindleDashboardOptionsFlow(OptionsFlow):
    """Unified dialog for (1) Kindle 6-digit SPEKE pairing and (2) pushing HA URL/token/dashboard."""

    async def _async_probe_status_labels(
        self, host: str, port: int, existing_api_token: str, cached_data: dict[str, Any]
    ) -> tuple[str, str]:
        """Return localized live status labels for (pairing_status, ha_token_status)."""
        is_de = str(getattr(self.hass.config, "language", "") or "").lower().startswith("de")
        ha_tok_cfg: bool | None = (
            bool(cached_data["ha_token_configured"])
            if "ha_token_configured" in cached_data
            else None
        )

        if not existing_api_token:
            pair_lbl = "Nicht gekoppelt" if is_de else "Not paired"
            if ha_tok_cfg is None:
                try:
                    st = await async_fetch_kindle_status(self.hass, host, port)
                    ha_tok_cfg = bool(st.get("ha_token_configured"))
                except KindleForbiddenIpError:
                    pair_lbl = "IP auf Kindle gesperrt (Sperrliste)" if is_de else "IP blocked on Kindle"
                except HomeAssistantError:
                    pass
        else:
            try:
                st = await async_verify_kindle_token(self.hass, host, port, existing_api_token)
                pair_lbl = "Gültig" if is_de else "Valid"
                if "ha_token_configured" in st:
                    ha_tok_cfg = bool(st["ha_token_configured"])
            except KindleAuthError:
                pair_lbl = "Abgelehnt / Widerrufen" if is_de else "Rejected / Revoked"
            except KindleForbiddenIpError:
                pair_lbl = "IP auf Kindle gesperrt (Sperrliste)" if is_de else "IP blocked on Kindle"
            except HomeAssistantError:
                pair_lbl = "Kindle nicht erreichbar" if is_de else "Kindle unreachable"

        if ha_tok_cfg is True:
            ha_lbl = "Vorhanden" if is_de else "Configured"
        elif ha_tok_cfg is False:
            ha_lbl = "Fehlt" if is_de else "Missing"
        else:
            ha_lbl = "Unbekannt" if is_de else "Unknown"
        return pair_lbl, ha_lbl

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show unified 2-field pairing + HA token dialog (auto-resolves HA URL & keeps dashboard)."""
        errors: dict[str, str] = {}
        coordinator: KindleCoordinator | None = getattr(self.config_entry, "runtime_data", None)
        target_host = str(self.config_entry.data.get(CONF_HOST, ""))
        target_port = int(self.config_entry.data.get(CONF_PORT, DEFAULT_PORT))
        existing_api_token = str(self.config_entry.data.get(CONF_ACCESS_TOKEN, "") or "").strip()

        suggested_url = await async_resolve_default_ha_url(self.hass, target_host)
        needs_manual_url = not bool(suggested_url)
        cur_dash = str(
            ((coordinator.data or {}).get("ha_dashboard_path") if coordinator else None)
            or DEFAULT_DASHBOARD_PATH
        )

        if user_input is not None:
            raw_pin_or_tok = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            raw_url = str(user_input.get(ATTR_HA_URL, suggested_url) or "").strip()
            raw_ha_token = str(user_input.get(ATTR_HA_TOKEN, "") or "").strip()

            if not raw_pin_or_tok and not raw_ha_token:
                errors["base"] = "nothing_provided"
            else:
                active_api_token = existing_api_token
                paired_now = False

                # Step A: If 6-digit PIN (or manual API token) was entered, pair/verify first
                if raw_pin_or_tok:
                    try:
                        if pairing_crypto.is_pairing_pin(raw_pin_or_tok):
                            active_api_token, _st = await async_pair_kindle_with_pin(
                                self.hass, target_host, target_port, raw_pin_or_tok
                            )
                        else:
                            await async_verify_kindle_token(
                                self.hass, target_host, target_port, raw_pin_or_tok
                            )
                            active_api_token = raw_pin_or_tok
                    except KindlePairingError as err:
                        errors["base"] = (
                            err.reason
                            if err.reason
                            in (
                                "pairing_not_active",
                                "invalid_pin",
                                "pairing_locked",
                                "pairing_ip_mismatch",
                            )
                            else "invalid_auth"
                        )
                    except KindleAuthError:
                        errors["base"] = "invalid_auth"
                    except KindleForbiddenIpError:
                        errors["base"] = "forbidden_ip"
                    except HomeAssistantError:
                        errors["base"] = "cannot_connect"
                    else:
                        paired_now = True
                        self.hass.config_entries.async_update_entry(
                            self.config_entry,
                            data={**self.config_entry.data, CONF_ACCESS_TOKEN: active_api_token},
                        )
                        if coordinator is not None:
                            coordinator.token = active_api_token

                # Step B: If HA Long-Lived Access Token was entered, push HA profile using active API token
                if not errors and raw_ha_token:
                    try:
                        clean_url = normalize_ha_url(raw_url)
                    except ValueError:
                        errors[ATTR_HA_URL] = "invalid_url"
                        needs_manual_url = True
                        clean_url = raw_url

                    if not errors:
                        if not active_api_token:
                            errors["base"] = "invalid_auth"
                        else:
                            try:
                                await async_push_ha_profile_direct(
                                    self.hass,
                                    host=target_host,
                                    port=target_port,
                                    api_token=active_api_token,
                                    ha_url=clean_url,
                                    ha_token=raw_ha_token,
                                    dashboard_path=cur_dash,
                                    activate=True,
                                )
                            except KindleAuthError:
                                errors["base"] = "invalid_auth"
                            except KindleForbiddenIpError:
                                errors["base"] = "forbidden_ip"
                            except HomeAssistantError:
                                errors["base"] = "cannot_connect"

                if not errors:
                    if coordinator is not None:
                        await coordinator.async_request_refresh()
                    # Never store ha_token inside Home Assistant's config_entries or options
                    return self.async_create_entry(title="", data={})

                if paired_now:
                    existing_api_token = active_api_token

            suggested_url = raw_url or suggested_url

        pair_status, ha_token_status = await self._async_probe_status_labels(
            target_host,
            target_port,
            existing_api_token,
            dict(coordinator.data or {}) if coordinator is not None else {},
        )

        fields: dict[Any, Any] = {
            vol.Optional(CONF_ACCESS_TOKEN, default=""): PIN_SELECTOR,
        }
        if needs_manual_url:
            fields[vol.Required(ATTR_HA_URL, default=suggested_url)] = str
        fields[vol.Optional(ATTR_HA_TOKEN, default="")] = PASSWORD_SELECTOR

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(fields),
            errors=errors,
            description_placeholders={
                "host": target_host,
                "pairing_status": pair_status,
                "ha_token_status": ha_token_status,
                "ha_url": suggested_url or "-",
            },
        )
