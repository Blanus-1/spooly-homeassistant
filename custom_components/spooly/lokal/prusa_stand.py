"""Aus den Antworten von PrusaLink macht dieses Modul den Stand für Spooly und verfolgt jeden Druck selbst.

Ein Prusa hat keinen Verlauf, er sagt nur, was gerade läuft. Darum merkt sich die Integration den laufenden Druck
(``laufend``) und macht aus ihm beim Ende den fertigen Druck für Spooly. Reine Funktionen ohne Netzwerk und ohne Uhr
(die Zeit kommt als Argument). Die Vertragsdatei ha_prusa_vertrag.json prüft beide Seiten gegen dieselben Antworten.
Nichts hier wirft: was fehlt oder unerwartet aussieht, fällt weg.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from .klipper_stand import MAX_KOEPFE, _text, _zahl, info_felder

# printer.state wie die Vertragsdatei ihn abbildet
ZUSTAENDE = {
    "PRINTING": "printing",
    "PAUSED": "paused",
    "ATTENTION": "paused",
    "IDLE": "standby",
    "BUSY": "standby",
    "READY": "standby",
    "FINISHED": "complete",
    "STOPPED": "cancelled",
    "ERROR": "error",
}
ENDE = {"FINISHED": "completed", "STOPPED": "cancelled", "ERROR": "error"}
BEGINN = ("PRINTING", "PAUSED")
FREI = ("IDLE", "READY")
# kurze Zustände mitten im Druck: sie beenden nichts
ZWISCHEN = ("BUSY", "ATTENTION")
# diese Felder des Druckers gehen nie in einen Mitschnitt (port ist die serielle Schnittstelle des Druckers, kein Netzwerkport)
PRIVAT = ("serial", "hostname", "name", "location", "port")
DATEI_UNBEKANNT = "Unbekannt"


def _obj(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def zustand_von(status: Any) -> str | None:
    """printer.state aus /api/v1/status, nur ein Wert aus der Beschreibung."""
    zustand = _obj(_obj(status).get("printer")).get("state")
    return zustand if isinstance(zustand, str) and zustand in ZUSTAENDE else None


def _feld(status: Any, job: Any, key: str) -> int | float | None:
    """Zahl aus /api/v1/job, sonst aus dem Teil job von /api/v1/status."""
    wert = _zahl(_obj(job).get(key))
    return wert if wert is not None else _zahl(_obj(_obj(status).get("job")).get(key))


def job_nummer(status: Any, job: Any) -> str | None:
    nummer = _feld(status, job, "id")
    return None if nummer is None else str(int(nummer))


def datei_name(job: Any) -> str | None:
    datei = _obj(_obj(job).get("file"))
    return _text(datei.get("display_name")) or _text(datei.get("name"))


def datei_pfad(job: Any) -> str | None:
    """Pfad der Datei-Info zum laufenden Job, wie die Beschreibung ihn aufbaut: /api/v1/files/<Speicher>/<Datei>."""
    datei = _obj(_obj(job).get("file"))
    ordner, name = _text(datei.get("path")), _text(datei.get("name"))
    if not ordner or not name:
        return None
    return quote(f"/api/v1/files/{ordner.strip('/')}/{name}", safe="/")


def kennung(info: Any, version: Any) -> tuple[str | None, str | None]:
    """Hostname und Firmware. Ein Hostname, der eine IP-Adresse ist, geht nie an Spooly."""
    return info_felder({"hostname": _obj(info).get("hostname"), "software_version": _obj(version).get("firmware")})


# Datei-Info


def _gramm(meta: dict[str, Any]) -> list[float] | None:
    liste = meta.get("filament used [g] per tool")
    zahlen = [_zahl(g) for g in liste] if isinstance(liste, list) else []
    if zahlen and len(zahlen) <= MAX_KOEPFE and all(g is not None and g >= 0 for g in zahlen):
        return [float(g) for g in zahlen if g is not None]
    gesamt = _zahl(meta.get("filament used [g]"))
    return [float(gesamt)] if gesamt is not None and gesamt >= 0 else None


def _typen(meta: dict[str, Any]) -> list[str] | None:
    liste = meta.get("filament_type per tool")
    if isinstance(liste, list) and liste and len(liste) <= MAX_KOEPFE and all(_text(t) for t in liste):
        return [t.strip() for t in liste]
    typ = _text(meta.get("filament_type"))
    return [typ] if typ else None


def mit_datei(laufend: dict[str, Any], info: Any) -> dict[str, Any]:
    """Der laufende Druck mit Gramm und Werkstoff aus der Datei-Info. Ab jetzt gilt die Info als geholt, auch ohne Gramm."""
    meta = _obj(_obj(info).get("meta"))
    neu = {**laufend, "geholt": True, "gramm": _gramm(meta), "typen": _typen(meta)}
    if not neu.get("datei"):
        neu["datei"] = _text(_obj(info).get("display_name")) or _text(_obj(info).get("name"))
    return neu


# Druck verfolgen


def _ende(zustand: Any) -> str | None:
    return ENDE.get(zustand) if isinstance(zustand, str) else None


def _gueltig(laufend: Any) -> bool:
    return isinstance(laufend, dict) and isinstance(laufend.get("job_id"), str) and _zahl(laufend.get("start")) is not None


def _beginne(nummer: str, zustand: str, status: Any, job: Any, jetzt: float) -> dict[str, Any]:
    dauer = int(_feld(status, job, "time_printing") or 0)
    return {
        "job_id": nummer,
        # einmal festgelegt, nie neu gerechnet
        "start": int(jetzt) - dauer,
        "datei": datei_name(job),
        "dauer": dauer,
        "zustand": zustand,
        "geholt": False,
        "gramm": None,
        "typen": None,
    }


def _fortschritt(laufend: dict[str, Any], zustand: str, status: Any, job: Any) -> dict[str, Any]:
    dauer = _feld(status, job, "time_printing")
    return {
        **laufend,
        "dauer": int(dauer) if dauer is not None else laufend.get("dauer", 0),
        "zustand": zustand,
        "datei": laufend.get("datei") or datei_name(job),
    }


def schritt(
    laufend: dict[str, Any] | None, status: Any, job: Any, jetzt: float
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Eine Beobachtung des Druckers: der neue laufende Druck und die Drucke, die dabei zu Ende gingen."""
    zustand = zustand_von(status)
    if not _gueltig(laufend):
        laufend = None
    if zustand is None:
        return laufend, []
    nummer = job_nummer(status, job)
    fertig: list[dict[str, Any]] = []
    if laufend is not None:
        # ein Endzustand ohne Nummer gehört zum Druck, den wir laufen sahen
        gleich = nummer == laufend["job_id"] or (nummer is None and zustand in ENDE)
        ende = _ende(_obj(job).get("state")) or ENDE.get(zustand)
        if gleich and ende:
            fertig.append(bau_job(_fortschritt(laufend, zustand, status, job), ende))
            laufend = None
        elif gleich:
            laufend = _fortschritt(laufend, zustand, status, job)
        elif zustand in FREI or (nummer is not None and nummer != laufend["job_id"] and zustand not in ZWISCHEN):
            # verschwunden: ein Ende haben wir nicht gesehen
            fertig.append(bau_job(laufend, "interrupted"))
            laufend = None
    if laufend is None and zustand in BEGINN and nummer is not None:
        laufend = _beginne(nummer, zustand, status, job, jetzt)
    return laufend, fertig


def bau_job(laufend: dict[str, Any], status: str) -> dict[str, Any]:
    """Der fertige Druck für Spooly. Kein filament_used_mm: PrusaLink misst nicht, was verbraucht wurde."""
    start, dauer = int(laufend["start"]), int(laufend.get("dauer") or 0)
    job: dict[str, Any] = {
        "job_id": laufend["job_id"],
        "filename": (laufend.get("datei") or DATEI_UNBEKANNT)[:255],
        "status": status,
        "start_time": start,
        "end_time": start + dauer,
        "print_duration": dauer,
    }
    gramm, typen = laufend.get("gramm"), laufend.get("typen")
    meta: dict[str, Any] = {}
    roh: dict[str, Any] = {}
    if typen:
        meta["filament_type"] = roh["filament_type"] = ";".join(typen)
    if gramm:
        summe = round(sum(gramm), 2)
        meta["filament_weight_total_g"] = summe
        roh["filament_weight"] = ";".join(f"{g:.2f}" for g in gramm)
        roh["filament_weight_total"] = summe
    if meta:
        job["metadata"], job["raw_gcode_metadata"] = meta, roh
    return job


# Body für Spooly


def live_stand(zustand: str, status: Any, job: Any) -> dict[str, Any]:
    live: dict[str, Any] = {"state": ZUSTAENDE[zustand]}
    name = datei_name(job)
    if name:
        live["filename"] = name[:255]
    for ziel, key in (("progress", "progress"), ("print_duration", "time_printing")):
        wert = _feld(status, job, key)
        if wert is not None:
            live[ziel] = wert
    rest = _feld(status, job, "time_remaining")
    if rest is not None:
        live["remain_minutes"] = rest / 60
    return live


def prusa_stand(
    status: Any, job: Any, firmware: str | None, werkzeuge: int, drucke: list[dict[str, Any]]
) -> dict[str, Any]:
    """Der Body für POST /lan/prusa/printers/<key>/state. Keine Köpfe und keine Tabelle: Werkzeug n ist Kopf n."""
    body: dict[str, Any] = {}
    zustand = zustand_von(status)
    if zustand:
        body["live"] = live_stand(zustand, status, job)
        body["printer_state"] = ZUSTAENDE[zustand]
    body["tool_count"] = werkzeuge
    if firmware:
        body["firmware"] = firmware
    if drucke:
        body["jobs"] = drucke
    return body


def mitschnitt(info: Any, version: Any, status: Any, job: Any, datei: Any) -> dict[str, Any]:
    """Die rohen Antworten für den Mitschnitt, ohne Seriennummer, Hostname, Name und Ort des Druckers."""

    def ohne_privates(antwort: Any) -> dict[str, Any] | None:
        return {k: v for k, v in antwort.items() if k not in PRIVAT} if isinstance(antwort, dict) else None

    # auch /api/version nennt bei echten Geräten den Hostnamen
    roh = {"info": ohne_privates(info), "version": ohne_privates(version), "status": status, "job": job, "datei": datei}
    return {k: v for k, v in roh.items() if v is not None}
