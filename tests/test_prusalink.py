"""Der HTTP-Client für PrusaLink: nur GET, Zugang je Abfrage, keine Adresse in Fehlern."""

import asyncio
from typing import Any

import aiohttp
import pytest

from custom_components.spooly.lokal.moonraker import KeineDaten, NichtErreichbar, SchluesselFalsch
from custom_components.spooly.lokal.prusalink import PrusaLink


class _Antwort:
    def __init__(self, status: int = 200, daten: Any = None, fehler: Exception | None = None) -> None:
        self.status, self._daten, self._fehler = status, daten, fehler

    async def __aenter__(self) -> "_Antwort":
        if self._fehler:
            raise self._fehler
        return self

    async def __aexit__(self, *args: Any) -> bool:
        return False

    async def json(self, content_type: Any = None) -> Any:
        if isinstance(self._daten, Exception):
            raise self._daten
        return self._daten


class _Sitzung:
    def __init__(self, antwort: _Antwort) -> None:
        self.antwort, self.aufrufe = antwort, []

    def get(self, url: str, **kwargs: Any) -> _Antwort:
        self.aufrufe.append((url, kwargs))
        return self.antwort


async def test_client_sends_only_get_with_the_api_key_in_the_header() -> None:
    sitzung = _Sitzung(_Antwort(daten={"ok": 1}))
    assert await PrusaLink(sitzung, "drucker.lan", 8080, api_key="geheim").get("/api/version") == {"ok": 1}
    [(url, kwargs)] = sitzung.aufrufe
    assert url == "http://drucker.lan:8080/api/version"
    assert kwargs["headers"] == {"Accept": "application/json", "X-Api-Key": "geheim"}
    assert kwargs["middlewares"] is None


async def test_client_login_with_password_uses_digest_per_request_on_the_shared_session() -> None:
    sitzung = _Sitzung(_Antwort(daten={}))
    await PrusaLink(sitzung, "drucker.lan", 80, benutzer="maker", passwort="geheim").get("/api/v1/status")
    [(_, kwargs)] = sitzung.aufrufe
    [digest] = kwargs["middlewares"]
    assert isinstance(digest, aiohttp.DigestAuthMiddleware)
    assert "X-Api-Key" not in kwargs["headers"]


async def test_client_api_key_wins_over_the_password() -> None:
    sitzung = _Sitzung(_Antwort(daten={}))
    await PrusaLink(sitzung, "h", 80, "key", "maker", "geheim").get("/x")
    [(_, kwargs)] = sitzung.aufrufe
    assert kwargs["middlewares"] is None and kwargs["headers"]["X-Api-Key"] == "key"


async def test_client_without_any_login_sends_none() -> None:
    sitzung = _Sitzung(_Antwort(daten={}))
    await PrusaLink(sitzung, "h", 80, None, "maker", None).get("/x")
    [(_, kwargs)] = sitzung.aufrufe
    assert kwargs["middlewares"] is None and "X-Api-Key" not in kwargs["headers"]


async def test_client_brackets_an_ipv6_host() -> None:
    sitzung = _Sitzung(_Antwort(daten={}))
    await PrusaLink(sitzung, "fe80::1", 80).get("/x")
    assert sitzung.aufrufe[0][0] == "http://[fe80::1]:80/x"


async def test_client_user_name_with_a_colon_is_a_wrong_login() -> None:
    with pytest.raises(SchluesselFalsch):
        await PrusaLink(_Sitzung(_Antwort()), "h", 80, benutzer="a:b", passwort="x").get("/x")


@pytest.mark.parametrize("status", [401, 403])
async def test_client_rejected_login(status: int) -> None:
    with pytest.raises(SchluesselFalsch):
        await PrusaLink(_Sitzung(_Antwort(status)), "h", 80).get("/x")


async def test_client_no_content_is_none() -> None:
    assert await PrusaLink(_Sitzung(_Antwort(204)), "h", 80).get("/api/v1/job") is None


@pytest.mark.parametrize("antwort", [_Antwort(404), _Antwort(500), _Antwort(200, ValueError("kein JSON"))])
async def test_client_other_answers_are_no_data(antwort: _Antwort) -> None:
    with pytest.raises(KeineDaten):
        await PrusaLink(_Sitzung(antwort), "h", 80).get("/x")


@pytest.mark.parametrize("fehler", [aiohttp.ClientConnectionError("kein Weg zu 192.168.9.9"), asyncio.TimeoutError()])
async def test_client_network_errors_never_carry_the_address(fehler: Exception) -> None:
    with pytest.raises(NichtErreichbar) as err:
        await PrusaLink(_Sitzung(_Antwort(fehler=fehler)), "192.168.9.9", 80).get("/x")
    assert "192.168.9.9" not in str(err.value)
