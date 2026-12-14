"""Konstanten für Spooly."""

from datetime import timedelta

DOMAIN = "spooly"
# ein lokal gelesener Druck ist zu Ende und Spooly hat es bestätigt: die Gramm aus der Datei gleich holen
SIGNAL_DRUCKENDE = f"{DOMAIN}_druckende"

CONF_API_KEY = "api_key"
CONF_URL = "url"
# Option: lokale Bambu-Drucke im Heimnetz mitlesen
CONF_LOCAL_BAMBU = "local_bambu"
# Option: anonyme Betriebsdaten der lokalen Drucker an Spooly schicken (Standard an)
CONF_OPERATING_DATA = "operating_data"
# Schlüssel in hass.data[DOMAIN]: die Suche nach Druckern, die gerade läuft
DATA_ENTDECKUNG = "entdeckung"
# Option: Bambu- und Klipper-Drucker im Heimnetz suchen und als „Neu entdeckt“ anbieten (Standard an)
CONF_DISCOVER_PRINTERS = "discover_printers"

# Unter-Eintrag eines lokal gelesenen Druckers
SUBENTRY_PRINTER = "printer"
CONF_VENDOR = "vendor"
CONF_SERIAL = "serial"
CONF_HOST = "host"
CONF_ACCESS_CODE = "access_code"
CONF_MODEL = "model"
CONF_CERTS = "certs"
CONF_RECORD_PRINTS = "record_prints"
# Bambu: der Drucker läuft in Spooly über das Bambu-Konto und Home Assistant liest nur mit
CONF_CLOUD = "cloud"
# Klipper: Moonraker im Heimnetz, Port 7125, der API-Key ist freiwillig (CONF_API_KEY), die Kennung bei Spooly würfelt die Integration
CONF_PORT = "port"
CONF_PRINTER_KEY = "key"
# Klipper: der Hostname, den Moonraker selbst nennt; damit erkennt die Suche einen Drucker auch nach einer neuen Adresse
CONF_HOSTNAME = "hostname"
DEFAULT_MOONRAKER_PORT = 7125
VENDOR_BAMBU = "bambu"
VENDOR_KLIPPER = "klipper"
# Creality (K1, K2): WebSocket im Heimnetz, Port 9999, ohne Zugangsdaten
VENDOR_CREALITY = "creality"
DEFAULT_CREALITY_PORT = 9999
# Prusa (PrusaLink): HTTP im Heimnetz, Port 80, Zugang mit Benutzer und Passwort (homeassistant.const) oder API-Key (CONF_API_KEY)
VENDOR_PRUSA = "prusa"
DEFAULT_PRUSA_PORT = 80
# PrusaLink nennt weder Modell noch Zahl der Werkzeuge: der Nutzer wählt sie im Dialog
CONF_TOOLS = "tools"
DEFAULT_PRUSA_USER = "maker"
MAX_TOOLS = 8
PRUSA_MODELS = (
    "MINI",
    "MK3.5",
    "MK3.9",
    "MK4",
    "MK4S",
    "MK4S + MMU3",
    "XL",
    "Core One",
    "Core One + INDX",
)

# Dialog "Drucker hinzufügen": Felder, Auswahlwert, längster Name, so viele Drucke zeichnet Spooly bei einem Beta-Modell mit
CONF_PRINTER = "printer"
CONF_RECORD = "record"
MANUAL = "manual"
MAX_NAME = 80
RECORD_PRINTS = 3

VERSION = "0.9.0b2"

DEFAULT_URL = "https://spooly.eu/api/v1"

# feste Kennung der Integration in Spooly, ohne Geheimnis (öffentlicher Client mit PKCE)
OAUTH_CLIENT_ID = "spooly-home-assistant"
OAUTH_SCOPE = "spooly.read spooly.write"

UPDATE_INTERVAL = timedelta(minutes=5)
# solange ein Drucker druckt, fragt die Integration die Drucker jede Minute ab (Spulen und Slots bleiben bei 5 Minuten)
LIVE_INTERVAL = timedelta(minutes=1)
# Konto, Wartung und Statistik ändern sich selten und kosten Spooly am meisten: nur stündlich und nach Aktionen
SLOW_INTERVAL = timedelta(hours=1)

# Ereignisse: ältere feuert Home Assistant nach einer Pause nicht mehr, und so viele Seiten holt ein Takt höchstens
EVENT_MAX_AGE = timedelta(hours=1)
EVENT_MAX_PAGES = 5

# Obergrenze der API pro Seite
PAGE_SIZE = 500
# Aufträge und Projekte gibt Spooly höchstens 200 je Seite heraus
ORDER_PAGE_SIZE = 200
