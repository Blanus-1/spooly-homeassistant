"""Kleiner HTTP-Client für PrusaLink. Nur GET. Adresse und Zugang bleiben hier, in Fehlern steht nie die URL."""

from __future__ import annotations

import asyncio
from typing import Any

import aiohttp

from .moonraker import KeineDaten, NichtErreichbar, SchluesselFalsch

ZEIT = aiohttp.ClientTimeout(total=10)


class PrusaLink:
    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        port: int,
        api_key: str | None = None,
        benutzer: str | None = None,
        passwort: str | None = None,
    ) -> None:
        self._session = session
        self._basis = f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"
        # ohne Accept antwortet PrusaLink bei Dateien als Text
        self._kopf = {"Accept": "application/json"}
        self._digest: tuple[aiohttp.DigestAuthMiddleware, ...] | None = None
        self._unbrauchbar = False
        if api_key:
            self._kopf["X-Api-Key"] = api_key
        elif passwort:
            # die Anmeldung gilt je Abfrage an der gemeinsamen Sitzung von Home Assistant: keine eigene Sitzung, die offen bleibt
            try:
                self._digest = (aiohttp.DigestAuthMiddleware(benutzer or "", passwort),)
            except ValueError:
                # ein Doppelpunkt im Benutzernamen geht bei Digest nie
                self._unbrauchbar = True

    async def get(self, pfad: str) -> Any:
        """Die Antwort als JSON, None bei 204 (kein Druck). Falscher Zugang und nicht erreichbar werfen."""
        if self._unbrauchbar:
            raise SchluesselFalsch
        try:
            async with self._session.get(
                f"{self._basis}{pfad}", headers=self._kopf, timeout=ZEIT, middlewares=self._digest
            ) as resp:
                if resp.status in (401, 403):
                    raise SchluesselFalsch
                if resp.status == 204:
                    return None
                if resp.status != 200:
                    raise KeineDaten(f"HTTP {resp.status}")
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            # die Meldung der Bibliothek enthält die Adresse
            raise NichtErreichbar(type(err).__name__) from err
        except ValueError as err:
            raise KeineDaten("kein JSON") from err
