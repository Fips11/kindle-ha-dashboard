"""DataUpdateCoordinator for the Kindle HA E-Ink Dashboard."""

from __future__ import annotations

import asyncio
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
                raise HomeAssistantError(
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
        self.desired_sleep_dashboard: str = ""
        self.desired_sleep_interval_sec: int | None = None
        self.desired_sleep_settings_ts: int = 0
        self.last_seen: datetime | None = None
        self.selected_wifi_point_id: str = ""
        self.wifi_point_draft: dict[str, Any] = {}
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

        for bool_key in ("charging", "dashboard_active", "wifi_tracking_enabled", "wifi_tracking_sleep"):
            if raw.get(bool_key) is not None:
                merged[bool_key] = bool(raw[bool_key])

        if raw.get("wifi_tracking_interval_sec") is not None:
            try:
                iv = int(raw["wifi_tracking_interval_sec"])
                if 15 <= iv <= 3600:
                    merged["wifi_tracking_interval_sec"] = iv
            except (TypeError, ValueError):
                pass

        if isinstance(raw.get("wifi_pos"), dict):
            merged["wifi_pos"] = dict(raw["wifi_pos"])
        if isinstance(raw.get("wifi_points"), list):
            merged["wifi_points"] = list(raw["wifi_points"])
        if isinstance(raw.get("wifi_links"), list):
            merged["wifi_links"] = list(raw["wifi_links"])
        if isinstance(raw.get("wifi_checklist"), dict):
            merged["wifi_checklist"] = dict(raw["wifi_checklist"])
        if isinstance(raw.get("wifi_device_char"), dict):
            merged["wifi_device_char"] = dict(raw["wifi_device_char"])

        for str_key in ("wifi_signal", "ip", "sw_version", "sleep_dashboard_path", "ha_sync_str"):
            if raw.get(str_key) is not None:
                val_s = str(raw[str_key]).strip()
                if val_s and len(val_s) <= 64:
                    merged[str_key] = val_s

        now = dt_util.utcnow()
        self.last_seen = now
        merged["last_seen"] = now
        self.async_set_updated_data(merged)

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

    async def async_update_wifi_point(
        self,
        point_id: str,
        name: str | None = None,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
        distance_m: float | None = None,
        axis_lock: str | None = None,
        is_router: bool | None = None,
    ) -> dict[str, Any]:
        """Rename or correct coordinates/axis of a Wi-Fi calibration point on the Kindle."""
        pid = str(point_id or "").strip()
        if not pid:
            raise HomeAssistantError("point_id must not be empty")
        payload: dict[str, Any] = {"action": "wifi_point_update", "point_id": pid}
        if name is not None:
            payload["name"] = str(name).strip()
        if x is not None:
            payload["x"] = float(x)
        if y is not None:
            payload["y"] = float(y)
        if z is not None:
            payload["z"] = float(z)
        if distance_m is not None:
            payload["distance_m"] = float(distance_m)
        if axis_lock is not None:
            payload["axis_lock"] = str(axis_lock).strip().lower()
        if is_router is not None:
            payload["is_router"] = bool(is_router)
        return await self.async_send_control(payload)

    async def async_delete_wifi_point(self, point_id: str) -> dict[str, Any]:
        """Delete a stored Wi-Fi calibration point on the Kindle."""
        pid = str(point_id or "").strip()
        if not pid:
            raise HomeAssistantError("point_id must not be empty")
        res = await self.async_send_control({"action": "wifi_point_delete", "point_id": pid})
        if self.selected_wifi_point_id == pid:
            self.selected_wifi_point_id = ""
            self.wifi_point_draft = {}
            self.async_update_listeners()
        return res

    def get_wifi_points(self) -> list[dict[str, Any]]:
        """Return list of Wi-Fi calibration points from latest Kindle status."""
        pts = (self.data or {}).get("wifi_points")
        return [p for p in pts if isinstance(p, dict) and p.get("id")] if isinstance(pts, list) else []

    def get_selected_wifi_point(self) -> dict[str, Any] | None:
        """Return currently selected Wi-Fi point (auto-selecting first if needed)."""
        pts = self.get_wifi_points()
        if not pts:
            return None
        for pt in pts:
            if pt.get("id") == self.selected_wifi_point_id:
                return pt
        first = pts[0]
        self.selected_wifi_point_id = str(first["id"])
        self._load_wifi_point_draft(first)
        return first

    def _load_wifi_point_draft(self, pt: dict[str, Any]) -> None:
        self.wifi_point_draft = {
            "name": str(pt.get("name") or pt.get("id") or ""),
            "is_router": bool(pt.get("is_router", False)),
            "x": pt.get("x"),
            "y": pt.get("y"),
            "z": pt.get("z"),
            "axis_lock": str(pt.get("axis_lock") or "none"),
        }

    def select_wifi_point(self, point_id: str) -> None:
        """Select a Wi-Fi point in the HA device-page editor and load its values."""
        pts = self.get_wifi_points()
        for pt in pts:
            if pt.get("id") == point_id:
                self.selected_wifi_point_id = point_id
                self._load_wifi_point_draft(pt)
                self.async_update_listeners()
                return

    def set_wifi_point_draft(self, **kwargs: Any) -> None:
        """Stage edited field values for the selected Wi-Fi point before saving."""
        self.get_selected_wifi_point()
        if not self.selected_wifi_point_id:
            return
        self.wifi_point_draft.update(kwargs)
        self.async_update_listeners()

    def set_wifi_point_role(self, role: str) -> None:
        """Stage role (router origin vs. free/axis-bound point) for selected point."""
        self.get_selected_wifi_point()
        if not self.selected_wifi_point_id:
            return
        clean = str(role or "none").strip().lower()
        if clean == "router":
            self.wifi_point_draft.update(
                {"is_router": True, "axis_lock": "none", "x": 0.0, "y": 0.0, "z": 0.0}
            )
        else:
            self.wifi_point_draft.update({"is_router": False, "axis_lock": clean})
        self.async_update_listeners()

    async def async_save_wifi_point_draft(self) -> dict[str, Any]:
        """Push staged Wi-Fi point edits to the Kindle and reload the 3D model."""
        pt = self.get_selected_wifi_point()
        if pt is None:
            raise HomeAssistantError("No Wi-Fi calibration point available to save")
        d = self.wifi_point_draft or {}
        res = await self.async_update_wifi_point(
            point_id=str(pt["id"]),
            name=d.get("name"),
            x=d.get("x"),
            y=d.get("y"),
            z=d.get("z"),
            axis_lock=d.get("axis_lock"),
            is_router=bool(d.get("is_router", False)),
        )
        updated = self.get_selected_wifi_point()
        if updated is not None:
            self._load_wifi_point_draft(updated)
            self.async_update_listeners()
        return res

    async def async_delete_selected_wifi_point(self) -> dict[str, Any]:
        """Delete the currently selected Wi-Fi point on the Kindle."""
        pt = self.get_selected_wifi_point()
        if pt is None:
            raise HomeAssistantError("No Wi-Fi calibration point selected")
        return await self.async_delete_wifi_point(str(pt["id"]))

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
