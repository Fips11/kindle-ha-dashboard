"""Constants and pure helpers for the Kindle HA E-Ink Dashboard integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "kindle_ha_dashboard"
DEFAULT_PORT = 8099
DEFAULT_SCAN_INTERVAL = timedelta(seconds=30)
API_TIMEOUT = 8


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
