"""Das Paket lokal/ ohne Home Assistant: Datei zum Auftrag finden, Zip über Bereichs-Abrufe lesen, Body bauen."""

import base64
import ftplib
import io
import json
from pathlib import Path
import random
import subprocess
import sys
import time
from unittest.mock import patch
import zipfile

import pytest

from custom_components.spooly.lokal import bambu_datei
from custom_components.spooly.lokal.bambu_datei import (
    AMBIGUOUS,
    FOUND,
    NOT_FOUND,
    UNCLEAR,
    UNREACHABLE,
    candidate_names,
    fingerprint_fits,
    list_files,
    plan_fits,
    plate_of,
    read_printer,
    title_from_head,
    variant_names,
)
from custom_components.spooly.lokal.ftps import BambuFtps, connect_printer, lan_address, reachable

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "lan_bambu_datei.json").read_text())
SLICE = FIXTURE["slice_info"]
KB = 1024
TITLE = "Quick AMS Color Test Print (multicolor 2 - 3 - 4)"


def noise(n: int, seed: int) -> bytes:
    return random.Random(seed).randbytes(n)


def noise_text(n: int, seed: int) -> bytes:
    return base64.b64encode(noise(n, seed))[:n]


def make_3mf(entries: dict[str, bytes], stored: tuple[str, ...] = ()) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data, compress_type=zipfile.ZIP_STORED if name in stored else zipfile.ZIP_DEFLATED)
    return buf.getvalue()


def with_title(title: str | None, slice_info: str = SLICE, fill: int = 0) -> bytes:
    esc = (title or "").replace("&", "&amp;").replace('"', "&quot;")
    meta = f'<metadata name="Title">{esc}</metadata>' if title else ""
    head = f'<model><metadata name="Application">BambuStudio</metadata>{meta}<resources>'
    model = head.encode() + noise_text(fill, 3) + b"</resources></model>"
    return make_3mf({"3D/3dmodel.model": model, "Metadata/slice_info.config": slice_info.encode()})


class FakeFtp:
    """Ein Drucker im Speicher. Zählt die Bereichs-Abrufe, damit man sieht, dass nie die ganze Datei kommt."""

    def __init__(self, files: dict[str, bytes], mtimes: dict[str, str] | None = None) -> None:
        self.files = files
        self.mtimes = mtimes or {}
        self.broken = False
        self.closed = False
        self.ranges: list[tuple[str, int, int]] = []
        self.mdtm_calls: list[str] = []
        self.fail_reads = False

    @property
    def sent(self) -> int:
        return sum(length for _, _, length in self.ranges)

    def names(self, folder: str) -> list[str]:
        prefix = "" if folder == "/" else folder
        return [p.rsplit("/", 1)[1] for p in self.files if p.rsplit("/", 1)[0] == prefix]

    def size(self, path: str) -> int:
        return len(self.files[path])

    def mdtm(self, path: str) -> str | None:
        self.mdtm_calls.append(path)
        return self.mtimes.get(path)

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        if self.fail_reads:
            self.broken = True
            raise OSError("timed out")
        data = self.files[path][offset : offset + length]
        self.ranges.append((path, offset, len(data)))
        return data

    def close_quietly(self) -> None:
        self.closed = True


def job(job_id: str = "j1", **over):
    out = {
        "id": job_id,
        "serial": "S1",
        "print_name": "Benchy",
        "gcode_file": None,
        "subtask_name": "Benchy",
        "platte": 1,
        "mapping": None,
        "printed_at": "2026-11-11T18:00:00+00:00",
    } | over
    # Spooly nennt den Druck wie den Auftrag, solange nichts anderes gesagt ist
    if "print_name" not in over:
        out["print_name"] = out["subtask_name"]
    return out


def run(files: dict[str, bytes], jobs: list[dict], **ftp_args):
    ftp = FakeFtp(files, **ftp_args)
    results = read_printer("10.0.0.5", "geheim", jobs, time.monotonic() + 60, connect=lambda ip, code: ftp)
    return results, ftp


@pytest.fixture(autouse=True)
def clear_titles():
    bambu_datei._titles.clear()


def one_file(entries: dict[str, bytes], stored: tuple[str, ...] = (), **job_over):
    results, ftp = run({"/Datei.gcode.3mf": make_3mf(entries, stored)}, [job(subtask_name="Datei", **job_over)])
    return results["j1"], ftp


# ── Dateisuche über den Namen ──
def test_candidate_names() -> None:
    assert sorted(candidate_names(job(gcode_file="/data/Metadata/Plate_1.gcode"))) == ["benchy.3mf", "benchy.gcode.3mf"]
    assert list(candidate_names(job(gcode_file="cache/Foo.gcode.3mf", subtask_name=None))) == ["foo.gcode.3mf"]
    # vom Display gestartet ist der Name schon der Dateiname
    assert list(candidate_names(job(gcode_file=None, subtask_name="Heckrahmen.gcode.3mf"))) == ["heckrahmen.gcode.3mf"]
    assert list(candidate_names(job(gcode_file=None, subtask_name="Kayak.3mf"))) == ["kayak.3mf"]


@pytest.mark.parametrize(
    ("name", "file"),
    [
        ("Outerdiameter Gauge", "Outerdiameter_Gauge.gcode.3mf"),
        ("Ikea 365+ Plastic Lid Hanger / Organizer", "Ikea_365+_Plastic_Lid_Hanger_Organizer.gcode.3mf"),
    ],
)
def test_name_as_printer_stores_it(name: str, file: str) -> None:
    results, _ = run({f"/{file}": with_title(None)}, [job(subtask_name=name)])
    assert results["j1"].kind == FOUND
    assert results["j1"].body["dateiname"] == file


def test_twin_in_root_and_cache_with_same_slice_info() -> None:
    twin = with_title(None)
    results, _ = run({"/Zwilling.3mf": twin, "/cache/Zwilling.3mf": twin}, [job(subtask_name="Zwilling")])
    assert results["j1"].kind == FOUND


def test_twin_with_different_slice_info_is_unclear() -> None:
    files = {"/Anders.3mf": with_title(None), "/cache/Anders.3mf": with_title(None, SLICE + "<!-- anders -->")}
    results, _ = run(files, [job(subtask_name="Anders")])
    assert results["j1"].kind == UNCLEAR


def test_too_many_hits_are_unclear() -> None:
    same = with_title(None)
    files = {f"/{n}.3mf": same for n in ("Zwilling", "ZWILLING", "Zwil_ling")} | {"/cache/Zwilling.3mf": same}
    results, _ = run(files, [job(subtask_name="Zwilling")])
    assert results["j1"].kind == UNCLEAR


def test_no_file_is_not_found() -> None:
    results, _ = run({"/Benchy.gcode.3mf": with_title(None)}, [job(subtask_name="Unbekannt")])
    assert results["j1"].kind == NOT_FOUND


def test_file_without_slice_info_is_unclear() -> None:
    result, _ = one_file({"3D/3dmodel.model": b"<model/>"})
    assert result.kind == UNCLEAR


def test_broken_zip_is_unclear() -> None:
    results, _ = run({"/Datei.gcode.3mf": b"das ist kein zip" * 100}, [job(subtask_name="Datei")])
    assert results["j1"].kind == UNCLEAR


# ── Titel-Suche ──
def test_finds_file_by_title_and_reads_little() -> None:
    files = {
        "/Mini_Color_Test.gcode.3mf": with_title(TITLE),
        "/Benchy.gcode.3mf": with_title("3DBenchy"),
        "/cache/Anderes.3mf": with_title(None),
    }
    results, ftp = run(files, [job(subtask_name=TITLE, gcode_file="/data/Metadata/plate_1.gcode")])
    assert results["j1"].kind == FOUND
    assert results["j1"].body["dateiname"] == "Mini_Color_Test.gcode.3mf"
    assert ftp.sent < len(files) * 5 * KB + 8 * KB


def test_title_with_entities() -> None:
    results, _ = run({"/Kiste.gcode.3mf": with_title('Tom & Jerry "Box"')}, [job(subtask_name='Tom & Jerry "Box"')])
    assert results["j1"].body["dateiname"] == "Kiste.gcode.3mf"


def test_title_from_head() -> None:
    head = '<model><metadata name="Title">A &amp; B &quot;c&quot; &#228; &#x41; &nbsp;</metadata></model>'
    assert title_from_head(head) == 'A & B "c" ä A &nbsp;'
    assert title_from_head("<metadata name='Title'>x</metadata>") == "x"
    assert title_from_head('<metadata name="Title">  </metadata>') is None
    assert title_from_head("<model/>") is None
    # eine Zahl mit tausenden Ziffern bleibt einfach stehen
    riesig = "&#" + "9" * 5000 + ";"
    assert title_from_head(f'<metadata name="Title">x {riesig}</metadata>') == f"x {riesig}"


def test_same_title_different_slice_info_is_unclear() -> None:
    files = {"/Mini.gcode.3mf": with_title(TITLE), "/cache/Kopie.gcode.3mf": with_title(TITLE, SLICE + "<!-- anders -->")}
    results, _ = run(files, [job(subtask_name=TITLE)])
    assert results["j1"].kind == UNCLEAR


def test_same_title_same_slice_info_in_root_and_cache() -> None:
    files = {"/Mini.gcode.3mf": with_title(TITLE), "/cache/Mini.gcode.3mf": with_title(TITLE)}
    results, _ = run(files, [job(subtask_name=TITLE)])
    assert results["j1"].kind == FOUND


def test_title_hit_must_fit_the_plan() -> None:
    files = {"/Mini.gcode.3mf": with_title(TITLE)}
    # die Datei hat zwei Filamente mit Gramm
    assert run(files, [job(subtask_name=TITLE, mapping=[0, 1, 2])])[0]["j1"].kind == UNCLEAR
    assert run(files, [job(subtask_name=TITLE, mapping=[0, 1, -1, 65535])])[0]["j1"].kind == FOUND
    # bei einem Treffer über den Namen zählt der Plan nicht
    assert run({"/Benchy.3mf": with_title(None)}, [job(mapping=[0, 1, 2])])[0]["j1"].kind == FOUND


def test_plan_fits() -> None:
    assert plan_fits(SLICE, 1, None)
    assert plan_fits(SLICE, 1, [-1, 255 + 1])
    assert not plan_fits(SLICE, 1, [0])
    assert plan_fits(SLICE, 2, [0, 1])  # eine einzige Platte gilt für jede Nummer
    two = "<plate><metadata key=\"index\" value=\"1\"/></plate><plate><metadata key=\"index\" value=\"2\"/><filament used_g=\"3.0\"/></plate>"
    assert plan_fits(two, 2, [4])
    assert not plan_fits(two, 3, [4])
    # kaputte Datei ohne Endmarken: schnell fertig statt minutenlang zu suchen
    start = time.monotonic()
    assert not plan_fits("<plate><filament " * 60000, 1, [0])
    assert time.monotonic() - start < 2


def test_only_the_ten_newest_files_are_checked() -> None:
    names = [f"/Datei{i:02d}.gcode.3mf" for i in range(12)]
    mtimes = {n: f"2026-10-01T00:{i:02d}:00+00:00" for i, n in enumerate(names)}
    # Datei00 ist die älteste und fällt aus den zehn heraus
    files = {n: with_title(TITLE if i == 0 else f"Modell {i}") for i, n in enumerate(names)}
    results, ftp = run(files, [job(subtask_name=TITLE)], mtimes=mtimes)
    assert results["j1"].kind == NOT_FOUND
    assert len(ftp.mdtm_calls) == 12
    bambu_datei._titles.clear()
    files = {n: with_title(TITLE if i == 11 else f"Modell {i}") for i, n in enumerate(names)}
    results, _ = run(files, [job(subtask_name=TITLE)], mtimes=mtimes)
    assert results["j1"].body["dateiname"] == "Datei11.gcode.3mf"


def test_name_hit_wins_over_title() -> None:
    files = {"/Mini.gcode.3mf": with_title("Etwas anderes"), "/Anders.gcode.3mf": with_title("Mini")}
    results, ftp = run(files, [job(subtask_name="Mini")])
    assert results["j1"].body["dateiname"] == "Mini.gcode.3mf"
    assert ftp.mdtm_calls == ["/Mini.gcode.3mf"]


def test_title_is_read_once_per_file() -> None:
    files = {"/Mini.gcode.3mf": with_title(TITLE)}
    _, one = run(files, [job("c1", subtask_name="Gibt es nicht")])
    bambu_datei._titles.clear()
    results, two = run(files, [job("c1", subtask_name="Gibt es nicht"), job("c2", subtask_name="Auch nicht")])
    assert {r.kind for r in results.values()} == {NOT_FOUND}
    assert len(two.ranges) == len(one.ranges)


def test_printer_without_mdtm_uses_list_order() -> None:
    files = {"/A.gcode.3mf": with_title("Nicht das"), "/Mini.gcode.3mf": with_title(TITLE)}
    results, _ = run(files, [job(subtask_name=TITLE)])
    assert results["j1"].body["dateiname"] == "Mini.gcode.3mf"
    assert results["j1"].body["datei_zeit"] is None


def test_no_subtask_name_means_no_title_search() -> None:
    results, ftp = run({"/Mini.gcode.3mf": with_title(TITLE)}, [job(subtask_name=None)])
    assert results["j1"].kind == NOT_FOUND
    assert ftp.mdtm_calls == []


# ── Zip über Bereichs-Abrufe ──
def test_big_file_is_never_read_whole() -> None:
    big = make_3mf(
        {
            "3D/3dmodel.model": b"<model>" + noise_text(16 * 1024 * KB, 1) + b"</model>",
            "Metadata/slice_info.config": SLICE.encode(),
            "Metadata/plate_1.png": noise(200 * KB, 2),
            "Metadata/project_settings.config": noise_text(100 * KB, 4),
        },
        stored=("3D/3dmodel.model",),
    )
    assert len(big) > 16 * 1024 * KB
    results, ftp = run({"/Datei.gcode.3mf": big}, [job(subtask_name="Datei")])
    body = results["j1"].body
    assert results["j1"].kind == FOUND and body["bild"] and body["projekt_einstellungen"] and body["modell_kopf"]
    assert ftp.sent < len(big) // 10
    assert max(length for _, _, length in ftp.ranges) <= 300 * KB


def test_full_body_with_image_model_and_settings() -> None:
    png = noise(50 * KB, 1)
    result, _ = one_file(
        {
            "Metadata/slice_info.config": SLICE.encode(),
            "Metadata/plate_1.png": png,
            "Metadata/plate_1_small.png": noise(10 * KB, 2),
            "3D/3dmodel.model": noise_text(400 * KB, 3),
            "Metadata/project_settings.config": noise_text(20 * KB, 4),
        }
    )
    body = result.body
    assert body["bild"] == "data:image/png;base64," + base64.b64encode(png).decode()
    assert len(body["modell_kopf"]) == 256 * KB - 16
    assert len(body["projekt_einstellungen"]) == 20 * KB


def test_missing_parts_leave_only_the_required_fields() -> None:
    result, _ = one_file({"Metadata/slice_info.config": SLICE.encode()})
    assert set(result.body) == {"dateiname", "platte", "slice_info", "datei_zeit", "treffer"}


def test_image_of_other_plate_is_not_used() -> None:
    result, _ = one_file({"Metadata/slice_info.config": SLICE.encode(), "Metadata/plate_2.png": noise(KB, 1)}, platte=None)
    assert "bild" not in result.body and result.body["platte"] is None


def test_big_image_gives_way_to_the_small_one() -> None:
    small = noise(10 * KB, 2)
    result, _ = one_file(
        {"Metadata/slice_info.config": SLICE.encode(), "Metadata/plate_1.png": noise(700 * KB, 1), "Metadata/plate_1_small.png": small}
    )
    assert result.body["bild"].endswith(base64.b64encode(small).decode())


def test_both_images_too_big_means_no_image() -> None:
    result, _ = one_file(
        {
            "Metadata/slice_info.config": SLICE.encode(),
            "Metadata/plate_1.png": noise(700 * KB, 1),
            "Metadata/plate_1_small.png": noise(650 * KB, 2),
            "Metadata/project_settings.config": noise_text(5 * KB, 4),
        }
    )
    assert "bild" not in result.body and "projekt_einstellungen" in result.body


def test_too_big_body_drops_big_image_first() -> None:
    small = noise(100 * KB, 2)
    result, _ = one_file(
        {
            "Metadata/slice_info.config": SLICE.encode() + noise_text(700_000, 9),
            "Metadata/plate_1.png": noise(590 * KB, 1),
            "Metadata/plate_1_small.png": small,
            "Metadata/project_settings.config": noise_text(300_000, 4),
            "3D/3dmodel.model": noise_text(300 * KB, 5),
        }
    )
    body = result.body
    assert body["bild"].endswith(base64.b64encode(small).decode())
    assert "projekt_einstellungen" in body and "modell_kopf" in body


def test_too_big_body_drops_small_image_too() -> None:
    result, _ = one_file(
        {
            "Metadata/slice_info.config": SLICE.encode() + noise_text(1_040_000, 9),
            "Metadata/plate_1.png": noise(590 * KB, 1),
            "Metadata/plate_1_small.png": noise(590 * KB, 2),
            "Metadata/project_settings.config": noise_text(100_000, 4),
            "3D/3dmodel.model": noise_text(100_000, 5),
        }
    )
    assert "bild" not in result.body
    assert "projekt_einstellungen" in result.body and "modell_kopf" in result.body


def test_too_big_body_then_drops_settings_then_model(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = {
        "Metadata/slice_info.config": SLICE.encode(),
        "Metadata/project_settings.config": noise_text(100_000, 4),
        "3D/3dmodel.model": noise_text(100_000, 5),
    }
    monkeypatch.setattr(bambu_datei, "BODY_MAX", 150_000)
    body = one_file(entries)[0].body
    assert "projekt_einstellungen" not in body and "modell_kopf" in body
    monkeypatch.setattr(bambu_datei, "BODY_MAX", 5_000)
    body = one_file(entries)[0].body
    assert set(body) == {"dateiname", "platte", "slice_info", "datei_zeit", "treffer"}


def test_body_matches_server_fixture() -> None:
    entries = {"Metadata/slice_info.config": SLICE.encode()}
    files = {"/Halter_plate_1.gcode.3mf": make_3mf(entries)}
    mtimes = {"/Halter_plate_1.gcode.3mf": "2026-11-11T18:30:00+00:00"}
    results, _ = run(files, [job(gcode_file="/data/Halter_plate_1.gcode.3mf", subtask_name="Halter", platte=1)], mtimes=mtimes)
    assert results["j1"].body == FIXTURE | {"treffer": "name"}


# ── Gramm bis zum Abbruch aus dem G-Code ──
CUT_SLICE = """<config><plate><metadata key="index" value="1"/>
<filament id="1" used_m="1.0" used_g="10"/><filament id="2" used_m="1.0" used_g="20"/><filament id="3" used_m="0" used_g="0"/>
</plate></config>"""
CUT_GCODE = "M83\nT0\nG1 E100\nM73 L1\nG1 E50\nM73 L2\nT1\nG1 E100\nM73 L3\nG1 E100\n"


def cut_entries(gcode: str | None = CUT_GCODE) -> dict[str, bytes]:
    entries = {"Metadata/slice_info.config": CUT_SLICE.encode()}
    if gcode is not None:
        entries["Metadata/plate_1.gcode"] = gcode.encode()
    return entries


def test_aborted_job_gets_grams_until_the_layer() -> None:
    # Planung 10 g und 20 g; Startcode (E100 vor M73 L1) zählt nicht. Filament 1: 50 von 50 mm, Filament 2: 100 von 200 mm
    result, _ = one_file(cut_entries(), abgebrochen=True, abbruch_schicht=2)
    assert result.body["bis_abbruch"] == [{"slicer_id": 1, "gramm": 10.0}, {"slicer_id": 2, "gramm": 10.0}]
    result, _ = one_file(cut_entries(), abgebrochen=True, abbruch_schicht=1)
    assert result.body["bis_abbruch"] == [{"slicer_id": 1, "gramm": 10.0}, {"slicer_id": 2, "gramm": 0.0}]


@pytest.mark.parametrize(
    "over",
    [
        {},
        {"abgebrochen": False, "abbruch_schicht": 2},
        {"abgebrochen": True, "abbruch_schicht": None},
        {"abgebrochen": True, "abbruch_schicht": -1},
        {"abgebrochen": True, "abbruch_schicht": True},
        {"abgebrochen": True},
    ],
)
def test_no_cut_fields_no_bis_abbruch(over: dict) -> None:
    result, _ = one_file(cut_entries(), **over)
    assert "bis_abbruch" not in result.body


def test_aborted_job_without_gcode_has_no_field() -> None:
    result, _ = one_file(cut_entries(None), abgebrochen=True, abbruch_schicht=2)
    assert result.kind == FOUND and "bis_abbruch" not in result.body


def test_unreadable_gcode_leaves_the_field_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bambu_datei, "GCODE_MAX", 10)
    result, _ = one_file(cut_entries(), abgebrochen=True, abbruch_schicht=2)
    assert result.kind == FOUND and "bis_abbruch" not in result.body


def test_gcode_after_the_deadline_leaves_the_field_out() -> None:
    gcode = "M83\nT0\n" + "G1 E1\n" * 5000
    files = {"/Datei.gcode.3mf": make_3mf(cut_entries(gcode))}
    ftp = FakeFtp(files)
    # Frist schon vorbei: das Lesen bricht nach 1000 Zeilen ab, eine halbe Summe wird nicht geschickt
    result = bambu_datei._job_result(ftp, job(subtask_name="Datei", abgebrochen=True, abbruch_schicht=2), list(files), {}, 0.0)
    assert result.kind == FOUND and "bis_abbruch" not in result.body


def test_cut_stays_in_a_shrunk_body(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = cut_entries() | {"Metadata/plate_1.png": noise(50 * KB, 1)}
    monkeypatch.setattr(bambu_datei, "BODY_MAX", 20 * KB)
    body = one_file(entries, abgebrochen=True, abbruch_schicht=2)[0].body
    assert "bild" not in body and len(body["bis_abbruch"]) == 2


# ── Namensvarianten ──
def test_variant_names() -> None:
    assert variant_names(job(subtask_name="Keller_plate_5", print_name="Keller")) == {"keller.3mf", "keller.gcode.3mf"}
    assert variant_names(job(subtask_name="Keller (2)", print_name="Keller (2)")) == {"keller.3mf", "keller.gcode.3mf"}
    # ohne Auftragsnamen heißt der Druck „plate_1.gcode“, damit wird nicht gesucht
    assert variant_names(job(subtask_name=None, print_name="plate_1.gcode")) == set()
    assert variant_names(job(subtask_name=None, print_name="Skadis Halter")) == {"skadishalter.3mf", "skadishalter.gcode.3mf"}
    assert variant_names(job(subtask_name="Keller_plate_2 (3)", print_name="")) == {"keller.3mf", "keller.gcode.3mf"}
    # print_name kommt unverändert dazu, ein Name ohne Zusatz ergibt nichts Neues
    assert variant_names(job(subtask_name="Halter", print_name="Halter Deckel")) == {"halterdeckel.3mf", "halterdeckel.gcode.3mf"}
    assert variant_names(job(subtask_name="Halter", print_name="Halter")) == set()
    assert variant_names(job(subtask_name=None, print_name=None)) == set()


def test_plate_of() -> None:
    assert plate_of(job(platte=3)) == 3
    assert plate_of(job(platte=None, gcode_file="/data/Metadata/plate_4.gcode")) == 4
    assert plate_of(job(platte=None, gcode_file=None)) is None


def two_plates(grams5: tuple[float, ...] = (10.0,)) -> bytes:
    return make_3mf({"Metadata/slice_info.config": f"<config>{plate_xml(1)}{plate_xml(5, grams5)}</config>".encode()})


def test_variant_hit_needs_the_plate() -> None:
    files = {"/Keller.gcode.3mf": two_plates()}
    result = run(files, [job(subtask_name="Keller_plate_5", print_name="Keller_plate_5", platte=5, mapping=[0])])[0]["j1"]
    assert result.kind == FOUND
    assert result.body["dateiname"] == "Keller.gcode.3mf" and result.body["treffer"] == "variante"
    # Platte 7 gibt es in der Datei nicht
    result = run(files, [job(subtask_name="Keller_plate_7", print_name="Keller_plate_7", platte=7, mapping=[0])])[0]["j1"]
    assert result.kind == UNCLEAR
    # zwei Filamente geplant, die Platte hat eins
    result = run(files, [job(subtask_name="Keller_plate_5", print_name="Keller_plate_5", platte=5, mapping=[0, 1])])[0]["j1"]
    assert result.kind == UNCLEAR


def test_print_name_and_copy_suffix_are_variants() -> None:
    files = {"/Keller.3mf": with_title(None)}
    result = run(files, [job(subtask_name="Keller (2)", print_name="Keller (2)")])[0]["j1"]
    assert result.body["treffer"] == "variante"
    result = run(files, [job(subtask_name="Irgendwas", print_name="Keller")])[0]["j1"]
    assert result.body["treffer"] == "variante"


def test_exact_name_stays_name_and_title_stays_title() -> None:
    assert run({"/Benchy.3mf": with_title(None)}, [job()])[0]["j1"].body["treffer"] == "name"
    result = run({"/Mini.gcode.3mf": with_title(TITLE)}, [job(subtask_name=TITLE)])[0]["j1"]
    assert result.body["treffer"] == "titel"


# ── Ordner ──
def test_list_files_reads_the_extra_folders() -> None:
    ftp = FakeFtp(
        {
            "/A.3mf": b"",
            "/cache/B.3mf": b"",
            "/sdcard/C.3mf": b"",
            "/model/D.3mf": b"",
            "/models/E.3mf": b"",
            # liegt schon in / : die Spiegelung kommt nicht noch einmal
            "/sdcard/a.3mf": b"",
        }
    )
    assert list_files(ftp) == ["/A.3mf", "/cache/B.3mf", "/sdcard/C.3mf", "/model/D.3mf", "/models/E.3mf"]


def test_missing_extra_folder_is_skipped_silently() -> None:
    ftp = FakeFtp({"/A.3mf": b""})
    real = ftp.names

    def names(folder: str) -> list[str]:
        if folder in ("/sdcard", "/model"):
            raise ftplib.error_perm("550 no such directory")
        return real(folder)

    ftp.names = names
    assert list_files(ftp) == ["/A.3mf"]
    assert not ftp.broken


def test_file_in_extra_folder_is_found_by_name() -> None:
    results, _ = run({"/sdcard/Benchy.gcode.3mf": with_title(None)}, [job()])
    assert results["j1"].body["dateiname"] == "Benchy.gcode.3mf"


# ── Fingerabdruck ──
START = "2026-12-01T10:00:00+00:00"
ENDE = "2026-12-01T11:00:00+00:00"  # eine Stunde


def plate_xml(index: int, grams: tuple[float, ...] = (10.0,), prediction: int | None = None) -> str:
    meta = f'<metadata key="prediction" value="{prediction}"/>' if prediction is not None else ""
    filaments = "".join(f'<filament id="{i}" used_m="1.0" used_g="{g}"/>' for i, g in enumerate(grams, 1))
    return f'<plate><metadata key="index" value="{index}"/>{meta}{filaments}</plate>'


def sliced(prediction: int | None = 3500, layers: int | None = None, grams: tuple[float, ...] = (10.0,), plate: int = 1) -> bytes:
    entries = {"Metadata/slice_info.config": f"<config>{plate_xml(plate, grams, prediction)}</config>".encode()}
    if layers is not None:
        entries[f"Metadata/plate_{plate}.gcode"] = f"; HEADER_BLOCK_START\n; total layer number: {layers}\n; HEADER_BLOCK_END\nG1 X1\n".encode()
    return make_3mf(entries)


def unnamed(job_id: str = "j1", **over):
    base = {
        "subtask_name": None,
        "print_name": None,
        "gcode_file": "/data/Metadata/plate_1.gcode",
        "gestartet_at": START,
        "beendet_at": ENDE,
        "schichten": None,
    }
    return job(job_id, **(base | over))


def newest_first(files: dict[str, bytes]) -> dict[str, str]:
    """Änderungszeiten, die erste Datei ist die älteste."""
    return {name: f"2026-12-01T09:{i:02d}:00+00:00" for i, name in enumerate(files)}


def test_job_without_name_finds_the_one_fitting_file() -> None:
    files = {"/Alt.gcode.3mf": sliced(7200), "/Passt.gcode.3mf": sliced(3500), "/cache/Kurz.3mf": sliced(300)}
    results, _ = run(files, [unnamed()], mtimes=newest_first(files))
    assert results["j1"].kind == FOUND
    assert results["j1"].body["dateiname"] == "Passt.gcode.3mf"
    assert results["j1"].body["treffer"] == "fingerabdruck"


def test_two_fitting_files_are_not_chosen() -> None:
    files = {"/Eins.gcode.3mf": sliced(3500), "/Zwei.gcode.3mf": sliced(3600)}
    results, _ = run(files, [unnamed()])
    assert results["j1"].kind == NOT_FOUND
    assert results["j1"].detail == AMBIGUOUS


def test_same_file_in_root_and_cache_counts_once() -> None:
    files = {"/Eins.gcode.3mf": sliced(3500), "/cache/Eins.gcode.3mf": sliced(3500)}
    results, _ = run(files, [unnamed()])
    assert results["j1"].kind == FOUND and results["j1"].body["treffer"] == "fingerabdruck"


@pytest.mark.parametrize("prediction", [7200, 2000, 100])
def test_duration_that_does_not_fit_finds_nothing(prediction: int) -> None:
    # echt 3600 s: erlaubt sind 0,75 x plan bis 1,25 x plan + 15 min
    results, _ = run({"/Datei.gcode.3mf": sliced(prediction)}, [unnamed()])
    assert results["j1"].kind == NOT_FOUND and results["j1"].detail is None


@pytest.mark.parametrize("prediction", [4800, 3000, 2900])
def test_duration_inside_the_margin_fits(prediction: int) -> None:
    results, _ = run({"/Datei.gcode.3mf": sliced(prediction)}, [unnamed()])
    assert results["j1"].kind == FOUND


def test_aborted_job_without_layers_is_not_searched() -> None:
    files = {"/Datei.gcode.3mf": sliced(3500)}
    results, ftp = run(files, [unnamed(abgebrochen=True, abbruch_schicht=12)])
    assert results["j1"].kind == NOT_FOUND
    # nichts, woran man die Datei erkennt: gar nicht erst gelesen
    assert ftp.mdtm_calls == [] and ftp.ranges == []


def test_aborted_job_is_found_by_layers_not_by_duration() -> None:
    files = {"/Datei.gcode.3mf": sliced(7200, layers=48), "/Andere.gcode.3mf": sliced(7200, layers=60)}
    results, _ = run(files, [unnamed(abgebrochen=True, abbruch_schicht=12, schichten=48)])
    assert results["j1"].body["dateiname"] == "Datei.gcode.3mf"


def test_layers_must_be_equal() -> None:
    files = {"/Datei.gcode.3mf": sliced(None, layers=48)}
    assert run(files, [unnamed(schichten=48, gestartet_at=None, beendet_at=None)])[0]["j1"].kind == FOUND
    assert run(files, [unnamed(schichten=49, gestartet_at=None, beendet_at=None)])[0]["j1"].kind == NOT_FOUND


def test_other_plate_or_filament_count_does_not_fit() -> None:
    assert run({"/A.gcode.3mf": sliced(3500, plate=2)}, [unnamed(platte=None, gcode_file=None)])[0]["j1"].kind == FOUND  # eine einzige Platte gilt für jede
    two = make_3mf({"Metadata/slice_info.config": f"<config>{plate_xml(1, (5.0,), 3500)}{plate_xml(2, (5.0,), 3500)}</config>".encode()})
    assert run({"/A.gcode.3mf": two}, [unnamed(platte=3)])[0]["j1"].kind == NOT_FOUND
    # mapping nennt zwei Slots, die Platte hat ein Filament mit Gramm
    assert run({"/A.gcode.3mf": sliced(3500)}, [unnamed(mapping=[0, 1])])[0]["j1"].kind == NOT_FOUND
    assert run({"/A.gcode.3mf": sliced(3500, grams=(4.0, 6.0))}, [unnamed(mapping=[0, 1])])[0]["j1"].kind == FOUND


def test_plate_comes_from_the_gcode_file() -> None:
    plates = f"<config>{plate_xml(1, (5.0,), 3500)}{plate_xml(2, (5.0,), 9000)}</config>"
    files = {"/A.gcode.3mf": make_3mf({"Metadata/slice_info.config": plates.encode()})}
    # Platte 2 ist auf 9000 s geplant, der Druck lief 3600 s: nur Platte 1 passt
    assert run(files, [unnamed(platte=None, gcode_file="/data/Metadata/plate_2.gcode")])[0]["j1"].kind == NOT_FOUND
    result = run(files, [unnamed(platte=None)])[0]["j1"]
    assert result.kind == FOUND and result.body["platte"] == 1


def test_old_server_without_the_new_fields_behaves_as_before() -> None:
    files = {"/Datei.gcode.3mf": sliced(3500)}
    results, ftp = run(files, [job(subtask_name=None, gcode_file="/data/Metadata/plate_1.gcode")])
    assert results["j1"].kind == NOT_FOUND
    assert ftp.mdtm_calls == [] and ftp.ranges == []
    # mit Namen geht es wie bisher
    results, _ = run(files, [job(subtask_name="Datei")])
    assert results["j1"].kind == FOUND and results["j1"].body["treffer"] == "name"


def test_only_the_newest_files_are_fingerprinted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bambu_datei, "FINGER_FILES", 3)
    files = {f"/Datei{i}.gcode.3mf": sliced(3500 if i == 0 else 100) for i in range(5)}
    assert run(files, [unnamed()], mtimes=newest_first(files))[0]["j1"].kind == NOT_FOUND
    files = {f"/Datei{i}.gcode.3mf": sliced(3500 if i == 4 else 100) for i in range(5)}
    assert run(files, [unnamed()], mtimes=newest_first(files))[0]["j1"].kind == FOUND


def test_default_limit_is_thirty_files() -> None:
    assert bambu_datei.FINGER_FILES == 30


def test_no_hit_when_the_time_ran_out() -> None:
    files = {"/Datei.gcode.3mf": sliced(3500)}
    ftp = FakeFtp(files)
    result = bambu_datei._job_result(ftp, unnamed(), list(files), {}, 0.0)
    assert result.kind == NOT_FOUND and result.detail is None


def test_files_are_read_once_for_all_jobs() -> None:
    files = {"/Datei.gcode.3mf": sliced(3500), "/Andere.gcode.3mf": sliced(100)}
    _, one = run(files, [unnamed("a")])
    results, two = run(files, [unnamed("a"), unnamed("b", platte=1)])
    assert {r.kind for r in results.values()} == {FOUND}
    # beim zweiten Auftrag kommt nur das Lesen der Datei selbst dazu, nicht noch einmal die Suche
    assert len(two.ranges) < 2 * len(one.ranges)


def test_title_search_and_fingerprint_share_the_opened_zip() -> None:
    files = {"/Datei.gcode.3mf": sliced(3500)}
    ftp = FakeFtp(files)
    opened: list[str] = []
    size = ftp.size
    ftp.size = lambda path: opened.append(path) or size(path)
    memo: dict = {}
    # der Titel wird gesucht (nichts), danach der Fingerabdruck: dieselbe Zip
    result = bambu_datei._job_result(ftp, unnamed(subtask_name="Gibt es nicht"), list(files), memo, time.monotonic() + 60)
    assert result.kind == FOUND and result.body["treffer"] == "fingerabdruck"
    # einmal für die Suche, einmal für den Body
    assert len(opened) == 2 and len(memo["zips"]) == 1


def test_fingerprint_fits_needs_a_strong_signal() -> None:
    plates = f"<config>{plate_xml(1, (10.0,), 3500)}</config>"
    # nichts Prüfbares: Platte und Filamente passen allein reichen nicht
    assert not fingerprint_fits(job(), plates)
    assert fingerprint_fits(unnamed(), plates)
    assert fingerprint_fits(job(schichten=5, gestartet_at=None), plates, lambda: "; total layer number: 5\n")
    # die Schichtzahl steht nicht im Kopf: nicht prüfbar
    assert not fingerprint_fits(job(schichten=5), plates, lambda: "; irgendwas\n")
    assert not fingerprint_fits(job(schichten=5), plates)
    # ohne Vorhersage in der Datei ist die Dauer nicht prüfbar
    assert not fingerprint_fits(unnamed(), f"<config>{plate_xml(1, (10.0,))}</config>")
    # kaputte Zeiten
    assert not fingerprint_fits(unnamed(gestartet_at="gestern"), plates)
    assert not fingerprint_fits(unnamed(beendet_at=START), plates)


# ── Fehler am Drucker ──
def test_printer_not_reachable() -> None:
    def refuse(ip: str, code: str):
        raise OSError("timed out")

    jobs = [job("a"), job("b")]
    results = read_printer("10.0.0.5", "geheim", jobs, time.monotonic() + 60, connect=refuse)
    assert {k: r.kind for k, r in results.items()} == {"a": UNREACHABLE, "b": UNREACHABLE}


def test_login_refused_is_unreachable() -> None:
    def refuse(ip: str, code: str):
        raise ftplib.error_perm("530 Login incorrect")

    results = read_printer("10.0.0.5", "geheim", [job()], time.monotonic() + 60, connect=refuse)
    assert results["j1"].kind == UNREACHABLE


def test_read_error_is_unreachable_and_next_job_gets_new_session() -> None:
    sessions = [FakeFtp({"/Benchy.3mf": with_title(None), "/Foo.3mf": with_title(None)}) for _ in range(2)]
    sessions[0].fail_reads = True
    results = read_printer(
        "10.0.0.5", "geheim", [job("a"), job("b", subtask_name="Foo")], time.monotonic() + 60, connect=lambda ip, code: sessions.pop(0)
    )
    assert (results["a"].kind, results["b"].kind) == (UNREACHABLE, FOUND)


def test_list_that_breaks_the_session_is_read_on_a_new_one() -> None:
    files = {"/Benchy.3mf": with_title(None)}
    first, second = FakeFtp(files), FakeFtp(files)

    def names(folder: str) -> list[str]:
        first.broken = True  # die Abschlussantwort der Liste fehlt
        return FakeFtp.names(first, folder)

    first.names = names
    sessions = [first, second]
    results = read_printer("10.0.0.5", "geheim", [job()], time.monotonic() + 60, connect=lambda ip, code: sessions.pop(0))
    assert results["j1"].kind == FOUND
    assert first.closed and first.ranges == []
    assert second.ranges


def test_no_new_job_after_the_deadline() -> None:
    ftp = FakeFtp({"/Benchy.3mf": with_title(None)})
    results = read_printer("10.0.0.5", "geheim", [job()], time.monotonic() - 1, connect=lambda ip, code: ftp)
    assert results == {}
    assert ftp.ranges == []


@pytest.mark.parametrize(
    ("ip", "ok"),
    [
        ("192.168.1.20", True),
        ("10.0.0.5", True),
        ("172.16.4.2", True),
        ("fd12::5", True),
        ("8.8.8.8", False),
        ("127.0.0.1", False),
        ("169.254.1.1", False),
        ("0.0.0.0", False),
        ("drucker.example.com", False),
        ("", False),
    ],
)
def test_only_home_network_addresses(ip: str, ok: bool) -> None:
    assert lan_address(ip) is ok


def test_access_code_never_goes_to_a_public_address() -> None:
    with patch("socket.create_connection") as connection:
        assert reachable("8.8.8.8") is False
        with pytest.raises(OSError):
            connect_printer("8.8.8.8", "geheim")
    connection.assert_not_called()
    assert read_printer("8.8.8.8", "geheim", [job()], time.monotonic() + 60)["j1"].kind == UNREACHABLE


# ── BambuFtps ohne Drucker: nur die Entscheidungen ──
def test_falls_back_to_whole_download_when_printer_refuses_ranges() -> None:
    ftp = BambuFtps(timeout=1)
    calls = []

    def refuse(path, offset, length):
        calls.append(path)
        raise ftplib.error_perm("502 REST not implemented")

    ftp._range = refuse
    ftp._download = lambda path: b"0123456789"
    assert ftp.read_range("/a.3mf", 2, 3) == b"234"
    assert ftp.read_range("/a.3mf", 5, 9) == b"56789"
    assert calls == ["/a.3mf"]


def test_other_ftp_errors_are_not_a_missing_range_support() -> None:
    ftp = BambuFtps(timeout=1)

    def gone(path, offset, length):
        raise ftplib.error_perm("550 no such file")

    ftp._range = gone
    with pytest.raises(ftplib.error_perm):
        ftp.read_range("/a.3mf", 0, 3)
    assert not ftp.broken


def test_mdtm() -> None:
    ftp = BambuFtps(timeout=1)
    ftp.sendcmd = lambda cmd: "213 20261111183000.123"
    assert ftp.mdtm("/a.3mf") == "2026-11-11T18:30:00+00:00"

    def unknown(cmd):
        raise ftplib.error_perm("502 not implemented")

    ftp.sendcmd = unknown
    assert ftp.mdtm("/a.3mf") is None
    ftp.sendcmd = lambda cmd: pytest.fail("fragt nicht noch einmal")
    assert ftp.mdtm("/b.3mf") is None


def test_timeout_breaks_the_session() -> None:
    ftp = BambuFtps(timeout=1)

    def slow(cmd):
        raise TimeoutError

    ftp.sendcmd = slow
    with pytest.raises(TimeoutError):
        ftp.mdtm("/a.3mf")
    assert ftp.broken


# ── keine Abhängigkeit von Home Assistant ──
def test_lokal_does_not_import_home_assistant() -> None:
    folder = Path(__file__).parent.parent / "custom_components" / "spooly" / "lokal"
    for file in folder.glob("*.py"):
        assert "homeassistant" not in file.read_text(), file.name
    # das Paket allein laden, ohne das Elternpaket (das Home Assistant braucht) und mit gesperrtem homeassistant
    code = f"""
import importlib.util, sys
sys.modules["homeassistant"] = None
spec = importlib.util.spec_from_file_location("lokal", r"{folder}/__init__.py", submodule_search_locations=[r"{folder}"])
module = importlib.util.module_from_spec(spec)
sys.modules["lokal"] = module
spec.loader.exec_module(module)
import lokal.bambu_datei, lokal.ftps
"""
    subprocess.run([sys.executable, "-I", "-c", code], check=True)
