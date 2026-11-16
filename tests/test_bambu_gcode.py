"""G-Code-Auswertung: Gramm je Filament bis zur Abbruch-Schicht."""

import pytest

from custom_components.spooly.lokal.bambu_gcode import gramm_bis_schicht, gramm_je_mm_aus

# 1 mm Filament = 0,01 g bei Filament 1, 0,02 g bei Filament 2
JE_MM = {1: 0.01, 2: 0.02}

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


def rechne(text: str, schicht: int, absolut: bool = False, je_mm=JE_MM) -> dict[int, float]:
    zeilen = text.splitlines()
    if absolut:
        zeilen = [z.replace("M83", "M82", 1) for z in zeilen]
    return {k: round(v, 4) for k, v in gramm_bis_schicht(zeilen, schicht, je_mm).items()}


def test_abbruch_in_schicht_2_nur_filament_1() -> None:
    # Startcode 20 + (2 - 1 + 3) + 4 = 28 mm
    assert rechne(GCODE, 2) == {1: 0.28}


def test_abbruch_in_schicht_3_mit_spuelmenge() -> None:
    # Filament 2: Spülung 10 + Schicht 3 mit 5 = 15 mm
    assert rechne(GCODE, 3) == {1: 0.28, 2: 0.30}


def test_schicht_0_ist_nur_der_startcode() -> None:
    assert rechne(GCODE, 0) == {1: 0.2}


def test_nach_dem_ende_ist_die_gesamtsumme() -> None:
    # T255 entlädt: die 100 mm danach gehören zu keinem Filament
    assert rechne(GCODE, 99) == {1: 0.28, 2: 0.42}
    assert rechne(GCODE, 4) == {1: 0.28, 2: 0.42}


def test_liest_nicht_ueber_die_naechste_schicht_hinaus() -> None:
    def zeilen():
        yield from GCODE.splitlines()[:11]  # bis M73 L1 samt Zeile danach
        yield "M73 L2"
        raise AssertionError("zu weit gelesen")

    assert gramm_bis_schicht(zeilen(), 1, JE_MM) == pytest.approx({1: 0.22})


def test_absolute_extrusion_gibt_dasselbe() -> None:
    absolut = """\
M82
T0
G92 E0
G1 E5
M73 L1
G1 E8
G92 E0
G1 E2
G1 E1
M73 L2
G1 E50
"""
    # 5 + 3 + 2 - 1 = 9 mm, G92 setzt den Bezug neu
    assert rechne(absolut, 1) == {1: 0.09}
    assert rechne(absolut, 1, je_mm={1: 1.0}) == {1: 9.0}


def test_relativ_und_absolut_gleich() -> None:
    relativ = "M83\nT0\nG1 E5\nG1 E-2\nG1 E4\n"
    absolut = "M82\nT0\nG1 E5\nG1 E3\nG1 E7\n"
    assert rechne(relativ, 1) == rechne(absolut, 1) == {1: 0.07}


def test_negative_summe_wird_null() -> None:
    assert rechne("M83\nT0\nG1 E-3\n", 1) == {1: 0.0}


def test_ohne_werkzeug_wird_nichts_gebucht() -> None:
    assert rechne("M83\nG1 E5\nT255\nG1 E5\n", 1) == {}


def test_werkzeug_ohne_gramm_je_mm_fehlt() -> None:
    assert rechne("M83\nT2\nG1 E5\nT0\nG1 E5\n", 1) == {1: 0.05}


def test_kaputte_zeilen_werden_uebersprungen() -> None:
    text = "M83\nT0\nG1 Ex\nG1 E\nG1 E nan\nG1 Einf\nM73 Lx\nM73\nT\nTx\nT99\nG1 E5\n\n;;;\n"
    # T99 ist kein Werkzeug: Förderung danach zählt nicht
    assert rechne(text, 1) == {}
    assert rechne(text.replace("T99\n", ""), 1) == {1: 0.05}


def test_kommentare_und_gross_klein() -> None:
    assert rechne("m83\nt0\ng1 e5 ; M73 L9\n; T1\nG1 E1 ; T1\n", 1) == {1: 0.06}


def test_gramm_je_mm_aus_slice_info() -> None:
    info = """<config>
  <plate>
    <metadata key="index" value="1"/>
    <filament id="1" used_m="5,00" used_g="10.0"/>
    <filament id="2" used_m="0" used_g="3.0"/>
    <filament id="3" used_m="2.0" used_g="x"/>
  </plate>
</config>"""
    assert gramm_je_mm_aus(info, 1) == {1: pytest.approx(0.002), 3: 0.0}


def test_gramm_je_mm_waehlt_die_platte() -> None:
    def plate(i: int, used_m: str) -> str:
        return f'<plate><metadata key="index" value="{i}"/><filament id="1" used_m="{used_m}" used_g="10"/></plate>'

    info = f"<config>{plate(1, '1')}{plate(2, '2')}</config>"
    assert gramm_je_mm_aus(info, 2) == {1: pytest.approx(0.005)}
    assert gramm_je_mm_aus(info, 3) == {}
    assert gramm_je_mm_aus("kaputt", 1) == {}
