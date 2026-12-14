"""Kleiner Client für die REST-Schnittstelle von Spooly (/api/v1)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import re
from typing import Any
from urllib.parse import quote
import uuid

import aiohttp

from homeassistant.const import __version__ as HA_VERSION

from .const import ORDER_PAGE_SIZE, PAGE_SIZE, VERSION

TIMEOUT = aiohttp.ClientTimeout(total=30)

# Spooly sagt nicht immer, wie lange man warten soll
DEFAULT_RETRY_AFTER = 60
MAX_RETRY_AFTER = 3600

# nur diese Pfadsegmente kommen in die Fehlerzähler, alles andere (IDs, Seriennummern, Namen) wird {id}
BEKANNTE_SEGMENTE = frozenset(
    "me spools printers orders projects prints slots maintenance statistics locations weight refill move archive "
    "restore tasks complete snooze lan bambu klipper creality prusa jobs file not-found capabilities access-code "
    "state diagnostics events".split()
)
# mehr verschiedene Schlüssel merkt sich der Zähler nicht, so bleibt er klein
MAX_FEHLER = 20

# liefert den Zugangstoken für den nächsten Aufruf (bei OAuth frisch, beim Schlüssel fest)
TokenGetter = Callable[[], Awaitable[str]]


class SpoolyError(Exception):
    """Sammelklasse für alles, was beim Abruf schiefgehen kann."""


class SpoolyConnectionError(SpoolyError):
    """Spooly ist nicht erreichbar."""


class SpoolyAuthError(SpoolyError):
    """Der Schlüssel oder die Anmeldung ist unbekannt oder widerrufen (401)."""


class SpoolyProExpiredError(SpoolyError):
    """Das Konto hat kein Pro mehr (403)."""


class SpoolyApiDisabledError(SpoolyError):
    """Die API ist für das Konto nicht freigeschaltet (403)."""


class SpoolyProRequiredError(SpoolyError):
    """Aufträge und Projekte gibt es nur mit Pro, nicht in der Testphase (403 pro_required)."""


class SpoolyScopeError(SpoolyError):
    """Die Verbindung darf nur lesen (403 insufficient_scope)."""


class SpoolyRateLimitError(SpoolyError):
    """Fair-Use-Grenze erreicht (429)."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"rate limited, retry after {retry_after}s")
        self.retry_after = retry_after


class SpoolyBusyError(SpoolyError):
    """Spooly ist gerade nicht bereit (503), später noch einmal."""

    def __init__(self, retry_after: int) -> None:
        super().__init__(f"busy, retry after {retry_after}s")
        self.retry_after = retry_after


class SpoolyHttpError(SpoolyError):
    """Alle anderen Antworten ab 400, mit Status und Fehlercode von Spooly."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(f"HTTP {status} ({code})")
        self.status = status
        self.code = code


def _retry_after(header: str | None) -> int:
    try:
        seconds = int(header or "")
    except ValueError:
        return DEFAULT_RETRY_AFTER
    return min(max(seconds, 1), MAX_RETRY_AFTER)


def _vorlage(path: str) -> str:
    return "/" + "/".join(seg if seg in BEKANNTE_SEGMENTE else "{id}" for seg in path.split("/") if seg)


async def _error_code(resp: aiohttp.ClientResponse) -> str:
    """Der Fehlercode aus {"detail": {"code": ...}}, sonst leer. Nur einfache Kennungen kommen durch."""
    try:
        body = await resp.json()
        code = str(body["detail"]["code"])
    except (aiohttp.ContentTypeError, ValueError, KeyError, TypeError):
        return ""
    return code if re.fullmatch(r"[A-Za-z0-9_]{1,40}", code) else ""


class SpoolyClient:
    """Liest Konto, Spulen, Slots, Drucker, Aufträge, Wartung und Statistik und ändert sie über die wenigen erlaubten Pfade."""

    def __init__(self, session: aiohttp.ClientSession, token: str | TokenGetter, base_url: str) -> None:
        self._session = session
        if isinstance(token, str):
            fixed = token

            async def token() -> str:
                return fixed

        self._token = token
        self._base_url = base_url.rstrip("/")
        # (Abruf, Status, Code) -> Anzahl, ohne IDs und Namen
        self._fehler: dict[tuple[str, int, str | None], int] = {}

    def _zaehle(self, method: str, path: str, status: int, code: str | None) -> None:
        key = (f"{method} {_vorlage(path)}"[:80], status, (code or "")[:40] or None)
        if key in self._fehler or len(self._fehler) < MAX_FEHLER:
            self._fehler[key] = self._fehler.get(key, 0) + 1

    def fehler_liste(self) -> list[dict[str, Any]]:
        eintraege = [{"abruf": a, "status": s, "code": c, "anzahl": n} for (a, s, c), n in self._fehler.items()]
        return sorted(eintraege, key=lambda e: e["anzahl"], reverse=True)

    def fehler_zuruecksetzen(self, gesendet: list[dict[str, Any]]) -> None:
        """Zieht nur das Gesendete ab, was inzwischen dazukam, bleibt."""
        for e in gesendet:
            key = (e["abruf"], e["status"], e["code"])
            rest = self._fehler.get(key, 0) - e["anzahl"]
            if rest > 0:
                self._fehler[key] = rest
            else:
                self._fehler.pop(key, None)

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # der Kopf entsteht bei jedem Aufruf neu, ein Zugangstoken läuft nach einer Stunde ab
        headers = {
            "Authorization": f"Bearer {await self._token()}",
            "User-Agent": f"Spooly-HA/{VERSION} HomeAssistant/{HA_VERSION}",
        }
        if method != "GET":
            headers["Idempotency-Key"] = str(uuid.uuid4())
        try:
            async with self._session.request(
                method,
                f"{self._base_url}{path}",
                headers=headers,
                params=params,
                json=body,
                timeout=TIMEOUT,
            ) as resp:
                if resp.status == 200:
                    return await resp.json()
                code = await _error_code(resp)
                self._zaehle(method, path, resp.status, code)
                if resp.status == 401:
                    raise SpoolyAuthError(code)
                if resp.status == 403 and code == "pro_expired":
                    raise SpoolyProExpiredError(code)
                if resp.status == 403 and code == "pro_required":
                    raise SpoolyProRequiredError(code)
                if resp.status == 403 and code == "api_disabled":
                    raise SpoolyApiDisabledError(code)
                if resp.status == 403 and code == "insufficient_scope":
                    raise SpoolyScopeError(code)
                if resp.status == 429:
                    raise SpoolyRateLimitError(_retry_after(resp.headers.get("Retry-After")))
                if resp.status == 503:
                    raise SpoolyBusyError(_retry_after(resp.headers.get("Retry-After")))
                raise SpoolyHttpError(resp.status, code)
        except (aiohttp.ClientError, asyncio.TimeoutError) as err:
            self._zaehle(method, path, 0, type(err).__name__)
            raise SpoolyConnectionError(type(err).__name__) from err

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self._request("GET", path, params)

    async def get_me(self) -> dict[str, Any]:
        return await self._get("/me")

    async def _get_all(
        self, path: str, params: dict[str, Any] | None = None, page_size: int = PAGE_SIZE
    ) -> list[dict[str, Any]]:
        """Holt alle Einträge einer Liste, Seite für Seite, bis `total` erreicht ist."""
        found: dict[str, dict[str, Any]] = {}
        offset = 0
        while True:
            page = await self._get(path, {**(params or {}), "limit": page_size, "offset": offset})
            items = page["items"]
            for item in items:
                found[item["id"]] = item
            offset += len(items)
            # leere Seite beendet die Schleife auch dann, wenn total nicht stimmt
            if not items or offset >= page["total"]:
                return list(found.values())

    async def get_spools(self) -> list[dict[str, Any]]:
        """Holt alle aktiven Spulen."""
        return await self._get_all("/spools")

    async def get_printers(self) -> list[dict[str, Any]]:
        return (await self._get("/printers"))["items"]

    async def get_orders(self, status: str = "active") -> list[dict[str, Any]]:
        return await self._get_all("/orders", {"status": status}, ORDER_PAGE_SIZE)

    async def get_projects(self, status: str = "active") -> list[dict[str, Any]]:
        return await self._get_all("/projects", {"status": status}, ORDER_PAGE_SIZE)

    async def get_last_print(self) -> dict[str, Any] | None:
        items = (await self._get("/prints", {"limit": 1}))["items"]
        return items[0] if items else None

    async def get_events(self, after: int | None, limit: int = 100) -> dict[str, Any]:
        """Ereignisse nach der Id `after`; ohne `after` kommt nur der aktuelle Cursor."""
        params: dict[str, Any] = {"limit": limit}
        if after is not None:
            params["after"] = after
        return await self._get("/events", params)

    async def get_slots(self) -> list[dict[str, Any]]:
        return (await self._get("/slots"))["items"]

    async def get_maintenance(self) -> dict[str, Any]:
        return await self._get("/maintenance")

    async def get_statistics(self, year: int, month: int) -> dict[str, Any]:
        return await self._get("/statistics", {"year": year, "month": month})

    async def get_locations(self) -> list[dict[str, Any]]:
        return (await self._get("/locations"))["items"]

    # Ändern: nur diese Pfade, nichts zum endgültigen Löschen
    async def set_weight(self, spool_id: str, grams: float | None, gross_grams: float | None) -> None:
        body = {k: v for k, v in (("grams", grams), ("gross_grams", gross_grams)) if v is not None}
        await self._request("POST", f"/spools/{quote(spool_id, safe='')}/weight", body=body)

    async def refill(self, spool_id: str, grams: float) -> None:
        await self._request("POST", f"/spools/{quote(spool_id, safe='')}/refill", body={"grams": grams})

    async def move(self, spool_id: str, location_id: str, place: int | None = None) -> None:
        body: dict[str, Any] = {"location_id": location_id}
        if place:
            body["place"] = place
        await self._request("POST", f"/spools/{quote(spool_id, safe='')}/move", body=body)

    async def archive(self, spool_id: str) -> None:
        await self._request("POST", f"/spools/{quote(spool_id, safe='')}/archive")

    async def restore(self, spool_id: str) -> None:
        await self._request("POST", f"/spools/{quote(spool_id, safe='')}/restore")

    async def assign_slot(self, slot_id: str, spool_id: str, confirm_color: bool) -> None:
        body = {"spool_id": spool_id, "confirm_color": confirm_color}
        await self._request("PUT", f"/slots/{quote(slot_id, safe='')}", body=body)

    async def clear_slot(self, slot_id: str) -> None:
        await self._request("DELETE", f"/slots/{quote(slot_id, safe='')}")

    async def complete_maintenance(self, task_id: str, action: str | None, notes: str | None) -> None:
        body = {k: v for k, v in (("action", action), ("notes", notes)) if v}
        await self._request("POST", f"/maintenance/tasks/{quote(task_id, safe='')}/complete", body=body)

    async def snooze_maintenance(self, task_id: str, days: int, reason: str | None) -> None:
        body = {"days": days, **({"reason": reason} if reason else {})}
        await self._request("POST", f"/maintenance/tasks/{quote(task_id, safe='')}/snooze", body=body)

    # Lokale Bambu-Drucke: Spooly nennt offene Aufträge, die Integration reicht die gelesene Datei nach
    async def get_lan_bambu_jobs(self, codes: bool = False) -> dict[str, Any]:
        # der Zugangscode kommt nur mit codes=true, das kostet Spooly eine Anfrage bei Bambu
        return await self._get("/lan/bambu/jobs", {"codes": "true"} if codes else None)

    async def send_lan_bambu_file(self, job_id: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", f"/lan/bambu/jobs/{quote(job_id, safe='')}/file", body=body)

    async def lan_bambu_not_found(self, job_id: str) -> None:
        await self._request("POST", f"/lan/bambu/jobs/{quote(job_id, safe='')}/not-found")

    # Bambu-Drucker, die Home Assistant selbst im Heimnetz liest
    async def get_lan_capabilities(self) -> dict[str, Any]:
        return await self._get("/lan/capabilities")

    async def register_bambu_printer(
        self, serial: str, name: str, model: str | None, firmware: str | None
    ) -> dict[str, Any]:
        body = {"serial": serial, "name": name, "model": model, "firmware": firmware}
        return await self._request("POST", "/lan/bambu/printers", body=body)

    async def get_bambu_access_code(self, serial: str) -> tuple[str, str | None]:
        """Der Zugangscode eines Druckers am Bambu-Konto, nur bei Spooly bekannt, wenn es das Konto kennt.

        Das zweite ist die Heimnetz-Adresse, die der Drucker selbst über die Bambu-Cloud meldet (None, wenn unbekannt
        oder bei einem älteren Server). Verglichen wird in Home Assistant, die gefundene Adresse geht nie zu Spooly.
        """
        antwort = await self._get(f"/lan/bambu/printers/{quote(serial, safe='')}/access-code")
        code = antwort.get("access_code")
        if not isinstance(code, str) or not code:
            raise SpoolyError("no access code")
        lan_ip = antwort.get("lan_ip")
        return code, lan_ip if isinstance(lan_ip, str) and lan_ip else None

    async def remove_bambu_printer(self, serial: str) -> None:
        await self._request("DELETE", f"/lan/bambu/printers/{quote(serial, safe='')}")

    async def send_bambu_state(self, serial: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", f"/lan/bambu/printers/{quote(serial, safe='')}/state", body=body)

    # Klipper-Drucker (Moonraker), die Home Assistant selbst im Heimnetz liest
    async def register_klipper_printer(
        self, key: str, name: str, hostname: str | None, firmware: str | None
    ) -> dict[str, Any]:
        body = {"key": key, "name": name, "hostname": hostname, "firmware": firmware}
        return await self._request("POST", "/lan/klipper/printers", body={k: v for k, v in body.items() if v})

    async def remove_klipper_printer(self, key: str) -> None:
        await self._request("DELETE", f"/lan/klipper/printers/{quote(key, safe='')}")

    async def send_klipper_state(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", f"/lan/klipper/printers/{quote(key, safe='')}/state", body=body)

    # Creality-Drucker (WebSocket), die Home Assistant selbst im Heimnetz liest
    async def register_creality_printer(
        self, key: str, name: str, hostname: str | None, firmware: str | None, model: str | None
    ) -> dict[str, Any]:
        body = {"key": key, "name": name, "hostname": hostname, "firmware": firmware, "model": model}
        return await self._request("POST", "/lan/creality/printers", body={k: v for k, v in body.items() if v})

    async def remove_creality_printer(self, key: str) -> None:
        await self._request("DELETE", f"/lan/creality/printers/{quote(key, safe='')}")

    async def send_creality_state(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", f"/lan/creality/printers/{quote(key, safe='')}/state", body=body)

    # Prusa-Drucker (PrusaLink), die Home Assistant selbst im Heimnetz liest
    async def register_prusa_printer(
        self, key: str, name: str, hostname: str | None, firmware: str | None, model: str | None
    ) -> dict[str, Any]:
        body = {"key": key, "name": name, "hostname": hostname, "firmware": firmware, "model": model}
        return await self._request("POST", "/lan/prusa/printers", body={k: v for k, v in body.items() if v})

    async def remove_prusa_printer(self, key: str) -> None:
        await self._request("DELETE", f"/lan/prusa/printers/{quote(key, safe='')}")

    async def send_prusa_state(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self._request("POST", f"/lan/prusa/printers/{quote(key, safe='')}/state", body=body)

    async def send_lan_diagnostics(self, body: dict[str, Any]) -> None:
        await self._request("POST", "/lan/diagnostics", body=body)
