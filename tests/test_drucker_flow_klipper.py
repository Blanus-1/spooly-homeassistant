"""Klipper-Drucker hinzufügen, neu verbinden und wieder anmelden: der Dialog als Unter-Eintrag-Ablauf."""

import json
import logging
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from zeroconf import ServiceStateChange

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.lokal import klipper_suche

from .common import KLIPPER_API_KEY, KLIPPER_HOST, KLIPPER_KEY as K, FakeMoonraker, klipper_sub, setup_lan
from .test_drucker import conn, sub_id
from .test_drucker_flow import (
    COMPONENT,
    FLOW,
    PRINTER_STRINGS,
    STRINGS,
    configure,
    echt,
    options_of,
    reconfigure,
    start,
    suggested,
    translation_key_of,
)
from .test_klipper_drucker import setup as setup_klipper
from .test_repairs import check_abort, issue_of, open_fix

SUCHE = "custom_components.spooly.lokal.klipper_suche.suche"
INSTANZ = "custom_components.spooly.drucker_flow_klipper.async_get_async_instance"
VERTRAG = json.loads((Path(__file__).parent / "fixtures" / "ha_klipper_vertrag.json").read_text(encoding="utf-8"))
U1 = VERTRAG["faelle"]["u1_mehrfarb"]
FIRMWARE = U1["anmelden"]["firmware"]
API_KEY = "mein-moonraker-key"
FUND = {"name": "snapmaker-u1", "host": KLIPPER_HOST, "port": 7125}
ANDERER = {"name": "voron", "host": "192.168.1.62", "port": 7125}


def caps(bambu: bool = True, klipper: bool = True, geprueft: tuple = ()) -> dict:
    vendors = {}
    if bambu:
        vendors["bambu"] = {"enabled": True, "verified_models": ["X1C", "P1S"]}
    if klipper:
        vendors["klipper"] = {"enabled": True, "verified_models": list(geprueft)}
    return {"vendors": vendors}


@pytest.fixture
def netz(aioclient_mock: AiohttpClientMocker):
    """Moonraker ist eine Attrappe, die Suche im Netz ersetzt ein Patch."""
    moon = FakeMoonraker(aioclient_mock, U1)
    suche = AsyncMock(name="suche", return_value=[FUND])
    instanz = AsyncMock(return_value=SimpleNamespace(zeroconf=object()))
    with patch(SUCHE, suche), patch(INSTANZ, instanz):
        yield SimpleNamespace(moon=moon, suche=suche)


async def bis_formular(hass: HomeAssistant, entry, log=None):
    """Hersteller wählen, den Fund wählen: das Formular mit Adresse, Port und API-Key."""
    result = await start(hass, entry, log=log)
    result = await configure(hass, result, {"vendor": "klipper"}, log)
    assert result["step_id"] == "klipper_pick"
    result = await configure(hass, result, {"printer": "0"}, log)
    assert result["step_id"] == "klipper_manual"
    return result


async def bis_ergebnis(hass: HomeAssistant, entry, log=None, api_key: str | None = API_KEY):
    result = await bis_formular(hass, entry, log)
    angaben = {"host": KLIPPER_HOST, "port": 7125, **({"api_key": api_key} if api_key else {})}
    result = await configure(hass, result, angaben, log)
    assert result["step_id"] == "klipper_result"
    return result


# Hersteller


@pytest.mark.parametrize(
    "capabilities",
    [
        {"vendors": {"bambu": {"enabled": True, "verified_models": ["X1C", "P1S"]}}},
        {
            "vendors": {
                "bambu": {"enabled": True, "verified_models": ["X1C", "P1S"]},
                "klipper": {"enabled": False, "verified_models": []},
            }
        },
    ],
    ids=["server_ohne_klipper", "klipper_aus"],
)
async def test_only_bambu_enabled_shows_only_bambu(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, capabilities: dict
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=capabilities)
    result = await start(hass, entry)
    assert result["step_id"] == "user"
    assert options_of(result, "vendor") == ["bambu"]
    assert result["description_placeholders"] == {"models": "X1C, P1S"}
    netz.suche.assert_not_called()


async def test_only_klipper_enabled(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps(bambu=False))
    result = await start(hass, entry)
    # kein Modell geprüft: der Text sagt, dass alles Beta ist
    assert result["step_id"] == "user_beta"
    assert options_of(result, "vendor") == ["klipper"]
    result = await configure(hass, result, {"vendor": "klipper"})
    assert result["step_id"] == "klipper_pick"
    netz.suche.assert_awaited_once()


async def test_both_enabled_each_leads_to_its_search(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps(geprueft=("Snapmaker U1",)))
    result = await start(hass, entry)
    assert result["step_id"] == "user"
    assert options_of(result, "vendor") == ["bambu", "klipper"]
    assert result["description_placeholders"] == {"models": "X1C, P1S, Snapmaker U1"}

    result = await configure(hass, result, {"vendor": "klipper"})
    assert result["step_id"] == "klipper_pick"

    with patch(f"{FLOW}.suche", echt(MagicMock(return_value=[]))):
        result = await start(hass, entry)
        result = await configure(hass, result, {"vendor": "bambu"})
    assert result["step_id"] == "none_found"


async def test_nothing_enabled(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities={"vendors": {"klipper": {"enabled": False}}})
    result = await start(hass, entry)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "not_enabled"


# Der Weg bis zum Eintrag


async def test_found_printer_way_to_subentry(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps())
    coordinator = entry.runtime_data

    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "klipper"})
    assert result["step_id"] == "klipper_pick"
    assert result["description_placeholders"] == {"count": "1"}
    assert options_of(result, "printer") == [
        {"value": "0", "label": f"snapmaker-u1 ({KLIPPER_HOST}:7125)"},
        {"value": "manual", "label": "manual"},
    ]
    # "manual" übersetzt das Frontend in der Sprache des Nutzers, nicht der Server
    assert translation_key_of(result, "printer") == "pick"
    result = await configure(hass, result, {"printer": "0"})

    # Host und Port kommen aus dem Fund, ohne Hinweis
    assert result["step_id"] == "klipper_manual"
    assert not result.get("description_placeholders") and not result.get("errors")
    assert suggested(result, "host") == KLIPPER_HOST and suggested(result, "port") == 7125
    assert suggested(result, "api_key") is None
    result = await configure(hass, result, {"host": f" {KLIPPER_HOST} ", "port": 7125, "api_key": f" {API_KEY} "})
    assert netz.moon.paths == ["/printer/info", "/printer/objects/list", "/printer/objects/query"]
    assert set(netz.moon.keys) == {API_KEY}

    assert result["step_id"] == "klipper_result"
    assert result["description_placeholders"] == {
        "model": "Snapmaker U1",
        "firmware": FIRMWARE,
        "heads": "4",
    }
    # der Name der Suche ist die Vorbelegung
    assert suggested(result, "name") == "snapmaker-u1"
    result = await configure(hass, result, {"name": "  Kinderzimmer "})

    assert result["step_id"] == "klipper_record"
    assert result["description_placeholders"] == {"model": "Snapmaker U1"}
    # ohne Antwort geht es nicht weiter, und es gibt keine Vorauswahl
    assert suggested(result, "record") is None
    with pytest.raises(InvalidData):
        await hass.config_entries.subentries.async_configure(result["flow_id"], {})
    result = await configure(hass, result, {"record": "yes"})

    assert result["type"] is FlowResultType.CREATE_ENTRY
    key = result["data"]["key"]
    assert re.fullmatch(r"[0-9a-f]{32}", key)
    assert result["title"] == "Kinderzimmer" and result["unique_id"] == key
    assert result["description_placeholders"] == {"name": "Kinderzimmer"}
    assert result["data"] == {
        "vendor": "klipper",
        "key": key,
        "host": KLIPPER_HOST,
        "port": 7125,
        "api_key": API_KEY,
        "model": "Snapmaker U1",
        "hostname": "snapmaker-u1",
        "record_prints": 3,
    }
    assert fake.klipper_registered[0] == {"key": key, "name": "Kinderzimmer", "hostname": "snapmaker-u1", "firmware": FIRMWARE}
    # kein Neuladen: derselbe Coordinator, der Drucker liest schon
    assert entry.state is ConfigEntryState.LOADED and entry.runtime_data is coordinator
    await hass.async_block_till_done()
    assert conn(hass, entry, key).state == "reading"


async def test_verified_model_skips_recording(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps(geprueft=("Snapmaker U1",)))
    result = await bis_ergebnis(hass, entry, api_key=None)
    assert "status" not in result["description_placeholders"]
    result = await configure(hass, result, {"name": "U1 Werkstatt"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # ohne API-Key steht keiner im Eintrag
    assert "api_key" not in result["data"] and result["data"]["record_prints"] == 0
    assert set(netz.moon.keys) == {None}
    assert fake.klipper_registered[0]["name"] == "U1 Werkstatt"


async def test_record_answer_no(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "Kinderzimmer"})
    result = await configure(hass, result, {"record": "no"})
    assert result["data"]["record_prints"] == 0


async def test_hostname_that_is_an_address_never_goes_out(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.moon.antworten["/printer/info"]["result"]["hostname"] = KLIPPER_HOST
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps(geprueft=("Klipper",)))
    result = await bis_ergebnis(hass, entry)
    # ohne Hostnamen rät Spooly das Modell nur aus der Firmware
    assert result["description_placeholders"]["model"] == "Klipper"
    result = await configure(hass, result, {"name": "Nebenan"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "hostname" not in fake.klipper_registered[0] and "hostname" not in result["data"]


# Suche


async def test_nothing_found_goes_to_the_form_with_a_hint(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.suche.return_value = []
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps(geprueft=("Snapmaker U1",)))
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "klipper"})
    assert result["step_id"] == "klipper_manual"
    assert result["errors"] == {"base": "klipper_none_found"}
    assert not result.get("description_placeholders")
    assert suggested(result, "host") == "" and suggested(result, "port") == 7125

    # von Hand, mit API-Key, Adresse mit Leerzeichen
    result = await configure(hass, result, {"host": f" {KLIPPER_HOST} ", "port": 7125, "api_key": API_KEY})
    assert result["step_id"] == "klipper_result"
    assert suggested(result, "name") == "Snapmaker U1"
    result = await configure(hass, result, {"name": "Von Hand"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["host"] == KLIPPER_HOST and result["data"]["api_key"] == API_KEY


async def test_search_failure_means_nothing_found(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.suche.side_effect = OSError("kein Netz")
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "klipper"})
    assert result["step_id"] == "klipper_manual"
    assert result["errors"] == {"base": "klipper_none_found"}


async def test_enter_address_yourself_from_the_list(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "klipper"})
    result = await configure(hass, result, {"printer": "manual"})
    # es gab Funde, darum kein Hinweis und nichts vorbelegt
    assert result["step_id"] == "klipper_manual" and not result.get("errors")
    assert suggested(result, "host") == ""


async def test_existing_printer_not_in_list(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.suche.return_value = [FUND, ANDERER]
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[klipper_sub()], capabilities=caps())
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "klipper"})
    assert options_of(result, "printer") == [
        {"value": "0", "label": "voron (192.168.1.62:7125)"},
        {"value": "manual", "label": "manual"},
    ]
    assert result["description_placeholders"] == {"count": "1"}
    result = await configure(hass, result, {"printer": "0"})
    assert suggested(result, "host") == "192.168.1.62"


async def test_only_existing_printer_found(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[klipper_sub()], capabilities=caps())
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "klipper"})
    assert result["step_id"] == "klipper_manual" and result["errors"] == {"base": "klipper_none_found"}


async def test_same_host_and_port_is_already_configured(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.suche.return_value = []
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[klipper_sub()], capabilities=caps())
    gelesen = len(netz.moon.paths)
    result = await start(hass, entry)
    result = await configure(hass, result, {"vendor": "klipper"})
    result = await configure(hass, result, {"host": KLIPPER_HOST, "port": 7125})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert len(netz.moon.paths) == gelesen


# Fehler beim Lesen


@pytest.mark.parametrize(
    ("feld", "wert", "erwartet"),
    [
        ("exc", aiohttp.ClientError("weg"), {"host": "cannot_reach"}),
        ("exc", TimeoutError(), {"host": "cannot_reach"}),
        ("status", 401, {"api_key": "wrong_key"}),
        ("status", 403, {"api_key": "wrong_key"}),
        ("status", 404, {"base": "klipper_no_data"}),
    ],
)
async def test_read_errors_lead_back_and_recover(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, feld: str, wert, erwartet: dict
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    setattr(netz.moon, feld, wert)
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, {"host": KLIPPER_HOST, "port": 7125, "api_key": "falsch123"})
    assert result["step_id"] == "klipper_manual"
    assert result["errors"] == erwartet
    # Adresse und Port bleiben stehen, der Key nie, und der Hinweis kommt nicht wieder
    assert suggested(result, "host") == KLIPPER_HOST and suggested(result, "port") == 7125
    assert suggested(result, "api_key") is None
    assert not result.get("description_placeholders")

    setattr(netz.moon, feld, None)
    result = await configure(hass, result, {"host": KLIPPER_HOST, "port": 7125, "api_key": API_KEY})
    assert result["step_id"] == "klipper_result"
    assert not result.get("errors")


@pytest.mark.parametrize(
    ("pfad", "antwort"),
    [
        ("/printer/objects/list", {"result": {"objects": ["heater_bed", "fan"]}}),
        ("/printer/objects/list", {"result": "kaputt"}),
        ("/printer/info", {"result": "kaputt"}),
        ("/printer/objects/query", {"result": "kaputt"}),
    ],
    ids=["ohne_extruder", "liste_kaputt", "info_kaputt", "abfrage_kaputt"],
)
async def test_unusable_answer_is_no_data(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, pfad: str, antwort: dict
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    netz.moon.antworten[pfad] = antwort
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, {"host": KLIPPER_HOST, "port": 7125})
    assert result["step_id"] == "klipper_manual" and result["errors"] == {"base": "klipper_no_data"}


async def test_invalid_host_is_not_read(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_formular(hass, entry)
    # keine Adresse im Heimnetz
    result = await configure(hass, result, {"host": "8.8.8.8", "port": 7125, "api_key": API_KEY})
    assert result["errors"] == {"host": "invalid_host"}
    assert suggested(result, "host") == "8.8.8.8"
    assert netz.moon.paths == []


async def test_invalid_name(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "x" * 81})
    assert result["step_id"] == "klipper_result" and result["errors"] == {"name": "invalid_name"}
    assert suggested(result, "name") == "x" * 81


async def test_unexpected_read_error_aborts_without_details(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, caplog: pytest.LogCaptureFixture
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    netz.moon.exc = RuntimeError(f"kaputt bei {KLIPPER_HOST} mit {API_KEY}")
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, {"host": KLIPPER_HOST, "port": 7125, "api_key": API_KEY})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "unknown"
    assert KLIPPER_HOST not in caplog.text and API_KEY not in caplog.text


# Spooly lehnt ab


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ((409, "bridge_active"), "bridge_active"),
        ((409, "cloud_active"), "klipper_cloud_active"),
        ((409, "printer_limit"), "printer_limit"),
        ((403, "api_disabled"), "not_enabled"),
        ((500, "boom"), "unknown"),
    ],
)
@pytest.mark.parametrize("geprueft", [(), ("Snapmaker U1",)], ids=["beta", "geprueft"])
async def test_register_aborts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, geprueft: tuple, error: tuple, reason: str
) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps(geprueft=geprueft), register_error=error)
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "Nebenan"})
    if result["type"] is FlowResultType.FORM:
        result = await configure(hass, result, {"record": "no"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == reason
    assert result["description_placeholders"] == {"name": "Nebenan"}
    assert not entry.subentries


@pytest.mark.parametrize("geprueft", [(), ("Snapmaker U1",)], ids=["beta", "geprueft"])
async def test_register_connection_error_allows_second_try(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, geprueft: tuple
) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps(geprueft=geprueft), register_error=(503, "busy"))
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "Nebenan"})
    beta = not geprueft
    if beta:
        result = await configure(hass, result, {"record": "yes"})
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == ("klipper_record" if beta else "klipper_result")
    assert result["errors"] == {"base": "cannot_connect"}
    assert not entry.subentries

    fake.register_error = None
    result = await configure(hass, result, {"record": "yes"} if beta else {"name": "Nebenan"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # beide Versuche mit demselben Schlüssel
    [erster, zweiter] = fake.klipper_registered[:2]
    assert erster["key"] == zweiter["key"] == result["data"]["key"]
    assert len(entry.subentries) == 1


async def test_reauth_needed_starts_reauth(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(
        hass, aioclient_mock, capabilities=caps(geprueft=("Snapmaker U1",)), register_error=(403, "insufficient_scope")
    )
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "Nebenan"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_needed"
    assert not entry.subentries


# Geheimnisse


async def test_secrets_stay_out_of_results_and_log(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    results: list = []
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps(), register_error=(409, "bridge_active"))
    # erst ein falscher Key, dann ein Abbruch durch Spooly, dann der Weg bis zum Eintrag
    netz.moon.status = 401
    result = await bis_formular(hass, entry, results)
    result = await configure(hass, result, {"host": KLIPPER_HOST, "port": 7125, "api_key": "falsch123"}, results)
    assert result["errors"] == {"api_key": "wrong_key"}
    netz.moon.status = None
    result = await configure(hass, result, {"host": KLIPPER_HOST, "port": 7125, "api_key": API_KEY}, results)
    result = await configure(hass, result, {"name": "Kinderzimmer"}, results)
    result = await configure(hass, result, {"record": "yes"}, results)
    assert result["reason"] == "bridge_active"

    fake.register_error = None
    result = await bis_ergebnis(hass, entry, results)
    result = await configure(hass, result, {"name": "Kinderzimmer"}, results)
    result = await configure(hass, result, {"record": "yes"}, results)
    assert result["type"] is FlowResultType.CREATE_ENTRY

    def text(res) -> str:
        return json.dumps({k: res.get(k) for k in ("description_placeholders", "errors", "reason", "title")}, default=str)

    for res in results:
        assert API_KEY not in text(res) and "falsch123" not in text(res)
        if res["type"] is FlowResultType.ABORT:
            assert KLIPPER_HOST not in text(res)
    for body in fake.klipper_registered:
        assert set(body) <= {"key", "name", "hostname", "firmware"}
        assert API_KEY not in json.dumps(body) and KLIPPER_HOST not in json.dumps(body)
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("custom_components"))
    for private in (API_KEY, "falsch123", KLIPPER_HOST):
        assert private not in ours


# Neu verbinden


async def test_reconfigure_changes_address_and_key(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    # derselbe Moonraker antwortet auch unter einer zweiten Adresse
    aioclient_mock.get(re.compile(r"http://192\.168\.1\.61:7125/"), side_effect=netz.moon._handle)
    netz.moon.status = 401
    entry, fake = await setup_lan(hass, aioclient_mock, subs=[klipper_sub()], capabilities=caps())
    sid = sub_id(entry)
    assert conn(hass, entry, K).state == "wrong_key"
    netz.moon.status = None

    result = await reconfigure(hass, entry, sid)
    assert result["step_id"] == "klipper_reconfigure"
    assert suggested(result, "host") == KLIPPER_HOST and suggested(result, "port") == 7125
    assert suggested(result, "api_key") is None

    result = await configure(hass, result, {"host": "8.8.8.8", "port": 7125})
    assert result["errors"] == {"host": "invalid_host"}

    netz.moon.status = 403
    result = await configure(hass, result, {"host": "192.168.1.61", "port": 7125, "api_key": "falsch"})
    assert result["step_id"] == "klipper_reconfigure" and result["errors"] == {"api_key": "wrong_key"}
    assert suggested(result, "host") == "192.168.1.61"
    assert entry.subentries[sid].data["host"] == KLIPPER_HOST
    assert entry.subentries[sid].data["api_key"] == KLIPPER_API_KEY

    netz.moon.status = None
    result = await configure(hass, result, {"host": " 192.168.1.61 ", "port": 7125, "api_key": " neuer-key "})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    sub = entry.subentries[sid]
    assert (sub.data["host"], sub.data["port"], sub.data["api_key"]) == ("192.168.1.61", 7125, "neuer-key")
    # Schlüssel, Name und Mitschnitt bleiben
    assert (sub.data["key"], sub.title, sub.data["record_prints"]) == (K, "Snapmaker U1", 0)
    assert entry.state is ConfigEntryState.LOADED
    # der Drucker liest wieder, mit dem neuen Key
    assert conn(hass, entry, K).state == "reading"
    assert netz.moon.keys[-1] == "neuer-key"
    # angemeldet hat sich erst der Neustart
    assert [body["key"] for body in fake.klipper_registered] == [K]


async def test_reconfigure_empty_key_keeps_the_old_one(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    aioclient_mock.get(re.compile(r"http://192\.168\.1\.61:7125/"), side_effect=netz.moon._handle)
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[klipper_sub()], capabilities=caps())
    sid = sub_id(entry)
    result = await reconfigure(hass, entry, sid)
    result = await configure(hass, result, {"host": "192.168.1.61", "port": 7125})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert entry.subentries[sid].data["host"] == "192.168.1.61"
    assert entry.subentries[sid].data["api_key"] == KLIPPER_API_KEY
    assert set(netz.moon.keys) == {KLIPPER_API_KEY}


async def test_reconfigure_without_changes_still_restarts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.moon.status = 401
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[klipper_sub()], capabilities=caps())
    assert conn(hass, entry, K).state == "wrong_key"
    # derselbe Key, der Drucker nimmt ihn jetzt an
    netz.moon.status = None
    result = await reconfigure(hass, entry, sub_id(entry))
    result = await configure(hass, result, {"host": KLIPPER_HOST, "port": 7125, "api_key": KLIPPER_API_KEY})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert conn(hass, entry, K).state == "reading"


# Wieder anmelden (Reparatur)


async def test_readd_registers_again_and_restarts(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    assert await async_setup_component(hass, "repairs", {})
    entry, fake, _ = await setup_klipper(hass, aioclient_mock, state_error=(404, "not_found", {}))
    sid = sub_id(entry)
    fake.state_error = None
    manager, result = await open_fix(hass, sid)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    # die zweite Anmeldung ist die des Dialogs, Hostname und Firmware meldet danach der Neustart
    assert fake.klipper_registered[1] == {"key": K, "name": "Snapmaker U1"}
    assert len(fake.klipper_registered) == 3
    assert issue_of(hass, sid) is None
    assert conn(hass, entry, K).state == "reading"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ((409, "bridge_active"), "bridge_active"),
        ((409, "cloud_active"), "klipper_cloud_active"),
        ((409, "printer_limit"), "printer_limit"),
        ((403, "api_disabled"), "not_enabled"),
        ((503, "busy"), "cannot_connect"),
        ((500, "boom"), "unknown"),
    ],
)
async def test_readd_failure_aborts_and_keeps_issue(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, error: tuple, reason: str
) -> None:
    assert await async_setup_component(hass, "repairs", {})
    entry, fake, moon = await setup_klipper(hass, aioclient_mock, state_error=(404, "not_found", {}))
    sid = sub_id(entry)
    fake.register_error = error
    gelesen = len(moon.paths)
    manager, result = await open_fix(hass, sid)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})

    check_abort(result, reason)
    assert result["description_placeholders"] == {"name": "Snapmaker U1"}
    assert issue_of(hass, sid) is not None
    # kein Neustart: der Drucker hat nichts neu gelesen
    assert len(moon.paths) == gelesen and len(fake.klipper_registered) == 2


# Suche im Netz


EREIGNISSE = [
    ("voron." + klipper_suche.DIENST, ServiceStateChange.Added),
    ("u1." + klipper_suche.DIENST, ServiceStateChange.Updated),
    ("doppelt." + klipper_suche.DIENST, ServiceStateChange.Added),
    ("weg." + klipper_suche.DIENST, ServiceStateChange.Removed),
    ("fern." + klipper_suche.DIENST, ServiceStateChange.Added),
    ("ohneport." + klipper_suche.DIENST, ServiceStateChange.Added),
    ("stumm." + klipper_suche.DIENST, ServiceStateChange.Added),
]
# Dienstname zu (Adressen, Port)
DIENSTE = {
    "voron": (["192.168.1.62"], 7125),
    "u1": (["8.8.8.8", "192.168.1.60"], 7125),
    "doppelt": (["192.168.1.62"], 7125),
    "weg": (["192.168.1.99"], 7125),
    "fern": (["8.8.4.4"], 7125),
    "ohneport": (["192.168.1.70"], 0),
}


class FakeBrowser:
    def __init__(self, zc, typ, handlers) -> None:
        for name, wechsel in EREIGNISSE:
            handlers[0](zeroconf=zc, service_type=typ, name=name, state_change=wechsel)

    async def async_cancel(self) -> None:
        pass


class FakeInfo:
    def __init__(self, typ, name) -> None:
        self.name, self.port, self._adressen = name, None, []

    async def async_request(self, zc, timeout) -> bool:
        kurz = self.name.removesuffix("." + klipper_suche.DIENST)
        if kurz not in DIENSTE:
            raise OSError("keine Antwort")
        self._adressen, self.port = DIENSTE[kurz]
        return True

    def parsed_addresses(self, version) -> list[str]:
        return self._adressen


async def test_search_keeps_only_home_network_printers() -> None:
    with patch.multiple(klipper_suche, AsyncServiceBrowser=FakeBrowser, AsyncServiceInfo=FakeInfo):
        funde = await klipper_suche.suche(object(), dauer=0)
    # entfernte, fremde, doppelte und unvollständige Dienste fallen weg, die Reihenfolge bleibt
    assert funde == [
        {"name": "voron", "host": "192.168.1.62", "port": 7125},
        {"name": "u1", "host": "192.168.1.60", "port": 7125},
    ]


# Texte


def test_klipper_keys_used_in_code_have_a_text() -> None:
    klipper = (COMPONENT / "drucker_flow_klipper.py").read_text(encoding="utf-8")
    printer = PRINTER_STRINGS
    issue = STRINGS["issues"]["printer_removed"]["fix_flow"]

    reasons = set(re.findall(r'reason="(\w+)"', klipper))
    # anmelden_klipper() gibt seine Gründe als Text zurück
    reasons |= set(re.findall(r'return "(\w+)"', klipper[klipper.index("async def anmelden_klipper") : klipper.index("class KlipperSchritte")]))
    reasons |= {"bridge_active", "klipper_cloud_active", "printer_limit"}
    assert reasons <= set(printer["abort"]), reasons
    assert reasons - {"already_configured"} <= set(issue["abort"])

    errors = set(re.findall(r'(?:fehler\[\w+\] = |\{(?:CONF_\w+|"base"): )"(\w+)"', klipper))
    assert errors - {"unknown"} <= set(printer["error"]), errors
    assert {"wrong_key", "cannot_reach", "klipper_no_data", "invalid_host", "invalid_name"} <= errors

    for step in re.findall(r"async def async_step_(\w+)", klipper):
        if step in ("klipper_search", "klipper_check", "klipper_update"):
            continue  # Fortschritt oder ohne Anzeige
        assert step in printer["step"], step
    assert {"klipper", "bambu"} <= set(STRINGS["selector"]["vendor"]["options"])
    assert "klipper_none_found" in errors
    assert "manual" in STRINGS["selector"]["pick"]["options"]
