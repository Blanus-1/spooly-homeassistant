"""G-Code-Auswertung: Anteil je Filament, der bis zur Abbruch-Schicht gefördert ist."""

import pytest

from custom_components.spooly.lokal.bambu_gcode import anteil_bis_schicht, filamente

# Filament 1: Startcode 20 zählt nicht; Schicht 1 (2 - 1 + 3) + Schicht 2 (4) = 8 mm
# Filament 2: Spülung 10 + Schicht 3 (5) + Schicht 4 (6) = 21 mm; nach T255 zählt nichts
GCODE = """\
; HEADER_BLOCK_START
M83
M620 S0A
T0
M621 S0A
; FLUSH_START
G1 E20 F300
; FLUSH_END
; layer num/total_layer_count: 1/4
M73 L1
G1 X10 Y10 E2 F1800
G1 E-1 F1800 ; Rückzug
G1 X20 E3
; layer num/total_layer_count: 2/4
M73 L2
M73 P50 R3
G1 X30 E4
; layer num/total_layer_count: 3/4
M73 L3
G92 E0
M620 S1A
T1
M621 S1A
; FLUSH_START
G1 E10 F300
; FLUSH_END
G2 X5 Y5 I1 J1 E5
; layer num/total_layer_count: 4/4
M73 L4
G1 X1 E6
T255
M73 L5
G1 E100
"""


def rechne(text: str, schicht: int, absolut: bool = False) -> dict[int, float]:
    zeilen = text.splitlines()
    if absolut:
        zeilen = [z.replace("M83", "M82", 1) for z in zeilen]
    return {k: round(v, 4) for k, v in anteil_bis_schicht(zeilen, schicht).items()}


def test_abbruch_in_schicht_2_nur_filament_1() -> None:
    assert rechne(GCODE, 2) == {1: 1.0, 2: 0.0}


def test_abbruch_in_schicht_3_mit_spuelmenge() -> None:
    assert rechne(GCODE, 3) == {1: 1.0, 2: round(15 / 21, 4)}


def test_startcode_zaehlt_nicht() -> None:
    """Kalibrieren und Reinigen vor Schicht 1 plant der Slicer nicht ein (echte X1C-Datei: 30 % zu viel)."""
    assert rechne(GCODE, 0) == {1: 0.0, 2: 0.0}
    assert rechne(GCODE, 1) == {1: 0.5, 2: 0.0}


def test_nach_dem_ende_ist_alles() -> None:
    assert rechne(GCODE, 99) == rechne(GCODE, 4) == {1: 1.0, 2: 1.0}


def test_t1000_im_startcode_ist_kein_farbwechsel() -> None:
    """Echte X1C-Datei 16.11.2026: nach T0 schaltet T1000 nur den Düsen-Bezug um; vorher zählte nichts bis T1."""
    text = "M83\nM620 S0A\nT0\nM621 S0A\nG1 E5\nT1000\nT1100\nT1000\nG1 E5\nM73 L1\nG1 E10\nM73 L2\nG1 E10\n"
    assert rechne(text, 1) == {1: 0.5}


def test_absolute_extrusion_mit_g92() -> None:
    absolut = "M82\nT0\nG92 E0\nG1 E5\nM73 L1\nG1 E8\nG92 E0\nG1 E2\nG1 E1\nM73 L2\nG1 E50\n"
    # ohne Startcode (5): Schicht 1 = 3 + 2 - 1 = 4 mm, danach + 49 = 53 mm
    assert rechne(absolut, 1) == {1: round(4 / 53, 4)}


def test_relativ_und_absolut_gleich() -> None:
    assert rechne(GCODE, 3) == rechne(GCODE, 3, absolut=False)
    relativ = "M83\nT0\nM73 L1\nG1 E5\nM73 L2\nG1 E-2\nG1 E7\n"
    absolut = "M82\nT0\nM73 L1\nG1 E5\nM73 L2\nG1 E3\nG1 E10\n"
    assert rechne(relativ, 1) == rechne(absolut, 1) == {1: 0.5}


def test_ohne_werkzeug_wird_nichts_gezaehlt() -> None:
    assert rechne("M83\nM73 L1\nG1 E5\nT255\nG1 E5\n", 1) == {}


def test_kaputte_zeilen_werden_uebersprungen() -> None:
    text = "M83\nT0\nM73 L1\nG1 Ex\nG1 E\nG1 E nan\nG1 Einf\nM73 Lx\nM73\nT\nTx\nG1 E5\nM73 L2\nG1 E5\n\n;;;\n"
    assert rechne(text, 1) == {1: 0.5}


def test_kommentare_und_gross_klein() -> None:
    assert rechne("m83\nt0\nm73 l1\ng1 e5 ; M73 L9\n; T1\nG1 E1 ; T1\nm73 l2\ng1 e6\n", 1) == {1: 0.5}


def test_filamente_der_platte() -> None:
    def plate(i: int, used_g: str) -> str:
        return f'<plate><metadata key="index" value="{i}"/><filament id="1" used_m="1" used_g="{used_g}"/></plate>'

    info = f"<config>{plate(1, '2,5')}{plate(2, '7')}</config>"
    assert filamente(info, 1) == {1: (pytest.approx(2.5), 1.0)}
    assert filamente(info, 2) == {1: (7.0, 1.0)}
    assert filamente(info, 3) == {}
    assert filamente("kaputt", 1) == {}
