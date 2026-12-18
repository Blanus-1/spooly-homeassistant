"""Der Ablauf in Home Assistant: Option, Aufträge holen, Drucker lesen, Ergebnis melden."""

from datetime import timedelta
import json
import logging
from unittest.mock import patch

import pytest

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.config_flow import key_id
from custom_components.spooly.const import (
    CONF_DISCOVER_PRINTERS,
    CONF_LOCAL_BAMBU,
    CONF_OPERATING_DATA,
    DOMAIN,
    UPDATE_INTERVAL,
)
from custom_components.spooly.lokal import bambu_datei
from custom_components.spooly.lokal.bambu_datei import AMBIGUOUS, FOUND, NOT_FOUND, UNCLEAR, UNREACHABLE, Result

from .common import KEY, FakeSpooly, entry_data, printer_sub, setup_lan

CODE = "geheimcode-4711"
IP = "10.0.0.5"
BODY = {"dateiname": "Halter.gcode.3mf", "platte": 1, "slice_info": "<config/>", "datei_zeit": None}
PATCH_READ = "custom_components.spooly.lokal_abgleich.read_printer"
PATCH_KNOCK = "custom_components.spooly.lokal_abgleich.reachable"


@pytest.fixture(autouse=True)
def knock():
    # der Drucker antwortet, wenn ein Test nichts anderes sagt
    with patch(PATCH_KNOCK, return_value=True) as mock:
        yield mock


def lan(*job_ids: str) -> dict:
    return {
        "drucker": [{"serial": "S1", "name": "X1C", "modell": "X1C", "ip": IP, "zugangscode": CODE}],
        "jobs": [{"id": i, "serial": "S1", "print_name": "Halter", "subtask_name": "Halter", "platte": 1} for i in job_ids],
        "hinweis": None,
    }


async def setup(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, option: bool | None = True, **fake_attrs):
    fake = FakeSpooly(aioclient_mock)
    for name, value in fake_attrs.items():
        setattr(fake, name, value)
    # None: keine gespeicherte Wahl, es gilt der Standard
    options = {} if option is None else {CONF_LOCAL_BAMBU: option}
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data(), unique_id=key_id(KEY), options=options)
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, fake


async def tick(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=UPDATE_INTERVAL.total_seconds() + 1))
    await hass.async_block_till_done()


def lan_paths(fake: FakeSpooly) -> list[str]:
    return [p for _, p, _ in fake.requests if p.startswith("/lan/") and p != "/lan/diagnostics"]


def lan_writes(fake: FakeSpooly) -> list[tuple[str, str]]:
    return [(m, p) for m, p, _ in fake.writes if p.startswith("/lan/") and p != "/lan/diagnostics"]


async def test_option_off_does_nothing(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    with patch(PATCH_READ) as read:
        _, fake = await setup(hass, aioclient_mock, option=False, lan=lan("j1"))
        await tick(hass)
    assert lan_paths(fake) == []
    read.assert_not_called()


async def test_option_is_on_by_default(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    with patch(PATCH_READ, return_value={"j1": Result(FOUND, BODY)}) as read:
        entry, fake = await setup(hass, aioclient_mock, option=None, lan=lan("j1"))
        await tick(hass)
    assert fake.lan_queries == [{}, {"codes": "true"}]
    assert read.call_count == 1
    assert entry.runtime_data.local.diagnostics()["enabled"] is True


async def test_saved_off_stays_off(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    with patch(PATCH_READ) as read:
        entry, fake = await setup(hass, aioclient_mock, option=False, lan=lan("j1"))
        await tick(hass)
    assert lan_paths(fake) == []
    read.assert_not_called()
    assert entry.runtime_data.local.diagnostics()["enabled"] is False


async def test_no_open_jobs_means_no_ftps_and_no_codes(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    with patch(PATCH_READ) as read:
        _, fake = await setup(hass, aioclient_mock, lan=lan())
        await tick(hass)
    assert fake.lan_queries == [{}]
    read.assert_not_called()


async def test_diagnostics_show_whether_gcode_grams_went_out(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    cut = BODY | {"bis_abbruch": [{"slicer_id": 1, "gramm": 1.5}]}

    def read(ip, code, jobs, deadline):
        return {j["id"]: Result(FOUND, cut if j["id"] == "j1" else BODY) for j in jobs}

    with patch(PATCH_READ, side_effect=read):
        entry, _ = await setup(hass, aioclient_mock, lan=lan("j1", "j2"))
        await tick(hass)
    jobs = {j["id"]: j["gcode"] for j in entry.runtime_data.local.diagnostics()["jobs"]}
    assert jobs == {"j1": True, "j2": False}


async def test_booked_job_is_reported_once(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    with patch(PATCH_READ, return_value={"j1": Result(FOUND, BODY)}) as read:
        _, fake = await setup(hass, aioclient_mock, lan=lan("j1"))
        await tick(hass)
        # der Zugangscode wird nur für den Lauf mit Aufträgen geholt
        assert fake.lan_queries == [{}, {"codes": "true"}]
        assert read.call_args.args[:2] == (IP, CODE)
        assert [j["id"] for j in read.call_args.args[2]] == ["j1"]
        assert ("POST", "/lan/bambu/jobs/j1/file", BODY) in [(m, p, d) for m, p, d in fake.writes]

        # erledigt: der nächste Lauf fragt nur die Liste, ohne Codes und ohne Drucker
        await tick(hass)
    assert fake.lan_queries == [{}, {"codes": "true"}, {}]
    assert read.call_count == 1


async def test_new_job_fetches_codes_exactly_once(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    with patch(PATCH_READ, side_effect=lambda ip, code, jobs, deadline: {j["id"]: Result(FOUND, BODY) for j in jobs}):
        _, fake = await setup(hass, aioclient_mock, lan=lan("j1"))
        await tick(hass)
        fake.lan_queries.clear()
        fake.lan = lan("j1", "j2")
        await tick(hass)
    assert fake.lan_queries == [{}, {"codes": "true"}]
    assert lan_writes(fake) == [("POST", "/lan/bambu/jobs/j1/file"), ("POST", "/lan/bambu/jobs/j2/file")]


async def test_not_found_is_reported(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    with patch(PATCH_READ, return_value={"j1": Result(NOT_FOUND)}):
        _, fake = await setup(hass, aioclient_mock, lan=lan("j1"))
        await tick(hass)
    assert lan_writes(fake) == [("POST", "/lan/bambu/jobs/j1/not-found")]


async def test_ambiguous_fingerprint_is_reported_as_not_found(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    with patch(PATCH_READ, return_value={"j1": Result(NOT_FOUND, detail=AMBIGUOUS)}):
        entry, fake = await setup(hass, aioclient_mock, lan=lan("j1"))
        await tick(hass)
    assert lan_writes(fake) == [("POST", "/lan/bambu/jobs/j1/not-found")]
    assert entry.runtime_data.local.diagnostics()["jobs"] == [{"id": "j1", "result": AMBIGUOUS, "tries": 0, "done": True, "gcode": False}]


@pytest.mark.parametrize("kind", [UNREACHABLE, UNCLEAR])
async def test_gives_up_after_three_tries(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, kind: str) -> None:
    with patch(PATCH_READ, return_value={"j1": Result(kind)}) as read:
        entry, fake = await setup(hass, aioclient_mock, lan=lan("j1"))
        for _ in range(5):
            await tick(hass)
        assert read.call_count == 3
        assert lan_writes(fake) == []
        # nach dem dritten Versuch fragt der Lauf nicht einmal mehr die Codes ab
        assert fake.lan_queries.count({"codes": "true"}) == 3
        assert entry.runtime_data.local.diagnostics()["jobs"] == [{"id": "j1", "result": kind, "tries": 3, "done": True, "gcode": False}]


async def test_printer_off_costs_no_codes_and_no_tries(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, knock) -> None:
    knock.return_value = False
    with patch(PATCH_READ, return_value={"j1": Result(FOUND, BODY)}) as read:
        entry, fake = await setup(hass, aioclient_mock, lan=lan("j1"))
        for _ in range(5):
            await tick(hass)
        # nie mit Codes gefragt, nichts aufgegeben
        assert fake.lan_queries == [{}] * 5
        read.assert_not_called()
        assert entry.runtime_data.local.diagnostics()["jobs"] == [
            {"id": "j1", "result": "printer_offline", "tries": 0, "done": False, "gcode": False}
        ]

        # der Drucker ist wieder an: der Druck wird gelesen
        knock.return_value = True
        await tick(hass)
    assert lan_writes(fake) == [("POST", "/lan/bambu/jobs/j1/file")]


async def test_printer_without_address_is_skipped(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, knock) -> None:
    data = lan("j1")
    data["drucker"][0]["ip"] = None
    with patch(PATCH_READ) as read:
        _, fake = await setup(hass, aioclient_mock, lan=data)
        await tick(hass)
    assert fake.lan_queries == [{}]
    knock.assert_not_called()
    read.assert_not_called()


async def test_missing_code_counts_as_try(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    data = lan("j1")
    data["drucker"][0]["zugangscode"] = None
    with patch(PATCH_READ) as read:
        entry, fake = await setup(hass, aioclient_mock, lan=data)
        for _ in range(5):
            await tick(hass)
    read.assert_not_called()
    assert fake.lan_queries.count({"codes": "true"}) == 3
    assert entry.runtime_data.local.diagnostics()["jobs"] == [{"id": "j1", "result": "no_code", "tries": 3, "done": True, "gcode": False}]


async def test_memory_keeps_at_most_500_ids(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup(hass, aioclient_mock)
    local = entry.runtime_data.local
    for i in range(600):
        local._note(f"j{i}", "gebucht", done=True)
    assert len(local._results) == len(local._done) == 500
    assert "j0" not in local._done and "j599" in local._done


@pytest.mark.parametrize(("status", "code"), [(403, "api_disabled"), (403, "key_kind"), (403, "insufficient_scope")])
async def test_not_enabled_leaves_sensors_alone(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, caplog: pytest.LogCaptureFixture, status: int, code: str
) -> None:
    caplog.set_level(logging.INFO)
    with patch(PATCH_READ) as read:
        entry, fake = await setup(hass, aioclient_mock, lan_error=(status, code))
        await tick(hass)
        await tick(hass)
    assert entry.state is ConfigEntryState.LOADED
    state = hass.states.get(er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_spool-1_remaining_weight"))
    assert state.state not in (STATE_UNAVAILABLE, "unknown")
    # nach dem ersten Fehlschlag wird für diesen Start nichts mehr versucht, die Sensoren laufen weiter
    assert lan_paths(fake) == ["/lan/bambu/jobs"]
    assert len([r for r in caplog.records if "home network" in r.getMessage()]) == 1
    read.assert_not_called()


async def test_api_error_never_breaks_sensors(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    with patch(PATCH_READ, side_effect=ValueError("kaputt")):
        entry, _ = await setup(hass, aioclient_mock, lan=lan("j1"))
        await tick(hass)
        await tick(hass)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.last_update_success


async def test_runs_never_overlap(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, fake = await setup(hass, aioclient_mock, lan=lan("j1"))
    entry.runtime_data.local._running = True
    await tick(hass)
    assert lan_paths(fake) == []


async def test_access_code_stays_out_of_log_and_diagnostics(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, hass_client, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    def refuse(ip: str, code: str):
        raise OSError(f"timed out {ip} {code}")

    # der echte Ablauf, nur die Verbindung scheitert
    def real(ip, code, jobs, deadline):
        return bambu_datei.read_printer(ip, code, jobs, deadline, connect=refuse)

    with patch(PATCH_READ, side_effect=real):
        entry, fake = await setup(hass, aioclient_mock, lan=lan("j1"))
        await tick(hass)
        # auch ein unerwarteter Fehler mit dem Code in der Meldung
        with patch(PATCH_READ, side_effect=RuntimeError(f"{IP} {CODE}")):
            await tick(hass)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["local_bambu"]["jobs"] == [{"id": "j1", "result": UNREACHABLE, "tries": 1, "done": False, "gcode": False}]
    assert diagnostics["local_bambu"]["open_jobs"] == 1
    assert diagnostics["local_bambu"]["last_run"]
    for text in (json.dumps(diagnostics), caplog.text):
        assert CODE not in text
        assert IP not in text


async def test_options_flow(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup(hass, aioclient_mock, option=False)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    # ohne laufenden Mitschnitt gibt es nichts zu beenden
    assert result["menu_options"] == ["settings", "send_diagnostics"]

    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "settings"
    schema = {str(key): key.default() for key in result["data_schema"].schema}
    assert schema == {CONF_LOCAL_BAMBU: False, CONF_DISCOVER_PRINTERS: True, CONF_OPERATING_DATA: True}
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_LOCAL_BAMBU: True, CONF_DISCOVER_PRINTERS: False, CONF_OPERATING_DATA: False}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {CONF_LOCAL_BAMBU: True, CONF_DISCOVER_PRINTERS: False, CONF_OPERATING_DATA: False}


async def test_options_flow_default_is_on_without_saved_choice(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    entry, _ = await setup(hass, aioclient_mock, option=None)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    schema = {str(key): key.default() for key in result["data_schema"].schema}
    assert schema == {CONF_LOCAL_BAMBU: True, CONF_DISCOVER_PRINTERS: True, CONF_OPERATING_DATA: True}


async def test_options_stop_recording(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, leser) -> None:
    subs = [printer_sub(record_prints=3), printer_sub("00M00A000000009", "Zweiter", record_prints=2)]
    entry, _ = await setup_lan(hass, aioclient_mock, subs=subs, options={CONF_LOCAL_BAMBU: True})
    drucker = list(entry.runtime_data.lan.drucker.values())
    assert [d.record_left for d in drucker] == [3, 2]

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == ["settings", "stop_recording", "send_diagnostics"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "stop_recording"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "recording_stopped"
    assert [d.record_left for d in drucker] == [0, 0]
    # die Optionen bleiben, wie sie waren
    assert entry.options == {CONF_LOCAL_BAMBU: True}

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "stop_recording" not in result["menu_options"]


async def test_options_send_diagnostics(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, leser) -> None:
    entry, fake = await setup_lan(hass, aioclient_mock, subs=[printer_sub()])
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "send_diagnostics"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "diagnostics_sent"
    assert len(fake.diagnostics_bodies) == 1
    # die Optionen bleiben, wie setup_lan sie gesetzt hat
    assert entry.options == {CONF_LOCAL_BAMBU: False}


async def test_options_send_diagnostics_fails(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, leser) -> None:
    entry, fake = await setup_lan(
        hass, aioclient_mock, subs=[printer_sub()], options={CONF_OPERATING_DATA: False}
    )
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "send_diagnostics"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "diagnostics_failed"
    assert fake.diagnostics_bodies == []


async def test_options_entry_not_loaded(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data(), unique_id=key_id(KEY), options={"local_bambu": False})
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["menu_options"] == ["settings", "send_diagnostics"]
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "send_diagnostics"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "entry_not_loaded"
