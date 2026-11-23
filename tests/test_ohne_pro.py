"""Konto ohne Pro: nur /me wird abgerufen, die Drucker im Heimnetz laufen trotzdem."""

import json
from pathlib import Path

import pytest

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from .common import PRINTER_SERIAL as S, printer_sub, setup_lan
from .test_drucker import conn
from .test_drucker_flow import GEPRUEFT, bis_ergebnis, configure, netz, start  # noqa: F401
from .test_integration import entity_id, low, refresh, weight
from .test_repairs import check_abort, open_fix, removed_printer
from .test_services import call, setup_entry as setup_services, spool_device

STRINGS = json.loads(
    (Path(__file__).parents[1] / "custom_components" / "spooly" / "strings.json").read_text(encoding="utf-8")
)


def lan_free(paths: list[str]) -> list[str]:
    """Die Pfade ohne die für Drucker im Heimnetz, die auch ohne Pro frei sind."""
    return [p for p in paths if not p.startswith("/lan/")]


def reauth_flows(hass: HomeAssistant, entry) -> list:
    return list(entry.async_get_active_flows(hass, {SOURCE_REAUTH}))


async def test_free_account_loads_and_reads_only_me(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, free=True)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.data.free

    assert set(lan_free(fake.paths)) == {"/me"}
    assert entity_id(hass, "sensor", entry, "spool-1_remaining_weight") is None
    assert entity_id(hass, "binary_sensor", entry, "spool-1_low") is None
    # Statistik gibt es ohne Pro nicht: nicht verfügbar statt unbekannt
    assert hass.states.get(entity_id(hass, "sensor", entry, "filament_month")).state == STATE_UNAVAILABLE
    assert hass.states.get(entity_id(hass, "sensor", entry, "stock_value")).state == STATE_UNAVAILABLE

    # auch der nächste Abruf fragt nur /me
    await refresh(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert fake.paths.count("/me") >= 2
    assert set(lan_free(fake.paths)) == {"/me"}


async def test_local_printer_runs_without_pro(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, leser) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, subs=[printer_sub()], free=True)
    assert entry.state is ConfigEntryState.LOADED
    [lese] = leser.instances
    assert lese.started

    lese.on_status("connected")
    lese.on_print({"gcode_state": "RUNNING"})
    await hass.async_block_till_done()

    assert [b["print"]["gcode_state"] for b in fake.states[S] if b["print"]] == ["RUNNING"]
    assert conn(hass, entry).state == "reading"


async def test_pro_comes_and_goes_without_reload(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, free=True)
    coordinator = entry.runtime_data
    assert entity_id(hass, "sensor", entry, "spool-1_remaining_weight") is None

    # Pro kommt dazu: die Entitäten entstehen beim nächsten Abruf, ohne Neuladen
    fake.free = False
    await refresh(hass)
    assert entry.runtime_data is coordinator
    assert weight(hass, entry).state == "800.0"
    assert low(hass, entry).state == STATE_OFF
    assert hass.states.get(entity_id(hass, "sensor", entry, "filament_month")).state != STATE_UNAVAILABLE
    assert hass.states.get(entity_id(hass, "sensor", entry, "stock_value")).state != STATE_UNAVAILABLE

    # Pro endet: Spulen und Statistik sind nicht verfügbar, der Eintrag bleibt geladen
    fake.free = True
    await refresh(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert weight(hass, entry).state == STATE_UNAVAILABLE
    assert low(hass, entry).state == STATE_UNAVAILABLE
    assert hass.states.get(entity_id(hass, "sensor", entry, "filament_month")).state == STATE_UNAVAILABLE


async def test_service_without_pro_says_pro_expired(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, fake = await setup_services(hass, aioclient_mock)
    fake.free = True
    await refresh(hass)
    assert entry.runtime_data.data.free

    with pytest.raises(ServiceValidationError) as err:
        await call(hass, "refill", {"device_id": spool_device(hass, entry), "grams": 10})
    assert err.value.translation_key == "pro_expired"
    assert "pro_expired" in STRINGS["exceptions"]


async def test_dialog_without_follow_right_asks_for_new_sign_in(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, free=True)
    fake.me["can_follow"] = False
    await entry.runtime_data.async_refresh()

    result = await start(hass, entry)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_needed"
    await hass.async_block_till_done()
    assert len(reauth_flows(hass, entry)) == 1
    # gefragt wurde Spooly nicht mehr
    assert "/lan/capabilities" not in fake.paths


async def test_dialog_without_can_follow_field_runs_normally(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    # ältere Server kennen das Feld nicht
    entry, fake = await setup_lan(hass, aioclient_mock)
    del fake.me["can_follow"]
    await entry.runtime_data.async_refresh_all()
    await hass.async_block_till_done()
    assert "can_follow" not in entry.runtime_data.data.me

    result = await start(hass, entry)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user"
    await hass.async_block_till_done()
    assert not reauth_flows(hass, entry)


async def test_register_without_right_asks_for_new_sign_in(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, netz  # noqa: F811
) -> None:
    netz.suche.return_value = [GEPRUEFT]
    entry, fake = await setup_lan(hass, aioclient_mock, register_error=(403, "insufficient_scope"))
    result = await bis_ergebnis(hass, entry, GEPRUEFT)
    result = await configure(hass, result, {"name": "Nebenan"})

    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_needed"
    await hass.async_block_till_done()
    assert len(reauth_flows(hass, entry)) == 1
    assert not entry.subentries


async def test_readd_without_right_asks_for_new_sign_in(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake, sub_id = await removed_printer(
        hass, aioclient_mock, leser, register_error=(403, "insufficient_scope")
    )
    manager, result = await open_fix(hass, sub_id)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})

    check_abort(result, "reauth_needed")
    await hass.async_block_till_done()
    assert len(reauth_flows(hass, entry)) == 1
    assert sub_id in entry.subentries
