"""Aus den Antworten von Moonraker macht dieses Modul die Teile des Bodys für Spooly.

Reine Funktionen ohne Netzwerk und ohne Uhr, dieselben Regeln wie beim Lesen in der Spooly-App. Die Vertragsdatei
ha_klipper_vertrag.json prüft beide Seiten gegen dieselben Antworten. Nichts hier wirft: was fehlt oder
unerwartet aussieht, fällt weg.
"""

from __future__ import annotations

import ipaddress
import math
import re
from typing import Any

# Objekte für /printer/objects/query, leerer Wert = alle Felder
OBJEKTE = {"print_task_config": "", "print_stats": "", "virtual_sdcard": "", "toolhead": "", "display_status": ""}
AKTIV = ("printing", "paused")
# was im Verlauf als fertiger Druck zählt, ein laufender kommt später
ABGESCHLOSSEN = ("completed", "cancelled", "error", "klippy_shutdown")
MAX_DRUCKE = 10
MAX_KOEPFE = 16
MAX_TABELLE = 32
ROH_LAENGE = 500
LISTE_MAX = 20
NAMEN = {"snapmaker_u1": "Snapmaker U1", "creality": "Creality", "klipper": "Klipper"}


def _zahl(v: Any) -> float | int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return v if math.isfinite(v) else None
    if isinstance(v, str) and v.strip():
        try:
            n = float(v.strip())
        except ValueError:
            return None
        return (int(n) if n.is_integer() else n) if math.isfinite(n) else None
    return None


def _ganz(v: Any) -> bool:
    return not isinstance(v, bool) and (isinstance(v, int) or (isinstance(v, float) and v.is_integer()))


def _runde(n: float) -> int:
    # wie Math.round: .5 geht nach oben
    return math.floor(n + 0.5)


def _runde1(n: float) -> float:
    return _runde(n * 10) / 10


def _text(v: Any) -> str | None:
    return v.strip() if isinstance(v, str) and v.strip() else None


def _bekannt(v: Any) -> str | None:
    """"NONE" und Leeres heißen bei Snapmaker "unbekannt"."""
    s = _text(v)
    return s if s and s.upper() != "NONE" else None


def _bei(liste: Any, i: int) -> Any:
    return liste[i] if isinstance(liste, list) and i < len(liste) else None


def _farbe(v: Any) -> str | None:
    """RRGGBBAA (auch RRGGBB oder #RRGGBB) zu #rrggbb."""
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})(?:[0-9a-fA-F]{2})?", v.strip()) if isinstance(v, str) else None
    return f"#{m.group(1).lower()}" if m else None


def _status(daten: Any) -> dict[str, Any] | None:
    if isinstance(daten, dict):
        return daten["status"] if isinstance(daten.get("status"), dict) else daten
    return None


# Köpfe, Tabelle, Zustand und Live-Stand aus /printer/objects/query


def _kopf(cfg: dict[str, Any], i: int) -> dict[str, Any] | None:
    typ = _bekannt(_bei(cfg.get("filament_type"), i))
    sub_typ = _bekannt(_bei(cfg.get("filament_sub_type"), i))
    hersteller = _bekannt(_bei(cfg.get("filament_vendor"), i))
    farbe = _farbe(_bei(cfg.get("filament_color_rgba"), i))
    sku_roh = _bei(cfg.get("filament_sku"), i)
    sku = sku_roh if not isinstance(sku_roh, bool) and isinstance(sku_roh, (int, float)) and sku_roh > 0 else None
    echt = _bei(cfg.get("filament_official"), i) is True
    da_roh = _bei(cfg.get("filament_exist"), i)
    da = da_roh if isinstance(da_roh, bool) else None
    if not (typ or sub_typ or hersteller or farbe or sku is not None or echt or da is not None):
        return None
    return {"type": typ, "sub_type": sub_typ, "vendor": hersteller, "color": farbe, "official": echt, "sku": sku, "exist": da}


def _kopfzahl(cfg: dict[str, Any]) -> int:
    schluessel = ("filament_type", "filament_vendor", "filament_color_rgba", "filament_exist", "filament_official")
    return min(max([0, *(len(cfg[k]) for k in schluessel if isinstance(cfg.get(k), list))]), MAX_KOEPFE)


def _tabelle(v: Any) -> list[int] | None:
    if not isinstance(v, list) or not v:
        return None
    teil = v[:MAX_TABELLE]
    return teil if all(_ganz(n) and 0 <= n < MAX_KOEPFE for n in teil) else None


def _tabelle_aus(cfg: dict[str, Any]) -> list[int] | None:
    """reprint_info.extruder_map_table (letzter gestarteter Druck) zuerst, sonst extruder_map_table."""
    reprint = cfg.get("reprint_info")
    return (_tabelle(reprint.get("extruder_map_table")) if isinstance(reprint, dict) else None) or _tabelle(
        cfg.get("extruder_map_table")
    )


def _aktiver_kopf(extruder: Any) -> int | None:
    m = re.fullmatch(r"extruder([0-9]*)", extruder) if isinstance(extruder, str) else None
    if not m:
        return None
    kopf = 1 if m.group(1) == "" else int(m.group(1)) + 1
    return kopf if 1 <= kopf <= MAX_KOEPFE else None


def _restzeit(fortschritt: float | None, dauer: float | None, geschaetzt: float | None) -> float | None:
    """Minuten. Moonraker liefert keine: aus der geschätzten Dauer der Datei, sonst aus Fortschritt und Druckdauer."""
    if fortschritt is None:
        return None
    if geschaetzt is not None and geschaetzt > 0:
        return _runde1(max(0, geschaetzt * (1 - fortschritt) / 60))
    if fortschritt > 0.01 and dauer is not None and dauer > 0:
        return _runde1(max(0, (dauer / fortschritt - dauer) / 60))
    return None


def laufende_datei(abfrage: Any) -> str | None:
    """Dateiname des laufenden Drucks, damit sich seine geschätzte Dauer holen lässt."""
    status = _status(abfrage)
    stats = status.get("print_stats") if status else None
    if isinstance(stats, dict) and _text(stats.get("state")) in AKTIV:
        return _text(stats.get("filename"))
    return None


def geschaetzte_dauer(metadaten: Any) -> float | None:
    v = metadaten.get("estimated_time") if isinstance(metadaten, dict) else None
    return v if not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v) and v > 0 else None


def abfrage_stand(abfrage: Any, geschaetzt: float | None = None) -> dict[str, Any]:
    """Köpfe, Tabelle, Zustand und Live-Stand. Die Tabelle gilt beim Server nur mit dem Zustand, darum geht sie nie allein."""
    status = _status(abfrage)
    if status is None:
        return {}
    out: dict[str, Any] = {}
    cfg = status.get("print_task_config")
    tabelle = None
    if isinstance(cfg, dict):
        anzahl = _kopfzahl(cfg)
        if anzahl > 0:
            out["heads_state"] = [_kopf(cfg, i) for i in range(anzahl)]
        tabelle = _tabelle_aus(cfg)

    stats = status.get("print_stats")
    zustand = _text(stats.get("state")) if isinstance(stats, dict) else None
    if zustand:
        out["printer_state"] = zustand
        if tabelle:
            out["map_table"] = tabelle
        live: dict[str, Any] = {"state": zustand}
        datei = _text(stats.get("filename"))
        if datei:
            live["filename"] = datei
        sd = status.get("virtual_sdcard")
        anzeige = status.get("display_status")
        p = _zahl(sd.get("progress") if isinstance(sd, dict) else None)
        if p is None:
            p = _zahl(anzeige.get("progress") if isinstance(anzeige, dict) else None)
        fortschritt = None if p is None else min(1, max(0, p))
        if fortschritt is not None:
            live["progress"] = _runde1(fortschritt * 100)
        dauer = _zahl(stats.get("print_duration"))
        if dauer is not None and dauer >= 0:
            live["print_duration"] = _runde1(dauer)
        aktiv = zustand in AKTIV
        if aktiv:
            rest = _restzeit(fortschritt, dauer, geschaetzt)
            if rest is not None:
                live["remain_minutes"] = rest
            toolhead = status.get("toolhead")
            kopf = _aktiver_kopf(toolhead.get("extruder") if isinstance(toolhead, dict) else None)
            if kopf is not None:
                live["active_head"] = kopf
        info = stats.get("info")
        schicht = _zahl(info.get("current_layer") if isinstance(info, dict) else None)
        gesamt = _zahl(info.get("total_layer") if isinstance(info, dict) else None)
        if aktiv and schicht is not None and schicht >= 0:
            live["layer"] = _runde(schicht)
        if aktiv and gesamt is not None and gesamt > 0:
            live["total_layer"] = _runde(gesamt)
        out["live"] = live
    return out


def zaehle_extruder(liste: Any) -> int | None:
    """Zahl der Köpfe aus /printer/objects/list (extruder, extruder1, ...); ohne Extruder gibt es keine Zahl."""
    objekte = liste.get("objects") if isinstance(liste, dict) else None
    if not isinstance(objekte, list):
        return None
    n = sum(1 for o in objekte if isinstance(o, str) and re.fullmatch(r"extruder[0-9]*", o))
    return min(n, MAX_KOEPFE) if n >= 1 else None


# Drucke aus /server/history/list


def _als_text(v: Any) -> str:
    return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)


def drucke_id(job: dict[str, Any]) -> str:
    wert = job.get("job_id")
    if wert is None:
        wert = job.get("uid")
    return "" if wert is None else _als_text(wert)


def dateiname(job: dict[str, Any]) -> str:
    return job["filename"] if isinstance(job.get("filename"), str) else ""


def inline_metadaten(job: dict[str, Any]) -> dict[str, Any] | None:
    """Beim U1 stehen die Metadaten schon im Verlaufseintrag, sonst muss die Datei gefragt werden."""
    meta = job.get("metadata")
    return meta if isinstance(meta, dict) and meta else None


def offene_drucke(verlauf: Any, gemeldet: Any = ()) -> list[dict[str, Any]]:
    """Fertige Drucke, die Spooly noch nicht bestätigt hat, der älteste zuerst."""
    jobs = verlauf.get("jobs") if isinstance(verlauf, dict) else None
    jobs = [j for j in jobs if isinstance(j, dict)] if isinstance(jobs, list) else []
    neu = [j for j in jobs if drucke_id(j) and j.get("status") in ABGESCHLOSSEN and drucke_id(j) not in gemeldet]
    return sorted(neu, key=lambda j: _zahl(j.get("start_time")) or 0)


def _liste(v: Any) -> list[Any]:
    """Liste oder Kette mit Semikolon ("220;0;215"), ein Einzelwert wird zur Liste."""
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        return [s.strip() for s in v.split(";") if s.strip()]
    return [] if v is None else [v]


def _ganzzahlen(v: Any) -> list[int] | None:
    zahlen = [_runde(n) for n in map(_zahl, _liste(v)) if n is not None][:LISTE_MAX]
    return zahlen or None


def _texte(v: Any) -> list[str] | None:
    texte = [s for s in _liste(v) if isinstance(s, str) and s != ""][:LISTE_MAX]
    return texte or None


def _erste_ganz(v: Any) -> int | None:
    liste = _liste(v)
    n = _zahl(liste[0]) if liste else None
    return None if n is None else _runde(n)


def _name(v: Any) -> str | None:
    return v if isinstance(v, str) and v != "" else None


def _metadaten(meta: dict[str, Any]) -> dict[str, Any]:
    duese = meta["nozzle_temps"] if meta.get("nozzle_temps") is not None else meta.get("nozzle_temperature")
    bett = meta["bed_temp"] if meta.get("bed_temp") is not None else meta.get("bed_temperature")
    return {
        "filament_name": _name(meta.get("filament_name")),
        "filament_type": _name(meta.get("filament_type")),
        "filament_total_mm": _zahl(meta.get("filament_total")),
        "filament_weight_total_g": _zahl(meta.get("filament_weight_total")),
        "filament_colors": _texte(meta.get("filament_colors")),
        "nozzle_temps": _ganzzahlen(duese),
        "bed_temp": _erste_ganz(bett),
        "layer_height": _zahl(meta.get("layer_height")),
        "object_height": _zahl(meta.get("object_height")),
    }


def _roh(meta: dict[str, Any]) -> dict[str, Any] | None:
    """Rohe Metadaten, lange Texte gekürzt, die Vorschaubilder weg."""
    roh = {
        k: f"{v[:ROH_LAENGE]}...[truncated]" if isinstance(v, str) and len(v) > ROH_LAENGE else v
        for k, v in meta.items()
        if k != "thumbnails"
    }
    return roh or None


def als_job(job: dict[str, Any], datei_meta: dict[str, Any] | None) -> dict[str, Any]:
    """Ein Verlaufseintrag mit den Metadaten der Datei. Die Metadaten aus dem Verlauf gehen vor."""
    meta = inline_metadaten(job) or (datei_meta if isinstance(datei_meta, dict) else None)
    # shortcut: keine Vorschaubilder, der Stand soll klein bleiben; nachziehen, wenn Nutzer sie vermissen
    return {
        "job_id": drucke_id(job),
        "filename": dateiname(job),
        "status": _als_text(job["status"]) if job.get("status") is not None else "unknown",
        "start_time": _zahl(job.get("start_time")),
        "end_time": _zahl(job.get("end_time")),
        "print_duration": _zahl(job.get("print_duration")),
        "filament_used_mm": _zahl(job.get("filament_used")),
        "metadata": _metadaten(meta) if meta else None,
        "raw_gcode_metadata": _roh(meta) if meta else None,
    }


# Anmeldung und Anzeige


def _ist_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text.strip("[]"))
    except ValueError:
        return False
    return True


def info_felder(info: Any) -> tuple[str | None, str | None]:
    """Hostname und Firmware aus /printer/info. Ein Hostname, der eine IP-Adresse ist, geht nie an Spooly."""
    if not isinstance(info, dict):
        return None, None
    hostname = _text(info.get("hostname"))
    firmware = info.get("software_version")
    return (
        hostname[:255] if hostname and not _ist_ip(hostname) else None,
        firmware[:100] if isinstance(firmware, str) and firmware else None,
    )


def art(*teile: str | None) -> str:
    """Art des Druckers, nur aus Hostname und Firmware geraten (wie der Server)."""
    text = " ".join(t for t in teile if t).lower()
    woerter = [w for w in re.split(r"[^a-z0-9]+", text) if w]
    if "snapmaker" in text or "u1" in woerter:
        return "snapmaker_u1"
    if "creality" in text or any(re.match(r"k[12]", w) for w in woerter):
        return "creality"
    return "klipper"


def modell(hostname: str | None, firmware: str | None) -> str:
    return NAMEN[art(hostname, firmware)]


def klipper_stand(
    info: Any, liste: Any, abfrage: Any, drucke: list[dict[str, Any]], metadaten: dict[str, Any]
) -> dict[str, Any]:
    """Der Body für POST …/state. `metadaten` sind die Datei-Metadaten je Dateiname (Drucke und laufende Datei)."""
    body: dict[str, Any] = {}
    if tools := zaehle_extruder(liste):
        body["tool_count"] = tools
    if firmware := info_felder(info)[1]:
        body["firmware"] = firmware
    body.update(abfrage_stand(abfrage, geschaetzte_dauer(metadaten.get(laufende_datei(abfrage) or ""))))
    body["jobs"] = [als_job(j, metadaten.get(dateiname(j))) for j in drucke]
    return body
