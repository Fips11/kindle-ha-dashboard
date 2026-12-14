"""Base entity for Kindle HA E-Ink Dashboard."""

from __future__ import annotations

from homeassistant.helpers.device_registry import CONNECTION_NETWORK_MAC, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, format_host_for_url
from .coordinator import KindleCoordinator


class KindleEntity(CoordinatorEntity[KindleCoordinator]):
    """Shared base entity attaching DeviceInfo and unique_id conventions."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: KindleCoordinator, key: str) -> None:
        super().__init__(coordinator)
        data = coordinator.data or {}
        device_id = str(data.get("device_id") or coordinator.config_entry.unique_id or coordinator.host)
        self._attr_unique_id = f"{device_id}_{key}"

    @property
    def device_info(self) -> DeviceInfo:
        data = self.coordinator.data or {}
        device_id = str(data.get("device_id") or self.coordinator.config_entry.unique_id or self.coordinator.host)
        mac = str(data.get("mac") or "").strip()
        connections = {(CONNECTION_NETWORK_MAC, mac)} if mac else set()
        return DeviceInfo(
            identifiers={(DOMAIN, device_id)},
            connections=connections,
            manufacturer="Amazon / KUAL",
            model=str(data.get("model") or "Kindle"),
            name=str(data.get("name") or "Kindle"),
            sw_version=str(data.get("sw_version") or "1.11.0"),
            configuration_url=f"http://{format_host_for_url(self.coordinator.host)}:{self.coordinator.port}/api/status",
        )
