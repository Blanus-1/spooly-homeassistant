"""Lokal gelesene Bambu-Drucker: je Drucker ein Leser, ein Stand und der Weg zu Spooly.

Nur lesen. Adresse, Zugangscode und Zertifikat bleiben in Home Assistant, bei Netzwerkfehlern steht
in den Logs nur der Typname.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.const import __version__ as HA_VERSION
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.storage import Store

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
    CONF_ACCESS_CODE,
    CONF_API_KEY,
    CONF_CERTS,
    CONF_HOST,
    CONF_MODEL,
    CONF_OPERATING_DATA,
    CONF_RECORD_PRINTS,
    CONF_SERIAL,
    CONF_URL,
    CONF_VENDOR,
    DEFAULT_URL,
    SUBENTRY_PRINTER,
    VENDOR_BAMBU,
    VERSION,
)
from .lokal.bambu_mqtt import Leser
from .lokal.bambu_stand import ENDE, Stand, zusammenfassung

_LOGGER = logging.getLogger(__name__)

STATUS = (
    "starting",
    "reading",
    "other_program",
    "unreachable",
    "wrong_code",
    "cert_changed",
    "removed",
    "blocked",
)
# in diesen Zuständen geht statt des Stands eine Verbindungs-Meldung raus
OHNE_VERBINDUNG = ("other_program", "unreachable", "wrong_code", "cert_changed")
ZAEHLER = ("messages", "sent", "failed", "reconnects", "need_full", "silent")

TAKT = timedelta(seconds=30)
# Sekunden ohne Meldung bis zum pushall, danach so lange noch warten, bevor der Drucker als still gilt
STILL_PUSHALL = 300
STILL_DANACH = 30
VERBINDUNG_ABSTAND = 120
MAX_PAUSE = 300
MAX_VERSUCHE = 3
MAX_DRUCKER = 20
SPEICHER_VERZOEGERUNG = 30
BETRIEB_START = 60
BETRIEB_ABSTAND = 3600


def bambu_subentries(entry: ConfigEntry) -> dict[str, ConfigSubentry]:
    return {
        sid: sub
        for sid, sub in entry.subentries.items()
        if sub.subentry_type == SUBENTRY_PRINTER
        and sub.data.get(CONF_VENDOR) == VENDOR_BAMBU
        and sub.data.get(CONF_SERIAL)
    }


def lan_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    return Store(hass, 1, f"spooly.{entry.entry_id}.lan")


def _ohne_sn(info: dict[str, Any]) -> dict[str, Any]:
    """Die Antwort auf get_version ohne Seriennummern der Module."""
    kopie = dict(info)
    module = kopie.get("module")
    if isinstance(module, list):
        kopie["module"] = [{k: v for k, v in m.items() if k != "sn"} if isinstance(m, dict) else m for m in module]
    return kopie


def _beschreibe(err: Exception) -> str:
    # bei Netzwerkfehlern nur der Typ, ihre Meldungen können Adressen enthalten
    return str(err) if isinstance(err, SpoolyHttpError) else type(err).__name__


class Drucker:
    """Ein Bambu-Drucker, der in einem Unter-Eintrag steht."""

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
        self.serial: str = self._daten[CONF_SERIAL]
        # prev, started_at und record_left, gehört dem LanManager und geht mit ihm auf die Platte
        self._eintrag = eintrag

    def _zuruecksetzen(self) -> None:
        self._stand: Stand | None = None
        self._leser: Leser | None = None
        self._leser_status: str | None = None
        self._gesperrt: str | None = None
        self._still = False
        self._ruhe_seit = 0.0
        self._pushall_am: float | None = None
        self._schon_verbunden = False
        self._info: dict[str, Any] | None = None
        self._info_offen = False
        self._zaehler = dict.fromkeys(ZAEHLER, 0)
        self._letzte_meldung: float | None = None
        self._task: asyncio.Task | None = None
        self._pause_bis = 0.0
        self._pause_timer: CALLBACK_TYPE | None = None
        self._warte = 0
        self._verb_gesendet: float | None = None
        self._fehl_meldung: dict | None = None
        self._fehl_n = 0
        self._nf_serie = 0

    # Zustand für den Sensor

    @property
    def status(self) -> str:
        if self._gesperrt:
            return self._gesperrt
        if self._leser_status == "connected":
            return "other_program" if self._still else "reading"
        return {
            None: "starting",
            "unreachable": "unreachable",
            "auth": "wrong_code",
            "cert": "cert_changed",
        }.get(self._leser_status, "unreachable")

    @property
    def model(self) -> str | None:
        return self._daten.get(CONF_MODEL) or zusammenfassung({}, self._info)["modell"]

    @property
    def firmware(self) -> str | None:
        return zusammenfassung({}, self._info)["firmware"]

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
        """Der Eintrag dieses Druckers in den Betriebsdaten für Spooly."""
        status = self.status
        modell = self.model
        return {
            "vendor": VENDOR_BAMBU,
            "model": modell[:40] if modell else None,
            "firmware": self.firmware,
            "connected": self._leser_status == "connected",
            "error": None if status in ("reading", "starting") else status,
            "counters": dict(self._zaehler),
        }

    def diagnostics(self) -> dict[str, Any]:
        jetzt = time.time()
        return {
            "status": self.status,
            "gcode_state": self._stand.zustand if self._stand else None,
            "counters": dict(self._zaehler),
            "seconds_since_message": round(jetzt - self._letzte_meldung) if self._letzte_meldung else None,
            "record_left": self.record_left,
        }

    # Start und Ende

    async def async_start(self) -> None:
        if self._an:
            return
        self._an = True
        self._zuruecksetzen()
        self._stand = Stand(self._eintrag)
        self._ruhe_seit = time.time()
        try:
            leser = await self._hass.async_add_executor_job(self._baue_leser)
        except (OSError, ValueError) as err:
            # keine Adresse im Heimnetz oder eine ungültige Seriennummer
            _LOGGER.warning("Printer %s cannot be read (%s)", self.name, type(err).__name__)
            self._leser_status = "unreachable"
            self._melde()
            return
        if not self._an:
            await self._hass.async_add_executor_job(leser.stop)
            return
        self._leser = leser
        self._melde()

    def _baue_leser(self) -> Leser:
        # der TLS-Kontext liest Zertifikate, deshalb nicht in der Ereignisschleife
        leser = Leser(
            self._daten[CONF_HOST],
            self.serial,
            self._daten[CONF_ACCESS_CODE],
            self._daten.get(CONF_CERTS),
            self._aus_thread(self._on_print),
            self._aus_thread(self._on_info),
            self._aus_thread(self._on_status),
        )
        leser.start()
        return leser

    def _aus_thread(self, ziel: Callable[[Any], None]) -> Callable[[Any], None]:
        loop = self._hass.loop
        return lambda wert: loop.call_soon_threadsafe(ziel, wert)

    async def async_stop(self) -> None:
        if not self._an:
            return
        self._an = False
        if self._pause_timer:
            self._pause_timer()
            self._pause_timer = None
        task, self._task = self._task, None
        if task and not task.done():
            task.cancel()
            await asyncio.wait([task])
        await self._stoppe_leser()

    async def _stoppe_leser(self) -> None:
        leser, self._leser = self._leser, None
        if leser:
            await self._hass.async_add_executor_job(leser.stop)

    # Rückrufe des Lesers (in der Ereignisschleife)

    def _on_print(self, block: dict) -> None:
        if not self._an or self._stand is None:
            return
        jetzt = time.time()
        alt = self.status
        self._zaehler["messages"] += 1
        self._letzte_meldung = self._ruhe_seit = jetzt
        self._pushall_am = None
        self._still = False
        vorher = self._stand.sichern()
        self._stand.nimm(block, jetzt)
        nachher = self._stand.sichern()
        self._eintrag.update(nachher)
        # ein neuer Start darf nicht verloren gehen, der Rest hat Zeit
        self._speichern(nachher != vorher)
        self._status_geaendert(alt)
        self._anstossen()

    def _on_info(self, info: dict) -> None:
        if not self._an:
            return
        self._info = info
        self._info_offen = True
        self._melde()

    def _on_status(self, status: str) -> None:
        if not self._an:
            return
        alt = self.status
        self._leser_status = status
        if status == "connected":
            if self._schon_verbunden:
                self._zaehler["reconnects"] += 1
            self._schon_verbunden = True
            self._ruhe_seit = time.time()
            self._pushall_am = None
            self._still = False
        elif status == "auth":
            _LOGGER.warning("Printer %s rejected the access code, not trying again", self.name)
        elif status == "cert":
            _LOGGER.warning("Printer %s shows a different certificate, not trying again", self.name)
        self._status_geaendert(alt)

    def _status_geaendert(self, alt: str) -> None:
        neu = self.status
        if neu == alt:
            return
        if neu not in OHNE_VERBINDUNG:
            self._verb_gesendet = None
        self._melde()

    # Takt und Senden

    @callback
    def takt(self) -> None:
        """Alle 30 s: auf Stille prüfen und anstoßen, was an Spooly fällig ist."""
        if not self._an or self._gesperrt:
            return
        jetzt = time.time()
        if self._leser_status == "connected" and not self._still and self._leser:
            if self._pushall_am is None:
                if jetzt - self._ruhe_seit >= STILL_PUSHALL:
                    # P1 und A1 schicken im Leerlauf lange nichts: erst nach einem pushall urteilen
                    self._pushall_am = jetzt
                    self._leser.pushall()
            elif jetzt - self._pushall_am >= STILL_DANACH:
                alt = self.status
                self._still = True
                self._zaehler["silent"] += 1
                _LOGGER.info("Printer %s is connected but silent, another program may be reading it", self.name)
                self._status_geaendert(alt)
        self._anstossen()

    @callback
    def _anstossen(self) -> None:
        # genau eine Sende-Aufgabe je Drucker, nie zwei /state-Aufrufe gleichzeitig
        if not self._an or self._gesperrt or self._stand is None:
            return
        if self._task is not None and not self._task.done():
            return
        jetzt = time.time()
        # ein X1 meldet sich jede Sekunde: nur eine Aufgabe anlegen, wenn wirklich etwas fällig ist
        if jetzt < self._pause_bis or self._naechste(jetzt) is None:
            return
        self._task = self._hass.async_create_task(self._senden(), f"spooly lan send {self.subentry_id}")

    def _naechste(self, jetzt: float) -> dict[str, Any] | None:
        assert self._stand is not None
        if self.status in OHNE_VERBINDUNG:
            if self._verb_gesendet is not None and jetzt - self._verb_gesendet < VERBINDUNG_ABSTAND:
                return None
            return {
                "print": None,
                "info": None,
                "prev_gcode_state": self._stand.sichern()["prev"],
                "started_at": None,
                "connection": "silent" if self._still else "disconnected",
            }
        return self._stand.faellig(jetzt)

    async def _senden(self) -> None:
        try:
            while self._an and not self._gesperrt:
                meldung = self._naechste(time.time())
                if meldung is None or not await self._schicken(meldung):
                    return
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - ein Fehler hier darf den Takt nie beenden
            self._warne("Sending the state of printer %s failed (%s)", self.name, type(err).__name__)

    def _warne(self, text: str, *args: Any) -> None:
        # einmal je Drucker, danach nur noch im Debug-Log
        _LOGGER.log(logging.WARNING if not self._gewarnt else logging.DEBUG, text, *args)
        self._gewarnt = True

    async def _schicken(self, meldung: dict[str, Any]) -> bool:
        """Eine Meldung abschicken. True, wenn die Schleife weitermachen darf."""
        verbindung = meldung["connection"] != "ok"
        body = dict(meldung)
        info = self._info if self._info_offen and not verbindung else None
        if info:
            body["info"] = _ohne_sn(info)
        if meldung["print"] is not None and self.record_left > 0:
            body["record"] = True
        try:
            antwort = await self._client.send_bambu_state(self.serial, body)
        except (SpoolyBusyError, SpoolyRateLimitError, SpoolyProExpiredError) as err:
            self._zaehler["failed"] += 1
            self._pausiere(min(getattr(err, "retry_after", MAX_PAUSE), MAX_PAUSE))
            return False
        except SpoolyAuthError:
            # um die Anmeldung kümmert sich der Coordinator, bis dahin nicht bei jeder Meldung des Druckers anfragen
            self._pausiere(60)
            return False
        except SpoolyConnectionError:
            self._zaehler["failed"] += 1
            self._pausiere(self._naechste_warte())
            return False
        except (SpoolyApiDisabledError, SpoolyScopeError):
            await self._sperre("blocked")
            return False
        except SpoolyHttpError as err:
            if err.status == 404:
                await self._sperre("removed")
                return False
            if err.status == 403:
                await self._sperre("blocked")
                return False
            return self._anderer_fehler(meldung, verbindung, err)
        except SpoolyError as err:
            return self._anderer_fehler(meldung, verbindung, err)

        self._zaehler["sent"] += 1
        self._warte = self._fehl_n = 0
        jetzt = time.time()
        if verbindung:
            # die Antwort zählt nicht, und der Stand bleibt unbestätigt
            self._verb_gesendet = jetzt
            return True
        if info is not None and info is self._info:
            self._info_offen = False
        assert self._stand is not None
        self._stand.bestaetigt(meldung, jetzt)
        self._eintrag.update(self._stand.sichern())
        block = meldung["print"]
        if (
            body.get("record")
            and isinstance(block, dict)
            and block.get("gcode_state") in ENDE
            and meldung["prev_gcode_state"] not in ENDE
        ):
            self._eintrag["record_left"] = max(0, self.record_left - 1)
            self._melde()
        self._speichern(True)
        if antwort.get("need_full"):
            self._zaehler["need_full"] += 1
            self._nf_serie += 1
            self._stand.alles_neu()
            if self._leser:
                self._leser.pushall(sofort=True)
            if self._nf_serie >= 3:
                # shortcut: nach drei need_full in Folge 60 s Ruhe statt Dauerschleife, bei Bedarf Ursache auf dem Server suchen
                self._nf_serie = 0
                self._pausiere(60)
                return False
        else:
            self._nf_serie = 0
        return True

    def _anderer_fehler(self, meldung: dict[str, Any], verbindung: bool, err: SpoolyError) -> bool:
        self._zaehler["failed"] += 1
        self._warne("Spooly did not accept the state of printer %s (%s)", self.name, _beschreibe(err))
        if verbindung:
            self._verb_gesendet = time.time()
            return False
        self._fehl_n = self._fehl_n + 1 if meldung == self._fehl_meldung else 1
        self._fehl_meldung = meldung
        if self._fehl_n >= MAX_VERSUCHE and self._stand is not None:
            # shortcut: eine Meldung, die Spooly dreimal ablehnt, gilt als erledigt; bei Bedarf Ablehnungen sammeln und dem Nutzer zeigen
            self._stand.bestaetigt(meldung, time.time())
            self._eintrag.update(self._stand.sichern())
            self._speichern(True)
            self._fehl_meldung, self._fehl_n = None, 0
            return True
        self._pausiere(self._naechste_warte())
        return False

    def _naechste_warte(self) -> int:
        self._warte = 5 if self._warte == 0 else min(self._warte * 2, MAX_PAUSE)
        return self._warte

    def _pausiere(self, sekunden: float) -> None:
        self._pause_bis = time.time() + sekunden
        if self._pause_timer:
            self._pause_timer()
        self._pause_timer = async_call_later(self._hass, sekunden, self._nach_pause)

    @callback
    def _nach_pause(self, _now: datetime) -> None:
        self._pause_timer = None
        self._anstossen()

    async def _sperre(self, grund: str) -> None:
        """Spooly will oder darf diesen Drucker nicht mehr: nichts mehr lesen und senden."""
        _LOGGER.warning("Spooly no longer accepts printer %s (%s)", self.name, grund)
        self._gesperrt = grund
        self._melde()
        await self._stoppe_leser()
        if grund == "removed":
            self._on_removed(self.subentry_id)


class LanManager:
    """Alle lokalen Drucker eines Eintrags: Speicher, Takt, Abgleich mit den Unter-Einträgen, Betriebsdaten."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: SpoolyClient) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._store = lan_store(hass, entry)
        self._daten: dict[str, Any] = {"printers": {}, "pending_delete": []}
        self.drucker: dict[str, Drucker] = {}
        # data des Unter-Eintrags beim Start, um Änderungen zu erkennen
        self._kopien: dict[str, dict[str, Any]] = {}
        self._neu_zuhoerer: list[Callable[[str, Drucker], None]] = []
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

    def add_new_listener(self, cb: Callable[[str, Drucker], None]) -> CALLBACK_TYPE:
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
            aktuell = bambu_subentries(self._entry)
            serials = {sub.data[CONF_SERIAL] for sub in aktuell.values()}
            # gelöscht, während die Integration aus war: bei Spooly nachholen
            for serial in [s for s in self._daten["printers"] if s not in serials]:
                del self._daten["printers"][serial]
                self._vormerken(serial)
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
            await self._abgleichen(bambu_subentries(self._entry))
            await self._nachholen()

    async def async_restart(self, subentry_id: str) -> None:
        async with self._lock:
            sub = bambu_subentries(self._entry).get(subentry_id)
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

    def _vormerken(self, serial: str) -> None:
        if serial not in self._daten["pending_delete"]:
            self._daten["pending_delete"].append(serial)

    def _eintrag_fuer(self, sub: ConfigSubentry) -> dict[str, Any]:
        serial = sub.data[CONF_SERIAL]
        eintrag = self._daten["printers"].get(serial)
        if eintrag is None:
            # erster Start dieses Druckers: der Mitschnitt kommt aus dem Wunsch beim Hinzufügen
            rest = sub.data.get(CONF_RECORD_PRINTS)
            eintrag = {
                "prev": None,
                "started_at": None,
                "record_left": rest if isinstance(rest, int) and rest > 0 else 0,
            }
            self._daten["printers"][serial] = eintrag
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
        serial = sub.data[CONF_SERIAL]
        if serial in self._daten["pending_delete"]:
            self._daten["pending_delete"].remove(serial)
        drucker = Drucker(self._hass, sub, self._client, self._eintrag_fuer(sub), self._speichern, self._entfernt)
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
        self._daten["printers"].pop(drucker.serial, None)
        self._vormerken(drucker.serial)
        await self._store.async_save(self._daten)

    async def _nachholen(self) -> None:
        """Abmeldungen bei Spooly, die noch offen sind. Scheitert eine, bleibt sie für das nächste Mal stehen."""
        if self._nachholt:
            return
        self._nachholt = True
        try:
            for serial in list(self._daten["pending_delete"]):
                try:
                    await self._client.remove_bambu_printer(serial)
                except SpoolyHttpError as err:
                    if err.status != 404:
                        _LOGGER.debug("Removing a printer at Spooly failed: %s", err)
                        continue
                except SpoolyConnectionError:
                    break
                except SpoolyError as err:
                    _LOGGER.debug("Removing a printer at Spooly failed: %s", type(err).__name__)
                    continue
                if serial in self._daten["pending_delete"]:
                    self._daten["pending_delete"].remove(serial)
                await self._store.async_save(self._daten)
        finally:
            self._nachholt = False

    # Betriebsdaten

    async def _betrieb_lauf(self, _now: datetime) -> None:
        if self._gestoppt:
            return
        self._betrieb_timer = async_call_later(self._hass, BETRIEB_ABSTAND, self._betrieb_lauf)
        await self.async_send_operating_data()

    async def async_send_operating_data(self) -> bool:
        """Eine Zeile je Drucker: Modell, Firmware, Verbindung und Zähler. Nie ein Fehler nach außen."""
        if self._betrieb_aus or not self.drucker or not self._entry.options.get(CONF_OPERATING_DATA, True):
            return False
        body = {
            "integration_version": VERSION,
            "ha_version": HA_VERSION,
            "printers": [d.betrieb() for d in self.drucker.values()],
        }
        try:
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
        serials = {sub.data[CONF_SERIAL] for sub in bambu_subentries(entry).values()}
        geladen = await store.async_load()
        if isinstance(geladen, dict) and isinstance(geladen.get("pending_delete"), list):
            serials.update(s for s in geladen["pending_delete"] if isinstance(s, str))
        for serial in serials:
            try:
                await client.remove_bambu_printer(serial)
            except SpoolyError:
                pass
    # shortcut: bei OAuth-Einträgen bleibt die Anmeldung bei Spooly stehen, der Nutzer entfernt sie dort; bei Bedarf den Token hier holen
    await store.async_remove()
