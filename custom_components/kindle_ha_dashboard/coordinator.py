"""DataUpdateCoordinator for the Kindle HA E-Ink Dashboard."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime
import logging
import time
from typing import Any
from urllib.parse import urlparse

import aiohttp

from homeassistant.components.lovelace import LOVELACE_DATA
from homeassistant.components.network import async_get_source_ip
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_HOST, CONF_PORT
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import pairing_crypto
from .const import (
    API_TIMEOUT,
    DASHBOARD_PATH_RE,
    DEFAULT_DASHBOARD_PATH,
    DEFAULT_PORT,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    format_host_for_url,
    is_ip_literal,
    normalize_ha_url,
    validate_dashboard_path,
)

_LOGGER = logging.getLogger(__name__)

type KindleConfigEntry = ConfigEntry[KindleCoordinator]


def get_ha_dashboards(hass: HomeAssistant) -> list[tuple[str, str]]:
    """Return available Lovelace dashboards as (url_path, display_label) pairs."""
    is_de = str(getattr(hass.config, "language", "") or "").lower().startswith("de")
    default_title = "Übersicht" if is_de else "Overview"

    lovelace_data = hass.data.get(LOVELACE_DATA)
    raw_dashboards = getattr(lovelace_data, "dashboards", None)

    custom: list[tuple[str, str]] = []
    has_default = False

    if isinstance(raw_dashboards, dict):
        for key, dash_obj in raw_dashboards.items():
            if key is None:
                has_default = True
                continue
            path = str(key).strip()
            if not path or not DASHBOARD_PATH_RE.fullmatch(path):
                continue
            cfg = getattr(dash_obj, "config", None)
            title = str(cfg.get("title") or "").strip() if isinstance(cfg, dict) else ""
            label = f"{title} ({path})" if title and title != path else path
            custom.append((path, label))

    custom.sort(key=lambda item: item[0].lower())
    result: list[tuple[str, str]] = []
    if has_default or not custom:
        result.append(("lovelace", f"{default_title} (lovelace)"))
    result.extend(custom)
    return result


async def async_resolve_default_ha_url(hass: HomeAssistant, target_host: str = "") -> str:
    """Resolve a Kindle-reachable Home Assistant URL, preferring an IPv4 address over .local."""
    internal_url = ""
    try:
        internal_url = get_url(
            hass,
            allow_external=False,
            allow_cloud=False,
            prefer_external=False,
        ).rstrip("/")
    except NoURLAvailableError:
        internal_url = str(hass.config.internal_url or "").strip().rstrip("/")

    if internal_url:
        host = urlparse(internal_url).hostname or ""
        if is_ip_literal(host):
            return internal_url

    # Kindle BusyBox cannot resolve .local mDNS names, so prefer the outbound LAN IPv4 address.
    try:
        source_ip = await async_get_source_ip(hass, target_ip=target_host or None)
    except Exception:
        source_ip = None

    if source_ip and is_ip_literal(source_ip):
        api_cfg = hass.config.api
        use_ssl = bool(api_cfg and api_cfg.use_ssl)
        port = int(api_cfg.port) if api_cfg and api_cfg.port else 8123
        scheme = "https" if use_ssl else "http"
        host_fmt = f"[{source_ip}]" if ":" in source_ip else source_ip
        if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
            return f"{scheme}://{host_fmt}"
        return f"{scheme}://{host_fmt}:{port}"

    return internal_url


async def async_fetch_kindle_status(
    hass: HomeAssistant,
    host: str,
    port: int,
) -> dict[str, Any]:
    """Fetch live device status JSON from Kindle /api/status."""
    session = async_get_clientsession(hass)
    url = f"http://{format_host_for_url(host)}:{port}/api/status"
    try:
        async with asyncio.timeout(API_TIMEOUT), session.get(url) as resp:
            if resp.status == 403:
                raise KindleForbiddenIpError(
                    "Forbidden: this Home Assistant IP is blocked on the Kindle"
                )
            resp.raise_for_status()
            data = await resp.json(content_type=None)
    except HomeAssistantError:
        raise
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise HomeAssistantError(f"Kindle status request failed: {err}") from err
    if not isinstance(data, dict) or not data.get("device_id"):
        raise HomeAssistantError("Invalid status payload from Kindle")
    return data


class KindleAuthError(HomeAssistantError):
    """Raised when the Kindle rejects the API Bearer token (HTTP 401)."""


class KindleForbiddenIpError(HomeAssistantError):
    """Raised when the Kindle IP filter blocks this Home Assistant IP (HTTP 403)."""


class KindlePairingError(KindleAuthError):
    """Raised when the 6-digit SPEKE pairing handshake fails."""

    def __init__(self, reason: str, message: str = "") -> None:
        super().__init__(message or reason)
        self.reason = reason


async def _async_get_ha_client_id(hass: HomeAssistant) -> str:
    """Best-effort lookup of this Home Assistant instance UUID for pairing resilience."""
    try:
        from homeassistant.helpers import instance_id as ha_instance_id  # noqa: PLC0415

        return str(await ha_instance_id.async_get(hass) or "").strip()
    except Exception:
        return ""


async def async_pair_kindle_with_pin(
    hass: HomeAssistant,
    host: str,
    port: int,
    pin: str,
) -> tuple[str, dict[str, Any]]:
    """Run 6-digit PIN SPEKE-DH pairing against Kindle and return (api_token, status)."""
    norm_pin = pairing_crypto.normalize_pin(pin)
    if not pairing_crypto.is_pairing_pin(norm_pin):
        raise KindlePairingError("invalid_pin", "Pairing PIN must be 6 digits")

    session = async_get_clientsession(hass)
    base = f"http://{format_host_for_url(host)}:{port}"
    client_id = await _async_get_ha_client_id(hass)

    # 1. Hello: obtain ephemeral nonce & Kindle DH public key
    try:
        async with (
            asyncio.timeout(API_TIMEOUT),
            session.post(f"{base}/api/pair/hello", json={"client_id": client_id}) as resp,
        ):
            data = await resp.json(content_type=None)
            if resp.status == 403:
                err_code = str((data or {}).get("error") or "")
                if err_code == "forbidden_ip":
                    raise KindleForbiddenIpError(
                        "Forbidden: this Home Assistant IP is blocked on the Kindle"
                    )
                if err_code == "pairing_ip_mismatch":
                    raise KindlePairingError("pairing_ip_mismatch", "Pairing was started for a different IP")
                raise KindlePairingError("pairing_not_active", "Pairing mode is not active on the Kindle")
            resp.raise_for_status()
    except HomeAssistantError:
        raise
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise HomeAssistantError(f"Kindle pairing hello failed: {err}") from err

    if not isinstance(data, dict) or not data.get("ok"):
        raise KindlePairingError("pairing_failed", f"Invalid pairing hello response: {data}")

    device_id = str(data.get("device_id") or "").strip()
    nonce_hex = str(data.get("nonce") or "").strip()
    device_pub_hex = str(data.get("device_pub") or "").strip()
    try:
        client_pub_hex, confirm_ha, expected_confirm_kindle, api_token = (
            await hass.async_add_executor_job(
                pairing_crypto.client_compute_exchange,
                norm_pin,
                device_id,
                nonce_hex,
                device_pub_hex,
            )
        )
    except ValueError as err:
        raise KindlePairingError("pairing_failed", f"Invalid Kindle pairing parameters: {err}") from err

    # 2. Finish: prove PIN knowledge first, then verify Kindle confirmation MAC
    try:
        async with (
            asyncio.timeout(API_TIMEOUT),
            session.post(
                f"{base}/api/pair/finish",
                json={
                    "nonce": nonce_hex,
                    "client_pub": client_pub_hex,
                    "confirm": confirm_ha,
                    "client_id": client_id,
                },
            ) as resp,
        ):
            finish_data = await resp.json(content_type=None)
            if resp.status == 401:
                if isinstance(finish_data, dict) and finish_data.get("locked"):
                    raise KindlePairingError(
                        "pairing_locked",
                        "Pairing closed after 3 failed attempts — generate a new code on the Kindle",
                    )
                raise KindlePairingError("invalid_pin", "Wrong 6-digit pairing PIN")
            if resp.status == 403:
                err_code = str((finish_data or {}).get("error") or "")
                if err_code == "pairing_ip_mismatch":
                    raise KindlePairingError("pairing_ip_mismatch", "Pairing IP mismatch")
                raise KindlePairingError("pairing_not_active", "Pairing session is no longer active")
            resp.raise_for_status()
    except HomeAssistantError:
        raise
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise HomeAssistantError(f"Kindle pairing finish failed: {err}") from err

    if not isinstance(finish_data, dict) or not finish_data.get("ok"):
        raise KindlePairingError("pairing_failed", f"Kindle rejected pairing finish: {finish_data}")

    if not pairing_crypto.verify_server_confirm(
        str(finish_data.get("confirm") or ""),
        expected_confirm_kindle,
    ):
        raise KindlePairingError("pairing_failed", "Kindle key confirmation mismatch")

    status = finish_data.get("status")
    if not isinstance(status, dict) or not status.get("device_id"):
        status = await async_fetch_kindle_status(hass, host, port)
    return api_token, status


async def async_push_ha_profile_direct(
    hass: HomeAssistant,
    host: str,
    port: int,
    api_token: str,
    ha_url: str,
    ha_token: str,
    dashboard_path: str,
    activate: bool = True,
) -> dict[str, Any]:
    """Push HA URL, Long-Lived Access Token, and dashboard path directly using a verified API token."""
    clean_url = normalize_ha_url(ha_url)
    clean_ha_token = str(ha_token or "").strip()
    if not clean_ha_token:
        raise HomeAssistantError("Home Assistant token must not be empty")
    clean_dash = validate_dashboard_path(dashboard_path or DEFAULT_DASHBOARD_PATH)

    session = async_get_clientsession(hass)
    url = f"http://{format_host_for_url(host)}:{port}/api/control"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {str(api_token or '').strip()}",
    }
    payload = {
        "action": "upsert_ha_profile",
        "ha_url": clean_url,
        "ha_token": clean_ha_token,
        "ha_dashboard_path": clean_dash,
        "activate": bool(activate),
    }
    try:
        async with asyncio.timeout(API_TIMEOUT), session.post(url, json=payload, headers=headers) as resp:
            if resp.status == 401:
                raise KindleAuthError("Kindle rejected API token while pushing HA profile")
            if resp.status == 403:
                raise HomeAssistantError("Forbidden: this Home Assistant IP is blocked on the Kindle")
            resp.raise_for_status()
            res = await resp.json(content_type=None)
    except HomeAssistantError:
        raise
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise HomeAssistantError(f"Failed to push HA profile to Kindle: {err}") from err
    if not isinstance(res, dict) or not res.get("ok"):
        raise HomeAssistantError(f"Kindle rejected HA profile push: {res}")
    return res


async def async_verify_kindle_token(
    hass: HomeAssistant,
    host: str,
    port: int,
    token: str,
) -> dict[str, Any]:
    """Verify the Bearer API token against Kindle POST /api/control and return status."""
    clean_token = str(token or "").strip()
    if not clean_token:
        raise KindleAuthError("API token is required")

    session = async_get_clientsession(hass)
    url = f"http://{format_host_for_url(host)}:{port}/api/control"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {clean_token}",
    }
    try:
        async with (
            asyncio.timeout(API_TIMEOUT),
            session.post(url, json={"action": "verify_auth"}, headers=headers) as resp,
        ):
            if resp.status == 401:
                raise KindleAuthError("Invalid or unconfigured Kindle API token")
            if resp.status == 403:
                raise KindleForbiddenIpError(
                    "Forbidden: this Home Assistant IP is blocked on the Kindle"
                )
            resp.raise_for_status()
            res = await resp.json(content_type=None)
    except HomeAssistantError:
        raise
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise HomeAssistantError(f"Kindle auth check failed: {err}") from err

    if not isinstance(res, dict) or not res.get("ok"):
        raise HomeAssistantError(f"Kindle rejected auth check: {res}")
    status = res.get("status")
    if isinstance(status, dict) and status.get("device_id"):
        return status
    return await async_fetch_kindle_status(hass, host, port)


class KindleCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls Kindle /api/status and dispatches /api/control commands."""

    config_entry: KindleConfigEntry

    def __init__(self, hass: HomeAssistant, entry: KindleConfigEntry) -> None:
        self.host: str = entry.data[CONF_HOST]
        self.port: int = int(entry.data.get(CONF_PORT, DEFAULT_PORT))
        self.token: str = str(entry.data.get(CONF_ACCESS_TOKEN, "") or "").strip()
        self.device_id: str = str(entry.unique_id or "").strip().upper()
        self.desired_sleep_mode: bool = False
        self.desired_sleep_updated_ts: int = 0
        self._pending_ha_wakeup: bool = False
        self.desired_sleep_dashboard: str = ""
        self.desired_sleep_interval_sec: int | None = None
        self.desired_sleep_settings_ts: int = 0
        self.last_seen: datetime | None = None
        self._gesture_listeners: list[Callable[[str, dict[str, Any]], None]] = []
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{self.host}",
            update_interval=DEFAULT_SCAN_INTERVAL,
        )

    def set_desired_sleep_mode(self, enabled: bool) -> None:
        """Record desired sleep mode in HA for immediate push or wakeup pull."""
        self.desired_sleep_mode = bool(enabled)
        self.desired_sleep_updated_ts = int(time.time())
        self._pending_ha_wakeup = not bool(enabled)
        self.async_update_listeners()

    def set_desired_sleep_settings(
        self,
        dashboard: str | None = None,
        interval_sec: int | None = None,
    ) -> None:
        """Record desired sleep dashboard/interval in HA so Kindle pulls them on wakeup."""
        if dashboard is not None:
            self.desired_sleep_dashboard = str(dashboard).strip()
        if interval_sec is not None:
            self.desired_sleep_interval_sec = max(60, min(86400, int(interval_sec)))
        self.desired_sleep_settings_ts = int(time.time())
        self.async_update_listeners()

    @callback
    def async_handle_telemetry_event(self, event: Event) -> None:
        """Accept battery & connectivity telemetry pushed by the Kindle on Sleep wakeup."""
        raw = event.data
        if not isinstance(raw, dict):
            return
        ev_dev_id = str(raw.get("device_id") or "").strip().upper()
        if not ev_dev_id or (self.device_id and ev_dev_id != self.device_id):
            return
        if not self.device_id:
            self.device_id = ev_dev_id

        merged = dict(self.data or {})
        merged["device_id"] = ev_dev_id

        for int_key, lo, hi in (
            ("battery_pct", 0, 100),
            ("battery_mv", 0, 10000),
            ("battery_ma", -10000, 10000),
            ("battery_mah", 0, 10000),
            ("battery_cycles", 0, 100000),
            ("storage_free_mb", 0, 1000000),
            ("uptime_sec", 0, 100000000),
            ("frontlight", 0, 255),
            ("frontlight_max", 1, 255),
        ):
            if raw.get(int_key) is not None:
                try:
                    val = int(raw[int_key])
                    if lo <= val <= hi:
                        merged[int_key] = val
                except (TypeError, ValueError):
                    pass

        for float_key, lo_f, hi_f in (
            ("battery_temp_c", -30.0, 100.0),
            ("memory_used_pct", 0.0, 100.0),
        ):
            if raw.get(float_key) is not None:
                try:
                    fval = round(float(raw[float_key]), 1)
                    if lo_f <= fval <= hi_f:
                        merged[float_key] = fval
                except (TypeError, ValueError):
                    pass

        for bool_key in ("charging", "dashboard_active", "cover_open"):
            if raw.get(bool_key) is not None:
                merged[bool_key] = bool(raw[bool_key])

        if raw.get("dashboard_active") is False:
            if not self.desired_sleep_mode and not self._pending_ha_wakeup:
                self.desired_sleep_mode = True
                self.desired_sleep_updated_ts = int(time.time())
        elif raw.get("dashboard_active") is True:
            self._pending_ha_wakeup = False

        for str_key in ("wifi_signal", "ip", "sw_version", "sleep_dashboard_path", "ha_sync_str"):
            if raw.get(str_key) is not None:
                val_s = str(raw[str_key]).strip()
                if val_s and len(val_s) <= 64:
                    merged[str_key] = val_s

        now = dt_util.utcnow()
        self.last_seen = now
        merged["last_seen"] = now
        self.async_set_updated_data(merged)

    @callback
    def async_handle_cover_event(self, event: Event) -> None:
        """Accept immediate cover open/close events pushed by the Kindle."""
        raw = event.data
        if not isinstance(raw, dict):
            return
        ev_dev_id = str(raw.get("device_id") or "").strip().upper()
        if not ev_dev_id or (self.device_id and ev_dev_id != self.device_id):
            return
        if not self.device_id:
            self.device_id = ev_dev_id
        if raw.get("cover_open") is None:
            return

        merged = dict(self.data or {})
        merged["device_id"] = ev_dev_id
        merged["cover_open"] = bool(raw["cover_open"])
        now = dt_util.utcnow()
        self.last_seen = now
        merged["last_seen"] = now
        self.async_set_updated_data(merged)

    @callback
    def async_register_gesture_listener(
        self, listener: Callable[[str, dict[str, Any]], None]
    ) -> Callable[[], None]:
        """Register a listener notified on Kindle gesture/slider events."""
        self._gesture_listeners.append(listener)

        def _unsub() -> None:
            if listener in self._gesture_listeners:
                self._gesture_listeners.remove(listener)

        return _unsub

    @callback
    def async_handle_gesture_event(self, event: Event) -> None:
        """Accept immediate gesture or slider events pushed by the Kindle."""
        raw = event.data
        if not isinstance(raw, dict):
            return
        ev_dev_id = str(raw.get("device_id") or "").strip().upper()
        if not ev_dev_id or (self.device_id and ev_dev_id != self.device_id):
            return
        if not self.device_id:
            self.device_id = ev_dev_id

        kind = "slider" if str(raw.get("kind") or "").lower() == "slider" else "gesture"
        attrs: dict[str, Any] = {
            "gesture_id": str(raw.get("gesture_id") or ""),
            "name": str(raw.get("name") or ""),
        }
        for key in ("score", "value", "delta", "entity_id", "event_name"):
            if raw.get(key) is not None and raw.get(key) != "":
                attrs[key] = raw.get(key)

        now = dt_util.utcnow()
        self.last_seen = now
        for cb in list(self._gesture_listeners):
            cb(kind, attrs)

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            data = await async_fetch_kindle_status(self.hass, self.host, self.port)
        except HomeAssistantError as err:
            # While the Kindle is intentionally in Sleep Display deep sleep, keep cached
            # battery & last_seen telemetry permanently visible instead of unavailable.
            if self.desired_sleep_mode and self.data:
                cached = dict(self.data)
                cached["dashboard_active"] = False
                if self.last_seen is not None:
                    cached["last_seen"] = self.last_seen
                return cached
            raise UpdateFailed(str(err)) from err
        if data.get("device_id"):
            self.device_id = str(data["device_id"]).strip().upper()
        now = dt_util.utcnow()
        self.last_seen = now
        data["last_seen"] = now
        if data.get("dashboard_active"):
            self._pending_ha_wakeup = False
        # If the Kindle came back online in Interactive mode (e.g. manual Power-button wakeup),
        # mirror that back to the Sleep Mode switch so HA stays in sync.
        if (
            self.desired_sleep_mode
            and data.get("dashboard_active")
            and (time.time() - self.desired_sleep_updated_ts) > 15
        ):
            self.desired_sleep_mode = False
        if self.desired_sleep_settings_ts == 0:
            if data.get("sleep_dashboard_path"):
                self.desired_sleep_dashboard = str(data["sleep_dashboard_path"]).strip()
            if data.get("sleep_interval_sec") is not None:
                try:
                    self.desired_sleep_interval_sec = int(data["sleep_interval_sec"])
                except (TypeError, ValueError):
                    pass
        return data

    async def async_send_control(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send a control command to Kindle /api/control and update coordinator state."""
        session = async_get_clientsession(self.hass)
        url = f"http://{format_host_for_url(self.host)}:{self.port}/api/control"
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        try:
            async with (
                asyncio.timeout(API_TIMEOUT + 4),
                session.post(url, json=payload, headers=headers) as resp,
            ):
                if resp.status == 401:
                    raise HomeAssistantError("Unauthorized: check Kindle API_TOKEN")
                if resp.status == 403:
                    raise HomeAssistantError(
                        "Forbidden: this Home Assistant IP is blocked on the Kindle"
                    )
                resp.raise_for_status()
                res = await resp.json(content_type=None)
        except HomeAssistantError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(f"Kindle control command failed: {err}") from err

        if not isinstance(res, dict) or not res.get("ok"):
            raise HomeAssistantError(f"Kindle rejected command: {res}")

        status = res.get("status")
        if isinstance(status, dict):
            self.async_set_updated_data(status)
        else:
            await self.async_request_refresh()
        return res

    async def async_push_ha_profile(
        self,
        ha_url: str,
        ha_token: str,
        dashboard_path: str | None = None,
        activate: bool = True,
    ) -> dict[str, Any]:
        """Push a Home Assistant server URL and access token to the Kindle."""
        clean_url = normalize_ha_url(ha_url)
        clean_token = str(ha_token or "").strip()
        if not clean_token:
            raise HomeAssistantError("Home Assistant access token must not be empty")
        raw_dash = dashboard_path or (self.data or {}).get("ha_dashboard_path") or DEFAULT_DASHBOARD_PATH
        clean_dash = validate_dashboard_path(str(raw_dash))
        return await self.async_send_control(
            {
                "action": "upsert_ha_profile",
                "ha_url": clean_url,
                "ha_token": clean_token,
                "ha_dashboard_path": clean_dash,
                "activate": bool(activate),
            }
        )

    async def async_push_app_update(
        self,
        bundle_bytes: bytes,
        sha256_hex: str,
        version: str,
    ) -> dict[str, Any]:
        """Push a gzipped Kindle extension archive to POST /api/update."""
        session = async_get_clientsession(self.hass)
        url = f"http://{format_host_for_url(self.host)}:{self.port}/api/update"
        headers: dict[str, str] = {
            "Content-Type": "application/gzip",
            "X-Update-Version": str(version or "").strip(),
        }
        if sha256_hex:
            headers["X-Update-Sha256"] = str(sha256_hex).strip().lower()
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        try:
            async with (
                asyncio.timeout(45),
                session.post(url, data=bundle_bytes, headers=headers) as resp,
            ):
                if resp.status == 401:
                    raise HomeAssistantError("Unauthorized: check Kindle API_TOKEN")
                if resp.status == 403:
                    body_err: dict[str, Any] = {}
                    try:
                        body_err = await resp.json(content_type=None)
                    except Exception:
                        pass
                    msg = str(body_err.get("error") or "").strip()
                    raise HomeAssistantError(
                        msg
                        or "Forbidden: remote update is disabled or this Home Assistant IP is blocked on the Kindle"
                    )
                resp.raise_for_status()
                res = await resp.json(content_type=None)
        except HomeAssistantError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise HomeAssistantError(f"Kindle app update upload failed: {err}") from err

        if not isinstance(res, dict) or not res.get("ok"):
            raise HomeAssistantError(f"Kindle rejected update: {res}")
        return res

    async def async_upsert_gesture(
        self,
        item_type: str,
        item: dict[str, Any],
    ) -> dict[str, Any]:
        """Create or update a gesture template or slider on the Kindle."""
        return await self.async_send_control(
            {
                "action": "upsert_gesture",
                "item_type": str(item_type or "template").strip().lower(),
                "item": dict(item),
            }
        )

    async def async_delete_gesture(self, gesture_id: str) -> dict[str, Any]:
        """Delete a gesture template or slider by ID on the Kindle."""
        return await self.async_send_control(
            {
                "action": "delete_gesture",
                "id": str(gesture_id or "").strip(),
            }
        )

    async def async_import_gestures(self, store: dict[str, Any]) -> dict[str, Any]:
        """Import a complete gestures.json store onto the Kindle."""
        return await self.async_send_control(
            {
                "action": "import_gestures",
                "store": dict(store),
            }
        )

    async def async_export_gestures(self) -> dict[str, Any]:
        """Fetch and return the current gestures.json store from the Kindle."""
        data = await async_fetch_kindle_status(self.hass, self.host, self.port)
        self.async_set_updated_data(data)
        cfg = data.get("gestures_config")
        return dict(cfg) if isinstance(cfg, dict) else {"version": 1, "templates": [], "sliders": []}
