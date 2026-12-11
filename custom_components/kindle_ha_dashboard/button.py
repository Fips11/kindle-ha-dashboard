"""Button entities for Kindle HA E-Ink Dashboard."""

from __future__ import annotations

from dataclasses import dataclass

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity, ButtonEntityDescription
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import KindleConfigEntry, KindleCoordinator
from .entity import KindleEntity


@dataclass(frozen=True, kw_only=True)
class KindleButtonDescription(ButtonEntityDescription):
    """Describes a Kindle control action button."""

    action: str


BUTTON_DESCRIPTIONS: tuple[KindleButtonDescription, ...] = (
    KindleButtonDescription(
        key="refresh",
        translation_key="refresh",
        action="refresh",
        icon="mdi:refresh",
    ),
    KindleButtonDescription(
        key="full_refresh",
        translation_key="full_refresh",
        action="full_refresh",
        icon="mdi:monitor-shimmer",
        entity_category=EntityCategory.CONFIG,
    ),
    KindleButtonDescription(
        key="lock_now",
        translation_key="lock_now",
        action="lock_now",
        icon="mdi:lock",
    ),
    KindleButtonDescription(
        key="reboot",
        translation_key="reboot",
        action="reboot",
        icon="mdi:restart",
        device_class=ButtonDeviceClass.RESTART,
        entity_category=EntityCategory.CONFIG,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: KindleConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Kindle action buttons."""
    coordinator = entry.runtime_data
    async_add_entities(KindleButton(coordinator, desc) for desc in BUTTON_DESCRIPTIONS)


class KindleButton(KindleEntity, ButtonEntity):
    """Triggers a one-shot action on the Kindle PW2."""

    entity_description: KindleButtonDescription

    def __init__(
        self,
        coordinator: KindleCoordinator,
        description: KindleButtonDescription,
    ) -> None:
        super().__init__(coordinator, description.key)
        self.entity_description = description

    async def async_press(self) -> None:
        await self.coordinator.async_send_control({"action": self.entity_description.action})
