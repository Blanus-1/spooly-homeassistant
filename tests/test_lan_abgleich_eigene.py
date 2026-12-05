"""Gramm aus der Druckdatei für Drucker, die Home Assistant selbst im Heimnetz liest."""

from datetime import timedelta
import json
import logging
from unittest.mock import patch

import pytest

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.diagnostics import get_diagnostics_for_config_entry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.config_flow import key_id
from custom_components.spooly.const import DOMAIN, UPDATE_INTERVAL
from custom_components.spooly.lokal import bambu_datei
from custom_components.spooly.lokal.bambu_datei import FOUND, Result

from .common import (
    KEY,
    PRINTER_CERT,
    PRINTER_CODE,
    PRINTER_HOST,
    PRINTER_SERIAL as S,
    FakeSpooly,
    entry_data,
    printer_sub,
)

BODY = {"dateiname": "Halter.gcode.3mf", "platte": 1, "slice_info": "<config/>", "datei_zeit": None}
CLOUD_IP, CLOUD_CODE = "10.0.0.9", "cloudcode-1"
PATCH_READ = "custom_components.spooly.lokal_abgleich.read_printer"
PATCH_KNOCK = "custom_components.spooly.lokal_abgleich.reachable"


@pytest.fixture(autouse=True)
def knock():
    with patch(PATCH_KNOCK, return_value=True) as mock:
        yield mock


def ha_printer(serial: str = S) -> dict:
    # so nennt der Server einen Drucker, den Home Assistant liest: ohne Adresse und Zugangscode
    return {"serial": serial, "name": "X1C Keller", "modell": "X1C", "ip": None, "zugangscode": None, "quelle": "home_assistant"}


def cloud_printer() -> dict:
    return {"serial": "CLOUD001", "name": "A1", "modell": "A1", "ip": CLOUD_IP, "zugangscode": CLOUD_CODE, "quelle": "cloud"}


def job(job_id: str, serial: str = S) -> dict:
    return {"id": job_id, "serial": serial, "print_name": "Halter", "subtask_name": "Halter", "platte": 1}


async def setup(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, lan: dict, subs=None, options=None):
    fake = FakeSpooly(aioclient_mock)
    fake.lan = lan
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=entry_data(),
        unique_id=key_id(KEY),
        options={"local_bambu": False} if options is None else options,
        subentries_data=[printer_sub()] if subs is None else subs,
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, fake


async def run(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=UPDATE_INTERVAL.total_seconds() + 1))
    await hass.async_block_till_done()


async def test_own_printer_is_read_with_own_data_and_no_codes(hass: HomeAssistant, aioclient_mock, leser, knock) -> None:
    lan = {"drucker": [ha_printer()], "jobs": [job("j1")], "hinweis": None}
    with patch(PATCH_READ, return_value={"j1": Result(FOUND, BODY)}) as read:
        _, fake = await setup(hass, aioclient_mock, lan)
        await run(hass)

    # ohne die Option local_bambu, nur wegen des Unter-Eintrags; die Codes werden nie beim Server geholt
    assert fake.lan_queries == [{}]
    knock.assert_called_once_with(PRINTER_HOST)
    assert read.call_args.args[:2] == (PRINTER_HOST, PRINTER_CODE)
    assert [j["id"] for j in read.call_args.args[2]] == ["j1"]
    assert read.call_args.kwargs == {"certs": [PRINTER_CERT]}
    assert ("POST", "/lan/bambu/jobs/j1/file", BODY) in fake.writes


async def test_mixed_account_asks_server_for_codes(hass: HomeAssistant, aioclient_mock, leser) -> None:
    lan = {"drucker": [ha_printer(), cloud_printer()], "jobs": [job("j1"), job("j2", "CLOUD001")], "hinweis": None}
    with patch(
        PATCH_READ, side_effect=lambda ip, code, jobs, deadline, certs=None: {j["id"]: Result(FOUND, BODY) for j in jobs}
    ) as read:
        _, fake = await setup(hass, aioclient_mock, lan)
        await run(hass)

    assert fake.lan_queries == [{}, {"codes": "true"}]
    calls = {c.args[0]: c for c in read.call_args_list}
    assert calls[PRINTER_HOST].args[1] == PRINTER_CODE and calls[PRINTER_HOST].kwargs == {"certs": [PRINTER_CERT]}
    assert calls[CLOUD_IP].args[1] == CLOUD_CODE and calls[CLOUD_IP].kwargs == {}


async def test_cloud_only_account_stays_as_before(hass: HomeAssistant, aioclient_mock, leser) -> None:
    lan = {"drucker": [cloud_printer()], "jobs": [job("j2", "CLOUD001")], "hinweis": None}
    with patch(PATCH_READ, return_value={"j2": Result(FOUND, BODY)}) as read:
        _, fake = await setup(hass, aioclient_mock, lan, subs=[], options={"local_bambu": True})
        await run(hass)
    assert fake.lan_queries == [{}, {"codes": "true"}]
    assert read.call_args.args[:2] == (CLOUD_IP, CLOUD_CODE)


async def test_own_printer_without_subentry_has_no_address(hass: HomeAssistant, aioclient_mock, leser, knock) -> None:
    lan = {"drucker": [ha_printer()], "jobs": [job("j1")], "hinweis": None}
    with patch(PATCH_READ) as read:
        entry, fake = await setup(hass, aioclient_mock, lan, subs=[], options={"local_bambu": True})
        await run(hass)
    assert fake.lan_queries == [{}]
    knock.assert_not_called()
    read.assert_not_called()
    assert entry.runtime_data.local.diagnostics()["jobs"] == [{"id": "j1", "result": "no_address", "tries": 0, "done": False, "gcode": False}]


async def test_other_serial_in_subentry_is_not_used(hass: HomeAssistant, aioclient_mock, leser, knock) -> None:
    lan = {"drucker": [ha_printer()], "jobs": [job("j1")], "hinweis": None}
    with patch(PATCH_READ) as read:
        await setup(hass, aioclient_mock, lan, subs=[printer_sub("01P00A000000009")])
        await run(hass)
    read.assert_not_called()
    knock.assert_not_called()


async def test_printer_off_waits(hass: HomeAssistant, aioclient_mock, leser, knock) -> None:
    knock.return_value = False
    lan = {"drucker": [ha_printer()], "jobs": [job("j1")], "hinweis": None}
    with patch(PATCH_READ) as read:
        entry, fake = await setup(hass, aioclient_mock, lan)
        await run(hass)
    read.assert_not_called()
    assert entry.runtime_data.local.diagnostics()["jobs"] == [{"id": "j1", "result": "printer_offline", "tries": 0, "done": False, "gcode": False}]


async def test_option_off_and_no_subentry_does_nothing(hass: HomeAssistant, aioclient_mock, leser) -> None:
    lan = {"drucker": [ha_printer()], "jobs": [job("j1")], "hinweis": None}
    with patch(PATCH_READ) as read:
        _, fake = await setup(hass, aioclient_mock, lan, subs=[])
        await run(hass)
    assert [p for _, p, _ in fake.requests if p.startswith("/lan/") and p != "/lan/diagnostics"] == []
    read.assert_not_called()


def test_real_read_passes_certs_to_connect() -> None:
    seen = []

    def connect(ip, code, certs=None):
        seen.append((ip, code, certs))
        raise OSError("weg")

    results = bambu_datei.read_printer(PRINTER_HOST, PRINTER_CODE, [job("j1")], 10**12, connect=connect, certs=[PRINTER_CERT])
    assert seen == [(PRINTER_HOST, PRINTER_CODE, [PRINTER_CERT])]
    assert results["j1"].kind == bambu_datei.UNREACHABLE


async def test_own_code_stays_out_of_log_and_diagnostics(
    hass: HomeAssistant, aioclient_mock, leser, hass_client, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)

    def refuse(ip, code, certs=None):
        raise OSError(f"timed out {ip} {code}")

    def real(ip, code, jobs, deadline, certs=None):
        return bambu_datei.read_printer(ip, code, jobs, deadline, connect=refuse, certs=certs)

    lan = {"drucker": [ha_printer()], "jobs": [job("j1")], "hinweis": None}
    with patch(PATCH_READ, side_effect=real):
        entry, _ = await setup(hass, aioclient_mock, lan)
        await run(hass)
        with patch(PATCH_READ, side_effect=RuntimeError(f"{PRINTER_HOST} {PRINTER_CODE}")):
            await run(hass)
    diagnostics = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert diagnostics["local_bambu"]["jobs"] == [{"id": "j1", "result": "unreachable", "tries": 1, "done": False, "gcode": False}]
    for text in (json.dumps(diagnostics), caplog.text):
        for secret in (PRINTER_CODE, PRINTER_HOST, "GEHEIMESZERTIFIKAT"):
            assert secret not in text
