"""Constants and pure helpers for the Kindle HA E-Ink Dashboard integration."""

from __future__ import annotations

from datetime import timedelta
import ipaddress
import re
from urllib.parse import urlparse

DOMAIN = "kindle_ha_dashboard"
DEFAULT_PORT = 8099
DEFAULT_SCAN_INTERVAL = timedelta(seconds=30)
API_TIMEOUT = 8
DEFAULT_DASHBOARD_PATH = "kindle-dashboard"
ZEROCONF_SERVICE_TYPE = "_kindle-ha._tcp.local."
MANUAL_DEVICE_KEY = "__manual__"
EVENT_TELEMETRY = "kindle_ha_dashboard_telemetry"

SERVICE_PUSH_HA_PROFILE = "push_ha_profile"
SERVICE_UPDATE_WIFI_POINT = "update_wifi_point"
SERVICE_DELETE_WIFI_POINT = "delete_wifi_point"
ATTR_DEVICE_ID = "device_id"
ATTR_HA_URL = "ha_url"
ATTR_HA_TOKEN = "ha_token"
ATTR_HA_DASHBOARD_PATH = "ha_dashboard_path"
ATTR_ACTIVATE = "activate"
ATTR_POINT_ID = "point_id"
ATTR_NAME = "name"
ATTR_X = "x"
ATTR_Y = "y"
ATTR_Z = "z"
ATTR_DISTANCE_M = "distance_m"
ATTR_AXIS_LOCK = "axis_lock"
ATTR_IS_ROUTER = "is_router"

WIFI_INTERVAL_MAP: dict[str, int] = {
    "15s": 15,
    "30s": 30,
    "60s": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "60m": 3600,
}

DASHBOARD_PATH_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def is_ip_literal(host: str) -> bool:
    """Return True if host is an IPv4 or IPv6 literal address."""
    try:
        ipaddress.ip_address(str(host or "").strip())
        return True
    except ValueError:
        return False


def format_host_for_url(host: str) -> str:
    """Wrap raw IPv6 literals in brackets for use in http:// URLs."""
    clean = str(host or "").strip()
    if ":" in clean and not clean.startswith("["):
        return f"[{clean}]"
    return clean


def normalize_ha_url(raw: str) -> str:
    """Validate and normalize an http(s) Home Assistant base URL."""
    clean = str(raw or "").strip().rstrip("/")
    parsed = urlparse(clean)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"Invalid Home Assistant URL: {raw}")
    return clean


def validate_dashboard_path(raw: str) -> str:
    """Validate a Lovelace dashboard url_path."""
    clean = str(raw or "").strip()
    if not DASHBOARD_PATH_RE.match(clean):
        raise ValueError(f"Invalid dashboard path: {raw}")
    return clean


def ha_to_kindle_brightness(brightness: int) -> int:
    """Convert Home Assistant 0..255 brightness into Kindle 0..24 level."""
    if brightness <= 0:
        return 0
    return max(1, min(24, round(brightness * 24 / 255)))


def kindle_to_ha_brightness(level: int) -> int:
    """Convert Kindle 0..24 frontlight level into Home Assistant 0..255 brightness."""
    if level <= 0:
        return 0
    return max(1, min(255, round(level * 255 / 24)))
