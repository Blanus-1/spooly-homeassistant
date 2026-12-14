"""Gemeinsame Hilfen: eine kleine Fake-Version von /api/v1."""

from __future__ import annotations

import asyncio
import copy
from datetime import timedelta
import re
from typing import Any

from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spooly.config_flow import key_id
from custom_components.spooly.const import (
    CONF_ACCESS_CODE,
    CONF_API_KEY,
    CONF_CERTS,
    CONF_HOST,
    CONF_MODEL,
    CONF_PORT,
    CONF_PRINTER_KEY,
    CONF_RECORD_PRINTS,
    CONF_SERIAL,
    CONF_TOOLS,
    CONF_URL,
    CONF_VENDOR,
    DEFAULT_URL,
    SUBENTRY_PRINTER,
    VENDOR_BAMBU,
    VENDOR_CREALITY,
    VENDOR_KLIPPER,
    VENDOR_PRUSA,
)

KEY = "spk_geheimer_testschluessel_0815"

# Der Server lehnt jedes unbekannte Feld mit 422 ab, die Fake-Version auch
ANMELDEN_KEYS = {"serial", "name", "model", "firmware"}
STATE_KEYS = {"print", "info", "prev_gcode_state", "started_at", "connection", "record"}
ANMELDEN_KLIPPER_KEYS = {"key", "name", "hostname", "firmware"}
ANMELDEN_CREALITY_KEYS = {"key", "name", "hostname", "firmware", "model"}
ANMELDEN_PRUSA_KEYS = ANMELDEN_CREALITY_KEYS
STATE_KLIPPER_KEYS = {
    "live", "heads_state", "map_table", "printer_state", "tool_count", "firmware", "firmware_version", "jobs", "record", "raw",
}
BETRIEB_KEYS = {"integration_version", "ha_version", "printers"}
FEHLER_KEYS = {"abruf", "status", "code", "anzahl"}
BETRIEB_DRUCKER_KEYS = {"vendor", "model", "firmware", "connected", "error", "counters"}


def make_spool(n: int, **extra: Any) -> dict[str, Any]:
    spool = {
        "id": f"spool-{n}",
        "number": n,
        "title": f"PLA Basic Schwarz {n}",
        "manufacturer": "Bambu Lab",
        "material": "PLA",
        "finish": "Matt",
        "color_hex": "#111111",
        "remaining_grams": 800.0,
        "spool_size_grams": 1000.0,
        "fill_level": None,
        "location": "Regal 1 · Platz 4",
        "location_id": "loc-2",
        "color_name": "Jade White",
        "empty_spool_grams": 250,
        "place": 4,
        "archived": False,
    }
    spool.update(extra)
    return spool


def make_printer(printer_id: str = "prn-1", name: str | None = "Bambu X1C", **extra: Any) -> dict[str, Any]:
    printer = {
        "printer_id": printer_id,
        "printer": name,
        "hours": 120.5,
        "prints": 40,
        "filament_kg": 3.2,
        "due_count": 1,
        "soon_count": 1,
        "health_score": 80,
        "hours_confirmed": True,
    }
    printer.update(extra)
    return printer


def make_live(printer_id: str = "prn-1", name: str | None = "Bambu X1C", **extra: Any) -> dict[str, Any]:
    """Ein Drucker aus /printers (Live-Stand), nicht zu verwechseln mit dem aus /maintenance."""
    printer = {
        "printer_id": printer_id,
        "name": name,
        "vendor": "bambu",
        "model": "X1C",
        "state": "online",
        "printing": False,
        "progress_percent": None,
        "remaining_minutes": None,
        "layer": None,
        "total_layers": None,
        "active_spool": None,
        "live_at": None,
        "units": [],
    }
    printer.update(extra)
    return printer


def make_unit(unit: str = "AMS 1", **extra: Any) -> dict[str, Any]:
    item = {
        "unit": unit,
        "humidity_percent": None,
        "humidity_level": 4,
        "temperature_c": 24.5,
        "measured_at": "2026-12-05T10:00:00Z",
    }
    item.update(extra)
    return item


def make_order(n: int = 1, **extra: Any) -> dict[str, Any]:
    order = {
        "id": f"order-{n}",
        "name": f"Auftrag {n}",
        "customer": "Kundin Meier",
        "status": "active",
        "deadline": "2099-01-01T12:00:00+00:00",
        "budget": 80.0,
        "selling_price": 60.0,
        "self_cost": 12.5,
        "price": 60.0,
        "profit": 47.5,
        "progress_percent": 40,
        "project_id": f"proj-{n}",
        "created_at": "2026-11-01T09:00:00+00:00",
    }
    order.update(extra)
    return order


def make_project(n: int = 1, **extra: Any) -> dict[str, Any]:
    project = {
        "id": f"proj-{n}",
        "name": f"Projekt {n}",
        "status": "printing",
        "prints_done": 2,
        "prints_total": 5,
        "progress_percent": 40,
        "remaining_minutes": 300,
        "remaining_grams": 120.0,
        "filament_missing": False,
        "deadline": "2099-12-31",
    }
    project.update(extra)
    return project


def make_event(
    n: int,
    kind: str,
    obj: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
    age: timedelta = timedelta(0),
) -> dict[str, Any]:
    """Ein Ereignis aus /events mit der Id n, so alt wie `age`."""
    return {
        "id": n,
        "type": kind,
        "created_at": (dt_util.utcnow() - age).isoformat(),
        "object": obj or {},
        "data": data or {},
    }


def make_task(task_id: str = "task-1", printer_id: str = "prn-1", **extra: Any) -> dict[str, Any]:
    task = {
        "id": task_id,
        "printer_id": printer_id,
        "printer": "Bambu X1C",
        "name": "Düse wechseln",
        "status": "due",
        "metric": "hours",
        "interval": 200,
        "used": 210.0,
        "remaining": -10.0,
        "eta_days": None,
        "snoozed_until": None,
        "last_done_at": "2026-09-01T10:00:00Z",
        "default_action": "replace",
    }
    task.update(extra)
    return task


def make_slot(
    printer: str, slot: str, spool: dict[str, Any] | None = None, slot_id: str | None = None
) -> dict[str, Any]:
    item = None
    if spool is not None:
        item = {k: spool[k] for k in ("id", "number", "title", "material", "color_hex")}
    slot_item = {"printer": printer, "slot": slot, "spool": item}
    if slot_id is not None:
        slot_item["slot_id"] = slot_id
    return slot_item


def _fehler_ok(fehler: Any) -> bool:
    """Der Vertrag für "fehler": höchstens 20 Einträge, je genau die vier Felder in den Grenzen."""
    return (
        isinstance(fehler, list)
        and len(fehler) <= 20
        and all(
            isinstance(e, dict)
            and set(e) == FEHLER_KEYS
            and isinstance(e["abruf"], str)
            and len(e["abruf"]) <= 80
            and isinstance(e["status"], int)
            and 0 <= e["status"] <= 599
            and (e["code"] is None or (isinstance(e["code"], str) and len(e["code"]) <= 40))
            and isinstance(e["anzahl"], int)
            and e["anzahl"] >= 0
            for e in fehler
        )
    )


def _zahlen_ok(zahlen: Any) -> bool:
    """Wie der Server: Schlüssel [a-z0-9_] mit 1 bis 40 Zeichen, höchstens 20, Werte 0 bis 1.000.000."""
    return (
        isinstance(zahlen, dict)
        and len(zahlen) <= 20
        and all(
            re.fullmatch(r"[a-z0-9_]{1,40}", k)
            and isinstance(v, int)
            and not isinstance(v, bool)
            and 0 <= v <= 1_000_000
            for k, v in zahlen.items()
        )
    )


class FakeSpooly:
    """Beantwortet /me, /spools, /slots, /printers, /orders, /projects, /prints, /locations, /maintenance und /statistics aus dem Speicher und nimmt Änderungen an.

    Fehler lassen sich einschalten: `fail` für alle Pfade, `fail_write` nur für ändernde Aufrufe.
    """

    def __init__(self, aioclient_mock: AiohttpClientMocker, base_url: str = DEFAULT_URL) -> None:
        self.mock = aioclient_mock
        self.me = {
            "account": "pro",
            "calls_today": 12,
            "daily_limit": 10000,
            "key_name": "Home Assistant",
            "key_kind": "home_assistant",
            "account_id": "acc-1",
            "currency": "EUR",
            # darf die Verbindung Drucker mitlesen (ältere Server liefern das Feld nicht)
            "can_follow": True,
        }
        # Konto ohne Pro: /me meldet "free", alles außer /me und /lan/ antwortet mit 403 pro_expired
        self.free = False
        # überschreibt die Kontoart in /me (pro, trial); Aufträge und Projekte gibt es nur mit "pro", sonst 403 pro_required
        self.account: str | None = None
        # erzwingt 403 pro_required für Aufträge und Projekte, auch bei einem Pro-Konto
        self.pro_required = False
        # älterer Server ohne /orders und /projects: beide antworten mit 404
        self.old_server = False
        # lokale Bambu-Drucke: Antwort von /lan/bambu/jobs (mit codes=true kommen die Zugangscodes), Fehler nur für /lan/
        self.lan: dict[str, Any] = {"drucker": [], "jobs": [], "hinweis": None}
        self.lan_error: tuple[int, str] | None = None
        self.lan_answer: dict[str, Any] = {"ergebnis": "gebucht", "grund": None}
        self.lan_queries: list[dict[str, str]] = []
        # Home Assistant liest Bambu-Drucker selbst: Bodies je Seriennummer, Anmeldungen, Abmeldungen, Betriebsdaten
        self.states: dict[str, list[dict[str, Any]]] = {}
        self.capabilities: dict[str, Any] = {"vendors": {"bambu": {"enabled": True, "verified_models": ["X1C", "P1S"]}}}
        self.registered: list[dict[str, Any]] = []
        self.removed: list[str] = []
        # Bambu-Konto: die Fähigkeit bambu.cloud, der Zugangscode je Seriennummer und die Antwort beim Anmelden
        self.bambu_cloud = False
        self.access_codes: dict[str, str] = {}
        # die Adresse, die der Drucker selbst über die Bambu-Cloud meldet (lan_ip, sonst null)
        self.lan_ips: dict[str, str] = {}
        self.access_code_requests: list[str] = []
        self.access_code_error: tuple[int, str] | None = None
        self.register_cloud = False
        # Klipper-Drucker: Anmeldungen, Abmeldungen und Bodys je Schlüssel (Fehler gelten wie bei Bambu)
        self.klipper_registered: list[dict[str, Any]] = []
        self.klipper_removed: list[str] = []
        self.klipper_states: dict[str, list[dict[str, Any]]] = {}
        # Creality-Drucker, dieselben Fehler und dieselbe Strenge
        self.creality_registered: list[dict[str, Any]] = []
        self.creality_removed: list[str] = []
        self.creality_states: dict[str, list[dict[str, Any]]] = {}
        # Prusa-Drucker, dieselben Fehler und dieselbe Strenge
        self.prusa_registered: list[dict[str, Any]] = []
        self.prusa_removed: list[str] = []
        self.prusa_states: dict[str, list[dict[str, Any]]] = {}
        self.diagnostics_bodies: list[dict[str, Any]] = []
        # ein älterer Server kennt das Feld "fehler" noch nicht und antwortet mit 422
        self.diagnostics_ohne_fehler = False
        # ... und ebenso die Felder "gefunden" und "dateien"
        self.diagnostics_ohne_zahlen = False
        # True für jede Antwort, oder eine Liste: je Antwort der nächste Wert, danach False
        self.need_full: bool | list[bool] = False
        # (Status, Fehlercode, Header) nur für /state, DELETE und Anmeldung einzeln einstellbar
        self.state_error: tuple[int, str, dict[str, str]] | None = None
        self.delete_error: tuple[int, str] | None = None
        self.register_error: tuple[int, str] | None = None
        self.diagnostics_error: tuple[int, str] | None = None
        # hält /state an, bis das Ereignis gesetzt ist, und zählt gleichzeitige Aufrufe
        self.state_gate: asyncio.Event | None = None
        self.state_exc: Exception | None = None
        self.state_running = 0
        self.state_max_running = 0
        self.spools: list[dict[str, Any]] = [make_spool(1)]
        self.archived: list[dict[str, Any]] = []
        self.slots: list[dict[str, Any]] = []
        self.printers: list[dict[str, Any]] = []
        self.orders: list[dict[str, Any]] = []
        self.projects: list[dict[str, Any]] = []
        self.prints: list[dict[str, Any]] = []
        # Ereignisse nach Id aufsteigend; Abfragen von /events als (after, limit)
        self.events: list[dict[str, Any]] = []
        self.event_queries: list[tuple[str | None, str]] = []
        # Abfragen von /orders und /projects: der Wert von status
        self.order_queries: list[str] = []
        self.project_queries: list[str] = []
        self.maint_printers: list[dict[str, Any]] = []
        self.tasks: list[dict[str, Any]] = []
        self.statistics: dict[str, Any] = {
            "grams": 0,
            "prints": 0,
            "hours": 0,
            "filament_cost": 0,
            "currency": "EUR",
            "stock": {"active_spools": 0, "remaining_grams": 0, "stock_value": 0, "total_spent": 0},
        }
        # Abfragen von /statistics: (Jahr, Monat)
        self.statistics_queries: list[tuple[str, str]] = []
        self.locations: list[dict[str, Any]] = [
            {"id": "loc-1", "name": "Schrank 01 · Fach vorne", "is_default": False},
            {"id": "loc-2", "name": "Regal 1", "is_default": True},
        ]
        # (Status, Fehlercode, Header), gilt für alle Pfade
        self.error: tuple[int, str, dict[str, str]] | None = None
        # (Status, Körper, Header), gilt nur für ändernde Aufrufe
        self.write_error: tuple[int, Any, dict[str, str]] | None = None
        self.write_exc: Exception | None = None
        self.paths: list[str] = []
        # alle Aufrufe mit ihrem Autorisierungskopf: (Methode, Pfad, Kopfzeilen)
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        # nur ändernde Aufrufe: (Methode, Pfad, Körper)
        self.writes: list[tuple[str, str, Any]] = []
        pattern = re.compile(re.escape(base_url) + "/")
        for register in (aioclient_mock.get, aioclient_mock.post, aioclient_mock.put, aioclient_mock.delete):
            register(pattern, side_effect=self._handle)

    def fail(self, status: int, code: str, headers: dict[str, str] | None = None) -> None:
        self.error = (status, code, headers or {})

    def fail_write(
        self, status: int, code: str = "", headers: dict[str, str] | None = None, body: Any = None
    ) -> None:
        self.write_error = (status, body if body is not None else {"detail": {"code": code, "message": "Fehler"}}, headers or {})

    def recover(self) -> None:
        self.error = None
        self.write_error = None
        self.write_exc = None

    @property
    def tokens(self) -> list[str]:
        """Die Zugangstoken, mit denen die Aufrufe kamen, in der Reihenfolge."""
        return [h["Authorization"].removeprefix("Bearer ") for _, _, h in self.requests]

    async def _handle(self, method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        method = method.upper()
        path = url.path.rsplit("/api/v1", 1)[1]
        headers = dict(self.mock.mock_calls[-1][3] or {})
        self.requests.append((method, path, headers))
        if method == "GET":
            self.paths.append(path)
        else:
            self.writes.append((method, path, data))
        if self.error:
            status, code, err_headers = self.error
            body = {"detail": {"code": code, "message": "Fehler"}}
            return AiohttpClientMockResponse(method, url, status=status, json=body, headers=err_headers)
        if path.startswith("/lan/") and self.lan_error:
            status, code = self.lan_error
            body = {"detail": {"code": code, "message": "Fehler"}}
            return AiohttpClientMockResponse(method, url, status=status, json=body)
        if self.free and path != "/me" and not path.startswith("/lan/"):
            body = {"detail": {"code": "pro_expired", "message": "Fehler"}}
            return AiohttpClientMockResponse(method, url, status=403, json=body)
        if path.startswith("/lan/capabilities") or path.startswith("/lan/diagnostics") or path.startswith("/lan/bambu/printers") or path.startswith("/lan/klipper/printers") or path.startswith("/lan/creality/printers") or path.startswith("/lan/prusa/printers"):
            return await self._lan_ha(method, url, path, data)
        if method != "GET":
            return self._write(method, url, path, data)
        if path == "/me":
            body = {**self.me, "account": "free"} if self.free else {**self.me, **({"account": self.account} if self.account else {})}
        elif path == "/lan/bambu/jobs":
            self.lan_queries.append(dict(url.query))
            codes = url.query.get("codes") == "true"
            body = {**self.lan, "drucker": [{**p, **({} if codes else {"zugangscode": None})} for p in self.lan["drucker"]]}
        elif path == "/slots":
            body = {"items": self.slots}
        elif path == "/printers":
            body = {"items": self.printers}
        elif path == "/prints":
            limit = int(url.query["limit"])
            body = {"items": self.prints[:limit], "total": len(self.prints), "limit": limit, "offset": 0}
        elif path == "/events":
            # wie der Server: ohne after nur der Stand, mit after die neueren, more heißt "nachladen"
            if self.old_server:
                return AiohttpClientMockResponse(method, url, status=404, json={"detail": {"code": "not_found"}})
            if self.pro_required:
                body = {"detail": {"code": "pro_required", "message": "Fehler"}}
                return AiohttpClientMockResponse(method, url, status=403, json=body)
            limit = int(url.query["limit"])
            self.event_queries.append((url.query.get("after"), url.query["limit"]))
            if not 1 <= limit <= 200:
                return AiohttpClientMockResponse(method, url, status=422, json={"detail": "limit"})
            stand = self.events[-1]["id"] if self.events else 0
            if "after" not in url.query:
                body = {"items": [], "cursor": stand, "more": False}
            else:
                after = int(url.query["after"])
                neu = [e for e in self.events if e["id"] > after]
                items = neu[:limit]
                body = {"items": items, "cursor": items[-1]["id"] if items else after, "more": len(neu) > len(items)}
        elif path in ("/orders", "/projects"):
            if self.old_server:
                return AiohttpClientMockResponse(method, url, status=404, json={"detail": {"code": "not_found"}})
            if self.pro_required or (self.account or self.me["account"]) != "pro":
                body = {"detail": {"code": "pro_required", "message": "Fehler"}}
                return AiohttpClientMockResponse(method, url, status=403, json=body)
            (self.order_queries if path == "/orders" else self.project_queries).append(url.query["status"])
            items = self.orders if path == "/orders" else self.projects
            limit, offset = int(url.query["limit"]), int(url.query["offset"])
            if limit > 200:  # wie der Server: höchstens 200 je Seite
                return AiohttpClientMockResponse(method, url, status=422, json={"detail": "limit"})
            body = {"items": items[offset : offset + limit], "total": len(items), "limit": limit, "offset": offset}
        elif path == "/maintenance":
            body = {
                "printers": self.maint_printers,
                "tasks": self.tasks,
                "printers_without_plan": [],
                "due_count": sum(t["status"] == "due" for t in self.tasks),
                "soon_count": sum(t["status"] == "soon" for t in self.tasks),
                "snoozed_count": 0,
            }
        elif path == "/statistics":
            self.statistics_queries.append((url.query["year"], url.query["month"]))
            body = self.statistics
        elif path == "/locations":
            body = {"items": self.locations}
        elif path == "/spools":
            query = url.query
            limit, offset = int(query["limit"]), int(query["offset"])
            if limit > 500:
                return AiohttpClientMockResponse(method, url, status=422, json={"detail": "limit"})
            body = {
                "items": self.spools[offset : offset + limit],
                "total": len(self.spools),
                "limit": limit,
                "offset": offset,
            }
        else:
            return AiohttpClientMockResponse(method, url, status=404, json={})
        return AiohttpClientMockResponse(method, url, json=body)

    async def _lan_ha(self, method: str, url: Any, path: str, data: Any) -> AiohttpClientMockResponse:
        """Die Routen für Drucker, die Home Assistant selbst liest. Streng wie der Server."""

        def fail(status: int, code: str, headers: dict[str, str] | None = None) -> AiohttpClientMockResponse:
            body = {"detail": {"code": code, "message": "Fehler"}}
            return AiohttpClientMockResponse(method, url, status=status, json=body, headers=headers or {})

        def ok(body: Any) -> AiohttpClientMockResponse:
            return AiohttpClientMockResponse(method, url, json=body)

        parts = path.strip("/").split("/")
        if method == "GET" and path == "/lan/capabilities":
            if not self.bambu_cloud:
                return ok(self.capabilities)
            bambu = {**self.capabilities["vendors"]["bambu"], "cloud": True}
            return ok({**self.capabilities, "vendors": {**self.capabilities["vendors"], "bambu": bambu}})
        if method == "GET" and parts[:3] == ["lan", "bambu", "printers"] and parts[4:] == ["access-code"]:
            self.access_code_requests.append(parts[3])
            if self.access_code_error:
                return fail(*self.access_code_error, headers={"Retry-After": "30"} if self.access_code_error[0] in (429, 503) else None)
            if parts[3] not in self.access_codes:
                return fail(404, "not_found")
            return ok({"access_code": self.access_codes[parts[3]], "lan_ip": self.lan_ips.get(parts[3])})
        if method == "POST" and path == "/lan/bambu/printers":
            if not isinstance(data, dict) or set(data) != ANMELDEN_KEYS:
                return fail(422, "invalid_input")
            self.registered.append(data)
            if self.register_error:
                return fail(*self.register_error)
            return ok({"printer_id": "prn-lan-1", "status": "neu", **({"cloud": True} if self.register_cloud else {})})
        if method == "DELETE" and parts[:3] == ["lan", "bambu", "printers"] and len(parts) == 4:
            self.removed.append(parts[3])
            if self.delete_error:
                return fail(*self.delete_error)
            return ok({"ok": True})
        for vendor, anmelden_keys, registered, removed, states in (
            ("klipper", ANMELDEN_KLIPPER_KEYS, self.klipper_registered, self.klipper_removed, self.klipper_states),
            ("creality", ANMELDEN_CREALITY_KEYS, self.creality_registered, self.creality_removed, self.creality_states),
            ("prusa", ANMELDEN_PRUSA_KEYS, self.prusa_registered, self.prusa_removed, self.prusa_states),
        ):
            if method == "POST" and path == f"/lan/{vendor}/printers":
                if not isinstance(data, dict) or not {"key", "name"} <= set(data) <= anmelden_keys:
                    return fail(422, "invalid_input")
                registered.append(data)
                if self.register_error:
                    return fail(*self.register_error)
                return ok({"printer_id": "prn-lan-2", "status": "neu"})
            if method == "DELETE" and parts[:3] == ["lan", vendor, "printers"] and len(parts) == 4:
                removed.append(parts[3])
                if self.delete_error:
                    return fail(*self.delete_error)
                return ok({"ok": True})
            if method == "POST" and parts[:3] == ["lan", vendor, "printers"] and len(parts) == 5 and parts[4] == "state":
                if (
                    not re.fullmatch(r"[0-9a-f]{32}", parts[3])
                    or not isinstance(data, dict)
                    or not set(data) <= STATE_KLIPPER_KEYS
                    or len(data.get("jobs", [])) > 10
                    or ("raw" in data and data.get("record") is not True)
                ):
                    return fail(422, "invalid_input")
                states.setdefault(parts[3], []).append(data)
                if self.state_exc:
                    raise self.state_exc
                if self.state_error:
                    status, code, headers = self.state_error
                    return fail(status, code, headers)
                return ok({"ok": True, "new": len(data.get("jobs", [])), "total": len(data.get("jobs", []))})
        if method == "POST" and path == "/lan/diagnostics":
            if (
                not isinstance(data, dict)
                or set(data) - {"fehler", "gefunden", "dateien"} != BETRIEB_KEYS
                or (self.diagnostics_ohne_zahlen and {"gefunden", "dateien"} & set(data))
                or not all(_zahlen_ok(data[k]) for k in ("gefunden", "dateien") if k in data)
                or ("fehler" in data and (self.diagnostics_ohne_fehler or not _fehler_ok(data["fehler"])))
                or not all(isinstance(p, dict) and set(p) == BETRIEB_DRUCKER_KEYS for p in data["printers"])
                or not all(isinstance(v, int) for p in data["printers"] for v in p["counters"].values())
            ):
                return fail(422, "invalid_input")
            self.diagnostics_bodies.append(data)
            if self.diagnostics_error:
                return fail(*self.diagnostics_error)
            return ok({"ok": True})
        if method == "POST" and parts[:3] == ["lan", "bambu", "printers"] and len(parts) == 5 and parts[4] == "state":
            if (
                not isinstance(data, dict)
                or not set(data) <= STATE_KEYS
                or ("record" in data and data["record"] is not True)
                or data.get("connection", "ok") not in ("ok", "silent", "disconnected")
            ):
                return fail(422, "invalid_input")
            self.states.setdefault(parts[3], []).append(data)
            if self.state_exc:
                raise self.state_exc
            self.state_running += 1
            self.state_max_running = max(self.state_max_running, self.state_running)
            try:
                if self.state_gate is not None:
                    await self.state_gate.wait()
            finally:
                self.state_running -= 1
            if self.state_error:
                status, code, headers = self.state_error
                return fail(status, code, headers)
            need_full = self.need_full.pop(0) if isinstance(self.need_full, list) and self.need_full else self.need_full
            return ok({"ok": True, "need_full": need_full is True})
        return AiohttpClientMockResponse(method, url, status=404, json={})

    def _write(self, method: str, url: Any, path: str, data: Any) -> AiohttpClientMockResponse:
        if self.write_exc:
            raise self.write_exc
        if self.write_error:
            status, body, err_headers = self.write_error
            return AiohttpClientMockResponse(method, url, status=status, json=body, headers=err_headers)
        parts = path.strip("/").split("/")
        if parts[0] == "lan":
            body = self.lan_answer if parts[-1] == "file" else {"ok": True}
            return AiohttpClientMockResponse(method, url, json=body)
        if parts[0] == "maintenance" and len(parts) == 4:
            task = next((t for t in self.tasks if t["id"] == parts[2]), None)
            if task is None:
                body = {"detail": {"code": "not_found", "message": "Fehler"}}
                return AiohttpClientMockResponse(method, url, status=404, json=body)
            if parts[3] == "complete":
                task.update(status="ok", remaining=task["interval"], used=0)
            else:
                task["snoozed_until"] = "2026-12-31"
        if parts[0] == "spools" and len(parts) == 3:
            spool = next((s for s in [*self.spools, *self.archived] if s["id"] == parts[1]), None)
            if spool is not None:
                self._apply(spool, parts[2], data or {})
        return AiohttpClientMockResponse(method, url, json={"change_id": 1, "summary": "ok", "replayed": False})

    def _apply(self, spool: dict[str, Any], action: str, data: dict[str, Any]) -> None:
        if action == "weight":
            spool["remaining_grams"] = data.get("grams", data.get("gross_grams", 0) - 150)
        elif action == "refill":
            spool["remaining_grams"] += data["grams"]
        elif action == "archive" and spool in self.spools:
            self.spools.remove(spool)
            self.archived.append(spool)
        elif action == "restore" and spool in self.archived:
            self.archived.remove(spool)
            self.spools.append(spool)


async def setup_lan(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, subs: list | None = None, options=None, **fake_attrs
):
    """Ein geladener Eintrag, standardmäßig ohne Drucker. Die Leser-Attrappe gehört in den Test (Fixture `leser`)."""
    fake = FakeSpooly(aioclient_mock)
    for name, value in fake_attrs.items():
        setattr(fake, name, value)
    entry = MockConfigEntry(
        domain="spooly",
        data=entry_data(),
        unique_id=key_id(KEY),
        options={"local_bambu": False} if options is None else options,
        subentries_data=subs or [],
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, fake


def entry_data(api_key: str = KEY) -> dict[str, str]:
    return {CONF_API_KEY: api_key, CONF_URL: DEFAULT_URL}


PRINTER_SERIAL = "01P00A000000001"
PRINTER_HOST = "192.168.1.50"
PRINTER_CODE = "geheim4711"
PRINTER_CERT = "-----BEGIN CERTIFICATE-----\nGEHEIMESZERTIFIKAT\n-----END CERTIFICATE-----\n"


def printer_sub(
    serial: str = PRINTER_SERIAL, title: str = "X1C Keller", **extra: Any
) -> ConfigSubentryData:
    data = {
        CONF_VENDOR: VENDOR_BAMBU,
        CONF_SERIAL: serial,
        CONF_HOST: PRINTER_HOST,
        CONF_ACCESS_CODE: PRINTER_CODE,
        CONF_MODEL: "X1C",
        CONF_CERTS: [PRINTER_CERT],
        CONF_RECORD_PRINTS: 0,
    }
    data.update(extra)
    return ConfigSubentryData(data=data, subentry_type=SUBENTRY_PRINTER, title=title, unique_id=serial)


class FakeLeser:
    """Ersetzt den MQTT-Leser: kein Socket, die Rückrufe ruft der Test."""

    instances: list[FakeLeser] = []
    error: Exception | None = None

    def __init__(self, ip, serial, code, certs, on_print, on_info, on_status) -> None:
        if FakeLeser.error:
            raise FakeLeser.error
        self.ip, self.serial, self.code, self.certs = ip, serial, code, certs
        self.on_print, self.on_info, self.on_status = on_print, on_info, on_status
        self.started = self.stopped = False
        self.pushalls: list[bool] = []
        FakeLeser.instances.append(self)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.stopped = True

    def pushall(self, sofort: bool = False) -> None:
        self.pushalls.append(sofort)


KLIPPER_KEY = "0123456789abcdef0123456789abcdef"
KLIPPER_HOST = "192.168.1.60"
KLIPPER_PORT = 7125
KLIPPER_API_KEY = "geheimer-moonraker-key"


def klipper_sub(key: str = KLIPPER_KEY, title: str = "Snapmaker U1", **extra: Any) -> ConfigSubentryData:
    data = {
        CONF_VENDOR: VENDOR_KLIPPER,
        CONF_PRINTER_KEY: key,
        CONF_HOST: KLIPPER_HOST,
        CONF_PORT: KLIPPER_PORT,
        CONF_API_KEY: KLIPPER_API_KEY,
        CONF_RECORD_PRINTS: 0,
    }
    data.update(extra)
    return ConfigSubentryData(data=data, subentry_type=SUBENTRY_PRINTER, title=title, unique_id=key)


class FakeMoonraker:
    """Beantwortet die Aufrufe an Moonraker aus dem Speicher, am besten mit einem Fall der Vertragsdatei.

    `status` lässt jeden Pfad mit diesem Statuscode antworten, `exc` wirft einen Netzwerkfehler.
    """

    def __init__(self, aioclient_mock: AiohttpClientMocker, fall: dict[str, Any]) -> None:
        m = copy.deepcopy(fall["moonraker"])
        self.antworten: dict[str, Any] = {
            "/printer/info": m["printer_info"],
            "/printer/objects/list": m["objects_list"],
            "/printer/objects/query": m["objects_query"],
            "/server/history/list": m["history_list"],
        }
        self.dateien: dict[str, Any] = m["file_metadata"]
        self.status: int | None = None
        self.exc: Exception | None = None
        # alle Aufrufe als Pfad, bei Dateien mit Namen; dazu die Kopfzeile X-Api-Key je Aufruf
        self.paths: list[str] = []
        self.keys: list[str | None] = []
        self.mock = aioclient_mock
        aioclient_mock.get(re.compile(re.escape(f"http://{KLIPPER_HOST}:{KLIPPER_PORT}") + "/"), side_effect=self._handle)

    @property
    def stats(self) -> dict[str, Any]:
        return self.antworten["/printer/objects/query"]["result"]["status"]["print_stats"]

    @property
    def jobs(self) -> list[dict[str, Any]]:
        return self.antworten["/server/history/list"]["result"]["jobs"]

    async def _handle(self, method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        headers = dict(self.mock.mock_calls[-1][3] or {})
        name = url.query.get("filename")
        self.paths.append(f"{url.path}?{name}" if name else url.path)
        self.keys.append(headers.get("X-Api-Key"))
        if self.exc:
            raise self.exc
        if self.status:
            return AiohttpClientMockResponse(method, url, status=self.status, json={})
        if url.path == "/server/files/metadata":
            antwort = self.dateien.get(name)
        else:
            antwort = self.antworten.get(url.path)
        if antwort is None:
            return AiohttpClientMockResponse(method, url, status=404, json={})
        return AiohttpClientMockResponse(method, url, json=antwort)


CREALITY_KEY = "c0ffee00c0ffee00c0ffee00c0ffee01"
CREALITY_HOST = "192.168.1.70"
CREALITY_PORT = 9999


def creality_sub(key: str = CREALITY_KEY, title: str = "K2 Plus", **extra: Any) -> ConfigSubentryData:
    data = {
        CONF_VENDOR: VENDOR_CREALITY,
        CONF_PRINTER_KEY: key,
        CONF_HOST: CREALITY_HOST,
        CONF_PORT: CREALITY_PORT,
        CONF_RECORD_PRINTS: 0,
    }
    data.update(extra)
    return ConfigSubentryData(data=data, subentry_type=SUBENTRY_PRINTER, title=title, unique_id=key)


class FakeCreality:
    """Ersetzt die Lese-Funktion des WebSockets: gibt die rohen Antworten eines Falls der Vertragsdatei zurück.

    `exc` wirft einen Fehler, `aufrufe` hält fest, wohin im Takt gelesen wurde, `dateien` zählt die Abrufe, die nur
    die Dateiliste holen (für neue Drucke).
    """

    def __init__(self, fall: dict[str, Any]) -> None:
        self.roh: dict[str, Any] = copy.deepcopy(fall["ws"])
        self.exc: Exception | None = None
        self.aufrufe: list[tuple[str, int]] = []
        self.dateien = 0

    @property
    def verlauf(self) -> list[dict[str, Any]]:
        return self.roh["verlauf"]["historyList"]

    def zustand(self, wert: int) -> None:
        """Der Drucker meldet state (1 druckt, 0 frei) in seiner nächsten Statusmeldung."""
        self.roh["kennung"].append({"state": wert})

    async def __call__(
        self, session: Any, host: str, port: int = CREALITY_PORT, was: tuple[str, ...] = ("verlauf", "dateien", "cfs")
    ) -> dict[str, Any]:
        if was == ("dateien",):
            self.dateien += 1
        else:
            self.aufrufe.append((host, port))
        if self.exc:
            raise self.exc
        # wie der echte Leser: die Kennung immer, sonst nur, was gefragt wurde
        return {k: v for k, v in copy.deepcopy(self.roh).items() if k == "kennung" or k in was}


PRUSA_KEY = "c0ffee00c0ffee00c0ffee00c0ffee21"
PRUSA_HOST = "192.168.1.80"
PRUSA_PORT = 80
PRUSA_USER = "maker"
PRUSA_PASSWORT = "geheimes-prusa-passwort"
PRUSA_API_KEY = "geheimer-prusa-key"


def prusa_sub(key: str = PRUSA_KEY, title: str = "XL Werkstatt", **extra: Any) -> ConfigSubentryData:
    data = {
        CONF_VENDOR: VENDOR_PRUSA,
        CONF_PRINTER_KEY: key,
        CONF_HOST: PRUSA_HOST,
        CONF_PORT: PRUSA_PORT,
        CONF_USERNAME: PRUSA_USER,
        CONF_PASSWORD: PRUSA_PASSWORT,
        CONF_MODEL: "Prusa XL",
        CONF_TOOLS: 5,
        CONF_RECORD_PRINTS: 0,
    }
    data.update(extra)
    return ConfigSubentryData(data=data, subentry_type=SUBENTRY_PRINTER, title=title, unique_id=key)


class FakePrusaLink:
    """Beantwortet die Aufrufe an PrusaLink aus einem Fall der Vertragsdatei, eine Beobachtung nach der anderen.

    `zeige(i)` stellt die i-te Beobachtung ein, `frei()` lässt den Drucker im Leerlauf ohne Job antworten.
    `http` lässt jeden Pfad mit diesem Statuscode antworten, `exc` wirft einen Netzwerkfehler.
    """

    def __init__(self, aioclient_mock: AiohttpClientMocker, fall: dict[str, Any]) -> None:
        p = copy.deepcopy(fall["prusalink"])
        self.version, self.info, self.datei = p["version"], p["info"], p["datei"]
        self.beobachtungen: list[dict[str, Any]] = p["beobachtungen"]
        self.status: dict[str, Any] = {}
        self.job: dict[str, Any] | None = None
        self.zeige(0)
        self.http: int | None = None
        self.exc: Exception | None = None
        # alle Aufrufe als Pfad, dazu die Kopfzeile X-Api-Key je Aufruf; Datei-Infos zählt `dateien` extra
        self.paths: list[str] = []
        self.keys: list[str | None] = []
        self.dateien = 0
        self.mock = aioclient_mock
        self.auch_unter(PRUSA_HOST)

    def auch_unter(self, host: str) -> None:
        """Dieselbe Attrappe antwortet auch unter einer anderen Adresse (für Neu verbinden)."""
        self.mock.get(re.compile(re.escape(f"http://{host}") + r"(:\d+)?/"), side_effect=self._handle)

    def zeige(self, i: int) -> None:
        b = copy.deepcopy(self.beobachtungen[i])
        self.status, self.job = b["status"], b["job"]

    def frei(self, zustand: str = "IDLE") -> None:
        self.status, self.job = {"printer": {"state": zustand}}, None

    async def _handle(self, method: str, url: Any, data: Any) -> AiohttpClientMockResponse:
        headers = dict(self.mock.mock_calls[-1][3] or {})
        self.paths.append(url.path)
        self.keys.append(headers.get("X-Api-Key"))
        if self.exc:
            raise self.exc
        if self.http:
            return AiohttpClientMockResponse(method, url, status=self.http, json={})
        if url.path == "/api/version":
            return AiohttpClientMockResponse(method, url, json=self.version)
        if url.path == "/api/v1/info":
            return AiohttpClientMockResponse(method, url, json=self.info)
        if url.path == "/api/v1/status":
            return AiohttpClientMockResponse(method, url, json=self.status)
        if url.path == "/api/v1/job":
            if self.job is None:
                return AiohttpClientMockResponse(method, url, status=204)
            return AiohttpClientMockResponse(method, url, json=self.job)
        if url.path.startswith("/api/v1/files/"):
            self.dateien += 1
            if url.path == f"/api/v1/files/usb/{self.datei['name']}":
                return AiohttpClientMockResponse(method, url, json=self.datei)
        return AiohttpClientMockResponse(method, url, status=404, json={})
