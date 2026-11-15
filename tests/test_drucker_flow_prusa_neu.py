"""Prusa-Drucker neu verbinden und die Texte des Dialogs."""

import json
import re

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from .common import PRUSA_API_KEY, PRUSA_HOST, PRUSA_KEY as K, PRUSA_PASSWORT, prusa_sub, setup_lan
from .test_drucker import conn, sub_id
from .test_drucker_flow import COMPONENT, PRINTER_STRINGS, STRINGS, configure, reconfigure, suggested
from .test_drucker_flow_prusa import NEU, caps, netz  # noqa: F401 - netz ist eine Fixture


# Neu verbinden


async def test_reconfigure_changes_address_and_port_and_keeps_the_saved_password(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, subs=[prusa_sub(record_prints=3)], capabilities=caps())
    sid = sub_id(entry)
    assert conn(hass, entry, K).state == "reading"

    result = await reconfigure(hass, entry, sid)
    assert result["step_id"] == "prusa_reconfigure"
    assert suggested(result, "host") == PRUSA_HOST and suggested(result, "port") == 80
    assert suggested(result, "username") == "maker"
    # Passwort und Key zeigt der Dialog nie
    assert suggested(result, "password") is None and suggested(result, "api_key") is None

    result = await configure(hass, result, {"host": "8.8.8.8", "port": 80, "username": "maker"})
    assert result["errors"] == {"host": "invalid_host"}

    netz.http = 401
    result = await configure(hass, result, {"host": NEU, "port": 8080, "username": "maker"})
    assert result["step_id"] == "prusa_reconfigure" and result["errors"] == {"base": "prusa_wrong_login"}
    assert suggested(result, "host") == NEU
    assert entry.subentries[sid].data["host"] == PRUSA_HOST

    netz.http = None
    result = await configure(hass, result, {"host": f" {NEU} ", "port": 8080, "username": "maker"})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful"
    sub = entry.subentries[sid]
    assert (sub.data["host"], sub.data["port"]) == (NEU, 8080)
    # leeres Passwort heißt: das gespeicherte bleibt; Schlüssel, Modell, Werkzeuge, Name und Mitschnitt bleiben auch
    assert (sub.data["username"], sub.data["password"]) == ("maker", PRUSA_PASSWORT)
    assert (sub.data["key"], sub.data["model"], sub.data["tools"], sub.title, sub.data["record_prints"]) == (
        K,
        "Prusa XL",
        5,
        "XL Werkstatt",
        3,
    )
    assert entry.state is ConfigEntryState.LOADED
    # der Drucker liest wieder, an der neuen Adresse
    assert conn(hass, entry, K).state == "reading"
    assert [body["key"] for body in fake.prusa_registered] == [K, K]


async def test_reconfigure_with_a_new_password(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[prusa_sub()], capabilities=caps())
    sid = sub_id(entry)
    result = await reconfigure(hass, entry, sid)
    result = await configure(hass, result, {"host": PRUSA_HOST, "port": 80, "username": "andere", "password": "neu"})
    assert result["reason"] == "reconfigure_successful"
    assert (entry.subentries[sid].data["username"], entry.subentries[sid].data["password"]) == ("andere", "neu")


async def test_reconfigure_to_an_api_key_drops_user_and_password(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[prusa_sub()], capabilities=caps())
    sid = sub_id(entry)
    result = await reconfigure(hass, entry, sid)
    result = await configure(
        hass, result, {"host": PRUSA_HOST, "port": 80, "username": "maker", "api_key": f" {PRUSA_API_KEY} "}
    )
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    data = entry.subentries[sid].data
    assert data["api_key"] == PRUSA_API_KEY and "username" not in data and "password" not in data
    assert set(netz.keys[-6:]) == {PRUSA_API_KEY}

    # ohne neuen Key bleibt der gespeicherte
    result = await reconfigure(hass, entry, sid)
    result = await configure(hass, result, {"host": PRUSA_HOST, "port": 80, "username": "maker"})
    assert entry.subentries[sid].data["api_key"] == PRUSA_API_KEY and "password" not in entry.subentries[sid].data


async def test_reconfigure_without_changes_still_restarts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.http = 401
    entry, _ = await setup_lan(hass, aioclient_mock, subs=[prusa_sub()], capabilities=caps())
    assert conn(hass, entry, K).state == "wrong_key"
    # der Zugang stimmt jetzt
    netz.http = None
    result = await reconfigure(hass, entry, sub_id(entry))
    result = await configure(hass, result, {"host": PRUSA_HOST, "port": 80, "username": "maker"})
    await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert conn(hass, entry, K).state == "reading"


# Texte


def test_prusa_keys_used_in_code_have_a_text() -> None:
    prusa = (COMPONENT / "drucker_flow_prusa.py").read_text(encoding="utf-8")
    printer = PRINTER_STRINGS
    issue = STRINGS["issues"]["printer_removed"]["fix_flow"]

    reasons = set(re.findall(r'reason="(\w+)"', prusa))
    # anmelden_prusa() gibt seine Gründe als Text zurück
    reasons |= set(
        re.findall(r'return "(\w+)"', prusa[prusa.index("async def anmelden_prusa") : prusa.index("class PrusaSchritte")])
    )
    reasons |= {"bridge_active", "prusa_cloud_active", "printer_limit"}
    assert reasons <= set(printer["abort"]), reasons
    assert reasons - {"already_configured"} <= set(issue["abort"])

    errors = set(re.findall(r'(?:fehler\[\w+\] = |\{(?:CONF_\w+|"base"): )"(\w+)"', prusa))
    assert errors - {"unknown"} <= set(printer["error"]), errors
    assert {"cannot_reach", "prusa_no_data", "prusa_wrong_login", "invalid_host", "invalid_name"} <= errors

    assert set(re.findall(r'progress_action="(\w+)"', prusa)) <= set(printer["progress"])
    for step in re.findall(r"async def async_step_(\w+)", prusa):
        if step in ("prusa_check", "prusa_update"):
            continue  # Fortschritt oder ohne Anzeige
        assert step in printer["step"], step
    assert "prusa" in STRINGS["selector"]["vendor"]["options"]
    # die Felder im Formular haben je einen Text
    for step in ("prusa_manual", "prusa_reconfigure"):
        assert "stay in Home Assistant" in printer["step"][step]["description"]
    assert {"host", "port", "username", "password", "api_key", "model", "tools"} == set(printer["step"]["prusa_manual"]["data"])
    assert {"host", "port", "username", "password", "api_key"} == set(printer["step"]["prusa_reconfigure"]["data"])
    # der Hinweis, dass ein Prusa sich seine Drucke nicht merkt
    assert "does not remember its prints" in printer["step"]["prusa_result"]["description"]
    assert "lands in review" in printer["step"]["prusa_result"]["description"]


def test_prusa_texts_exist_in_german_too() -> None:
    de = json.loads((COMPONENT / "translations" / "de.json").read_text(encoding="utf-8"))
    printer = de["config_subentries"]["printer"]
    assert "merkt sich seine Drucke nicht" in printer["step"]["prusa_result"]["description"]
    assert "Nachkontrolle" in printer["step"]["prusa_result"]["description"]
    assert "bleiben in Home Assistant" in printer["step"]["prusa_manual"]["description"]
    assert printer["error"]["prusa_wrong_login"] == "Der Drucker lehnt die Anmeldung ab. Stimmen Benutzer und Passwort oder der API-Key?"
    assert de["selector"]["vendor"]["options"]["prusa"] == "Prusa (PrusaLink)"
