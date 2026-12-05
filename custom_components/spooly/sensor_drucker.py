"""Sensoren für Drucker (Zustand, Fortschritt, Klima je Einheit) und die Feuchte je Spule."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.const import PERCENTAGE, UnitOfTemperature, UnitOfTime
from homeassistant.core import callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .coordinator import SpoolyConfigEntry, SpoolyCoordinator, SpoolyData
from .entity import SpoolEntity, SpoolyEntity, maint_printer_device, spool_device_name, track_new_entities

PRINTER_STATES = ["online", "offline"]
MOISTURE_LEVELS = ["dry", "good", "warning", "critical", "drying"]
# trennt Drucker, Einheit und Art in der Kennung eines Klima-Sensors
SEP = "\n"


@callback
def setup_drucker(entry: SpoolyConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    track_new_entities(entry, async_add_entities, lambda d: d.spools, SpoolMoistureSensor)
    for sensor in (
        PrinterStateSensor,
        PrinterProgressSensor,
        PrinterRemainingSensor,
        PrinterLayerSensor,
        PrinterActiveSpoolSensor,
    ):
        track_new_entities(entry, async_add_entities, lambda d: d.printers, sensor)
    track_new_entities(entry, async_add_entities, _unit_keys, _unit_sensor)


class SpoolMoistureSensor(SpoolEntity, SensorEntity):
    """Wie feucht die Spule nach Spoolys Schätzung ist. `unknown` aus Spooly bleibt ohne Zustand."""

    _attr_translation_key = "moisture"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = MOISTURE_LEVELS

    def __init__(self, coordinator: SpoolyCoordinator, spool_id: str) -> None:
        super().__init__(coordinator, spool_id)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{spool_id}_moisture"

    @property
    def native_value(self) -> str | None:
        spool = self.spool
        level = spool.get("moisture_level") if spool else None
        return level if level in MOISTURE_LEVELS else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        spool = self.spool or {}
        attrs = {"estimated_percent": spool.get("moisture_percent"), "last_dried": spool.get("last_dried_at")}
        return {k: v for k, v in attrs.items() if v is not None}


class PrinterEntity(SpoolyEntity):
    """Entität am Drucker-Gerät, dasselbe wie für seine Slots und seine Wartung."""

    def __init__(self, coordinator: SpoolyCoordinator, printer_id: str) -> None:
        super().__init__(coordinator)
        self._printer_id = printer_id
        printer = coordinator.data.printers[printer_id]
        self._attr_device_info = maint_printer_device(coordinator, printer_id, printer.get("name"))

    @property
    def printer(self) -> dict[str, Any] | None:
        return self.coordinator.data.printers.get(self._printer_id)

    @property
    def available(self) -> bool:
        return super().available and self.printer is not None

    def _value(self, key: str) -> Any:
        printer = self.printer
        return printer.get(key) if printer else None


class PrinterStateSensor(PrinterEntity, SensorEntity):
    _attr_translation_key = "printer_state"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = PRINTER_STATES

    def __init__(self, coordinator: SpoolyCoordinator, printer_id: str) -> None:
        super().__init__(coordinator, printer_id)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{printer_id}_state"

    @property
    def native_value(self) -> str | None:
        state = self._value("state")
        return state if state in PRINTER_STATES else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = {"printing": self._value("printing"), "live_at": self._value("live_at")}
        return {k: v for k, v in attrs.items() if v is not None}


class PrinterProgressSensor(PrinterEntity, SensorEntity):
    _attr_translation_key = "printer_progress"
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: SpoolyCoordinator, printer_id: str) -> None:
        super().__init__(coordinator, printer_id)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{printer_id}_progress"

    @property
    def native_value(self) -> int | None:
        return self._value("progress_percent")


class PrinterRemainingSensor(PrinterEntity, SensorEntity):
    _attr_translation_key = "printer_remaining"
    _attr_device_class = SensorDeviceClass.DURATION
    _attr_native_unit_of_measurement = UnitOfTime.MINUTES
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: SpoolyCoordinator, printer_id: str) -> None:
        super().__init__(coordinator, printer_id)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{printer_id}_remaining"

    @property
    def native_value(self) -> int | None:
        return self._value("remaining_minutes")


class PrinterLayerSensor(PrinterEntity, SensorEntity):
    _attr_translation_key = "printer_layer"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: SpoolyCoordinator, printer_id: str) -> None:
        super().__init__(coordinator, printer_id)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{printer_id}_layer"

    @property
    def native_value(self) -> int | None:
        return self._value("layer")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        total = self._value("total_layers")
        return {"total": total} if total is not None else {}


class PrinterActiveSpoolSensor(PrinterEntity, SensorEntity):
    """Aus welcher Spule der Drucker gerade druckt, benannt wie das Gerät der Spule."""

    _attr_translation_key = "printer_active_spool"

    def __init__(self, coordinator: SpoolyCoordinator, printer_id: str) -> None:
        super().__init__(coordinator, printer_id)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{printer_id}_active_spool"

    @property
    def native_value(self) -> str | None:
        spool = self._value("active_spool")
        return spool_device_name(spool) if spool else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        spool = self._value("active_spool") or {}
        attrs = {"spool_id": spool.get("id"), "number": spool.get("number")}
        return {k: v for k, v in attrs.items() if v is not None}


# ── Klima je Einheit (AMS, CFS, ACE) ──
def _unit_keys(data: SpoolyData) -> list[str]:
    """Je Einheit und Messwert eine Kennung. Die Stufe 1 bis 5 gibt es nur, wo kein Prozentwert kommt."""
    keys = []
    for printer_id, printer in data.printers.items():
        for unit in printer.get("units") or ():
            name = unit["unit"]
            if unit.get("humidity_percent") is not None:
                keys.append(SEP.join((printer_id, name, "humidity")))
            elif unit.get("humidity_level") is not None:
                keys.append(SEP.join((printer_id, name, "level")))
            if unit.get("temperature_c") is not None:
                keys.append(SEP.join((printer_id, name, "temperature")))
    return keys


def _unit_sensor(coordinator: SpoolyCoordinator, key: str) -> SensorEntity:
    kind = key.rsplit(SEP, 1)[1]
    classes = {"humidity": UnitHumiditySensor, "level": UnitHumidityLevelSensor, "temperature": UnitTemperatureSensor}
    return classes[kind](coordinator, key)


class UnitEntity(PrinterEntity):
    """Messwert einer Einheit am Drucker. Verschwindet die Einheit, wird er nicht verfügbar."""

    _field = ""

    def __init__(self, coordinator: SpoolyCoordinator, key: str) -> None:
        printer_id, self._unit, kind = key.split(SEP)
        super().__init__(coordinator, printer_id)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_{printer_id}_{self._unit}_{kind}"
        self._attr_translation_placeholders = {"unit": self._unit}

    @property
    def _reading(self) -> dict[str, Any] | None:
        printer = self.printer
        if not printer:
            return None
        return next((u for u in printer.get("units") or () if u["unit"] == self._unit), None)

    @property
    def available(self) -> bool:
        return super().available and self._reading is not None

    @property
    def native_value(self) -> Any:
        reading = self._reading
        return reading.get(self._field) if reading else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        reading = self._reading
        return {"measured_at": reading["measured_at"]} if reading and reading.get("measured_at") else {}


class UnitHumiditySensor(UnitEntity, SensorEntity):
    _attr_translation_key = "unit_humidity"
    _attr_device_class = SensorDeviceClass.HUMIDITY
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _field = "humidity_percent"


class UnitHumidityLevelSensor(UnitEntity, SensorEntity):
    """Bambu meldet nur eine Stufe von 1 bis 5, 5 ist trocken."""

    _attr_translation_key = "unit_humidity_level"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _field = "humidity_level"


class UnitTemperatureSensor(UnitEntity, SensorEntity):
    _attr_translation_key = "unit_temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _field = "temperature_c"
