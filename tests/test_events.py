"""Ereignisse aus Spooly: Cursor, Bus, Event-Entitäten."""

from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import async_capture_events
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.coordinator import EVENT_BUS

from .common import make_event, make_live, make_order, make_project
from .test_integration import entity_id, refresh, setup_entry

SPULE = {"spool_id": "spool-1", "spool_name": "PLA Basic Schwarz 1"}
LOW = {"remaining_grams": 40}


def event_state(hass: HomeAssistant, entry, suffix: str):
    return hass.states.get(entity_id(hass, "event", entry, suffix))


def ids(events: list) -> list[int]:
    return [e.data["id"] for e in events]


async def test_first_start_fires_nothing_and_remembers_cursor(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage
) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(hass, aioclient_mock, events=[make_event(7, "spool_low", SPULE, LOW)])

    # beim ersten Start nur den Stand merken: ohne after gefragt, nichts gefeuert
    assert fake.event_queries == [(None, "100")]
    assert bus == []
    assert entry.runtime_data.events_cursor == 7
    assert hass_storage[f"spooly.{entry.entry_id}.ereignisse"]["data"] == {"cursor": 7}
    assert event_state(hass, entry, "event").state == STATE_UNKNOWN
    assert event_state(hass, entry, "spool-1_event").state == STATE_UNKNOWN

    # der nächste Takt fragt mit dem Cursor und feuert auch dann nichts
    await refresh(hass)
    assert fake.event_queries[-1] == ("7", "100")
    assert bus == []


async def test_new_events_fire_once_on_entity_and_bus(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(
        hass, aioclient_mock, printers=[make_live()], orders=[make_order(1)], projects=[make_project(1)]
    )
    druck = {"printer_id": "prn-1", "printer_name": "Bambu X1C", "print_id": "p1", "print_name": "Benchy"}
    fake.events += [
        make_event(
            1,
            "print_finished",
            druck,
            {"grams": 12.5, "cost": 0.4, "currency": "EUR", "needs_review": False, "review_reason": None},
        ),
        make_event(2, "spool_low", SPULE, LOW),
        make_event(3, "order_due_tomorrow", {"order_id": "order-1", "order_name": "Auftrag 1"}, {"deadline": "2099-01-01"}),
        make_event(4, "project_filament_missing", {"project_id": "proj-1", "project_name": "Projekt 1"}, {"missing_count": 2}),
    ]
    await refresh(hass)

    assert ids(bus) == [1, 2, 3, 4]
    assert bus[0].data["type"] == "print_finished"
    assert bus[0].data["entry_id"] == entry.entry_id
    assert bus[0].data["object"]["print_name"] == "Benchy"
    assert bus[0].data["data"]["grams"] == 12.5

    # jede Entität bekommt nur ihre Ereignisse, flach mit Id und Zeit, ohne leere Felder
    print_state = event_state(hass, entry, "prn-1_event")
    assert print_state.attributes["event_type"] == "print_finished"
    assert print_state.attributes["id"] == 1
    assert print_state.attributes["print_name"] == "Benchy"
    assert print_state.attributes["grams"] == 12.5
    assert print_state.attributes["needs_review"] is False
    assert "review_reason" not in print_state.attributes
    assert event_state(hass, entry, "spool-1_event").attributes["remaining_grams"] == 40
    assert event_state(hass, entry, "order_order-1_event").attributes["event_type"] == "order_due_tomorrow"
    assert event_state(hass, entry, "project_proj-1_event").attributes["missing_count"] == 2
    hub = event_state(hass, entry, "event")
    assert hub.attributes["event_type"] == "project_filament_missing"
    assert entry.runtime_data.events_fired == 4

    # kein neues Ereignis: nichts feuert noch einmal
    stand = {s: event_state(hass, entry, s).state for s in ("event", "prn-1_event", "spool-1_event")}
    await refresh(hass)
    assert ids(bus) == [1, 2, 3, 4]
    assert stand == {s: event_state(hass, entry, s).state for s in stand}


async def test_restart_does_not_replay(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(hass, aioclient_mock)
    fake.events.append(make_event(1, "spool_low", SPULE, LOW))
    await refresh(hass)
    assert ids(bus) == [1]

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.events_cursor == 1
    assert ids(bus) == [1]

    # was während der Pause dazukam, geht nicht verloren
    fake.events.append(make_event(2, "spool_empty", SPULE, {"remaining_grams": 0}))
    await refresh(hass)
    assert ids(bus) == [1, 2]


async def test_event_older_than_an_hour_is_not_fired(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage
) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(hass, aioclient_mock)
    fake.events += [
        make_event(1, "spool_low", SPULE, LOW, age=timedelta(hours=2)),
        make_event(2, "spool_empty", SPULE, {"remaining_grams": 0}, age=timedelta(minutes=30)),
    ]
    await refresh(hass)

    assert ids(bus) == [2]
    assert event_state(hass, entry, "spool-1_event").attributes["id"] == 2
    # der Cursor rückt über das alte hinweg vor, es kommt nicht wieder
    assert entry.runtime_data.events_cursor == 2
    assert hass_storage[f"spooly.{entry.entry_id}.ereignisse"]["data"] == {"cursor": 2}
    await refresh(hass)
    assert ids(bus) == [2]


async def test_free_account_does_not_ask(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(hass, aioclient_mock, free=True, events=[make_event(1, "spool_low", SPULE, LOW)])
    await refresh(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert "/events" not in fake.paths
    assert bus == []
    assert entry.runtime_data.events_cursor is None


async def test_trial_account_gets_events(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(hass, aioclient_mock, account="trial")
    fake.events.append(make_event(1, "spool_low", SPULE, LOW))
    await refresh(hass)

    assert ids(bus) == [1]
    assert event_state(hass, entry, "spool-1_event").attributes["event_type"] == "spool_low"


async def test_old_server_and_pro_required_break_nothing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(hass, aioclient_mock, old_server=True)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.events_cursor is None

    fake.old_server = False
    fake.pro_required = True
    fake.events.append(make_event(1, "spool_low", SPULE, LOW))
    await refresh(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.events_cursor is None

    # sobald der Server antwortet, gilt der erste Start: Stand merken, nichts nachspielen
    fake.pro_required = False
    await refresh(hass)
    assert bus == []
    assert entry.runtime_data.events_cursor == 1
    fake.events.append(make_event(2, "spool_empty", SPULE, {"remaining_grams": 0}))
    await refresh(hass)
    assert ids(bus) == [2]


async def test_spool_event_without_device_goes_to_hub_and_bus(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(hass, aioclient_mock)
    # eine Spule, die es hier nicht gibt (zum Beispiel längst archiviert)
    fake.events.append(make_event(1, "spool_low", {"spool_id": "spool-9", "spool_name": "weg"}, LOW))
    await refresh(hass)

    assert ids(bus) == [1]
    assert event_state(hass, entry, "event").attributes["event_type"] == "spool_low"
    assert event_state(hass, entry, "spool-1_event").state == STATE_UNKNOWN

    # eine Spule, die gerade archiviert wurde: ihre Entität ist nicht verfügbar und feuert nicht
    fake.spools = []
    fake.events.append(make_event(2, "spool_empty", SPULE, {"remaining_grams": 0}))
    await refresh(hass)
    assert ids(bus) == [1, 2]
    assert event_state(hass, entry, "spool-1_event").state == STATE_UNAVAILABLE
    assert event_state(hass, entry, "event").attributes["id"] == 2


async def test_unknown_type_only_goes_to_bus(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(hass, aioclient_mock)
    fake.events.append(make_event(1, "neu_vom_server", SPULE, {}))
    await refresh(hass)

    assert entry.state is ConfigEntryState.LOADED
    assert [e.data["type"] for e in bus] == ["neu_vom_server"]
    assert event_state(hass, entry, "event").state == STATE_UNKNOWN
    assert entry.runtime_data.events_cursor == 1


async def test_more_pages_are_fetched_in_the_same_run(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(hass, aioclient_mock)
    fake.events = [make_event(n, "spool_low", SPULE, LOW) for n in range(1, 251)]
    await refresh(hass)

    assert ids(bus) == list(range(1, 251))
    assert fake.event_queries[1:] == [("0", "100"), ("100", "100"), ("200", "100")]


async def test_at_most_five_pages_per_run(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(hass, aioclient_mock)
    fake.events = [make_event(n, "spool_low", SPULE, LOW) for n in range(1, 521)]
    await refresh(hass)
    assert len(bus) == 500

    # der Rest kommt im nächsten Takt, ohne Doppelte
    await refresh(hass)
    assert ids(bus) == list(range(1, 521))


async def test_fast_poll_does_not_fire_twice(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    bus = async_capture_events(hass, EVENT_BUS)
    entry, fake = await setup_entry(hass, aioclient_mock, printers=[make_live(printing=True)])
    fake.events.append(make_event(1, "spool_low", SPULE, LOW))

    # im Minutentakt (nur Drucker, Spulen und Slots bleiben auf dem alten Stand) wird auch nach Ereignissen gefragt
    asked = fake.paths.count("/events")
    await refresh(hass, 61)
    assert fake.paths.count("/events") == asked + 1
    assert ids(bus) == [1]
    await refresh(hass, 61)
    assert fake.paths.count("/events") == asked + 2
    assert ids(bus) == [1]

    # und der volle Abruf nach einer Aktion holt nichts doppelt
    await entry.runtime_data.async_refresh_all()
    await hass.async_block_till_done()
    assert ids(bus) == [1]
    assert entry.runtime_data.events_fired == 1


async def test_removing_the_entry_deletes_the_cursor(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_storage
) -> None:
    entry, _ = await setup_entry(hass, aioclient_mock)
    key = f"spooly.{entry.entry_id}.ereignisse"
    assert key in hass_storage

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage
