"""Alle lokal gelesenen Drucker eines Eintrags, gleich für jeden Hersteller: Speicher, Takt, Abgleich, Betriebsdaten."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store

from .api import SpoolyApiDisabledError, SpoolyClient, SpoolyConnectionError, SpoolyError, SpoolyHttpError, SpoolyScopeError
from .const import (
    CONF_API_KEY,
    CONF_OPERATING_DATA,
    CONF_PRINTER_KEY,
    CONF_RECORD_PRINTS,
    CONF_SERIAL,
    CONF_URL,
    CONF_VENDOR,
    DATA_ENTDECKUNG,
    DEFAULT_URL,
    DOMAIN,
    SUBENTRY_PRINTER,
    VENDOR_BAMBU,
    VENDOR_CREALITY,
    VENDOR_KLIPPER,
    VENDOR_PRUSA,
    VERSION,
)
from .creality_drucker import CrealityDrucker
from .drucker import Drucker
from .klipper_drucker import KlipperDrucker
from .prusa_drucker import PrusaDrucker

_LOGGER = logging.getLogger(__name__)

type LanDrucker = Drucker | KlipperDrucker

TAKT = timedelta(seconds=30)
MAX_DRUCKER = 20
SPEICHER_VERZOEGERUNG = 30
BETRIEB_START = 60
BETRIEB_ABSTAND = 3600
# Zahlen-Objekte der Betriebsdaten (gefunden, dateien): Schlüssel klein und ohne Sonderzeichen, wenige, nur Zahlen
MAX_SCHLUESSEL = 20
MAX_WERT = 1_000_000


def zaehler_normal(roh: dict[str, int]) -> dict[str, int]:
    """Schlüssel auf [a-z0-9_] und 40 Zeichen bringen, gleiche zusammenzählen, die häufigsten behalten."""
    summe: Counter[str] = Counter()
    for schluessel, anzahl in roh.items():
        summe[re.sub(r"[^a-z0-9_]", "_", str(schluessel).lower())[:40] or "_"] += anzahl
    return {k: min(n, MAX_WERT) for k, n in summe.most_common(MAX_SCHLUESSEL)}


# je Hersteller die Klasse und das Feld des Unter-Eintrags, das den Drucker bei Spooly kennzeichnet
HERSTELLER: dict[str, tuple[type[Drucker] | type[KlipperDrucker], str]] = {
    VENDOR_BAMBU: (Drucker, CONF_SERIAL),
    VENDOR_KLIPPER: (KlipperDrucker, CONF_PRINTER_KEY),
    VENDOR_CREALITY: (CrealityDrucker, CONF_PRINTER_KEY),
    VENDOR_PRUSA: (PrusaDrucker, CONF_PRINTER_KEY),
}


def vendor_von(sub: ConfigSubentry) -> str:
    # Unter-Einträge aus der Zeit vor Klipper haben kein Feld vendor und sind Bambu
    return sub.data.get(CONF_VENDOR, VENDOR_BAMBU)


def kennung_von(sub: ConfigSubentry) -> str:
    return sub.data[HERSTELLER[vendor_von(sub)][1]]


def speicher_id(vendor: str, kennung: str) -> str:
    """Schlüssel im Speicher und bei den offenen Abmeldungen. Bambu bleibt die nackte Seriennummer wie bisher."""
    return kennung if vendor == VENDOR_BAMBU else f"{vendor}:{kennung}"


def drucker_subentries(entry: ConfigEntry, vendor: str | None = None) -> dict[str, ConfigSubentry]:
    """Die Unter-Einträge der lokal gelesenen Drucker, bei Angabe nur die eines Herstellers."""
    return {
        sid: sub
        for sid, sub in entry.subentries.items()
        if sub.subentry_type == SUBENTRY_PRINTER
        and vendor_von(sub) in HERSTELLER
        and vendor in (None, vendor_von(sub))
        and sub.data.get(HERSTELLER[vendor_von(sub)][1])
    }


async def _abmelden(client: SpoolyClient, gespeichert: str) -> None:
    if gespeichert.startswith(f"{VENDOR_KLIPPER}:"):
        await client.remove_klipper_printer(gespeichert.split(":", 1)[1])
    elif gespeichert.startswith(f"{VENDOR_CREALITY}:"):
        await client.remove_creality_printer(gespeichert.split(":", 1)[1])
    elif gespeichert.startswith(f"{VENDOR_PRUSA}:"):
        await client.remove_prusa_printer(gespeichert.split(":", 1)[1])
    else:
        await client.remove_bambu_printer(gespeichert)




def lan_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    return Store(hass, 1, f"spooly.{entry.entry_id}.lan")


class LanManager:
    """Alle lokalen Drucker eines Eintrags: Speicher, Takt, Abgleich mit den Unter-Einträgen, Betriebsdaten."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: SpoolyClient) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._store = lan_store(hass, entry)
        self._daten: dict[str, Any] = {"printers": {}, "pending_delete": []}
        self.drucker: dict[str, LanDrucker] = {}
        # data des Unter-Eintrags beim Start, um Änderungen zu erkennen
        self._kopien: dict[str, dict[str, Any]] = {}
        self._neu_zuhoerer: list[Callable[[str, LanDrucker], None]] = []
        self._lock = asyncio.Lock()
        self._gestoppt = False
        self._zu_viele: set[str] = set()
        self._betrieb_aus = False
        self._unsubs: list[CALLBACK_TYPE] = []
        self._betrieb_timer: CALLBACK_TYPE | None = None
        self._nachhol_task: asyncio.Task | None = None
        self._nachholt = False
        # der Reparatur-Hinweis hängt sich hier ein: wird ein Drucker in Spooly entfernt, kommt die Unter-Eintrag-Id
        self.on_removed: Callable[[str], None] = lambda subentry_id: None

    def _speichern(self, sofort: bool) -> None:
        if sofort:
            self._hass.async_create_task(self._store.async_save(self._daten))
        else:
            self._store.async_delay_save(lambda: self._daten, SPEICHER_VERZOEGERUNG)

    def _entfernt(self, subentry_id: str) -> None:
        self.on_removed(subentry_id)

    def add_new_listener(self, cb: Callable[[str, LanDrucker], None]) -> CALLBACK_TYPE:
        self._neu_zuhoerer.append(cb)

        def remove() -> None:
            if cb in self._neu_zuhoerer:
                self._neu_zuhoerer.remove(cb)

        return remove

    async def async_start(self) -> None:
        self._gestoppt = False
        geladen = await self._store.async_load()
        if isinstance(geladen, dict):
            if isinstance(geladen.get("printers"), dict):
                self._daten["printers"] = {k: v for k, v in geladen["printers"].items() if isinstance(v, dict)}
            if isinstance(geladen.get("pending_delete"), list):
                self._daten["pending_delete"] = [s for s in geladen["pending_delete"] if isinstance(s, str)]
        async with self._lock:
            aktuell = drucker_subentries(self._entry)
            ids = {speicher_id(vendor_von(sub), kennung_von(sub)) for sub in aktuell.values()}
            # gelöscht, während die Integration aus war: bei Spooly nachholen
            for gespeichert in [s for s in self._daten["printers"] if s not in ids]:
                del self._daten["printers"][gespeichert]
                self._vormerken(gespeichert)
            await self._abgleichen(aktuell)
        self._unsubs.append(async_track_time_interval(self._hass, self._takt, TAKT))
        self._betrieb_timer = async_call_later(self._hass, BETRIEB_START, self._betrieb_lauf)
        if self._daten["pending_delete"]:
            # nicht im Setup warten: der Server kann langsam sein
            self._nachhol_task = self._hass.async_create_task(self._nachholen())

    async def async_sync(self) -> None:
        """Unter-Einträge und laufende Drucker abgleichen. Unveränderte Drucker bleiben unberührt."""
        async with self._lock:
            if self._gestoppt:
                return
            await self._abgleichen(drucker_subentries(self._entry))
            await self._nachholen()

    async def async_restart(self, subentry_id: str) -> None:
        async with self._lock:
            sub = drucker_subentries(self._entry).get(subentry_id)
            if sub is not None and subentry_id in self.drucker and not self._gestoppt:
                await self._neustart(subentry_id, sub)

    async def async_stop(self) -> None:
        self._gestoppt = True
        while self._unsubs:
            self._unsubs.pop()()
        if self._betrieb_timer:
            self._betrieb_timer()
            self._betrieb_timer = None
        if self._nachhol_task and not self._nachhol_task.done():
            self._nachhol_task.cancel()
            await asyncio.wait([self._nachhol_task])
        await asyncio.gather(*(d.async_stop() for d in self.drucker.values()))
        await self._store.async_save(self._daten)

    @callback
    def _takt(self, _now: datetime) -> None:
        for drucker in list(self.drucker.values()):
            drucker.takt()

    def _vormerken(self, gespeichert: str) -> None:
        if gespeichert not in self._daten["pending_delete"]:
            self._daten["pending_delete"].append(gespeichert)

    def _eintrag_fuer(self, sub: ConfigSubentry) -> dict[str, Any]:
        gespeichert = speicher_id(vendor_von(sub), kennung_von(sub))
        eintrag = self._daten["printers"].get(gespeichert)
        if eintrag is None:
            # erster Start dieses Druckers: der Mitschnitt kommt aus dem Wunsch beim Hinzufügen
            rest = sub.data.get(CONF_RECORD_PRINTS)
            eintrag = {"record_left": rest if isinstance(rest, int) and rest > 0 else 0}
            # Bambu merkt sich den Stand der Meldungen, Klipper die Kennungen der schon geschickten Drucke
            eintrag.update({"prev": None, "started_at": None} if vendor_von(sub) == VENDOR_BAMBU else {"sent": []})
            self._daten["printers"][gespeichert] = eintrag
        return eintrag

    async def _abgleichen(self, aktuell: dict[str, ConfigSubentry]) -> None:
        for sid in [i for i in self.drucker if i not in aktuell]:
            await self._entferne(sid)
        for sid, sub in aktuell.items():
            if sid not in self.drucker:
                await self._starte(sid, sub)
            elif dict(sub.data) != self._kopien[sid]:
                await self._neustart(sid, sub)

    async def _starte(self, sid: str, sub: ConfigSubentry) -> None:
        if len(self.drucker) >= MAX_DRUCKER:
            if sid not in self._zu_viele:
                self._zu_viele.add(sid)
                _LOGGER.warning(
                    "Spooly takes at most %s printers read by Home Assistant, %s is not started", MAX_DRUCKER, sub.title
                )
            return
        gespeichert = speicher_id(vendor_von(sub), kennung_von(sub))
        if gespeichert in self._daten["pending_delete"]:
            self._daten["pending_delete"].remove(gespeichert)
        klasse = HERSTELLER[vendor_von(sub)][0]
        drucker = klasse(self._hass, sub, self._client, self._eintrag_fuer(sub), self._speichern, self._entfernt)
        self.drucker[sid] = drucker
        self._kopien[sid] = dict(sub.data)
        for cb in list(self._neu_zuhoerer):
            cb(sid, drucker)
        await drucker.async_start()

    async def _neustart(self, sid: str, sub: ConfigSubentry) -> None:
        drucker = self.drucker[sid]
        await drucker.async_stop()
        drucker.aktualisiere(sub, self._eintrag_fuer(sub))
        self._kopien[sid] = dict(sub.data)
        await drucker.async_start()

    async def _entferne(self, sid: str) -> None:
        drucker = self.drucker.pop(sid)
        self._kopien.pop(sid, None)
        await drucker.async_stop()
        gespeichert = speicher_id(drucker.vendor, drucker.kennung)
        self._daten["printers"].pop(gespeichert, None)
        self._vormerken(gespeichert)
        await self._store.async_save(self._daten)

    async def _nachholen(self) -> None:
        """Abmeldungen bei Spooly, die noch offen sind. Scheitert eine, bleibt sie für das nächste Mal stehen."""
        if self._nachholt:
            return
        self._nachholt = True
        try:
            for gespeichert in list(self._daten["pending_delete"]):
                try:
                    await _abmelden(self._client, gespeichert)
                except SpoolyHttpError as err:
                    if err.status != 404:
                        _LOGGER.debug("Removing a printer at Spooly failed: %s", err)
                        continue
                except SpoolyConnectionError:
                    break
                except SpoolyError as err:
                    _LOGGER.debug("Removing a printer at Spooly failed: %s", type(err).__name__)
                    continue
                if gespeichert in self._daten["pending_delete"]:
                    self._daten["pending_delete"].remove(gespeichert)
                await self._store.async_save(self._daten)
        finally:
            self._nachholt = False

    # Betriebsdaten

    async def _betrieb_lauf(self, _now: datetime) -> None:
        if self._gestoppt:
            return
        self._betrieb_timer = async_call_later(self._hass, BETRIEB_ABSTAND, self._betrieb_lauf)
        # von selbst nur, wenn es jemand eingeschaltet hat; „Diagnose senden“ geht immer
        if self._entry.options.get(CONF_OPERATING_DATA, False):
            await self.async_send_operating_data()

    async def async_send_operating_data(self) -> bool:
        """Eine Zeile je Drucker: Modell, Firmware, Verbindung und Zähler. Nie ein Fehler nach außen."""
        if self._betrieb_aus:
            return False
        body = {
            "integration_version": VERSION,
            "ha_version": HA_VERSION,
            "printers": [d.betrieb() for d in self.drucker.values()],
        }
        fehler = self._client.fehler_liste()
        if fehler:
            body["fehler"] = fehler
        # was die Suche nach Druckern und das Nachlesen lokaler Drucke erlebt haben, nur Zahlen
        suche = self._hass.data.get(DOMAIN, {}).get(DATA_ENTDECKUNG)
        # nur der Eintrag, der sucht, meldet die Zahlen, sonst zählt Spooly sie doppelt
        if suche is not None and suche.entry is self._entry and suche.zahlen:
            body["gefunden"] = zaehler_normal(suche.zahlen)
        local = getattr(getattr(self._entry, "runtime_data", None), "local", None)
        if local is not None and (dateien := zaehler_normal(local.zaehler())):
            body["dateien"] = dateien
        try:
            try:
                await self._client.send_lan_diagnostics(body)
                self._client.fehler_zuruecksetzen(fehler)
            except SpoolyHttpError as err:
                neu = ("fehler", "gefunden", "dateien")
                if err.status != 422 or not any(k in body for k in neu):
                    raise
                # ein älterer Server kennt diese Felder noch nicht: ohne erneut, die Zähler bleiben
                for k in neu:
                    body.pop(k, None)
                await self._client.send_lan_diagnostics(body)
        except (SpoolyApiDisabledError, SpoolyScopeError):
            self._betrieb_aus = True
            return False
        except SpoolyHttpError as err:
            if err.status == 403:
                self._betrieb_aus = True
            else:
                _LOGGER.debug("Operating data was rejected: %s", err)
            return False
        except Exception as err:  # noqa: BLE001 - Betriebsdaten sind nie wichtig genug für einen Fehler
            _LOGGER.debug("Operating data not sent: %s", type(err).__name__)
            return False
        return True


async def async_remove_lan(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Der ganze Eintrag wird gelöscht: die Drucker bei Spooly abmelden und den Speicher räumen."""
    store = lan_store(hass, entry)
    if CONF_API_KEY in entry.data:
        client = SpoolyClient(async_get_clientsession(hass), entry.data[CONF_API_KEY], entry.data.get(CONF_URL, DEFAULT_URL))
        ids = {speicher_id(vendor_von(sub), kennung_von(sub)) for sub in drucker_subentries(entry).values()}
        geladen = await store.async_load()
        if isinstance(geladen, dict) and isinstance(geladen.get("pending_delete"), list):
            ids.update(s for s in geladen["pending_delete"] if isinstance(s, str))
        for gespeichert in ids:
            try:
                await _abmelden(client, gespeichert)
            except SpoolyError:
                pass
    # shortcut: bei OAuth-Einträgen bleibt die Anmeldung bei Spooly stehen, der Nutzer entfernt sie dort; bei Bedarf den Token hier holen
    await store.async_remove()
