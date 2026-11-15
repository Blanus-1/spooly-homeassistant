"""Prusa-Drucker im Betrieb: Mitschnitt, Zugang und Geheimnisse, Abmelden, Reparatur, alle Hersteller nebeneinander."""

import json
import logging
from pathlib import Path
from unittest.mock import patch

import aiohttp
import pytest

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry

from .common import (
    KLIPPER_KEY,
    PRINTER_SERIAL as S,
    PRUSA_API_KEY,
    PRUSA_HOST,
    PRUSA_KEY as K,
    PRUSA_PASSWORT,
    FakeCreality,
    FakeMoonraker,
    creality_sub,
    klipper_sub,
    printer_sub,
    prusa_sub,
)
from .test_drucker import conn, sub_id, tick
from .test_klipper_drucker import schluessel, speicher
from .test_prusa_drucker import XL, bis_zum_ende, bodies, clock, link, setup  # noqa: F401 - clock gilt für jeden Test
from .test_repairs import check_abort, issue_of, open_fix

FIXTURES = Path(__file__).parent / "fixtures"
KLIPPER_VERTRAG = json.loads((FIXTURES / "ha_klipper_vertrag.json").read_text(encoding="utf-8"))
CREALITY_VERTRAG = json.loads((FIXTURES / "ha_creality_vertrag.json").read_text(encoding="utf-8"))
CREALITY_LESER = "custom_components.spooly.creality_drucker.einmal_lesen"

# Mitschnitt


async def test_recording_sends_raw_until_the_limit(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, subs=[prusa_sub(record_prints=1)])
    assert conn(hass, entry, K).attributes["recording_prints_left"] == 1
    await bis_zum_ende(hass, freezer, link)
    await tick(hass, freezer, 300)

    liste = bodies(fake)
    assert [("record" in b, "raw" in b) for b in liste] == [(True, True), (True, True), (False, False)]
    assert set(liste[0]["raw"]) == {"info", "version", "status", "job", "datei"}
    assert liste[1]["raw"]["status"]["printer"]["state"] == "FINISHED"
    # kein Kennzeichen des Druckers im Mitschnitt, keine Seriennummer, kein Name, kein Ort
    text = json.dumps(liste)
    for privat in ("serial", "hostname", "location", "CZPX0000X000XC00000", "prusa-xl.lan", "XL Werkstatt"):
        assert privat not in text, privat
    assert "recording_prints_left" not in conn(hass, entry, K).attributes
    assert entry.runtime_data.lan.drucker[sub_id(entry)].record_left == 0


async def test_stop_recording(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, subs=[prusa_sub(record_prints=3)])
    entry.runtime_data.lan.drucker[sub_id(entry)].stop_recording()
    await tick(hass, freezer, 60)
    assert "record" in bodies(fake)[0] and "record" not in bodies(fake)[1]


# Zugang und Geheimnisse


async def test_password_login_goes_over_digest_and_sends_no_key_header(
    hass: HomeAssistant, aioclient_mock, link
) -> None:
    await setup(hass, aioclient_mock)
    assert link.keys and set(link.keys) == {None}


async def test_api_key_goes_in_the_header(hass: HomeAssistant, aioclient_mock, link) -> None:
    sub = prusa_sub(api_key=PRUSA_API_KEY)
    await setup(hass, aioclient_mock, subs=[sub])
    assert link.keys and set(link.keys) == {PRUSA_API_KEY}


async def test_secrets_stay_at_home(
    hass: HomeAssistant, aioclient_mock, link, freezer, hass_client, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    entry, fake = await setup(hass, aioclient_mock, subs=[prusa_sub(record_prints=3, api_key=PRUSA_API_KEY)])

    fake.state_error = (422, "invalid_input", {})
    await tick(hass, freezer, 60)
    fake.state_error = None
    link.exc = RuntimeError(f"kaputt bei {PRUSA_HOST} mit {PRUSA_PASSWORT}")
    await tick(hass, freezer, 300)
    link.exc = aiohttp.ClientConnectionError(f"kein Weg zu {PRUSA_HOST}")
    await tick(hass, freezer, 300)
    link.exc = None
    # vor dem Sprung ans Druckende: die Anmeldung der Test-Sitzung gilt nur eine halbe Stunde
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    await bis_zum_ende(hass, freezer, link)
    await entry.runtime_data.lan.async_send_operating_data()

    gesendet = [fake.prusa_registered, fake.prusa_states, fake.diagnostics_bodies]
    assert bodies(fake) and fake.prusa_registered[0]["hostname"] == "prusa-xl.lan"
    assert not {"host", "port", "username", "password", "api_key", "address", "ip"} & set(schluessel(gesendet))
    seriennummer = XL["prusalink"]["info"]["serial"]
    for text in (json.dumps(gesendet), caplog.text, json.dumps(diagnostics)):
        for geheim in (PRUSA_HOST, PRUSA_PASSWORT, PRUSA_API_KEY, seriennummer):
            assert geheim not in text, geheim
    lan = diagnostics["lan"][sub_id(entry)]
    assert set(lan) == {"status", "printer_state", "counters", "seconds_since_poll", "record_left"}


async def test_operating_data_body(hass: HomeAssistant, aioclient_mock, link) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    assert await entry.runtime_data.lan.async_send_operating_data()
    assert fake.diagnostics_bodies[0]["printers"] == [
        {
            "vendor": "prusa",
            "model": "Prusa XL",
            "firmware": "6.1.3-6417",
            "connected": True,
            "error": None,
            "counters": {"polls": 1, "sent": 1, "failed": 0, "unreachable": 0},
        }
    ]


# Abmelden


async def test_remove_subentry_unregisters_over_the_prusa_route(
    hass: HomeAssistant, aioclient_mock, link, hass_storage
) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    hass.config_entries.async_remove_subentry(entry, sub_id(entry))
    await hass.async_block_till_done()
    assert fake.prusa_removed == [K]
    assert fake.creality_removed == [] and fake.klipper_removed == [] and fake.removed == []
    assert conn(hass, entry, K) is None
    assert speicher(hass_storage, entry) == {"printers": {}, "pending_delete": []}


async def test_failed_unregister_is_repeated_on_next_start(
    hass: HomeAssistant, aioclient_mock, link, hass_storage
) -> None:
    entry, fake = await setup(hass, aioclient_mock, delete_error=(500, "boom"))
    hass.config_entries.async_remove_subentry(entry, sub_id(entry))
    await hass.async_block_till_done()
    assert fake.prusa_removed == [K]
    assert speicher(hass_storage, entry)["pending_delete"] == [f"prusa:{K}"]

    fake.delete_error = None
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert fake.prusa_removed == [K, K]
    assert speicher(hass_storage, entry)["pending_delete"] == []


async def test_removing_the_entry_unregisters_printers(hass: HomeAssistant, aioclient_mock, link, hass_storage) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert fake.prusa_removed == [K]
    assert f"spooly.{entry.entry_id}.lan" not in hass_storage


async def test_all_four_manufacturers_side_by_side(hass: HomeAssistant, aioclient_mock, link, leser) -> None:
    FakeMoonraker(aioclient_mock, KLIPPER_VERTRAG["faelle"]["u1_mehrfarb"])
    ws = FakeCreality(CREALITY_VERTRAG["faelle"]["k2_plus_zwei_cfs"])
    with patch(CREALITY_LESER, ws):
        entry, fake = await setup(
            hass, aioclient_mock, subs=[printer_sub(), klipper_sub(), creality_sub(), prusa_sub()]
        )
        assert len(leser.instances) == 1
        assert len(fake.klipper_states[KLIPPER_KEY]) == 1 and len(fake.creality_states) == 1 and len(bodies(fake)) == 1
        # jeder Hersteller geht über seine Route
        assert [b["key"] for b in fake.klipper_registered] == [KLIPPER_KEY]
        assert [b["key"] for b in fake.prusa_registered] == [K]
        assert len(fake.creality_registered) == 1
        for sid in list(entry.subentries):
            hass.config_entries.async_remove_subentry(entry, sid)
            await hass.async_block_till_done()
    assert fake.removed == [S] and fake.klipper_removed == [KLIPPER_KEY] and fake.prusa_removed == [K]
    assert len(fake.creality_removed) == 1


# Reparatur


async def test_readd_registers_again_and_restarts(hass: HomeAssistant, aioclient_mock, link) -> None:
    assert await async_setup_component(hass, "repairs", {})
    entry, fake = await setup(hass, aioclient_mock, state_error=(404, "not_found", {}))
    sid = sub_id(entry)
    assert issue_of(hass, sid).translation_placeholders == {"name": "XL Werkstatt"}
    fake.state_error = None
    manager, result = await open_fix(hass, sid)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    # die zweite Anmeldung ist die der Reparatur: Name und Modell, Hostname und Firmware meldet danach der Neustart
    assert fake.prusa_registered[1] == {"key": K, "name": "XL Werkstatt", "model": "Prusa XL"}
    assert len(fake.prusa_registered) == 3 and len(bodies(fake)) == 2
    assert issue_of(hass, sid) is None
    assert conn(hass, entry, K).state == "reading"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ((409, "bridge_active"), "bridge_active"),
        ((409, "cloud_active"), "prusa_cloud_active"),
        ((409, "printer_limit"), "printer_limit"),
        ((403, "api_disabled"), "not_enabled"),
        ((503, "busy"), "cannot_connect"),
        ((500, "boom"), "unknown"),
    ],
)
async def test_readd_failure_aborts_and_keeps_issue(
    hass: HomeAssistant, aioclient_mock, link, error: tuple, reason: str
) -> None:
    assert await async_setup_component(hass, "repairs", {})
    entry, fake = await setup(hass, aioclient_mock, state_error=(404, "not_found", {}))
    sid = sub_id(entry)
    fake.register_error = error
    gelesen = len(link.paths)
    manager, result = await open_fix(hass, sid)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})

    check_abort(result, reason)
    assert result["description_placeholders"] == {"name": "XL Werkstatt"}
    assert issue_of(hass, sid) is not None
    # kein Neustart: der Drucker hat nichts neu gelesen
    assert len(link.paths) == gelesen and len(fake.prusa_registered) == 2
