"""Klipper: aus den Antworten von Moonraker wird genau der Body, den Spooly erwartet."""

import json
from pathlib import Path

import pytest

from custom_components.spooly.lokal.klipper_stand import (
    abfrage_stand,
    art,
    info_felder,
    klipper_stand,
    modell,
    offene_drucke,
    zaehle_extruder,
)
from custom_components.spooly.lokal.moonraker import entpacke

VERTRAG = json.loads((Path(__file__).parent / "fixtures" / "ha_klipper_vertrag.json").read_text(encoding="utf-8"))
FAELLE = list(VERTRAG["faelle"].items())


@pytest.mark.parametrize(("name", "fall"), FAELLE, ids=[n for n, _ in FAELLE])
def test_state_body_matches_contract(name: str, fall: dict) -> None:
    m = fall["moonraker"]
    body = klipper_stand(
        entpacke(m["printer_info"]),
        entpacke(m["objects_list"]),
        entpacke(m["objects_query"]),
        offene_drucke(entpacke(m["history_list"]))[:10],
        {datei: entpacke(meta) for datei, meta in m["file_metadata"].items()},
    )
    assert body == fall["state"]
    assert "record" not in body and "raw" not in body


@pytest.mark.parametrize(("name", "fall"), FAELLE, ids=[n for n, _ in FAELLE])
def test_registration_carries_hostname_and_firmware(name: str, fall: dict) -> None:
    hostname, firmware = info_felder(entpacke(fall["moonraker"]["printer_info"]))
    assert (hostname, firmware) == (fall["anmelden"]["hostname"], fall["anmelden"]["firmware"])
    assert fall["anmelden"]["key"].strip("0123456789abcdef") == ""


def test_hostname_that_is_an_address_is_dropped() -> None:
    assert info_felder({"hostname": "192.168.1.60", "software_version": "v1"}) == (None, "v1")
    assert info_felder({"hostname": "fe80::1", "software_version": ""}) == (None, None)
    assert info_felder({"hostname": "voron", "software_version": "v1"}) == ("voron", "v1")
    assert info_felder(None) == (None, None)


@pytest.mark.parametrize(
    ("hostname", "firmware", "erwartet"),
    [
        ("snapmaker-u1", None, "Snapmaker U1"),
        (None, "v1 Snapmaker", "Snapmaker U1"),
        ("k2-plus", None, "Creality"),
        ("voron-2-4", "v0.11.0", "Klipper"),
        (None, None, "Klipper"),
    ],
)
def test_model_is_guessed_like_the_server(hostname: str | None, firmware: str | None, erwartet: str) -> None:
    assert modell(hostname, firmware) == erwartet
    assert art("u1") == "snapmaker_u1"


def test_tool_count() -> None:
    assert zaehle_extruder({"objects": ["extruder", "extruder1", "extruder_stepper x", "heater_bed"]}) == 2
    assert zaehle_extruder({"objects": ["heater_bed"]}) is None
    assert zaehle_extruder({"objects": [f"extruder{i}" for i in range(30)]}) == 16
    assert zaehle_extruder(None) is None


def test_open_prints_skip_running_and_reported_oldest_first() -> None:
    def job(n: int, status: str = "completed") -> dict:
        return {"job_id": str(n), "status": status, "start_time": 100 - n}

    verlauf = {"jobs": [job(1), job(2, "in_progress"), job(3), job(4, "cancelled"), {"status": "completed"}, "kaputt"]}
    assert [j["job_id"] for j in offene_drucke(verlauf)] == ["4", "3", "1"]
    assert [j["job_id"] for j in offene_drucke(verlauf, {"3"})] == ["4", "1"]
    assert offene_drucke(None) == [] and offene_drucke({"jobs": "x"}) == []


def test_unreadable_query_gives_nothing() -> None:
    assert abfrage_stand(None) == {}
    assert abfrage_stand({"status": {"print_stats": {"state": ""}}}) == {}


def test_map_table_only_goes_with_the_state() -> None:
    cfg = {"print_task_config": {"filament_type": ["PLA"], "extruder_map_table": [0, 1]}}
    assert "map_table" not in abfrage_stand({"status": cfg})
    stand = abfrage_stand({"status": {**cfg, "print_stats": {"state": "standby"}}})
    assert stand["map_table"] == [0, 1] and stand["printer_state"] == "standby"
    # eine Tabelle mit einem Kopf ab 16 ist keine
    kaputt = {"print_task_config": {"filament_type": ["PLA"], "extruder_map_table": [0, 16]}, "print_stats": {"state": "standby"}}
    assert "map_table" not in abfrage_stand({"status": kaputt})


def test_remaining_time_without_estimate_needs_one_percent() -> None:
    def stand(fortschritt: float) -> dict:
        status = {
            "print_stats": {"state": "printing", "print_duration": 600},
            "virtual_sdcard": {"progress": fortschritt},
        }
        return abfrage_stand({"status": status})["live"]

    assert "remain_minutes" not in stand(0.005)
    assert stand(0.5)["remain_minutes"] == 10.0
