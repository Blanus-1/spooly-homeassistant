"""Ereignis-Entitäten: Druck, Spule, Frist und Filament am jeweiligen Gerät, dazu eine am Spooly-Gerät mit allen.

Die Ereignisse holt der Coordinator (siehe `_fetch_events`). Neue Geräte entstehen hier nicht:
gibt es das Gerät nicht oder ist es nicht verfügbar, feuern nur die Entität am Spooly-Gerät und der Bus.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SpoolyConfigEntry, SpoolyCoordinator
from .entity import SpoolEntity, SpoolyEntity, hub_device, track_new_entities, track_open_entities
from .sensor_auftraege import OrderEntity, ProjectEntity
from .sensor_drucker import PrinterEntity

PARALLEL_UPDATES = 0

PRINT_EVENTS = ["print_finished", "print_failed", "maintenance_due"]
SPOOL_EVENTS = ["spool_low", "spool_empty", "spool_moisture_critical"]
ORDER_EVENTS = ["order_due_tomorrow"]
PROJECT_EVENTS = ["project_filament_missing"]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SpoolyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities([HubEvent(entry.runtime_data)])
    track_new_entities(entry, async_add_entities, lambda d: d.spools, SpoolEvent)
    track_new_entities(entry, async_add_entities, lambda d: d.printers, PrinterEvent)
    track_open_entities(entry, async_add_entities, lambda d: d.orders, OrderEvent, "order")
    track_open_entities(entry, async_add_entities, lambda d: d.projects, ProjectEvent, "project")


def _attributes(event: dict[str, Any]) -> dict[str, Any]:
    """Alles flach in ein Wörterbuch: Id, Zeit, dann die Felder des Objekts und der Daten."""
    flat = {**(event.get("object") or {}), **(event.get("data") or {}), "id": event["id"], "created_at": event.get("created_at")}
    return {k: v for k, v in flat.items() if v is not None}


class EventFeuer(EventEntity):
    """Feuert die Ereignisse des Takts, die zu dieser Entität gehören, jede Id höchstens einmal."""

    coordinator: SpoolyCoordinator
    _last_id = 0

    def _gehoert(self, object_: dict[str, Any]) -> bool:
        return True

    @callback
    def _feuern(self) -> None:
        if not self.available:
            return
        for event in self.coordinator.data.events:
            # ein Typ, den diese Entität nicht kennt (neuerer Server), geht nur über den Bus
            if event["type"] not in self.event_types or event["id"] <= self._last_id:
                continue
            if not self._gehoert(event.get("object") or {}):
                continue
            self._last_id = event["id"]
            self._trigger_event(event["type"], _attributes(event))
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Ereignisse, die schon da waren, bevor die Entität (neu) entstand
        self._feuern()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._feuern()
        super()._handle_coordinator_update()


class HubEvent(EventFeuer, SpoolyEntity):
    _attr_translation_key = "event_hub"
    _attr_event_types = [*PRINT_EVENTS, *SPOOL_EVENTS, *ORDER_EVENTS, *PROJECT_EVENTS]

    def __init__(self, coordinator: SpoolyCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_event"
        self._attr_device_info = hub_device(coordinator.config_entry)


class SpoolEvent(EventFeuer, SpoolEntity):
    _attr_translation_key = "event_spool"
    _attr_event_types = SPOOL_EVENTS

    def __init__(self, coordinator: SpoolyCoordinator, spool_id: str) -> None:
        super().__init__(coordinator, spool_id)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{spool_id}_event"

    def _gehoert(self, object_: dict[str, Any]) -> bool:
        return object_.get("spool_id") == self._spool_id


class PrinterEvent(EventFeuer, PrinterEntity):
    _attr_translation_key = "event_print"
    _attr_event_types = PRINT_EVENTS

    def __init__(self, coordinator: SpoolyCoordinator, printer_id: str) -> None:
        super().__init__(coordinator, printer_id)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{printer_id}_event"

    def _gehoert(self, object_: dict[str, Any]) -> bool:
        return object_.get("printer_id") == self._printer_id


class OrderEvent(EventFeuer, OrderEntity):
    _name = "event"
    _attr_translation_key = "event_deadline"
    _attr_event_types = ORDER_EVENTS

    def _gehoert(self, object_: dict[str, Any]) -> bool:
        return object_.get("order_id") == self._order_id


class ProjectEvent(EventFeuer, ProjectEntity):
    _name = "event"
    _attr_translation_key = "event_filament"
    _attr_event_types = PROJECT_EVENTS

    def _gehoert(self, object_: dict[str, Any]) -> bool:
        return object_.get("project_id") == self._project_id
