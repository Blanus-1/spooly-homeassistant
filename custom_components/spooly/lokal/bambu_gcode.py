"""Gramm je Filament bis zu einer Schicht, aus dem G-Code der Platte (Bambu Studio, X1C-Profil)."""

from __future__ import annotations

from collections.abc import Iterable
from math import isfinite
import re

MAX_TOOLS = 32


def platte_aus(slice_info: str, platte: int | None) -> str | None:
    """Der Abschnitt der Platte. Gibt es nur eine, ist es diese."""
    # an </plate> teilen statt mit .*? suchen: bleibt auch bei einer kaputten Datei ohne Endmarken schnell
    plates = [part[m.start() :] for part in slice_info.split("</plate>")[:-1] if (m := re.search(r"<plate\b", part))]

    def index(p: str) -> int | None:
        m = re.search(r'<metadata\s+key="index"\s+value="(\d+)"', p)
        return int(m.group(1)) if m else None

    return plates[0] if len(plates) == 1 else next((p for p in plates if index(p) == (platte or 1)), None)


def _zahl(text: str | None) -> float:
    try:
        return float(text.replace(",", ".")) if text else 0.0
    except ValueError:
        return 0.0


def filamente(slice_info: str, platte: int | None) -> dict[int, tuple[float, float]]:
    """Filament-id -> (used_g, used_m) der Platte."""
    result: dict[int, tuple[float, float]] = {}
    for tag in re.findall(r"<filament\b[^<>]*>", platte_aus(slice_info, platte) or ""):
        attrs = dict(re.findall(r'\s(id|used_g|used_m)="([^"]*)"', tag))
        fid = attrs.get("id", "").strip()
        if fid.isdigit() and int(fid) not in result:
            result[int(fid)] = (_zahl(attrs.get("used_g")), _zahl(attrs.get("used_m")))
    return result


def gramm_je_mm_aus(slice_info: str, platte: int | None) -> dict[int, float]:
    """Filament-id -> Gramm je Millimeter Filament (used_g / used_m). Ohne Länge fehlt das Filament."""
    return {fid: g / (m * 1000) for fid, (g, m) in filamente(slice_info, platte).items() if m > 0}


def gramm_bis_schicht(zeilen: Iterable[str], schicht: int, gramm_je_mm: dict[int, float]) -> dict[int, float]:
    """Summiert die Förderung je Werkzeug bis einschließlich `schicht` (M73 L, ab 1; davor ist Schicht 0).

    Werkzeug T<n> gehört zum Filament mit der id n + 1. Liest nicht weiter als bis zur Marke der nächsten Schicht.
    """
    summe: dict[int, float] = {}
    tool: int | None = None
    absolut = True
    pos = 0.0  # Stand von E im Drucker, nur für den absoluten Modus nötig
    for zeile in zeilen:
        befehl = zeile.split(";", 1)[0].split()
        if not befehl:
            continue
        cmd = befehl[0].upper()
        try:
            if cmd == "M73":
                if any(t[:1].upper() == "L" and int(t[1:]) > schicht for t in befehl[1:]):
                    break
            elif cmd in ("M82", "M83"):
                absolut = cmd == "M82"
            elif cmd[0] == "T" and cmd[1:].isdigit():
                n = int(cmd[1:])
                tool = n if n < MAX_TOOLS else None
            elif cmd in ("G0", "G1", "G2", "G3", "G92"):
                for tok in befehl[1:]:
                    if tok[:1].upper() != "E":
                        continue
                    e = float(tok[1:])
                    if not isfinite(e):
                        continue
                    if cmd == "G92":
                        pos = e
                        continue
                    delta = e - pos if absolut else e
                    pos = e if absolut else pos + e
                    if tool is not None:
                        summe[tool] = summe.get(tool, 0.0) + delta
        except ValueError:
            continue  # kaputte Zeile überspringen
    return {n + 1: max(mm, 0.0) * gramm_je_mm[n + 1] for n, mm in summe.items() if n + 1 in gramm_je_mm}
