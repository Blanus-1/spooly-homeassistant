"""Klipper-Drucker: Anmelden, Stand und Drucke an Spooly, Fehler, Mitschnitt, Abmelden."""

import json
import logging
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.config_flow import key_id
from custom_components.spooly.const import DOMAIN
from custom_components.spooly.drucker import STATUS

from .common import (
    KEY,
    KLIPPER_API_KEY,
    KLIPPER_HOST,
    KLIPPER_KEY as K,
    PRINTER_SERIAL as S,
    FakeMoonraker,
    FakeSpooly,
    entry_data,
    klipper_sub,
    printer_sub,
)
from .test_drucker import conn, device, sub_id, tick
from .test_repairs import issue_of, open_fix

VERTRAG = json.loads((Path(__file__).parent / "fixtures" / "ha_klipper_vertrag.json").read_text(encoding="utf-8"))
U1 = VERTRAG["faelle"]["u1_mehrfarb"]


@pytest.fixture(autouse=True)
def clock(freezer):
    freezer.move_to("2026-11-15 12:00:00+00:00")


async def setup(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    fall: dict[str, Any] = U1,
    subs: list | None = None,
    moon: dict[str, Any] | None = None,
    jobs: list[dict[str, Any]] | None = None,
    **fake_attrs: Any,
):
    fake = FakeSpooly(aioclient_mock)
    for name, value in fake_attrs.items():
        setattr(fake, name, value)
    moonraker = FakeMoonraker(aioclient_mock, fall)
    for name, value in (moon or {}).items():
        setattr(moonraker, name, value)
    if jobs is not None:
        moonraker.jobs[:] = jobs
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=entry_data(),
        unique_id=key_id(KEY),
        subentries_data=[klipper_sub()] if subs is None else subs,
        options={"local_bambu": False},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, fake, moonraker


def bodies(fake: FakeSpooly, key: str = K) -> list[dict[str, Any]]:
    return fake.klipper_states.get(key, [])


def ids(liste: list[dict[str, Any]]) -> list[list[str]]:
    return [[j["job_id"] for j in b["jobs"]] for b in liste]


def neuer_job(job_id: str, start: float = 1791400000.0) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "filename": f"{job_id}.gcode",
        "status": "completed",
        "start_time": start,
        "end_time": start + 60,
        "print_duration": 60,
        "filament_used": 100,
        "metadata": {"filament_type": "PLA"},
    }


def schluessel(wert: Any):
    if isinstance(wert, dict):
        for k, v in wert.items():
            yield k
            yield from schluessel(v)
    elif isinstance(wert, list):
        for v in wert:
            yield from schluessel(v)


def speicher(hass_storage, entry) -> dict[str, Any]:
    return hass_storage[f"spooly.{entry.entry_id}.lan"]["data"]


# Start, Stand und Drucke


@pytest.mark.parametrize("name", list(VERTRAG["faelle"]))
async def test_start_registers_and_sends_first_state(hass: HomeAssistant, aioclient_mock, name: str) -> None:
    fall = VERTRAG["faelle"][name]
    key = fall["anmelden"]["key"]
    entry, fake, _ = await setup(hass, aioclient_mock, fall, subs=[klipper_sub(key, fall["anmelden"]["name"])])
    assert fake.klipper_registered == [fall["anmelden"]]
    assert bodies(fake, key) == [fall["state"]]
    assert conn(hass, entry, key).state == "reading"


async def test_sensor_and_device(hass: HomeAssistant, aioclient_mock) -> None:
    entry, _, _ = await setup(hass, aioclient_mock)
    state = conn(hass, entry, K)
    assert "wrong_key" in STATUS and state.attributes["options"] == list(STATUS)
    dev = device(hass, entry, f"{entry.entry_id}_lan_{K}")
    assert (dev.name, dev.manufacturer, dev.model) == ("Snapmaker U1", "Snapmaker", "Snapmaker U1")
    assert dev.sw_version == U1["anmelden"]["firmware"]
    assert dev.via_device_id == device(hass, entry, entry.entry_id).id


async def test_state_goes_out_on_change_and_by_the_clock(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    entry, fake, moon = await setup(hass, aioclient_mock)
    assert len(bodies(fake)) == 1
    # beim Drucken alle 60 s, dazwischen nur der 30-s-Takt der Abfrage
    await tick(hass, freezer)
    assert len(bodies(fake)) == 1
    await tick(hass, freezer)
    assert len(bodies(fake)) == 2

    # ändert sich ein Kopf, geht der Stand sofort raus
    moon.antworten["/printer/objects/query"]["result"]["status"]["print_task_config"]["filament_exist"][2] = True
    await tick(hass, freezer)
    assert len(bodies(fake)) == 3 and bodies(fake)[-1]["heads_state"][2]["exist"] is True
    assert moon.paths.count("/printer/objects/query") == 4


async def test_idle_printer_sends_every_five_minutes(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    entry, fake, moon = await setup(hass, aioclient_mock)
    moon.stats["state"] = "standby"
    await tick(hass, freezer)
    assert len(bodies(fake)) == 2
    for _ in range(9):
        await tick(hass, freezer)
    assert len(bodies(fake)) == 2
    await tick(hass, freezer)
    assert len(bodies(fake)) == 3


async def test_new_print_goes_out_once(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    entry, fake, moon = await setup(hass, aioclient_mock)
    moon.stats["state"] = "complete"
    await tick(hass, freezer)
    moon.jobs.append(neuer_job("00012B"))
    await tick(hass, freezer)
    await tick(hass, freezer)
    assert ids(bodies(fake)) == [["00012A"], [], ["00012B"]]


async def test_print_is_sent_again_until_spooly_accepts(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock, state_error=(500, "boom", {}))
    assert ids(bodies(fake)) == [["00012A"]]
    fake.state_error = None
    await tick(hass, freezer)
    assert ids(bodies(fake)) == [["00012A"], ["00012A"]]
    await tick(hass, freezer)
    assert len(bodies(fake)) == 2


async def test_running_print_is_not_sent_as_finished(hass: HomeAssistant, aioclient_mock) -> None:
    laufend = {**neuer_job("00012C"), "status": "in_progress"}
    entry, fake, _ = await setup(hass, aioclient_mock, jobs=[laufend])
    assert ids(bodies(fake)) == [[]]


async def test_more_than_ten_open_prints_go_in_chunks(hass: HomeAssistant, aioclient_mock, freezer, hass_storage) -> None:
    jobs = [neuer_job(f"{n:05d}", 1791000000.0 + n) for n in range(25)]
    # Moonraker nennt den neuesten Druck zuerst
    entry, fake, _ = await setup(hass, aioclient_mock, jobs=list(reversed(jobs)))
    await tick(hass, freezer)
    await tick(hass, freezer)
    gesendet = ids(bodies(fake))
    assert [len(g) for g in gesendet] == [10, 10, 5]
    assert sum(gesendet, []) == [f"{n:05d}" for n in range(25)]
    assert speicher(hass_storage, entry)["printers"][f"klipper:{K}"]["sent"] == sum(gesendet, [])


async def test_sent_prints_survive_a_restart(hass: HomeAssistant, aioclient_mock) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert ids(bodies(fake)) == [["00012A"], []]


async def test_sent_ids_are_capped(hass: HomeAssistant, aioclient_mock) -> None:
    entry, _, _ = await setup(hass, aioclient_mock)
    drucker = entry.runtime_data.lan.drucker[sub_id(entry)]
    drucker._merke([{"job_id": str(n)} for n in range(600)])
    sent = drucker._eintrag["sent"]
    assert len(sent) == 500 and sent[0] == "100" and sent[-1] == "599"


async def test_rejected_prints_stay_pending(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock, state_error=(422, "invalid_input", {}))
    await tick(hass, freezer)
    await tick(hass, freezer)
    assert ids(bodies(fake)) == [["00012A"]] * 3
    # kein Druck geht verloren, nur weil Spooly den Stand ablehnt
    fake.state_error = None
    await tick(hass, freezer)
    assert ids(bodies(fake))[-1] == ["00012A"]


# Zustände


async def test_unreachable_sends_nothing(hass: HomeAssistant, aioclient_mock, freezer, caplog: pytest.LogCaptureFixture) -> None:
    entry, fake, moon = await setup(hass, aioclient_mock, moon={"exc": aiohttp.ClientError(f"{KLIPPER_HOST} weg")})
    assert conn(hass, entry, K).state == "unreachable"
    assert fake.klipper_registered == [] and fake.klipper_states == {}
    moon.exc = None
    await tick(hass, freezer)
    assert conn(hass, entry, K).state == "reading"
    assert len(fake.klipper_registered) == 1 and len(bodies(fake)) == 1

    moon.exc = aiohttp.ClientError(f"{KLIPPER_HOST} weg")
    await tick(hass, freezer, 300)
    assert conn(hass, entry, K).state == "unreachable"
    assert len(bodies(fake)) == 1
    assert KLIPPER_HOST not in caplog.text


@pytest.mark.parametrize("status", [401, 403])
async def test_wrong_api_key(hass: HomeAssistant, aioclient_mock, freezer, status: int) -> None:
    entry, fake, moon = await setup(hass, aioclient_mock, moon={"status": status})
    assert conn(hass, entry, K).state == "wrong_key"
    gefragt = len(moon.paths)
    await tick(hass, freezer, 300)
    assert len(moon.paths) == gefragt and fake.klipper_registered == []
    assert set(moon.keys) == {KLIPPER_API_KEY}


async def test_no_api_key_sends_no_header(hass: HomeAssistant, aioclient_mock) -> None:
    sub = klipper_sub()
    del sub["data"]["api_key"]
    _, _, moon = await setup(hass, aioclient_mock, subs=[sub])
    assert set(moon.keys) == {None}


async def test_removed_in_spooly_stops_everything(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock, state_error=(404, "not_found", {}))
    assert conn(hass, entry, K).state == "removed"
    assert issue_of(hass, sub_id(entry)) is not None
    fake.state_error = None
    await tick(hass, freezer, 300)
    assert len(bodies(fake)) == 1


@pytest.mark.parametrize(
    ("error", "reason"),
    [((409, "bridge_active"), "bridge_active"), ((409, "cloud_active"), "cloud_active"),
     ((409, "printer_limit"), "printer_limit"), ((403, "api_disabled"), "api_disabled")],
)
async def test_refused_registration_blocks(
    hass: HomeAssistant, aioclient_mock, freezer, error: tuple, reason: str
) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock, register_error=error)
    state = conn(hass, entry, K)
    assert state.state == "blocked" and state.attributes["reason"] == reason
    await tick(hass, freezer, 300)
    assert len(fake.klipper_registered) == 1 and fake.klipper_states == {}


async def test_registration_auth_error_waits_a_minute(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock, register_error=(401, "invalid_key"))
    await tick(hass, freezer)
    assert len(fake.klipper_registered) == 1
    fake.register_error = None
    await tick(hass, freezer, 31)
    assert len(fake.klipper_registered) == 2 and len(bodies(fake)) == 1


async def test_rate_limit_waits_as_told(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock, state_error=(429, "rate_limited", {"Retry-After": "120"}))
    fake.state_error = None
    for _ in range(3):
        await tick(hass, freezer)
    assert len(bodies(fake)) == 1
    await tick(hass, freezer, 40)
    assert len(bodies(fake)) == 2


# Mitschnitt

async def test_recording_sends_raw_until_the_limit(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    entry, fake, moon = await setup(hass, aioclient_mock, subs=[klipper_sub(record_prints=1)])
    assert conn(hass, entry, K).attributes["recording_prints_left"] == 1
    moon.stats["state"] = "complete"
    await tick(hass, freezer)
    moon.jobs.append(neuer_job("00012B"))
    await tick(hass, freezer)
    moon.stats["state"] = "standby"
    await tick(hass, freezer)

    liste = bodies(fake)
    assert [("record" in b, "raw" in b) for b in liste] == [(True, True)] * 3 + [(False, False)]
    assert all(b["record"] is True for b in liste if "record" in b)
    assert set(liste[0]["raw"]) == {"query", "history", "metadata"}
    assert [j["job_id"] for j in liste[0]["raw"]["history"]] == ["00012A"]
    assert [j["job_id"] for j in liste[2]["raw"]["history"]] == ["00012B"]
    assert "recording_prints_left" not in conn(hass, entry, K).attributes
    assert entry.runtime_data.lan.drucker[sub_id(entry)].record_left == 0


async def test_stop_recording(hass: HomeAssistant, aioclient_mock, freezer) -> None:
    entry, fake, moon = await setup(hass, aioclient_mock, subs=[klipper_sub(record_prints=3)])
    entry.runtime_data.lan.drucker[sub_id(entry)].stop_recording()
    moon.stats["state"] = "standby"
    await tick(hass, freezer)
    assert "record" in bodies(fake)[0] and "record" not in bodies(fake)[1]
    assert "recording_prints_left" not in conn(hass, entry, K).attributes


# Abmelden

async def test_remove_subentry_unregisters(hass: HomeAssistant, aioclient_mock, hass_storage) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock)
    hass.config_entries.async_remove_subentry(entry, sub_id(entry))
    await hass.async_block_till_done()
    assert fake.klipper_removed == [K] and fake.removed == []
    assert conn(hass, entry, K) is None
    assert speicher(hass_storage, entry) == {"printers": {}, "pending_delete": []}


async def test_failed_unregister_is_repeated_on_next_start(hass: HomeAssistant, aioclient_mock, hass_storage) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock, delete_error=(500, "boom"))
    hass.config_entries.async_remove_subentry(entry, sub_id(entry))
    await hass.async_block_till_done()
    assert fake.klipper_removed == [K]
    assert speicher(hass_storage, entry)["pending_delete"] == [f"klipper:{K}"]

    fake.delete_error = None
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert fake.klipper_removed == [K, K]
    assert speicher(hass_storage, entry)["pending_delete"] == []


async def test_removed_while_off_is_unregistered_at_start(hass: HomeAssistant, aioclient_mock, hass_storage) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock)
    await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_remove_subentry(entry, sub_id(entry))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert fake.klipper_removed == [K]


async def test_removing_the_entry_unregisters_printers(hass: HomeAssistant, aioclient_mock, hass_storage) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert fake.klipper_removed == [K]
    assert f"spooly.{entry.entry_id}.lan" not in hass_storage


async def test_bambu_and_klipper_side_by_side(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock, subs=[printer_sub(), klipper_sub()])
    assert len(leser.instances) == 1 and len(bodies(fake)) == 1
    for sid in list(entry.subentries):
        hass.config_entries.async_remove_subentry(entry, sid)
        await hass.async_block_till_done()
    assert fake.removed == [S] and fake.klipper_removed == [K]


# Reparatur

async def test_readd_restarts_the_printer(hass: HomeAssistant, aioclient_mock) -> None:
    assert await async_setup_component(hass, "repairs", {})
    entry, fake, _ = await setup(hass, aioclient_mock, state_error=(404, "not_found", {}))
    sid = sub_id(entry)
    assert issue_of(hass, sid).translation_placeholders == {"name": "Snapmaker U1"}
    fake.state_error = None
    manager, result = await open_fix(hass, sid)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    # beim Einrichten, beim Wieder-Anmelden und beim Neustart danach
    assert len(fake.klipper_registered) == 3 and len(bodies(fake)) == 2
    assert issue_of(hass, sid) is None
    assert conn(hass, entry, K).state == "reading"


# Betriebsdaten, Diagnose, Geheimnisse

async def test_operating_data_body(hass: HomeAssistant, aioclient_mock) -> None:
    entry, fake, _ = await setup(hass, aioclient_mock)
    assert await entry.runtime_data.lan.async_send_operating_data()
    assert fake.diagnostics_bodies[0]["printers"] == [
        {
            "vendor": "klipper",
            "model": "Snapmaker U1",
            "firmware": U1["anmelden"]["firmware"],
            "connected": True,
            "error": None,
            "counters": {"polls": 1, "sent": 1, "failed": 0, "unreachable": 0},
        }
    ]


async def test_secrets_stay_at_home(
    hass: HomeAssistant, aioclient_mock, freezer, hass_client, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    fake = FakeSpooly(aioclient_mock)
    moon = FakeMoonraker(aioclient_mock, U1)
    # ein Hostname, der eine Adresse ist, geht nie an Spooly
    moon.antworten["/printer/info"]["result"]["hostname"] = KLIPPER_HOST
    entry = MockConfigEntry(
        domain=DOMAIN, data=entry_data(), unique_id=key_id(KEY), subentries_data=[klipper_sub(record_prints=3)],
        options={"local_bambu": False},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    fake.state_error = (422, "invalid_input", {})
    moon.stats["state"] = "complete"
    await tick(hass, freezer)
    fake.state_error = None
    moon.exc = aiohttp.ClientError(f"{KLIPPER_HOST} weg")
    await tick(hass, freezer)
    moon.exc = None
    moon.stats["state"] = "standby"
    await tick(hass, freezer)
    await entry.runtime_data.lan.async_send_operating_data()
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    gesendet = [fake.klipper_registered, fake.klipper_states, fake.diagnostics_bodies]
    assert bodies(fake) and "hostname" not in fake.klipper_registered[0]
    assert not {"host", "port", "api_key", "address", "ip"} & set(schluessel(gesendet))
    for text in (json.dumps(gesendet), caplog.text, json.dumps(diagnostics)):
        assert KLIPPER_HOST not in text and KLIPPER_API_KEY not in text
    lan = diagnostics["lan"][sub_id(entry)]
    assert set(lan) == {"status", "printer_state", "counters", "seconds_since_poll", "record_left"}
