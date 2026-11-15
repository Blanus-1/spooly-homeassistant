"""Das Verfolgen eines Drucks und der Body für Spooly, ohne Home Assistant und ohne Netzwerk."""

import json
from pathlib import Path

import pytest

from custom_components.spooly.lokal.prusa_stand import (
    bau_job,
    datei_pfad,
    kennung,
    mit_datei,
    mitschnitt,
    prusa_stand,
    schritt,
)

VERTRAG = json.loads((Path(__file__).parent / "fixtures" / "ha_prusa_vertrag.json").read_text(encoding="utf-8"))
FAELLE = list(VERTRAG["faelle"].items())
LOKAL = Path(__file__).parents[1] / "custom_components" / "spooly" / "lokal"


def status(zustand: str, nummer: int | None = 7, zeit: int = 600, **job) -> dict:
    s: dict = {"printer": {"state": zustand}}
    if nummer is not None:
        s["job"] = {"id": nummer, "progress": 10.0, "time_remaining": 600, "time_printing": zeit, **job}
    return s


def job(zustand: str = "PRINTING", nummer: int = 7, zeit: int = 600, **extra) -> dict:
    return {
        "id": nummer,
        "state": zustand,
        "progress": 10.0,
        "time_remaining": 600,
        "time_printing": zeit,
        "file": {"name": "TEIL~1.BGC", "display_name": "Teil.bgcode", "path": "/usb"},
        **extra,
    }


def beobachte(laufend, zustand: str, nummer: int | None = 7, zeit: int = 600, jetzt: int = 1000, mit_job: bool = True):
    j = job(zustand, nummer, zeit) if mit_job and nummer is not None else None
    return schritt(laufend, status(zustand, nummer, zeit), j, jetzt)


def begonnen(zeit: int = 600, jetzt: int = 1000) -> dict:
    laufend, fertig = beobachte(None, "PRINTING", 7, zeit, jetzt)
    assert fertig == [] and laufend is not None
    return laufend


def verfolge(fall: dict) -> tuple[list[dict], dict | None, list[dict]]:
    """Alle Beobachtungen eines Falls der Vertragsdatei, wie die Integration sie abarbeitet: ein Body je Beobachtung."""
    p, integration = fall["prusalink"], fall["integration"]
    laufend, offen, bodies = None, [], []
    for b in p["beobachtungen"]:
        laufend, fertig = schritt(laufend, b["status"], b["job"], b["gesehen_um"])
        if laufend is not None and not laufend["geholt"]:
            laufend = mit_datei(laufend, p["datei"])
        offen = offen + fertig
        bodies.append(prusa_stand(b["status"], b["job"], p["version"]["firmware"], integration["werkzeuge"], offen))
    return bodies, laufend, offen


# Die Vertragsdatei


@pytest.mark.parametrize("name,fall", FAELLE)
def test_observations_give_the_bodies_of_the_contract(name: str, fall: dict) -> None:
    bodies, laufend, _ = verfolge(fall)
    assert bodies[0] == fall["state_laufend"]
    assert bodies[-1] == fall["state"]
    assert laufend is None


@pytest.mark.parametrize("name,fall", FAELLE)
def test_registration_fields_of_the_contract(name: str, fall: dict) -> None:
    p = fall["prusalink"]
    hostname, firmware = kennung(p["info"], p["version"])
    assert (hostname, firmware) == (fall["anmelden"]["hostname"], fall["anmelden"]["firmware"])


@pytest.mark.parametrize("name,fall", FAELLE)
def test_no_measurement_no_heads_no_color(name: str, fall: dict) -> None:
    bodies, _, offen = verfolge(fall)
    for body in bodies:
        assert "heads_state" not in body and "map_table" not in body
    for j in offen:
        assert "filament_used_mm" not in j and "kopf_tabelle" not in j and "filament_colors" not in j["metadata"]
    # nichts aus dem Drucker, was Spooly nicht bekommen soll
    text = json.dumps(bodies) + json.dumps(fall["anmelden"])
    assert fall["prusalink"]["info"]["serial"] not in text


# Beginn


def test_printing_with_a_job_number_begins_a_print() -> None:
    laufend, fertig = beobachte(None, "PRINTING", 7, zeit=600, jetzt=1000)
    assert fertig == []
    assert laufend == {
        "job_id": "7",
        "start": 400,
        "datei": "Teil.bgcode",
        "dauer": 600,
        "zustand": "PRINTING",
        "geholt": False,
        "gramm": None,
        "typen": None,
    }


def test_paused_with_a_job_number_begins_a_print() -> None:
    laufend, _ = beobachte(None, "PAUSED", 7, zeit=50, jetzt=100)
    assert laufend["job_id"] == "7" and laufend["start"] == 50 and laufend["zustand"] == "PAUSED"


def test_the_job_number_comes_from_the_status_when_the_job_is_missing() -> None:
    laufend, _ = beobachte(None, "PRINTING", 9, mit_job=False)
    assert laufend["job_id"] == "9" and laufend["datei"] is None


@pytest.mark.parametrize("zustand", ["IDLE", "READY", "BUSY", "ATTENTION", "FINISHED", "STOPPED", "ERROR"])
def test_other_states_never_begin_a_print(zustand: str) -> None:
    assert beobachte(None, zustand, 7) == (None, [])


def test_printing_without_any_job_number_begins_nothing() -> None:
    assert beobachte(None, "PRINTING", None) == (None, [])


def test_unknown_state_changes_nothing() -> None:
    laufend = begonnen()
    assert schritt(laufend, {"printer": {"state": "SCHLAEFT"}}, None, 2000) == (laufend, [])
    assert schritt(laufend, None, None, 2000) == (laufend, [])
    assert schritt(laufend, {"printer": {"state": ["PRINTING"]}}, {"state": {}}, 2000) == (laufend, [])


# Läuft und Pause


def test_running_and_pause_send_no_print_and_keep_the_start() -> None:
    laufend = begonnen(zeit=600, jetzt=1000)
    for zustand, zeit, jetzt in (("PRINTING", 630, 1030), ("PAUSED", 700, 1100), ("PRINTING", 900, 5000)):
        neu, fertig = beobachte(laufend, zustand, 7, zeit, jetzt)
        assert fertig == []
        # der Start wird nie neu gerechnet, auch nicht, wenn die Zeit der Sicht weit weg ist
        assert neu["start"] == 400 and neu["dauer"] == zeit and neu["zustand"] == zustand
        laufend = neu


@pytest.mark.parametrize("zustand", ["BUSY", "ATTENTION"])
def test_short_states_in_the_middle_of_a_print_end_nothing(zustand: str) -> None:
    laufend = begonnen()
    # ohne Job, mit derselben Nummer und mit einer anderen: der Druck läuft weiter
    for nummer, mit_job in ((None, False), (7, True), (8, True)):
        neu, fertig = beobachte(laufend, zustand, nummer, 700, mit_job=mit_job)
        assert fertig == []
        assert neu is not None and neu["job_id"] == "7"


# Ende


@pytest.mark.parametrize(
    ("zustand", "erwartet"), [("FINISHED", "completed"), ("STOPPED", "cancelled"), ("ERROR", "error")]
)
def test_end_in_all_three_forms(zustand: str, erwartet: str) -> None:
    laufend = mit_datei(begonnen(zeit=600, jetzt=1000), {"meta": {"filament used [g]": 12.5, "filament_type": "PLA"}})
    neu, fertig = beobachte(laufend, zustand, 7, zeit=1800, jetzt=2800)
    assert neu is None
    assert fertig == [
        {
            "job_id": "7",
            "filename": "Teil.bgcode",
            "status": erwartet,
            # print_duration ist das letzte time_printing, das Ende der Start plus Dauer
            "start_time": 400,
            "end_time": 2200,
            "print_duration": 1800,
            "metadata": {"filament_type": "PLA", "filament_weight_total_g": 12.5},
            "raw_gcode_metadata": {
                "filament_type": "PLA",
                "filament_weight": "12.50",
                "filament_weight_total": 12.5,
            },
        }
    ]


def test_the_state_of_the_job_decides_when_the_printer_shows_something_else() -> None:
    laufend = begonnen()
    status_busy = status("BUSY", 7, 900)
    neu, fertig = schritt(laufend, status_busy, job("FINISHED", 7, 900), 2000)
    assert neu is None and [j["status"] for j in fertig] == ["completed"]


def test_an_end_state_without_a_number_belongs_to_the_print_we_saw() -> None:
    laufend = begonnen()
    neu, fertig = schritt(laufend, {"printer": {"state": "FINISHED"}}, None, 2000)
    assert neu is None and [j["status"] for j in fertig] == ["completed"]


def test_a_finished_print_is_not_found_again() -> None:
    laufend = begonnen()
    neu, fertig = beobachte(laufend, "FINISHED", 7, 1800)
    assert neu is None and len(fertig) == 1
    # der Drucker zeigt das Ende weiter an: kein neuer Druck, kein zweiter Eintrag
    assert beobachte(neu, "FINISHED", 7, 1800) == (None, [])


# Verschwunden


@pytest.mark.parametrize("zustand", ["IDLE", "READY"])
def test_a_print_that_vanishes_is_interrupted(zustand: str) -> None:
    laufend = mit_datei(begonnen(zeit=600, jetzt=1000), {"meta": {"filament used [g]": 3.0}})
    laufend, _ = beobachte(laufend, "PRINTING", 7, 900, 1300)
    neu, fertig = beobachte(laufend, zustand, None, mit_job=False)
    assert neu is None
    [j] = fertig
    # die letzte Sicht gilt: Dauer 900, Ende Start plus Dauer
    assert (j["status"], j["print_duration"], j["start_time"], j["end_time"]) == ("interrupted", 900, 400, 1300)
    assert j["metadata"] == {"filament_weight_total_g": 3.0}


def test_another_job_number_interrupts_the_old_print_and_begins_the_new_one() -> None:
    laufend = begonnen(zeit=600, jetzt=1000)
    neu, fertig = schritt(laufend, status("PRINTING", 8, 20), job("PRINTING", 8, 20), 5000)
    assert [(j["job_id"], j["status"]) for j in fertig] == [("7", "interrupted")]
    assert neu["job_id"] == "8" and neu["start"] == 4980 and neu["geholt"] is False


def test_another_job_in_an_end_state_interrupts_the_old_print_and_tracks_nothing() -> None:
    laufend = begonnen()
    neu, fertig = schritt(laufend, status("FINISHED", 8, 20), job("FINISHED", 8, 20), 5000)
    assert [j["status"] for j in fertig] == ["interrupted"] and neu is None


# Neustart von Home Assistant


def aus_dem_store(laufend: dict) -> dict:
    return json.loads(json.dumps(laufend))


def test_restart_with_the_end_still_shown_ends_normally() -> None:
    laufend = mit_datei(begonnen(zeit=600, jetzt=1000), {"meta": {"filament used [g]": 3.0}})
    laufend = aus_dem_store(laufend)
    # lange danach: Start bleibt, wie er war
    neu, fertig = beobachte(laufend, "FINISHED", 7, zeit=3000, jetzt=90000)
    assert neu is None
    [j] = fertig
    assert (j["status"], j["start_time"], j["end_time"], j["print_duration"]) == ("completed", 400, 3400, 3000)


def test_restart_with_a_stopped_print_ends_cancelled() -> None:
    neu, fertig = beobachte(aus_dem_store(begonnen()), "STOPPED", 7, zeit=1000)
    assert neu is None and [j["status"] for j in fertig] == ["cancelled"]


def test_restart_when_the_print_is_gone_is_interrupted() -> None:
    neu, fertig = beobachte(aus_dem_store(begonnen()), "IDLE", None, mit_job=False)
    assert neu is None and [j["status"] for j in fertig] == ["interrupted"]


def test_restart_with_the_print_still_running_goes_on() -> None:
    laufend = aus_dem_store(begonnen())
    neu, fertig = beobachte(laufend, "PRINTING", 7, zeit=5000, jetzt=99999)
    assert fertig == [] and neu["start"] == 400 and neu["dauer"] == 5000


def test_a_damaged_store_entry_is_dropped() -> None:
    assert beobachte({"job_id": 7}, "IDLE", None, mit_job=False) == (None, [])
    laufend, fertig = beobachte({"kaputt": True}, "PRINTING", 7, zeit=10, jetzt=100)
    assert fertig == [] and laufend["start"] == 90


# Datei-Info


def test_file_info_gives_grams_and_materials_per_tool() -> None:
    info = VERTRAG["faelle"]["xl_drei_werkzeuge"]["prusalink"]["datei"]
    neu = mit_datei(begonnen(), info)
    assert neu["geholt"] is True and neu["gramm"] == [12.4, 6.25, 0.0, 31.1, 0.0]
    assert neu["typen"] == ["PLA", "PETG", "PLA", "PLA", "PLA"]
    # die Datei bringt den Namen mit, wenn der Job keinen hatte
    ohne_name = {**begonnen(), "datei": None}
    assert mit_datei(ohne_name, info)["datei"] == info["display_name"]


def test_without_per_tool_lists_the_totals_count() -> None:
    meta = {"filament used [g]": 14.2, "filament_type": "PETG"}
    neu = mit_datei(begonnen(), {"meta": meta})
    assert (neu["gramm"], neu["typen"]) == ([14.2], ["PETG"])


def test_a_broken_per_tool_list_falls_back_to_the_totals() -> None:
    meta = {
        "filament used [g] per tool": [1.0, "viel", None],
        "filament used [g]": 9.0,
        "filament_type per tool": ["PLA", ""],
        "filament_type": "ABS",
    }
    neu = mit_datei(begonnen(), {"meta": meta})
    assert (neu["gramm"], neu["typen"]) == ([9.0], ["ABS"])


def test_negative_or_missing_grams_give_none() -> None:
    assert mit_datei(begonnen(), {"meta": {"filament used [g]": -3}})["gramm"] is None
    assert mit_datei(begonnen(), {"meta": {"filament_type": "PLA"}})["gramm"] is None


@pytest.mark.parametrize("info", [None, {}, {"meta": None}, "kaputt", {"meta": {"filament used [g] per tool": 5}}])
def test_missing_file_info_sends_the_print_without_grams(info) -> None:
    neu = mit_datei(begonnen(), info)
    assert neu["geholt"] is True and neu["gramm"] is None and neu["typen"] is None
    j = bau_job(neu, "completed")
    assert "metadata" not in j and "raw_gcode_metadata" not in j and "filament_used_mm" not in j


def test_grams_without_a_material_still_go_out() -> None:
    j = bau_job(mit_datei(begonnen(), {"meta": {"filament used [g]": 4.0}}), "completed")
    assert j["metadata"] == {"filament_weight_total_g": 4.0}
    assert j["raw_gcode_metadata"] == {"filament_weight": "4.00", "filament_weight_total": 4.0}


def test_the_file_path_is_built_from_the_job() -> None:
    assert datei_pfad(job()) == "/api/v1/files/usb/TEIL~1.BGC"
    assert datei_pfad({"file": {"name": "Ein Teil.gcode", "path": "/usb/Ordner/"}}) == "/api/v1/files/usb/Ordner/Ein%20Teil.gcode"
    assert datei_pfad(None) is None and datei_pfad({"file": {"name": "x"}}) is None


def test_a_missing_file_name_gets_a_placeholder() -> None:
    laufend, _ = schritt(None, status("PRINTING", 7), None, 100)
    assert bau_job(laufend, "interrupted")["filename"] == "Unbekannt"


# Body


def test_body_of_an_idle_printer_has_no_jobs_and_no_file() -> None:
    body = prusa_stand({"printer": {"state": "IDLE"}}, None, "6.1.3", 1, [])
    assert body == {"live": {"state": "standby"}, "printer_state": "standby", "tool_count": 1, "firmware": "6.1.3"}


@pytest.mark.parametrize(
    ("zustand", "live"),
    [
        ("PRINTING", "printing"),
        ("PAUSED", "paused"),
        ("ATTENTION", "paused"),
        ("IDLE", "standby"),
        ("BUSY", "standby"),
        ("READY", "standby"),
        ("FINISHED", "complete"),
        ("STOPPED", "cancelled"),
        ("ERROR", "error"),
    ],
)
def test_states_map_like_the_contract(zustand: str, live: str) -> None:
    body = prusa_stand(status(zustand), None, None, 2, [])
    assert body["printer_state"] == live and body["live"]["state"] == live and "firmware" not in body


def test_unknown_state_leaves_out_state_and_live() -> None:
    assert prusa_stand({"printer": {"state": "?"}}, None, None, 1, []) == {"tool_count": 1}


def test_live_takes_the_job_before_the_status() -> None:
    s = status("PRINTING", 7, zeit=100)
    body = prusa_stand(s, {"time_printing": 200, "progress": 50.5, "time_remaining": 90}, None, 1, [])
    assert body["live"] == {"state": "printing", "print_duration": 200, "progress": 50.5, "remain_minutes": 1.5}


def test_hostname_that_is_an_address_never_goes_out() -> None:
    assert kennung({"hostname": "192.168.1.5"}, {"firmware": "6.1.3"}) == (None, "6.1.3")
    assert kennung(None, None) == (None, None)


def test_recording_drops_serial_hostname_name_location_and_port() -> None:
    p = VERTRAG["faelle"]["xl_drei_werkzeuge"]["prusalink"]
    roh = mitschnitt(p["info"], p["version"], p["beobachtungen"][0]["status"], p["beobachtungen"][0]["job"], p["datei"])
    assert set(roh) == {"info", "version", "status", "job", "datei"}
    assert not {"serial", "hostname", "name", "location", "port"} & set(roh["info"])
    assert roh["info"]["nozzle_diameter"] == 0.4
    text = json.dumps(roh)
    for geheim in (p["info"]["serial"], p["info"]["hostname"], p["info"]["location"]):
        assert geheim not in text
    # das Original bleibt, wie es war
    assert p["info"]["serial"]
    assert mitschnitt(None, None, None, None, None) == {}


# lokal/ kennt Home Assistant nicht


@pytest.mark.parametrize("datei", ["prusa_stand.py", "prusalink.py"])
def test_new_modules_do_not_import_home_assistant(datei: str) -> None:
    assert "homeassistant" not in (LOKAL / datei).read_text(encoding="utf-8")


def test_the_contract_is_what_the_server_has() -> None:
    # die Kopie der Vertragsdatei trägt die Regeln im Wortlaut, nach denen oben gerechnet wird
    assert {"jobs", "metadata", "zuordnung", "tool_count", "live", "firmware"} <= set(VERTRAG["regeln"])
