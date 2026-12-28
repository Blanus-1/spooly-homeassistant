"""Bambu-Drucker im Heimnetz finden: sie melden sich etwa alle 5 s per SSDP (UDP 2021 und 1990).

Nur zuhören, es wird nichts gesendet. Alles aus dem Netz ist unbeglaubigt und wird geprüft und begrenzt.
"""

from __future__ import annotations

import re
import select
import socket
import struct
import time

from .ftps import lan_address

GRUPPE = "239.255.255.250"
PORTS = (2021, 1990)
NT = "urn:bambulab-com:device:3dprinter:1"
MAX_DATAGRAMM = 4096
MAX_DRUCKER = 50
MAX_NAME = 80
SERIAL = re.compile(r"^[0-9A-Za-z]{8,32}$")

# Modellcode -> Name. Ein unbekannter Code ist selbst der Modellname.
MODELLE = {
    "BL-P001": "X1 Carbon",
    "BL-P002": "X1",
    "C11": "P1P",
    "C12": "P1S",
    "C13": "X1E",
    "N1": "A1 mini",
    "N2S": "A1",
    "O1D": "H2D",
    "N7": "P2S",
}


def _druckbar(text: str, laenge: int) -> str:
    return "".join(z for z in text if z.isprintable()).strip()[:laenge]


def lies(daten: bytes) -> dict | None:
    """Ein Datagramm zu {"serial", "ip", "model", "name", "connect"}, None wenn es kein gültiger Drucker ist."""
    if len(daten) > MAX_DATAGRAMM:
        return None
    zeilen = daten.decode("utf-8", "replace").splitlines()
    if not zeilen or not zeilen[0].upper().startswith("NOTIFY"):
        return None
    kopf: dict[str, str] = {}
    for zeile in zeilen[1:]:
        name, trenner, wert = zeile.partition(":")
        if trenner:
            kopf.setdefault(name.strip().lower(), wert.strip())
    serial, ip = kopf.get("usn", ""), kopf.get("location", "")
    if kopf.get("nt") != NT or not SERIAL.match(serial) or not lan_address(ip):
        return None
    code = _druckbar(kopf.get("devmodel.bambu.com", ""), 20)
    verbindung = kopf.get("devconnect.bambu.com", "").lower()
    return {
        "serial": serial,
        "ip": ip,
        "model": MODELLE.get(code, code) or None,
        "name": _druckbar(kopf.get("devname.bambu.com", ""), MAX_NAME) or None,
        "connect": verbindung if verbindung in ("lan", "cloud") else None,
    }


def _oeffnen(port: int) -> socket.socket | None:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
        sock.bind(("", port))
        sock.setsockopt(
            socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, struct.pack("4s4s", socket.inet_aton(GRUPPE), b"\0\0\0\0")
        )
    except OSError:
        sock.close()  # Port belegt oder keine Rechte
        return None
    return sock


def suche(dauer: float = 6.0, eindeutig: bool = False) -> list[dict]:
    """Blockiert für dauer Sekunden und gibt die gehörten Drucker zurück, je Seriennummer einmal.

    Mit eindeutig fliegt eine Seriennummer raus, die von zwei Adressen kam (der Drucker meldet sich nur von einer).
    """
    socks = [s for port in PORTS if (s := _oeffnen(port))]
    gefunden: dict[str, dict] = {}
    doppelt: set[str] = set()
    ende = time.monotonic() + dauer
    try:
        while socks and (rest := ende - time.monotonic()) > 0:
            bereit, _, _ = select.select(socks, [], [], rest)
            for sock in bereit:
                try:
                    daten = sock.recv(MAX_DATAGRAMM + 1)
                except OSError:
                    continue
                drucker = lies(daten)
                if not drucker:
                    continue
                # Groß- und Kleinschreibung ist derselbe Drucker, wie überall sonst
                serial = drucker["serial"].upper()
                if serial in gefunden or len(gefunden) < MAX_DRUCKER:
                    if serial in gefunden and gefunden[serial]["ip"] != drucker["ip"]:
                        doppelt.add(serial)
                    gefunden[serial] = drucker
    finally:
        for sock in socks:
            sock.close()
    return [d for s, d in gefunden.items() if not (eindeutig and s in doppelt)]
