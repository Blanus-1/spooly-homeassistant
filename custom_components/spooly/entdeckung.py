"""Bambu- und Klipper-Drucker im Heimnetz suchen und Home Assistant als „Neu entdeckt“ anbieten.

Nur zuhören, es wird nichts gesendet. Eingerichtet wird erst, wenn der Nutzer die Karte bestätigt (siehe entdeckung_flow).
"""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.components.zeroconf import async_get_async_instance
from homeassistant.config_entries import SOURCE_INTEGRATION_DISCOVERY, ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import discovery_flow
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .api import SpoolyError
from .const import CONF_DISCOVER_PRINTERS, DATA_ENTDECKUNG, DOMAIN, VENDOR_BAMBU, VENDOR_KLIPPER
from .drucker_flow import bambu_vorhanden
from .drucker_flow_klipper import klipper_hostnamen, klipper_vorhanden
from .lokal import bambu_suche, klipper_suche

_LOGGER = logging.getLogger(__name__)

START = 120
ABSTAND = timedelta(hours=1)
DAUER_BAMBU = 12.0
DAUER_KLIPPER = 3.0


def kennung_bambu(serial: str) -> str:
    return f"{VENDOR_BAMBU}-{serial.upper()}"


def kennung_klipper(mdns: str) -> str:
    # bei Standardnamen benennt mDNS um, „Ignorieren“ kann dann den falschen Drucker treffen, bewusst so
    return f"{VENDOR_KLIPPER}-{mdns.lower()}"


class Entdeckung:
    """Die Suche einer Home-Assistant-Instanz: erst nach dem Start, dann stündlich."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self.entry = entry
        # Zahlen des letzten Laufs für die Betriebsdaten, None solange keine Suche lief
        self.zahlen: dict[str, int] | None = None
        # Kennung -> Adresse der Karte, die wir zuletzt angeboten haben
        self._angeboten: dict[str, str] = {}
        self._laeuft = False
        self._abmelden: list[CALLBACK_TYPE] = []

    @callback
    def starten(self) -> None:
        self._abmelden.append(async_call_later(self._hass, START, self._lauf))
        self._abmelden.append(async_track_time_interval(self._hass, self._lauf, ABSTAND))

    @callback
    def stoppen(self) -> None:
        while self._abmelden:
            self._abmelden.pop()()
        daten = self._hass.data.get(DOMAIN, {})
        if daten.get(DATA_ENTDECKUNG) is self:
            del daten[DATA_ENTDECKUNG]

    async def _lauf(self, _now: datetime | None = None) -> None:
        if self._laeuft or self._hass.is_stopping:
            return
        self._laeuft = True
        try:
            if self.entry.options.get(CONF_DISCOVER_PRINTERS, True):
                await self._suchen()
            else:
                self.zahlen = None
                self._karten_schliessen(None)
        except Exception as err:  # noqa: BLE001 - die Suche ist nie wichtig genug für einen Fehler
            _LOGGER.debug("Printer discovery failed: %s", type(err).__name__)
        finally:
            self._laeuft = False

    @callback
    def _karten_schliessen(self, kennungen: set[str] | None) -> None:
        """Beendet offene Karten, ohne Angabe alle der Drucker-Entdeckung."""
        fluesse = self._hass.config_entries.flow
        for flow in fluesse.async_progress_by_handler(DOMAIN):
            kennung = flow["context"].get("unique_id")
            if flow["context"].get("source") == SOURCE_INTEGRATION_DISCOVERY and (
                kennungen is None or kennung in kennungen
            ):
                fluesse.async_abort(flow["flow_id"])

    async def _suchen(self) -> None:
        try:
            vendors = (await self.entry.runtime_data.client.get_lan_capabilities()).get("vendors") or {}
        except SpoolyError:
            return
        eintraege = self._hass.config_entries.async_entries(DOMAIN, include_ignore=False)
        zahlen: dict[str, int] = {}
        eingerichtet: set[str] = set()
        karten: dict[str, dict[str, Any]] = {}
        bambu = vendors.get(VENDOR_BAMBU) or {}
        if bambu.get("enabled") is True:
            vorhanden = {s for e in eintraege for s in bambu_vorhanden(e)}
            eingerichtet |= {kennung_bambu(s) for s in vorhanden}
            funde = await self._bambu_suchen()
            for fund in funde:
                if fund["serial"].upper() in vorhanden:
                    continue
                # ohne Bambu-Konto in Spooly kennt Spooly den Zugangscode nicht: Drucker im Cloud-Modus gibt es dann nicht
                if fund["connect"] == "cloud" and bambu.get("cloud") is not True:
                    continue
                karten[kennung_bambu(fund["serial"])] = {
                    "vendor": VENDOR_BAMBU,
                    "serial": fund["serial"],
                    "ip": fund["ip"],
                    "port": None,
                    "model": fund["model"],
                    "name": fund["name"],
                    "connect": fund["connect"],
                    "verified_models": _modelle(bambu),
                }
            zahlen["bambu"] = len(funde)
            zahlen["bambu_neu"] = sum(1 for k in karten.values() if k["vendor"] == VENDOR_BAMBU)
        klipper = vendors.get(VENDOR_KLIPPER) or {}
        if klipper.get("enabled") is True:
            orte = {o for e in eintraege for o in klipper_vorhanden(e)}
            hostnamen = {h for e in eintraege for h in klipper_hostnamen(e)}
            eingerichtet |= {kennung_klipper(h) for h in hostnamen}
            funde = await self._klipper_suchen()
            neu = 0
            for fund in funde:
                mdns = fund["name"] or f"{fund['host']}:{fund['port']}"
                if (fund["host"], fund["port"]) in orte or mdns.lower() in hostnamen:
                    eingerichtet.add(kennung_klipper(mdns))
                    continue
                neu += 1
                karten[kennung_klipper(mdns)] = {
                    "vendor": VENDOR_KLIPPER,
                    "mdns": mdns,
                    "ip": fund["host"],
                    "port": fund["port"],
                    "model": None,
                    "name": fund["name"],
                    "connect": None,
                    "verified_models": _modelle(klipper),
                }
            zahlen["klipper"] = len(funde)
            zahlen["klipper_neu"] = neu
        self.zahlen = zahlen
        # Karten zu Druckern, die inzwischen eingerichtet sind, brauchen wir nicht mehr
        self._karten_schliessen(eingerichtet)
        for kennung, daten in karten.items():
            if self._angeboten.get(kennung, daten["ip"]) != daten["ip"]:
                # der Drucker hat eine neue Adresse: die alte Karte würde ins Leere lesen
                self._karten_schliessen({kennung})
            self._angeboten[kennung] = daten["ip"]
            discovery_flow.async_create_flow(
                self._hass,
                DOMAIN,
                {"source": SOURCE_INTEGRATION_DISCOVERY},
                {"entry_id": self.entry.entry_id, **daten},
            )

    async def _bambu_suchen(self) -> list[dict[str, Any]]:
        try:
            return await self._hass.async_add_executor_job(bambu_suche.suche, DAUER_BAMBU, True)
        except Exception as err:  # noqa: BLE001 - eine misslungene Suche heißt nur: nichts gefunden
            _LOGGER.debug("Printer search failed: %s", type(err).__name__)
            return []

    async def _klipper_suchen(self) -> list[dict[str, Any]]:
        try:
            # die gemeinsame Instanz von Home Assistant, kein zweiter mDNS-Dienst
            zc = (await async_get_async_instance(self._hass)).zeroconf
            return await klipper_suche.suche(zc, DAUER_KLIPPER)
        except Exception as err:  # noqa: BLE001 - eine misslungene Suche heißt nur: nichts gefunden
            _LOGGER.debug("Printer search failed: %s", type(err).__name__)
            return []


def _modelle(vendor: dict[str, Any]) -> list[str]:
    return [m for m in (vendor.get("verified_models") or []) if isinstance(m, str)]


@callback
def async_start(hass: HomeAssistant, entry: ConfigEntry) -> CALLBACK_TYPE:
    """Startet die Suche, falls noch keine läuft. Gibt das Abmelden für den Eintrag zurück."""
    daten = hass.data.setdefault(DOMAIN, {})
    # shortcut: bei mehreren Spooly-Konten sucht nur das erste, weitere Konten bekommen keine eigenen Karten; erweitern, wenn jemand zwei Konten an einer HA nutzt
    if DATA_ENTDECKUNG in daten:
        return lambda: None
    daten[DATA_ENTDECKUNG] = suche = Entdeckung(hass, entry)
    suche.starten()
    return suche.stoppen
