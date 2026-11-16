"""Gramm je Filament bis zu einer Schicht, aus dem G-Code der Platte (Bambu Studio, X1C-Profil)."""

from __future__ import annotations

from collections.abc import Iterable
from math import isfinite
import re

MAX_TOOLS = 32
ENTLADEN = 255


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


def anteil_bis_schicht(zeilen: Iterable[str], schicht: int) -> dict[int, float]:
    """Anteil 0..1 je Filament-id, der bis einschließlich `schicht` gefördert ist (M73 L, ab 1; davor Schicht 0).

    Nur der Anteil, nicht die Menge: mit der geplanten Menge aus slice_info multipliziert ergibt ein fertiger Druck genau
    die Planung. Der Startcode vor Schicht 1 zählt nicht (Kalibrieren und Reinigen, je nach Einstellung ausgelassen, vom
    Slicer nicht eingeplant), das Spülen beim Farbwechsel schon. Echte X1C-Datei 16.11.2026: Startcode 0,66 g, mit ihm
    hätte ein Abbruch in Schicht 28 30 % zu viel Anteil. Liest dafür die ganze Datei. T<n> = Filament-id n + 1.
    """
    bis: dict[int, float] = {}
    ganz: dict[int, float] = {}
    aktuell = 0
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
                for t in befehl[1:]:
                    if t[:1].upper() == "L":
                        aktuell = int(t[1:])
            elif cmd in ("M82", "M83"):
                absolut = cmd == "M82"
            elif cmd[0] == "T" and cmd[1:].isdigit():
                n = int(cmd[1:])
                # T255 entlädt; T1000/T1100 im Startcode schalten nur den Düsen-Bezug um (echte X1C-Datei 16.11.2026)
                if n < MAX_TOOLS:
                    tool = n
                elif n == ENTLADEN:
                    tool = None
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
                    # Startcode (vor Schicht 1) zählt nicht: Kalibrieren und Reinigen plant der Slicer nicht ein
                    if tool is not None and aktuell >= 1:
                        ganz[tool] = ganz.get(tool, 0.0) + delta
                        if aktuell <= schicht:
                            bis[tool] = bis.get(tool, 0.0) + delta
        except ValueError:
            continue  # kaputte Zeile überspringen
    return {n + 1: min(1.0, max(bis.get(n, 0.0), 0.0) / mm) for n, mm in ganz.items() if mm > 0}
