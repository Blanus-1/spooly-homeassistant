"""Ein Drucker wird in Spooly entfernt: Reparatur-Meldung, Löschen und Wieder-Anmelden."""

import json
import logging
from pathlib import Path

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.const import DOMAIN

from .common import PRINTER_CODE, PRINTER_HOST, PRINTER_SERIAL as S, printer_sub, setup_lan

FIX_STRINGS = json.loads((Path(__file__).parents[1] / "custom_components" / "spooly" / "strings.json").read_text())[
    "issues"
]["printer_removed"]["fix_flow"]


def issue_of(hass: HomeAssistant, sub_id: str):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"printer_removed_{sub_id}")


async def removed_printer(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, leser, **attrs):
    """Ein Eintrag mit einem Drucker, den Spooly mit 404 als entfernt meldet."""
    assert await async_setup_component(hass, "repairs", {})
    entry, fake = await setup_lan(
        hass, aioclient_mock, subs=[printer_sub()], state_error=(404, "not_found", {}), **attrs
    )
    sub_id = next(iter(entry.subentries))
    leser.instances[0].on_print({"gcode_state": "RUNNING"})
    await hass.async_block_till_done()
    return entry, fake, sub_id


async def open_fix(hass: HomeAssistant, sub_id: str):
    manager = hass.data["repairs"]["flow_manager"]
    result = await manager.async_init(DOMAIN, context={"issue_id": f"printer_removed_{sub_id}"})
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "init"
    assert result["menu_options"] == ["delete", "readd"]
    assert set(result["menu_options"]) <= set(FIX_STRINGS["step"]["init"]["menu_options"])
    return manager, result


def check_abort(result, reason: str) -> None:
    assert result["type"] is FlowResultType.ABORT and result["reason"] == reason
    assert reason in FIX_STRINGS["abort"]


async def test_issue_appears_when_removed_in_spooly(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake, sub_id = await removed_printer(hass, aioclient_mock, leser)
    issue = issue_of(hass, sub_id)
    assert issue.is_fixable and issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_key == "printer_removed"
    assert issue.translation_placeholders == {"name": "X1C Keller"}
    assert issue.data == {"entry_id": entry.entry_id, "subentry_id": sub_id}
    # Name, Adresse und Code stehen nirgends in der Meldung außer dem Namen
    assert PRINTER_CODE not in str(issue) and PRINTER_HOST not in str(issue) and S not in str(issue)


async def test_delete_removes_subentry_and_issue(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake, sub_id = await removed_printer(hass, aioclient_mock, leser)
    manager, result = await open_fix(hass, sub_id)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "delete"})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert not entry.subentries
    assert issue_of(hass, sub_id) is None
    assert fake.removed == [S]


async def test_readd_registers_again_and_restarts(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake, sub_id = await removed_printer(hass, aioclient_mock, leser)
    fake.state_error = None
    manager, result = await open_fix(hass, sub_id)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert fake.registered == [{"serial": S, "name": "X1C Keller", "model": "X1C", "firmware": None}]
    assert issue_of(hass, sub_id) is None
    assert sub_id in entry.subentries
    # derselbe Drucker liest wieder, mit einem neuen Leser
    assert len(leser.instances) == 2 and leser.instances[0].stopped
    assert entry.runtime_data.lan.drucker[sub_id].status != "removed"


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        ((409, "cloud_active"), "cloud_active"),
        ((409, "printer_limit"), "printer_limit"),
        ((403, "api_disabled"), "not_enabled"),
        ((503, "busy"), "cannot_connect"),
        ((500, "boom"), "unknown"),
    ],
)
async def test_readd_failure_aborts_and_keeps_issue(
    hass: HomeAssistant, aioclient_mock, leser, error: tuple, reason: str
) -> None:
    entry, fake, sub_id = await removed_printer(hass, aioclient_mock, leser, register_error=error)
    manager, result = await open_fix(hass, sub_id)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})

    check_abort(result, reason)
    assert result["description_placeholders"] == {"name": "X1C Keller"}
    assert issue_of(hass, sub_id) is not None
    assert len(leser.instances) == 1


async def test_issue_goes_when_subentry_is_removed_elsewhere(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, _, sub_id = await removed_printer(hass, aioclient_mock, leser)
    hass.config_entries.async_remove_subentry(entry, sub_id)
    await hass.async_block_till_done()
    assert issue_of(hass, sub_id) is None


async def test_issue_goes_when_printer_reads_again(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, fake, sub_id = await removed_printer(hass, aioclient_mock, leser)
    assert issue_of(hass, sub_id) is not None
    # neue Daten (zum Beispiel neu verbunden) starten den Drucker neu, Spooly kennt ihn wieder
    fake.state_error = None
    hass.config_entries.async_update_subentry(entry, entry.subentries[sub_id], data={**entry.subentries[sub_id].data, "host": "192.168.1.99"})
    await hass.async_block_till_done()
    assert issue_of(hass, sub_id) is None


async def test_issue_goes_when_entry_is_unloaded(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, _, sub_id = await removed_printer(hass, aioclient_mock, leser)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert issue_of(hass, sub_id) is None


async def test_readd_when_entry_not_loaded(hass: HomeAssistant, aioclient_mock, leser) -> None:
    entry, _, sub_id = await removed_printer(hass, aioclient_mock, leser)
    manager, result = await open_fix(hass, sub_id)
    await hass.config_entries.async_unload(entry.entry_id)
    result = await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})
    check_abort(result, "entry_not_loaded")


async def test_nothing_in_log_but_the_type(hass: HomeAssistant, aioclient_mock, leser, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    entry, fake, sub_id = await removed_printer(hass, aioclient_mock, leser, register_error=(500, "boom"))
    manager, result = await open_fix(hass, sub_id)
    await manager.async_configure(result["flow_id"], {"next_step_id": "readd"})
    # die Meldungen der Integration, nicht der Speicher von Home Assistant
    ours = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("custom_components"))
    assert ours
    for private in (PRINTER_CODE, PRINTER_HOST, S):
        assert private not in ours

