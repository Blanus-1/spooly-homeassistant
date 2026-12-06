"""Fehlerzähler und User-Agent des Clients."""

import pytest

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.api import SpoolyClient, SpoolyError
from custom_components.spooly.const import DEFAULT_URL, VERSION

from .common import KEY, FakeSpooly


def make(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> tuple[FakeSpooly, SpoolyClient]:
    return FakeSpooly(aioclient_mock), SpoolyClient(async_get_clientsession(hass), KEY, DEFAULT_URL)


async def test_user_agent(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    fake, client = make(hass, aioclient_mock)
    await client.get_me()
    agent = fake.requests[0][2]["User-Agent"]
    assert agent == f"Spooly-HA/{VERSION} HomeAssistant/{HA_VERSION}"
    assert agent.startswith(f"Spooly-HA/{VERSION} ")


async def test_paths_become_templates(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    fake, client = make(hass, aioclient_mock)
    fake.fail(500, "boom")
    with pytest.raises(SpoolyError):
        await client.set_weight("123", 10, None)
    with pytest.raises(SpoolyError):
        await client.remove_klipper_printer("voron")
    with pytest.raises(SpoolyError):
        await client.send_bambu_state("01P00A000000001", {})

    assert {e["abruf"] for e in client.fehler_liste()} == {
        "POST /spools/{id}/weight",
        "DELETE /lan/klipper/printers/{id}",
        "POST /lan/bambu/printers/{id}/state",
    }
    dump = str(client.fehler_liste())
    for secret in ("123", "voron", "01P00A000000001"):
        assert secret not in dump


async def test_same_error_is_counted(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    fake, client = make(hass, aioclient_mock)
    fake.fail(422, "invalid_input")
    for _ in range(2):
        with pytest.raises(SpoolyError):
            await client.get_orders()
    assert client.fehler_liste() == [{"abruf": "GET /orders", "status": 422, "code": "invalid_input", "anzahl": 2}]


async def test_at_most_twenty_keys(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    fake, client = make(hass, aioclient_mock)
    # 21 verschiedene Status, keiner davon hat im Client eine Sonderbehandlung
    for status in range(450, 471):
        fake.fail(status, "x")
        with pytest.raises(SpoolyError):
            await client.get_me()
    assert len(client.fehler_liste()) == 20
    assert 470 not in {e["status"] for e in client.fehler_liste()}
    # ein bekannter Schlüssel zählt weiter
    fake.fail(450, "x")
    with pytest.raises(SpoolyError):
        await client.get_me()
    assert next(e for e in client.fehler_liste() if e["status"] == 450)["anzahl"] == 2


async def test_reset_removes_only_what_was_sent(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    fake, client = make(hass, aioclient_mock)
    for status in (500, 500, 502):
        fake.fail(status, "boom")
        with pytest.raises(SpoolyError):
            await client.get_me()
    gesendet = client.fehler_liste()
    assert [e["anzahl"] for e in gesendet] == [2, 1]
    # kommt während des Sendens dazu
    fake.fail(500, "boom")
    with pytest.raises(SpoolyError):
        await client.get_me()
    client.fehler_zuruecksetzen(gesendet)
    assert client.fehler_liste() == [{"abruf": "GET /me", "status": 500, "code": "boom", "anzahl": 1}]
