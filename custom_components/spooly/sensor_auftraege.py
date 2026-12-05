"""Sensoren für Kosten, Aufträge und Projekte. Aufträge und Projekte gibt es nur mit echtem Pro."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfTime
from homeassistant.core import callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .coordinator import SpoolyConfigEntry, SpoolyCoordinator, parse_deadline
from .entity import SpoolyEntity, hub_device, order_device, project_device, track_new_entities, track_open_entities

PROJECT_STATES = ["planning", "printing", "paused"]


@callback
def setup_auftraege(entry: SpoolyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    async_add_entities([MonthCostSensor(coordinator), LastPrintCostSensor(coordinator)])
    # die Zähler gibt es erst, wenn Spooly Aufträge geliefert hat (nicht in der Testphase)
    for sensor in (OrdersOpenSensor, NextDeadlineSensor, OrdersOverdueSensor):
        track_new_entities(
            entry,
            async_add_entities,
            lambda d: ["orders"] if d.orders is not None else [],
            lambda c, _, sensor=sensor: sensor(c),
        )
    for order_sensor in (OrderDeadlineSensor, OrderProgressSensor, OrderSelfCostSensor, OrderPriceSensor, OrderProfitSensor):
        track_open_entities(entry, async_add_entities, lambda d: d.orders, order_sensor, "order")
    for project_sensor in (
        ProjectStatusSensor,
        ProjectProgressSensor,
        ProjectPrintsSensor,
        ProjectRemainingSensor,
        ProjectDeadlineSensor,
    ):
        track_open_entities(entry, async_add_entities, lambda d: d.projects, project_sensor, "project")


def _currency(coordinator: SpoolyCoordinator) -> str | None:
    data = coordinator.data
    return data.me.get("currency") or data.statistics.get("currency")


# ── Konto ──
class MoneySensor(SpoolyEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: SpoolyCoordinator, name: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{name}"
        self._attr_device_info = hub_device(entry)

    @property
    def available(self) -> bool:
        # ohne Pro gibt es weder Statistik noch Drucke
        return super().available and not self.coordinator.data.free

    @property
    def native_unit_of_measurement(self) -> str | None:
        return _currency(self.coordinator)


class MonthCostSensor(MoneySensor):
    """Filamentkosten im laufenden Monat, nur Spulen mit Preis (wie in der Statistik der App)."""

    _attr_translation_key = "filament_cost_month"

    def __init__(self, coordinator: SpoolyCoordinator) -> None:
        super().__init__(coordinator, "filament_cost_month")

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data.statistics.get("filament_cost")


class LastPrintCostSensor(MoneySensor):
    _attr_translation_key = "last_print_cost"

    def __init__(self, coordinator: SpoolyCoordinator) -> None:
        super().__init__(coordinator, "last_print_cost")

    @property
    def native_value(self) -> float | None:
        last = self.coordinator.data.last_print
        return last.get("cost") if last else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        last = self.coordinator.data.last_print or {}
        attrs = {"print_name": last.get("name"), "finished_at": last.get("finished_at")}
        return {k: v for k, v in attrs.items() if v is not None}


class OrdersSensor(SpoolyEntity, SensorEntity):
    """Zähler über alle offenen Aufträge, am Spooly-Gerät."""

    def __init__(self, coordinator: SpoolyCoordinator, name: str) -> None:
        super().__init__(coordinator)
        entry = coordinator.config_entry
        self._attr_unique_id = f"{entry.entry_id}_{name}"
        self._attr_device_info = hub_device(entry)

    @property
    def available(self) -> bool:
        data = self.coordinator.data
        return super().available and not data.free and data.orders is not None

    @property
    def _orders(self) -> dict[str, dict[str, Any]]:
        return self.coordinator.data.orders or {}


class OrdersOpenSensor(OrdersSensor):
    _attr_translation_key = "orders_open"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: SpoolyCoordinator) -> None:
        super().__init__(coordinator, "orders_open")

    @property
    def native_value(self) -> int:
        return len(self._orders)


class NextDeadlineSensor(OrdersSensor):
    """Die nächste Frist, die noch nicht vorbei ist. Der Name des Auftrags steht im Attribut."""

    _attr_translation_key = "orders_next_deadline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: SpoolyCoordinator) -> None:
        super().__init__(coordinator, "orders_next_deadline")

    def _next(self) -> tuple[datetime, dict[str, Any]] | None:
        now = dt_util.utcnow()
        upcoming = [(d, o) for o in self._orders.values() if (d := parse_deadline(o)) and d >= now]
        return min(upcoming, key=lambda item: item[0]) if upcoming else None

    @property
    def native_value(self) -> datetime | None:
        found = self._next()
        return found[0] if found else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        found = self._next()
        return {"order": found[1]["name"]} if found else {}


class OrdersOverdueSensor(OrdersSensor):
    _attr_translation_key = "orders_overdue"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: SpoolyCoordinator) -> None:
        super().__init__(coordinator, "orders_overdue")

    @property
    def native_value(self) -> int:
        return self.coordinator.data.overdue


# ── je offenem Auftrag ein Gerät ──
class OrderEntity(SpoolyEntity):
    _name = ""

    def __init__(self, coordinator: SpoolyCoordinator, order_id: str) -> None:
        super().__init__(coordinator)
        self._order_id = order_id
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_order_{order_id}_{self._name}"
        self._attr_device_info = order_device(coordinator, order_id)

    @property
    def order(self) -> dict[str, Any] | None:
        return (self.coordinator.data.orders or {}).get(self._order_id)

    @property
    def available(self) -> bool:
        # ein erledigter Auftrag fehlt in der Antwort, kurz darauf verschwindet sein Gerät
        return super().available and self.order is not None


class OrderDeadlineSensor(OrderEntity, SensorEntity):
    _name = "deadline"
    _attr_translation_key = "order_deadline"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self) -> datetime | None:
        order = self.order
        return parse_deadline(order) if order else None


class OrderProgressSensor(OrderEntity, SensorEntity):
    """Fortschritt aus dem verknüpften Projekt, dazu die Angaben zum Kunden."""

    _name = "progress"
    _attr_translation_key = "order_progress"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int | None:
        order = self.order
        return order.get("progress_percent") if order else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        order = self.order or {}
        attrs = {"customer": order.get("customer"), "budget": order.get("budget"), "status": order.get("status")}
        return {k: v for k, v in attrs.items() if v is not None}


class OrderMoneySensor(OrderEntity, SensorEntity):
    _field = ""
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_suggested_display_precision = 2

    @property
    def native_value(self) -> float | None:
        order = self.order
        return order.get(self._field) if order else None

    @property
    def native_unit_of_measurement(self) -> str | None:
        return _currency(self.coordinator)


class OrderSelfCostSensor(OrderMoneySensor):
    _name = _field = "self_cost"
    _attr_translation_key = "order_self_cost"


class OrderPriceSensor(OrderMoneySensor):
    _name = _field = "price"
    _attr_translation_key = "order_price"


class OrderProfitSensor(OrderMoneySensor):
    _name = _field = "profit"
    _attr_translation_key = "order_profit"


# ── je aktivem Projekt ein Gerät ──
class ProjectEntity(SpoolyEntity):
    _name = ""

    def __init__(self, coordinator: SpoolyCoordinator, project_id: str) -> None:
        super().__init__(coordinator)
        self._project_id = project_id
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_project_{project_id}_{self._name}"
        self._attr_device_info = project_device(coordinator, project_id)

    @property
    def project(self) -> dict[str, Any] | None:
        return (self.coordinator.data.projects or {}).get(self._project_id)

    @property
    def available(self) -> bool:
        return super().available and self.project is not None


class ProjectStatusSensor(ProjectEntity, SensorEntity):
    _name = "status"
    _attr_translation_key = "project_status"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = PROJECT_STATES

    @property
    def native_value(self) -> str | None:
        project = self.project
        return project["status"] if project and project.get("status") in PROJECT_STATES else None


class ProjectProgressSensor(ProjectEntity, SensorEntity):
    _name = "progress"
    _attr_translation_key = "project_progress"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int | None:
        project = self.project
        return project.get("progress_percent") if project else None


class ProjectPrintsSensor(ProjectEntity, SensorEntity):
    """Wie viele Drucke des Projekts fertig sind, die Gesamtzahl steht im Attribut."""

    _name = "prints"
    _attr_translation_key = "project_prints"
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int | None:
        project = self.project
        return project.get("prints_done") if project else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        project = self.project
        total = project.get("prints_total") if project else None
        return {"total": total} if total is not None else {}


class ProjectRemainingSensor(ProjectEntity, SensorEntity):
    _name = "remaining"
    _attr_translation_key = "project_remaining"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int | None:
        project = self.project
        return project.get("remaining_minutes") if project else None


class ProjectDeadlineSensor(ProjectEntity, SensorEntity):
    _name = "deadline"
    _attr_translation_key = "project_deadline"
    _attr_device_class = SensorDeviceClass.DATE

    @property
    def native_value(self) -> date | None:
        project = self.project
        value = project.get("deadline") if project else None
        if not isinstance(value, str):
            return None
        # die Frist ist ein Datum, ein ganzer Zeitstempel wird auf den Tag gekürzt
        return dt_util.parse_date(value) or (parsed.date() if (parsed := dt_util.parse_datetime(value)) else None)
