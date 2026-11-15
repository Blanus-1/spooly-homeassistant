"""Creality: aus den Antworten des Druckers wird genau der Body, den Spooly erwartet, und gelesen wird nur lesend."""

import asyncio
from collections import deque
import json
from pathlib import Path
from types import SimpleNamespace

import aiohttp
import pytest

from custom_components.spooly.lokal import creality_ws
from custom_components.spooly.lokal.creality_stand import (
    als_job,
    creality_stand,
    finde,
    kennung_von,
    kopf_tabelle,
    lies,
    lies_boxen,
    mitschnitt,
    modellname,
    offene_drucke,
    zustand_von,
)
from custom_components.spooly.lokal.creality_ws import ERLAUBT, einmal_lesen
from custom_components.spooly.lokal.moonraker import KeineDaten, NichtErreichbar

VERTRAG = json.loads((Path(__file__).parent / "fixtures" / "ha_creality_vertrag.json").read_text(encoding="utf-8"))
FAELLE = list(VERTRAG["faelle"].items())
K2 = VERTRAG["faelle"]["k2_plus_zwei_cfs"]
HOST = "192.168.1.70"


# Lesen und Wandeln nach der Vertragsdatei


@pytest.mark.parametrize(("name", "fall"), FAELLE, ids=[n for n, _ in FAELLE])
def test_reading_gives_the_contract(name: str, fall: dict) -> None:
    assert lies(fall["ws"]) == fall["gelesen"]


@pytest.mark.parametrize(("name", "fall"), FAELLE, ids=[n for n, _ in FAELLE])
def test_state_body_matches_contract(name: str, fall: dict) -> None:
    gelesen = fall["gelesen"]
    body = creality_stand(gelesen, zustand_von(fall["ws"]["kennung"]), offene_drucke(gelesen)[:10])
    # Creality meldet keine Firmware: im Body fehlt sie, im Vertrag steht null
    assert body == {k: v for k, v in fall["state"].items() if v is not None}
    assert "record" not in body and "raw" not in body


@pytest.mark.parametrize(("name", "fall"), FAELLE, ids=[n for n, _ in FAELLE])
def test_registration_carries_hostname_and_model(name: str, fall: dict) -> None:
    assert fall["anmelden"]["hostname"] == fall["gelesen"]["hostname"]
    assert modellname(fall["gelesen"]) == fall["anmelden"]["model"]
    assert fall["anmelden"]["key"].strip("0123456789abcdef") == ""


def test_model_name_comes_from_the_hostname_else_the_code() -> None:
    assert modellname({"hostname": "K2Pro-Matze", "model": "F012"}) == "K2 Pro"
    assert modellname({"hostname": "K2-82A4", "model": "F021"}) == "K2"
    assert modellname({"hostname": "K1Max-Keller", "model": None}) == "K1 Max"
    assert modellname({"hostname": "Werkstatt", "model": "F012"}) == "F012"
    assert modellname({"hostname": None, "model": None}) is None


def test_identity_falls_back_to_device_serial() -> None:
    meldungen = [{"deviceSn": "SN-1"}, {"hostname": " i7 ", "model": "F9"}, "kein objekt", {"deviceName": ""}]
    assert kennung_von(meldungen) == {"deviceName": "SN-1", "hostname": "i7", "model": "F9"}
    assert kennung_von(None) == {"deviceName": None, "hostname": None, "model": None}


def test_find_key_like_the_app() -> None:
    assert finde({"a": [{"b": None}, {"b": {"c": 1}}]}, "b") == {"c": 1}
    assert finde({"a": 1}, "x") is None and finde(None, "x") is None


def test_state_only_from_known_values_and_the_latest_message() -> None:
    assert zustand_von([{"state": 1}]) == "printing"
    assert zustand_von([{"state": 1}, {"nozzleTemp": "20"}, {"state": 0}]) == "standby"
    assert zustand_von([{"state": 0}, {"state": 1.0}]) == "printing"
    # unbekannte Werte lassen den Zustand weg, auch wenn davor ein bekannter stand
    assert zustand_von([{"state": 1}, {"state": 5}]) is None
    assert zustand_von([{"hostname": "x"}]) is None and zustand_von("kaputt") is None


def test_unknown_state_leaves_state_and_live_out() -> None:
    body = creality_stand(K2["gelesen"], None, [])
    assert "printer_state" not in body and "live" not in body and body["jobs"] == []


def test_state_values_that_are_no_numbers_are_unknown() -> None:
    for wert in (True, "1", None, [1]):
        assert zustand_von([{"state": wert}]) is None


# Drucke


def eintrag(n: int, start: int, fertig: bool = True, zeit: int = 0, mm: float = 0) -> dict:
    return {
        "id": str(n),
        "filename": f"{n}.gcode",
        "starttime": start,
        "usagetime": zeit,
        "usagematerial": mm,
        "printfinish": fertig,
        "ismulticolor": False,
    }


def test_open_prints_are_the_finished_ones_oldest_first() -> None:
    verlauf = [eintrag(1, 300), eintrag(2, 200, False, 50, 10.0), eintrag(3, 400, False), eintrag(4, 100, True)]
    gelesen = {"history": verlauf}
    assert [h["id"] for h in offene_drucke(gelesen)] == ["4", "2", "1"]
    assert [h["id"] for h in offene_drucke(gelesen, {"2", "4"})] == ["1"]


def test_the_running_print_is_not_sent_while_printing() -> None:
    # der neueste Eintrag ohne Ende ist der laufende, auch wenn er schon etwas verbraucht hat
    gelesen = {"history": [eintrag(1, 100), eintrag(2, 200, False, 30, 5.0)]}
    assert [h["id"] for h in offene_drucke(gelesen, laeuft=True)] == ["1"]
    assert [h["id"] for h in offene_drucke(gelesen, laeuft=False)] == ["1", "2"]


def test_cancelled_print_without_file_goes_without_metadata_and_table() -> None:
    job = als_job(eintrag(2, 200, False, 50, 10.0), None, True)
    assert job["status"] == "cancelled" and job["end_time"] == 250 and job["filament_used_mm"] == 10.0
    assert not {"metadata", "raw_gcode_metadata", "kopf_tabelle"} & set(job)


def test_head_table_ignores_unusable_places() -> None:
    datei = {"material": "PLA;PLA;PLA", "match": "T1A=T2B R1A=T1A T1B= T0A=T1A T1D=T1A kaputt"}
    assert kopf_tabelle(datei) == [5, None, None]
    assert kopf_tabelle({"material": "", "match": ""}) == [None]


def test_weights_that_are_no_numbers_leave_the_total_out() -> None:
    datei = {"name": "a", "material": "PLA", "farben": "", "gramm": "", "match": ""}
    job = als_job(eintrag(1, 100), datei, False)
    assert job["metadata"] == {"filament_type": "PLA"} and job["raw_gcode_metadata"]["filament_weight"] == ""


def test_colors_are_normalised_like_the_app() -> None:
    boxen = lies_boxen(
        {"boxsInfo": {"materialBoxs": [{"id": 1, "materials": [
            {"id": 0, "type": "PLA", "color": "#0ffffff", "percent": 50},
            {"id": 1, "type": "PLA", "color": "#ABCDEF", "percent": True},
            {"id": 2, "type": "PLA", "color": "kaputt"},
            "kein objekt",
        ]}, {"id": 2}]}}
    )
    plaetze = boxen[0]["plaetze"]
    assert [p["color"] for p in plaetze] == ["#ffffff", "#abcdef", None]
    assert [p["percent"] for p in plaetze] == [50, None, None] and len(boxen) == 1


def test_empty_slot_is_exist_false_and_never_null() -> None:
    body = creality_stand(K2["gelesen"], "standby", [])
    assert body["heads_state"][5] == {"exist": False} and None not in body["heads_state"]
    assert not any({"official", "sku"} & set(kopf) for kopf in body["heads_state"])


def test_recording_keeps_only_known_status_fields_and_the_sent_prints() -> None:
    roh = json.loads(json.dumps(K2["ws"]))
    roh["kennung"].append({"hostname": HOST})
    roh["kennung"].append({"ipAddress": HOST, "wifi": "geheim", "state": 1})
    roh["verlauf"]["historyList"][1]["thumbnail"] = "daten"
    offene = [h for h in K2["gelesen"]["history"] if h["id"] == "52"]
    raw = mitschnitt(roh, offene)
    assert raw["kennung"][-2:] == [{}, {"state": 1}]
    assert HOST not in json.dumps(raw) and "geheim" not in json.dumps(raw)
    assert [h["id"] for h in raw["history"]] == [52] and "thumbnail" not in raw["history"][0]
    assert [f["name"] for f in raw["files"]] == ["Vase_4farbig.stl_PLA_3h12m5s.gcode"]
    assert len(raw["cfs"]) == 3


# Der Leser am WebSocket


class FakeWs:
    """Die Gegenstelle: sagt zuerst, was der Drucker von selbst sagt, und antwortet auf die Abfragen."""

    def __init__(self, ws: dict, ende: str = "stumm") -> None:
        self.gesendet: list[str] = []
        self.eingang = deque(json.dumps(m) for m in ws.get("kennung", []))
        self.antworten = {"reqHistory": ws.get("verlauf"), "reqGcodeFile": ws.get("dateien"), "boxsInfo": ws.get("cfs")}
        self.ende = ende
        self.geschlossen = False

    async def send_str(self, text: str) -> None:
        self.gesendet.append(text)
        if text != "ok":
            antwort = self.antworten.get(next(iter(json.loads(text)["params"])))
            if antwort is not None:
                self.eingang.append(json.dumps(antwort))

    async def receive(self, timeout: float | None = None):
        if self.eingang:
            return SimpleNamespace(type=aiohttp.WSMsgType.TEXT, data=self.eingang.popleft())
        if self.ende == "zu":
            return SimpleNamespace(type=aiohttp.WSMsgType.CLOSE, data=None)
        await asyncio.sleep(min(timeout or 0, 0.01))
        raise asyncio.TimeoutError

    async def close(self) -> None:
        self.geschlossen = True


class FakeSession:
    def __init__(self, ws: FakeWs | None = None, exc: Exception | None = None, haengt: bool = False) -> None:
        self.ws, self.exc, self.haengt, self.url = ws, exc, haengt, None

    async def ws_connect(self, url: str, **kwargs):
        self.url = url
        if self.haengt:
            await asyncio.sleep(5)
        if self.exc:
            raise self.exc
        return self.ws


async def test_reader_asks_only_what_the_app_asks_and_answers_the_heartbeat() -> None:
    ws = FakeWs(K2["ws"])
    sitzung = FakeSession(ws)
    roh = await einmal_lesen(sitzung, HOST, 9999)
    assert roh == K2["ws"]
    assert ws.gesendet == [
        "ok",
        '{"method":"get","params":{"reqHistory":1}}',
        '{"method":"get","params":{"reqGcodeFile":1}}',
        '{"method":"get","params":{"boxsInfo":1}}',
    ]
    assert set(ws.gesendet) <= ERLAUBT and ws.geschlossen
    assert sitzung.url == f"ws://{HOST}:9999/"
    assert lies(roh) == K2["gelesen"]


async def test_reader_brackets_ipv6_addresses() -> None:
    sitzung = FakeSession(FakeWs(K2["ws"]))
    await einmal_lesen(sitzung, "fe80::1", 9999)
    assert sitzung.url == "ws://[fe80::1]:9999/"


async def test_reader_cannot_send_anything_else() -> None:
    with pytest.raises(ValueError):
        await creality_ws._Sitzung(FakeWs({})).senden('{"method":"set","params":{"fan":1}}')


async def test_unreachable_never_names_the_address(monkeypatch: pytest.MonkeyPatch) -> None:
    for sitzung in (FakeSession(exc=aiohttp.ClientError(f"{HOST} weg")), FakeSession(exc=OSError(f"{HOST} weg"))):
        with pytest.raises(NichtErreichbar) as err:
            await einmal_lesen(sitzung, HOST)
        assert HOST not in str(err.value)
    monkeypatch.setattr(creality_ws, "VERBINDEN", 0.05)
    with pytest.raises(NichtErreichbar):
        await einmal_lesen(FakeSession(haengt=True), HOST)


async def test_silent_peer_is_no_creality(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(creality_ws, "LAUSCHEN", 0.05)
    monkeypatch.setattr(creality_ws, "ANTWORT", 0.05)
    with pytest.raises(KeineDaten):
        await einmal_lesen(FakeSession(FakeWs({})), HOST)


async def test_missing_answers_stay_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(creality_ws, "ANTWORT", 0.05)
    roh = await einmal_lesen(FakeSession(FakeWs({"kennung": K2["ws"]["kennung"], "cfs": K2["ws"]["cfs"]})), HOST)
    assert roh["verlauf"] is None and roh["dateien"] is None and roh["cfs"] == K2["ws"]["cfs"]


async def test_closing_peer_ends_the_reading_with_what_is_there() -> None:
    ws = FakeWs({"kennung": K2["ws"]["kennung"]}, ende="zu")
    roh = await einmal_lesen(FakeSession(ws), HOST)
    assert roh["kennung"] == K2["ws"]["kennung"] and roh["verlauf"] is None and roh["cfs"] is None
    # nach dem Schließen wird nichts mehr gefragt
    assert ws.gesendet == ["ok", '{"method":"get","params":{"reqHistory":1}}']
