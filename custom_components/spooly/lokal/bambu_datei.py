"""Zu einem lokalen Bambu-Druck die 3MF auf dem Drucker finden und den Body für Spooly bauen.

Gleiche Regeln wie die App (syncBambuFiles.ts, titelSuche.ts). Nur lesen, nie die ganze Datei.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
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
# mehrere Dateien passen zum Fingerabdruck: keine wird genommen, für Spooly gilt der Druck als nicht gefunden
AMBIGUOUS = "ambiguous"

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
# Fingerabdruck: so viele neueste 3MF werden geprüft, vom G-Code reichen die ersten 16 KB (Kopf mit der Schichtzahl)
FINGER_FILES = 30
GCODE_HEAD = 16 * 1024
# echte Dauer gegen die geplante: mindestens 75 %, höchstens 125 % plus 15 min (Vorbereitung, Pausen)
DAUER_MIN = 0.75
DAUER_MAX = 1.25
DAUER_PLUS = 15 * 60

BASIS_ORDNER = ("/", "/cache")
# A1, P1 und A2L legen Dateien auch hier ab, wie in der App
EXTRA_ORDNER = ("/sdcard", "/model", "/models")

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
    # nur für die Diagnose, z. B. AMBIGUOUS bei kind NOT_FOUND
    detail: str | None = None


def basename(path: str) -> str:
    return path[path.rfind("/") + 1 :]


def compare_name(name: str) -> str:
    """Nur Buchstaben, Ziffern und Punkte, klein: der Drucker führt Dateien mit _ statt Leerzeichen."""
    return "".join(c for c in unicodedata.normalize("NFC", name).lower() if c.isalnum() or c == ".")


def _namen(name: str) -> set[str]:
    """Dateinamen zu einem Druck-Namen (in Vergleichsform)."""
    sub = compare_name(name)
    # vom Display oder der SD gestartet ist der Auftrag oft schon der Dateiname
    if sub.endswith(".3mf"):
        return {sub}
    return {f"{sub}.3mf", f"{sub}.gcode.3mf"} if sub else set()


def candidate_names(job: dict[str, Any]) -> set[str]:
    """Dateinamen, unter denen der Drucker die Datei zum Auftrag führen kann (in Vergleichsform)."""
    names: set[str] = set()
    gcode = compare_name(basename(job["gcode_file"])) if job.get("gcode_file") else ""
    if gcode.endswith(".3mf"):
        names.add(gcode)
    return names | _namen(job.get("subtask_name") or "")


def variant_names(job: dict[str, Any]) -> set[str]:
    """Weitere Namen: subtask_name ohne `_plate_N` und Kopie-Zusatz `(2)`, dazu print_name. Ohne die genauen Namen."""
    names: set[str] = set()
    sub = re.sub(r"(\.gcode)?\.3mf$", "", (job.get("subtask_name") or "").strip(), flags=re.I)
    stamm = re.sub(r"(?:_plate_\d+|\s*\(\d+\))+$", "", sub, flags=re.I)
    if stamm != sub:
        names |= _namen(stamm)
    druck = job.get("print_name") or ""
    # „plate_1.gcode“ heißt fast jeder Druck ohne Namen, das sucht nichts Bestimmtes
    if not re.fullmatch(r"plate_\d+(\.gcode)?", druck.strip(), re.I):
        names |= _namen(druck)
    return names - candidate_names(job)


def plate_of(job: dict[str, Any]) -> int | None:
    """Platte des Auftrags: die gemeldete, sonst aus gcode_file (plate_N.gcode)."""
    plate = job.get("platte")
    if isinstance(plate, int) and not isinstance(plate, bool) and plate > 0:
        return plate
    m = re.search(r"plate_(\d+)\.gcode", job.get("gcode_file") or "", re.I)
    return int(m.group(1)) if m else None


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


def _ordner(ftp: BambuFtps, folders: tuple[str, ...]) -> list[str]:
    paths: list[str] = []
    for folder in folders:
        try:
            names = ftp.names(folder)
        except ftplib.Error:
            continue  # den Ordner gibt es nicht oder er lässt sich nicht lesen
        paths += [f"{'' if folder == '/' else folder}/{basename(n.strip())}" for n in names if basename(n.strip())]
    return paths


def list_files(ftp: BambuFtps) -> list[str]:
    paths = _ordner(ftp, BASIS_ORDNER)
    # manches Modell spiegelt / als /sdcard: was schon oben liegt, kommt nicht doppelt
    da = {compare_name(basename(p)) for p in paths}
    return paths + [p for p in _ordner(ftp, EXTRA_ORDNER) if compare_name(basename(p)) not in da]


def newest_files(ftp: BambuFtps, paths: list[str], limit: int = TITLE_FILES) -> list[tuple[str, str | None]]:
    """Die neuesten 3MF. Ohne MDTM zählt die Reihenfolge der Liste."""
    found = [(p, ftp.mdtm(p)) for p in paths if p.lower().endswith(".3mf")]
    found.sort(key=lambda f: f[1] or "", reverse=True)
    return found[:limit]


def _zip(ftp: BambuFtps, memo: dict[str, Any], key: str, path: str) -> zipfile.ZipFile:
    """Die Zip einer Datei, je Lauf nur einmal geöffnet (Titelsuche und Fingerabdruck teilen sie)."""
    zips = memo.setdefault("zips", {})
    if key not in zips:
        zips[key] = zipfile.ZipFile(open_zip(ftp, path))
    return zips[key]


def _read_title(zf: zipfile.ZipFile) -> str | None:
    if MODEL not in zf.NameToInfo:
        return None
    with zf.open(MODEL) as f:
        return title_from_head(f.read(TITLE_HEAD).decode("utf-8", "replace"))


def _file_key(path: str, mtime: str | None) -> str:
    return f"{path}|{mtime or ''}"


def find_by_title(
    ftp: BambuFtps,
    files: list[tuple[str, str | None]],
    subtask_name: str,
    keep_going: Callable[[], bool],
    memo: dict[str, Any] | None = None,
) -> list[str]:
    """Dateien, deren Titel dem Namen des Drucks entspricht. Eine einzelne unlesbare Datei zählt als ohne Titel."""
    wanted = compare_name(subtask_name)
    memo = {} if memo is None else memo
    hits: list[str] = []
    for path, mtime in files:
        if not keep_going():
            break
        key = _file_key(path, mtime)
        if key not in _titles:
            try:
                title = _read_title(_zip(ftp, memo, key, path))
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


def _echte_dauer(job: dict[str, Any]) -> float | None:
    """Sekunden zwischen Start und Ende. Bei Abbruch, ohne die Zeiten oder ohne Dauer: None."""
    if job.get("abgebrochen"):
        return None
    try:
        start, ende = (datetime.fromisoformat(job[k]) for k in ("gestartet_at", "beendet_at"))
        # ohne Zeitzone gilt UTC
        seconds = (ende.replace(tzinfo=ende.tzinfo or UTC) - start.replace(tzinfo=start.tzinfo or UTC)).total_seconds()
    except (KeyError, TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def _schichten(job: dict[str, Any]) -> int | None:
    n = job.get("schichten")
    return n if isinstance(n, int) and not isinstance(n, bool) and n > 0 else None


def fingerprint_fits(job: dict[str, Any], slice_info: str, gcode_head: Callable[[], str | None] = lambda: None) -> bool:
    """Passt die Datei zu allem, was vom Druck bekannt ist? Mindestens Dauer oder Schichtzahl muss prüfbar gewesen sein.

    gcode_head holt den Anfang des G-Codes der Platte, erst wenn die Schichtzahl gebraucht wird.
    """
    plate = plate_of(job) or 1
    chosen = platte_aus(slice_info, plate)
    if chosen is None or not plan_fits(slice_info, plate, job.get("mapping")):
        return False
    strong = False
    real = _echte_dauer(job)
    plan = re.search(r'<metadata\s+key="prediction"\s+value="(\d+(?:\.\d+)?)"', chosen)
    if real is not None and plan and float(plan.group(1)) > 0:
        planned = float(plan.group(1))
        if not DAUER_MIN * planned <= real <= DAUER_MAX * planned + DAUER_PLUS:
            return False
        strong = True
    layers = _schichten(job)
    if layers is not None:
        m = re.search(r"^;\s*total layer number:\s*(\d+)", gcode_head() or "", re.I | re.M)
        if m:
            if int(m.group(1)) != layers:
                return False
            strong = True
    return strong


def _slice_info(ftp: BambuFtps, memo: dict[str, Any], key: str, path: str) -> str | None:
    cache = memo.setdefault("slice", {})
    if key not in cache:
        try:
            cache[key] = _text(_entry(_zip(ftp, memo, key, path), SLICE_INFO, SLICE_MAX))
        except (*ftplib.all_errors, *BAD_FILE):
            if ftp.broken:
                raise
            cache[key] = None
    return cache[key]


def _gcode_head(ftp: BambuFtps, memo: dict[str, Any], key: str, path: str, plate: int) -> str | None:
    cache = memo.setdefault("gcode", {})
    if (key, plate) not in cache:
        name = f"Metadata/plate_{plate}.gcode"
        try:
            zf = _zip(ftp, memo, key, path)
            if name in zf.NameToInfo:
                with zf.open(name) as f:
                    cache[key, plate] = f.read(GCODE_HEAD).decode("utf-8", "replace")
            else:
                cache[key, plate] = None
        except (*ftplib.all_errors, *BAD_FILE):
            if ftp.broken:
                raise
            cache[key, plate] = None
    return cache[key, plate]


def find_by_fingerprint(
    ftp: BambuFtps,
    files: list[tuple[str, str | None]],
    job: dict[str, Any],
    keep_going: Callable[[], bool],
    memo: dict[str, Any],
) -> tuple[list[str], bool]:
    """Die Datei, die zu Platte, Filamenten, Dauer und Schichtzahl des Drucks passt (auch ohne Namen).

    Gibt (Pfade, mehrdeutig) zurück. Genau eine passende Datei (samt Kopie in /cache) zählt, bei mehreren wird keine
    gewählt. Reicht die Zeit nicht für alle Dateien, gibt es keinen Treffer: die übrigen könnten ebenso passen.
    """
    if _echte_dauer(job) is None and _schichten(job) is None:
        return [], False  # nichts, woran sich die Datei erkennen ließe
    plate = plate_of(job) or 1
    fitting: dict[str, list[str]] = {}
    for path, mtime in files:
        if not keep_going():
            return [], False
        key = _file_key(path, mtime)
        slice_info = _slice_info(ftp, memo, key, path)
        if slice_info is None:
            continue
        if fingerprint_fits(job, slice_info, partial(_gcode_head, ftp, memo, key, path, plate)):
            fitting.setdefault(compare_name(basename(path)), []).append(path)
    if len(fitting) == 1:
        return next(iter(fitting.values())), False
    return [], len(fitting) > 1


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
    ftp: BambuFtps, job: dict[str, Any], hits: list[str], treffer: str, deadline: float | None = None
) -> dict[str, Any] | None:
    """Body für POST .../file, None wenn die Datei nicht eindeutig oder nicht auswertbar ist.

    treffer sagt, wie die Datei gefunden wurde: name, variante, titel oder fingerabdruck.
    """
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
    # alles außer dem Dateinamen ist unsicherer: die Zahl der Filamente muss zum Plan passen
    if treffer != "name" and not plan_fits(slice_info, plate_of(job), job.get("mapping")):
        return None

    plate = plate_of(job) or 1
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
            "platte": plate_of(job),
            "slice_info": slice_info,
            "datei_zeit": mtime,
            "treffer": treffer,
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
    def by_name(names: set[str]) -> list[str]:
        return [p for p in paths if compare_name(basename(p)) in names]

    def keep_going() -> bool:
        return time.monotonic() <= deadline

    exact = candidate_names(job)
    hits = by_name(exact)
    treffer = "name"
    if not hits:
        hits = by_name(variant_names(job))
        treffer = "variante"
    # der Name hat nichts gefunden: die Dateien der letzten Drucke über Titel und Fingerabdruck prüfen
    try:
        if not hits and job.get("subtask_name") and paths:
            treffer = "titel"
            if "files" not in memo:
                memo["files"] = newest_files(ftp, paths, FINGER_FILES)
            hits = find_by_title(ftp, memo["files"][:TITLE_FILES], job["subtask_name"], keep_going, memo)
        if not hits and paths and (_echte_dauer(job) is not None or _schichten(job) is not None):
            treffer = "fingerabdruck"
            if "files" not in memo:
                memo["files"] = newest_files(ftp, paths, FINGER_FILES)
            hits, ambiguous = find_by_fingerprint(ftp, memo["files"], job, keep_going, memo)
            if ambiguous:
                return Result(NOT_FOUND, detail=AMBIGUOUS)
    except (*ftplib.all_errors, *BAD_FILE):
        return Result(UNREACHABLE)
    if not hits:
        # auch eine Liste, die nicht zu lesen war, zählt so: dann legt Spooly den Druck zur Nachkontrolle
        return Result(NOT_FOUND)
    if len(hits) > MAX_HITS:
        return Result(UNCLEAR)
    try:
        body = build_body(ftp, job, hits, treffer, deadline)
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
                    memo.pop("zips", None)  # die geöffneten Zips hängen an der alten Sitzung
                except ftplib.all_errors:
                    # was beim Drucker nicht klappt, klappt auch für die übrigen Aufträge nicht
                    results.update({j["id"]: Result(UNREACHABLE) for j in jobs if j["id"] not in results})
                    break
            results[job["id"]] = _job_result(ftp, job, paths, memo, deadline)
    finally:
        if ftp is not None:
            ftp.close_quietly()
    return results
