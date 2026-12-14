"""Drucker hinzufügen und neu verbinden: der Dialog als Unter-Eintrag-Ablauf."""

import json
import logging
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import voluptuous as vol

from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.api import SpoolyConnectionError
from custom_components.spooly.config_flow import key_id
from custom_components.spooly.const import DOMAIN
from custom_components.spooly.lokal.bambu_mqtt import CodeFalsch, KeineDaten, NichtErreichbar, ZertifikatAnders

from .common import (
    KEY,
    PRINTER_CERT,
    PRINTER_CODE,
    PRINTER_HOST,
    PRINTER_SERIAL as S,
    entry_data,
    printer_sub,
    setup_lan,
)

COMPONENT = Path(__file__).parents[1] / "custom_components" / "spooly"
FLOW = "custom_components.spooly.drucker_flow"
STRINGS = json.loads((COMPONENT / "strings.json").read_text(encoding="utf-8"))
PRINTER_STRINGS = STRINGS["config_subentries"]["printer"]

CODE = "geheim0815"
NEUES_ZERT = "-----BEGIN CERTIFICATE-----\nNEUESGEHEIMESZERTIFIKAT\n-----END CERTIFICATE-----\n"
# ein Beta-Modell mit Namen, ein geprüftes ohne
BETA = {"serial": "03W00X000000002", "ip": "192.168.1.60", "model": "A1 mini", "name": "A1 Kinderzimmer", "connect": "lan"}
GEPRUEFT = {"serial": "00M00A000000003", "ip": "192.168.1.61", "model": "X1C", "name": None, "connect": "lan"}


def lesung(modell: str | None = "X1C", state: str = "IDLE", ams: int = 1) -> dict:
    return {
        "print": {"gcode_state": state, "ams": {"ams": [{"tray": [{}] * 4}] * ams}},
        "info": {"module": [{"name": "ota", "sw_ver": "01.08.02.00", "product_name": modell}]},
        "certs": [NEUES_ZERT],
    }


def echt(mock):
    """Home Assistant ruft Mocks im Test sofort auf. Eine Funktion drumherum läuft wie im Betrieb im Executor."""

    def aufruf(*args, **kwargs):
        return mock(*args, **kwargs)

    return aufruf


@pytest.fixture
def netz(leser):
    """Suche und Lesen sind Attrappen, die Leser-Attrappe kommt aus conftest."""
    suche, lesen = MagicMock(name="suche", return_value=[BETA]), MagicMock(name="einmal_lesen", return_value=lesung())
    with patch(f"{FLOW}.suche", echt(suche)), patch(f"{FLOW}.einmal_lesen", echt(lesen)):
        yield SimpleNamespace(suche=suche, lesen=lesen, leser=leser)


def pruefe(result) -> None:
    """Alles, was der Dialog zeigt, hat einen Text in strings.json."""
    kind, strings = result["type"], PRINTER_STRINGS
    if kind in (FlowResultType.FORM, FlowResultType.MENU):
        step = strings["step"][result["step_id"]]
        if kind is FlowResultType.MENU:
            assert set(result["menu_options"]) <= set(step["menu_options"])
        else:
            assert {str(key) for key in result["data_schema"].schema} <= set(step["data"])
            assert set(result.get("errors") or {}) <= {"base", *step["data"]}
        assert set((result.get("errors") or {}).values()) <= set(strings["error"])
    elif kind is FlowResultType.SHOW_PROGRESS:
        assert result["progress_action"] in strings["progress"]
    elif kind is FlowResultType.ABORT and result["reason"] != "reconfigure_successful":
        assert result["reason"] in strings["abort"]
    elif kind is FlowResultType.CREATE_ENTRY:
        assert "default" in strings["create_entry"]


async def configure(hass: HomeAssistant, result, user_input=None, log=None):
    manager = hass.config_entries.subentries
    result = await manager.async_configure(result["flow_id"], user_input)
    while result["type"] is FlowResultType.SHOW_PROGRESS:
        pruefe(result)
        await hass.async_block_till_done()
        result = await manager.async_configure(result["flow_id"])
    pruefe(result)
    if log is not None:
        log.append(result)
    return result


async def start(hass: HomeAssistant, entry: ConfigEntry, source: str = SOURCE_USER, log=None, **context):
    result = await hass.config_entries.subentries.async_init(
        (entry.entry_id, "printer"), context={"source": source, **context}
    )
    pruefe(result)
    if log is not None:
        log.append(result)
    return result


def options_of(result, field: str) -> list[dict]:
    key = next(k for k in result["data_schema"].schema if str(k) == field)
    return result["data_schema"].schema[key].config["options"]


def translation_key_of(result, field: str) -> str | None:
    key = next(k for k in result["data_schema"].schema if str(k) == field)
    return result["data_schema"].schema[key].config.get("translation_key")


def suggested(result, field: str):
    key = next(k for k in result["data_schema"].schema if str(k) == field)
    return (key.description or {}).get("suggested_value")


def conn(hass: HomeAssistant, entry: ConfigEntry, serial: str):
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_lan_{serial}_connection")
    return hass.states.get(entity_id) if entity_id else None


async def bis_details(hass, entry, fund=BETA, log=None):
    """Hersteller wählen, suchen, den Treffer wählen: das Formular mit Adresse und Code."""
    result = await start(hass, entry, log=log)
    result = await configure(hass, result, {"vendor": "bambu"}, log)
    assert result["step_id"] == "pick"
    result = await configure(hass, result, {"printer": fund["serial"]}, log)
    assert result["step_id"] == "details"
    return result


async def bis_ergebnis(hass, entry, fund=BETA, log=None):
    result = await bis_details(hass, entry, fund, log)
    result = await configure(hass, result, {"host": fund["ip"], "access_code": CODE}, log)
    assert result["step_id"] == "result"
    return result


async def test_search_way_to_subentry(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock)
    coordinator = entry.runtime_data

    result = await start(hass, entry)
    assert result["step_id"] == "user"
    assert result["description_placeholders"]["models"] == "X1C, P1S"
    assert options_of(result, "vendor") == ["bambu"]
    result = await configure(hass, result, {"vendor": "bambu"})

    assert result["step_id"] == "pick"
    assert result["description_placeholders"] == {"count": "1"}
    assert options_of(result, "printer") == [
        {"value": BETA["serial"], "label": "A1 Kinderzimmer (A1 mini · 192.168.1.60)"},
        {"value": "manual", "label": "manual"},
    ]
    # "manual" übersetzt das Frontend in der Sprache des Nutzers, nicht der Server
    assert translation_key_of(result, "printer") == "pick"
    result = await configure(hass, result, {"printer": BETA["serial"]})

    assert result["step_id"] == "details"
    assert suggested(result, "host") == BETA["ip"]
    assert suggested(result, "access_code") is None
    result = await configure(hass, result, {"host": f" {BETA['ip']} ", "access_code": f" {CODE} "})
    netz.lesen.assert_called_once_with(BETA["ip"], BETA["serial"], CODE)

    assert result["step_id"] == "result"
    assert result["description_placeholders"] == {
        "model": "A1 mini",
        "ams": "1",
        "slots": "4",
        "firmware": "01.08.02.00",
    }
    assert suggested(result, "name") == "A1 Kinderzimmer"
    result = await configure(hass, result, {"name": "  Kinderzimmer "})

    assert result["step_id"] == "record"
    assert result["description_placeholders"] == {"model": "A1 mini"}
    # ohne Antwort geht es nicht weiter, und es gibt keine Vorauswahl
    assert suggested(result, "record") is None
    with pytest.raises(InvalidData):
        await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    result = await configure(hass, result, {"record": "yes"})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Kinderzimmer"
    assert result["unique_id"] == BETA["serial"]
    assert result["description_placeholders"] == {"name": "Kinderzimmer"}
    assert result["data"] == {
        "vendor": "bambu",
        "serial": BETA["serial"],
        "host": BETA["ip"],
        "access_code": CODE,
        "model": "A1 mini",
        "certs": [NEUES_ZERT],
        "record_prints": 3,
    }
    assert fake.registered == [
        {"serial": BETA["serial"], "name": "Kinderzimmer", "model": "A1 mini", "firmware": "01.08.02.00"}
    ]
    # kein Neuladen: derselbe Coordinator, der Drucker läuft schon und hat seinen Sensor
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED and entry.runtime_data is coordinator
    [lese] = netz.leser.instances
    assert (lese.ip, lese.serial, lese.code, lese.certs) == (BETA["ip"], BETA["serial"], CODE, [NEUES_ZERT])
    assert conn(hass, entry, BETA["serial"]).state == "starting"


async def test_record_answer_no(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock)
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "Kinderzimmer"})
    result = await configure(hass, result, {"record": "no"})
    assert result["data"]["record_prints"] == 0


async def test_verified_model_skips_recording(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.suche.return_value = [GEPRUEFT]
    entry, fake = await setup_lan(hass, aioclient_mock)
    result = await bis_ergebnis(hass, entry, GEPRUEFT)
    assert "status" not in result["description_placeholders"]
    # ohne Namen in der Suche gilt das Modell als Name
    assert suggested(result, "name") == "X1C"
    result = await configure(hass, result, {"name": "X1C Werkstatt"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["record_prints"] == 0
    assert fake.registered[0]["model"] == "X1C"


async def test_no_hit_menu_then_search_again(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.suche.return_value = []
    entry, _ = await setup_lan(hass, aioclient_mock)
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "bambu"})
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "none_found"
    assert result["menu_options"] == ["search", "manual"]

    netz.suche.return_value = [BETA]
    result = await configure(hass, result, {"next_step_id": "search"})
    assert result["step_id"] == "pick"
    assert netz.suche.call_count == 2


async def test_manual_way_with_serial(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.suche.return_value = []
    entry, fake = await setup_lan(hass, aioclient_mock)
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "bambu"})
    result = await configure(hass, result, {"next_step_id": "manual"})
    assert result["step_id"] == "manual"

    result = await configure(hass, result, {"host": "192.168.1.70", "serial": "kurz", "access_code": CODE})
    assert result["step_id"] == "manual" and result["errors"] == {"serial": "invalid_serial"}
    assert suggested(result, "host") == "192.168.1.70"

    # keine Adresse im Heimnetz
    result = await configure(hass, result, {"host": "8.8.8.8", "serial": GEPRUEFT["serial"], "access_code": CODE})
    assert result["errors"] == {"host": "invalid_host"}
    assert suggested(result, "serial") == GEPRUEFT["serial"]

    result = await configure(
        hass, result, {"host": " 192.168.1.70 ", "serial": f" {GEPRUEFT['serial']} ", "access_code": CODE}
    )
    netz.lesen.assert_called_once_with("192.168.1.70", GEPRUEFT["serial"], CODE)
    # ohne Treffer kommt das Modell aus dem, was der Drucker sagt
    assert result["step_id"] == "result" and suggested(result, "name") == "X1C"
    result = await configure(hass, result, {"name": "Werkstatt"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["host"] == "192.168.1.70" and result["data"]["model"] == "X1C"
    assert fake.registered[0]["serial"] == GEPRUEFT["serial"]


async def test_unknown_model_and_name(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.suche.return_value = []
    netz.lesen.return_value = lesung(modell=None, state="RUNNING", ams=0)
    entry, fake = await setup_lan(hass, aioclient_mock)
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "bambu"})
    result = await configure(hass, result, {"next_step_id": "manual"})
    result = await configure(
        hass, result, {"host": "192.168.1.70", "serial": GEPRUEFT["serial"], "access_code": CODE}
    )
    assert result["description_placeholders"]["ams"] == "0"
    assert result["description_placeholders"]["slots"] == "1"
    assert "state" not in result["description_placeholders"]
    assert result["description_placeholders"]["model"] == "Bambu Lab"
    assert suggested(result, "name") == "Bambu Lab"
    # zu lang ist ungültig
    result = await configure(hass, result, {"name": "x" * 81})
    assert result["errors"] == {"name": "invalid_name"}
    result = await configure(hass, result, {"name": "Bambu"})
    assert result["step_id"] == "record"
    assert result["description_placeholders"] == {"model": "Bambu"}
    result = await configure(hass, result, {"record": "no"})
    assert result["data"]["model"] is None
    assert fake.registered[0]["model"] is None


async def test_existing_printer_not_in_list(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.suche.return_value = [{**BETA, "serial": S}, GEPRUEFT]
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[printer_sub()])
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "bambu"})
    assert [o["value"] for o in options_of(result, "printer")] == [GEPRUEFT["serial"], "manual"]
    assert result["description_placeholders"] == {"count": "1"}

    # von Hand führt dieselbe Seriennummer zu already_configured
    result = await configure(hass, result, {"printer": "manual"})
    result = await configure(hass, result, {"host": PRINTER_HOST, "serial": S.lower(), "access_code": CODE})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    netz.lesen.assert_not_called()


async def test_only_existing_printer_found(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.suche.return_value = [{**BETA, "serial": S}]
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[printer_sub()])
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "bambu"})
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "none_found"


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (CodeFalsch(), {"access_code": "wrong_code"}),
        (NichtErreichbar(), {"host": "cannot_reach"}),
        (ZertifikatAnders(), {"host": "cannot_reach"}),
        (KeineDaten(), {"base": "no_data"}),
    ],
)
async def test_read_errors_lead_back_and_recover(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, error: Exception, expected: dict
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock)
    netz.lesen.side_effect = error
    result = await bis_details(hass, entry)
    result = await configure(hass, result, {"host": BETA["ip"], "access_code": "falsch123"})
    assert result["step_id"] == "details"
    assert result["errors"] == expected
    # die Adresse bleibt stehen, der Code nie
    assert suggested(result, "host") == BETA["ip"]
    assert suggested(result, "access_code") is None

    netz.lesen.side_effect = None
    result = await configure(hass, result, {"host": BETA["ip"], "access_code": CODE})
    assert result["step_id"] == "result"
    assert not result.get("errors")


async def test_manual_read_error_stays_in_manual_form(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.suche.return_value = []
    netz.lesen.side_effect = CodeFalsch()
    entry, _ = await setup_lan(hass, aioclient_mock)
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "bambu"})
    result = await configure(hass, result, {"next_step_id": "manual"})
    result = await configure(hass, result, {"host": "192.168.1.70", "serial": GEPRUEFT["serial"], "access_code": "x"})
    assert result["step_id"] == "manual" and result["errors"] == {"access_code": "wrong_code"}
    assert suggested(result, "serial") == GEPRUEFT["serial"]


async def test_unexpected_read_error_aborts_without_details(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, caplog: pytest.LogCaptureFixture
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock)
    netz.lesen.side_effect = RuntimeError(f"kaputt bei {BETA['ip']} mit {CODE}")
    result = await bis_details(hass, entry)
    result = await configure(hass, result, {"host": BETA["ip"], "access_code": CODE})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "unknown"
    assert BETA["ip"] not in caplog.text and CODE not in caplog.text


async def test_search_failure_means_nothing_found(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.suche.side_effect = OSError("kein Netz")
    entry, _ = await setup_lan(hass, aioclient_mock)
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "bambu"})
    assert result["step_id"] == "none_found"


@pytest.mark.parametrize(
    ("attrs", "reason"),
    [
        ({"capabilities": {"vendors": {"bambu": {"enabled": False, "verified_models": []}}}}, "not_enabled"),
        ({"capabilities": {"vendors": {}}}, "not_enabled"),
        ({"lan_error": (404, "not_found")}, "not_enabled"),
        ({"lan_error": (403, "api_disabled")}, "not_enabled"),
        ({"lan_error": (503, "busy")}, "cannot_connect"),
        ({"lan_error": (500, "boom")}, "unknown"),
    ],
)
async def test_capabilities_abort(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, attrs: dict, reason: str
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, **attrs)
    result = await start(hass, entry)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == reason


async def test_capabilities_connection_error(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock)
    with patch("custom_components.spooly.api.SpoolyClient.get_lan_capabilities", side_effect=SpoolyConnectionError):
        result = await start(hass, entry)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "cannot_connect"


async def test_no_verified_models_says_all_beta(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    caps = {"vendors": {"bambu": {"enabled": True, "verified_models": []}}}
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps)
    result = await start(hass, entry)
    assert result["step_id"] == "user_beta"
    # dasselbe Formular, die Eingabe geht in die Suche
    result = await configure(hass, result, {"vendor": "bambu"})
    assert result["step_id"] == "pick"
    # kein Status im Label: Geprüft oder Beta steht im ersten Schritt
    assert options_of(result, "printer")[0]["label"] == "A1 Kinderzimmer (A1 mini · 192.168.1.60)"


async def test_entry_not_loaded(hass: HomeAssistant, netz) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data(), unique_id=key_id(KEY), options={"local_bambu": False})
    entry.add_to_hass(hass)
    result = await start(hass, entry)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "entry_not_loaded"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ((409, "cloud_active"), "cloud_active"),
        ((409, "printer_limit"), "printer_limit"),
        ((403, "api_disabled"), "not_enabled"),
        ((500, "boom"), "unknown"),
    ],
)
@pytest.mark.parametrize("fund", [BETA, GEPRUEFT], ids=["beta", "geprueft"])
async def test_register_aborts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, fund: dict, error: tuple, reason: str
) -> None:
    netz.suche.return_value = [fund]
    entry, fake = await setup_lan(hass, aioclient_mock, register_error=error)
    result = await bis_ergebnis(hass, entry, fund)
    result = await configure(hass, result, {"name": "Nebenan"})
    if result["type"] is FlowResultType.FORM:
        result = await configure(hass, result, {"record": "no"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == reason
    assert result["description_placeholders"] == {"name": "Nebenan"}
    assert not entry.subentries


@pytest.mark.parametrize("fund", [BETA, GEPRUEFT], ids=["beta", "geprueft"])
async def test_register_connection_error_allows_second_try(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, fund: dict
) -> None:
    netz.suche.return_value = [fund]
    entry, fake = await setup_lan(hass, aioclient_mock, register_error=(503, "busy"))
    result = await bis_ergebnis(hass, entry, fund)
    result = await configure(hass, result, {"name": "Nebenan"})
    if fund is BETA:
        result = await configure(hass, result, {"record": "yes"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == ("record" if fund is BETA else "result")
    assert result["errors"] == {"base": "cannot_connect"}
    assert not entry.subentries

    fake.register_error = None
    answer = {"record": "yes"} if fund is BETA else {"name": "Nebenan"}
    result = await configure(hass, result, answer)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert len(fake.registered) == 2
    assert len(entry.subentries) == 1


# Neu verbinden


async def reconfigure(hass: HomeAssistant, entry: ConfigEntry, sub_id: str, log=None):
    return await start(hass, entry, SOURCE_RECONFIGURE, log, subentry_id=sub_id)


async def test_reconfigure_changes_data_and_restarts_only_this_printer(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    other = "00M00A000000009"
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[printer_sub(), printer_sub(other, "Zweiter")])
    [alt, nebenan] = netz.leser.instances
    sub_id = next(sid for sid, sub in entry.subentries.items() if sub.data["serial"] == S)

    result = await reconfigure(hass, entry, sub_id)
    assert result["step_id"] == "reconfigure"
    assert suggested(result, "host") == PRINTER_HOST
    assert suggested(result, "access_code") is None
    result = await configure(hass, result, {"host": " 192.168.1.99 ", "access_code": " neuercode "})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    # ohne die gemerkten Zertifikate gelesen, damit das neue gemerkt wird
    netz.lesen.assert_called_once_with("192.168.1.99", S, "neuercode")
    data = entry.subentries[sub_id].data
    assert (data["host"], data["access_code"], data["certs"]) == ("192.168.1.99", "neuercode", [NEUES_ZERT])
    assert data["serial"] == S and data["model"] == "X1C"
    assert entry.state is ConfigEntryState.LOADED
    assert len(netz.leser.instances) == 3
    neu = netz.leser.instances[2]
    assert alt.stopped and not nebenan.stopped
    assert (neu.ip, neu.code, neu.certs) == ("192.168.1.99", "neuercode", [NEUES_ZERT])


async def test_reconfigure_errors_lead_back(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[printer_sub()])
    sub_id = next(iter(entry.subentries))
    result = await reconfigure(hass, entry, sub_id)

    result = await configure(hass, result, {"host": "8.8.8.8", "access_code": CODE})
    assert result["errors"] == {"host": "invalid_host"}

    netz.lesen.side_effect = CodeFalsch()
    result = await configure(hass, result, {"host": "192.168.1.99", "access_code": "falsch"})
    assert result["step_id"] == "reconfigure" and result["errors"] == {"access_code": "wrong_code"}
    assert suggested(result, "host") == "192.168.1.99"
    assert entry.subentries[sub_id].data["access_code"] == PRINTER_CODE

    netz.lesen.side_effect = None
    result = await configure(hass, result, {"host": "192.168.1.99", "access_code": CODE})
    assert result["reason"] == "reconfigure_successful"


async def test_reconfigure_without_changes_still_restarts(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.lesen.return_value = {**lesung(), "certs": [PRINTER_CERT]}
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[printer_sub()])
    sub_id = next(iter(entry.subentries))
    result = await reconfigure(hass, entry, sub_id)
    result = await configure(hass, result, {"host": PRINTER_HOST, "access_code": PRINTER_CODE})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert len(netz.leser.instances) == 2 and netz.leser.instances[0].stopped


async def test_reconfigure_entry_not_loaded(hass: HomeAssistant, netz) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data(), unique_id=key_id(KEY), subentries_data=[printer_sub()], options={"local_bambu": False})
    entry.add_to_hass(hass)
    result = await reconfigure(hass, entry, next(iter(entry.subentries)))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "entry_not_loaded"


# Geheimnisse


async def test_secrets_stay_out_of_results_and_log(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    results: list = []
    entry, fake = await setup_lan(hass, aioclient_mock)
    # erst ein falscher Code, dann der Weg bis zum Eintrag
    netz.lesen.side_effect = CodeFalsch()
    result = await bis_details(hass, entry, log=results)
    result = await configure(hass, result, {"host": BETA["ip"], "access_code": "falsch123"}, results)
    assert result["errors"] == {"access_code": "wrong_code"}
    netz.lesen.side_effect = None
    result = await configure(hass, result, {"host": BETA["ip"], "access_code": CODE}, results)
    result = await configure(hass, result, {"name": "Kinderzimmer"}, results)
    result = await configure(hass, result, {"record": "yes"}, results)
    assert result["type"] is FlowResultType.CREATE_ENTRY

    # und ein Abbruch durch Spooly
    fake.register_error = (409, "cloud_active")
    netz.suche.return_value = [GEPRUEFT]
    result = await bis_ergebnis(hass, entry, GEPRUEFT, results)
    result = await configure(hass, result, {"name": "Werkstatt"}, results)
    assert result["reason"] == "cloud_active"

    def text(res) -> str:
        return json.dumps(
            {k: res.get(k) for k in ("description_placeholders", "errors", "reason", "title")}, default=str
        )

    for res in results:
        for secret in (CODE, "falsch123", "NEUESGEHEIMESZERTIFIKAT", "GEHEIMESZERTIFIKAT"):
            assert secret not in text(res)
        if res["type"] is FlowResultType.ABORT:
            for private in (BETA["ip"], GEPRUEFT["ip"], BETA["serial"], GEPRUEFT["serial"]):
                assert private not in text(res)
    for body in fake.registered:
        assert set(body) == {"serial", "name", "model", "firmware"}
        assert CODE not in json.dumps(body) and BETA["ip"] not in json.dumps(body)
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("custom_components"))
    for private in (CODE, "NEUESGEHEIMESZERTIFIKAT", BETA["ip"], GEPRUEFT["ip"], BETA["serial"], GEPRUEFT["serial"]):
        assert private not in ours


# Bambu-Konto: den Zugangscode holt Spooly

SERVER_CODE = "vonspooly1"


def code_ist_pflicht(result) -> bool:
    key = next(k for k in result["data_schema"].schema if str(k) == "access_code")
    return isinstance(key, vol.Required)


async def konto_bis_pick(hass, entry):
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "bambu"})
    assert result["step_id"] == "pick"
    return result


async def konto_bis_manuell(hass, entry):
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "bambu"})
    return await configure(hass, result, {"next_step_id": "manual"})


async def test_cloud_code_comes_from_spooly_without_form(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.suche.return_value = [GEPRUEFT]
    entry, fake = await setup_lan(
        hass, aioclient_mock, bambu_cloud=True, register_cloud=True, access_codes={GEPRUEFT["serial"]: SERVER_CODE}
    )
    result = await konto_bis_pick(hass, entry)
    # kein Formular für den Code: direkt gelesen, direkt das Ergebnis
    result = await configure(hass, result, {"printer": GEPRUEFT["serial"]})
    assert result["step_id"] == "result"
    netz.lesen.assert_called_once_with(GEPRUEFT["ip"], GEPRUEFT["serial"], SERVER_CODE)
    assert fake.access_code_requests == [GEPRUEFT["serial"]]

    result = await configure(hass, result, {"name": "Werkstatt"})
    # die Antwort mit cloud: true ist ein normaler Erfolg
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["access_code"] == SERVER_CODE and result["data"]["host"] == GEPRUEFT["ip"]
    assert result["data"]["cloud"] is True
    assert len(fake.registered) == 1


@pytest.mark.parametrize(
    "attrs",
    [
        {"access_codes": {}},
        {"access_code_error": (429, "rate_limited")},
        {"access_code_error": (503, "not_ready")},
        {"access_code_error": (403, "insufficient_scope")},
    ],
    ids=["unbekannt", "bremse", "nicht_bereit", "kein_recht"],
)
async def test_cloud_code_failure_shows_the_form(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, attrs: dict
) -> None:
    netz.suche.return_value = [GEPRUEFT]
    entry, fake = await setup_lan(
        hass, aioclient_mock, bambu_cloud=True, **{"access_codes": {GEPRUEFT["serial"]: SERVER_CODE}, **attrs}
    )
    result = await konto_bis_pick(hass, entry)
    result = await configure(hass, result, {"printer": GEPRUEFT["serial"]})
    assert result["step_id"] == "details" and not result.get("errors")
    assert suggested(result, "host") == GEPRUEFT["ip"]
    netz.lesen.assert_not_called()
    # mit Konto darf das Feld leer bleiben, ohne Code geht es dann aber nicht weiter
    assert not code_ist_pflicht(result)
    result = await configure(hass, result, {"host": GEPRUEFT["ip"]})
    assert result["step_id"] == "details" and result["errors"] == {"access_code": "code_missing"}
    result = await configure(hass, result, {"host": GEPRUEFT["ip"], "access_code": CODE})
    assert result["step_id"] == "result"
    netz.lesen.assert_called_once_with(GEPRUEFT["ip"], GEPRUEFT["serial"], CODE)


async def test_cloud_wrong_server_code_shows_form_with_wrong_code(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.suche.return_value = [GEPRUEFT]
    netz.lesen.side_effect = CodeFalsch()
    entry, _ = await setup_lan(hass, aioclient_mock, bambu_cloud=True, access_codes={GEPRUEFT["serial"]: SERVER_CODE})
    result = await konto_bis_pick(hass, entry)
    result = await configure(hass, result, {"printer": GEPRUEFT["serial"]})
    assert result["step_id"] == "details" and result["errors"] == {"access_code": "wrong_code"}
    assert suggested(result, "host") == GEPRUEFT["ip"] and suggested(result, "access_code") is None

    netz.lesen.side_effect = None
    result = await configure(hass, result, {"host": GEPRUEFT["ip"], "access_code": CODE})
    assert result["step_id"] == "result"


async def test_cloud_pick_with_other_lan_ip_shows_the_form_and_drops_the_code(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.suche.return_value = [GEPRUEFT]
    entry, fake = await setup_lan(
        hass,
        aioclient_mock,
        bambu_cloud=True,
        access_codes={GEPRUEFT["serial"]: SERVER_CODE},
        lan_ips={GEPRUEFT["serial"]: "192.168.1.99"},
    )
    result = await konto_bis_pick(hass, entry)
    result = await configure(hass, result, {"printer": GEPRUEFT["serial"]})
    # der Drucker meldet eine andere Adresse: der Code geht nicht dorthin, das Feld bleibt leer
    assert result["step_id"] == "details" and suggested(result, "access_code") is None
    netz.lesen.assert_not_called()
    # auch mit leerem Feld holt der Dialog den Code nicht an die fremde Adresse
    result = await configure(hass, result, {"host": GEPRUEFT["ip"]})
    assert result["step_id"] == "details" and result["errors"] == {"access_code": "code_missing"}
    netz.lesen.assert_not_called()


async def test_cloud_pick_with_matching_lan_ip_reads_at_once(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.suche.return_value = [GEPRUEFT]
    entry, _ = await setup_lan(
        hass,
        aioclient_mock,
        bambu_cloud=True,
        access_codes={GEPRUEFT["serial"]: SERVER_CODE},
        lan_ips={GEPRUEFT["serial"]: GEPRUEFT["ip"]},
    )
    result = await konto_bis_pick(hass, entry)
    result = await configure(hass, result, {"printer": GEPRUEFT["serial"]})
    assert result["step_id"] == "result"
    netz.lesen.assert_called_once_with(GEPRUEFT["ip"], GEPRUEFT["serial"], SERVER_CODE)


async def test_old_server_keeps_todays_flow_without_lookup(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.suche.return_value = [GEPRUEFT]
    # ein älterer Server meldet bambu.cloud nicht, dann fragt die Integration auch nie nach dem Code
    entry, fake = await setup_lan(hass, aioclient_mock, access_codes={GEPRUEFT["serial"]: SERVER_CODE})
    result = await konto_bis_pick(hass, entry)
    result = await configure(hass, result, {"printer": GEPRUEFT["serial"]})
    assert result["step_id"] == "details"
    assert code_ist_pflicht(result)
    assert fake.access_code_requests == []
    netz.lesen.assert_not_called()
    result = await configure(hass, result, {"host": GEPRUEFT["ip"], "access_code": CODE})
    assert result["step_id"] == "result"
    netz.lesen.assert_called_once_with(GEPRUEFT["ip"], GEPRUEFT["serial"], CODE)
    assert fake.access_code_requests == []


async def test_cloud_manual_entry_with_empty_code_asks_spooly(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.suche.return_value = []
    entry, fake = await setup_lan(hass, aioclient_mock, bambu_cloud=True, access_codes={S: SERVER_CODE})
    result = await konto_bis_manuell(hass, entry)
    assert result["step_id"] == "manual" and not code_ist_pflicht(result)

    # Spooly kennt diese Seriennummer nicht: der Code wird verlangt
    result = await configure(hass, result, {"host": "192.168.1.70", "serial": GEPRUEFT["serial"]})
    assert result["step_id"] == "manual" and result["errors"] == {"access_code": "code_missing"}
    netz.lesen.assert_not_called()

    result = await configure(hass, result, {"host": "192.168.1.70", "serial": S})
    assert result["step_id"] == "result"
    netz.lesen.assert_called_once_with("192.168.1.70", S, SERVER_CODE)
    assert fake.access_code_requests == [GEPRUEFT["serial"], S]
    result = await configure(hass, result, {"name": "Keller"})
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["data"]["access_code"] == SERVER_CODE


async def test_cloud_manual_entry_with_typed_code_does_not_ask_spooly(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.suche.return_value = []
    entry, fake = await setup_lan(hass, aioclient_mock, bambu_cloud=True, access_codes={S: SERVER_CODE})
    result = await konto_bis_manuell(hass, entry)
    result = await configure(hass, result, {"host": "192.168.1.70", "serial": S, "access_code": CODE})
    netz.lesen.assert_called_once_with("192.168.1.70", S, CODE)
    assert fake.access_code_requests == []


async def test_cloud_reconfigure_with_empty_code_asks_spooly(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, fake = await setup_lan(
        hass, aioclient_mock, subs=[printer_sub()], bambu_cloud=True, access_codes={S: SERVER_CODE}
    )
    sub_id = next(iter(entry.subentries))
    result = await reconfigure(hass, entry, sub_id)
    assert result["step_id"] == "reconfigure" and not code_ist_pflicht(result)
    result = await configure(hass, result, {"host": "192.168.1.99"})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    netz.lesen.assert_called_once_with("192.168.1.99", S, SERVER_CODE)
    assert entry.subentries[sub_id].data["access_code"] == SERVER_CODE
    assert fake.access_code_requests == [S]


async def test_reconfigure_without_cloud_still_needs_the_code(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[printer_sub()])
    result = await reconfigure(hass, entry, next(iter(entry.subentries)))
    assert code_ist_pflicht(result)


async def test_cloud_active_conflict_stays_already_connected(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    # Schalter am Server aus: der Code kommt zwar, die Anmeldung wird aber weiter mit 409 abgelehnt
    netz.suche.return_value = [GEPRUEFT]
    entry, _ = await setup_lan(
        hass,
        aioclient_mock,
        bambu_cloud=True,
        access_codes={GEPRUEFT["serial"]: SERVER_CODE},
        register_error=(409, "cloud_active"),
    )
    result = await konto_bis_pick(hass, entry)
    result = await configure(hass, result, {"printer": GEPRUEFT["serial"]})
    result = await configure(hass, result, {"name": "Werkstatt"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "cloud_active"
    assert not entry.subentries


async def test_server_code_stays_out_of_results_and_log(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    netz.suche.return_value = [GEPRUEFT]
    results: list = []
    entry, fake = await setup_lan(
        hass, aioclient_mock, bambu_cloud=True, register_cloud=True, access_codes={GEPRUEFT["serial"]: SERVER_CODE}
    )
    result = await start(hass, entry, log=results)
    result = await configure(hass, result, {"vendor": "bambu"}, results)
    result = await configure(hass, result, {"printer": GEPRUEFT["serial"]}, results)
    result = await configure(hass, result, {"name": "Werkstatt"}, results)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    for res in results:
        text = json.dumps({k: res.get(k) for k in ("description_placeholders", "errors", "reason", "title")}, default=str)
        assert SERVER_CODE not in text
    for body in fake.registered:
        assert SERVER_CODE not in json.dumps(body)
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("custom_components"))
    assert SERVER_CODE not in ours


# Texte


def flat(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            yield from flat(value, f"{path}.{key}" if path else key)
    else:
        yield path, node


def test_language_files_have_the_same_keys() -> None:
    en = json.loads((COMPONENT / "translations" / "en.json").read_text(encoding="utf-8"))
    de = json.loads((COMPONENT / "translations" / "de.json").read_text(encoding="utf-8"))
    assert en == STRINGS
    assert {k for k, _ in flat(de)} == {k for k, _ in flat(STRINGS)}
    # gleiche Platzhalter, sonst verwirft Home Assistant den Text
    en_text, de_text = dict(flat(STRINGS)), dict(flat(de))
    for key, text in en_text.items():
        assert set(re.findall(r"{(\w+)}", text)) == set(re.findall(r"{(\w+)}", de_text[key])), key


def test_texts_have_no_dashes_and_no_double_braces() -> None:
    for name in ("strings.json", "translations/de.json"):
        text = (COMPONENT / name).read_text(encoding="utf-8")
        assert "—" not in text and "–" not in text
        assert "{{" not in text


def test_every_key_used_in_code_has_a_text() -> None:
    flow = (COMPONENT / "drucker_flow.py").read_text(encoding="utf-8")
    klipper = (COMPONENT / "drucker_flow_klipper.py").read_text(encoding="utf-8")
    creality = (COMPONENT / "drucker_flow_creality.py").read_text(encoding="utf-8")
    prusa = (COMPONENT / "drucker_flow_prusa.py").read_text(encoding="utf-8")
    repairs = (COMPONENT / "repairs.py").read_text(encoding="utf-8")
    config = (COMPONENT / "config_flow.py").read_text(encoding="utf-8")
    printer = PRINTER_STRINGS

    reasons = set(re.findall(r'reason="(\w+)"', flow))
    # anmelden() gibt seine Gründe als Text zurück
    reasons |= set(re.findall(r'return "(\w+)"', flow[flow.index("async def anmelden") : flow.index("class PrinterSubentryFlow")]))
    reasons |= {"cloud_active", "printer_limit"}
    assert reasons - {"cannot_connect"} <= set(printer["abort"]), reasons
    assert {"cannot_connect"} <= set(printer["abort"])
    issue = STRINGS["issues"]["printer_removed"]["fix_flow"]
    assert reasons - {"already_configured"} <= set(issue["abort"])

    errors = set(re.findall(r'(?:fehler\[\w+\] = |\{(?:CONF_\w+|"base"): )"(\w+)"', flow))
    errors |= set(re.findall(r'\{"base": "(\w+)"\}', flow))
    # "unknown" ist nur die Marke für den Abbruch, kein Formularfehler
    assert errors - {"unknown"} <= set(printer["error"]), errors
    assert {"wrong_code", "cannot_reach", "no_data", "invalid_host", "invalid_serial", "invalid_name", "cannot_connect"} <= errors

    assert set(re.findall(r'progress_action="(\w+)"', flow + klipper + creality + prusa)) == set(printer["progress"])

    for step in re.findall(r"async def async_step_(\w+)", flow + klipper + creality + prusa):
        if step in (
            "search", "check", "unknown", "update", "klipper_search", "klipper_check", "klipper_update",
            "creality_check", "creality_update", "prusa_check", "prusa_update",
        ):
            continue  # Fortschritt, Abbruch oder ohne Anzeige
        assert step in printer["step"], step
    assert set(re.findall(r'menu_options=\["(\w+)", "(\w+)"\]', repairs)[0]) == set(issue["step"]["init"]["menu_options"])

    options = STRINGS["options"]
    for step in re.findall(r"async def async_step_(\w+)", config[config.index("class SpoolyOptionsFlow") : config.index("class SpoolyConfigFlow")]):
        assert step in options["step"] or step in options["step"]["init"]["menu_options"], step
    for reason in re.findall(r'reason="(\w+)"', config[config.index("class SpoolyOptionsFlow") : config.index("class SpoolyConfigFlow")]):
        assert reason in options["abort"], reason
    assert set(options["step"]["init"]["menu_options"]) == {"settings", "stop_recording", "send_diagnostics"}
    # Wörter stehen nur in den Übersetzungen, nie in Platzhaltern: das Auswahlfeld "word" gibt es nicht mehr
    assert "word" not in STRINGS["selector"]
    assert set(STRINGS["selector"]["pick"]["options"]) == {"manual"}
    assert "klipper_none_found" in printer["error"]
    for text in (flow, klipper, creality, prusa):
        assert "_worte" not in text and "async_get_translations" not in text
    # ein Abbruch ist rot gemeint: jeder Grund beginnt mit dem Ergebnis, nur der Erfolg nicht.
    # Ausnahme cloud_active: der Drucker läuft schon über das Bambu-Konto, das ist kein Fehler
    for name, grund in (("abort", printer["abort"]), ("fix_flow", issue["abort"])):
        for key, text in grund.items():
            if key == "cloud_active":
                assert text.startswith("**Already connected.** "), (name, key)
                continue
            assert text.startswith(("**Not added.** ", "**That did not work.** ")), (name, key)
    assert printer["create_entry"]["default"].startswith("**Added.** ")
