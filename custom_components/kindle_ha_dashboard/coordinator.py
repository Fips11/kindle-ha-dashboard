"""DataUpdateCoordinator for the Kindle HA E-Ink Dashboard."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import aiohttp

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import API_TIMEOUT, DEFAULT_PORT, DEFAULT_SCAN_INTERVAL, DOMAIN

_LOGGER = logging.getLogger(__name__)

type KindleConfigEntry = ConfigEntry[KindleCoordinator]


async def async_fetch_kindle_status(
    hass: HomeAssistant,
    host: str,
    port: int,
) -> dict[str, Any]:
    """Fetch live device status JSON from Kindle /api/status."""
    session = async_get_clientsession(hass)
    url = f"http://{host}:{port}/api/status"
    try:
        async with asyncio.timeout(API_TIMEOUT), session.get(url) as resp:
            resp.raise_for_status()
            data = await resp.json(content_type=None)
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
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{self.host}",
            update_interval=DEFAULT_SCAN_INTERVAL,
        )

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            return await async_fetch_kindle_status(self.hass, self.host, self.port)
        except HomeAssistantError as err:
            raise UpdateFailed(str(err)) from err

    async def async_send_control(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send a control command to Kindle /api/control and update coordinator state."""
        session = async_get_clientsession(self.hass)
        url = f"http://{self.host}:{self.port}/api/control"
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
                resp.raise_for_status()
                res = await resp.json(content_type=None)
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
