"""Bambu-Drucker im Heimnetz per MQTT lesen (Port 8883, Nutzer bblp, Passwort ist der Zugangscode).

Nur lesen: an den Drucker gehen ausschließlich pushall und get_version. Adresse, Seriennummer, Zugangscode
und Zertifikat stehen in keinem Log und keiner Fehlermeldung, bei Netzwerkfehlern nur der Typname.
"""

from __future__ import annotations

from collections.abc import Callable
import json
import logging
import re
import threading
import time
from typing import Any

import paho.mqtt.client as mqtt

from . import tls
from .ftps import lan_address

_LOGGER = logging.getLogger(__name__)

PORT = 8883
USER = "bblp"
KEEPALIVE = 60
MAX_NACHRICHT = 1024 * 1024
PUSHALL_ABSTAND = 300
SERIAL = re.compile(r"^[0-9A-Za-z]{8,32}$")

PUSHALL = {"pushing": {"sequence_id": "0", "command": "pushall"}}
GET_VERSION = {"info": {"sequence_id": "0", "command": "get_version"}}
# CONNACK 4 und 5 als MQTT-5-Codes, so rechnet paho sie für MQTT 3.1.1 um
CODE_ABGELEHNT = (134, 135)


class CodeFalsch(Exception):
    """Der Drucker lehnt den Zugangscode ab."""


class NichtErreichbar(Exception):
    """Der Drucker ist aus oder nicht im Heimnetz."""


class ZertifikatAnders(Exception):
    """Der Drucker zeigt ein anderes Zertifikat als das gemerkte."""


class KeineDaten(Exception):
    """Verbunden, aber der Drucker hat keinen Stand geschickt."""


class Leser:
    def __init__(
        self,
        ip: str,
        serial: str,
        code: str,
        certs: list[str] | None,
        on_print: Callable[[dict], None],
        on_info: Callable[[dict], None],
        on_status: Callable[[str], None],
    ) -> None:
        if not lan_address(ip):
            raise OSError("not a home network address")
        if not SERIAL.match(serial):
            raise ValueError("invalid serial")  # steht im Thema, kein Platzhalter erlaubt
        self._ip = ip
        self._certs = list(certs or [])
        self._report = f"device/{serial}/report"
        self._request = f"device/{serial}/request"
        self._on_print, self._on_info, self._on_status = on_print, on_info, on_status
        self._verbunden = False
        self._beendet = False
        self._status: str | None = None
        self._pushall_am: float | None = None
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        client.tls_set_context(tls.kontext(self._certs))
        client.username_pw_set(USER, code)
        client.reconnect_delay_set(1, 120)
        client.on_connect = self._verbindung
        client.on_connect_fail = self._verbindung_fehlt
        client.on_disconnect = self._getrennt
        client.on_message = self._nachricht
        self._client = client

    def start(self) -> None:
        self._client.connect_async(self._ip, PORT, KEEPALIVE)
        self._client.loop_start()

    def stop(self) -> None:
        self._beendet = True
        self._verbunden = False
        try:
            self._client.disconnect()
        except Exception as err:
            _LOGGER.debug("MQTT disconnect failed: %s", type(err).__name__)
        self._client.loop_stop()

    def pushall(self, sofort: bool = False) -> None:
        jetzt = time.monotonic()
        if not self._verbunden or (
            not sofort and self._pushall_am is not None and jetzt - self._pushall_am < PUSHALL_ABSTAND
        ):
            return
        self._pushall_am = jetzt
        self._senden(PUSHALL)

    def _senden(self, anfrage: dict) -> None:
        if anfrage not in (PUSHALL, GET_VERSION):
            raise ValueError("request not allowed")
        self._client.publish(self._request, json.dumps(anfrage), qos=0)

    def _melden(self, status: str) -> None:
        if status != self._status:
            self._status = status
            _LOGGER.debug("MQTT status: %s", status)
            self._weiter(self._on_status, status)

    def _weiter(self, ziel: Callable[[Any], None], wert: Any) -> None:
        # eine Ausnahme im Empfänger darf den Thread von paho nicht beenden
        try:
            ziel(wert)
        except Exception as err:
            _LOGGER.debug("MQTT callback failed: %s", type(err).__name__)

    def _aufgeben(self, status: str) -> None:
        # kein Neuversuch: mit falschem Code oder fremdem Zertifikat nicht weiter anklopfen
        self._beendet = True
        self._verbunden = False
        self._melden(status)
        self._client.disconnect()

    def _verbindung(self, client, userdata, flags, reason_code, properties) -> None:
        if reason_code.is_failure:
            if reason_code in CODE_ABGELEHNT:
                self._aufgeben("auth")
            else:
                self._melden("unreachable")
            return
        self._verbunden = True
        client.subscribe(self._report, qos=0)
        self.pushall(sofort=True)
        self._senden(GET_VERSION)
        self._melden("connected")

    def _verbindung_fehlt(self, client, userdata) -> None:
        # paho sagt nicht, warum es scheiterte: ein Handshake mit dem gemerkten Zertifikat klärt es
        if self._beendet:
            return
        if self._certs and tls.pruefe(self._ip, PORT, self._certs) == "cert":
            self._aufgeben("cert")
        else:
            self._melden("unreachable")

    def _getrennt(self, client, userdata, flags, reason_code, properties) -> None:
        self._verbunden = False
        if not self._beendet:
            self._melden("unreachable")

    def _nachricht(self, client, userdata, msg) -> None:
        if len(msg.payload) > MAX_NACHRICHT:
            return
        try:
            daten = json.loads(msg.payload)
        except (ValueError, RecursionError):
            return
        if not isinstance(daten, dict):
            return
        if isinstance(daten.get("print"), dict):
            self._weiter(self._on_print, daten["print"])
        if isinstance(daten.get("info"), dict):
            self._weiter(self._on_info, daten["info"])


def einmal_lesen(
    ip: str,
    serial: str,
    code: str,
    certs: list[str] | None = None,
    timeout: float = 10.0,
) -> dict:
    """Blockierend: den Stand des Druckers holen. Ohne certs wird zuerst das Zertifikat gemerkt und dann fest benutzt."""
    if not lan_address(ip):
        raise NichtErreichbar
    certs = list(certs or [])
    ende = time.monotonic() + timeout
    if not certs:
        # shortcut: beim ersten Kontakt gilt das Zertifikat ungeprüft, wer genau dann die Adresse des Druckers übernimmt, bekäme den Code; bei Bedarf gegen die Bambu-CA und die Seriennummer im Zertifikat prüfen
        try:
            certs = [tls.zertifikat(ip, PORT, min(timeout, tls.TIMEOUT))]
        except OSError:
            raise NichtErreichbar from None
    stand: dict[str, Any] = {}
    info: dict[str, Any] = {}
    status: list[str] = []
    print_da, info_da, fertig = threading.Event(), threading.Event(), threading.Event()

    def auf_print(block: dict) -> None:
        stand.update(block)
        if "gcode_state" in stand:
            print_da.set()
            fertig.set()

    def auf_info(antwort: dict) -> None:
        info.update(antwort)
        info_da.set()

    def auf_status(text: str) -> None:
        status.append(text)
        if text in ("auth", "cert"):
            fertig.set()

    leser = Leser(ip, serial, code, certs, auf_print, auf_info, auf_status)
    try:
        leser.start()
        fertig.wait(max(0.0, ende - time.monotonic()))
        if print_da.is_set():
            info_da.wait(max(0.0, min(2.0, ende - time.monotonic())))
    finally:
        leser.stop()
    if "auth" in status:
        raise CodeFalsch
    if "cert" in status:
        raise ZertifikatAnders
    if not print_da.is_set():
        raise KeineDaten if "connected" in status else NichtErreichbar
    return {"print": stand, "info": info or None, "certs": certs}
