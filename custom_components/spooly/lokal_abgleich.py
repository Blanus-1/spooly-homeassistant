"""Liest nach lokalen Bambu-Drucken die Druckdatei vom Drucker und meldet Spooly den Verbrauch.

Nur lesen, der Drucker wird nie gesteuert. Ein Fehler hier darf die Sensoren nie stören.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from functools import partial
import logging
import time
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .api import SpoolyApiDisabledError, SpoolyClient, SpoolyError, SpoolyHttpError, SpoolyScopeError
from .const import CONF_ACCESS_CODE, CONF_CERTS, CONF_HOST, CONF_LOCAL_BAMBU, CONF_SERIAL, VENDOR_BAMBU
from .lan_manager import drucker_subentries
from .lokal.bambu_datei import FOUND, NOT_FOUND, Result, read_printer
from .lokal.ftps import reachable

_LOGGER = logging.getLogger(__name__)

MAX_TRIES = 3
KEEP_IDS = 500
# nach so vielen Sekunden beginnt ein Lauf keinen neuen Auftrag mehr
BUDGET = 90
# so nennt der Server Drucker, die Home Assistant selbst liest: ohne Adresse und ohne Zugangscode
QUELLE_HA = "home_assistant"


class LocalSync:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: SpoolyClient) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._running = False
        self._blocked = False
        self.last_run: datetime | None = None
        self.open_jobs = 0
        # letztes Ergebnis, Versuche und erledigte (oder aufgegebene) Aufträge, nur im Arbeitsspeicher
        self._results: dict[str, str] = {}
        self._tries: dict[str, int] = {}
        self._done: set[str] = set()
        # Aufträge, bei denen die Gramm bis zum Abbruch aus dem G-Code mitgeschickt wurden
        self._gcode: set[str] = set()

    async def async_run(self, _now: datetime | None = None) -> None:
        if self._running or self._blocked:
            return
        if not (self._entry.options.get(CONF_LOCAL_BAMBU, True) or drucker_subentries(self._entry, VENDOR_BAMBU)):
            return
        self._running = True
        try:
            await self._run()
        except SpoolyApiDisabledError:
            self._block()
        except SpoolyScopeError:
            self._block()
        except SpoolyHttpError as err:
            if err.status == 403 and err.code == "key_kind":
                self._block()
            else:
                _LOGGER.warning("Home network sync was rejected by Spooly (%s)", err)
        except SpoolyError as err:
            _LOGGER.debug("Home network sync stopped: %s", type(err).__name__)
        except Exception as err:  # noqa: BLE001 - dieser Pfad darf nie etwas anderes stören
            # nur der Typ: Meldungen von Netzwerkfehlern können Adressen enthalten
            _LOGGER.warning("Home network sync failed (%s)", type(err).__name__)
        finally:
            self._running = False

    def _block(self) -> None:
        self._blocked = True
        _LOGGER.info("Reading printers on the home network is not available for this Spooly key, skipping until restart")

    async def _run(self) -> None:
        self.last_run = dt_util.utcnow()
        data = await self._client.get_lan_bambu_jobs()
        jobs = self._open(data)
        self.open_jobs = len(jobs)
        if not jobs:
            return
        # Erst anklopfen: ein ausgeschalteter Drucker kostet so weder einen Versuch noch eine Anfrage bei Bambu,
        # und sein Druck wird gelesen, sobald er wieder an ist.
        up = set()
        own = self._own(data)
        for printer in data.get("drucker") or []:
            mine = [j for j in jobs if j.get("serial") == printer["serial"]]
            if not mine:
                continue
            ip = own[printer["serial"]][CONF_HOST] if printer["serial"] in own else printer.get("ip")
            if ip and await self._hass.async_add_executor_job(reachable, ip):
                up.add(printer["serial"])
            else:
                for job in mine:
                    self._note(job["id"], "printer_offline" if ip else "no_address")
        if not up:
            return
        if not up <= own.keys():
            # erst jetzt mit Zugangscodes, sonst fragt Spooly alle 5 Minuten bei Bambu nach
            data = await self._client.get_lan_bambu_jobs(codes=True)
            jobs = self._open(data)
        deadline = time.monotonic() + BUDGET
        for printer in data.get("drucker") or []:
            mine = [j for j in jobs if j.get("serial") == printer["serial"]]
            if not mine or printer["serial"] not in up:
                continue
            # der Zugangscode bleibt in dieser Schleife, er wird weder gespeichert noch geloggt
            eigen = own.get(printer["serial"])
            ip = eigen[CONF_HOST] if eigen else printer.get("ip")
            code = eigen[CONF_ACCESS_CODE] if eigen else printer.get("zugangscode")
            if not ip:
                continue
            if not code:
                # Spooly kam bei Bambu nicht an den Code: zählt als Versuch, sonst fragt jeder Takt neu bei Bambu
                for job in mine:
                    self._note(job["id"], "no_code", count=True)
                continue
            if time.monotonic() > deadline:
                break
            # nur eigene Drucker haben gemerkte Zertifikate
            read = partial(read_printer, certs=eigen.get(CONF_CERTS)) if eigen else read_printer
            results = await self._hass.async_add_executor_job(read, ip, code, mine, deadline)
            for job_id, result in results.items():
                await self._report(job_id, result)

    def _own(self, data: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Drucker, die Home Assistant selbst liest: ihre Daten stehen im Unter-Eintrag, nicht beim Server."""
        mine = {sub.data[CONF_SERIAL]: dict(sub.data) for sub in drucker_subentries(self._entry, VENDOR_BAMBU).values()}
        return {
            p["serial"]: mine[p["serial"]]
            for p in data.get("drucker") or []
            if p.get("quelle") == QUELLE_HA and p["serial"] in mine
        }

    def _open(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        return [j for j in data.get("jobs") or [] if j["id"] not in self._done]

    async def _report(self, job_id: str, result: Result) -> None:
        if result.kind not in (FOUND, NOT_FOUND):
            self._note(job_id, result.kind, count=True)
            return
        try:
            if result.kind == FOUND:
                if result.body and result.body.get("bis_abbruch"):
                    self._gcode.add(job_id)
                answer = await self._client.send_lan_bambu_file(job_id, result.body)
                self._note(job_id, answer.get("ergebnis", "unknown"), done=True)
            else:
                await self._client.lan_bambu_not_found(job_id)
                self._note(job_id, result.detail or NOT_FOUND, done=True)
        except SpoolyHttpError as err:
            # 404: den Auftrag gibt es nicht mehr. Alles andere (zu groß, abgelehnt) zählt als Versuch.
            self._note(job_id, f"http_{err.status}", done=err.status == 404, count=True)

    def _note(self, job_id: str, text: str, *, done: bool = False, count: bool = False) -> None:
        self._results.pop(job_id, None)
        self._results[job_id] = text
        if count:
            self._tries[job_id] = self._tries.get(job_id, 0) + 1
            done = done or self._tries[job_id] >= MAX_TRIES
        if done:
            self._done.add(job_id)
        while len(self._results) > KEEP_IDS:
            oldest = next(iter(self._results))
            del self._results[oldest]
            self._tries.pop(oldest, None)
            self._done.discard(oldest)
            self._gcode.discard(oldest)

    def zaehler(self) -> Counter[str]:
        """Wie oft welches Ergebnis zuletzt galt, ohne Auftrags-Ids."""
        return Counter(self._results.values())

    def diagnostics(self) -> dict[str, Any]:
        return {
            "enabled": bool(self._entry.options.get(CONF_LOCAL_BAMBU, True)),
            "blocked": self._blocked,
            "last_run": self.last_run.isoformat() if self.last_run else None,
            "open_jobs": self.open_jobs,
            "jobs": [
                {
                    "id": job_id,
                    "result": text,
                    "tries": self._tries.get(job_id, 0),
                    "done": job_id in self._done,
                    "gcode": job_id in self._gcode,
                }
                for job_id, text in self._results.items()
            ],
        }
