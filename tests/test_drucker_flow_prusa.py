"""Prusa-Drucker hinzufügen, neu verbinden und wieder anmelden: der Dialog als Unter-Eintrag-Ablauf."""

import json
import logging
from pathlib import Path
import re

import aiohttp
import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.const import PRUSA_MODELS

from .common import PRUSA_API_KEY, PRUSA_HOST, PRUSA_PASSWORT, FakePrusaLink, prusa_sub, setup_lan
from .test_drucker import conn
from .test_drucker_flow import STRINGS, configure, options_of, start, suggested

VERTRAG = json.loads((Path(__file__).parent / "fixtures" / "ha_prusa_vertrag.json").read_text(encoding="utf-8"))
XL = VERTRAG["faelle"]["xl_drei_werkzeuge"]
NEU = "192.168.1.81"
LESEN = ["/api/version", "/api/v1/info", "/api/v1/status"]
FORMULAR = {"host": PRUSA_HOST, "port": 80, "username": "maker", "password": PRUSA_PASSWORT, "model": "XL", "tools": 5}


def caps(bambu: bool = True, klipper: bool = False, creality: bool = False, prusa: bool = True, geprueft: tuple = ()) -> dict:
    vendors = {}
    if bambu:
        vendors["bambu"] = {"enabled": True, "verified_models": ["X1C", "P1S"]}
    if klipper:
        vendors["klipper"] = {"enabled": True, "verified_models": ["Snapmaker U1"]}
    if creality:
        vendors["creality"] = {"enabled": True, "verified_models": ["K2 Plus"]}
    if prusa:
        vendors["prusa"] = {"enabled": True, "verified_models": list(geprueft)}
    return {"vendors": vendors}


@pytest.fixture
def netz(aioclient_mock: AiohttpClientMocker) -> FakePrusaLink:
    """PrusaLink ist eine Attrappe, im Dialog und im Betrieb dieselbe."""
    fake = FakePrusaLink(aioclient_mock, XL)
    fake.auch_unter(NEU)
    return fake


async def bis_formular(hass: HomeAssistant, entry, log=None):
    """Hersteller wählen: das Formular mit Adresse, Zugang, Modell und Werkzeugen."""
    result = await start(hass, entry, log=log)
    result = await configure(hass, result, {"vendor": "prusa"}, log)
    assert result["step_id"] == "prusa_manual"
    return result


async def bis_ergebnis(hass: HomeAssistant, entry, log=None, **felder):
    result = await bis_formular(hass, entry, log)
    result = await configure(hass, result, {**FORMULAR, **felder}, log)
    assert result["step_id"] == "prusa_result"
    return result


# Hersteller


async def test_only_prusa_enabled(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps(bambu=False))
    result = await start(hass, entry)
    # kein Modell geprüft: der Text sagt, dass alles Beta ist
    assert result["step_id"] == "user_beta"
    assert options_of(result, "vendor") == ["prusa"]
    result = await configure(hass, result, {"vendor": "prusa"})
    # keine Suche im Netz: gleich zur Adresse
    assert result["step_id"] == "prusa_manual"
    assert netz.paths == []


async def test_all_four_enabled(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(
        hass, aioclient_mock, capabilities=caps(klipper=True, creality=True, geprueft=("Prusa XL",))
    )
    result = await start(hass, entry)
    assert result["step_id"] == "user"
    assert options_of(result, "vendor") == ["bambu", "klipper", "creality", "prusa"]
    assert result["description_placeholders"] == {"models": "X1C, P1S, Snapmaker U1, K2 Plus, Prusa XL"}
    assert STRINGS["selector"]["vendor"]["options"]["prusa"] == "Prusa (PrusaLink)"


@pytest.mark.parametrize(
    "capabilities",
    [caps(prusa=False), {"vendors": {"bambu": {"enabled": True, "verified_models": ["X1C", "P1S"]}}}],
    ids=["prusa_aus", "server_ohne_prusa"],
)
async def test_prusa_stays_hidden_when_the_server_does_not_enable_it(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, capabilities: dict
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=capabilities)
    result = await start(hass, entry)
    assert options_of(result, "vendor") == ["bambu"]


# Der Weg bis zum Eintrag


async def test_way_to_subentry_with_user_and_password(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps())
    coordinator = entry.runtime_data

    result = await bis_formular(hass, entry)
    # Port, Benutzer und Werkzeuge sind vorbelegt, Adresse, Passwort, Key und Modell nicht
    assert suggested(result, "host") in (None, "") and suggested(result, "port") == 80
    assert suggested(result, "username") == "maker" and suggested(result, "tools") == 1
    assert suggested(result, "password") is None and suggested(result, "api_key") is None
    assert suggested(result, "model") is None
    assert options_of(result, "model") == list(PRUSA_MODELS)
    result = await configure(hass, result, {**FORMULAR, "host": f" {PRUSA_HOST} "})
    # gelesen wird nur lesend, genau einmal
    assert netz.paths == LESEN

    assert result["step_id"] == "prusa_result"
    assert result["description_placeholders"] == {
        "model": "Prusa XL",
        "status": "Beta",
        "firmware": "6.1.3-6417",
        "tools": "5",
    }
    # der Name aus PrusaLink ist die Vorbelegung
    assert suggested(result, "name") == "XL Werkstatt"
    result = await configure(hass, result, {"name": "  Kinderzimmer "})

    assert result["step_id"] == "prusa_record"
    assert result["description_placeholders"] == {"model": "Prusa XL"}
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
        "vendor": "prusa",
        "key": key,
        "host": PRUSA_HOST,
        "port": 80,
        "model": "Prusa XL",
        "tools": 5,
        "record_prints": 3,
        "username": "maker",
        "password": PRUSA_PASSWORT,
    }
    # an Spooly gehen Name, Hostname, Firmware und Modell, nie Adresse oder Zugang
    assert fake.prusa_registered[0] == {
        "key": key,
        "name": "Kinderzimmer",
        "hostname": "prusa-xl.lan",
        "firmware": "6.1.3-6417",
        "model": "Prusa XL",
    }
    # kein Neuladen: derselbe Coordinator, der Drucker liest schon
    assert entry.state is ConfigEntryState.LOADED and entry.runtime_data is coordinator
    await hass.async_block_till_done()
    assert conn(hass, entry, key).state == "reading"


async def test_way_to_subentry_with_an_api_key(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps(geprueft=("Prusa MK4S",)))
    felder = {**FORMULAR, "model": "MK4S", "tools": 1, "api_key": f" {PRUSA_API_KEY} "}
    # mit API-Key gilt er allein: das Passwort aus dem Formular wird nicht gespeichert
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, felder)
    assert set(netz.keys) == {PRUSA_API_KEY}
    assert result["description_placeholders"]["status"] == "Verified"
    result = await configure(hass, result, {"name": "MK4S Keller"})

    # geprüftes Modell: keine Frage nach dem Mitschnitt
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        "vendor": "prusa",
        "key": result["data"]["key"],
        "host": PRUSA_HOST,
        "port": 80,
        "model": "Prusa MK4S",
        "tools": 1,
        "record_prints": 0,
        "api_key": PRUSA_API_KEY,
    }
    assert fake.prusa_registered[0]["name"] == "MK4S Keller"


async def test_without_password_and_key_only_the_user_is_saved(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_ergebnis(hass, entry, password="", username="")
    result = await configure(hass, result, {"name": "Offen"})
    result = await configure(hass, result, {"record": "no"})
    assert result["data"]["username"] == "maker" and "password" not in result["data"] and "api_key" not in result["data"]


async def test_record_answer_no(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "Kinderzimmer"})
    result = await configure(hass, result, {"record": "no"})
    assert result["data"]["record_prints"] == 0


@pytest.mark.parametrize("modell", PRUSA_MODELS)
async def test_every_model_of_the_list_is_sent_with_the_name_prusa(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, modell: str
) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_ergebnis(hass, entry, model=modell)
    result = await configure(hass, result, {"name": "Nebenan"})
    result = await configure(hass, result, {"record": "no"})
    assert result["data"]["model"] == f"Prusa {modell}" == fake.prusa_registered[0]["model"]


@pytest.mark.parametrize(
    "felder",
    [{"model": "Ender"}, {"tools": 0}, {"tools": 9}, {"port": 0}, {"port": 70000}],
    ids=["fremdes_modell", "null_werkzeuge", "neun_werkzeuge", "port_null", "port_zu_gross"],
)
async def test_invalid_form_values_are_refused(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, felder: dict
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_formular(hass, entry)
    with pytest.raises(InvalidData):
        await hass.config_entries.subentries.async_configure(result["flow_id"], {**FORMULAR, **felder})
    assert netz.paths == []


async def test_same_host_and_port_is_already_configured(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[prusa_sub()], capabilities=caps())
    gelesen = len(netz.paths)
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, FORMULAR)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert len(netz.paths) == gelesen


async def test_same_host_on_another_port_is_a_new_printer(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[prusa_sub()], capabilities=caps())
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, {**FORMULAR, "port": 8080})
    assert result["step_id"] == "prusa_result"


# Fehler beim Lesen


@pytest.mark.parametrize(
    ("einstellung", "erwartet"),
    [
        (("exc", aiohttp.ClientConnectionError("weg")), {"host": "cannot_reach"}),
        (("http", 401), {"base": "prusa_wrong_login"}),
        (("http", 403), {"base": "prusa_wrong_login"}),
        (("http", 404), {"base": "prusa_no_data"}),
        (("version", ["kein", "PrusaLink"]), {"base": "prusa_no_data"}),
        (("info", "nichts"), {"base": "prusa_no_data"}),
        (("status", {"irgendwas": 1}), {"base": "prusa_no_data"}),
    ],
    ids=["nicht_erreichbar", "401", "403", "404", "version_falsch", "info_falsch", "status_falsch"],
)
async def test_read_errors_lead_back_and_recover(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, einstellung: tuple, erwartet: dict
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_formular(hass, entry)
    original = getattr(netz, einstellung[0])
    setattr(netz, einstellung[0], einstellung[1])
    result = await configure(hass, result, FORMULAR)
    assert result["step_id"] == "prusa_manual"
    assert result["errors"] == erwartet
    # alles bleibt stehen, nur das Passwort nicht
    assert suggested(result, "host") == PRUSA_HOST and suggested(result, "port") == 80
    assert suggested(result, "username") == "maker" and suggested(result, "model") == "XL" and suggested(result, "tools") == 5
    assert suggested(result, "password") is None and suggested(result, "api_key") is None

    setattr(netz, einstellung[0], original)
    result = await configure(hass, result, FORMULAR)
    assert result["step_id"] == "prusa_result"
    assert not result.get("errors")


async def test_invalid_host_is_not_read(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, {**FORMULAR, "host": "8.8.8.8"})
    assert result["step_id"] == "prusa_manual" and result["errors"] == {"host": "invalid_host"}
    assert netz.paths == []


async def test_invalid_name(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "   "})
    assert result["step_id"] == "prusa_result" and result["errors"] == {"name": "invalid_name"}
    result = await configure(hass, result, {"name": "x" * 81})
    assert result["errors"] == {"name": "invalid_name"}


async def test_unexpected_read_error_aborts_without_details(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, caplog: pytest.LogCaptureFixture
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    netz.exc = RuntimeError(f"kaputt bei {PRUSA_HOST} mit {PRUSA_PASSWORT}")
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, FORMULAR)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "unknown"
    assert PRUSA_HOST not in caplog.text and PRUSA_PASSWORT not in caplog.text


# Spooly lehnt ab


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ((409, "bridge_active"), "bridge_active"),
        ((409, "cloud_active"), "prusa_cloud_active"),
        ((409, "printer_limit"), "printer_limit"),
        ((403, "api_disabled"), "not_enabled"),
        ((500, "boom"), "unknown"),
    ],
)
@pytest.mark.parametrize("geprueft", [(), ("Prusa XL",)], ids=["beta", "geprueft"])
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


@pytest.mark.parametrize("geprueft", [(), ("Prusa XL",)], ids=["beta", "geprueft"])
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
    assert result["step_id"] == ("prusa_record" if beta else "prusa_result")
    assert result["errors"] == {"base": "cannot_connect"}
    assert not entry.subentries

    fake.register_error = None
    result = await configure(hass, result, {"record": "yes"} if beta else {"name": "Nebenan"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # beide Versuche mit demselben Schlüssel
    [erster, zweiter] = fake.prusa_registered[:2]
    assert erster["key"] == zweiter["key"] == result["data"]["key"]
    assert len(entry.subentries) == 1


async def test_reauth_needed_starts_reauth(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(
        hass, aioclient_mock, capabilities=caps(geprueft=("Prusa XL",)), register_error=(403, "insufficient_scope")
    )
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "Nebenan"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_needed"
    assert not entry.subentries


# Geheimnisse


async def test_address_and_login_stay_out_of_results_and_log(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    results: list = []
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps(), register_error=(409, "bridge_active"))
    # erst ein unerreichbarer Drucker, dann ein falscher Zugang, dann ein Abbruch durch Spooly, dann der Weg bis zum Eintrag
    netz.exc = aiohttp.ClientConnectionError(f"kein Weg zu {PRUSA_HOST}")
    result = await bis_formular(hass, entry, results)
    result = await configure(hass, result, FORMULAR, results)
    assert result["errors"] == {"host": "cannot_reach"}
    netz.exc, netz.http = None, 401
    result = await configure(hass, result, {**FORMULAR, "api_key": PRUSA_API_KEY}, results)
    assert result["errors"] == {"base": "prusa_wrong_login"}
    netz.http = None
    result = await configure(hass, result, FORMULAR, results)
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
        if res["type"] is not FlowResultType.CREATE_ENTRY:
            for geheim in (PRUSA_HOST, PRUSA_PASSWORT, PRUSA_API_KEY):
                assert geheim not in text(res)
    for body in fake.prusa_registered:
        assert set(body) <= {"key", "name", "hostname", "firmware", "model"}
        for geheim in (PRUSA_HOST, PRUSA_PASSWORT, PRUSA_API_KEY):
            assert geheim not in json.dumps(body)
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("custom_components"))
    for geheim in (PRUSA_HOST, PRUSA_PASSWORT, PRUSA_API_KEY):
        assert geheim not in ours
