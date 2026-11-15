"""Stand eines Bambu-Druckers: Mischen, Ausdünnen, Reihenfolge der Zustände, Start des Drucks. Ohne Netzwerk, mit gestellter Uhr."""

import copy
import hashlib
import json
from pathlib import Path

import pytest

from custom_components.spooly.lokal import bambu_stand
from custom_components.spooly.lokal.bambu_stand import (
    MAX_WARTESCHLANGE,
    TAKT_DRUCK,
    TAKT_RUHE,
    Stand,
    fingerabdruck,
    ohne_adresse,
    zusammenfassung,
)

LOKAL = Path(__file__).parent.parent / "custom_components" / "spooly" / "lokal"
ECHT = Path(__file__).parent / "fixtures" / "bambu_echt"
T0 = 1_800_000_000.0

MODELLE = ["x1c_mehrere_ams.json", "a1.json", "p1p_ohne_ams.json", "h2d.json", "h2c.json", "x2d.json"]
ALTE_WARNUNG = [{"attr": 33620224, "code": 196609}]
INFO = {
    "command": "get_version",
    "module": [
        {"name": "rv1126", "sw_ver": "00.00.28.79"},
        {"name": "ota", "sw_ver": "01.08.02.00", "product_name": "X1 Carbon"},
    ],
}


def echt(name: str) -> dict:
    return json.loads((ECHT / name).read_text())["print"]


class Sender:
    """Stand mit gestellter Uhr, der jede fällige Meldung sofort bestätigt (wie ein erreichbarer Server)."""

    def __init__(self, gesichert: dict | None = None) -> None:
        self.stand = Stand(gesichert)
        self.gesendet: list[tuple[float, dict]] = []

    def block(self, t: float, block: dict) -> None:
        self.stand.nimm(block, T0 + t)
        self.tick(t)

    def tick(self, t: float) -> None:
        while (meldung := self.stand.faellig(T0 + t)) is not None:
            self.gesendet.append((t, meldung))
            self.stand.bestaetigt(meldung, T0 + t)

    def zustaende(self) -> list[str]:
        """Zustand je gesendeter Meldung mit Block, Wiederholungen zusammengefasst."""
        aus: list[str] = []
        for _, m in self.gesendet:
            if m["print"] and (not aus or aus[-1] != m["print"]["gcode_state"]):
                aus.append(m["print"]["gcode_state"])
        return aus


def verlauf(name: str, ausgang: str) -> list[tuple[float, dict]]:
    """Meldungen eines Drucks wie vom Drucker: Stand im Leerlauf, danach nur Deltas, am Ende Rückkehr in den Leerlauf."""
    basis = echt(name)
    m: list[tuple[float, dict]] = []
    voll = copy.deepcopy(basis)
    voll.update(
        gcode_state="IDLE",
        net={"conf": 0, "info": [{"ip": 3232235777, "mask": 4294967040}]},
        ipcam={"ipcam_dev": "1", "rtsp_url": "rtsps://192.168.1.20/streaming/live/1"},
    )
    m.append((0.0, voll))
    m.append((20.0, {"hms": ALTE_WARNUNG}))
    m.append((40.0, {"mc_percent": 0}))
    m.append((60.0, {"gcode_state": "PREPARE", "stg_cur": 2, "subtask_name": "Testdruck", "task_id": "1186081140"}))
    m.append((100.0, {"gcode_state": "RUNNING", "stg_cur": 0, "total_layer_num": 120, "mc_percent": 0}))
    for i in range(1, 60):
        delta: dict = {"mc_percent": i, "mc_remaining_time": 120 - i, "layer_num": i * 2}
        if i == 40:
            delta.update({"gcode_state": "PAUSE", "stg_cur": 16})
        if i == 46:
            delta.update({"gcode_state": "RUNNING", "stg_cur": 0})
        m.append((100.0 + 10 * i, delta))
    if ausgang == "FINISH":
        m.append((710.0, {"gcode_state": "FINISH", "mc_percent": 100, "stg_cur": 255}))
    else:
        m.append((710.0, {"gcode_state": "FAILED", "fail_reason": "50348044", "print_error": 83902478}))
    m.append((800.0, {"mc_percent": 100}))
    m.append((900.0, {"gcode_state": "IDLE"}))
    return m


# ── Fingerabdruck ──
def test_fingerabdruck_datei_liegt_byte_gleich_im_backend() -> None:
    # dieselbe Datei steht im Spooly-Backend (tests/fixtures/ha_bambu_fingerabdruck.json), der Server testet dagegen
    soll = "67f09378eaa91fbe6ab214ee1e53b7073d2993e497c70131ceda89076e1928d7"
    assert hashlib.sha256((LOKAL / "bambu_fingerabdruck.json").read_bytes()).hexdigest() == soll


def test_fehlendes_feld_ist_ein_eigener_wert() -> None:
    assert len({fingerabdruck({}), fingerabdruck({"gcode_state": None}), fingerabdruck({"gcode_state": ""})}) == 3


def test_listenpfade_zaehlen_jedes_element() -> None:
    block = echt("x1c_mehrere_ams.json")
    ohne = fingerabdruck(block)
    assert "ams.ams[3].tray[0].tray_color" in ohne
    andere = copy.deepcopy(block)
    andere["ams"]["ams"][2]["tray"][1]["tray_color"] = "FF00FFFF"
    assert fingerabdruck(andere) != ohne
    weniger = copy.deepcopy(block)
    weniger["ams"]["ams"].pop()
    assert fingerabdruck(weniger) != ohne


def test_verlaufswerte_aendern_den_fingerabdruck_nicht() -> None:
    block = echt("h2d.json")
    abdruck = fingerabdruck(block)
    block.update(mc_percent=44, mc_remaining_time=12, layer_num=9, wifi_signal="-40dBm", net={"x": 1})
    assert fingerabdruck(block) == abdruck
    block["gcode_state"] = "PAUSE"
    assert fingerabdruck(block) != abdruck


# ── Adresse ──
def test_ohne_adresse_laesst_net_und_rtsp_weg_und_den_rest_stehen() -> None:
    block = {"net": {"info": [{"ip": 1}]}, "ipcam": {"rtsp_url": "rtsp://x", "ipcam_dev": "1"}, "gcode_state": "IDLE"}
    kopie = ohne_adresse(block)
    assert kopie == {"ipcam": {"ipcam_dev": "1"}, "gcode_state": "IDLE"}
    assert "net" in block and block["ipcam"]["rtsp_url"] == "rtsp://x"  # das Original bleibt
    assert ohne_adresse({"ipcam": "kaputt"}) == {"ipcam": "kaputt"}


# ── Nachspielen mit echten Meldungen ──
@pytest.mark.parametrize("ausgang", ["FINISH", "FAILED"])
@pytest.mark.parametrize("name", MODELLE)
def test_verlauf_liefert_jeden_zustandswechsel_der_reihe_nach(name: str, ausgang: str) -> None:
    daten = verlauf(name, ausgang)
    s = Sender()
    for t, block in daten:
        s.block(t, block)

    assert s.zustaende() == ["IDLE", "PREPARE", "RUNNING", "PAUSE", "RUNNING", ausgang, "IDLE"]
    assert len(s.gesendet) < len(daten) / 2  # es wurde wirklich ausgedünnt
    mit_block = [m for _, m in s.gesendet if m["print"]]
    # prev_gcode_state ist der Zustand der Meldung davor
    assert [m["prev_gcode_state"] for m in mit_block] == [None] + [m["print"]["gcode_state"] for m in mit_block[:-1]]
    for _, m in s.gesendet:
        assert m["connection"] == "ok" and m["info"] is None
        if m["print"]:
            assert "net" not in m["print"]
            assert "rtsp_url" not in m["print"].get("ipcam", {})
    assert mit_block[0]["print"]["ipcam"] == {"ipcam_dev": "1"}
    # der Start gilt für den ganzen Druck bis zum Ende, davor und danach gibt es keinen
    start = T0 + 60.0
    for m in mit_block:
        z = m["print"]["gcode_state"]
        assert m["started_at"] == (start if z in ("PREPARE", "RUNNING", "PAUSE", ausgang) else None), z
    ende = next(m for m in mit_block if m["print"]["gcode_state"] == ausgang)
    assert ende["prev_gcode_state"] == "RUNNING"
    assert ende["print"]["mc_percent" if ausgang == "FINISH" else "fail_reason"]
    # beim Drucken kam alle 60 s ein ganzer Stand (RUNNING bis zur Pause bei 500 s, Deltas alle 10 s)
    lauf = [t for t, m in s.gesendet if m["print"] and m["print"]["gcode_state"] == "RUNNING" and t < 500]
    assert lauf == [100.0, 160.0, 220.0, 280.0, 340.0, 400.0, 460.0]


def test_alte_warnung_bleibt_im_neuen_druck_draussen() -> None:
    s = Sender()
    for t, block in verlauf("a1.json", "FINISH"):
        s.block(t, block)
    mit_block = [m["print"] for _, m in s.gesendet if m["print"]]
    leerlauf = [p for p in mit_block[:3] if p["gcode_state"] == "IDLE"]
    assert [p.get("hms") for p in leerlauf] == [None, ALTE_WARNUNG]  # erst der Stand, dann die Warnung im Leerlauf
    assert all("hms" not in p for p in mit_block if p["gcode_state"] in ("PREPARE", "RUNNING", "PAUSE"))


def test_nach_dem_ende_geht_der_leerlauf_wieder_in_den_herzschlag() -> None:
    s = Sender()
    for t, block in verlauf("a1.json", "FINISH"):
        s.block(t, block)
    s.tick(900 + TAKT_RUHE)
    assert s.gesendet[-1][1]["print"] is None and s.gesendet[-1][1]["prev_gcode_state"] == "IDLE"


# ── Reihenfolge ──
def test_finish_und_sofort_idle_vor_der_bestaetigung_verliert_das_ende_nicht() -> None:
    st = Stand()
    st.nimm({"gcode_state": "RUNNING", "task_id": "7"}, T0)
    erste = st.faellig(T0)
    st.bestaetigt(erste, T0)
    st.nimm({"gcode_state": "FINISH"}, T0 + 100)
    st.nimm({"gcode_state": "IDLE"}, T0 + 101)  # kein Senden dazwischen

    ende = st.faellig(T0 + 102)
    assert ende["print"]["gcode_state"] == "FINISH" and ende["prev_gcode_state"] == "RUNNING"
    assert ende["started_at"] == T0
    assert st.faellig(T0 + 103) == ende  # unbestätigt: dieselbe Meldung
    st.bestaetigt(ende, T0 + 103)
    leer = st.faellig(T0 + 104)
    assert leer["print"]["gcode_state"] == "IDLE" and leer["prev_gcode_state"] == "FINISH"
    assert leer["started_at"] is None
    st.bestaetigt(leer, T0 + 104)
    assert st.faellig(T0 + 105) is None


def test_zustandswechsel_werden_nie_zusammengefasst() -> None:
    st = Stand()
    for t, z in enumerate(["IDLE", "PREPARE", "RUNNING", "PAUSE", "RUNNING", "FINISH", "IDLE"]):
        st.nimm({"gcode_state": z, "mc_percent": t}, T0 + t)
    gesehen = []
    while (m := st.faellig(T0 + 10)) is not None:
        gesehen.append((m["print"]["gcode_state"], m["print"]["mc_percent"], m["prev_gcode_state"]))
        st.bestaetigt(m, T0 + 10)
    # jede Meldung zeigt den Stand im Moment des Wechsels, nicht den von jetzt
    assert gesehen == [
        ("IDLE", 0, None),
        ("PREPARE", 1, "IDLE"),
        ("RUNNING", 2, "PREPARE"),
        ("PAUSE", 3, "RUNNING"),
        ("RUNNING", 4, "PAUSE"),
        ("FINISH", 5, "RUNNING"),
        ("IDLE", 6, "FINISH"),
    ]


def test_innerhalb_desselben_zustands_zaehlt_der_neueste_stand() -> None:
    st = Stand()
    st.nimm({"gcode_state": "RUNNING", "total_layer_num": 10}, T0)
    st.bestaetigt(st.faellig(T0), T0)
    st.nimm({"total_layer_num": 20}, T0 + 1)
    st.nimm({"total_layer_num": 30}, T0 + 2)
    m = st.faellig(T0 + 3)
    assert m["print"]["total_layer_num"] == 30
    st.bestaetigt(m, T0 + 3)
    assert st.faellig(T0 + 4) is None


def test_warteschlange_ist_begrenzt_und_der_aelteste_fliegt_raus() -> None:
    st = Stand()
    zustaende = ["IDLE"] + ["RUNNING", "PAUSE"] * 30  # 61 Wechsel
    for i, z in enumerate(zustaende):
        st.nimm({"gcode_state": z, "layer_num": i}, T0 + i)
    kopf = st.faellig(T0 + 100)
    assert kopf["print"]["layer_num"] == len(zustaende) - MAX_WARTESCHLANGE
    layer = []
    while (m := st.faellig(T0 + 100)) is not None:
        layer.append(m["print"]["layer_num"])
        st.bestaetigt(m, T0 + 100)
    assert layer == list(range(len(zustaende) - MAX_WARTESCHLANGE, len(zustaende)))
    # die Bestätigung einer längst verdrängten Meldung räumt nichts Falsches ab
    st.nimm({"gcode_state": "RUNNING"}, T0 + 200)
    st.bestaetigt(kopf, T0 + 200)
    assert st.faellig(T0 + 200)["print"]["gcode_state"] == "RUNNING"


# ── Takt ──
def test_takt_im_leerlauf_ist_ein_herzschlag() -> None:
    st = Stand()
    st.nimm(echt("a1.json"), T0)
    erste = st.faellig(T0)
    assert erste["print"]["gcode_state"] == "IDLE"
    st.bestaetigt(erste, T0)
    assert st.faellig(T0 + TAKT_RUHE - 1) is None
    schlag = st.faellig(T0 + TAKT_RUHE)
    assert schlag == {"print": None, "info": None, "prev_gcode_state": "IDLE", "started_at": None, "connection": "ok"}
    assert st.faellig(T0 + TAKT_RUHE + 5) == schlag  # unbestätigt kommt er wieder
    st.bestaetigt(schlag, T0 + TAKT_RUHE)
    assert st.faellig(T0 + 2 * TAKT_RUHE - 1) is None
    assert st.faellig(T0 + 2 * TAKT_RUHE)["print"] is None
    assert st.sichern()["prev"] == "IDLE"  # ein Herzschlag ändert prev nicht


def test_takt_beim_drucken_ist_ein_ganzer_stand() -> None:
    st = Stand()
    st.nimm({**echt("a1.json"), "gcode_state": "RUNNING"}, T0)
    st.bestaetigt(st.faellig(T0), T0)
    for sekunde in (1, 30, TAKT_DRUCK - 1):
        st.nimm({"mc_percent": sekunde}, T0 + sekunde)  # Verlaufswert, kein neuer Fingerabdruck
        assert st.faellig(T0 + sekunde) is None
    voll = st.faellig(T0 + TAKT_DRUCK)
    assert voll["print"]["gcode_state"] == "RUNNING" and voll["print"]["mc_percent"] == TAKT_DRUCK - 1
    assert voll["started_at"] == T0 and voll["prev_gcode_state"] == "RUNNING"
    st.bestaetigt(voll, T0 + TAKT_DRUCK)
    assert st.faellig(T0 + 2 * TAKT_DRUCK - 1) is None
    assert st.faellig(T0 + 2 * TAKT_DRUCK)["print"] is not None


def test_geaenderter_fingerabdruck_geht_sofort_raus() -> None:
    st = Stand()
    st.nimm(echt("x1c_mehrere_ams.json"), T0)
    st.bestaetigt(st.faellig(T0), T0)
    wechsel = copy.deepcopy(echt("x1c_mehrere_ams.json")["ams"])
    wechsel["tray_now"] = "1"
    st.nimm({"ams": wechsel}, T0 + 2)
    assert st.faellig(T0 + 2)["print"]["ams"]["tray_now"] == "1"


def test_ohne_stand_wird_nichts_gesendet() -> None:
    st = Stand()
    assert st.faellig(T0) is None
    st.alles_neu()
    assert st.faellig(T0 + 1000) is None
    st.nimm({"mc_percent": 5}, T0)  # Delta ohne bekannten Zustand
    assert st.faellig(T0 + 1000) is None


def test_unbestaetigte_meldung_kommt_gleich_wieder() -> None:
    st = Stand()
    st.nimm({"gcode_state": "IDLE"}, T0)
    st.bestaetigt(st.faellig(T0), T0)
    st.nimm({"gcode_state": "RUNNING", "mc_percent": 1}, T0 + 50)
    erste = st.faellig(T0 + 50)
    st.nimm({"mc_percent": 2}, T0 + 55)
    assert st.faellig(T0 + 60) == erste  # gleicher Inhalt, gleicher Start
    assert erste["started_at"] == T0 + 50 and erste["print"]["mc_percent"] == 1
    st.bestaetigt(erste, T0 + 60)
    assert st.faellig(T0 + 61) is None  # mc_percent ändert den Fingerabdruck nicht
    assert st.faellig(T0 + 60 + TAKT_DRUCK)["print"]["mc_percent"] == 2  # der nächste Takt hat den neuen Stand


def test_alles_neu_schickt_den_ganzen_stand_ohne_aenderung() -> None:
    st = Stand()
    st.nimm(echt("a1.json"), T0)
    st.bestaetigt(st.faellig(T0), T0)
    assert st.faellig(T0 + 1) is None
    st.alles_neu()
    voll = st.faellig(T0 + 1)
    assert voll["print"]["gcode_state"] == "IDLE"
    assert st.faellig(T0 + 2)["print"] == voll["print"]  # bis es bestätigt ist
    st.bestaetigt(voll, T0 + 2)
    assert st.faellig(T0 + 3) is None


def test_alles_neu_kommt_nach_den_offenen_wechseln() -> None:
    st = Stand()
    st.nimm({"gcode_state": "RUNNING"}, T0)
    st.nimm({"gcode_state": "FINISH"}, T0 + 1)
    st.alles_neu()
    assert st.faellig(T0 + 2)["print"]["gcode_state"] == "RUNNING"


# ── started_at ──
def test_start_live_gesehen_und_nach_dem_ende_weg() -> None:
    s = Sender()
    s.block(0, {"gcode_state": "IDLE"})
    s.block(100, {"gcode_state": "PREPARE", "gcode_start_time": str(int(T0) + 5000)})  # live zählt die eigene Uhr
    s.block(110, {"gcode_state": "RUNNING"})
    s.block(400, {"gcode_state": "FINISH"})
    s.block(410, {"gcode_state": "IDLE"})
    starts = [(m["print"]["gcode_state"], m["started_at"]) for _, m in s.gesendet if m["print"]]
    assert starts == [
        ("IDLE", None),
        ("PREPARE", T0 + 100),
        ("RUNNING", T0 + 100),
        ("FINISH", T0 + 100),
        ("IDLE", None),
    ]
    assert s.stand.sichern() == {"prev": "IDLE", "started_at": None}


def test_wiederholtes_ende_traegt_den_start_bis_es_bestaetigt_ist() -> None:
    st = Stand()
    st.nimm({"gcode_state": "IDLE"}, T0)
    st.bestaetigt(st.faellig(T0), T0)
    st.nimm({"gcode_state": "RUNNING"}, T0 + 10)
    st.bestaetigt(st.faellig(T0 + 10), T0 + 10)
    st.nimm({"gcode_state": "FINISH"}, T0 + 500)
    ersten = st.faellig(T0 + 500)
    for _ in range(3):
        assert st.faellig(T0 + 600)["started_at"] == ersten["started_at"] == T0 + 10
    assert st.sichern()["started_at"] == T0 + 10  # unbestätigt bleibt der Start gesichert
    st.bestaetigt(ersten, T0 + 600)
    assert st.sichern()["started_at"] is None


def test_neuer_druck_vor_dem_bestaetigten_ende_behaelt_seinen_start() -> None:
    st = Stand()
    st.nimm({"gcode_state": "RUNNING"}, T0)
    st.bestaetigt(st.faellig(T0), T0)
    st.nimm({"gcode_state": "FINISH"}, T0 + 100)
    st.nimm({"gcode_state": "RUNNING"}, T0 + 200)
    ende = st.faellig(T0 + 201)
    assert ende["print"]["gcode_state"] == "FINISH" and ende["started_at"] == T0
    st.bestaetigt(ende, T0 + 201)
    neu = st.faellig(T0 + 202)
    assert neu["print"]["gcode_state"] == "RUNNING" and neu["started_at"] == T0 + 200


def test_neustart_mitten_im_druck_behaelt_den_gesicherten_start() -> None:
    gesichert = {"prev": "RUNNING", "started_at": T0 - 3000}
    st = Stand(gesichert)
    assert st.sichern() == gesichert
    st.nimm({"gcode_state": "RUNNING", "mc_percent": 40}, T0)
    m = st.faellig(T0)
    assert m["started_at"] == T0 - 3000 and m["prev_gcode_state"] == "RUNNING"
    st.bestaetigt(m, T0)
    st.nimm({"mc_percent": 41}, T0 + TAKT_DRUCK)
    assert st.faellig(T0 + TAKT_DRUCK)["started_at"] == T0 - 3000


def test_druck_endete_waehrend_der_abwesenheit() -> None:
    st = Stand({"prev": "RUNNING", "started_at": T0 - 3000})
    st.nimm({"gcode_state": "FINISH", "mc_percent": 100}, T0)
    m = st.faellig(T0)
    assert m["print"]["gcode_state"] == "FINISH"
    assert m["prev_gcode_state"] == "RUNNING" and m["started_at"] == T0 - 3000
    assert st.faellig(T0 + 5) == m  # auch die Wiederholung
    st.bestaetigt(m, T0 + 5)
    assert st.sichern() == {"prev": "FINISH", "started_at": None}
    st.nimm({"hms": ALTE_WARNUNG}, T0 + 10)
    assert st.faellig(T0 + 10)["started_at"] is None


def test_erster_block_im_leerlauf_ohne_laufenden_druck_hat_keinen_start() -> None:
    st = Stand({"prev": "FINISH", "started_at": T0 - 9000})
    st.nimm({"gcode_state": "IDLE", "gcode_start_time": str(int(T0) - 100)}, T0)
    assert st.faellig(T0)["started_at"] is None
    assert st.sichern()["started_at"] is None


def test_start_des_druckers_gewinnt_nur_mehr_als_600_s_nach_dem_gesicherten() -> None:
    gesichert = T0 - 5000

    def start(zeit) -> float | None:
        st = Stand({"prev": "RUNNING", "started_at": gesichert})
        st.nimm({"gcode_state": "RUNNING", "gcode_start_time": zeit}, T0)
        return st.faellig(T0)["started_at"]

    assert start(int(gesichert) + 601) == gesichert + 601
    assert start(str(int(gesichert) + 4000)) == gesichert + 4000  # auch als Ziffern-Text
    assert start(int(gesichert) + 600) == gesichert
    assert start(int(gesichert) + 100) == gesichert
    assert start(int(gesichert) - 4000) == gesichert  # früher gilt nie
    assert start(None) == gesichert


def test_start_des_druckers_ohne_gesicherten_wert() -> None:
    def start(zeit) -> float:
        st = Stand()
        st.nimm({"gcode_state": "RUNNING", "gcode_start_time": zeit}, T0)
        return st.faellig(T0)["started_at"]

    assert start(int(T0) - 3600) == T0 - 3600
    assert start(str(int(T0) - 3600)) == T0 - 3600
    assert start(int(T0) + 300) == T0 + 300  # Uhren gehen etwas nach


@pytest.mark.parametrize(
    "zeit",
    [0, -5, "0", "-5", "abc", "12.5", "", None, True, [1], {}, float("nan"), float("inf"), 10**30, int(T0) + 301,
     int(T0) - 7 * 24 * 3600 - 10, "١٢٣", 10**400, "9" * 5000],
)
def test_unplausibler_start_des_druckers_zaehlt_nicht(zeit) -> None:
    st = Stand()
    st.nimm({"gcode_state": "RUNNING", "gcode_start_time": zeit}, T0)
    assert st.faellig(T0)["started_at"] == T0
    gesichert = Stand({"prev": "RUNNING", "started_at": T0 - 100})
    gesichert.nimm({"gcode_state": "RUNNING", "gcode_start_time": zeit}, T0)
    assert gesichert.faellig(T0)["started_at"] == T0 - 100


def test_gesicherte_werte_mit_falschem_typ_werden_ignoriert() -> None:
    st = Stand({"prev": 5, "started_at": "gestern"})
    assert st.sichern() == {"prev": None, "started_at": None}
    assert Stand("kaputt").sichern() == {"prev": None, "started_at": None}


# ── HMS ──
def test_hms_wird_beim_druckstart_verworfen_und_neue_bleiben() -> None:
    s = Sender()
    s.block(0, {"gcode_state": "IDLE", "hms": ALTE_WARNUNG})
    s.block(10, {"gcode_state": "RUNNING"})
    s.block(20, {"hms": [{"attr": 1, "code": 2}]})  # frische Warnung im Druck
    s.block(30, {"mc_percent": 3})
    s.block(40, {"gcode_state": "FINISH"})
    s.block(50, {"gcode_state": "RUNNING", "hms": [{"attr": 9, "code": 9}]})  # neuer Druck bringt eigene mit
    hms = [m["print"].get("hms") for _, m in s.gesendet if m["print"]]
    assert hms == [ALTE_WARNUNG, None, [{"attr": 1, "code": 2}], [{"attr": 1, "code": 2}], [{"attr": 9, "code": 9}]]


def test_hms_im_ersten_block_mit_druck_bleibt_wenn_er_hms_mitbringt() -> None:
    st = Stand()
    st.nimm({"gcode_state": "RUNNING", "hms": ALTE_WARNUNG}, T0)
    assert st.faellig(T0)["print"]["hms"] == ALTE_WARNUNG


# ── Zusammenfassung ──
def test_zusammenfassung_x1c_mit_mehreren_ams() -> None:
    assert zusammenfassung(echt("x1c_mehrere_ams.json"), INFO) == {
        "modell": "X1 Carbon",
        "firmware": "01.08.02.00",
        "zustand": "FINISH",
        "ams": 4,
        "plaetze": 13,
    }


def test_zusammenfassung_ohne_ams_und_ohne_info() -> None:
    assert zusammenfassung(echt("p1p_ohne_ams.json"), None) == {
        "modell": None,
        "firmware": None,
        "zustand": "FINISH",
        "ams": 0,
        "plaetze": 0,
    }
    assert zusammenfassung(echt("a1.json"), {})["plaetze"] == 4


@pytest.mark.parametrize(
    ("block", "info"),
    [
        (None, None),
        ({}, {"module": "x"}),
        ({"ams": "x", "gcode_state": 5}, {"module": [1, None, {"name": "ota", "sw_ver": 5, "product_name": ["x"]}]}),
        ({"ams": {"ams": "x"}}, ["info"]),
        ({"ams": {"ams": [None, 3, {"tray": "x"}, {"tray": [1, 2]}]}}, {"module": [{"name": "ota"}]}),
    ],
)
def test_zusammenfassung_mit_kaputten_eingaben_wirft_nicht(block, info) -> None:
    z = zusammenfassung(block, info)
    assert z["modell"] is None and z["firmware"] is None and z["zustand"] is None
    assert isinstance(z["ams"], int) and isinstance(z["plaetze"], int)


def test_zusammenfassung_kuerzt_auf_die_grenzen_des_servers() -> None:
    info = {"module": [{"name": "ota", "sw_ver": "1" * 80, "product_name": "  " + "X" * 80}]}
    z = zusammenfassung({"ams": {"ams": [None, {"tray": [1, 2]}]}}, info)
    assert len(z["firmware"]) == 40 and len(z["modell"]) == 40 and z["modell"].startswith("X")
    assert (z["ams"], z["plaetze"]) == (1, 2)


# ── Aufbau ──
def test_stand_kennt_weder_uhr_noch_netzwerk() -> None:
    quelle = (LOKAL / "bambu_stand.py").read_text()
    for verboten in ("import time", "import socket", "import ssl", "from time", "datetime", "homeassistant"):
        assert verboten not in quelle, verboten
    assert bambu_stand.IM_DRUCK == ("PREPARE", "SLICING", "RUNNING", "PAUSE")
    assert (TAKT_DRUCK, TAKT_RUHE) == (60, 120)
