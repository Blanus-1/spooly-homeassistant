"""Lokal gelesene Creality-Drucker (K1, K2): wie ein Klipper-Drucker, nur das Lesen geht über den WebSocket.

Takt, Wiederholen, Pausen, Mitschnitt und die Drucke, die schon bei Spooly sind, kommen von KlipperDrucker. Nur lesen.
Adresse und Port bleiben in Home Assistant, bei Netzwerkfehlern steht in den Logs nur der Typname.
"""

from __future__ import annotations

import time
from typing import Any

import aiohttp

from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_HOST, CONF_MODEL, CONF_PORT, DEFAULT_CREALITY_PORT, VENDOR_CREALITY
from .klipper_drucker import KlipperDrucker
from .lokal.creality_stand import creality_stand, lies, mitschnitt, modellname, offene_drucke, zustand_von
from .lokal.creality_ws import ALLES, einmal_lesen
from .lokal.klipper_stand import AKTIV, MAX_DRUCKE, info_felder
from .lokal.moonraker import KeineDaten, NichtErreichbar


class CrealityDrucker(KlipperDrucker):
    """Ein Creality mit offenem WebSocket auf Port 9999, der in einem Unter-Eintrag steht."""

    vendor = VENDOR_CREALITY
    hersteller_name = "Creality"

    def _zuruecksetzen(self) -> None:
        super()._zuruecksetzen()
        self._sitzung: aiohttp.ClientSession | None = None
        # die Antworten aus dem Anmelden, damit der erste Takt den Drucker nur einmal fragt
        self._roh: dict[str, Any] | None = None
        self._modell: str | None = None

    @property
    def model(self) -> str | None:
        return self._modell or self._daten.get(CONF_MODEL)

    async def async_start(self) -> None:
        if self._an:
            return
        self._an = True
        self._zuruecksetzen()
        self._sitzung = async_get_clientsession(self._hass)
        self._melde()
        # das Netzwerk bleibt aus dem Setup heraus: Anmelden und der erste Stand laufen in der Aufgabe
        self._anstossen()

    async def _ws_lesen(self, was: tuple[str, ...] = ALLES) -> dict[str, Any]:
        assert self._sitzung is not None
        try:
            return await einmal_lesen(
                self._sitzung, self._daten[CONF_HOST], self._daten.get(CONF_PORT, DEFAULT_CREALITY_PORT), was
            )
        except KeineDaten:
            raise NichtErreichbar("KeineDaten") from None

    async def _anmelden(self) -> bool:
        self._roh = await self._ws_lesen()
        gelesen = lies(self._roh)
        # ein Hostname, der eine IP-Adresse ist, geht nie an Spooly
        self._hostname = info_felder({"hostname": gelesen["hostname"]})[0]
        self._modell = modellname(gelesen)
        # der Name ist jetzt bekannt
        self._melde()
        antwort = await self._spooly(
            self._client.register_creality_printer, self.kennung, self.name, self._hostname, None, self.model
        )
        self._angemeldet = antwort is not None
        return self._angemeldet

    async def _lesen(self) -> None:
        jetzt = time.time()
        # im Takt nur Status, Verlauf und CFS: die Dateiliste kann groß sein und wird nur für neue Drucke gebraucht
        roh, self._roh = self._roh or await self._ws_lesen(("verlauf", "cfs")), None
        self._zaehler["polls"] += 1
        self._letzter_poll = jetzt
        self._verbindung_setzen("ok")
        gelesen = lies(roh)
        self._modell = modellname(gelesen) or self._modell
        zustand = zustand_von(roh["kennung"])
        gemeldet = set(self._eintrag.get("sent") or ())
        offene = offene_drucke(gelesen, gemeldet, zustand == "printing")
        if offene and "dateien" not in roh:
            roh["dateien"] = (await self._ws_lesen(("dateien",))).get("dateien")
            gelesen = lies(roh)
            offene = offene_drucke(gelesen, gemeldet, zustand == "printing")
        stand = creality_stand(gelesen, zustand, offene[:MAX_DRUCKE])
        aktiv = zustand in AKTIV
        self._zustand = zustand
        self._druckende_merken(stand, aktiv)
        if self._faellig(stand, aktiv, offene, jetzt):
            raw = mitschnitt(roh, offene[:MAX_DRUCKE]) if self.record_left > 0 else {}
            await self._abschicken(stand, stand, stand["jobs"], raw)

    async def _stand_an_spooly(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._client.send_creality_state(self.kennung, body)
