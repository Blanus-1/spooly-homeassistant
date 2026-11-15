"""Liest einen Creality (K1, K2 mit Stock-Firmware) über den WebSocket auf Port 9999. Nur lesen.

Der Drucker schickt von selbst Status (deviceName, hostname, model, state ...). Gefragt wird dreimal mit get: Verlauf,
Dateiliste, CFS. Auf den Herzschlag antwortet das Modul wie die Creality-Apps mit "ok". Mehr geht nie hinaus: kein set,
keine Steuerbefehle. Wie die Spooly-App liest (lib/lan/creality/readK2.ts), mit denselben Zeitgrenzen.
Adresse und Port stehen in keiner Fehlermeldung.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import aiohttp

from .creality_stand import finde, kennung_von
from .moonraker import KeineDaten, NichtErreichbar

PORT = 9999
# Sekunden
VERBINDEN = 4.0
LAUSCHEN = 4.0
ANTWORT = 8.0
# der Drucker schickt Status mehrfach pro Sekunde: so lange wartet jeder Schritt auf eine Nachricht
SCHRITT = 1.0
MAX_NACHRICHT = 16 * 1024 * 1024

# Name im Ergebnis, die Abfrage, die Schlüssel, an denen man die Antwort erkennt
ABFRAGEN = (
    ("verlauf", "reqHistory", ("historyList",)),
    ("dateien", "reqGcodeFile", ("retGcodeFileInfo2", "retGcodeFileInfo")),
    ("cfs", "boxsInfo", ("boxsInfo", "materialBoxs")),
)


def _anfrage(name: str) -> str:
    return json.dumps({"method": "get", "params": {name: 1}}, separators=(",", ":"))


# die einzigen Texte, die dieses Modul senden kann
ERLAUBT = {_anfrage(name) for _, name, _ in ABFRAGEN} | {"ok"}


class _Sitzung:
    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.kennung: list[Any] = []
        self.zu = False
        self.uhr = asyncio.get_running_loop().time

    async def senden(self, text: str) -> None:
        if text not in ERLAUBT:
            raise ValueError("kein erlaubter Text")
        await self.ws.send_str(text)

    async def nachricht(self, sekunden: float) -> Any:
        """Die nächste Textnachricht, None bei Zeitüberschreitung oder wenn der Drucker schließt."""
        try:
            msg = await self.ws.receive(timeout=sekunden)
        except asyncio.TimeoutError:
            return None
        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
            self.zu = True
            return None
        if msg.type != aiohttp.WSMsgType.TEXT:
            return None
        try:
            obj = json.loads(msg.data)
        except ValueError:
            return msg.data
        if isinstance(obj, dict) and obj.get("ModeCode") == "heart_beat":
            await self.senden("ok")
        return obj

    async def lauschen(self, sekunden: float) -> None:
        """Sammelt, was der Drucker von selbst schickt, bis die Kennung komplett ist oder die Zeit abläuft."""
        ende = self.uhr() + sekunden
        while not self.zu and self.uhr() < ende and not all(kennung_von(self.kennung).values()):
            obj = await self.nachricht(min(SCHRITT, ende - self.uhr()))
            if obj is not None:
                self.kennung.append(obj)

    async def frage(self, name: str, schluessel: tuple[str, ...], sekunden: float) -> Any:
        """Fragt einmal und wartet auf die erste Nachricht, die einen der Schlüssel enthält."""
        await self.senden(_anfrage(name))
        ende = self.uhr() + sekunden
        while not self.zu and self.uhr() < ende:
            obj = await self.nachricht(min(SCHRITT, ende - self.uhr()))
            if obj is None:
                continue
            if any(finde(obj, k) is not None for k in schluessel):
                return obj
            self.kennung.append(obj)
        return None


ALLES = tuple(name for name, _, _ in ABFRAGEN)


async def einmal_lesen(
    session: aiohttp.ClientSession, host: str, port: int = PORT, was: tuple[str, ...] = ALLES
) -> dict[str, Any]:
    """Verbinden, mithören, die gewünschten Abfragen stellen (ohne Angabe alle drei), schließen.

    Das Ergebnis: kennung (Liste der Meldungen von selbst) und je gestellter Abfrage die Antwort (None ohne Antwort).
    Wirft NichtErreichbar, und KeineDaten, wenn der Drucker nichts sagt, was ein Creality sagen würde.
    """
    url = f"ws://[{host}]:{port}/" if ":" in host else f"ws://{host}:{port}/"
    try:
        async with asyncio.timeout(VERBINDEN):
            ws = await session.ws_connect(url, max_msg_size=MAX_NACHRICHT)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
        # die Meldung der Bibliothek enthält die Adresse
        raise NichtErreichbar(type(err).__name__) from None
    try:
        s = _Sitzung(ws)
        await s.lauschen(LAUSCHEN)
        antworten: dict[str, Any] = {}
        for name, abfrage, schluessel in ABFRAGEN:
            if name in was:
                antworten[name] = None if s.zu else await s.frage(abfrage, schluessel, ANTWORT)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as err:
        raise NichtErreichbar(type(err).__name__) from None
    finally:
        with contextlib.suppress(aiohttp.ClientError, asyncio.TimeoutError, OSError):
            await ws.close()
    if not any(kennung_von(s.kennung).values()) and not any(a is not None for a in antworten.values()):
        raise KeineDaten("keine Antwort wie von einem Creality")
    return {"kennung": s.kennung, **antworten}
