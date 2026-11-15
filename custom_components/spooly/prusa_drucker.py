"""Lokal gelesene Prusa-Drucker (PrusaLink): wie ein Klipper-Drucker, nur verfolgt Home Assistant jeden Druck selbst.

Der Drucker hat keinen Verlauf und sagt nur, was gerade läuft. Den laufenden Druck merkt sich der Store (`laufend`),
fertige Drucke bleiben dort (`offen`), bis Spooly sie angenommen hat. Takt, Pausen, Mitschnitt und die Antworten von
Spooly kommen von KlipperDrucker. Nur lesen. Adresse und Zugang bleiben in Home Assistant, bei Netzwerkfehlern steht
in den Logs nur der Typname.
"""

from __future__ import annotations

import time
from typing import Any

from homeassistant.config_entries import ConfigSubentry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_API_KEY, CONF_HOST, CONF_MODEL, CONF_PORT, CONF_TOOLS, DEFAULT_PRUSA_PORT, VENDOR_PRUSA
from .klipper_drucker import KlipperDrucker
from .lokal.klipper_stand import AKTIV, MAX_DRUCKE
from .lokal.moonraker import KeineDaten, NichtErreichbar
from .lokal.prusa_stand import datei_pfad, kennung, mit_datei, mitschnitt, prusa_stand, schritt
from .lokal.prusalink import PrusaLink

# so viele fertige Drucke hält der Store, solange Spooly sie nicht annimmt
# shortcut: nach 100 offenen Drucken fallen die ältesten heraus, bei Bedarf mehr oder Meldung an den Nutzer
OFFEN_MAX = 100


class PrusaDrucker(KlipperDrucker):
    """Ein Prusa mit PrusaLink, der in einem Unter-Eintrag steht."""

    vendor = VENDOR_PRUSA
    hersteller_name = "Prusa"
    # der Drucker hat keinen Verlauf: ein Druck, der in der Pause endet, wäre sonst nicht zu sehen
    _liest_in_pause = True

    def aktualisiere(self, subentry: ConfigSubentry, eintrag: dict[str, Any]) -> None:
        super().aktualisiere(subentry, eintrag)
        # laufender Druck und fertige Drucke überleben den Neustart von Home Assistant
        if not isinstance(eintrag.get("laufend"), dict):
            eintrag["laufend"] = None
        if not isinstance(eintrag.get("offen"), list):
            eintrag["offen"] = []

    def _zuruecksetzen(self) -> None:
        super()._zuruecksetzen()
        self._link: PrusaLink | None = None
        self._firmware: str | None = None
        # die Antworten für den Mitschnitt
        self._info_roh: Any = None
        self._version_roh: Any = None
        self._datei_roh: Any = None

    @property
    def model(self) -> str | None:
        return self._daten.get(CONF_MODEL)

    @property
    def firmware(self) -> str | None:
        return self._firmware

    async def async_start(self) -> None:
        if self._an:
            return
        self._an = True
        self._zuruecksetzen()
        self._link = PrusaLink(
            async_get_clientsession(self._hass),
            self._daten[CONF_HOST],
            self._daten.get(CONF_PORT, DEFAULT_PRUSA_PORT),
            self._daten.get(CONF_API_KEY),
            self._daten.get(CONF_USERNAME),
            self._daten.get(CONF_PASSWORD),
        )
        self._melde()
        # das Netzwerk bleibt aus dem Setup heraus: Anmelden und der erste Stand laufen in der Aufgabe
        self._anstossen()

    async def _frage(self, pfad: str, params: dict[str, Any] | None = None) -> Any:
        """Antwort von PrusaLink, bei unerwarteter Antwort None. Nicht erreichbar und falscher Zugang werfen."""
        assert self._link is not None
        try:
            return await self._link.get(pfad)
        except KeineDaten:
            return None

    async def _anmelden(self) -> bool:
        self._version_roh = await self._frage("/api/version")
        self._info_roh = await self._frage("/api/v1/info")
        self._hostname, self._firmware = kennung(self._info_roh, self._version_roh)
        # Modell und Firmware sind jetzt bekannt
        self._melde()
        antwort = await self._spooly(
            self._client.register_prusa_printer, self.kennung, self.name, self._hostname, self._firmware, self.model
        )
        self._angemeldet = antwort is not None
        return self._angemeldet

    async def _lesen(self) -> None:
        jetzt = time.time()
        status = await self._frage("/api/v1/status")
        job = await self._frage("/api/v1/job")
        if not isinstance(status, dict) or not isinstance(status.get("printer"), dict):
            # keine Antwort wie von PrusaLink: der gemerkte Druck bleibt
            raise NichtErreichbar("KeineDaten")
        self._zaehler["polls"] += 1
        self._letzter_poll = jetzt
        self._verbindung_setzen("ok")

        alt = self._eintrag["laufend"]
        laufend, fertig = schritt(alt, status, job, jetzt)
        if laufend is not None and not laufend.get("geholt"):
            # die Datei-Info einmal je Druck: Gramm und Werkstoff je Werkzeug
            pfad = datei_pfad(job)
            if pfad:
                self._datei_roh = await self._frage(pfad)
                laufend = mit_datei(laufend, self._datei_roh)
        offen = (self._eintrag["offen"] + fertig)[-OFFEN_MAX:]
        if laufend != alt or fertig:
            self._eintrag["laufend"], self._eintrag["offen"] = laufend, offen
            # Beginn und Ende sofort auf die Platte, die Druckzeit zwischendurch verzögert
            self._speichern(bool(fertig) or alt is None)

        zu_senden = offen[:MAX_DRUCKE]
        stand = prusa_stand(status, job, self._firmware, self._daten.get(CONF_TOOLS, 1), zu_senden)
        aktiv = stand.get("printer_state") in AKTIV
        self._zustand = stand.get("printer_state")
        self._druckende_merken(stand, aktiv)
        if self._faellig(stand, aktiv, zu_senden, jetzt):
            raw = (
                mitschnitt(self._info_roh, self._version_roh, status, job, self._datei_roh)
                if self.record_left > 0
                else {}
            )
            await self._abschicken(stand, stand, zu_senden, raw)

    def _faellig(self, stand: dict[str, Any], aktiv: bool, offene: list[Any], jetzt: float) -> bool:
        return jetzt >= self._pause_bis and super()._faellig(stand, aktiv, offene, jetzt)

    def _merke(self, drucke: list[dict[str, Any]]) -> None:
        """Spooly hat die Drucke angenommen: erst jetzt fallen sie aus dem Store."""
        angenommen = {j["job_id"] for j in drucke}
        self._eintrag["offen"] = [j for j in self._eintrag["offen"] if j["job_id"] not in angenommen]

    async def _stand_an_spooly(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._client.send_prusa_state(self.kennung, body)
