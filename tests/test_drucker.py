"""Lokal gelesene Bambu-Drucker: Leser, Senden an Spooly, Status, Unter-Einträge, Betriebsdaten."""

import asyncio
from datetime import timedelta
import json
import logging
from pathlib import Path
from unittest.mock import Mock

import aiohttp
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.api import SpoolyError
from custom_components.spooly.config_flow import key_id
from custom_components.spooly.const import CONF_OPERATING_DATA, DOMAIN, VERSION
from custom_components.spooly.drucker import STATUS
from custom_components.spooly.lan_manager import MAX_DRUCKER, async_remove_lan

from .common import (
    KEY,
    PRINTER_CERT,
    PRINTER_CODE,
    PRINTER_HOST,
    PRINTER_SERIAL as S,
    FakeSpooly,
    entry_data,
    printer_sub,
)

VERTRAG = json.loads((Path(__file__).parent / "fixtures" / "ha_bambu_vertrag.json").read_text(encoding="utf-8"))
INFO = {"command": "get_version", "module": [{"name": "ota", "sw_ver": "01.08.02.00", "sn": S, "product_name": "X1C"}]}


@pytest.fixture(autouse=True)
def clock(freezer):
    freezer.move_to("2026-11-15 12:00:00+00:00")


async def setup(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, subs=None, options=None, **fake_attrs):
    fake = FakeSpooly(aioclient_mock)
    for name, value in fake_attrs.items():
        setattr(fake, name, value)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=entry_data(),
        unique_id=key_id(KEY),
        options={"local_bambu": False} if options is None else options,
        subentries_data=[printer_sub()] if subs is None else subs,
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, fake


async def feed(hass: HomeAssistant, leser, state: str, **extra) -> None:
    leser.on_print({"gcode_state": state, **extra})
    await hass.async_block_till_done()


async def tick(hass: HomeAssistant, freezer, seconds: float = 30) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def conn(hass: HomeAssistant, entry, serial: str = S):
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_lan_{serial}_connection")
    return hass.states.get(entity_id) if entity_id else None


def device(hass: HomeAssistant, entry, ident: str):
    return dr.async_get(hass).async_get_device_by_identifier((DOMAIN, ident), entry.entry_id)


def states_of(fake: FakeSpooly, serial: str = S) -> list[dict]:
    return fake.states.get(serial, [])


def sub_id(entry, index: int = 0) -> str:
    return list(entry.subentries)[index]


async def test_start_reads_with_data_of_subentry(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, _ = await setup(hass, aioclient_mock)
    [lese] = leser.instances
    assert (lese.ip, lese.serial, lese.code, lese.certs) == (PRINTER_HOST, S, PRINTER_CODE, [PRINTER_CERT])
    assert lese.started

    state = conn(hass, entry)
    assert state.state == "starting"
    assert state.attributes["options"] == list(STATUS)
    assert er.async_get(hass).async_get(state.entity_id).entity_category.value == "diagnostic"
    dev = device(hass, entry, f"{entry.entry_id}_lan_{S}")
    assert dev.name == "X1C Keller" and dev.manufacturer == "Bambu Lab" and dev.model == "X1C"
    assert dev.via_device_id == device(hass, entry, entry.entry_id).id


async def test_subentry_without_vendor_is_bambu(hass: HomeAssistant, aioclient_mock, leser) -> None:
    sub = printer_sub()
    del sub["data"]["vendor"]
    entry, _ = await setup(hass, aioclient_mock, subs=[sub])
    [lese] = leser.instances
    assert lese.serial == S and lese.started
    assert conn(hass, entry).state == "starting"
    assert entry.runtime_data.lan.drucker[sub_id(entry)].vendor == "bambu"


async def test_firmware_arrives_later_in_device(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, _ = await setup(hass, aioclient_mock)
    leser.instances[0].on_info(INFO)
    await hass.async_block_till_done()
    assert device(hass, entry, f"{entry.entry_id}_lan_{S}").sw_version == "01.08.02.00"


async def test_all_states_arrive_in_order(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    lese = leser.instances[0]
    lese.on_status("connected")
    for state in ("PREPARE", "RUNNING", "FINISH", "IDLE"):
        lese.on_print({"gcode_state": state})
    await hass.async_block_till_done()

    bodies = states_of(fake)
    assert [b["print"]["gcode_state"] for b in bodies] == ["PREPARE", "RUNNING", "FINISH", "IDLE"]
    assert [b["prev_gcode_state"] for b in bodies] == [None, "PREPARE", "RUNNING", "FINISH"]
    assert all(b["connection"] == "ok" for b in bodies)
    assert conn(hass, entry).state == "reading"


async def test_never_two_calls_at_once(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    lese = leser.instances[0]
    fake.state_gate = asyncio.Event()
    for state in ("PREPARE", "RUNNING", "FINISH"):
        lese.on_print({"gcode_state": state})
    for _ in range(10):
        await asyncio.sleep(0)
    assert fake.state_running == 1 and len(states_of(fake)) == 1

    fake.state_gate.set()
    await hass.async_block_till_done()
    assert fake.state_max_running == 1
    assert [b["print"]["gcode_state"] for b in states_of(fake)] == ["PREPARE", "RUNNING", "FINISH"]


async def test_busy_repeats_same_message_after_retry_after(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(503, "not_ready", {"Retry-After": "30"}))
    await feed(hass, leser.instances[0], "PREPARE")
    assert len(states_of(fake)) == 1

    fake.state_error = None
    await tick(hass, freezer, 10)
    assert len(states_of(fake)) == 1
    await tick(hass, freezer, 20)
    bodies = states_of(fake)
    assert len(bodies) == 2 and bodies[0] == bodies[1]


async def test_retry_after_is_capped(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(503, "not_ready", {"Retry-After": "3000"}))
    await feed(hass, leser.instances[0], "PREPARE")
    fake.state_error = None
    await tick(hass, freezer, 300)
    assert len(states_of(fake)) == 2


async def test_connection_error_backs_off(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_exc=aiohttp.ClientError("weg"))
    await feed(hass, leser.instances[0], "PREPARE")
    assert len(states_of(fake)) == 1
    await tick(hass, freezer, 5)
    assert len(states_of(fake)) == 2
    await tick(hass, freezer, 5)
    assert len(states_of(fake)) == 2  # der Abstand ist jetzt 10 s
    await tick(hass, freezer, 5)
    assert len(states_of(fake)) == 3
    fake.state_exc = None
    await tick(hass, freezer, 20)
    assert len(states_of(fake)) == 4
    assert entry.runtime_data.lan.drucker[sub_id(entry)].betrieb()["counters"]["failed"] == 3


async def test_need_full_asks_for_everything(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock, need_full=[True])
    lese = leser.instances[0]
    await feed(hass, lese, "RUNNING", mc_percent=5)
    bodies = states_of(fake)
    assert len(bodies) == 2 and bodies[0]["print"] == bodies[1]["print"]
    assert lese.pushalls == [True]
    assert entry.runtime_data.lan.drucker[sub_id(entry)].betrieb()["counters"]["need_full"] == 1


async def test_need_full_loop_has_a_limit(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock, need_full=True)
    await feed(hass, leser.instances[0], "RUNNING")
    assert len(states_of(fake)) == 3


async def test_removed_in_spooly_stops_everything(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(404, "not_found", {}))
    removed = Mock()
    entry.runtime_data.lan.on_removed = removed
    lese = leser.instances[0]
    await feed(hass, lese, "RUNNING")
    assert conn(hass, entry).state == "removed"
    assert lese.stopped
    removed.assert_called_once_with(sub_id(entry))

    fake.state_error = None
    await feed(hass, lese, "FINISH")
    await tick(hass, freezer, 300)
    assert len(states_of(fake)) == 1


@pytest.mark.parametrize("code", ["api_disabled", "key_kind", "insufficient_scope"])
async def test_forbidden_blocks(hass: HomeAssistant, aioclient_mock, leser, freezer, code: str) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(403, code, {}))
    lese = leser.instances[0]
    await feed(hass, lese, "RUNNING")
    assert conn(hass, entry).state == "blocked"
    assert lese.stopped
    await tick(hass, freezer, 300)
    assert len(states_of(fake)) == 1


async def test_auth_error_waits_a_minute(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(401, "invalid_key", {}))
    lese = leser.instances[0]
    await feed(hass, lese, "PREPARE")
    # der Drucker meldet sich weiter, Spooly wird trotzdem nicht bei jeder Meldung gefragt
    for _ in range(5):
        lese.on_print({"mc_percent": 1})
    await tick(hass, freezer, 30)
    assert len(states_of(fake)) == 1
    fake.state_error = None
    await tick(hass, freezer, 31)
    assert len(states_of(fake)) == 2


async def test_rejected_message_is_dropped_after_three_tries(
    hass: HomeAssistant, aioclient_mock, leser, freezer, caplog: pytest.LogCaptureFixture
) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(422, "invalid_input", {}))
    lese = leser.instances[0]
    await feed(hass, lese, "PREPARE")
    await tick(hass, freezer, 5)
    await tick(hass, freezer, 10)
    assert len(states_of(fake)) == 3
    assert len([r for r in caplog.records if "did not accept" in r.getMessage() and r.levelno >= logging.WARNING]) == 1

    fake.state_error = None
    await feed(hass, lese, "RUNNING")
    last = states_of(fake)[-1]
    assert last["print"]["gcode_state"] == "RUNNING" and last["prev_gcode_state"] == "PREPARE"
    assert entry.runtime_data.lan.drucker[sub_id(entry)].betrieb()["counters"]["failed"] == 3


@pytest.mark.parametrize(
    ("reported", "expected"),
    [("connected", "reading"), ("unreachable", "unreachable"), ("auth", "wrong_code"), ("cert", "cert_changed")],
)
async def test_status_from_reader(hass: HomeAssistant, aioclient_mock, leser, reported: str, expected: str) -> None:
    entry, _ = await setup(hass, aioclient_mock)
    leser.instances[0].on_status(reported)
    await hass.async_block_till_done()
    assert conn(hass, entry).state == expected
    assert entry.runtime_data.lan.drucker[sub_id(entry)].betrieb()["error"] == (None if expected == "reading" else expected)


async def test_unreachable_sends_connection_message(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    lese = leser.instances[0]
    lese.on_status("connected")
    await feed(hass, lese, "RUNNING")
    first = len(states_of(fake))
    lese.on_status("unreachable")
    await hass.async_block_till_done()
    for _ in range(5):
        await tick(hass, freezer, 30)
    bodies = states_of(fake)[first:]
    assert [b["connection"] for b in bodies] == ["disconnected", "disconnected"]
    assert bodies[0] == {
        "print": None,
        "info": None,
        "prev_gcode_state": "RUNNING",
        "started_at": None,
        "connection": "disconnected",
    }

    # wieder da: der Stand geht weiter, die Verbindungsmeldungen enden
    lese.on_status("connected")
    await feed(hass, lese, "RUNNING", mc_percent=7)
    assert states_of(fake)[-1]["connection"] == "ok"


async def test_never_connected_still_says_disconnected(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    leser.instances[0].on_status("unreachable")
    await hass.async_block_till_done()
    await tick(hass, freezer, 30)
    assert states_of(fake) == [
        {"print": None, "info": None, "prev_gcode_state": None, "started_at": None, "connection": "disconnected"}
    ]


async def test_constructor_error_is_unreachable(
    hass: HomeAssistant, aioclient_mock, leser, freezer, caplog: pytest.LogCaptureFixture
) -> None:
    leser.error = OSError(f"{PRINTER_HOST} {PRINTER_CODE}")
    entry, fake = await setup(hass, aioclient_mock)
    assert conn(hass, entry).state == "unreachable"
    await tick(hass, freezer, 30)
    assert states_of(fake)[0]["connection"] == "disconnected"
    for text in (caplog.text, json.dumps(states_of(fake))):
        assert PRINTER_CODE not in text and PRINTER_HOST not in text


async def test_silent_printer_and_recovery(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    lese = leser.instances[0]
    lese.on_status("connected")
    await feed(hass, lese, "IDLE")
    for _ in range(9):
        await tick(hass, freezer, 30)
    assert lese.pushalls == [] and conn(hass, entry).state == "reading"

    await tick(hass, freezer, 30)  # 300 s: erst nachfragen
    assert lese.pushalls == [False] and conn(hass, entry).state == "reading"
    await tick(hass, freezer, 30)  # 330 s: jetzt gilt er als still
    assert conn(hass, entry).state == "other_program"
    silent = [b for b in states_of(fake) if b["connection"] == "silent"]
    assert silent == [{"print": None, "info": None, "prev_gcode_state": "IDLE", "started_at": None, "connection": "silent"}]

    await feed(hass, lese, "IDLE", mc_percent=0)
    assert conn(hass, entry).state == "reading"
    assert entry.runtime_data.lan.drucker[sub_id(entry)].betrieb()["counters"]["silent"] == 1


async def test_restart_keeps_started_at(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    lese = leser.instances[0]
    await feed(hass, lese, "PREPARE")
    await tick(hass, freezer, 10)
    await feed(hass, lese, "RUNNING")
    started = states_of(fake)[-1]["started_at"]
    assert started

    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert lese.stopped
    freezer.tick(timedelta(seconds=120))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await feed(hass, leser.instances[1], "RUNNING", mc_percent=40)

    body = states_of(fake)[-1]
    assert body["started_at"] == started and body["prev_gcode_state"] == "RUNNING"


async def test_recording_counts_print_ends(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, subs=[printer_sub(record_prints=3)])
    lese = leser.instances[0]
    assert conn(hass, entry).attributes["recording_prints_left"] == 3
    for _ in range(4):
        for state in ("RUNNING", "FINISH", "IDLE"):
            await feed(hass, lese, state)

    bodies = states_of(fake)
    assert len(bodies) == 12
    # das dritte Druckende (Nr. 8) geht noch mit record raus, danach fehlt das Feld
    assert [("record" in b) for b in bodies] == [True] * 8 + [False] * 4
    assert all(b["record"] is True for b in bodies if "record" in b)
    assert "recording_prints_left" not in conn(hass, entry).attributes
    assert entry.runtime_data.lan.drucker[sub_id(entry)].record_left == 0
    await tick(hass, freezer, 100)  # die Anstöße nach dem Druckende laufen ab, kein Timer bleibt hängen


async def test_finished_printer_when_added_is_no_recorded_print(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    """X1C 16.11.2026: beim Hinzufügen stand er auf FINISH, das zählte als erster mitgeschnittener Druck."""
    entry, _fake = await setup(hass, aioclient_mock, subs=[printer_sub(record_prints=3)])
    lese = leser.instances[0]
    await feed(hass, lese, "FINISH")
    await feed(hass, lese, "IDLE")
    assert entry.runtime_data.lan.drucker[sub_id(entry)].record_left == 3
    await feed(hass, lese, "RUNNING")
    await feed(hass, lese, "FINISH")
    assert entry.runtime_data.lan.drucker[sub_id(entry)].record_left == 2
    await tick(hass, freezer, 100)


async def test_print_end_fetches_the_file_right_away(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    """Nach dem Druckende holt der Abgleich die Gramm nach 15 und 90 s, nicht erst im 5-Minuten-Takt."""
    entry, _fake = await setup(hass, aioclient_mock)
    laeufe = []

    async def lauf(_now=None):
        laeufe.append(_now)

    entry.runtime_data.local.async_run = lauf
    lese = leser.instances[0]
    await feed(hass, lese, "RUNNING")
    await tick(hass, freezer, 20)
    assert laeufe == []  # kein Ende, kein Anstoß

    await feed(hass, lese, "FINISH")
    await tick(hass, freezer, 16)
    assert len(laeufe) == 1
    await tick(hass, freezer, 80)
    assert len(laeufe) == 2
    await feed(hass, lese, "IDLE")  # Leerlauf nach dem Ende ist kein zweites Ende
    await tick(hass, freezer, 100)
    assert len(laeufe) == 2


async def test_stop_recording(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock, subs=[printer_sub(record_prints=3)])
    entry.runtime_data.lan.drucker[sub_id(entry)].stop_recording()
    await hass.async_block_till_done()
    await feed(hass, leser.instances[0], "RUNNING")
    assert "record" not in states_of(fake)[0]
    assert "recording_prints_left" not in conn(hass, entry).attributes


async def test_info_goes_out_once_without_serial(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    lese = leser.instances[0]
    await feed(hass, lese, "RUNNING")
    lese.on_info(INFO)
    await feed(hass, lese, "FINISH")
    await feed(hass, lese, "IDLE")
    infos = [b["info"] for b in states_of(fake)]
    assert infos[0] is None and infos[2] is None
    assert infos[1]["module"] == [{"name": "ota", "sw_ver": "01.08.02.00", "product_name": "X1C"}]


async def test_remove_subentry_unregisters(hass: HomeAssistant, aioclient_mock, leser, hass_storage) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    lese = leser.instances[0]
    hass.config_entries.async_remove_subentry(entry, sub_id(entry))
    await hass.async_block_till_done()

    assert fake.removed == [S]
    assert lese.stopped
    assert conn(hass, entry) is None
    assert device(hass, entry, f"{entry.entry_id}_lan_{S}") is None
    assert hass_storage[f"spooly.{entry.entry_id}.lan"]["data"] == {"printers": {}, "pending_delete": []}


async def test_failed_unregister_is_repeated_on_next_start(hass: HomeAssistant, aioclient_mock, leser, hass_storage) -> None:
    entry, fake = await setup(hass, aioclient_mock, delete_error=(500, "boom"))
    hass.config_entries.async_remove_subentry(entry, sub_id(entry))
    await hass.async_block_till_done()
    assert fake.removed == [S]
    assert hass_storage[f"spooly.{entry.entry_id}.lan"]["data"]["pending_delete"] == [S]

    fake.delete_error = None
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert fake.removed == [S, S]
    assert hass_storage[f"spooly.{entry.entry_id}.lan"]["data"]["pending_delete"] == []


async def test_failed_unregister_is_repeated_on_next_change(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock, delete_error=(500, "boom"))
    hass.config_entries.async_remove_subentry(entry, sub_id(entry))
    await hass.async_block_till_done()
    fake.delete_error = None
    hass.config_entries.async_update_entry(entry, title="Anders")
    await hass.async_block_till_done()
    assert fake.removed == [S, S]


async def test_new_subentry_starts_without_restart(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, _ = await setup(hass, aioclient_mock, subs=[])
    assert leser.instances == []
    from homeassistant.config_entries import ConfigSubentry

    sub = printer_sub("01P00A000000002", "P1S Büro")
    hass.config_entries.async_add_subentry(
        entry, ConfigSubentry(data=sub["data"], subentry_type=sub["subentry_type"], title=sub["title"], unique_id=sub["unique_id"])
    )
    await hass.async_block_till_done()
    assert [lese.serial for lese in leser.instances] == ["01P00A000000002"]
    assert conn(hass, entry, "01P00A000000002").state == "starting"


async def test_changed_subentry_restarts_only_that_printer(hass: HomeAssistant, aioclient_mock, leser) -> None:
    other = "01P00A000000002"
    entry, _ = await setup(hass, aioclient_mock, subs=[printer_sub(), printer_sub(other, "P1S Büro")])
    first, second = leser.instances
    sub = entry.subentries[sub_id(entry, 1)]
    hass.config_entries.async_update_subentry(entry, sub, data={**sub.data, "host": "192.168.1.77"})
    await hass.async_block_till_done()

    assert not first.stopped and second.stopped
    assert len(leser.instances) == 3
    assert leser.instances[2].ip == "192.168.1.77" and leser.instances[2].serial == other
    # derselbe Sensor bleibt, auch nach dem Neustart des Druckers
    leser.instances[2].on_status("connected")
    await hass.async_block_till_done()
    assert conn(hass, entry, other).state == "reading"


async def test_token_refresh_restarts_nothing(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, _ = await setup(hass, aioclient_mock)
    hass.config_entries.async_update_entry(entry, data={**entry.data, "token": {"access_token": "neu", "expires_at": 1}})
    await hass.async_block_till_done()
    hass.config_entries.async_update_entry(entry, title="Anders", options={"local_bambu": True})
    await hass.async_block_till_done()
    assert len(leser.instances) == 1 and not leser.instances[0].stopped


async def test_unload_stops_readers(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, _ = await setup(hass, aioclient_mock)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert leser.instances[0].stopped


async def test_start_and_stop_can_be_repeated(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, _ = await setup(hass, aioclient_mock)
    drucker = entry.runtime_data.lan.drucker[sub_id(entry)]
    await drucker.async_start()
    assert len(leser.instances) == 1
    await drucker.async_stop()
    await drucker.async_stop()
    assert leser.instances[0].stopped


async def test_removing_the_entry_unregisters_printers(hass: HomeAssistant, aioclient_mock, leser, hass_storage) -> None:
    entry, fake = await setup(hass, aioclient_mock, delete_error=(500, "boom"))
    hass.config_entries.async_remove_subentry(entry, sub_id(entry))
    await hass.async_block_till_done()
    fake.delete_error = None
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    # das offene DELETE von vorhin wird beim Entfernen nachgeholt, der Speicher ist weg
    assert fake.removed == [S, S]
    assert f"spooly.{entry.entry_id}.lan" not in hass_storage


async def test_removing_an_entry_without_key_does_nothing(hass: HomeAssistant, aioclient_mock) -> None:
    fake = FakeSpooly(aioclient_mock)
    entry = MockConfigEntry(domain=DOMAIN, data={"url": "https://spooly.eu/api/v1"}, subentries_data=[printer_sub()])
    entry.add_to_hass(hass)
    await async_remove_lan(hass, entry)
    assert fake.requests == []


async def test_at_most_twenty_printers(hass: HomeAssistant, aioclient_mock, leser, caplog: pytest.LogCaptureFixture) -> None:
    subs = [printer_sub(f"01P00A00000{i:04d}", f"Drucker {i}") for i in range(MAX_DRUCKER + 1)]
    entry, _ = await setup(hass, aioclient_mock, subs=subs)
    assert len(leser.instances) == MAX_DRUCKER
    hass.config_entries.async_update_entry(entry, title="Anders")
    await hass.async_block_till_done()
    assert len(leser.instances) == MAX_DRUCKER
    assert len([r for r in caplog.records if "at most" in r.getMessage()]) == 1


# Betriebsdaten


async def test_operating_data_body(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    lese = leser.instances[0]
    lese.on_status("connected")
    lese.on_info(INFO)
    await feed(hass, lese, "RUNNING")
    assert await entry.runtime_data.lan.async_send_operating_data()

    [body] = fake.diagnostics_bodies
    assert body["integration_version"] == VERSION
    assert body["ha_version"]
    assert body["printers"] == [
        {
            "vendor": "bambu",
            "model": "X1C",
            "firmware": "01.08.02.00",
            "connected": True,
            "error": None,
            "counters": {"messages": 1, "sent": 1, "failed": 0, "reconnects": 0, "need_full": 0, "silent": 0},
        }
    ]


async def test_operating_data_goes_out_hourly(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, options={"local_bambu": False, CONF_OPERATING_DATA: True})
    await tick(hass, freezer, 30)
    assert fake.diagnostics_bodies == []
    await tick(hass, freezer, 30)
    assert len(fake.diagnostics_bodies) == 1
    await tick(hass, freezer, 3600)
    assert len(fake.diagnostics_bodies) == 2


@pytest.mark.parametrize("wahl", [{}, {CONF_OPERATING_DATA: False}])
async def test_operating_data_stays_home_unless_switched_on(
    hass: HomeAssistant, aioclient_mock, leser, freezer, wahl: dict
) -> None:
    entry, fake = await setup(hass, aioclient_mock, options={"local_bambu": False, **wahl})
    for seconds in (60, 3600, 3600):
        await tick(hass, freezer, seconds)
    assert fake.diagnostics_bodies == []
    # von Hand geht es trotzdem
    assert await entry.runtime_data.lan.async_send_operating_data()
    assert len(fake.diagnostics_bodies) == 1


async def test_operating_data_without_printers(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock, subs=[])
    assert await entry.runtime_data.lan.async_send_operating_data()
    [body] = fake.diagnostics_bodies
    assert body["printers"] == [] and "fehler" not in body


async def test_operating_data_carry_request_errors(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock, subs=[])
    client = entry.runtime_data.client
    fake.fail(422, "invalid_input")
    with pytest.raises(SpoolyError):
        await client.get_printers()
    fake.recover()
    assert await entry.runtime_data.lan.async_send_operating_data()
    assert fake.diagnostics_bodies[0]["fehler"] == [
        {"abruf": "GET /printers", "status": 422, "code": "invalid_input", "anzahl": 1}
    ]
    # gesendet ist abgezogen: beim nächsten Mal ist nichts mehr da
    assert client.fehler_liste() == []
    assert await entry.runtime_data.lan.async_send_operating_data()
    assert "fehler" not in fake.diagnostics_bodies[1]


async def test_operating_data_old_server_gets_no_request_errors(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock, subs=[], diagnostics_ohne_fehler=True)
    client = entry.runtime_data.client
    fake.fail(422, "invalid_input")
    with pytest.raises(SpoolyError):
        await client.get_printers()
    fake.recover()
    assert await entry.runtime_data.lan.async_send_operating_data()
    [body] = fake.diagnostics_bodies
    assert "fehler" not in body
    # nicht gesendet, also nicht abgezogen
    assert {"abruf": "GET /printers", "status": 422, "code": "invalid_input", "anzahl": 1} in client.fehler_liste()


async def test_operating_data_forbidden_stops_until_restart(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock, diagnostics_error=(403, "key_kind"))
    lan = entry.runtime_data.lan
    assert not await lan.async_send_operating_data()
    fake.diagnostics_error = None
    assert not await lan.async_send_operating_data()
    assert len(fake.diagnostics_bodies) == 1


async def test_operating_data_never_raises(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake = await setup(hass, aioclient_mock, diagnostics_error=(500, "boom"))
    assert not await entry.runtime_data.lan.async_send_operating_data()
    fake.diagnostics_error = None
    assert await entry.runtime_data.lan.async_send_operating_data()


# Geheimnisse und Vertrag


async def test_secrets_stay_at_home(
    hass: HomeAssistant, aioclient_mock, leser, freezer, hass_client, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    entry, fake = await setup(hass, aioclient_mock)
    lese = leser.instances[0]
    lese.on_status("connected")
    lese.on_info(INFO)
    await feed(
        hass,
        lese,
        "RUNNING",
        net={"info": [{"ip": 3232235826, "mask": 4294967040}]},
        ipcam={"rtsp_url": f"rtsp://bblp:{PRINTER_CODE}@{PRINTER_HOST}/streaming", "ipcam_dev": "1"},
    )
    fake.state_error = (422, "invalid_input", {})
    await feed(hass, lese, "FINISH")
    fake.state_error = None
    lese.on_status("unreachable")
    for _ in range(6):
        await tick(hass, freezer, 30)
    await entry.runtime_data.lan.async_send_operating_data()
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert states_of(fake)
    bodies = json.dumps([states_of(fake), fake.diagnostics_bodies])
    for secret in (PRINTER_CODE, PRINTER_HOST, "GEHEIMESZERTIFIKAT", S):
        assert secret not in bodies
    for text in (caplog.text, json.dumps(diagnostics)):
        for secret in (PRINTER_CODE, PRINTER_HOST, "GEHEIMESZERTIFIKAT"):
            assert secret not in text
    lan = diagnostics["lan"][sub_id(entry)]
    assert set(lan) == {"status", "gcode_state", "counters", "seconds_since_message", "record_left", "cloud"}
    assert lan["status"] == "unreachable" and lan["gcode_state"] == "FINISH" and lan["cloud"] is False


async def test_bodies_match_the_contract(hass: HomeAssistant, aioclient_mock, leser, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, subs=[printer_sub(record_prints=3)])
    lese = leser.instances[0]
    lese.on_status("connected")
    lese.on_info(INFO)
    await feed(hass, lese, "IDLE")
    for _ in range(11):
        await tick(hass, freezer, 30)
    await feed(hass, lese, "RUNNING", mc_percent=12, mapping=[0, 1])
    lan = entry.runtime_data.lan
    assert await lan.async_send_operating_data()
    await entry.runtime_data.client.register_bambu_printer(S, "X1C Keller", "X1C", "01.08.02.00")
    await entry.runtime_data.client.send_lan_diagnostics(fake.diagnostics_bodies[0])

    def keys(example: dict) -> set[str]:
        return set(example)

    bodies = states_of(fake)
    heartbeat = next(b for b in bodies if b["print"] is None and b["connection"] == "ok")
    silent = next(b for b in bodies if b["connection"] == "silent")
    full = next(b for b in bodies if b["print"] and "record" not in b and "info" not in b or b["print"] and b["info"])
    recording = bodies[-1]
    assert keys(heartbeat) == keys(VERTRAG["herzschlag"])
    assert keys(silent) == keys(VERTRAG["still"])
    assert keys(recording) == keys(VERTRAG["stand_mitschnitt"]) and recording["record"] is True
    assert keys(full) - {"record"} == keys(VERTRAG["stand_voll"])
    assert keys(fake.registered[0]) == keys(VERTRAG["anmelden"])
    betrieb = fake.diagnostics_bodies[0]
    assert keys(betrieb) == keys(VERTRAG["betriebsdaten"])
    assert keys(betrieb["printers"][0]) == keys(VERTRAG["betriebsdaten"]["printers"][0])
    # die Zähler sind frei benannt: mindestens die des Vertrags, höchstens 20
    assert set(VERTRAG["betriebsdaten"]["printers"][0]["counters"]) <= set(betrieb["printers"][0]["counters"])
    assert len(betrieb["printers"][0]["counters"]) <= 20


def test_version_matches_manifest() -> None:
    manifest = json.loads((Path(__file__).parents[1] / "custom_components" / "spooly" / "manifest.json").read_text())
    assert manifest["version"] == VERSION


async def test_diagnostics_show_cloud_but_never_the_code(hass: HomeAssistant, aioclient_mock, leser, hass_client) -> None:
    subs = [printer_sub(cloud=True), printer_sub("01P00A000000002", "Zweiter")]
    entry, _ = await setup(hass, aioclient_mock, subs=subs)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    assert [diagnostics["lan"][sid]["cloud"] for sid in entry.subentries] == [True, False]
    assert PRINTER_CODE not in json.dumps(diagnostics)
