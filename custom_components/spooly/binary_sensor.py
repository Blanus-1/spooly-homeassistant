"""Binärsensoren: „Niedrig“ je Spule (nur über fill_level von Spooly) und „Filament fehlt“ je Projekt."""

from __future__ import annotations

from typing import Any

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SpoolyConfigEntry, SpoolyCoordinator
from .entity import SpoolEntity, SpoolyEntity, project_device, track_new_entities, track_open_entities

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SpoolyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    track_new_entities(entry, async_add_entities, lambda d: d.spools, SpoolLowSensor)
    track_open_entities(entry, async_add_entities, lambda d: d.projects, ProjectFilamentMissingSensor, "project")


class SpoolLowSensor(SpoolEntity, BinarySensorEntity):
    _attr_translation_key = "low"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: SpoolyCoordinator, spool_id: str) -> None:
        super().__init__(coordinator, spool_id)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{spool_id}_low"

    @property
    def is_on(self) -> bool | None:
        spool = self.spool
        return spool.get("fill_level") in ("low", "crit") if spool else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        spool = self.spool
        if spool and spool.get("fill_level"):
            return {"level": spool["fill_level"]}
        return {}


class ProjectFilamentMissingSensor(SpoolyEntity, BinarySensorEntity):
    """An, wenn das Filament für den Rest des Projekts nicht reicht."""

    _attr_translation_key = "filament_missing"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: SpoolyCoordinator, project_id: str) -> None:
        super().__init__(coordinator)
        self._project_id = project_id
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_project_{project_id}_filament_missing"
        self._attr_device_info = project_device(coordinator, project_id)

    @property
    def _project(self) -> dict[str, Any] | None:
        return (self.coordinator.data.projects or {}).get(self._project_id)

    @property
    def available(self) -> bool:
        return super().available and self._project is not None

    @property
    def is_on(self) -> bool | None:
        project = self._project
        return project.get("filament_missing") if project else None
