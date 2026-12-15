"""pureliQ backwash filters in the same Grünbeck account.

pureliQ filters are not connected devices; the Grünbeck cloud only keeps a
backwash reminder for them (days remaining, reminder interval, reminder
history). They are attached to the softliQ config entry of the same account.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.components.sensor import (
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import EntityCategory, UnitOfTime
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONFIGURATION_URL, DOMAIN, MANUFACTURER
from .coordinator import GruenbeckCloudCoordinator

PURELIQ_SERIES = "pureliQ"


def _open_reminders(info: dict[str, Any]) -> list[dict[str, Any]]:
    return [e for e in info.get("errors") or [] if not e.get("isResolved", True)]


def _last_reminder(info: dict[str, Any]) -> str | None:
    dates = [e.get("date") for e in info.get("errors") or [] if e.get("date")]
    return max(dates) if dates else None


@dataclass(frozen=True, kw_only=True)
class PureliqSensorDescription(SensorEntityDescription):
    """pureliQ sensor description."""

    value_fn: Callable[[dict[str, Any]], Any]


@dataclass(frozen=True, kw_only=True)
class PureliqBinarySensorDescription(BinarySensorEntityDescription):
    """pureliQ binary sensor description."""

    value_fn: Callable[[dict[str, Any]], bool | None]


PURELIQ_SENSORS: tuple[PureliqSensorDescription, ...] = (
    PureliqSensorDescription(
        key="backwash_remaining",
        translation_key="pureliq_backwash_remaining",
        native_unit_of_measurement=UnitOfTime.DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:calendar-clock",
        value_fn=lambda info: info.get("remaining"),
    ),
    PureliqSensorDescription(
        key="backwash_interval",
        translation_key="pureliq_backwash_interval",
        native_unit_of_measurement=UnitOfTime.DAYS,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:calendar-sync",
        value_fn=lambda info: (info.get("parameters") or {}).get("reminderInterval"),
    ),
)

PURELIQ_BINARY_SENSORS: tuple[PureliqBinarySensorDescription, ...] = (
    PureliqBinarySensorDescription(
        key="backwash_due",
        translation_key="pureliq_backwash_due",
        device_class=BinarySensorDeviceClass.PROBLEM,
        value_fn=lambda info: bool(_open_reminders(info))
        or (info.get("remaining") is not None and info["remaining"] <= 0),
    ),
)


class PureliqEntity(CoordinatorEntity[GruenbeckCloudCoordinator]):
    """Base entity for a pureliQ filter."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: GruenbeckCloudCoordinator, filter_id: str) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._filter_id = filter_id

    @property
    def _info(self) -> dict[str, Any]:
        return self.coordinator.filters.get(self._filter_id, {})

    @property
    def available(self) -> bool:
        """Available while the cloud returned data for the filter."""
        return super().available and bool(self._info)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for the filter."""
        info = self._info
        return DeviceInfo(
            identifiers={(DOMAIN, self._filter_id)},
            name=info.get("name") or self._filter_id,
            manufacturer=MANUFACTURER,
            model=PURELIQ_SERIES,
            serial_number=info.get("serialNumber"),
            configuration_url=CONFIGURATION_URL,
        )


class PureliqSensor(PureliqEntity, SensorEntity):
    """pureliQ sensor."""

    entity_description: PureliqSensorDescription

    def __init__(
        self,
        coordinator: GruenbeckCloudCoordinator,
        filter_id: str,
        description: PureliqSensorDescription,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator, filter_id)
        self.entity_description = description
        self._attr_unique_id = f"{filter_id}_{description.key}"

    @property
    def native_value(self) -> Any:
        """Return the value."""
        return self.entity_description.value_fn(self._info)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Last reminder on the remaining-days sensor."""
        if self.entity_description.key != "backwash_remaining":
            return None
        return {"last_reminder": _last_reminder(self._info)}


class PureliqBinarySensor(PureliqEntity, BinarySensorEntity):
    """pureliQ binary sensor."""

    entity_description: PureliqBinarySensorDescription

    def __init__(
        self,
        coordinator: GruenbeckCloudCoordinator,
        filter_id: str,
        description: PureliqBinarySensorDescription,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator, filter_id)
        self.entity_description = description
        self._attr_unique_id = f"{filter_id}_{description.key}"

    @property
    def is_on(self) -> bool | None:
        """Return the state."""
        return self.entity_description.value_fn(self._info)


def pureliq_sensors(coordinator: GruenbeckCloudCoordinator) -> list[PureliqSensor]:
    """Sensors for every pureliQ filter of the account."""
    return [
        PureliqSensor(coordinator, filter_id, description)
        for filter_id in coordinator.filters
        for description in PURELIQ_SENSORS
    ]


def pureliq_binary_sensors(
    coordinator: GruenbeckCloudCoordinator,
) -> list[PureliqBinarySensor]:
    """Binary sensors for every pureliQ filter of the account."""
    return [
        PureliqBinarySensor(coordinator, filter_id, description)
        for filter_id in coordinator.filters
        for description in PURELIQ_BINARY_SENSORS
    ]
