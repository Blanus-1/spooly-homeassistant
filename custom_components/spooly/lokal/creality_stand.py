"""Aus den Antworten eines Creality (K1, K2) macht dieses Modul den Body für Spooly.

Reine Funktionen ohne Netzwerk und ohne Uhr, dieselben Regeln wie beim Lesen in der Spooly-App
(lib/lan/creality/readK2.ts). Die Vertragsdatei ha_creality_vertrag.json prüft beide Seiten gegen dieselben
Antworten. Nichts hier wirft: was fehlt oder unerwartet aussieht, fällt weg.
"""

from __future__ import annotations

import math
import re
from typing import Any

from .klipper_stand import MAX_KOEPFE, MAX_TABELLE, info_felder

# state der Statusmeldung nach den Mitschnitten (K2 Pro druckt mit 1, K2 steht nach dem Druck auf 0).
# Alles andere ist nicht belegt und lässt Zustand und Live-Stand weg.
ZUSTAENDE = {1: "printing", 0: "standby"}
# Felder der Statusmeldungen, die in einen Mitschnitt dürfen
STATUS_FELDER = (
    "ModeCode",
    "deviceName",
    "deviceSn",
    "hostname",
    "model",
    "modelVersion",
    "state",
    "deviceState",
    "printFileName",
    "printProgress",
    "usedMaterialLength",
    "printJobTime",
    "materialStatus",
    "cfsConnect",
)
MODELLTEIL = "Plus|Pro|Max|SE|Combo"


# Hilfen, wie das Lesen in der App sie hat


def finde(obj: Any, key: str) -> Any:
    """Erster Wert zu key irgendwo in verschachtelten Objekten und Listen."""
    if isinstance(obj, dict) and key in obj:
        return obj[key]
    kinder = obj.values() if isinstance(obj, dict) else obj if isinstance(obj, list) else ()
    for kind in kinder:
        treffer = finde(kind, key)
        if treffer is not None:
            return treffer
    return None


def _dicts_mit(obj: Any, key: str, out: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    out = [] if out is None else out
    if isinstance(obj, dict):
        if key in obj:
            out.append(obj)
        for v in obj.values():
            _dicts_mit(v, key, out)
    elif isinstance(obj, list):
        for v in obj:
            _dicts_mit(v, key, out)
    return out


def _dateiname(pfad: str) -> str:
    return pfad[pfad.rfind("/") + 1 :]


def _text(v: Any) -> str | None:
    return v.strip() if isinstance(v, str) and v.strip() else None


def _als_text(v: Any) -> str:
    """String(v ?? '')"""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)


def _zahl(v: Any) -> int | float:
    """Wie Number(v), nur dass Unbrauchbares 0 ist."""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, (int, float)):
        n = v
    elif isinstance(v, str):
        try:
            n = float(v.strip() or 0)
        except ValueError:
            return 0
    else:
        return 0
    if not math.isfinite(n):
        return 0
    return int(n) if isinstance(n, float) and n.is_integer() else n


def _farbe(v: Any) -> str | None:
    """#rrggbb, die CFS-Plätze melden auch eine Null zu viel (#09d432c ist #9d432c). Leeres und Kaputtes ist None."""
    m = re.fullmatch(r"#(0?)([0-9a-fA-F]{6})", v.strip()) if isinstance(v, str) else None
    return f"#{m.group(2).lower()}" if m else None


def _slicer_farbe(v: Any) -> str | None:
    """Die Slicer-Datei schreibt auch #RRGGBBAA, mit dem Alpha hinten."""
    m = re.fullmatch(r"#([0-9a-fA-F]{6})[0-9a-fA-F]{2}", v.strip()) if isinstance(v, str) else None
    return f"#{m.group(1).lower()}" if m else _farbe(v)


# Lesen: aus den rohen Antworten wird das, was die Spooly-App daraus liest


def kennung_von(meldungen: Any) -> dict[str, str | None]:
    def wert(key: str) -> str | None:
        for m in meldungen if isinstance(meldungen, list) else ():
            v = _text(m.get(key)) if isinstance(m, dict) else None
            if v:
                return v
        return None

    # der SPARKX i7 meldet seine Kennung als deviceSn statt deviceName
    return {"deviceName": wert("deviceName") or wert("deviceSn"), "hostname": wert("hostname"), "model": wert("model")}


def lies_verlauf(liste: Any) -> list[dict[str, Any]]:
    out = []
    for h in liste if isinstance(liste, list) else ():
        if not isinstance(h, dict):
            continue
        name = _dateiname(_als_text(h.get("filename")))
        start = _zahl(h.get("starttime"))
        if not name or start <= 0:
            continue
        mehrfarbig = h.get("ismulticolor")
        out.append(
            {
                "id": _als_text(h["id"]) if h.get("id") is not None else f"{start}:{name}",
                "filename": name,
                "starttime": start,
                "usagetime": _zahl(h.get("usagetime")),
                "usagematerial": _zahl(h.get("usagematerial")),
                "printfinish": _zahl(h.get("printfinish")) == 1,
                "ismulticolor": mehrfarbig is True or (not isinstance(mehrfarbig, bool) and mehrfarbig == 1),
            }
        )
    return out


def lies_dateien(wurzel: Any) -> list[dict[str, str]]:
    out = []
    for f in _dicts_mit(wurzel, "filamentWeight"):
        pfad = f.get("path") if f.get("path") is not None else f.get("name")
        name = _dateiname(_als_text(pfad))
        if not name:
            continue
        farben = _als_text(f.get("materialColors")).split(";")
        out.append(
            {
                "name": name,
                "material": _als_text(f.get("material")).strip(),
                "farben": ";".join(_slicer_farbe(c) or "" for c in farben),
                "gramm": _als_text(f.get("filamentWeight")).strip(),
                "match": _als_text(f.get("match")).strip(),
            }
        )
    return out


def lies_boxen(wurzel: Any) -> list[dict[str, Any]]:
    boxen = finde(wurzel, "materialBoxs")
    out = []
    for b in boxen if isinstance(boxen, list) else ():
        if not isinstance(b, dict) or not isinstance(b.get("materials"), list):
            continue
        plaetze = []
        for m in b["materials"]:
            if not isinstance(m, dict):
                continue
            prozent = m.get("percent")
            plaetze.append(
                {
                    "id": _zahl(m.get("id")),
                    "type": _als_text(m.get("type")),
                    "color": _farbe(m.get("color")),
                    "vendor": _als_text(m.get("vendor")),
                    "percent": prozent if isinstance(prozent, (int, float)) and not isinstance(prozent, bool) else None,
                }
            )
        out.append({"box": _zahl(b.get("id")), "plaetze": plaetze})
    return out


def lies(roh: dict[str, Any]) -> dict[str, Any]:
    """Aus den rohen Antworten des Druckers (Kennung, Verlauf, Dateiliste, CFS) das Gelesene."""
    return {
        **kennung_von(roh.get("kennung")),
        "history": lies_verlauf(finde(roh.get("verlauf"), "historyList")),
        "files": lies_dateien(roh.get("dateien")),
        "boxes": lies_boxen(roh.get("cfs")),
    }


def zustand_von(meldungen: Any) -> str | None:
    """Zustand aus der jüngsten Statusmeldung mit state, None bei einem Wert, den wir nicht kennen."""
    for m in reversed(meldungen if isinstance(meldungen, list) else []):
        if isinstance(m, dict) and "state" in m:
            wert = m["state"]
            if isinstance(wert, bool) or not isinstance(wert, (int, float)):
                return None
            return ZUSTAENDE.get(wert)
    return None


def modellname(gelesen: dict[str, Any]) -> str | None:
    """Name wie "K2 Plus" aus dem Hostnamen (K2Plus-Werkstatt), sonst der Modellcode des Druckers (F008)."""
    m = re.match(rf"K[12](?:{MODELLTEIL}|C)*", gelesen.get("hostname") or "")
    if m:
        return re.sub(rf"(?=(?:{MODELLTEIL}))", " ", m.group(0))
    return gelesen.get("model")


# Wandeln: aus dem Gelesenen wird der Body für POST …/state


def offene_drucke(gelesen: dict[str, Any], gemeldet: Any = (), laeuft: bool = False) -> list[dict[str, Any]]:
    """Fertige und abgebrochene Drucke, die Spooly noch nicht bestätigt hat, der älteste zuerst.

    Läuft gerade ein Druck, zählt der neueste Eintrag ohne Ende nicht: er ist der laufende.
    """
    verlauf = gelesen["history"]
    neuester = max(verlauf, key=lambda h: h["starttime"], default=None)
    neu = [
        h
        for h in verlauf
        if (h["printfinish"] or h["usagetime"] > 0 or h["usagematerial"] > 0)
        and h["id"] not in gemeldet
        and not (laeuft and not h["printfinish"] and h is neuester)
    ]
    return sorted(neu, key=lambda h: h["starttime"])


def _platz(token: str) -> int | None:
    """Platz "T<Box><A-D>" als Kopf, 0-basiert. R1A, Leeres und Unlesbares ist None."""
    m = re.fullmatch(r"T(\d{1,2})([A-D])", token)
    return (int(m.group(1)) - 1) * 4 + "ABCD".index(m.group(2)) if m and int(m.group(1)) >= 1 else None


def kopf_tabelle(datei: dict[str, str]) -> list[int | None]:
    """Je Filament der Datei der Kopf, auf den der Slicer es gelegt hat (match: T1A=T1C = Filament 1 auf Platz C)."""
    tabelle: list[int | None] = [None] * min(len(datei["material"].split(";")), MAX_TABELLE)
    for token in datei["match"].split():
        links, _, rechts = token.partition("=")
        filament, kopf = _platz(links), _platz(rechts)
        if filament is not None and kopf is not None and filament < len(tabelle):
            tabelle[filament] = kopf
    return tabelle


def _summe(gramm: list[str]) -> float | None:
    zahlen = []
    for g in gramm:
        try:
            n = float(g)
        except ValueError:
            continue
        if math.isfinite(n):
            zahlen.append(n)
    return round(sum(zahlen), 2) if zahlen else None


def als_job(h: dict[str, Any], datei: dict[str, str] | None, mit_tabelle: bool) -> dict[str, Any]:
    job: dict[str, Any] = {
        "job_id": h["id"],
        "filename": h["filename"],
        "status": "completed" if h["printfinish"] else "cancelled",
        "start_time": h["starttime"],
        "end_time": h["starttime"] + h["usagetime"],
        "print_duration": h["usagetime"],
        "filament_used_mm": h["usagematerial"],
    }
    # shortcut: ohne Datei auf dem Drucker fehlen Gramm und Tabelle, Spooly schickt den Druck dann in die Nachkontrolle
    if datei:
        gramm = [g.strip() for g in datei["gramm"].split(",")]
        summe = _summe(gramm)
        meta: dict[str, Any] = {"filament_type": datei["material"]}
        roh: dict[str, Any] = {
            "filament_type": datei["material"],
            "filament_colour": datei["farben"],
            "filament_weight": ";".join(gramm),
        }
        if summe is not None:
            meta["filament_weight_total_g"] = roh["filament_weight_total"] = summe
        job["metadata"], job["raw_gcode_metadata"] = meta, roh
        if mit_tabelle:
            job["kopf_tabelle"] = kopf_tabelle(datei)
    return job


def _koepfe(cfs: list[dict[str, Any]]) -> list[dict[str, Any] | None]:
    """Vier Köpfe je CFS. Ein leerer Platz ist {"exist": False}, nie None: None hieße nicht gelesen."""
    koepfe: list[dict[str, Any] | None] = [None] * (4 * len(cfs))
    for box in cfs:
        for platz in box["plaetze"]:
            i = (box["box"] - 1) * 4 + platz["id"]
            if 0 <= platz["id"] < 4 and 0 <= i < len(koepfe):
                belegt = platz["type"] or platz["color"]
                koepfe[i] = {k: platz[k] for k in ("type", "color", "vendor")} if belegt else {"exist": False}
    return koepfe


def creality_stand(gelesen: dict[str, Any], zustand: str | None, drucke: list[dict[str, Any]]) -> dict[str, Any]:
    """Der Body für POST …/state. `drucke` sind Einträge aus dem Verlauf (offene_drucke), höchstens MAX_DRUCKE."""
    cfs = [b for b in gelesen["boxes"] if b["box"] >= 1][: MAX_KOEPFE // 4]
    body: dict[str, Any] = {"tool_count": 4 * len(cfs) or 1}
    if zustand:
        body["printer_state"] = zustand
        body["live"] = {"state": zustand}
    if cfs:
        body["heads_state"] = _koepfe(cfs)
    dateien = {d["name"].casefold(): d for d in gelesen["files"]}
    body["jobs"] = [als_job(h, dateien.get(h["filename"].casefold()), bool(cfs)) for h in drucke]
    return body


# Mitschnitt


def mitschnitt(roh: dict[str, Any], drucke: list[dict[str, Any]]) -> dict[str, Any]:
    """Das Rohe für den Mitschnitt: vom Status nur die bekannten Felder, Verlauf und Dateien nur der Drucke."""
    namen = {h["filename"].casefold() for h in drucke}

    def dabei(pfad: Any) -> bool:
        return _dateiname(_als_text(pfad)).casefold() in namen

    verlauf = finde(roh.get("verlauf"), "historyList")
    verlauf = [h for h in verlauf if isinstance(h, dict) and dabei(h.get("filename"))] if isinstance(verlauf, list) else []
    dateien = [
        f
        for f in _dicts_mit(roh.get("dateien"), "filamentWeight")
        if dabei(f.get("path") if f.get("path") is not None else f.get("name"))
    ]
    status = [{k: v for k, v in m.items() if k in STATUS_FELDER} for m in roh.get("kennung") or [] if isinstance(m, dict)]
    for m in status:
        # ein Hostname, der eine IP-Adresse ist, geht nie an Spooly
        if "hostname" in m and not info_felder({"hostname": m["hostname"]})[0]:
            del m["hostname"]
    return {
        "kennung": status,
        "history": [{k: v for k, v in h.items() if k != "thumbnail"} for h in verlauf],
        "files": dateien,
        "cfs": finde(roh.get("cfs"), "materialBoxs"),
    }
