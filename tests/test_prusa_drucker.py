"""Prusa-Drucker: Anmelden, Stand und Drucke an Spooly, den Druck selbst verfolgen, Neustart, Ablehnungen, Fehler."""

import asyncio
from datetime import UTC, datetime, timedelta
import json
from pathlib import Path
from typing import Any

import aiohttp
import pytest

from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.spooly.config_flow import key_id
from custom_components.spooly.const import DOMAIN

from .common import KEY, PRUSA_HOST, PRUSA_KEY as K, FakePrusaLink, FakeSpooly, entry_data, prusa_sub
from .test_drucker import conn, device, sub_id, tick
from .test_klipper_drucker import speicher
from .test_repairs import issue_of

VERTRAG = json.loads((Path(__file__).parent / "fixtures" / "ha_prusa_vertrag.json").read_text(encoding="utf-8"))
XL = VERTRAG["faelle"]["xl_drei_werkzeuge"]
# die Zeit der ersten Sicht des XL und die der zweiten, wie die Vertragsdatei sie nennt
ERSTE = XL["prusalink"]["beobachtungen"][0]["gesehen_um"]
LETZTE = XL["prusalink"]["beobachtungen"][-1]["gesehen_um"]


@pytest.fixture(autouse=True)
def clock(freezer):
    freezer.move_to(datetime.fromtimestamp(ERSTE, UTC))


@pytest.fixture
def link(aioclient_mock: AiohttpClientMocker) -> FakePrusaLink:
    """PrusaLink ist eine Attrappe, echtes Netzwerk gibt es nicht. Standard ist der XL mit dem Druck, der gerade beginnt."""
    return FakePrusaLink(aioclient_mock, XL)


async def setup(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, subs: list | None = None, **fake_attrs: Any):
    fake = FakeSpooly(aioclient_mock)
    for name, value in fake_attrs.items():
        setattr(fake, name, value)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=entry_data(),
        unique_id=key_id(KEY),
        subentries_data=[prusa_sub()] if subs is None else subs,
        options={"local_bambu": False},
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, fake


def bodies(fake: FakeSpooly, key: str = K) -> list[dict[str, Any]]:
    return fake.prusa_states.get(key, [])


def ids(liste: list[dict[str, Any]]) -> list[list[str]]:
    return [[j["job_id"] for j in b.get("jobs", [])] for b in liste]


def sub_fuer(fall: dict[str, Any]):
    return prusa_sub(
        fall["anmelden"]["key"],
        fall["anmelden"]["name"],
        model=fall["integration"]["model"],
        tools=fall["integration"]["werkzeuge"],
    )


def stelle(link: FakePrusaLink, i: int, nummer: int | None = None) -> None:
    """Die i-te Beobachtung gilt, auf Wunsch mit einer anderen Job-Nummer."""
    link.zeige(i)
    if nummer is not None:
        link.status["job"]["id"] = link.job["id"] = nummer


async def bis_zum_ende(hass: HomeAssistant, freezer, link: FakePrusaLink) -> None:
    link.zeige(len(link.beobachtungen) - 1)
    await tick(hass, freezer, LETZTE - ERSTE)


# Start, Stand und Drucke


@pytest.mark.parametrize("name", list(VERTRAG["faelle"]))
async def test_start_registers_with_the_model_and_sends_the_first_state(
    hass: HomeAssistant, aioclient_mock, freezer, name: str
) -> None:
    fall = VERTRAG["faelle"][name]
    freezer.move_to(datetime.fromtimestamp(fall["prusalink"]["beobachtungen"][0]["gesehen_um"], UTC))
    fake_link = FakePrusaLink(aioclient_mock, fall)
    entry, fake = await setup(hass, aioclient_mock, subs=[sub_fuer(fall)])
    key = fall["anmelden"]["key"]
    assert fake.prusa_registered == [fall["anmelden"]]
    assert bodies(fake, key) == [fall["state_laufend"]]
    assert conn(hass, entry, key).state == "reading"
    # Anmelden und der erste Stand brauchen je eine Abfrage, die Datei-Info kommt einmal dazu
    datei = fake_link.datei["name"]
    assert fake_link.paths == [
        "/api/version",
        "/api/v1/info",
        "/api/v1/status",
        "/api/v1/job",
        f"/api/v1/files/usb/{datei}",
    ]
    assert fake.klipper_registered == [] and fake.creality_registered == [] and fake.registered == []


async def test_sensor_and_device(hass: HomeAssistant, aioclient_mock, link: FakePrusaLink) -> None:
    entry, _ = await setup(hass, aioclient_mock)
    assert conn(hass, entry, K).state == "reading"
    dev = device(hass, entry, f"{entry.entry_id}_lan_{K}")
    assert (dev.name, dev.manufacturer, dev.model, dev.sw_version) == ("XL Werkstatt", "Prusa", "Prusa XL", "6.1.3-6417")
    assert dev.via_device_id == device(hass, entry, entry.entry_id).id


async def test_model_of_the_entry_shows_before_the_first_reading(
    hass: HomeAssistant, aioclient_mock, link: FakePrusaLink
) -> None:
    link.exc = aiohttp.ClientConnectionError("weg")
    entry, _ = await setup(hass, aioclient_mock, subs=[prusa_sub(model="Prusa MK4S")])
    assert conn(hass, entry, K).state == "unreachable"
    dev = device(hass, entry, f"{entry.entry_id}_lan_{K}")
    assert (dev.manufacturer, dev.model) == ("Prusa", "Prusa MK4S")


@pytest.mark.parametrize("name", list(VERTRAG["faelle"]))
async def test_a_print_from_start_to_end_goes_out_exactly_once(
    hass: HomeAssistant, aioclient_mock, freezer, name: str
) -> None:
    fall = VERTRAG["faelle"][name]
    erste, letzte = fall["prusalink"]["beobachtungen"][0], fall["prusalink"]["beobachtungen"][-1]
    freezer.move_to(datetime.fromtimestamp(erste["gesehen_um"], UTC))
    fake_link = FakePrusaLink(aioclient_mock, fall)
    entry, fake = await setup(hass, aioclient_mock, subs=[sub_fuer(fall)])
    key = fall["anmelden"]["key"]

    fake_link.zeige(len(fall["prusalink"]["beobachtungen"]) - 1)
    await tick(hass, freezer, letzte["gesehen_um"] - erste["gesehen_um"])
    # der Body der Vertragsdatei, mit dem Druck
    assert bodies(fake, key) == [fall["state_laufend"], fall["state"]]
    for _ in range(3):
        await tick(hass, freezer, 300)
    assert len(bodies(fake, key)) == 5
    assert ids(bodies(fake, key)) == [[], [fall["state"]["jobs"][0]["job_id"]], [], [], []]
    # die Datei-Info kam einmal
    assert fake_link.dateien == 1


async def test_state_goes_out_on_change_and_by_the_clock(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    assert len(bodies(fake)) == 1
    # beim Drucken alle 60 s, dazwischen nur der 30-s-Takt der Abfrage
    await tick(hass, freezer)
    assert len(bodies(fake)) == 1
    await tick(hass, freezer)
    assert len(bodies(fake)) == 2
    # Pause: ein Zustandswechsel geht sofort raus, ohne Druck
    link.status["printer"]["state"] = link.job["state"] = "PAUSED"
    await tick(hass, freezer)
    assert len(bodies(fake)) == 3
    assert bodies(fake)[-1]["printer_state"] == "paused" and "jobs" not in bodies(fake)[-1]
    # derselbe Druck mit demselben Start
    assert speicher_laufend(hass, entry)["start"] == 1793605800


def speicher_laufend(hass: HomeAssistant, entry) -> dict[str, Any] | None:
    return entry.runtime_data.lan.drucker[sub_id(entry)]._eintrag["laufend"]


async def test_idle_printer_sends_every_five_minutes(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    link.frei()
    entry, fake = await setup(hass, aioclient_mock)
    assert len(bodies(fake)) == 1 and bodies(fake)[0]["printer_state"] == "standby"
    for _ in range(9):
        await tick(hass, freezer)
    assert len(bodies(fake)) == 1
    await tick(hass, freezer)
    assert len(bodies(fake)) == 2
    # Zustandswechsel gehen sofort raus
    stelle(link, 0)
    await tick(hass, freezer)
    assert len(bodies(fake)) == 3 and bodies(fake)[-1]["printer_state"] == "printing"
    # den Druck, der schon läuft, merkt sich die Integration auch ohne den Anfang
    assert speicher_laufend(hass, entry)["job_id"] == "77"


async def test_file_info_is_fetched_once_per_print(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    for _ in range(4):
        await tick(hass, freezer)
    assert link.dateien == 1
    # ein anderer Druck holt die Datei-Info noch einmal
    stelle(link, 0, 78)
    await tick(hass, freezer)
    assert link.dateien == 2
    await tick(hass, freezer)
    assert link.dateien == 2


async def test_file_info_waits_until_the_job_names_its_file(
    hass: HomeAssistant, aioclient_mock, link, freezer
) -> None:
    # beim ersten Takt kennt /job die Datei nicht: noch keine Frage, das Gramm kommt später
    link.job["file"] = None
    entry, fake = await setup(hass, aioclient_mock)
    assert link.dateien == 0
    stelle(link, 0)
    await tick(hass, freezer)
    assert link.dateien == 1
    assert speicher_laufend(hass, entry)["gramm"] == [12.4, 6.25, 0.0, 31.1, 0.0]


async def test_unknown_file_goes_out_without_grams_once(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    link.datei["name"] = "ANDERE~1.BGC"
    entry, fake = await setup(hass, aioclient_mock)
    assert link.dateien == 1
    await tick(hass, freezer)
    await tick(hass, freezer)
    # die Antwort 404 zählt als geholt: keine zweite Frage
    assert link.dateien == 1
    await bis_zum_ende(hass, freezer, link)
    [job] = bodies(fake)[-1]["jobs"]
    assert job["status"] == "completed" and "metadata" not in job and "raw_gcode_metadata" not in job


# Neustart von Home Assistant


async def test_the_running_print_survives_a_restart(
    hass: HomeAssistant, aioclient_mock, link, freezer, hass_storage
) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    laufend = speicher(hass_storage, entry)["printers"][f"prusa:{K}"]["laufend"]
    assert laufend["job_id"] == "77" and laufend["start"] == 1793605800
    assert laufend["gramm"] == [12.4, 6.25, 0.0, 31.1, 0.0] and laufend["geholt"] is True

    await hass.config_entries.async_unload(entry.entry_id)
    # lange danach: der Drucker zeigt das Ende noch an
    link.zeige(1)
    freezer.tick(timedelta(seconds=LETZTE - ERSTE + 40000))
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # Start und Gramm kommen aus dem Store, die Datei-Info wird nicht noch einmal geholt
    assert bodies(fake)[-1] == XL["state"]
    assert link.dateien == 1


async def test_restart_with_the_print_gone_is_interrupted(
    hass: HomeAssistant, aioclient_mock, link, freezer, hass_storage
) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    await hass.config_entries.async_unload(entry.entry_id)
    link.frei("READY")
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    [job] = bodies(fake)[-1]["jobs"]
    assert (job["job_id"], job["status"], job["start_time"]) == ("77", "interrupted", 1793605800)
    # Spooly hat ihn angenommen: nichts bleibt im Store
    gespeichert = speicher(hass_storage, entry)["printers"][f"prusa:{K}"]
    assert gespeichert["laufend"] is None and gespeichert["offen"] == []


async def test_restart_while_the_print_is_still_running_goes_on(
    hass: HomeAssistant, aioclient_mock, link, freezer
) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert ids(bodies(fake)) == [[], []]
    assert speicher_laufend(hass, entry)["start"] == 1793605800
    await bis_zum_ende(hass, freezer, link)
    assert bodies(fake)[-1] == XL["state"]


# Spooly lehnt ab


@pytest.mark.parametrize("fehler", [(500, "boom", {}), (422, "invalid_input", {}), (503, "busy", {})])
async def test_a_rejected_print_stays_open_and_goes_out_later(
    hass: HomeAssistant, aioclient_mock, link, freezer, hass_storage, fehler: tuple
) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    fake.state_error = fehler
    await bis_zum_ende(hass, freezer, link)
    assert ids(bodies(fake)) == [[], ["77"]]
    # der Druck liegt im Store, bis Spooly ihn annimmt
    assert [j["job_id"] for j in speicher(hass_storage, entry)["printers"][f"prusa:{K}"]["offen"]] == ["77"]

    fake.state_error = None
    await tick(hass, freezer, 400)
    assert ids(bodies(fake)) == [[], ["77"], ["77"]]
    assert bodies(fake)[-1] == XL["state"]
    assert speicher(hass_storage, entry)["printers"][f"prusa:{K}"]["offen"] == []
    await tick(hass, freezer, 300)
    assert ids(bodies(fake))[-1] == []


async def test_reading_goes_on_while_sending_waits(hass: HomeAssistant, aioclient_mock, link, freezer, hass_storage) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(429, "rate_limited", {"Retry-After": "120"}))
    fake.state_error = None
    # mitten in der Pause endet der Druck: er wird gesehen, aber noch nicht gesendet
    link.zeige(1)
    await tick(hass, freezer, 40)
    assert len(bodies(fake)) == 1
    assert [j["job_id"] for j in speicher(hass_storage, entry)["printers"][f"prusa:{K}"]["offen"]] == ["77"]
    await tick(hass, freezer, 90)
    assert len(bodies(fake)) == 2 and bodies(fake)[-1]["jobs"][0]["status"] == "completed"
    assert bodies(fake)[-1]["jobs"][0]["start_time"] == 1793605800


async def test_more_than_ten_open_prints_go_in_chunks(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(500, "boom", {}))
    # zwölf Drucke, während Spooly nichts annimmt, dazu der erste, der unterbrochen wird
    for nummer in range(100, 112):
        stelle(link, 0, nummer)
        await tick(hass, freezer)
        stelle(link, 1, nummer)
        await tick(hass, freezer)
    vorher = len(bodies(fake))
    fake.state_error = None
    await tick(hass, freezer, 400)
    await tick(hass, freezer)
    await tick(hass, freezer)
    gesendet = ids(bodies(fake)[vorher:])
    # der älteste zuerst, keiner fehlt, höchstens zehn je Stand
    alle = ["77"] + [str(n) for n in range(100, 112)]
    assert gesendet[:2] == [alle[:10], alle[10:]]
    assert sum(gesendet, []) == alle


# Zustände


@pytest.mark.parametrize("fehler", [aiohttp.ClientConnectionError(f"kein Weg zu {PRUSA_HOST}"), asyncio.TimeoutError()])
async def test_unreachable_sends_nothing_and_keeps_the_print(
    hass: HomeAssistant, aioclient_mock, link, freezer, caplog: pytest.LogCaptureFixture, fehler: Exception
) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    assert len(bodies(fake)) == 1
    link.exc = fehler
    await tick(hass, freezer, 300)
    assert conn(hass, entry, K).state == "unreachable"
    assert len(bodies(fake)) == 1
    assert speicher_laufend(hass, entry)["job_id"] == "77"

    # derselbe Druck, inzwischen fertig: ganz normal beendet, mit dem Start von früher
    link.exc = None
    link.zeige(1)
    await tick(hass, freezer, 60)
    assert conn(hass, entry, K).state == "reading"
    assert bodies(fake)[-1] == XL["state"]
    assert PRUSA_HOST not in caplog.text


async def test_unreachable_at_the_start_registers_nothing(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    link.exc = aiohttp.ClientConnectionError("weg")
    entry, fake = await setup(hass, aioclient_mock)
    assert conn(hass, entry, K).state == "unreachable"
    assert fake.prusa_registered == [] and fake.prusa_states == {}
    link.exc = None
    await tick(hass, freezer)
    assert conn(hass, entry, K).state == "reading"
    assert len(fake.prusa_registered) == 1 and len(bodies(fake)) == 1


async def test_an_answer_not_like_prusalink_counts_as_unreachable(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    link.status = {"irgendwas": 1}
    await tick(hass, freezer, 300)
    assert conn(hass, entry, K).state == "unreachable" and len(bodies(fake)) == 1
    assert speicher_laufend(hass, entry)["job_id"] == "77"


@pytest.mark.parametrize("status", [401, 403])
async def test_wrong_login_stops_reading(hass: HomeAssistant, aioclient_mock, link, freezer, status: int) -> None:
    link.http = status
    entry, fake = await setup(hass, aioclient_mock)
    assert conn(hass, entry, K).state == "wrong_key"
    assert fake.prusa_registered == [] and fake.prusa_states == {}
    gefragt = len(link.paths)
    await tick(hass, freezer, 300)
    assert len(link.paths) == gefragt


async def test_login_rejected_later_keeps_the_print(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    link.http = 401
    await tick(hass, freezer, 300)
    assert conn(hass, entry, K).state == "wrong_key"
    assert speicher_laufend(hass, entry)["job_id"] == "77"


async def test_removed_in_spooly_stops_everything(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(404, "not_found", {}))
    assert conn(hass, entry, K).state == "removed"
    assert issue_of(hass, sub_id(entry)) is not None
    fake.state_error = None
    await tick(hass, freezer, 300)
    assert len(bodies(fake)) == 1


@pytest.mark.parametrize(
    ("error", "reason"),
    [((409, "bridge_active"), "bridge_active"), ((409, "cloud_active"), "cloud_active"),
     ((409, "printer_limit"), "printer_limit"), ((403, "api_disabled"), "api_disabled")],
)
async def test_refused_registration_blocks(
    hass: HomeAssistant, aioclient_mock, link, freezer, error: tuple, reason: str
) -> None:
    entry, fake = await setup(hass, aioclient_mock, register_error=error)
    state = conn(hass, entry, K)
    assert state.state == "blocked" and state.attributes["reason"] == reason
    await tick(hass, freezer, 300)
    assert len(fake.prusa_registered) == 1 and fake.prusa_states == {}


async def test_prusa_account_connected_later_blocks_the_state(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock, state_error=(409, "cloud_active", {}))
    state = conn(hass, entry, K)
    assert state.state == "blocked" and state.attributes["reason"] == "cloud_active"
    # nichts geht mehr hinaus, auch kein Stand und keine Anmeldung
    fake.state_error = None
    await tick(hass, freezer, 300)
    assert len(bodies(fake)) == 1 and len(fake.prusa_registered) == 1
    assert issue_of(hass, sub_id(entry)) is None


# Verpasstes Ende


async def test_a_vanished_print_is_interrupted(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    # Strom weg: der Drucker steht im Leerlauf, ohne Job
    link.frei()
    await tick(hass, freezer)
    [job] = bodies(fake)[-1]["jobs"]
    # die letzte Sicht gilt: Dauer 600, Ende Start plus Dauer
    assert job["status"] == "interrupted" and job["print_duration"] == 600
    assert (job["start_time"], job["end_time"]) == (1793605800, 1793606400)
    assert job["metadata"]["filament_weight_total_g"] == 49.75
    assert bodies(fake)[-1]["printer_state"] == "standby"
    await tick(hass, freezer, 300)
    assert ids(bodies(fake))[-1] == []


async def test_another_job_number_interrupts_the_old_print(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    stelle(link, 0, 78)
    link.status["job"]["time_printing"] = link.job["time_printing"] = 30
    await tick(hass, freezer)
    assert [(j["job_id"], j["status"]) for j in bodies(fake)[-1]["jobs"]] == [("77", "interrupted")]
    # der neue Druck wird verfolgt, mit eigenem Start
    laufend = speicher_laufend(hass, entry)
    assert laufend["job_id"] == "78" and laufend["start"] == ERSTE


async def test_ending_prints_in_all_three_forms(hass: HomeAssistant, aioclient_mock, link, freezer) -> None:
    entry, fake = await setup(hass, aioclient_mock)
    for nummer, (zustand, erwartet) in enumerate((("FINISHED", "completed"), ("STOPPED", "cancelled"), ("ERROR", "error")), 80):
        stelle(link, 0, nummer)
        await tick(hass, freezer, 30)
        link.status["printer"]["state"] = link.job["state"] = zustand
        await tick(hass, freezer, 30)
        assert [j["status"] for j in bodies(fake)[-1]["jobs"]] == [erwartet], zustand
        # der Drucker bleibt in diesem Zustand: nichts kommt zweimal
        await tick(hass, freezer, 300)
        assert "jobs" not in bodies(fake)[-1]
        # danach im Leerlauf: auch dann nichts mehr
        link.frei()
        await tick(hass, freezer, 300)
        assert "jobs" not in bodies(fake)[-1]
