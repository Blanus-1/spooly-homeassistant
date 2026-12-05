"""Gemeinsame Basis der Entitäten."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import SpoolyConfigEntry, SpoolyCoordinator, SpoolyData, printer_key
from .lan_manager import LanDrucker, drucker_subentries, kennung_von


def hub_fields(entry: SpoolyConfigEntry) -> dict[str, Any]:
    """Felder des Hub-Geräts; einzeln an die Registry, weil DeviceInfo in neueren HA-Versionen kein dict mehr ist."""
    return {
        "identifiers": {(DOMAIN, entry.entry_id)},
        "name": "Spooly",
        "manufacturer": "Spooly",
        "entry_type": DeviceEntryType.SERVICE,
    }


def hub_device(entry: SpoolyConfigEntry) -> DeviceInfo:
    return DeviceInfo(**hub_fields(entry))


def spool_device_name(spool: dict[str, Any]) -> str:
    title = spool.get("title") or f"Spool {spool['id'][:8]}"
    if spool.get("number") is not None:
        return f"#{spool['number']} {title}"
    return title


def spool_device_id(entry: SpoolyConfigEntry, spool_id: str) -> str:
    return f"{entry.entry_id}_spool_{spool_id}"


def printer_device_id(entry: SpoolyConfigEntry, printer: str) -> str:
    return f"{entry.entry_id}_printer_{printer_key(printer)}"


def maint_printer_device_id(entry: SpoolyConfigEntry, printer_id: str, name: str | None) -> str:
    """Mit Namen dasselbe Gerät wie seine Slots, ohne Namen über die Kennung aus der Wartung."""
    return printer_device_id(entry, name) if name else f"{entry.entry_id}_maintprinter_{printer_id}"


def lan_device_id(entry: SpoolyConfigEntry, kennung: str) -> str:
    return f"{entry.entry_id}_lan_{kennung}"


def lan_device(coordinator: SpoolyCoordinator, drucker: LanDrucker) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, lan_device_id(coordinator.config_entry, drucker.kennung))},
        name=drucker.name,
        manufacturer=drucker.hersteller_name,
        model=drucker.model,
        sw_version=drucker.firmware,
        via_device_id=coordinator.hub_device_id,
    )


def order_device_id(entry: SpoolyConfigEntry, order_id: str) -> str:
    return f"{entry.entry_id}_order_{order_id}"


def project_device_id(entry: SpoolyConfigEntry, project_id: str) -> str:
    return f"{entry.entry_id}_project_{project_id}"


def device_ids(entry: SpoolyConfigEntry, data: SpoolyData) -> set[str]:
    """Alle Geräte, die zu den aktuellen Daten gehören (für das Entfernen alter Geräte)."""
    ids = {entry.entry_id}
    ids.update(spool_device_id(entry, spool_id) for spool_id in data.spools)
    ids.update(printer_device_id(entry, item["printer"]) for item in data.slots.values())
    ids.update(maint_printer_device_id(entry, pid, p.get("printer")) for pid, p in data.maint_printers.items())
    ids.update(order_device_id(entry, order_id) for order_id in data.orders or ())
    ids.update(project_device_id(entry, project_id) for project_id in data.projects or ())
    ids.update(lan_device_id(entry, kennung_von(sub)) for sub in drucker_subentries(entry).values())
    return ids


class SpoolyEntity(CoordinatorEntity[SpoolyCoordinator]):
    _attr_has_entity_name = True


class SpoolEntity(SpoolyEntity):
    """Entität an einem Spulen-Gerät. Die Id der Spule bleibt, die Nummer kann sich ändern."""

    def __init__(self, coordinator: SpoolyCoordinator, spool_id: str) -> None:
        super().__init__(coordinator)
        self._spool_id = spool_id
        entry = coordinator.config_entry
        spool = coordinator.data.spools[spool_id]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, spool_device_id(entry, spool_id))},
            name=spool_device_name(spool),
            manufacturer=spool.get("manufacturer"),
            model=spool.get("material"),
            via_device_id=coordinator.hub_device_id,
        )

    @property
    def spool(self) -> dict[str, Any] | None:
        return self.coordinator.data.spools.get(self._spool_id)

    @property
    def available(self) -> bool:
        # archivierte oder gelöschte Spulen fehlen in der Antwort
        return super().available and self.spool is not None


def maint_printer_device(coordinator: SpoolyCoordinator, printer_id: str, name: str | None) -> DeviceInfo:
    """Das Gerät eines Druckers aus der Wartung. Ohne Namen gilt der übersetzte Fallback."""
    identifiers = {(DOMAIN, maint_printer_device_id(coordinator.config_entry, printer_id, name))}
    # alles im Konstruktor: neuere HA-Versionen erlauben kein info["name"] = … mehr
    if name:
        return DeviceInfo(identifiers=identifiers, via_device_id=coordinator.hub_device_id, name=name)
    return DeviceInfo(identifiers=identifiers, via_device_id=coordinator.hub_device_id, translation_key="printer")


@callback
def track_new_entities(
    entry: SpoolyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    get_ids: Callable[[SpoolyData], Iterable[str]],
    make: Callable[[SpoolyCoordinator, str], Entity],
) -> None:
    """Legt Entitäten für neue Spulen oder Slots an, ohne dass HA neu starten muss."""
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def add_new() -> None:
        new = [i for i in get_ids(coordinator.data) if i not in known]
        if new:
            known.update(new)
            async_add_entities([make(coordinator, i) for i in new])

    add_new()
    entry.async_on_unload(coordinator.async_add_listener(add_new))


def order_device(coordinator: SpoolyCoordinator, order_id: str) -> DeviceInfo:
    entry = coordinator.config_entry
    return DeviceInfo(
        identifiers={(DOMAIN, order_device_id(entry, order_id))},
        name=coordinator.data.orders[order_id]["name"],
        via_device_id=coordinator.hub_device_id,
    )


def project_device(coordinator: SpoolyCoordinator, project_id: str) -> DeviceInfo:
    entry = coordinator.config_entry
    return DeviceInfo(
        identifiers={(DOMAIN, project_device_id(entry, project_id))},
        name=coordinator.data.projects[project_id]["name"],
        via_device_id=coordinator.hub_device_id,
    )


@callback
def track_open_entities(
    entry: SpoolyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
    get_ids: Callable[[SpoolyData], Iterable[str] | None],
    make: Callable[[SpoolyCoordinator, str], Entity],
    kind: str,
) -> None:
    """Wie `track_new_entities` für Aufträge und Projekte, die wieder verschwinden.

    Was in Spooly nicht mehr offen ist, verliert sein Gerät samt Entitäten, ein wieder
    geöffneter Auftrag kommt neu zurück. `get_ids` gibt None, solange es nichts abzugleichen
    gibt (Testphase, nie abgerufen). Aufgeräumt wird nur nach einem erfolgreichen Abruf.
    """
    coordinator = entry.runtime_data
    known: set[str] = set()

    @callback
    def update() -> None:
        ids = get_ids(coordinator.data)
        if ids is None or not coordinator.last_update_success:
            return
        current = set(ids)
        known.intersection_update(current)
        new = sorted(current - known)
        if new:
            known.update(new)
            async_add_entities([make(coordinator, i) for i in new])
        _drop_devices(coordinator, kind, current)

    update()
    entry.async_on_unload(coordinator.async_add_listener(update))


@callback
def _drop_devices(coordinator: SpoolyCoordinator, kind: str, open_ids: set[str]) -> None:
    """Hängt Geräte (`{entry_id}_{kind}_{id}`) ab, die nicht mehr offen sind. Spulen, Drucker und Hub bleiben."""
    entry = coordinator.config_entry
    prefix = f"{entry.entry_id}_{kind}_"
    keep = {f"{prefix}{i}" for i in open_ids}
    registry = dr.async_get(coordinator.hass)
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        idents = {ident for domain, ident in device.identifiers if domain == DOMAIN}
        if any(i.startswith(prefix) for i in idents) and not idents & keep:
            registry.async_remove_device(device.id)
