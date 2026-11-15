"""Creality-Drucker hinzufügen, neu verbinden und wieder anmelden: der Dialog als Unter-Eintrag-Ablauf."""

import json
import logging
from pathlib import Path
import re
from unittest.mock import patch

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.lokal.moonraker import KeineDaten, NichtErreichbar

from .common import CREALITY_HOST, CREALITY_KEY as K, FakeCreality, creality_sub, setup_lan
from .test_drucker import conn, sub_id
from .test_drucker_flow import COMPONENT, PRINTER_STRINGS, STRINGS, configure, options_of, reconfigure, start, suggested

LESER = "custom_components.spooly.creality_drucker.einmal_lesen"
FLOW_LESER = "custom_components.spooly.drucker_flow_creality.einmal_lesen"
VERTRAG = json.loads((Path(__file__).parent / "fixtures" / "ha_creality_vertrag.json").read_text(encoding="utf-8"))
K2 = VERTRAG["faelle"]["k2_plus_zwei_cfs"]
NEU = "192.168.1.71"


def caps(bambu: bool = True, klipper: bool = False, creality: bool = True, geprueft: tuple = ()) -> dict:
    vendors = {}
    if bambu:
        vendors["bambu"] = {"enabled": True, "verified_models": ["X1C", "P1S"]}
    if klipper:
        vendors["klipper"] = {"enabled": True, "verified_models": ["Snapmaker U1"]}
    if creality:
        vendors["creality"] = {"enabled": True, "verified_models": list(geprueft)}
    return {"vendors": vendors}


@pytest.fixture
def netz():
    """Der WebSocket ist eine Attrappe, im Dialog und im Betrieb dieselbe."""
    ws = FakeCreality(K2)
    with patch(LESER, ws), patch(FLOW_LESER, ws):
        yield ws


async def bis_formular(hass: HomeAssistant, entry, log=None):
    """Hersteller wählen: das Formular mit Adresse und Port."""
    result = await start(hass, entry, log=log)
    result = await configure(hass, result, {"vendor": "creality"}, log)
    assert result["step_id"] == "creality_manual"
    return result


async def bis_ergebnis(hass: HomeAssistant, entry, log=None):
    result = await bis_formular(hass, entry, log)
    result = await configure(hass, result, {"host": CREALITY_HOST, "port": 9999}, log)
    assert result["step_id"] == "creality_result"
    return result


# Hersteller


async def test_only_creality_enabled(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps(bambu=False))
    result = await start(hass, entry)
    # kein Modell geprüft: der Text sagt, dass alles Beta ist
    assert result["step_id"] == "user_beta"
    assert options_of(result, "vendor") == ["creality"]
    result = await configure(hass, result, {"vendor": "creality"})
    # keine Suche im Netz, keine Zugangsdaten: gleich zur Adresse
    assert result["step_id"] == "creality_manual"
    assert netz.aufrufe == []


async def test_all_three_enabled(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps(klipper=True, geprueft=("K2 Plus",)))
    result = await start(hass, entry)
    assert result["step_id"] == "user"
    assert options_of(result, "vendor") == ["bambu", "klipper", "creality"]
    assert result["description_placeholders"] == {"models": "X1C, P1S, Snapmaker U1, K2 Plus"}
    assert STRINGS["selector"]["vendor"]["options"]["creality"] == "Creality (K1, K2)"


@pytest.mark.parametrize(
    "capabilities",
    [caps(creality=False), {"vendors": {"bambu": {"enabled": True, "verified_models": ["X1C", "P1S"]}}}],
    ids=["creality_aus", "server_ohne_creality"],
)
async def test_creality_stays_hidden_when_the_server_does_not_enable_it(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, capabilities: dict
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=capabilities)
    result = await start(hass, entry)
    assert options_of(result, "vendor") == ["bambu"]


# Der Weg bis zum Eintrag


async def test_way_to_subentry(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps())
    coordinator = entry.runtime_data

    result = await bis_formular(hass, entry)
    # der Port ist vorbelegt, die Adresse nicht
    assert suggested(result, "host") in (None, "") and suggested(result, "port") == 9999
    result = await configure(hass, result, {"host": f" {CREALITY_HOST} ", "port": 9999})
    assert netz.aufrufe == [(CREALITY_HOST, 9999)]

    assert result["step_id"] == "creality_result"
    assert result["description_placeholders"] == {"model": "K2 Plus", "status": "Beta", "cfs": "2", "slots": "8"}
    # der Hostname des Druckers ist die Vorbelegung
    assert suggested(result, "name") == "K2Plus-Werkstatt"
    result = await configure(hass, result, {"name": "  Kinderzimmer "})

    assert result["step_id"] == "creality_record"
    assert result["description_placeholders"] == {"model": "K2 Plus"}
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
    # kein API-Key, kein Zugangscode: nur Adresse und Port
    assert result["data"] == {
        "vendor": "creality",
        "key": key,
        "host": CREALITY_HOST,
        "port": 9999,
        "model": "K2 Plus",
        "record_prints": 3,
    }
    assert fake.creality_registered[0] == {"key": key, "name": "Kinderzimmer", "hostname": "K2Plus-Werkstatt", "model": "K2 Plus"}
    # kein Neuladen: derselbe Coordinator, der Drucker liest schon
    assert entry.state is ConfigEntryState.LOADED and entry.runtime_data is coordinator
    await hass.async_block_till_done()
    assert conn(hass, entry, key).state == "reading"


async def test_verified_model_skips_recording(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps(geprueft=("K2 Plus",)))
    result = await bis_ergebnis(hass, entry)
    assert result["description_placeholders"]["status"] == "Verified"
    result = await configure(hass, result, {"name": "K2 Werkstatt"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"]["record_prints"] == 0
    assert fake.creality_registered[0]["name"] == "K2 Werkstatt"


async def test_record_answer_no(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "Kinderzimmer"})
    result = await configure(hass, result, {"record": "no"})
    assert result["data"]["record_prints"] == 0


async def test_printer_without_cfs(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.roh = json.loads(json.dumps(VERTRAG["faelle"]["k1_ohne_cfs"]["ws"]))
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_ergebnis(hass, entry)
    assert result["description_placeholders"] == {"model": "K1C", "status": "Beta", "cfs": "0", "slots": "1"}


async def test_hostname_that_is_an_address_never_goes_out(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.roh["kennung"][2]["hostname"] = CREALITY_HOST
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_ergebnis(hass, entry)
    # ohne Hostnamen bleibt der Modellcode des Druckers
    assert result["description_placeholders"]["model"] == "F008"
    result = await configure(hass, result, {"name": "Nebenan"})
    result = await configure(hass, result, {"record": "no"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "hostname" not in fake.creality_registered[0]


async def test_same_host_and_port_is_already_configured(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[creality_sub()], capabilities=caps())
    gelesen = len(netz.aufrufe)
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, {"host": CREALITY_HOST, "port": 9999})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert len(netz.aufrufe) == gelesen


async def test_same_host_on_another_port_is_a_new_printer(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[creality_sub()], capabilities=caps())
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, {"host": CREALITY_HOST, "port": 9998})
    assert result["step_id"] == "creality_result"
    assert netz.aufrufe[-1] == (CREALITY_HOST, 9998)


# Fehler beim Lesen


@pytest.mark.parametrize(
    ("fehler", "erwartet"),
    [
        (NichtErreichbar("ClientError"), {"host": "cannot_reach"}),
        (KeineDaten("keine Antwort"), {"base": "creality_no_data"}),
    ],
)
async def test_read_errors_lead_back_and_recover(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, fehler: Exception, erwartet: dict
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_formular(hass, entry)
    netz.exc = fehler
    result = await configure(hass, result, {"host": CREALITY_HOST, "port": 9999})
    assert result["step_id"] == "creality_manual"
    assert result["errors"] == erwartet
    # Adresse und Port bleiben stehen
    assert suggested(result, "host") == CREALITY_HOST and suggested(result, "port") == 9999

    netz.exc = None
    result = await configure(hass, result, {"host": CREALITY_HOST, "port": 9999})
    assert result["step_id"] == "creality_result"
    assert not result.get("errors")


async def test_invalid_host_is_not_read(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, {"host": "8.8.8.8", "port": 9999})
    assert result["step_id"] == "creality_manual" and result["errors"] == {"host": "invalid_host"}
    assert netz.aufrufe == []


async def test_invalid_name(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "   "})
    assert result["step_id"] == "creality_result" and result["errors"] == {"name": "invalid_name"}
    result = await configure(hass, result, {"name": "x" * 81})
    assert result["errors"] == {"name": "invalid_name"}


async def test_unexpected_read_error_aborts_without_details(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, caplog: pytest.LogCaptureFixture
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, capabilities=caps())
    netz.exc = RuntimeError(f"kaputt bei {CREALITY_HOST}")
    result = await bis_formular(hass, entry)
    result = await configure(hass, result, {"host": CREALITY_HOST, "port": 9999})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "unknown"
    assert CREALITY_HOST not in caplog.text


# Spooly lehnt ab


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ((409, "bridge_active"), "bridge_active"),
        ((409, "cloud_active"), "creality_cloud_active"),
        ((409, "printer_limit"), "printer_limit"),
        ((403, "api_disabled"), "not_enabled"),
        ((500, "boom"), "unknown"),
    ],
)
@pytest.mark.parametrize("geprueft", [(), ("K2 Plus",)], ids=["beta", "geprueft"])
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


@pytest.mark.parametrize("geprueft", [(), ("K2 Plus",)], ids=["beta", "geprueft"])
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
    assert result["step_id"] == ("creality_record" if beta else "creality_result")
    assert result["errors"] == {"base": "cannot_connect"}
    assert not entry.subentries

    fake.register_error = None
    result = await configure(hass, result, {"record": "yes"} if beta else {"name": "Nebenan"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    # beide Versuche mit demselben Schlüssel
    [erster, zweiter] = fake.creality_registered[:2]
    assert erster["key"] == zweiter["key"] == result["data"]["key"]
    assert len(entry.subentries) == 1


async def test_reauth_needed_starts_reauth(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(
        hass, aioclient_mock, capabilities=caps(geprueft=("K2 Plus",)), register_error=(403, "insufficient_scope")
    )
    result = await bis_ergebnis(hass, entry)
    result = await configure(hass, result, {"name": "Nebenan"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_needed"
    assert not entry.subentries


# Geheimnisse


async def test_address_stays_out_of_results_and_log(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    results: list = []
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps(), register_error=(409, "bridge_active"))
    # erst ein unerreichbarer Drucker, dann ein Abbruch durch Spooly, dann der Weg bis zum Eintrag
    netz.exc = NichtErreichbar("ClientError")
    result = await bis_formular(hass, entry, results)
    result = await configure(hass, result, {"host": CREALITY_HOST, "port": 9999}, results)
    assert result["errors"] == {"host": "cannot_reach"}
    netz.exc = None
    result = await configure(hass, result, {"host": CREALITY_HOST, "port": 9999}, results)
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
        if res["type"] is FlowResultType.ABORT:
            assert CREALITY_HOST not in text(res)
    for body in fake.creality_registered:
        assert set(body) <= {"key", "name", "hostname", "firmware", "model"}
        assert CREALITY_HOST not in json.dumps(body)
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("custom_components"))
    assert CREALITY_HOST not in ours


# Neu verbinden


async def test_reconfigure_changes_address_and_port(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, subs=[creality_sub(record_prints=3)], capabilities=caps())
    sid = sub_id(entry)
    assert conn(hass, entry, K).state == "reading"

    result = await reconfigure(hass, entry, sid)
    assert result["step_id"] == "creality_reconfigure"
    assert suggested(result, "host") == CREALITY_HOST and suggested(result, "port") == 9999

    result = await configure(hass, result, {"host": "8.8.8.8", "port": 9999})
    assert result["errors"] == {"host": "invalid_host"}

    netz.exc = NichtErreichbar("ClientError")
    result = await configure(hass, result, {"host": NEU, "port": 9999})
    assert result["step_id"] == "creality_reconfigure" and result["errors"] == {"host": "cannot_reach"}
    assert suggested(result, "host") == NEU
    assert entry.subentries[sid].data["host"] == CREALITY_HOST

    netz.exc = None
    result = await configure(hass, result, {"host": f" {NEU} ", "port": 9998})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    sub = entry.subentries[sid]
    assert (sub.data["host"], sub.data["port"]) == (NEU, 9998)
    # Schlüssel, Name und Mitschnitt bleiben
    assert (sub.data["key"], sub.title, sub.data["record_prints"]) == (K, "K2 Plus", 3)
    assert entry.state is ConfigEntryState.LOADED
    # der Drucker liest wieder, an der neuen Adresse
    assert conn(hass, entry, K).state == "reading"
    assert netz.aufrufe[-1] == (NEU, 9998)
    # angemeldet hat sich beim Start und noch einmal beim Neustart
    assert [body["key"] for body in fake.creality_registered] == [K, K]


async def test_reconfigure_without_changes_still_restarts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.exc = NichtErreichbar("ClientError")
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[creality_sub()], capabilities=caps())
    assert conn(hass, entry, K).state == "unreachable"
    # derselbe Drucker ist jetzt zu erreichen
    netz.exc = None
    result = await reconfigure(hass, entry, sub_id(entry))
    result = await configure(hass, result, {"host": CREALITY_HOST, "port": 9999})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert conn(hass, entry, K).state == "reading"


# Texte


def test_creality_keys_used_in_code_have_a_text() -> None:
    creality = (COMPONENT / "drucker_flow_creality.py").read_text(encoding="utf-8")
    printer = PRINTER_STRINGS
    issue = STRINGS["issues"]["printer_removed"]["fix_flow"]

    reasons = set(re.findall(r'reason="(\w+)"', creality))
    # anmelden_creality() gibt seine Gründe als Text zurück
    reasons |= set(re.findall(r'return "(\w+)"', creality[creality.index("async def anmelden_creality") : creality.index("class CrealitySchritte")]))
    reasons |= {"bridge_active", "creality_cloud_active", "printer_limit"}
    assert reasons <= set(printer["abort"]), reasons
    assert reasons - {"already_configured"} <= set(issue["abort"])

    errors = set(re.findall(r'(?:fehler\[\w+\] = |\{(?:CONF_\w+|"base"): )"(\w+)"', creality))
    assert errors - {"unknown"} <= set(printer["error"]), errors
    assert {"cannot_reach", "creality_no_data", "invalid_host", "invalid_name"} <= errors

    assert set(re.findall(r'progress_action="(\w+)"', creality)) <= set(printer["progress"])
    for step in re.findall(r"async def async_step_(\w+)", creality):
        if step in ("creality_check", "creality_update"):
            continue  # Fortschritt oder ohne Anzeige
        assert step in printer["step"], step
    assert "creality" in STRINGS["selector"]["vendor"]["options"]
    # die Hinweise im Formular: die Adresse bleibt in Home Assistant
    for step in ("creality_manual", "creality_reconfigure"):
        assert "stays in Home Assistant" in printer["step"][step]["description"]
