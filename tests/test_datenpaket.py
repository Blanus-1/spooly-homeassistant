"""Feuchte, Drucker-Live, Kosten, Aufträge und Projekte."""

import json

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from homeassistant.helpers.aiohttp_client import async_get_clientsession

from custom_components.spooly import async_remove_config_entry_device
from custom_components.spooly.api import SpoolyClient
from custom_components.spooly.const import DEFAULT_URL, DOMAIN, LIVE_INTERVAL, UPDATE_INTERVAL
from custom_components.spooly.entity import maint_printer_device_id

from .common import KEY, FakeSpooly, make_live, make_order, make_printer, make_project, make_slot, make_spool, make_unit
from .test_integration import entity_id, refresh, setup_entry
from .test_maintenance import refresh_hourly

NAME = "Bambu X1C"


def state(hass: HomeAssistant, entry, suffix: str, domain: str = "sensor"):
    eid = entity_id(hass, domain, entry, suffix)
    return hass.states.get(eid) if eid else None


def device(hass: HomeAssistant, entry, ident: str):
    return dr.async_get(hass).async_get_device_by_identifier((DOMAIN, ident), entry.entry_id)


def order_dev(hass: HomeAssistant, entry, n: int = 1):
    return device(hass, entry, f"{entry.entry_id}_order_order-{n}")


def project_dev(hass: HomeAssistant, entry, n: int = 1):
    return device(hass, entry, f"{entry.entry_id}_project_proj-{n}")


# ── Feuchte je Spule ──
async def test_spool_moisture(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    spool = make_spool(1, moisture_level="warning", moisture_percent=62, last_dried_at="2026-11-20T08:00:00Z")
    entry, _ = await setup_entry(hass, aioclient_mock, spools=[spool])

    moisture = state(hass, entry, "spool-1_moisture")
    assert moisture.state == "warning"
    assert moisture.attributes["device_class"] == "enum"
    assert moisture.attributes["options"] == ["dry", "good", "warning", "critical", "drying"]
    assert moisture.attributes["estimated_percent"] == 62
    assert moisture.attributes["last_dried"] == "2026-11-20T08:00:00Z"
    # am Gerät der Spule
    registry = er.async_get(hass)
    spool_device = device(hass, entry, f"{entry.entry_id}_spool_spool-1")
    assert registry.async_get(moisture.entity_id).device_id == spool_device.id


async def test_unknown_moisture_has_no_state(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    spools = [make_spool(1, moisture_level="unknown", moisture_percent=None), make_spool(2)]
    entry, _ = await setup_entry(hass, aioclient_mock, spools=spools)
    for n in (1, 2):
        moisture = state(hass, entry, f"spool-{n}_moisture")
        assert moisture.state == STATE_UNKNOWN
        assert "estimated_percent" not in moisture.attributes
        assert "last_dried" not in moisture.attributes


# ── Drucker ──
def live_printer(**extra):
    return make_live(
        state="online",
        printing=True,
        progress_percent=42,
        remaining_minutes=95,
        layer=120,
        total_layers=300,
        active_spool={"id": "spool-1", "number": 1, "title": "PLA Basic Schwarz 1", "material": "PLA", "color_hex": "#111111"},
        live_at="2026-12-05T10:00:00Z",
        units=[
            make_unit("AMS 1", humidity_percent=None, humidity_level=4, temperature_c=24.5),
            make_unit("CFS 1", humidity_percent=41, humidity_level=None, temperature_c=None),
        ],
        **extra,
    )


async def test_printer_sensors(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup_entry(hass, aioclient_mock, printers=[live_printer()])

    status = state(hass, entry, "prn-1_state")
    assert status.state == "online"
    assert status.attributes["options"] == ["online", "offline"]
    assert status.attributes["printing"] is True
    assert status.attributes["live_at"] == "2026-12-05T10:00:00Z"

    progress = state(hass, entry, "prn-1_progress")
    assert progress.state == "42"
    assert progress.attributes["unit_of_measurement"] == "%"

    remaining = state(hass, entry, "prn-1_remaining")
    assert remaining.state == "95"
    assert remaining.attributes["device_class"] == "duration"
    assert remaining.attributes["unit_of_measurement"] == "min"

    layer = state(hass, entry, "prn-1_layer")
    assert (layer.state, layer.attributes["total"]) == ("120", 300)

    spool = state(hass, entry, "prn-1_active_spool")
    assert spool.state == "#1 PLA Basic Schwarz 1"
    assert (spool.attributes["spool_id"], spool.attributes["number"]) == ("spool-1", 1)


async def test_printer_state_unknown_and_idle(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup_entry(hass, aioclient_mock, printers=[make_live(state="unknown", printing=None)])
    assert state(hass, entry, "prn-1_state").state == STATE_UNKNOWN
    assert "printing" not in state(hass, entry, "prn-1_state").attributes
    for suffix in ("progress", "remaining", "layer", "active_spool"):
        assert state(hass, entry, f"prn-1_{suffix}").state == STATE_UNKNOWN
    assert "total" not in state(hass, entry, "prn-1_layer").attributes


async def test_unit_climate(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup_entry(hass, aioclient_mock, printers=[live_printer()])

    # Bambu meldet nur die Stufe: eigener Sensor, kein Prozentwert
    level = state(hass, entry, "prn-1_AMS 1_level")
    assert level.state == "4"
    assert level.attributes["measured_at"] == "2026-12-05T10:00:00Z"
    assert state(hass, entry, "prn-1_AMS 1_humidity") is None
    temperature = state(hass, entry, "prn-1_AMS 1_temperature")
    assert temperature.state == "24.5"
    assert temperature.attributes["device_class"] == "temperature"
    assert temperature.attributes["unit_of_measurement"] == "°C"
    assert "AMS 1" in temperature.name

    # Creality liefert Prozent, keine Stufe und keine Temperatur
    humidity = state(hass, entry, "prn-1_CFS 1_humidity")
    assert humidity.state == "41"
    assert humidity.attributes["device_class"] == "humidity"
    assert humidity.attributes["unit_of_measurement"] == "%"
    assert state(hass, entry, "prn-1_CFS 1_level") is None
    assert state(hass, entry, "prn-1_CFS 1_temperature") is None


async def test_unit_vanishes(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, printers=[live_printer()])
    fake.printers = [make_live(printing=False)]
    await refresh(hass)
    assert state(hass, entry, "prn-1_AMS 1_level").state == STATE_UNAVAILABLE
    assert state(hass, entry, "prn-1_state").state == "online"


async def test_printer_shares_device_with_maintenance_and_slots(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    entry, _ = await setup_entry(
        hass,
        aioclient_mock,
        printers=[live_printer()],
        maint_printers=[make_printer()],
        slots=[make_slot(NAME, "1-1")],
    )
    geraete = [d for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id) if d.name == NAME]
    assert len(geraete) == 1
    assert geraete[0].identifiers == {(DOMAIN, maint_printer_device_id(entry, "prn-1", NAME))}
    registry = er.async_get(hass)
    assert registry.async_get(state(hass, entry, "prn-1_state").entity_id).device_id == geraete[0].id
    assert registry.async_get(state(hass, entry, "prn-1_AMS 1_level").entity_id).device_id == geraete[0].id


async def test_printers_with_same_name(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog) -> None:
    printers = [make_live("prn-1"), make_live("prn-2")]
    entry, _ = await setup_entry(hass, aioclient_mock, printers=printers)
    assert state(hass, entry, "prn-1_state") is not None
    assert state(hass, entry, "prn-2_state") is None
    await refresh(hass)
    assert caplog.text.count("appears more than once") == 1


async def test_printer_without_name_gets_fallback_device(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup_entry(hass, aioclient_mock, printers=[make_live(name=None)])
    assert device(hass, entry, maint_printer_device_id(entry, "prn-1", None)) is not None
    assert state(hass, entry, "prn-1_state").state == "online"


# ── Takt ──
async def test_interval_follows_printing(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, printers=[make_live(printing=False)])
    coordinator = entry.runtime_data
    assert coordinator.update_interval == UPDATE_INTERVAL

    fake.printers = [make_live(printing=True)]
    await refresh(hass)
    assert coordinator.update_interval == LIVE_INTERVAL

    # ab jetzt jede Minute, und es geht auch wieder zurück
    fake.printers = [make_live(printing=False)]
    await refresh(hass, 61)
    assert coordinator.update_interval == UPDATE_INTERVAL
    assert state(hass, entry, "prn-1_state").attributes["printing"] is False


async def test_printing_at_start_polls_every_minute(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, printers=[make_live(printing=True)])
    assert entry.runtime_data.update_interval == LIVE_INTERVAL
    reads = fake.paths.count("/printers")
    await refresh(hass, 61)
    assert fake.paths.count("/printers") == reads + 1


async def test_spools_and_slots_stay_at_five_minutes(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, printers=[make_live(printing=True)])
    spools, slots, printers = (fake.paths.count(p) for p in ("/spools", "/slots", "/printers"))
    # jede Minute nur noch /printers
    for _ in range(4):
        await refresh(hass, 61)
    assert fake.paths.count("/printers") == printers + 4
    assert (fake.paths.count("/spools"), fake.paths.count("/slots")) == (spools, slots)

    # der fünfte Lauf bringt 5 Minuten voll
    await refresh(hass, 61)
    assert fake.paths.count("/printers") == printers + 5
    assert (fake.paths.count("/spools"), fake.paths.count("/slots")) == (spools + 1, slots + 1)


async def test_unchanged_data_does_not_notify(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup_entry(hass, aioclient_mock, printers=[make_live(printing=True)])
    calls = []
    entry.runtime_data.async_add_listener(lambda: calls.append(1))
    await refresh(hass, 61)
    assert calls == []


# ── Kosten ──
async def test_cost_sensors(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    stats = {"grams": 100, "prints": 3, "hours": 5, "filament_cost": 31.2, "currency": "EUR", "stock": {}}
    prints = [{"id": "p-1", "name": "Benchy", "status": "ok", "finished_at": "2026-12-04T18:00:00Z", "cost": 0.85}]
    entry, fake = await setup_entry(hass, aioclient_mock, statistics=stats, prints=prints)

    month = state(hass, entry, "filament_cost_month")
    assert month.state == "31.2"
    assert month.attributes["device_class"] == "monetary"
    assert month.attributes["unit_of_measurement"] == "EUR"

    last = state(hass, entry, "last_print_cost")
    assert last.state == "0.85"
    assert last.attributes["unit_of_measurement"] == "EUR"
    assert last.attributes["print_name"] == "Benchy"
    assert last.attributes["finished_at"] == "2026-12-04T18:00:00Z"
    hub = device(hass, entry, entry.entry_id)
    assert er.async_get(hass).async_get(last.entity_id).device_id == hub.id


async def test_last_print_cost_without_prints(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup_entry(hass, aioclient_mock)
    assert state(hass, entry, "last_print_cost").state == STATE_UNKNOWN


async def test_last_print_only_hourly(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, prints=[{"id": "p-1", "cost": 1.0}])
    reads = fake.paths.count("/prints")
    fake.prints = [{"id": "p-2", "cost": 2.5}]
    await refresh(hass)
    assert fake.paths.count("/prints") == reads
    assert state(hass, entry, "last_print_cost").state == "1.0"

    await refresh_hourly(hass, freezer)
    assert fake.paths.count("/prints") == reads + 1
    assert state(hass, entry, "last_print_cost").state == "2.5"


# ── Aufträge ──
async def test_order_counters(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    orders = [
        make_order(1, deadline="2099-03-01T12:00:00+00:00"),
        make_order(2, deadline="2099-02-01T12:00:00+00:00"),
        make_order(3, deadline="2020-01-01T00:00:00+00:00"),
        make_order(4, deadline=None),
    ]
    entry, fake = await setup_entry(hass, aioclient_mock, orders=orders)

    assert state(hass, entry, "orders_open").state == "4"
    assert state(hass, entry, "orders_overdue").state == "1"
    nxt = state(hass, entry, "orders_next_deadline")
    assert nxt.state == "2099-02-01T12:00:00+00:00"
    assert nxt.attributes["device_class"] == "timestamp"
    assert nxt.attributes["order"] == "Auftrag 2"
    assert fake.order_queries == ["active"]


async def test_no_orders(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup_entry(hass, aioclient_mock)
    assert state(hass, entry, "orders_open").state == "0"
    assert state(hass, entry, "orders_overdue").state == "0"
    assert state(hass, entry, "orders_next_deadline").state == STATE_UNKNOWN


async def test_order_device_and_sensors(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup_entry(hass, aioclient_mock, orders=[make_order(1)])

    dev = order_dev(hass, entry)
    assert dev.name == "Auftrag 1"
    assert dev.via_device_id == device(hass, entry, entry.entry_id).id

    deadline = state(hass, entry, "order_order-1_deadline")
    assert deadline.state == "2099-01-01T12:00:00+00:00"
    assert deadline.attributes["device_class"] == "timestamp"

    progress = state(hass, entry, "order_order-1_progress")
    assert progress.state == "40"
    assert progress.attributes["customer"] == "Kundin Meier"
    assert progress.attributes["budget"] == 80.0
    assert progress.attributes["status"] == "active"

    for suffix, expected in (("self_cost", "12.5"), ("price", "60.0"), ("profit", "47.5")):
        money = state(hass, entry, f"order_order-1_{suffix}")
        assert money.state == expected
        assert money.attributes["device_class"] == "monetary"
        assert money.attributes["unit_of_measurement"] == "EUR"
    registry = er.async_get(hass)
    assert registry.async_get(deadline.entity_id).device_id == dev.id


async def test_order_without_deadline_or_progress(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    order = make_order(1, deadline=None, progress_percent=None, customer=None, budget=None, profit=None)
    entry, _ = await setup_entry(hass, aioclient_mock, orders=[order])
    assert state(hass, entry, "order_order-1_deadline").state == STATE_UNKNOWN
    progress = state(hass, entry, "order_order-1_progress")
    assert progress.state == STATE_UNKNOWN
    assert "customer" not in progress.attributes and "budget" not in progress.attributes
    assert state(hass, entry, "order_order-1_profit").state == STATE_UNKNOWN


async def test_all_order_pages_are_fetched(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    fake = FakeSpooly(aioclient_mock)
    fake.orders = [make_order(n) for n in range(1, 1204)]
    fake.projects = [make_project(n) for n in range(1, 502)]
    client = SpoolyClient(async_get_clientsession(hass), KEY, DEFAULT_URL)
    assert len(await client.get_orders()) == 1203
    assert fake.paths.count("/orders") == 7  # höchstens 200 je Seite
    assert len(await client.get_projects()) == 501
    assert fake.paths.count("/projects") == 3
    assert (fake.order_queries, fake.project_queries) == (["active"] * 7, ["active"] * 3)


async def test_closed_order_loses_device_and_comes_back(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer
) -> None:
    entry, fake = await setup_entry(
        hass, aioclient_mock, orders=[make_order(1), make_order(2)], projects=[make_project(1)], printers=[make_live()]
    )
    assert order_dev(hass, entry, 1) is not None and order_dev(hass, entry, 2) is not None

    kept = fake.orders
    fake.orders = kept[1:]
    await refresh_hourly(hass, freezer)
    assert order_dev(hass, entry, 1) is None
    assert state(hass, entry, "order_order-1_deadline") is None
    assert order_dev(hass, entry, 2) is not None
    assert state(hass, entry, "order_order-2_deadline").state == "2099-01-01T12:00:00+00:00"
    assert state(hass, entry, "orders_open").state == "1"

    # Spulen, Drucker, Projekte und das Spooly-Gerät bleiben
    assert device(hass, entry, f"{entry.entry_id}_spool_spool-1") is not None
    assert device(hass, entry, maint_printer_device_id(entry, "prn-1", NAME)) is not None
    assert project_dev(hass, entry) is not None
    assert device(hass, entry, entry.entry_id) is not None

    # wieder geöffnet: das Gerät kommt zurück
    fake.orders = kept
    await refresh_hourly(hass, freezer)
    assert order_dev(hass, entry, 1) is not None
    assert state(hass, entry, "order_order-1_deadline").state == "2099-01-01T12:00:00+00:00"
    assert state(hass, entry, "orders_open").state == "2"


async def test_last_order_closed(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, orders=[make_order(1)])
    fake.orders = []
    await refresh_hourly(hass, freezer)
    assert order_dev(hass, entry) is None
    assert state(hass, entry, "orders_open").state == "0"


async def test_new_order_appears_without_restart(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, orders=[make_order(1)])
    fake.orders = [*fake.orders, make_order(2)]
    # im 5-Minuten-Takt ändert sich nichts, nach einer Stunde kommt der Auftrag
    await refresh(hass)
    assert order_dev(hass, entry, 2) is None
    await refresh_hourly(hass, freezer)
    assert order_dev(hass, entry, 2) is not None


async def test_order_devices_are_protected_while_open(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup_entry(hass, aioclient_mock, orders=[make_order(1)], projects=[make_project(1)])
    assert await async_remove_config_entry_device(hass, entry, order_dev(hass, entry)) is False
    assert await async_remove_config_entry_device(hass, entry, project_dev(hass, entry)) is False


async def test_overdue_counts_without_new_fetch(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer) -> None:
    freezer.move_to("2026-12-05 10:00:00+00:00")
    entry, fake = await setup_entry(hass, aioclient_mock, orders=[make_order(1, deadline="2026-12-05T10:30:00+00:00")])
    assert state(hass, entry, "orders_overdue").state == "0"
    assert state(hass, entry, "orders_next_deadline").state == "2026-12-05T10:30:00+00:00"

    # die Frist ist vorbei, ohne dass /orders neu gelesen wurde (der volle Abruf kommt erst nach einer Stunde)
    reads = fake.paths.count("/orders")
    freezer.move_to("2026-12-05 10:35:00+00:00")
    await refresh(hass)
    assert fake.paths.count("/orders") == reads
    assert state(hass, entry, "orders_overdue").state == "1"
    assert state(hass, entry, "orders_next_deadline").state == STATE_UNKNOWN


# ── Projekte ──
async def test_project_device_and_sensors(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup_entry(hass, aioclient_mock, projects=[make_project(1, filament_missing=True)])

    dev = project_dev(hass, entry)
    assert dev.name == "Projekt 1"
    assert dev.via_device_id == device(hass, entry, entry.entry_id).id

    status = state(hass, entry, "project_proj-1_status")
    assert status.state == "printing"
    assert status.attributes["options"] == ["planning", "printing", "paused"]
    assert state(hass, entry, "project_proj-1_progress").state == "40"
    prints = state(hass, entry, "project_proj-1_prints")
    assert (prints.state, prints.attributes["total"]) == ("2", 5)
    remaining = state(hass, entry, "project_proj-1_remaining")
    assert (remaining.state, remaining.attributes["unit_of_measurement"]) == ("300", "min")
    deadline = state(hass, entry, "project_proj-1_deadline")
    assert deadline.state == "2099-12-31"
    assert deadline.attributes["device_class"] == "date"

    missing = state(hass, entry, "project_proj-1_filament_missing", "binary_sensor")
    assert missing.state == STATE_ON
    assert missing.attributes["device_class"] == "problem"
    registry = er.async_get(hass)
    assert registry.async_get(missing.entity_id).device_id == dev.id
    assert registry.async_get(status.entity_id).device_id == dev.id


async def test_project_filament_ok_and_unknown_values(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    project = make_project(1, status="mystery", deadline=None, remaining_minutes=None)
    entry, _ = await setup_entry(hass, aioclient_mock, projects=[project])
    assert state(hass, entry, "project_proj-1_filament_missing", "binary_sensor").state == STATE_OFF
    assert state(hass, entry, "project_proj-1_status").state == STATE_UNKNOWN
    assert state(hass, entry, "project_proj-1_deadline").state == STATE_UNKNOWN
    assert state(hass, entry, "project_proj-1_remaining").state == STATE_UNKNOWN


async def test_finished_project_loses_device_and_comes_back(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer
) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, projects=[make_project(1), make_project(2)])
    assert fake.project_queries == ["active"]

    kept = fake.projects
    fake.projects = kept[1:]
    await refresh_hourly(hass, freezer)
    assert project_dev(hass, entry, 1) is None
    assert state(hass, entry, "project_proj-1_status") is None
    assert state(hass, entry, "project_proj-1_filament_missing", "binary_sensor") is None
    assert project_dev(hass, entry, 2) is not None

    fake.projects = kept
    await refresh_hourly(hass, freezer)
    assert project_dev(hass, entry, 1) is not None
    assert state(hass, entry, "project_proj-1_filament_missing", "binary_sensor").state == STATE_OFF


# ── Konten ──
async def test_trial_account_fetches_no_orders(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer) -> None:
    entry, fake = await setup_entry(
        hass,
        aioclient_mock,
        account="trial",
        orders=[make_order(1)],
        projects=[make_project(1)],
        prints=[{"id": "p-1", "cost": 1.5}],
        printers=[make_live()],
    )
    await refresh_hourly(hass, freezer)

    assert "/orders" not in fake.paths and "/projects" not in fake.paths
    for suffix in ("orders_open", "orders_overdue", "orders_next_deadline"):
        assert state(hass, entry, suffix) is None
    assert order_dev(hass, entry) is None and project_dev(hass, entry) is None
    # alles andere gibt es in der Testphase
    assert state(hass, entry, "last_print_cost").state == "1.5"
    assert state(hass, entry, "prn-1_state").state == "online"
    assert state(hass, entry, "spool-1_moisture") is not None


async def test_free_account_reads_only_me(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, free=True, printers=[make_live()], orders=[make_order(1)])
    assert {p for p in fake.paths if not p.startswith("/lan/")} == {"/me"}
    assert state(hass, entry, "prn-1_state") is None
    assert state(hass, entry, "filament_cost_month").state == STATE_UNAVAILABLE
    assert state(hass, entry, "last_print_cost").state == STATE_UNAVAILABLE
    await refresh(hass)
    assert {p for p in fake.paths if not p.startswith("/lan/")} == {"/me"}


async def test_pro_required_keeps_order_devices(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, orders=[make_order(1)], projects=[make_project(1)])
    fake.pro_required = True
    await refresh_hourly(hass, freezer)

    assert fake.paths.count("/orders") >= 2
    assert order_dev(hass, entry) is not None and project_dev(hass, entry) is not None
    assert state(hass, entry, "order_order-1_deadline").state == "2099-01-01T12:00:00+00:00"
    assert state(hass, entry, "orders_open").state == "1"
    assert state(hass, entry, "spool-1_remaining_weight").state == "800.0"


async def test_old_server_without_orders(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, orders=[make_order(1)])
    fake.old_server = True
    fake.spools[0]["remaining_grams"] = 500.0
    await refresh_hourly(hass, freezer)

    # der volle Abruf geht trotz 404 durch, nur die Aufträge bleiben auf dem alten Stand
    assert state(hass, entry, "spool-1_remaining_weight").state == "500.0"
    assert order_dev(hass, entry) is not None


async def test_failed_fetch_keeps_devices(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, freezer) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, orders=[make_order(1)], projects=[make_project(1)])
    fake.orders, fake.projects = [], []
    fake.fail(500, "boom")
    await refresh_hourly(hass, freezer)

    assert order_dev(hass, entry) is not None and project_dev(hass, entry) is not None
    assert state(hass, entry, "order_order-1_deadline").state == STATE_UNAVAILABLE
    assert device(hass, entry, f"{entry.entry_id}_spool_spool-1") is not None

    # nach der Wiederherstellung sind die beiden wirklich zu: jetzt gehen die Geräte
    fake.recover()
    await refresh_hourly(hass, freezer)
    assert order_dev(hass, entry) is None and project_dev(hass, entry) is None


async def test_restart_drops_orders_closed_meanwhile(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, fake = await setup_entry(hass, aioclient_mock, orders=[make_order(1), make_order(2)])
    fake.orders = [make_order(2)]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert order_dev(hass, entry, 1) is None
    assert order_dev(hass, entry, 2) is not None


# ── Diagnose ──
async def test_diagnostics_hide_customer_and_names(hass: HomeAssistant, hass_client, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup_entry(
        hass, aioclient_mock, orders=[make_order(1)], projects=[make_project(1)], printers=[make_live()]
    )
    result = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    text = json.dumps(result, ensure_ascii=False)
    for secret in ("Kundin Meier", "Auftrag 1", "Projekt 1"):
        assert secret not in text
    assert result["orders"][0]["customer"] == "**REDACTED**"
    assert result["orders"][0]["name"] == "**REDACTED**"
    assert result["projects"][0]["name"] == "**REDACTED**"
    assert result["printers"][0]["name"] == "**REDACTED**"
    # Zahlen bleiben für die Fehlersuche sichtbar
    assert result["orders"][0]["price"] == 60.0
