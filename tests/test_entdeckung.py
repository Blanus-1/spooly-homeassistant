"""Drucker im Heimnetz finden: die Suche im Hintergrund, die Karte „Neu entdeckt“ und die Betriebsdaten dazu."""

import json
import logging
import re
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from homeassistant.config_entries import (
    SOURCE_IGNORE,
    SOURCE_INTEGRATION_DISCOVERY,
    ConfigEntry,
    ConfigEntryState,
    ConfigSubentry,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.config_flow import key_id
from custom_components.spooly.const import DATA_ENTDECKUNG, DOMAIN
from custom_components.spooly.lan_manager import zaehler_normal
from custom_components.spooly.lokal.bambu_mqtt import CodeFalsch, KeineDaten, NichtErreichbar

from .common import KLIPPER_API_KEY, KLIPPER_HOST, PRINTER_SERIAL as S, FakeMoonraker, entry_data, klipper_sub, printer_sub, setup_lan
from .test_drucker import conn, tick
from .test_drucker_flow import BETA, CODE, COMPONENT, GEPRUEFT, NEUES_ZERT, STRINGS, echt, lesung, suggested
from .test_drucker_flow_klipper import FUND, U1, caps

BAMBU_SUCHE = "custom_components.spooly.lokal.bambu_suche.suche"
KLIPPER_SUCHE = "custom_components.spooly.lokal.klipper_suche.suche"
INSTANZ = "custom_components.spooly.entdeckung.async_get_async_instance"
LESEN = "custom_components.spooly.drucker_flow.einmal_lesen"
SERVER_CODE = "vonspooly1"
CLOUD = {**GEPRUEFT, "connect": "cloud"}
CS = CLOUD["serial"]
KONFIG = STRINGS["config"]


@pytest.fixture(autouse=True)
def entdeckung_aus():
    """Anders als sonst läuft die Suche hier wirklich, nur das Netz dahinter ist eine Attrappe."""
    yield


@pytest.fixture
def netz(aioclient_mock: AiohttpClientMocker, leser):
    bambu = MagicMock(name="bambu_suche", return_value=[GEPRUEFT])
    klipper = AsyncMock(name="klipper_suche", return_value=[])
    lesen = MagicMock(name="einmal_lesen", return_value=lesung())
    instanz = AsyncMock(return_value=SimpleNamespace(zeroconf=object()))
    moon = FakeMoonraker(aioclient_mock, U1)
    with patch(BAMBU_SUCHE, bambu), patch(KLIPPER_SUCHE, klipper), patch(INSTANZ, instanz), patch(LESEN, echt(lesen)):
        yield SimpleNamespace(bambu=bambu, klipper=klipper, lesen=lesen, moon=moon, leser=leser)


def pruefe(result) -> None:
    """Alles, was die Karte zeigt, hat einen Text in strings.json."""
    kind = result["type"]
    if kind is FlowResultType.FORM:
        step = KONFIG["step"][result["step_id"]]
        assert {str(key) for key in result["data_schema"].schema} <= set(step["data"])
        assert set(result.get("errors") or {}) <= {"base", *step["data"]}
        assert set((result.get("errors") or {}).values()) <= set(KONFIG["error"])
    elif kind is FlowResultType.SHOW_PROGRESS:
        assert result["progress_action"] in KONFIG["progress"]
    elif kind is FlowResultType.ABORT:
        assert result["reason"] in KONFIG["abort"]


async def lauf(hass: HomeAssistant):
    suche = hass.data[DOMAIN][DATA_ENTDECKUNG]
    await suche._lauf()
    await hass.async_block_till_done()
    return suche


def karten(hass: HomeAssistant) -> list[dict]:
    return hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def weiter(hass: HomeAssistant, result, eingabe=None):
    result = await hass.config_entries.flow.async_configure(result["flow_id"], eingabe)
    while result["type"] is FlowResultType.SHOW_PROGRESS:
        pruefe(result)
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    pruefe(result)
    return result


async def karte_oeffnen(hass: HomeAssistant, nummer: int = 0):
    [*offen] = karten(hass)
    return await weiter(hass, offen[nummer])


async def bis_karte(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, funde=None, **attrs):
    entry, fake = await setup_lan(hass, aioclient_mock, **attrs)
    if funde is not None:
        netz.bambu.return_value = funde
    await lauf(hass)
    assert len(karten(hass)) == 1
    return entry, fake, await karte_oeffnen(hass)


def felder(result) -> set[str]:
    return {str(key) for key in result["data_schema"].schema}


def dazu(hass: HomeAssistant, entry: ConfigEntry, sub) -> None:
    hass.config_entries.async_add_subentry(
        entry,
        ConfigSubentry(
            data=MappingProxyType(sub["data"]), subentry_type="printer", title=sub["title"], unique_id=sub["unique_id"]
        ),
    )


# Suche


async def test_search_offers_only_new_printers(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    # dieselbe Seriennummer in kleinen Buchstaben ist derselbe Drucker
    schon = {**GEPRUEFT, "serial": S.lower(), "ip": "192.168.1.50"}
    netz.bambu.return_value = [schon, BETA]
    await setup_lan(hass, aioclient_mock, subs=[printer_sub()])
    suche = await lauf(hass)

    netz.bambu.assert_called_once_with(12.0, True)
    [karte] = karten(hass)
    assert karte["context"]["source"] == SOURCE_INTEGRATION_DISCOVERY
    assert karte["context"]["unique_id"] == f"bambu-{BETA['serial']}"
    assert karte["context"]["title_placeholders"] == {"name": "A1 Kinderzimmer"}
    assert suche.zahlen == {"bambu": 2, "bambu_neu": 1}
    result = await karte_oeffnen(hass)
    assert result["step_id"] == "discovery_confirm"


async def test_cloud_printer_only_offered_with_bambu_account(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    netz.bambu.return_value = [CLOUD]
    await setup_lan(hass, aioclient_mock)
    await lauf(hass)
    assert karten(hass) == []


async def test_only_enabled_vendors_are_searched(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    await setup_lan(hass, aioclient_mock, capabilities={"vendors": {"bambu": {"enabled": False}}})
    suche = await lauf(hass)
    netz.bambu.assert_not_called()
    netz.klipper.assert_not_awaited()
    assert karten(hass) == [] and not suche.zahlen


async def test_capabilities_failure_means_no_search(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    _, fake = await setup_lan(hass, aioclient_mock)
    fake.lan_error = (500, "boom")
    await lauf(hass)
    netz.bambu.assert_not_called()
    assert karten(hass) == []


async def test_option_off_means_no_search_and_no_cards(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock)
    await lauf(hass)
    assert len(karten(hass)) == 1
    hass.config_entries.async_update_entry(entry, options={**entry.options, "discover_printers": False})
    suche = await lauf(hass)
    # auch die offene Karte verschwindet
    assert karten(hass) == [] and suche.zahlen is None
    netz.bambu.assert_called_once()


async def test_search_failure_means_nothing_found(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.bambu.side_effect = OSError("kein Netz")
    await setup_lan(hass, aioclient_mock)
    suche = await lauf(hass)
    assert karten(hass) == [] and suche.zahlen == {"bambu": 0, "bambu_neu": 0}


async def test_second_account_does_not_search_again(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    erster, _ = await setup_lan(hass, aioclient_mock)
    zweiter = MockConfigEntry(
        domain=DOMAIN, data=entry_data("spk_zweiter"), unique_id=key_id("spk_zweiter"), options={"local_bambu": False}
    )
    zweiter.add_to_hass(hass)
    await hass.config_entries.async_setup(zweiter.entry_id)
    await hass.async_block_till_done()
    assert zweiter.state is ConfigEntryState.LOADED
    suche = await lauf(hass)
    assert suche.entry is erster
    netz.bambu.assert_called_once()
    # geht der suchende Eintrag, ist der Merker frei
    await hass.config_entries.async_unload(erster.entry_id)
    assert DATA_ENTDECKUNG not in hass.data[DOMAIN]


async def test_search_starts_after_two_minutes_then_hourly(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, freezer
) -> None:
    await setup_lan(hass, aioclient_mock)
    await tick(hass, freezer, 60)
    netz.bambu.assert_not_called()
    await tick(hass, freezer, 60)
    assert netz.bambu.call_count == 1
    await tick(hass, freezer, 3600)
    assert netz.bambu.call_count == 2


async def test_card_for_new_address_is_replaced(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    await setup_lan(hass, aioclient_mock)
    await lauf(hass)
    [alt] = karten(hass)
    netz.bambu.return_value = [{**GEPRUEFT, "ip": "192.168.1.99"}]
    await lauf(hass)
    [neu] = karten(hass)
    assert neu["flow_id"] != alt["flow_id"]
    result = await karte_oeffnen(hass)
    assert "192.168.1.99" in result["description_placeholders"]["address"]


async def test_printer_set_up_meanwhile_closes_its_card(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, _ = await setup_lan(hass, aioclient_mock)
    await lauf(hass)
    assert len(karten(hass)) == 1
    dazu(hass, entry, printer_sub(GEPRUEFT["serial"]))
    await hass.async_block_till_done()
    await lauf(hass)
    assert karten(hass) == []


async def test_ignored_printer_gets_no_card(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    MockConfigEntry(
        domain=DOMAIN, source=SOURCE_IGNORE, unique_id=f"bambu-{GEPRUEFT['serial']}", data={}, title="X1C"
    ).add_to_hass(hass)
    await setup_lan(hass, aioclient_mock)
    await lauf(hass)
    assert karten(hass) == []
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_INTEGRATION_DISCOVERY},
        data={"entry_id": "x", "vendor": "bambu", "serial": GEPRUEFT["serial"], "ip": GEPRUEFT["ip"], "verified_models": []},
    )
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


# Bambu bestätigen


async def test_confirmed_address_adds_the_printer_without_input(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, fake, result = await bis_karte(
        hass,
        aioclient_mock,
        netz,
        [CLOUD],
        bambu_cloud=True,
        register_cloud=True,
        access_codes={CS: SERVER_CODE},
        lan_ips={CS: CLOUD["ip"]},
    )
    # Abrufe erst beim Absenden
    assert fake.access_code_requests == []
    assert result["step_id"] == "discovery_confirm" and felder(result) == {"name"}
    assert suggested(result, "name") == "X1C"
    assert result["description_placeholders"] == {"model": "X1C", "address": CLOUD["ip"]}

    result = await weiter(hass, result, {"name": " Werkstatt "})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "printer_added"
    assert result["description_placeholders"] == {"name": "Werkstatt"}
    netz.lesen.assert_called_once_with(CLOUD["ip"], CLOUD["serial"], SERVER_CODE)
    assert fake.registered == [{"serial": CLOUD["serial"], "name": "Werkstatt", "model": "X1C", "firmware": "01.08.02.00"}]
    [sub] = entry.subentries.values()
    assert sub.unique_id == CLOUD["serial"] and sub.title == "Werkstatt" and sub.subentry_type == "printer"
    assert dict(sub.data) == {
        "vendor": "bambu",
        "serial": CLOUD["serial"],
        "host": CLOUD["ip"],
        "access_code": SERVER_CODE,
        "model": "X1C",
        "certs": [NEUES_ZERT],
        "record_prints": 0,
        "cloud": True,
    }
    # kein Neuladen: der Leser des neuen Druckers startet über den Update-Listener
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    [lese] = netz.leser.instances
    assert (lese.ip, lese.serial, lese.code) == (CLOUD["ip"], CLOUD["serial"], SERVER_CODE)
    assert conn(hass, entry, CLOUD["serial"]).state == "starting"
    assert karten(hass) == []


@pytest.mark.parametrize(
    "attrs",
    [{"lan_ips": {}}, {"lan_ips": {CS: "192.168.1.99"}}, {"access_codes": {}}, {"access_code_error": (503, "not_ready")}],
    ids=["adresse_unbekannt", "andere_adresse", "kein_code", "nicht_bereit"],
)
async def test_unconfirmed_address_asks_for_the_code(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, attrs: dict
) -> None:
    entry, fake, result = await bis_karte(
        hass,
        aioclient_mock,
        netz,
        [CLOUD],
        bambu_cloud=True,
        **{"access_codes": {CS: SERVER_CODE}, "lan_ips": {CS: CLOUD["ip"]}, **attrs},
    )
    result = await weiter(hass, result, {"name": "Werkstatt"})
    assert result["step_id"] == "discovery_confirm" and result["errors"] == {"access_code": "code_missing"}
    key = next(k for k in result["data_schema"].schema if str(k) == "access_code")
    assert key.__class__.__name__ == "Required" and suggested(result, "access_code") is None
    # der Code von Spooly geht nie an den Drucker
    netz.lesen.assert_not_called()

    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    assert result["reason"] == "printer_added"
    netz.lesen.assert_called_once_with(CLOUD["ip"], CLOUD["serial"], CODE)
    assert fake.access_code_requests == [CS]
    [sub] = entry.subentries.values()
    assert sub.data["access_code"] == CODE


async def test_lan_mode_asks_for_the_code_from_the_start(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, fake, result = await bis_karte(hass, aioclient_mock, netz, bambu_cloud=True, access_codes={CS: SERVER_CODE})
    assert felder(result) == {"name", "access_code"}
    # ohne Code nicht, und Spooly wird nicht gefragt
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": ""})
    assert result["errors"] == {"access_code": "code_missing"}
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": f" {CODE} "})
    assert result["reason"] == "printer_added"
    assert fake.access_code_requests == []
    assert next(iter(entry.subentries.values())).data["access_code"] == CODE


async def test_name_needs_one_to_eighty_characters(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    _, _, result = await bis_karte(hass, aioclient_mock, netz)
    for name in ("  ", "x" * 81):
        result = await weiter(hass, result, {"name": name, "access_code": CODE})
        assert result["errors"] == {"name": "invalid_name"}
    netz.lesen.assert_not_called()


async def test_wrong_code_stays_in_the_form(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    _, _, result = await bis_karte(hass, aioclient_mock, netz)
    netz.lesen.side_effect = CodeFalsch()
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": "falsch"})
    assert result["step_id"] == "discovery_confirm" and result["errors"] == {"access_code": "wrong_code"}
    assert suggested(result, "name") == "Werkstatt"
    netz.lesen.side_effect = None
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    assert result["reason"] == "printer_added"


@pytest.mark.parametrize(
    ("fehler", "grund"),
    [(NichtErreichbar(), "cannot_reach"), (KeineDaten(), "no_data")],
)
async def test_read_errors_show_up_as_form_errors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, fehler: Exception, grund: str
) -> None:
    _, _, result = await bis_karte(hass, aioclient_mock, netz)
    netz.lesen.side_effect = fehler
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    # das Formular hat kein Adressfeld: der Fehler steht allgemein
    assert result["step_id"] == "discovery_confirm" and result["errors"] == {"base": grund}


async def test_unexpected_read_error_aborts(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    _, _, result = await bis_karte(hass, aioclient_mock, netz)
    netz.lesen.side_effect = RuntimeError("Adresse 192.168.1.61")
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "unknown"


async def test_beta_model_asks_for_the_recording(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, fake, result = await bis_karte(hass, aioclient_mock, netz, [BETA])
    result = await weiter(hass, result, {"name": "Kinderzimmer", "access_code": CODE})
    assert result["step_id"] == "discovery_record"
    assert result["description_placeholders"] == {"model": "A1 mini"}
    # ohne Antwort geht es nicht weiter, und es gibt keine Vorauswahl
    assert suggested(result, "record") is None
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(result["flow_id"], {})
    result = await weiter(hass, result, {"record": "yes"})
    assert result["reason"] == "printer_added"
    [sub] = entry.subentries.values()
    assert sub.data["record_prints"] == 3 and sub.data["model"] == "A1 mini"
    assert fake.registered[0]["model"] == "A1 mini"


async def test_beta_model_recording_no(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _, result = await bis_karte(hass, aioclient_mock, netz, [BETA])
    result = await weiter(hass, result, {"name": "Kinderzimmer", "access_code": CODE})
    result = await weiter(hass, result, {"record": "no"})
    assert next(iter(entry.subentries.values())).data["record_prints"] == 0


async def test_hint_for_the_bambu_lab_integration(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    MockConfigEntry(domain="bambu_lab", data={}).add_to_hass(hass)
    _, _, result = await bis_karte(hass, aioclient_mock, netz)
    assert result["step_id"] == "discovery_confirm_konto"
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": ""})
    assert result["step_id"] == "discovery_confirm_konto" and result["errors"] == {"access_code": "code_missing"}
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    assert result["reason"] == "printer_added"


@pytest.mark.parametrize(
    ("fehler", "grund"),
    [((409, "cloud_active"), "cloud_active"), ((409, "printer_limit"), "printer_limit"), ((403, "api_disabled"), "not_enabled")],
)
async def test_register_aborts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, fehler: tuple, grund: str
) -> None:
    entry, _, result = await bis_karte(hass, aioclient_mock, netz, register_error=fehler)
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == grund
    assert entry.subentries == {}


async def test_register_connection_error_allows_second_try(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, fake, result = await bis_karte(hass, aioclient_mock, netz, register_error=(503, "not_ready"))
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    assert result["step_id"] == "discovery_confirm" and result["errors"] == {"base": "cannot_connect"}
    fake.register_error = None
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    assert result["reason"] == "printer_added" and len(entry.subentries) == 1


async def test_printer_set_up_while_the_card_is_open(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, fake, result = await bis_karte(hass, aioclient_mock, netz)
    dazu(hass, entry, printer_sub(GEPRUEFT["serial"].lower()))
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    # ein eigener Grund, nicht das „schon eingerichtet“ des Kontos
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "printer_already_added"
    assert fake.registered == []


async def test_entry_not_loaded_aborts(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, fake, result = await bis_karte(hass, aioclient_mock, netz)
    await hass.config_entries.async_unload(entry.entry_id)
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "not_loaded"
    assert fake.registered == [] and entry.subentries == {}


async def test_secrets_stay_out_of_results_and_log(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _, _, result = await bis_karte(hass, aioclient_mock, netz)
    netz.lesen.side_effect = CodeFalsch()
    result = await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    ergebnis = json.dumps(result.get("description_placeholders") or {}) + json.dumps(result["errors"])
    assert CODE not in ergebnis and "GEHEIMESZERTIFIKAT" not in ergebnis
    netz.lesen.side_effect = RuntimeError(f"Adresse {GEPRUEFT['ip']}")
    await weiter(hass, result, {"name": "Werkstatt", "access_code": CODE})
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("custom_components"))
    assert CODE not in ours and GEPRUEFT["ip"] not in ours


# Klipper


def fremd(aioclient_mock: AiohttpClientMocker) -> None:
    """Ein zweiter Klipper-Drucker, der nicht antwortet, damit sein Leser im Hintergrund ruhig bleibt."""
    aioclient_mock.get(re.compile(r"http://192\.168\.1\.99:7125/.*"), exc=aiohttp.ClientConnectionError())


async def klipper_karte(hass, aioclient_mock, netz, geprueft=("Snapmaker U1",), **attrs):
    netz.klipper.return_value = [FUND]
    entry, fake = await setup_lan(hass, aioclient_mock, capabilities=caps(bambu=False, geprueft=geprueft), **attrs)
    await lauf(hass)
    assert len(karten(hass)) == 1
    return entry, fake, await karte_oeffnen(hass)


async def test_klipper_card_adds_the_printer(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, fake, result = await klipper_karte(hass, aioclient_mock, netz)
    [karte] = karten(hass)
    assert karte["context"]["unique_id"] == "klipper-snapmaker-u1"
    netz.klipper.assert_awaited_once()
    assert netz.klipper.await_args.args[1] == 3.0
    assert result["step_id"] == "discovery_confirm" and felder(result) == {"name"}
    assert result["description_placeholders"]["address"] == f"{KLIPPER_HOST}:7125"
    assert suggested(result, "name") == "snapmaker-u1"

    result = await weiter(hass, result, {"name": "U1 Werkstatt"})
    assert result["reason"] == "printer_added"
    [sub] = entry.subentries.values()
    assert dict(sub.data) == {
        "vendor": "klipper",
        "key": sub.unique_id,
        "host": KLIPPER_HOST,
        "port": 7125,
        "model": "Snapmaker U1",
        "hostname": "snapmaker-u1",
        "record_prints": 0,
    }
    assert fake.klipper_registered[0]["name"] == "U1 Werkstatt" and fake.klipper_registered[0]["key"] == sub.unique_id
    await hass.async_block_till_done()
    assert conn(hass, entry, sub.unique_id).state == "reading"


async def test_klipper_wrong_key_shows_the_optional_field(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, _, result = await klipper_karte(hass, aioclient_mock, netz)
    netz.moon.status = 401
    result = await weiter(hass, result, {"name": "U1"})
    assert result["errors"] == {"api_key": "wrong_key"}
    key = next(k for k in result["data_schema"].schema if str(k) == "api_key")
    assert key.__class__.__name__ == "Optional"
    netz.moon.status = None
    result = await weiter(hass, result, {"name": "U1", "api_key": f" {KLIPPER_API_KEY} "})
    assert result["reason"] == "printer_added"
    assert next(iter(entry.subentries.values())).data["api_key"] == KLIPPER_API_KEY
    assert KLIPPER_API_KEY in netz.moon.keys


async def test_klipper_unreachable_is_a_general_error(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    _, _, result = await klipper_karte(hass, aioclient_mock, netz)
    netz.moon.exc = aiohttp.ClientError()
    result = await weiter(hass, result, {"name": "U1"})
    assert result["step_id"] == "discovery_confirm" and set(result["errors"]) == {"base"}


async def test_klipper_beta_asks_for_the_recording(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, _, result = await klipper_karte(hass, aioclient_mock, netz, geprueft=())
    result = await weiter(hass, result, {"name": "U1"})
    assert result["step_id"] == "discovery_record" and result["description_placeholders"] == {"model": "Snapmaker U1"}
    result = await weiter(hass, result, {"record": "yes"})
    assert result["reason"] == "printer_added"
    assert next(iter(entry.subentries.values())).data["record_prints"] == 3


@pytest.mark.parametrize(
    "sub",
    [klipper_sub(host="192.168.1.99", hostname="Snapmaker-U1"), klipper_sub()],
    ids=["gleicher_hostname", "gleiche_adresse"],
)
async def test_klipper_already_set_up_is_not_offered(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz, sub
) -> None:
    netz.klipper.return_value = [FUND]
    fremd(aioclient_mock)
    await setup_lan(hass, aioclient_mock, subs=[sub], capabilities=caps(bambu=False))
    suche = await lauf(hass)
    assert karten(hass) == [] and suche.zahlen == {"klipper": 1, "klipper_neu": 0}


async def test_klipper_same_hostname_found_while_reading_aborts(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    # unter anderem Namen und anderer Adresse gefunden, Moonraker nennt dann denselben Hostnamen
    fremd(aioclient_mock)
    entry, _ = await setup_lan(
        hass, aioclient_mock, subs=[klipper_sub(host="192.168.1.99", hostname="snapmaker-u1")], capabilities=caps(bambu=False)
    )
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_INTEGRATION_DISCOVERY},
        data={
            "entry_id": entry.entry_id,
            "vendor": "klipper",
            "mdns": "anderer-name",
            "ip": KLIPPER_HOST,
            "port": 7125,
            "model": None,
            "name": "anderer-name",
            "connect": None,
            "verified_models": ["Snapmaker U1"],
        },
    )
    pruefe(result)
    result = await weiter(hass, result, {"name": "U1"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "printer_already_added"
    assert len(entry.subentries) == 1


# Betriebsdaten


async def test_operating_data_carry_found_and_files(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    netz.bambu.return_value = [GEPRUEFT, BETA]
    entry, fake = await setup_lan(hass, aioclient_mock, subs=[printer_sub(GEPRUEFT["serial"])])
    await lauf(hass)
    local = entry.runtime_data.local
    for job, text in (("j1", "printer_offline"), ("j2", "printer_offline"), ("j3", "http_413"), ("j4", "Foo Bar!")):
        local._note(job, text)
    assert await entry.runtime_data.lan.async_send_operating_data()

    [body] = fake.diagnostics_bodies
    assert body["gefunden"] == {"bambu": 2, "bambu_neu": 1}
    assert body["dateien"] == {"printer_offline": 2, "http_413": 1, "foo_bar_": 1}
    # nie Seriennummern, Adressen oder Namen
    for geheim in (GEPRUEFT["serial"], BETA["serial"], BETA["ip"], BETA["name"], "j1"):
        assert geheim not in json.dumps(body)


async def test_operating_data_without_search_has_no_found(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock)
    assert await entry.runtime_data.lan.async_send_operating_data()
    [body] = fake.diagnostics_bodies
    assert "gefunden" not in body and "dateien" not in body


async def test_operating_data_old_server_gets_no_numbers(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz
) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, diagnostics_ohne_zahlen=True)
    await lauf(hass)
    entry.runtime_data.local._note("j1", "printer_offline")
    assert await entry.runtime_data.lan.async_send_operating_data()
    [body] = fake.diagnostics_bodies
    assert not {"gefunden", "dateien", "fehler"} & set(body)


def test_numbers_are_normalised() -> None:
    roh = {"Ä ö": 1, "a b": 2, "a-b": 3, "x" * 60: 5, "riesig": 9_999_999}
    assert zaehler_normal(roh) == {"riesig": 1_000_000, "a_b": 5, "x" * 40: 5, "___": 1}
    assert len(zaehler_normal({f"k{i}": i for i in range(30)})) == 20
    assert zaehler_normal({}) == {}


def test_every_key_used_in_code_has_a_text() -> None:
    code = (COMPONENT / "entdeckung_flow.py").read_text(encoding="utf-8")
    assert set(re.findall(r'reason="(\w+)"', code)) <= set(KONFIG["abort"])
    # anmelden() und anmelden_klipper() geben ihre Gründe als Text zurück
    assert {"not_enabled", "reauth_needed", "cloud_active", "printer_limit", "bridge_active", "klipper_cloud_active"} <= set(
        KONFIG["abort"]
    )
    assert set(re.findall(r'progress_action="(\w+)"', code)) == set(KONFIG["progress"])
    for fehler in ("wrong_code", "code_missing", "cannot_reach", "no_data", "wrong_key", "klipper_no_data", "invalid_name", "cannot_connect"):
        assert fehler in KONFIG["error"]
    ohne_anzeige = {"integration_discovery", "discovery_lesen", "discovery_unbekannt", "discovery_pruefen"}
    for schritt in re.findall(r"async def async_step_(\w+)", code):
        assert schritt in ohne_anzeige or schritt in KONFIG["step"], schritt
    assert KONFIG["flow_title"] == "{name}"
    options = STRINGS["options"]["step"]["settings"]
    assert "discover_printers" in options["data"] and "discover_printers" in options["data_description"]
