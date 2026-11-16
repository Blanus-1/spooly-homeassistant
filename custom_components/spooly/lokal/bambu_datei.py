"""Zu einem lokalen Bambu-Druck die 3MF auf dem Drucker finden und den Body für Spooly bauen.

Gleiche Regeln wie die App (syncBambuFiles.ts, titelSuche.ts). Nur lesen, nie die ganze Datei.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator
from dataclasses import dataclass
import ftplib
from functools import partial
import io
import json
import re
import time
from typing import Any
import unicodedata
import zipfile
import zlib

from .bambu_gcode import anteil_bis_schicht, filamente, platte_aus
from .ftps import BambuFtps, TooBig, connect_printer, open_zip

FOUND = "found"
NOT_FOUND = "not_found"
UNREACHABLE = "unreachable"
UNCLEAR = "unclear"

SLICE_INFO = "Metadata/slice_info.config"
MODEL = "3D/3dmodel.model"
PROJECT = "Metadata/project_settings.config"

# Grenzen wie der Server: slice_info 1 MiB, Bild roh 600 KB, Modell-Kopf 256 KB, Einstellungen 512 KB
SLICE_MAX = 1024 * 1024
IMAGE_MAX = 600 * 1024
MODEL_HEAD_MAX = 256 * 1024
PROJECT_MAX = 512 * 1024
# G-Code der Platte: höchstens so viele Zeichen lesen, die Marke der Abbruch-Schicht steht meist weit davor
GCODE_MAX = 64 * 1024 * 1024
GCODE_LINE = 64 * 1024
MAX_FILAMENTS = 32
# der Server nimmt 2 MiB Body, wir bleiben darunter
BODY_MAX = 1_800_000
# mehr Treffer als das werden nicht verglichen, jeder kostet ein paar Abrufe
MAX_HITS = 3
TITLE_FILES = 10
TITLE_HEAD = 64 * 1024
TITLE_CACHE_MAX = 300

# kaputte oder nicht lesbare Datei, der Drucker selbst ist in Ordnung
BAD_FILE = (zipfile.BadZipFile, zlib.error, NotImplementedError, RuntimeError, TooBig)

# Pfad|Änderungszeit -> Titel (None: Datei ohne Titel), damit jede Datei nur einmal gelesen wird
# shortcut: ohne MDTM zählt nur der Pfad, ein am selben Pfad überschriebenes Modell bleibt bis zum Neustart beim alten Titel, bei Bedarf Größe in den Schlüssel
_titles: dict[str, str | None] = {}

_ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}


@dataclass
class Result:
    kind: str
    body: dict[str, Any] | None = None


def basename(path: str) -> str:
    return path[path.rfind("/") + 1 :]


def compare_name(name: str) -> str:
    """Nur Buchstaben, Ziffern und Punkte, klein: der Drucker führt Dateien mit _ statt Leerzeichen."""
    return "".join(c for c in unicodedata.normalize("NFC", name).lower() if c.isalnum() or c == ".")


def candidate_names(job: dict[str, Any]) -> set[str]:
    """Dateinamen, unter denen der Drucker die Datei zum Auftrag führen kann (in Vergleichsform)."""
    names: set[str] = set()
    gcode = compare_name(basename(job["gcode_file"])) if job.get("gcode_file") else ""
    if gcode.endswith(".3mf"):
        names.add(gcode)
    sub = compare_name(job["subtask_name"]) if job.get("subtask_name") else ""
    # vom Display oder der SD gestartet ist der Auftrag oft schon der Dateiname
    if sub.endswith(".3mf"):
        names.add(sub)
    elif sub:
        names |= {f"{sub}.3mf", f"{sub}.gcode.3mf"}
    return names


def title_from_head(head: str) -> str | None:
    m = re.search(r"""<metadata\s+name\s*=\s*["']Title["']\s*>(.*?)</metadata>""", head, re.I | re.S)
    if not m:
        return None

    def entity(e: re.Match[str]) -> str:
        name = e.group(1)
        if name[0] != "#":
            return _ENTITIES.get(name.lower(), e.group(0))
        code = int(name[2:], 16) if name[1] in "xX" else int(name[1:])
        return chr(code) if 0 < code <= 0x10FFFF else e.group(0)

    # Längen begrenzt: eine Zahl mit tausenden Ziffern soll hier nichts werfen
    return re.sub(r"&(#x[0-9a-f]{1,6}|#\d{1,7}|[a-z]{1,8});", entity, m.group(1), flags=re.I).strip() or None


def _valid_slot(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and (0 <= v <= 135 or v in (254, 255))


def plan_fits(slice_info: str, plate: int | None, mapping: Any) -> bool:
    """Passt die Zahl der Filamente mit Gramm in der Platte zur Zahl der geplanten Slots? Ohne Plan: ja."""
    if not isinstance(mapping, list):
        return True
    planned = sum(_valid_slot(v) for v in mapping)
    if planned == 0:
        return True
    chosen = platte_aus(slice_info, plate)
    if chosen is None:
        return False

    def grams(f: str) -> float:
        m = re.search(r'used_g="([\d.]+)"', f)
        try:
            return float(m.group(1)) if m else 0
        except ValueError:
            return 0

    return sum(grams(f) > 0 for f in re.findall(r"<filament\b[^<>]*>", chosen)) == planned


def list_files(ftp: BambuFtps) -> list[str]:
    paths: list[str] = []
    for folder in ("/", "/cache"):
        try:
            names = ftp.names(folder)
        except ftplib.Error:
            continue  # den Ordner gibt es nicht oder er lässt sich nicht lesen
        paths += [f"{'' if folder == '/' else folder}/{basename(n.strip())}" for n in names if basename(n.strip())]
    return paths


def newest_files(ftp: BambuFtps, paths: list[str]) -> list[tuple[str, str | None]]:
    """Die 10 neuesten 3MF. Ohne MDTM zählt die Reihenfolge der Liste."""
    found = [(p, ftp.mdtm(p)) for p in paths if p.lower().endswith(".3mf")]
    found.sort(key=lambda f: f[1] or "", reverse=True)
    return found[:TITLE_FILES]


def _read_title(ftp: BambuFtps, path: str) -> str | None:
    with zipfile.ZipFile(open_zip(ftp, path)) as zf:
        if MODEL not in zf.NameToInfo:
            return None
        with zf.open(MODEL) as f:
            return title_from_head(f.read(TITLE_HEAD).decode("utf-8", "replace"))


def find_by_title(
    ftp: BambuFtps, files: list[tuple[str, str | None]], subtask_name: str, keep_going: Callable[[], bool]
) -> list[str]:
    """Dateien, deren Titel dem Namen des Drucks entspricht. Eine einzelne unlesbare Datei zählt als ohne Titel."""
    wanted = compare_name(subtask_name)
    hits: list[str] = []
    for path, mtime in files:
        if not keep_going():
            break
        key = f"{path}|{mtime or ''}"
        if key not in _titles:
            try:
                title = _read_title(ftp, path)
            except (*ftplib.all_errors, *BAD_FILE):
                if ftp.broken:
                    raise
                title = None
            if len(_titles) >= TITLE_CACHE_MAX:
                _titles.clear()
            _titles[key] = title
        title = _titles[key]
        if title and wanted and compare_name(title) == wanted:
            hits.append(path)
    return hits


def _entry(zf: zipfile.ZipFile, name: str, limit: int) -> bytes | None:
    info = zf.NameToInfo.get(name)
    if info is None or info.file_size > limit or info.compress_size > limit:
        return None
    return zf.read(info)


def _optional(ftp: BambuFtps, read: Callable[[], Any]) -> Any:
    """Ein Teil der 3MF, best effort: fehlt er oder scheitert der Abruf, gibt es None."""
    if ftp.broken:
        return None
    try:
        return read()
    except (*ftplib.all_errors, *BAD_FILE):
        return None


def _text(raw: bytes | None) -> str | None:
    return raw.decode("utf-8", "replace") if raw else None


def _gcode_lines(f: Any, deadline: float | None) -> Iterator[str]:
    """Zeilen des G-Codes mit Obergrenze und Frist. Beides überschritten: TooBig, denn halbe Summen wären falsch."""
    total = count = 0
    while line := f.readline(GCODE_LINE):  # lange Zeilen kommen in Stücken, der Speicher bleibt klein
        total += len(line)
        count += 1
        if total > GCODE_MAX or (deadline is not None and count % 1000 == 0 and time.monotonic() > deadline):
            raise TooBig
        yield line


def _bis_abbruch(
    zf: zipfile.ZipFile, slice_info: str, plate: int, layer: int, deadline: float | None
) -> list[dict[str, Any]] | None:
    """Gramm je Filament bis zur Abbruch-Schicht: geplante Menge aus slice_info mal dem Anteil aus dem G-Code.
    None: kein G-Code oder keine geplanten Mengen."""
    name = f"Metadata/plate_{plate}.gcode"
    used = {fid: g for fid, (g, _) in filamente(slice_info, plate).items() if g > 0}
    if name not in zf.NameToInfo or not used:
        return None
    with zf.open(name) as raw, io.TextIOWrapper(raw, encoding="utf-8", errors="replace") as text:
        anteil = anteil_bis_schicht(_gcode_lines(text, deadline), layer)
    return [
        {"slicer_id": fid, "gramm": round(used[fid] * anteil.get(fid, 0.0), 2)} for fid in sorted(used)[:MAX_FILAMENTS]
    ]


def build_body(
    ftp: BambuFtps, job: dict[str, Any], hits: list[str], by_title: bool, deadline: float | None = None
) -> dict[str, Any] | None:
    """Body für POST .../file, None wenn die Datei nicht eindeutig oder nicht auswertbar ist."""
    first: tuple[str, zipfile.ZipFile, bytes] | None = None
    for path in hits:
        zf = zipfile.ZipFile(open_zip(ftp, path))
        raw = _entry(zf, SLICE_INFO, SLICE_MAX)
        if raw is None:
            return None
        # der X1C legt dieselbe Datei oft im Wurzelordner und in /cache ab: nur eindeutig, wenn alle gleich sind
        if first is None:
            first = (path, zf, raw)
        elif first[2] != raw:
            return None
    path, zf, raw = first
    slice_info = raw.decode("utf-8", "replace")
    # Titel-Treffer sind unsicherer als ein Dateiname: die Zahl der Filamente muss zum Plan passen
    if by_title and not plan_fits(slice_info, job.get("platte"), job.get("mapping")):
        return None

    plate = job.get("platte") or 1
    model = _text(_optional(ftp, lambda: _model_head(zf)))
    settings = _text(_optional(ftp, lambda: _entry(zf, PROJECT, PROJECT_MAX)))
    mtime = ftp.mdtm(path)
    layer = job.get("abbruch_schicht")
    cut: list[dict[str, Any]] | None = None
    if job.get("abgebrochen") and isinstance(layer, int) and not isinstance(layer, bool) and layer >= 0:
        cut = _optional(ftp, lambda: _bis_abbruch(zf, slice_info, plate, layer, deadline))

    def make(image: str | None, settings: str | None, model: str | None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "dateiname": basename(path),
            "platte": job.get("platte"),
            "slice_info": slice_info,
            "datei_zeit": mtime,
        }
        for key, value in (
            ("modell_kopf", model),
            ("projekt_einstellungen", settings),
            ("bild", image),
            ("bis_abbruch", cut),
        ):
            if value:
                body[key] = value
        return body

    # aiohttp schickt json.dumps mit ensure_ascii, so wird gemessen
    def fits(body: dict[str, Any]) -> bool:
        return len(json.dumps(body).encode()) < BODY_MAX

    # zuerst fällt das Bild (groß, klein, weg), dann die Einstellungen, zuletzt der Modell-Kopf
    for name in (f"Metadata/plate_{plate}.png", f"Metadata/plate_{plate}_small.png"):
        info = zf.NameToInfo.get(name)
        if info is None or info.file_size > IMAGE_MAX:
            continue
        png = _optional(ftp, lambda: _entry(zf, name, IMAGE_MAX))
        if png:
            body = make("data:image/png;base64," + base64.b64encode(png).decode(), settings, model)
            if fits(body):
                return body
    for body in (make(None, settings, model), make(None, None, model)):
        if fits(body):
            return body
    return make(None, None, None)


def _model_head(zf: zipfile.ZipFile) -> bytes | None:
    if MODEL not in zf.NameToInfo:
        return None
    # etwas unter der Grenze: ein abgeschnittenes Zeichen wird beim Dekodieren zu U+FFFD (3 Bytes)
    with zf.open(MODEL) as f:
        return f.read(MODEL_HEAD_MAX - 16)


def _job_result(ftp: BambuFtps, job: dict[str, Any], paths: list[str], memo: dict[str, Any], deadline: float) -> Result:
    wanted = candidate_names(job)
    hits = [p for p in paths if compare_name(basename(p)) in wanted]
    by_title = False
    # der Name hat nichts gefunden: die Dateien der letzten Drucke über ihren Titel prüfen
    if not hits and job.get("subtask_name") and paths:
        by_title = True
        try:
            if "newest" not in memo:
                memo["newest"] = newest_files(ftp, paths)
            hits = find_by_title(ftp, memo["newest"], job["subtask_name"], lambda: time.monotonic() <= deadline)
        except (*ftplib.all_errors, *BAD_FILE):
            return Result(UNREACHABLE)
    if not hits:
        # auch eine Liste, die nicht zu lesen war, zählt so: dann legt Spooly den Druck zur Nachkontrolle
        return Result(NOT_FOUND)
    if len(hits) > MAX_HITS:
        return Result(UNCLEAR)
    try:
        body = build_body(ftp, job, hits, by_title, deadline)
    except BAD_FILE:
        return Result(UNCLEAR)
    except ftplib.all_errors:
        return Result(UNREACHABLE)
    return Result(FOUND, body) if body else Result(UNCLEAR)


def read_printer(
    ip: str,
    code: str,
    jobs: list[dict[str, Any]],
    deadline: float,
    connect: Callable[[str, str], BambuFtps] = connect_printer,
    certs: list[str] | None = None,
) -> dict[str, Result]:
    """Liest die Dateien zu den offenen Aufträgen eines Druckers. Blockiert; deadline ist time.monotonic().

    Der Zugangscode dient nur der Anmeldung. Aufträge, die nach der Frist nicht mehr drankommen, fehlen im Ergebnis.
    """
    if certs:
        connect = partial(connect, certs=certs)  # beide Anmeldungen unten gelten dann nur für das gemerkte Zertifikat
    results: dict[str, Result] = {}
    memo: dict[str, Any] = {}
    ftp: BambuFtps | None = None
    paths: list[str] = []
    try:
        for job in jobs:
            if time.monotonic() > deadline:
                break
            if ftp is None or ftp.broken:
                # beim ersten Auftrag, und nach einem unsauberen Abbruch beim Vorgänger: frische Sitzung
                if ftp is not None:
                    ftp.close_quietly()
                    ftp = None
                try:
                    ftp = connect(ip, code)
                    paths = list_files(ftp)
                    if ftp.broken:
                        # die Liste ist da, aber die Antworten passen nicht mehr: nicht auf dieser Sitzung weiterlesen
                        ftp.close_quietly()
                        ftp = connect(ip, code)
                except ftplib.all_errors:
                    # was beim Drucker nicht klappt, klappt auch für die übrigen Aufträge nicht
                    results.update({j["id"]: Result(UNREACHABLE) for j in jobs if j["id"] not in results})
                    break
            results[job["id"]] = _job_result(ftp, job, paths, memo, deadline)
    finally:
        if ftp is not None:
            ftp.close_quietly()
    return results
