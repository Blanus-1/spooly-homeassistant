"""Holt Drucker alle fünf Minuten (beim Drucken jede Minute), Spulen und Slots höchstens alle fünf Minuten, den Rest stündlich und nach Aktionen."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
import hashlib
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    SpoolyApiDisabledError,
    SpoolyAuthError,
    SpoolyClient,
    SpoolyConnectionError,
    SpoolyError,
    SpoolyHttpError,
    SpoolyProExpiredError,
    SpoolyProRequiredError,
    SpoolyRateLimitError,
)
from .const import DOMAIN, EVENT_MAX_AGE, EVENT_MAX_PAGES, LIVE_INTERVAL, SLOW_INTERVAL, UPDATE_INTERVAL
from .lan_manager import LanManager
from .lokal_abgleich import LocalSync

_LOGGER = logging.getLogger(__name__)

type SpoolyConfigEntry = ConfigEntry[SpoolyCoordinator]

# so heißen die Ereignisse auf dem Bus von Home Assistant
EVENT_BUS = "spooly_event"


def events_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    return Store(hass, 1, f"spooly.{entry.entry_id}.ereignisse")


def _short_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def printer_key(printer: str) -> str:
    """Spooly liefert keine Drucker-Id, nur den Namen. Gleiche Namen fallen deshalb zusammen."""
    return _short_hash(printer)


def slot_key(printer: str, slot: str) -> str:
    return _short_hash(f"{printer}\n{slot}")


@dataclass
class SpoolyData:
    me: dict[str, Any]
    spools: dict[str, dict[str, Any]] = field(default_factory=dict)
    slots: dict[str, dict[str, Any]] = field(default_factory=dict)
    # Wartung: Aufgaben und Drucker je Id, dazu die Statistik des laufenden Monats
    tasks: dict[str, dict[str, Any]] = field(default_factory=dict)
    maint_printers: dict[str, dict[str, Any]] = field(default_factory=dict)
    statistics: dict[str, Any] = field(default_factory=dict)
    # Drucker je Kennung aus Spooly, dazu der letzte Druck
    printers: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_print: dict[str, Any] | None = None
    # offene Aufträge und aktive Projekte; None heißt "nie abgerufen" (Testphase), {} heißt "keine offen"
    orders: dict[str, dict[str, Any]] | None = None
    projects: dict[str, dict[str, Any]] | None = None
    # Aufträge mit abgelaufener Frist, bei jedem Lauf neu gezählt: so ändert sich die Zahl auch ohne neue Abrufe
    overdue: int = 0
    # Ereignisse dieses Takts (jedes Mal neu, nie aus dem Takt davor übernommen)
    events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def free(self) -> bool:
        """Konto ohne Pro: Spooly antwortet nur auf /me, die Drucker im Heimnetz laufen trotzdem."""
        return self.me.get("account") == "free"


class SpoolyCoordinator(DataUpdateCoordinator[SpoolyData]):
    config_entry: SpoolyConfigEntry

    def __init__(self, hass: HomeAssistant, entry: SpoolyConfigEntry, client: SpoolyClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
            # nur melden, wenn sich wirklich etwas geändert hat: im Minutentakt sonst unnötig viel Arbeit
            always_update=False,
        )
        self.client = client
        self.local = LocalSync(hass, entry, client)
        self.lan = LanManager(hass, entry, client)
        self.hub_device_id = ""
        self._duplicate_slots: set[str] = set()
        self._duplicate_printers: set[str] = set()
        self._full_at: datetime | None = None
        # so lange warten Spulen und Slots schon auf den nächsten Abruf (gezählt in Takten, nicht in Uhrzeit)
        self._spulen_wartezeit = timedelta(0)
        # Cursor der Ereignisse, dauerhaft gespeichert; None heißt "noch nie gefragt"
        self._events_store = events_store(hass, entry)
        self._events_loaded = False
        self.events_cursor: int | None = None
        self.events_fired = 0

    async def async_refresh_all(self) -> None:
        """Nach einer Aktion alles neu holen, auch Wartung und Statistik."""
        self._full_at = None
        await self.async_request_refresh()

    async def _async_update_data(self) -> SpoolyData:
        try:
            return await self._fetch()
        except SpoolyAuthError as err:
            raise ConfigEntryAuthFailed from err
        except SpoolyProExpiredError as err:
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="pro_expired") from err
        except SpoolyApiDisabledError as err:
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="api_disabled") from err
        except SpoolyRateLimitError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="rate_limited",
                retry_after=err.retry_after,
            ) from err
        except SpoolyConnectionError as err:
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="cannot_connect") from err
        except SpoolyError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="api_error",
                translation_placeholders={"error": str(err)},
            ) from err

    async def _fetch(self) -> SpoolyData:
        data = await self._fetch_data()
        # solange ein Drucker druckt, jede Minute, sonst alle 5 Minuten (gilt ab dem nächsten Planen)
        druckt = any(p.get("printing") is True for p in data.printers.values())
        self.update_interval = LIVE_INTERVAL if druckt else UPDATE_INTERVAL
        events = [] if data.free else await self._fetch_events()
        return replace(data, overdue=_overdue(data.orders), events=events)

    async def _fetch_events(self) -> list[dict[str, Any]]:
        """Neue Ereignisse seit dem gespeicherten Cursor, die frisch genug zum Feuern sind.

        Auf den Bus geht jedes gleich hier, der Cursor rückt erst danach vor und wird gespeichert:
        ein Neustart spielt so nichts doppelt ab und verliert nichts. Ältere als eine Stunde
        (Home Assistant war lange aus) feuern nicht, der Cursor geht trotzdem weiter.
        """
        if not self._events_loaded:
            stored = await self._events_store.async_load()
            cursor = stored.get("cursor") if isinstance(stored, dict) else None
            self.events_cursor = cursor if isinstance(cursor, int) else None
            self._events_loaded = True
        fired: list[dict[str, Any]] = []
        for _ in range(EVENT_MAX_PAGES):
            try:
                page = await self.client.get_events(self.events_cursor)
            except (SpoolyProExpiredError, SpoolyProRequiredError, SpoolyHttpError):
                break  # kein Pro, älterer Server (404) oder Fehler: der Rest läuft trotzdem, der Cursor bleibt
            except SpoolyError:
                if not fired:
                    raise
                break  # was schon gefeuert ist, bleibt gültig
            # beim ersten Start nur den Stand merken, nichts nachspielen
            items = (page.get("items") or []) if self.events_cursor is not None else []
            now = dt_util.utcnow()
            for event in items:
                if not isinstance(event, dict) or not isinstance(event.get("type"), str) or not isinstance(event.get("id"), int):
                    continue
                if _fresh(event, now):
                    self._fire(event)
                    fired.append(event)
            cursor = page.get("cursor")
            if isinstance(cursor, int) and cursor != self.events_cursor:
                self.events_cursor = cursor
                await self._events_store.async_save({"cursor": cursor})
            if not page.get("more") or self.events_cursor is None:
                break
        return fired

    def _fire(self, event: dict[str, Any]) -> None:
        self.events_fired += 1
        self.hass.bus.async_fire(
            EVENT_BUS,
            {
                "type": event["type"],
                "id": event["id"],
                "created_at": event.get("created_at"),
                "object": event.get("object") or {},
                "data": event.get("data") or {},
                "entry_id": self.config_entry.entry_id,
            },
        )

    async def _fetch_data(self) -> SpoolyData:
        now = dt_util.utcnow()
        old = self.data
        if old and not old.free and self._full_at and now - self._full_at < SLOW_INTERVAL:
            try:
                data = replace(old, printers=self._index_printers(await self.client.get_printers()))
                # der Takt kann schneller sein, Spulen und Slots holen wir trotzdem höchstens alle 5 Minuten
                self._spulen_wartezeit += self.update_interval or UPDATE_INTERVAL
                if self._spulen_wartezeit >= UPDATE_INTERVAL:
                    spools = await self.client.get_spools()
                    slots = await self.client.get_slots()
                    data = replace(data, spools={s["id"]: s for s in spools}, slots=self._index_slots(slots))
                    self._spulen_wartezeit = timedelta(0)
            except SpoolyProExpiredError:
                pass  # Pro vorbei: /me entscheidet unten, ob das Konto jetzt frei ist
            else:
                return data

        me = await self.client.get_me()
        if me.get("account") == "free":
            # alles außer /me antwortet ohne Pro mit 403
            return SpoolyData(me=me)
        printers = await self.client.get_printers()
        spools = await self.client.get_spools()
        slots = await self.client.get_slots()
        maintenance = await self.client.get_maintenance()
        today = dt_util.now()
        statistics = await self.client.get_statistics(today.year, today.month)
        last_print = await self.client.get_last_print()
        # Aufträge und Projekte nur mit echtem Pro, in der Testphase gibt es sie nicht
        orders = projects = None
        if me.get("account") == "pro":
            orders, projects = (old.orders, old.projects) if old else (None, None)
            try:
                fresh_orders = await self.client.get_orders("active")
                fresh_projects = await self.client.get_projects("active")
                orders = {o["id"]: o for o in fresh_orders}
                projects = {p["id"]: p for p in fresh_projects}
            except SpoolyProRequiredError:
                pass  # Spooly sieht das Konto anders: der alte Stand bleibt, nichts wird gelöscht
            except SpoolyHttpError as err:
                if err.status != 404:
                    raise
                # älterer Server ohne Aufträge: der Rest kommt trotzdem an
        self._full_at = now
        self._spulen_wartezeit = timedelta(0)
        return SpoolyData(
            me=me,
            spools={s["id"]: s for s in spools},
            slots=self._index_slots(slots),
            tasks={t["id"]: t for t in maintenance["tasks"]},
            maint_printers={p["printer_id"]: p for p in maintenance["printers"]},
            statistics=statistics,
            printers=self._index_printers(printers),
            last_print=last_print,
            orders=orders,
            projects=projects,
        )

    def _index_printers(self, printers: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        indexed: dict[str, dict[str, Any]] = {}
        names: set[str] = set()
        for item in printers:
            name = item.get("name")
            # zwei Drucker mit gleichem Namen teilen sich ein Gerät, der erste gewinnt (wie bei den Slots)
            if name and name in names:
                if item["printer_id"] not in self._duplicate_printers:
                    self._duplicate_printers.add(item["printer_id"])
                    _LOGGER.warning(
                        "Printer %s appears more than once, only the first is shown. "
                        "Give the printers different names in Spooly",
                        name,
                    )
                continue
            if name:
                names.add(name)
            indexed[item["printer_id"]] = item
        return indexed

    def _index_slots(self, slots: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        indexed: dict[str, dict[str, Any]] = {}
        for item in slots:
            key = slot_key(item["printer"], item["slot"])
            if key in indexed:
                # zwei Drucker mit gleichem Namen lassen sich nicht trennen, der erste gewinnt
                if key not in self._duplicate_slots:
                    self._duplicate_slots.add(key)
                    _LOGGER.warning(
                        "Slot %s of printer %s appears more than once, only the first is shown. "
                        "Give the printers different names in Spooly",
                        item["slot"],
                        item["printer"],
                    )
                continue
            indexed[key] = item
        return indexed


def _fresh(event: dict[str, Any], now: datetime) -> bool:
    """Nicht älter als EVENT_MAX_AGE; ohne lesbare Zeit gilt das Ereignis als frisch."""
    value = event.get("created_at")
    created = dt_util.parse_datetime(value) if isinstance(value, str) else None
    if created is None:
        return True
    if created.tzinfo is None:
        created = created.replace(tzinfo=dt_util.UTC)
    return now - created <= EVENT_MAX_AGE


def _overdue(orders: dict[str, dict[str, Any]] | None) -> int:
    """Wie viele offene Aufträge eine Frist haben, die schon vorbei ist."""
    now = dt_util.utcnow()
    return sum(1 for o in (orders or {}).values() if (d := parse_deadline(o)) and d < now)


def parse_deadline(order: dict[str, Any]) -> datetime | None:
    """Die Frist eines Auftrags mit Zeitzone, ohne Angabe gilt UTC."""
    value = order.get("deadline")
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
    if parsed is not None and parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return parsed
