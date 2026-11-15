"""Stand eines Bambu-Druckers aus den Meldungen mischen und ausdünnen, was an Spooly geht.

Keine Uhr und kein Netzwerk: die Zeit kommt als Parameter. Die Felder des Fingerabdrucks stehen in
bambu_fingerabdruck.json (liegt byte-gleich im Spooly-Backend, der Server testet gegen dieselbe Datei).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

IM_DRUCK = ("PREPARE", "SLICING", "RUNNING", "PAUSE")
ENDE = ("FINISH", "FAILED")
# Sekunden: ganzer Stand beim Drucken, Herzschlag ohne Block im Leerlauf
TAKT_DRUCK = 60
TAKT_RUHE = 120
MAX_WARTESCHLANGE = 50
# so weit darf gcode_start_time zurückliegen oder in der Zukunft liegen, und so viel später als der
# gesicherte Start muss es liegen, damit es ein anderer Druck ist
START_ALT = 7 * 24 * 3600
START_ZUKUNFT = 300
START_NEU = 600

FELDER = json.loads((Path(__file__).parent / "bambu_fingerabdruck.json").read_text(encoding="utf-8"))["felder"]
FEHLT = "__fehlt__"


def _werte(knoten: Any, teile: list[str], spur: str, aus: dict[str, Any]) -> None:
    if not teile:
        aus[spur] = knoten
    elif teile[0] == "*":
        for i, k in enumerate(knoten if isinstance(knoten, list) else []):
            _werte(k, teile[1:], f"{spur}[{i}]", aus)
    elif isinstance(knoten, dict) and teile[0] in knoten:
        _werte(knoten[teile[0]], teile[1:], f"{spur}.{teile[0]}", aus)
    else:
        aus[f"{spur}.{teile[0]}"] = FEHLT


def fingerabdruck(print_block: dict) -> str:
    werte: dict[str, Any] = {}
    for pfad in FELDER:
        _werte(print_block, pfad.split("."), "", werte)
    return json.dumps(werte, sort_keys=True, separators=(",", ":"))


def ohne_adresse(print_block: dict) -> dict:
    """Kopie ohne net und ipcam.rtsp_url, beides trägt die Adresse des Druckers."""
    kopie = copy.deepcopy(print_block)
    kopie.pop("net", None)
    if isinstance(kopie.get("ipcam"), dict):
        kopie["ipcam"].pop("rtsp_url", None)
    return kopie


def _text(wert: Any) -> str | None:
    # der Server nimmt Modell und Firmware nur bis 40 Zeichen
    return wert.strip()[:40] or None if isinstance(wert, str) else None


def zusammenfassung(print_block: dict, info: dict | None) -> dict:
    if not isinstance(print_block, dict):
        print_block = {}
    module = info.get("module") if isinstance(info, dict) else None
    module = [m for m in module if isinstance(m, dict)] if isinstance(module, list) else []
    firmware = next((_text(m.get("sw_ver")) for m in module if m.get("name") == "ota"), None)
    modell = next((t for m in module if (t := _text(m.get("product_name")))), None)
    ams = print_block.get("ams")
    einheiten = ams.get("ams") if isinstance(ams, dict) else None
    einheiten = [e for e in einheiten if isinstance(e, dict)] if isinstance(einheiten, list) else []
    plaetze = sum(len(e["tray"]) for e in einheiten if isinstance(e.get("tray"), list))
    zustand = print_block.get("gcode_state")
    return {
        "modell": modell,
        "firmware": firmware,
        "zustand": zustand if isinstance(zustand, str) else None,
        "ams": len(einheiten),
        "plaetze": plaetze,
    }


def _start_zeit(wert: Any, jetzt: float) -> float | None:
    """gcode_start_time des Druckers (Zahl oder Ziffern-Text, Unix-Sekunden), nur wenn plausibel."""
    if isinstance(wert, bool):
        return None
    # Unix-Sekunden haben 10 Ziffern, alles Längere ist Müll vom Drucker
    if isinstance(wert, str) and wert.isascii() and wert.isdigit() and len(wert) <= 15:
        wert = int(wert)
    if not isinstance(wert, (int, float)):
        return None
    try:
        wert = float(wert)
    except OverflowError:
        return None
    if 0 < wert <= jetzt + START_ZUKUNFT and wert >= jetzt - START_ALT:
        return wert
    return None


class Stand:
    def __init__(self, gesichert: dict | None = None) -> None:
        gesichert = gesichert if isinstance(gesichert, dict) else {}
        prev, start = gesichert.get("prev"), gesichert.get("started_at")
        self._prev: str | None = prev if isinstance(prev, str) else None
        self._gesichert_start: float | None = (
            float(start) if isinstance(start, (int, float)) and not isinstance(start, bool) else None
        )
        self._start = self._gesichert_start
        self._stand: dict[str, Any] = {}
        self.zustand: str | None = None
        self._abdruck = ""
        # Stand und Start je Zustandswechsel, in der Reihenfolge des Auftretens
        self._schlange: list[dict] = []
        self._letzter_abdruck: str | None = None
        self._letzte_zeit: float | None = None
        self._alles = False

    def nimm(self, block: dict, jetzt: float) -> None:
        if not isinstance(block, dict):
            return
        alt = self.zustand
        self._stand.update(block)
        neu = self._stand.get("gcode_state")
        if (
            alt in (None, "FINISH", "IDLE", "FAILED")
            and neu not in ("FINISH", "IDLE", "FAILED")
            and "hms" not in block
        ):
            self._stand.pop("hms", None)  # alte Warnungen verwerfen wie der Server (should_reset_stale_hms)
        self._abdruck = fingerabdruck(self._stand)
        if not isinstance(neu, str) or neu == alt:
            return
        self.zustand = neu
        if alt is None:
            self._erster_stand(neu, jetzt)
        elif alt not in IM_DRUCK and neu in IM_DRUCK:
            self._start = jetzt
        if len(self._schlange) >= MAX_WARTESCHLANGE:
            # shortcut: höchstens 50 unbestätigte Wechsel, der älteste fliegt raus (ein Druckende kann dabei verloren gehen), bei Bedarf die Warteschlange mit sichern()
            del self._schlange[0]
        self._schlange.append(
            {"print": ohne_adresse(self._stand), "started_at": self._start if neu in IM_DRUCK + ENDE else None}
        )

    def _erster_stand(self, neu: str, jetzt: float) -> None:
        # Neustart: lief ein Druck oder endete er, während wir weg waren, gilt der gesicherte Start weiter
        if neu not in IM_DRUCK and self._prev not in IM_DRUCK:
            self._start = None
            return
        vom_drucker = _start_zeit(self._stand.get("gcode_start_time"), jetzt)
        if self._gesichert_start is None:
            self._start = vom_drucker or jetzt
        elif vom_drucker is not None and vom_drucker > self._gesichert_start + START_NEU:
            self._start = vom_drucker  # ein anderer Druck als der gesicherte

    def faellig(self, jetzt: float) -> dict | None:
        if self.zustand is None:
            return None
        if self._schlange:
            kopf = self._schlange[0]
            return self._meldung(copy.deepcopy(kopf["print"]), kopf["started_at"])
        # noch nie bestätigt zählt als längst fällig
        seit = jetzt - self._letzte_zeit if self._letzte_zeit is not None else float("inf")
        beim_drucken = self.zustand in IM_DRUCK
        if self._alles or self._abdruck != self._letzter_abdruck or (beim_drucken and seit >= TAKT_DRUCK):
            return self._meldung(ohne_adresse(self._stand), self._start if self.zustand in IM_DRUCK + ENDE else None)
        if not beim_drucken and seit >= TAKT_RUHE:
            return self._meldung(None, None)
        return None

    def _meldung(self, block: dict | None, start: float | None) -> dict:
        return {"print": block, "info": None, "prev_gcode_state": self._prev, "started_at": start, "connection": "ok"}

    def bestaetigt(self, meldung: dict, jetzt: float) -> None:
        self._letzte_zeit = jetzt
        block = meldung.get("print")
        if not isinstance(block, dict):
            return  # ein Herzschlag ändert weder prev noch den Fingerabdruck
        if self._schlange and self._schlange[0]["print"] == block:
            del self._schlange[0]
        zustand = block.get("gcode_state")
        self._prev = zustand if isinstance(zustand, str) else self._prev
        self._letzter_abdruck = fingerabdruck(block)
        self._alles = False
        if zustand in ENDE and self.zustand not in IM_DRUCK:
            self._start = None  # das Ende ist bei Spooly, der nächste Druck bekommt einen eigenen Start

    def alles_neu(self) -> None:
        self._alles = True

    def sichern(self) -> dict:
        return {"prev": self._prev, "started_at": self._start}
