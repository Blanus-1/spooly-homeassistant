"""Kleiner HTTP-Client für Moonraker (Klipper). Adresse und API-Key bleiben hier, in Fehlern steht nie die URL."""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp

ZEIT = aiohttp.ClientTimeout(total=10)


class NichtErreichbar(Exception):
    """Keine Verbindung, Zeitüberschreitung oder Adresse unbrauchbar."""


class SchluesselFalsch(Exception):
    """Moonraker lehnt den API-Key ab (401 oder 403)."""


class KeineDaten(Exception):
    """Eine andere Antwort als erwartet, zum Beispiel 404 oder kein JSON."""


def entpacke(daten: Any) -> Any:
    """Moonraker antwortet als {"result": ...}, alles andere bleibt unverändert."""
    if isinstance(daten, dict) and "result" in daten:
        return daten["result"]
    return daten


class Moonraker:
    def __init__(self, session: aiohttp.ClientSession, host: str, port: int, api_key: str | None = None) -> None:
        self._session = session
        self._basis = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
        self._kopf = {"X-Api-Key": api_key} if api_key else {}

    async def get(self, pfad: str, params: dict[str, Any] | None = None) -> Any:
        try:
            async with self._session.get(f"{self._basis}{pfad}", params=params, headers=self._kopf, timeout=ZEIT, allow_redirects=False) as resp:
                if resp.status in (401, 403):
                    raise SchluesselFalsch
                if resp.status != 200:
                    raise KeineDaten(f"HTTP {resp.status}")
                daten = await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            # die Meldung der Bibliothek enthält die Adresse
            raise NichtErreichbar(type(err).__name__) from err
        except ValueError as err:
            raise KeineDaten("kein JSON") from err
        return entpacke(daten)
