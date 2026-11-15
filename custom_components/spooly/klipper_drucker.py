"""Lokal gelesene Klipper-Drucker (Moonraker): je Drucker ein Takt, ein Stand und der Weg zu Spooly.

Nur lesen. Adresse, Port und API-Key bleiben in Home Assistant, bei Netzwerkfehlern steht in den Logs nur der Typname.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigSubentry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    SpoolyApiDisabledError,
    SpoolyAuthError,
    SpoolyBusyError,
    SpoolyClient,
    SpoolyConnectionError,
    SpoolyError,
    SpoolyHttpError,
    SpoolyProExpiredError,
    SpoolyRateLimitError,
    SpoolyScopeError,
)
from .const import (
    CONF_API_KEY,
    CONF_HOST,
    CONF_MODEL,
    CONF_PORT,
    CONF_PRINTER_KEY,
    DEFAULT_MOONRAKER_PORT,
    VENDOR_KLIPPER,
)
from .drucker import MAX_PAUSE, beschreibe
from .lokal.klipper_stand import (
    AKTIV,
    MAX_DRUCKE,
    OBJEKTE,
    abfrage_stand,
    art,
    dateiname,
    drucke_id,
    geschaetzte_dauer,
    info_felder,
    inline_metadaten,
    klipper_stand,
    laufende_datei,
    modell,
    offene_drucke,
)
from .lokal.moonraker import KeineDaten, Moonraker, NichtErreichbar, SchluesselFalsch

_LOGGER = logging.getLogger(__name__)

ZAEHLER = ("polls", "sent", "failed", "unreachable")
# Sekunden zwischen zwei Meldungen an Spooly, wenn sich nichts ändert
TAKT_DRUCK = 60
TAKT_RUHE = 300
VERLAUF_ABSTAND = 300
VERLAUF_LIMIT = 50
GESENDET_MAX = 500
DATEI_MAX = 20
DATEI_NOCHMAL = 60
# Spooly lehnt diese Gründe beim Anmelden mit 409 ab
SPERRGRUENDE = ("bridge_active", "cloud_active", "printer_limit")
HERSTELLER = {"snapmaker_u1": "Snapmaker", "creality": "Creality"}


class KlipperDrucker:
    """Ein Klipper-Drucker mit Moonraker, der in einem Unter-Eintrag steht."""

    vendor = VENDOR_KLIPPER
    # True: nach einer Ablehnung durch Spooly wartet nur das Senden, das Lesen läuft weiter (für Drucker ohne Verlauf)
    _liest_in_pause = False

    def __init__(
        self,
        hass: HomeAssistant,
        subentry: ConfigSubentry,
        client: SpoolyClient,
        eintrag: dict[str, Any],
        speichern: Callable[[bool], None],
        on_removed: Callable[[str], None],
    ) -> None:
        self._hass = hass
        self._client = client
        self._speichern = speichern
        self._on_removed = on_removed
        self.subentry_id = subentry.subentry_id
        self._zuhoerer: list[Callable[[], None]] = []
        self._an = False
        self._gewarnt = False
        self.aktualisiere(subentry, eintrag)
        self._zuruecksetzen()

    def aktualisiere(self, subentry: ConfigSubentry, eintrag: dict[str, Any]) -> None:
        """Neue Daten des Unter-Eintrags, wirksam beim nächsten async_start."""
        self._daten = dict(subentry.data)
        self.name = subentry.title
        self.kennung: str = self._daten[CONF_PRINTER_KEY]
        # sent und record_left gehören dem LanManager und gehen mit ihm auf die Platte
        self._eintrag = eintrag

    def _zuruecksetzen(self) -> None:
        self._moon: Moonraker | None = None
        self._verbindung: str | None = None
        self._gesperrt: str | None = None
        self.grund: str | None = None
        self._angemeldet = False
        self._info: Any = None
        self._liste: Any = None
        self._hostname: str | None = None
        self._zaehler = dict.fromkeys(ZAEHLER, 0)
        self._task: asyncio.Task | None = None
        self._pause_bis = 0.0
        self._warte = 0
        self._zustand: str | None = None
        self._letzter_poll: float | None = None
        self._gesendet_am: float | None = None
        self._gesendet: dict[str, Any] = {}
        self._verlauf: Any = None
        self._verlauf_am = 0.0
        self._verlauf_faellig = False
        self._war_aktiv: bool | None = None
        self._ende_offen = False
        self._dateien: dict[str, tuple[dict[str, Any] | None, float]] = {}

    # Zustand für den Sensor

    @property
    def status(self) -> str:
        if self._gesperrt:
            return self._gesperrt
        return {None: "starting", "ok": "reading", "unreachable": "unreachable", "auth": "wrong_key"}[self._verbindung]

    @property
    def model(self) -> str | None:
        return self._daten.get(CONF_MODEL) or modell(self._hostname, self.firmware)

    @property
    def firmware(self) -> str | None:
        return info_felder(self._info)[1]

    @property
    def hersteller_name(self) -> str | None:
        return HERSTELLER.get(art(self._hostname, self.firmware))

    @property
    def record_left(self) -> int:
        rest = self._eintrag.get("record_left")
        return rest if isinstance(rest, int) and rest > 0 else 0

    def stop_recording(self) -> None:
        self._eintrag["record_left"] = 0
        self._speichern(True)
        self._melde()

    def add_listener(self, cb: Callable[[], None]) -> CALLBACK_TYPE:
        self._zuhoerer.append(cb)

        def remove() -> None:
            if cb in self._zuhoerer:
                self._zuhoerer.remove(cb)

        return remove

    def _melde(self) -> None:
        for cb in list(self._zuhoerer):
            cb()

    def betrieb(self) -> dict[str, Any]:
        """Der Eintrag dieses Druckers in den Betriebsdaten für Spooly: nie Adresse, Schlüssel oder Dateinamen."""
        status = self.status
        name = self.model
        firmware = self.firmware
        return {
            "vendor": self.vendor,
            "model": name[:40] if name else None,
            "firmware": firmware[:40] if firmware else None,
            "connected": self._verbindung == "ok",
            "error": None if status in ("reading", "starting") else status,
            "counters": dict(self._zaehler),
        }

    def diagnostics(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "printer_state": self._zustand,
            "counters": dict(self._zaehler),
            "seconds_since_poll": round(time.time() - self._letzter_poll) if self._letzter_poll else None,
            "record_left": self.record_left,
        }

    # Start und Ende

    async def async_start(self) -> None:
        if self._an:
            return
        self._an = True
        self._zuruecksetzen()
        self._moon = Moonraker(
            async_get_clientsession(self._hass),
            self._daten[CONF_HOST],
            self._daten.get(CONF_PORT, DEFAULT_MOONRAKER_PORT),
            self._daten.get(CONF_API_KEY),
        )
        self._melde()
        # das Netzwerk bleibt aus dem Setup heraus: Anmelden und der erste Stand laufen in der Aufgabe
        self._anstossen()

    async def async_stop(self) -> None:
        if not self._an:
            return
        self._an = False
        task, self._task = self._task, None
        if task and not task.done():
            task.cancel()
            await asyncio.wait([task])

    # Takt

    @callback
    def takt(self) -> None:
        """Alle 30 s: Moonraker fragen und an Spooly schicken, was fällig ist."""
        self._anstossen()

    @callback
    def _anstossen(self) -> None:
        # genau eine Aufgabe je Drucker, nie zwei Aufrufe gleichzeitig
        if not self._an or self._gesperrt or self._verbindung == "auth":
            return
        if self._task is not None and not self._task.done():
            return
        if time.time() < self._pause_bis and not (self._liest_in_pause and self._angemeldet):
            return
        self._task = self._hass.async_create_task(self._lauf(), f"spooly {self.vendor} {self.subentry_id}")

    async def _lauf(self) -> None:
        try:
            if self._angemeldet or await self._anmelden():
                await self._lesen()
        except asyncio.CancelledError:
            raise
        except NichtErreichbar:
            self._verbindung_setzen("unreachable")
        except SchluesselFalsch:
            self._verbindung_setzen("auth")
        except Exception as err:  # noqa: BLE001 - ein Fehler hier darf den Takt nie beenden
            self._warne("Reading printer %s failed (%s)", self.name, type(err).__name__)

    def _verbindung_setzen(self, neu: str) -> None:
        if neu == self._verbindung:
            return
        alt = self.status
        self._verbindung = neu
        if neu == "unreachable":
            self._zaehler["unreachable"] += 1
        elif neu == "auth":
            _LOGGER.warning("Printer %s rejected the API key, not trying again", self.name)
        if self.status != alt:
            self._melde()

    def _warne(self, text: str, *args: Any) -> None:
        # einmal je Drucker, danach nur noch im Debug-Log
        _LOGGER.log(logging.WARNING if not self._gewarnt else logging.DEBUG, text, *args)
        self._gewarnt = True

    async def _frage(self, pfad: str, params: dict[str, Any] | None = None) -> Any:
        """Antwort von Moonraker, bei unerwarteter Antwort None. Nicht erreichbar und falscher Schlüssel werfen."""
        assert self._moon is not None
        try:
            return await self._moon.get(pfad, params)
        except KeineDaten:
            return None

    async def _anmelden(self) -> bool:
        self._info = await self._frage("/printer/info")
        self._liste = await self._frage("/printer/objects/list")
        self._hostname, firmware = info_felder(self._info)
        # Modell und Firmware sind jetzt bekannt
        self._melde()
        antwort = await self._spooly(
            self._client.register_klipper_printer, self.kennung, self.name, self._hostname, firmware
        )
        self._angemeldet = antwort is not None
        return self._angemeldet

    async def _lesen(self) -> None:
        jetzt = time.time()
        if self._verlauf_faellig or jetzt - self._verlauf_am >= VERLAUF_ABSTAND:
            antwort = await self._frage("/server/history/list", {"limit": VERLAUF_LIMIT, "order": "desc"})
            self._verlauf_am, self._verlauf_faellig = jetzt, False
            if antwort is not None:
                self._verlauf = antwort
        abfrage = await self._frage("/printer/objects/query", OBJEKTE)
        self._zaehler["polls"] += 1
        self._letzter_poll = jetzt
        self._verbindung_setzen("ok")
        datei = laufende_datei(abfrage)
        datei_meta = await self._datei_meta(datei, jetzt) if datei else None
        stand = abfrage_stand(abfrage, geschaetzte_dauer(datei_meta))
        aktiv = stand.get("printer_state") in AKTIV
        self._zustand = stand.get("printer_state")
        self._druckende_merken(stand, aktiv)

        offene = offene_drucke(self._verlauf, set(self._eintrag.get("sent") or ()))
        if self._faellig(stand, aktiv, offene, jetzt):
            await self._senden(abfrage, stand, offene[:MAX_DRUCKE], datei, datei_meta)

    def _faellig(self, stand: dict[str, Any], aktiv: bool, offene: list[Any], jetzt: float) -> bool:
        return (
            self._gesendet_am is None
            or stand.get("printer_state") != self._gesendet.get("printer_state")
            or stand.get("heads_state") != self._gesendet.get("heads_state")
            or jetzt - self._gesendet_am >= (TAKT_DRUCK if aktiv else TAKT_RUHE)
            or bool(offene)
        )

    def _druckende_merken(self, stand: dict[str, Any], aktiv: bool) -> None:
        if "printer_state" not in stand:
            return
        if self._war_aktiv and not aktiv:
            # der Verlauf bekommt den Druck erst kurz nach dem Ende: beim nächsten Takt holen
            self._verlauf_faellig = self._ende_offen = True
        elif aktiv and not self._war_aktiv:
            self._ende_offen = False
        self._war_aktiv = aktiv

    async def _datei_meta(self, datei: str, jetzt: float) -> dict[str, Any] | None:
        """Metadaten der laufenden Datei (für die geschätzte Dauer), gemerkt statt bei jedem Takt neu geholt."""
        alt = self._dateien.get(datei)
        if alt and (alt[0] is not None or jetzt - alt[1] < DATEI_NOCHMAL):
            return alt[0]
        meta = await self._frage("/server/files/metadata", {"filename": datei})
        meta = meta if isinstance(meta, dict) else None
        self._dateien.pop(datei, None)
        if len(self._dateien) >= DATEI_MAX:
            del self._dateien[next(iter(self._dateien))]
        self._dateien[datei] = (meta, jetzt)
        return meta

    async def _senden(
        self,
        abfrage: Any,
        stand: dict[str, Any],
        drucke: list[dict[str, Any]],
        datei: str | None,
        datei_meta: dict[str, Any] | None,
    ) -> None:
        metadaten: dict[str, Any] = {}
        for job in drucke:
            name = dateiname(job)
            if name and inline_metadaten(job) is None:
                meta = await self._frage("/server/files/metadata", {"filename": name})
                if isinstance(meta, dict):
                    metadaten[name] = meta
        if datei and datei_meta:
            metadaten.setdefault(datei, datei_meta)
        body = klipper_stand(self._info, self._liste, abfrage, drucke, metadaten)
        raw = {"query": abfrage, "history": drucke, "metadata": metadaten}
        await self._abschicken(body, stand, drucke, raw)

    async def _stand_an_spooly(self, body: dict[str, Any]) -> dict[str, Any]:
        return await self._client.send_klipper_state(self.kennung, body)

    async def _abschicken(
        self, body: dict[str, Any], stand: dict[str, Any], drucke: list[dict[str, Any]], raw: dict[str, Any]
    ) -> None:
        """Den Stand an Spooly schicken und merken, was angekommen ist. Mit Mitschnitt geht das Rohe mit."""
        aufzeichnen = self.record_left > 0
        if aufzeichnen:
            body["record"] = True
            body["raw"] = raw
        if await self._spooly(self._stand_an_spooly, body) is None:
            # die Drucke bleiben offen: Spooly überspringt kaputte Drucke selbst, eine Ablehnung liegt nie an ihnen
            return
        self._zaehler["sent"] += 1
        self._warte = 0
        self._gesendet_am = time.time()
        self._gesendet = {k: stand.get(k) for k in ("printer_state", "heads_state")}
        self._merke(drucke)
        if aufzeichnen and drucke and self._ende_offen:
            self._ende_offen = False
            self._eintrag["record_left"] = max(0, self.record_left - 1)
            self._melde()
        self._speichern(True)

    def _merke(self, drucke: list[dict[str, Any]]) -> None:
        """Die Drucke gelten als geschickt, die ältesten Kennungen fallen irgendwann heraus."""
        alt = list(self._eintrag.get("sent") or ())
        neu = [i for i in (drucke_id(j) for j in drucke) if i not in alt]
        self._eintrag["sent"] = (alt + neu)[-GESENDET_MAX:]

    # Antworten von Spooly

    async def _spooly(self, aufruf: Callable[..., Awaitable[dict[str, Any]]], *args: Any) -> dict[str, Any] | None:
        """Ein Aufruf bei Spooly. None, wenn er nicht geklappt hat: Pause oder Sperre sind dann schon gesetzt."""
        try:
            return await aufruf(*args)
        except (SpoolyBusyError, SpoolyRateLimitError, SpoolyProExpiredError) as err:
            self._zaehler["failed"] += 1
            self._pausiere(min(getattr(err, "retry_after", MAX_PAUSE), MAX_PAUSE))
        except SpoolyAuthError:
            # um die Anmeldung kümmert sich der Coordinator, bis dahin nicht bei jedem Takt anfragen
            self._pausiere(60)
        except SpoolyConnectionError:
            self._zaehler["failed"] += 1
            self._pausiere(self._naechste_warte())
        except SpoolyApiDisabledError:
            await self._sperre("blocked", "api_disabled")
        except SpoolyScopeError:
            await self._sperre("blocked", "insufficient_scope")
        except SpoolyHttpError as err:
            if err.status == 404:
                await self._sperre("removed", "not_found")
            elif err.status == 403 or (err.status == 409 and err.code in SPERRGRUENDE):
                await self._sperre("blocked", err.code or "forbidden")
            else:
                self._anderer_fehler(err)
        except SpoolyError as err:
            self._anderer_fehler(err)
        return None

    def _anderer_fehler(self, err: SpoolyError) -> None:
        self._zaehler["failed"] += 1
        self._warne("Spooly did not accept the state of printer %s (%s)", self.name, beschreibe(err))
        self._pausiere(self._naechste_warte())

    def _naechste_warte(self) -> int:
        self._warte = 5 if self._warte == 0 else min(self._warte * 2, MAX_PAUSE)
        return self._warte

    def _pausiere(self, sekunden: float) -> None:
        self._pause_bis = time.time() + sekunden

    async def _sperre(self, status: str, grund: str) -> None:
        """Spooly will oder darf diesen Drucker nicht mehr: nichts mehr lesen und senden."""
        _LOGGER.warning("Spooly no longer accepts printer %s (%s)", self.name, grund)
        self._gesperrt = status
        self.grund = grund
        self._melde()
        if status == "removed":
            self._on_removed(self.subentry_id)
