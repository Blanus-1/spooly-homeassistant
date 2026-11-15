"""Klipper-Drucker im Heimnetz finden: Moonraker meldet sich per mDNS als _moonraker._tcp.

Nur zuhören über die gemeinsame Instanz von Home Assistant. Alles aus dem Netz ist unbeglaubigt und wird geprüft
und begrenzt.
"""

from __future__ import annotations

import asyncio

from zeroconf import IPVersion, ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser, AsyncServiceInfo

from homeassistant.components.zeroconf import async_get_async_instance
from homeassistant.core import HomeAssistant

from .ftps import lan_address

DIENST = "_moonraker._tcp.local."
MAX_DRUCKER = 20
MAX_NAME = 80
# Millisekunden, die ein gefundener Dienst für Adresse und Port Zeit hat
AUFLOESEN = 2000


async def suche(hass: HomeAssistant, dauer: float = 3.0) -> list[dict]:
    """Hört dauer Sekunden zu und gibt {"name", "host", "port"} je gefundenem Drucker zurück, je Adresse einmal."""
    zc = (await async_get_async_instance(hass)).zeroconf
    namen: list[str] = []

    def gehoert(*, name: str, state_change: ServiceStateChange, **_: object) -> None:
        if state_change is not ServiceStateChange.Removed and name not in namen and len(namen) < MAX_DRUCKER:
            namen.append(name)

    browser = AsyncServiceBrowser(zc, DIENST, handlers=[gehoert])
    try:
        await asyncio.sleep(dauer)
    finally:
        await browser.async_cancel()
    infos = [AsyncServiceInfo(DIENST, name) for name in namen]
    await asyncio.gather(*(info.async_request(zc, AUFLOESEN) for info in infos), return_exceptions=True)

    gefunden: dict[tuple[str, int], dict] = {}
    for info in infos:
        adressen = [a for a in info.parsed_addresses(IPVersion.V4Only) if lan_address(a)]
        port = info.port
        if not adressen or not isinstance(port, int) or not 1 <= port <= 65535:
            continue
        name = "".join(z for z in info.name.removesuffix(f".{DIENST}") if z.isprintable()).strip()[:MAX_NAME]
        gefunden.setdefault((adressen[0], port), {"name": name or None, "host": adressen[0], "port": port})
    return list(gefunden.values())
