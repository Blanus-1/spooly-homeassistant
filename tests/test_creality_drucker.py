"""Creality-Drucker: Anmelden, Stand und Drucke an Spooly, Fehler, Mitschnitt, Abmelden."""

import copy
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.config_flow import key_id
from custom_components.spooly.const import DOMAIN
from custom_components.spooly.lokal.moonraker import KeineDaten, NichtErreichbar

from .common import (
    CREALITY_HOST,
    CREALITY_KEY as K,
    KEY,
    KLIPPER_KEY,
    PRINTER_SERIAL as S,
    FakeCreality,
    FakeMoonraker,
    FakeSpooly,
    creality_sub,
    entry_data,
    klipper_sub,
    printer_sub,
)
from .test_drucker import conn, device, sub_id, tick
from .test_klipper_drucker import schluessel, speicher
from .test_repairs import check_abort, issue_of, open_fix

LESER = "custom_components.spooly.creality_drucker.einmal_lesen"
VERTRAG = json.loads((Path(__file__).parent / "fixtures" / "ha_creality_vertrag.json").read_text(encoding="utf-8"))
KLIPPER_VERTRAG = json.loads((Path(__file__).parent / "fixtures" / "ha_klipper_vertrag.json").read_text(encoding="utf-8"))
K2 = VERTRAG["faelle"]["k2_plus_zwei_cfs"]
K1 = VERTRAG["faelle"]["k1_ohne_cfs"]


@pytest.fixture(autouse=True)
def clock(freezer):
    freezer.move_to("2026-11-15 12:00:00+00:00")


@pytest.fixture
def ws():
    """Der WebSocket ist eine Attrappe, echtes Netzwerk gibt es nicht. Standard ist der K2 Plus."""
    fake = FakeCreality(K2)
    with patch(LESER, fake):
        yield fake


async def setup(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, subs: list | None = None, **fake_attrs: Any):
    fake = FakeSpooly(aioclient_mock)
    for name, value in fake_attrs.items():
        setattr(fake, name, value)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=entry_data(),
        unique_id=key_id(KEY),
        subentries_data=[creality_sub()] if subs is None else subs,
        options={"local_bambu": False},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, fake


def bodies(fake: FakeSpooly, key: str = K) -> list[dict[str, Any]]:
    return fake.creality_states.get(key, [])


def ids(liste: list[dict[str, Any]]) -> list[list[str]]:
    return [[j["job_id"] for j in b["jobs"]] for b in liste]


def neuer_druck(ws: FakeCreality, n: int, start: int = 1792230000, fertig: int = 1, zeit: int = 60, mm: float = 100.0) -> None:
    """Ein Eintrag im Verlauf des Druckers, mit seiner Datei."""
    pfad = f"/mnt/UDISK/printer_data/gcodes/{n}.gcode"
    ws.verlauf.insert(
        0,
        {"id": n, "filename": pfad, "starttime": start, "usagetime": zeit, "usagematerial": mm, "printfinish": fertig, "ismulticolor": False},
    )
    datei = {"name": f"{n}.gcode", "path": pfad, "material": "PLA", "materialColors": "#ff0000", "filamentWeight": "1.50", "match": "T1A=T1A"}
    ws.roh["dateien"]["retGcodeFileInfo2"]["fileInfos"].append(datei)


# Start, Stand und Drucke


@pytest.mark.parametrize("name", list(VERTRAG["faelle"]))
async def test_start_registers_and_sends_first_state(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, name: str) -> None:
    fall = VERTRAG["faelle"][name]
    key = fall["anmelden"]["key"]
    ws.roh = copy.deepcopy(fall["ws"])
    entry, fake = await setup(hass, aioclient_mock, subs=[creality_sub(key, fall["anmelden"]["name"])])
    # Firmware gibt es bei Creality nicht: das Feld fehlt, statt null zu sein
    assert fake.creality_registered == [{k: v for k, v in fall["anmelden"].items() if v}]
    assert bodies(fake, key) == [{k: v for k, v in fall["state"].items() if v is not None}]
    assert conn(hass, entry, key).state == "reading"
    # Anmelden und der erste Stand brauchen nur eine Verbindung zum Drucker
    assert ws.aufrufe == [(CREALITY_HOST, 9999)]
    assert fake.klipper_registered == [] and fake.registered == []


async def test_sensor_and_device(hass: HomeAssistant, aioclient_mock, ws: FakeCreality) -> None:
    entry, _ = await setup(hass, aioclient_mock)
    state = conn(hass, entry, K)
    assert state.state == "reading"
    dev = device(hass, entry, f"{entry.entry_id}_lan_{K}")
    assert (dev.name, dev.manufacturer, dev.model, dev.sw_version) == ("K2 Plus", "Creality", "K2 Plus", None)
    assert dev.via_device_id == device(hass, entry, entry.entry_id).id


async def test_model_of_the_entry_shows_before_the_first_reading(hass: HomeAssistant, aioclient_mock, ws: FakeCreality) -> None:
    ws.exc = NichtErreichbar("ClientError")
    entry, _ = await setup(hass, aioclient_mock, subs=[creality_sub(model="K1C")])
    assert conn(hass, entry, K).state == "unreachable"
    dev = device(hass, entry, f"{entry.entry_id}_lan_{K}")
    assert (dev.manufacturer, dev.model) == ("Creality", "K1C")


async def test_state_goes_out_on_change_and_by_the_clock(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    assert len(bodies(fake)) == 1
    # beim Drucken alle 60 s, dazwischen nur der 30-s-Takt der Abfrage
    await tick(hass, freezer)
    assert len(bodies(fake)) == 1
    await tick(hass, freezer)
    assert len(bodies(fake)) == 2

    # ändert sich ein Platz im CFS, geht der Stand sofort raus
    ws.roh["cfs"]["boxsInfo"]["materialBoxs"][1]["materials"][1].update(type="", color="")
    await tick(hass, freezer)
    assert len(bodies(fake)) == 3 and bodies(fake)[-1]["heads_state"][1] == {"exist": False}
    # die Füllstände der Plätze gehören nicht zum Stand: sie allein lösen nichts aus
    ws.roh["cfs"]["boxsInfo"]["materialBoxs"][1]["materials"][0]["percent"] = 10
    await tick(hass, freezer)
    assert len(bodies(fake)) == 3
    assert len(ws.aufrufe) == 5


async def test_idle_printer_sends_every_five_minutes(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer) -> None:
    ws.roh = copy.deepcopy(K1["ws"])
    entry, fake = await setup(hass, aioclient_mock, subs=[creality_sub(K1["anmelden"]["key"])])
    key = K1["anmelden"]["key"]
    assert len(bodies(fake, key)) == 1
    for _ in range(9):
        await tick(hass, freezer)
    assert len(bodies(fake, key)) == 1
    await tick(hass, freezer)
    assert len(bodies(fake, key)) == 2
    # Zustandswechsel gehen sofort raus
    ws.zustand(1)
    await tick(hass, freezer)
    assert len(bodies(fake, key)) == 3 and bodies(fake, key)[-1]["printer_state"] == "printing"


async def test_unknown_state_sends_no_state_and_no_live(hass: HomeAssistant, aioclient_mock, ws: FakeCreality) -> None:
    ws.roh["kennung"][1]["state"] = 5
    _, fake = await setup(hass, aioclient_mock)
    assert "printer_state" not in bodies(fake)[0] and "live" not in bodies(fake)[0]
    assert ids(bodies(fake)) == [["52"]]


async def test_new_print_goes_out_once(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    neuer_druck(ws, 54)
    await tick(hass, freezer)
    await tick(hass, freezer)
    assert ids(bodies(fake)) == [["52"], ["54"]]
    # der neue Druck kommt mit seiner Tabelle und seinen Gramm
    neu = bodies(fake)[1]["jobs"][0]
    assert neu["kopf_tabelle"] == [0] and neu["metadata"]["filament_weight_total_g"] == 1.5 and neu["status"] == "completed"
    # die Dateiliste wird nur für den neuen Druck geholt, im Takt sonst nie
    assert ws.dateien == 1
    await tick(hass, freezer, 300)
    assert ws.dateien == 1


async def test_print_is_sent_again_until_spooly_accepts(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(500, "boom", {}))
    assert ids(bodies(fake)) == [["52"]]
    fake.state_error = None
    await tick(hass, freezer)
    assert ids(bodies(fake)) == [["52"], ["52"]]
    await tick(hass, freezer)
    assert len(bodies(fake)) == 2


async def test_running_print_is_not_sent_as_finished(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer) -> None:
    # der laufende Druck hat schon etwas verbraucht, ohne Ende
    ws.verlauf[0].update(usagetime=30, usagematerial=5.0)
    entry, fake = await setup(hass, aioclient_mock)
    await tick(hass, freezer)
    assert ids(bodies(fake)) == [["52"]]
    # der Drucker ist wieder frei und der Eintrag blieb ohne Ende: der Druck wurde abgebrochen
    ws.zustand(0)
    await tick(hass, freezer)
    assert ids(bodies(fake)) == [["52"], ["53"]]
    abgebrochen = bodies(fake)[1]["jobs"][0]
    assert abgebrochen["status"] == "cancelled" and abgebrochen["print_duration"] == 30


async def test_more_than_ten_open_prints_go_in_chunks(
    hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer, hass_storage
) -> None:
    ws.roh = copy.deepcopy(K1["ws"])
    key = K1["anmelden"]["key"]
    for n in range(100, 125):
        neuer_druck(ws, n, 1792160000 + n)
    entry, fake = await setup(hass, aioclient_mock, subs=[creality_sub(key)])
    await tick(hass, freezer)
    await tick(hass, freezer)
    await tick(hass, freezer)
    gesendet = ids(bodies(fake, key))
    assert [len(g) for g in gesendet] == [10, 10, 6]
    # der älteste zuerst, keiner fehlt
    assert sum(gesendet, []) == ["7"] + [str(n) for n in range(100, 125)]
    assert speicher(hass_storage, entry)["printers"][f"creality:{key}"]["sent"] == sum(gesendet, [])


async def test_sent_prints_survive_a_restart(hass: HomeAssistant, aioclient_mock, ws: FakeCreality) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert ids(bodies(fake)) == [["52"], []]


# Zustände


@pytest.mark.parametrize("fehler", [NichtErreichbar("ClientError"), KeineDaten("keine Antwort")])
async def test_unreachable_sends_nothing(
    hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer, caplog: pytest.LogCaptureFixture, fehler: Exception
) -> None:
    ws.exc = fehler
    entry, fake = await setup(hass, aioclient_mock)
    assert conn(hass, entry, K).state == "unreachable"
    assert fake.creality_registered == [] and fake.creality_states == {}
    ws.exc = None
    await tick(hass, freezer)
    assert conn(hass, entry, K).state == "reading"
    assert len(fake.creality_registered) == 1 and len(bodies(fake)) == 1

    ws.exc = fehler
    await tick(hass, freezer, 300)
    assert conn(hass, entry, K).state == "unreachable"
    assert len(bodies(fake)) == 1
    assert CREALITY_HOST not in caplog.text


async def test_removed_in_spooly_stops_everything(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(404, "not_found", {}))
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
    hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer, error: tuple, reason: str
) -> None:
    entry, fake = await setup(hass, aioclient_mock, register_error=error)
    state = conn(hass, entry, K)
    assert state.state == "blocked" and state.attributes["reason"] == reason
    await tick(hass, freezer, 300)
    assert len(fake.creality_registered) == 1 and fake.creality_states == {}


async def test_creality_account_connected_later_blocks_the_state(
    hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer
) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(409, "cloud_active", {}))
    state = conn(hass, entry, K)
    assert state.state == "blocked" and state.attributes["reason"] == "cloud_active"
    # nichts geht mehr hinaus, auch kein Stand und keine Anmeldung
    fake.state_error = None
    await tick(hass, freezer, 300)
    assert len(bodies(fake)) == 1 and len(fake.creality_registered) == 1
    assert issue_of(hass, sub_id(entry)) is None


async def test_rate_limit_waits_as_told(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(429, "rate_limited", {"Retry-After": "120"}))
    fake.state_error = None
    for _ in range(3):
        await tick(hass, freezer)
    assert len(bodies(fake)) == 1
    await tick(hass, freezer, 40)
    assert len(bodies(fake)) == 2


# Mitschnitt


async def test_recording_sends_raw_until_the_limit(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, subs=[creality_sub(record_prints=1)])
    assert conn(hass, entry, K).attributes["recording_prints_left"] == 1
    ws.zustand(0)
    await tick(hass, freezer)
    neuer_druck(ws, 54)
    await tick(hass, freezer)
    ws.zustand(1)
    await tick(hass, freezer)

    liste = bodies(fake)
    assert [("record" in b, "raw" in b) for b in liste] == [(True, True)] * 3 + [(False, False)]
    assert all(b["record"] is True for b in liste if "record" in b)
    assert set(liste[0]["raw"]) == {"kennung", "history", "files", "cfs"}
    assert [j["id"] for j in liste[0]["raw"]["history"]] == [52]
    assert [j["id"] for j in liste[2]["raw"]["history"]] == [54]
    assert "recording_prints_left" not in conn(hass, entry, K).attributes
    assert entry.runtime_data.lan.drucker[sub_id(entry)].record_left == 0


async def test_stop_recording(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, subs=[creality_sub(record_prints=3)])
    entry.runtime_data.lan.drucker[sub_id(entry)].stop_recording()
    ws.zustand(0)
    await tick(hass, freezer)
    assert "record" in bodies(fake)[0] and "record" not in bodies(fake)[1]
    assert "recording_prints_left" not in conn(hass, entry, K).attributes


# Abmelden


async def test_remove_subentry_unregisters_over_the_creality_route(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, hass_storage) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    hass.config_entries.async_remove_subentry(entry, sub_id(entry))
    await hass.async_block_till_done()
    assert fake.creality_removed == [K] and fake.klipper_removed == [] and fake.removed == []
    assert conn(hass, entry, K) is None
    assert speicher(hass_storage, entry) == {"printers": {}, "pending_delete": []}


async def test_failed_unregister_is_repeated_on_next_start(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, hass_storage) -> None:
    entry, fake = await setup(hass, aioclient_mock, delete_error=(500, "boom"))
    hass.config_entries.async_remove_subentry(entry, sub_id(entry))
    await hass.async_block_till_done()
    assert fake.creality_removed == [K]
    assert speicher(hass_storage, entry)["pending_delete"] == [f"creality:{K}"]

    fake.delete_error = None
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert fake.creality_removed == [K, K]
    assert speicher(hass_storage, entry)["pending_delete"] == []


async def test_removing_the_entry_unregisters_printers(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, hass_storage) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert fake.creality_removed == [K]
    assert f"spooly.{entry.entry_id}.lan" not in hass_storage


async def test_bambu_klipper_and_creality_side_by_side(hass: HomeAssistant, aioclient_mock, ws: FakeCreality, leser) -> None:
    FakeMoonraker(aioclient_mock, KLIPPER_VERTRAG["faelle"]["u1_mehrfarb"])
    entry, fake = await setup(hass, aioclient_mock, subs=[printer_sub(), klipper_sub(), creality_sub()])
    assert len(leser.instances) == 1
    assert len(fake.klipper_states[KLIPPER_KEY]) == 1 and len(bodies(fake)) == 1
    # jeder Hersteller geht über seine Route
    assert [b["key"] for b in fake.klipper_registered] == [KLIPPER_KEY]
    assert [b["key"] for b in fake.creality_registered] == [K]
    for sid in list(entry.subentries):
        hass.config_entries.async_remove_subentry(entry, sid)
        await hass.async_block_till_done()
    assert fake.removed == [S] and fake.klipper_removed == [KLIPPER_KEY] and fake.creality_removed == [K]


# Reparatur


async def test_readd_registers_again_and_restarts(hass: HomeAssistant, aioclient_mock, ws: FakeCreality) -> None:
    assert await async_setup_component(hass, "repairs", {})
    entry, fake = await setup(hass, aioclient_mock, state_error=(404, "not_found", {}))
    sid = sub_id(entry)
    assert issue_of(hass, sid).translation_placeholders == {"name": "K2 Plus"}
    fake.state_error = None
    manager, result = await open_fix(hass, sid)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    # die zweite Anmeldung ist die der Reparatur, Hostname und Modell meldet danach der Neustart
    assert fake.creality_registered[1] == {"key": K, "name": "K2 Plus"}
    assert len(fake.creality_registered) == 3 and len(bodies(fake)) == 2
    assert issue_of(hass, sid) is None
    assert conn(hass, entry, K).state == "reading"


async def test_readd_carries_the_model_of_the_entry(hass: HomeAssistant, aioclient_mock, ws: FakeCreality) -> None:
    assert await async_setup_component(hass, "repairs", {})
    entry, fake = await setup(hass, aioclient_mock, subs=[creality_sub(model="K2 Plus")], state_error=(404, "not_found", {}))
    fake.state_error = None
    manager, result = await open_fix(hass, sub_id(entry))
    await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})
    assert fake.creality_registered[1] == {"key": K, "name": "K2 Plus", "model": "K2 Plus"}


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ((409, "bridge_active"), "bridge_active"),
        ((409, "cloud_active"), "creality_cloud_active"),
        ((409, "printer_limit"), "printer_limit"),
        ((403, "api_disabled"), "not_enabled"),
        ((503, "busy"), "cannot_connect"),
        ((500, "boom"), "unknown"),
    ],
)
async def test_readd_failure_aborts_and_keeps_issue(
    hass: HomeAssistant, aioclient_mock, ws: FakeCreality, error: tuple, reason: str
) -> None:
    assert await async_setup_component(hass, "repairs", {})
    entry, fake = await setup(hass, aioclient_mock, state_error=(404, "not_found", {}))
    sid = sub_id(entry)
    fake.register_error = error
    gelesen = len(ws.aufrufe)
    manager, result = await open_fix(hass, sid)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})

    check_abort(result, reason)
    assert result["description_placeholders"] == {"name": "K2 Plus"}
    assert issue_of(hass, sid) is not None
    # kein Neustart: der Drucker hat nichts neu gelesen
    assert len(ws.aufrufe) == gelesen and len(fake.creality_registered) == 2


# Betriebsdaten, Diagnose, Geheimnisse


async def test_operating_data_body(hass: HomeAssistant, aioclient_mock, ws: FakeCreality) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    assert await entry.runtime_data.lan.async_send_operating_data()
    assert fake.diagnostics_bodies[0]["printers"] == [
        {
            "vendor": "creality",
            "model": "K2 Plus",
            "firmware": None,
            "connected": True,
            "error": None,
            "counters": {"polls": 1, "sent": 1, "failed": 0, "unreachable": 0},
        }
    ]


async def test_secrets_stay_at_home(
    hass: HomeAssistant, aioclient_mock, ws: FakeCreality, freezer, hass_client, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    # ein Hostname, der eine Adresse ist, geht nie an Spooly, auch nicht als Teil des Modells
    ws.roh["kennung"][2]["hostname"] = CREALITY_HOST
    entry, fake = await setup(hass, aioclient_mock, subs=[creality_sub(record_prints=3)])

    fake.state_error = (422, "invalid_input", {})
    ws.zustand(0)
    await tick(hass, freezer)
    fake.state_error = None
    ws.exc = RuntimeError(f"kaputt bei {CREALITY_HOST}")
    await tick(hass, freezer)
    ws.exc = NichtErreichbar("ClientError")
    await tick(hass, freezer)
    ws.exc = None
    ws.zustand(1)
    await tick(hass, freezer)
    await entry.runtime_data.lan.async_send_operating_data()
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    gesendet = [fake.creality_registered, fake.creality_states, fake.diagnostics_bodies]
    assert bodies(fake) and "hostname" not in fake.creality_registered[0]
    assert fake.creality_registered[0]["model"] == "F008"
    assert not {"host", "port", "api_key", "address", "ip"} & set(schluessel(gesendet))
    for text in (json.dumps(gesendet), caplog.text, json.dumps(diagnostics)):
        assert CREALITY_HOST not in text
    lan = diagnostics["lan"][sub_id(entry)]
    assert set(lan) == {"status", "printer_state", "counters", "seconds_since_poll", "record_left"}
