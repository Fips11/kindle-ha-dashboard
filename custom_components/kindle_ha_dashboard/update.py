"""Update entity for pushing local Kindle app updates from Home Assistant."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity

_BUNDLE_DIR = Path(__file__).resolve().parent
_BUNDLE_META_PATH = _BUNDLE_DIR / "kindle_bundle.json"
_BUNDLE_TAR_PATH = _BUNDLE_DIR / "kindle_bundle.tar.gz"


def _parse_semver(ver: str) -> tuple[int, ...] | None:
    """Parse dot-separated numeric version prefix (e.g. '1.8.0' -> (1, 8, 0))."""
    m = re.match(r"^\s*v?(\d+(?:\.\d+)*)", str(ver or ""))
    if not m:
        return None
    return tuple(int(p) for p in m.group(1).split("."))


def _read_bundle_meta() -> dict[str, Any]:
    """Read bundled Kindle extension metadata JSON from disk (runs in executor)."""
    if not _BUNDLE_META_PATH.exists():
        return {}
    return json.loads(_BUNDLE_META_PATH.read_text(encoding="utf-8"))


def _read_bundle_bytes() -> bytes:
    """Read bundled Kindle extension tar.gz bytes from disk (runs in executor)."""
    if not _BUNDLE_TAR_PATH.exists():
        raise FileNotFoundError(f"Bundled Kindle update archive not found: {_BUNDLE_TAR_PATH.name}")
    return _BUNDLE_TAR_PATH.read_bytes()


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle app update entity."""
    coordinator = entry.runtime_data
    bundle_meta = await hass.async_add_executor_job(_read_bundle_meta)
    async_add_entities([KindleAppUpdateEntity(coordinator, bundle_meta)])


class KindleAppUpdateEntity(KindleEntity, UpdateEntity):
    """Push the bundled Kindle extension directly from Home Assistant over LAN."""

    _attr_translation_key = "app_update"
    _attr_title = "Kindle HA E-Ink Dashboard"
    _attr_release_url = "https://github.com/Fips11/kindle-ha-dashboard/releases"
    _attr_supported_features = UpdateEntityFeature.INSTALL

    def __init__(self, coordinator: KindleCoordinator, bundle_meta: dict[str, Any]) -> None:
        super().__init__(coordinator, "app_update")
        self._bundle_version = str(bundle_meta.get("version") or "").strip() or None
        self._bundle_sha256 = str(bundle_meta.get("sha256") or "").strip().lower()
        self._bundle_size = int(bundle_meta.get("size") or 0)

    @property
    def installed_version(self) -> str | None:
        raw = str((self.coordinator.data or {}).get("sw_version") or "").strip()
        return raw or None

    @property
    def latest_version(self) -> str | None:
        return self._bundle_version or self.installed_version

    @property
    def release_summary(self) -> str | None:
        data = self.coordinator.data or {}
        if not self._bundle_version:
            return None
        if data.get("remote_update_enabled"):
            return (
                f"Local bundle v{self._bundle_version} ready to push over LAN "
                "(config.sh and ha_profiles.json are preserved)."
            )
        return (
            f"Local bundle v{self._bundle_version} available. "
            "Enable 'Remote Update' on the Kindle under Menu -> Options first."
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        data = self.coordinator.data or {}
        return {
            "remote_update_enabled": bool(data.get("remote_update_enabled", False)),
            "bundle_sha256": self._bundle_sha256[:12] if self._bundle_sha256 else None,
            "bundle_size": self._bundle_size,
        }

    def version_is_newer(self, latest_version: str, installed_version: str) -> bool:
        """Compare semantic versions cleanly so newer dev builds on Kindle are not downgraded."""
        latest_t = _parse_semver(latest_version)
        inst_t = _parse_semver(installed_version)
        if latest_t is not None and inst_t is not None:
            return latest_t > inst_t
        return latest_version != installed_version

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Push the local Kindle extension bundle via POST /api/update."""
        data = self.coordinator.data or {}
        if not data.get("remote_update_enabled", False):
            raise HomeAssistantError(
                "Remote update is disabled on the Kindle. "
                "Enable 'Remote Update' in the Kindle's Menu -> Options first."
            )
        if not self._bundle_version:
            raise HomeAssistantError("No local Kindle update bundle found in the integration")

        self._attr_in_progress = True
        self.async_write_ha_state()
        try:
            tar_bytes = await self.hass.async_add_executor_job(_read_bundle_bytes)
            await self.coordinator.async_push_app_update(
                bundle_bytes=tar_bytes,
                sha256_hex=self._bundle_sha256,
                version=self._bundle_version,
            )
            # Give the Kindle ~4 seconds to restart touch_dashboard.py with the new version.
            await asyncio.sleep(4.0)
            await self.coordinator.async_request_refresh()
        except FileNotFoundError as err:
            raise HomeAssistantError(str(err)) from err
        finally:
            self._attr_in_progress = False
            self.async_write_ha_state()
