"""Die Karte „Neu entdeckt“: ein gefundener Bambu- oder Klipper-Drucker wird mit einem Klick eingerichtet.

Ein Unter-Eintrag-Ablauf lässt sich von Home Assistant nicht per Entdeckung starten. Deshalb läuft das im
Haupt-Ablauf, der den Unter-Eintrag selbst anlegt. Abgerufen und gelesen wird erst nach dem Absenden.
Zugangscode, API-Key und Adresse stehen in keinem Log und keinem Text.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from types import MappingProxyType
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState, ConfigFlowResult, ConfigSubentry
from homeassistant.const import CONF_NAME
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig, SelectSelectorMode

from .api import SpoolyError
from .const import (
    CONF_ACCESS_CODE,
    CONF_API_KEY,
    CONF_RECORD,
    DOMAIN,
    MAX_NAME,
    SUBENTRY_PRINTER,
    VENDOR_BAMBU,
)
from .drucker_flow import adresse_gleich, anmelden, bambu_daten, bambu_lesen, bambu_vorhanden
from .drucker_flow_klipper import (
    PASSWORD,
    anmelden_klipper,
    klipper_daten,
    klipper_hostnamen,
    klipper_lesen,
    klipper_vorhanden,
)
from .entdeckung import kennung_bambu, kennung_klipper
from .lokal.bambu_stand import zusammenfassung

_LOGGER = logging.getLogger(__name__)

# die Bambu-Integration aus HACS: manche Modelle lassen nur ein Programm gleichzeitig mitlesen
BAMBU_INTEGRATION = "bambu_lab"


def _sicher(text: str) -> str:
    """Modell und Adresse stammen aus dem Netz und stehen im Markdown-Text der Karte: nur harmlose Zeichen."""
    return re.sub(r"[^\w .:+-]", "", text)


class EntdeckungsSchritte:
    """Die Schritte hinter der Karte, als Mixin am Haupt-Ablauf."""

    _fund: dict[str, Any]
    _name = ""
    _code = ""
    _api_key = ""
    _key = ""
    _record = False
    _fehler: dict[str, str]
    _task: asyncio.Task | None = None
    _lesung: dict[str, Any]
    _model: str | None = None
    _firmware: str | None = None
    _hostname: str | None = None
    # das Codefeld und das Feld für den API-Key erscheinen erst, wenn sie gebraucht werden
    _code_feld = False
    _key_feld = False

    @property
    def _bambu(self) -> bool:
        return self._fund["vendor"] == VENDOR_BAMBU

    async def async_step_integration_discovery(self, discovery_info: dict[str, Any]) -> ConfigFlowResult:
        self._fund = dict(discovery_info)
        self._fehler = {}
        self._lesung = {}
        if self._bambu:
            kennung = kennung_bambu(self._fund["serial"])
            self._code_feld = self._fund.get("connect") != "cloud"
        else:
            kennung = kennung_klipper(self._fund["mdns"])
        await self.async_set_unique_id(kennung)
        self._abort_if_unique_id_configured()
        self._name = self._fund.get("name") or self._fund.get("model") or ("Bambu Lab" if self._bambu else "Klipper")
        self.context["title_placeholders"] = {"name": self._name}
        return await self.async_step_discovery_confirm()

    # Hilfen

    def _eintrag(self) -> ConfigEntry | None:
        entry = self.hass.config_entries.async_get_entry(self._fund["entry_id"])
        return entry if entry is not None and entry.state is ConfigEntryState.LOADED else None

    def _schon_da(self, hostname: str | None = None) -> bool:
        """Ist der Drucker in irgendeinem Spooly-Eintrag schon eingerichtet?"""
        eintraege = self.hass.config_entries.async_entries(DOMAIN, include_ignore=False)
        if self._bambu:
            return self._fund["serial"].upper() in {s for e in eintraege for s in bambu_vorhanden(e)}
        hostnamen = {h for e in eintraege for h in klipper_hostnamen(e)}
        gesucht = {h.lower() for h in (self._fund["mdns"], hostname) if h}
        if (self._fund["ip"], self._fund["port"]) in {o for e in eintraege for o in klipper_vorhanden(e)}:
            return True
        return bool(gesucht & hostnamen)

    async def _code_von_spooly(self, entry: ConfigEntry) -> bool:
        """Holt den Code bei Spooly. Nur wenn der Drucker über das Bambu-Konto dieselbe Adresse meldet, sonst bleibt er unberührt."""
        try:
            code, lan_ip = await entry.runtime_data.client.get_bambu_access_code(self._fund["serial"])
        except SpoolyError as err:
            _LOGGER.debug("Spooly gave no access code (%s)", type(err).__name__)
            return False
        if not adresse_gleich(lan_ip, self._fund["ip"]):
            return False
        self._code = code
        return True

    # Bestätigen

    def _bestaetigen_schritt(self) -> str:
        if self._bambu and self.hass.config_entries.async_entries(
            BAMBU_INTEGRATION, include_ignore=False, include_disabled=False
        ):
            return "discovery_confirm_konto"
        return "discovery_confirm"

    def _zeige_bestaetigen(self, fehler: dict[str, str]) -> ConfigFlowResult:
        felder: dict[Any, Any] = {vol.Required(CONF_NAME): str}
        if self._bambu and self._code_feld:
            felder[vol.Required(CONF_ACCESS_CODE)] = PASSWORD
        if not self._bambu and self._key_feld:
            felder[vol.Optional(CONF_API_KEY)] = PASSWORD
        adresse = self._fund["ip"] if self._bambu else f"{self._fund['ip']}:{self._fund['port']}"
        return self.async_show_form(
            step_id=self._bestaetigen_schritt(),
            data_schema=self.add_suggested_values_to_schema(vol.Schema(felder), {CONF_NAME: self._name}),
            description_placeholders={
                "model": _sicher(self._fund.get("model") or ("Bambu Lab" if self._bambu else "Klipper")),
                "address": _sicher(adresse),
            },
            errors=fehler,
        )

    async def async_step_discovery_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            fehler, self._fehler = self._fehler, {}
            return self._zeige_bestaetigen(fehler)
        self._name = user_input[CONF_NAME].strip()
        if not 1 <= len(self._name) <= MAX_NAME:
            return self._zeige_bestaetigen({CONF_NAME: "invalid_name"})
        if (entry := self._eintrag()) is None:
            return self.async_abort(reason="not_loaded")
        if self._schon_da():
            return self.async_abort(reason="printer_already_added")
        if self._bambu:
            self._code = (user_input.get(CONF_ACCESS_CODE) or "").strip()
            if not self._code and (self._code_feld or not await self._code_von_spooly(entry)):
                # ohne Code von Spooly (oder mit einer anderen Adresse) tippt der Nutzer ihn selbst ein
                self._code_feld = True
                return self._zeige_bestaetigen({CONF_ACCESS_CODE: "code_missing"})
        else:
            self._api_key = (user_input.get(CONF_API_KEY) or "").strip()
        return await self.async_step_discovery_lesen()

    async def async_step_discovery_confirm_konto(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return await self.async_step_discovery_confirm(user_input)

    # Einmal lesen

    async def _lesen(self) -> dict[str, str]:
        if self._bambu:
            self._lesung, fehler = await bambu_lesen(
                self.hass, self._fund["ip"], self._fund["serial"], self._code
            )
            return fehler
        lesung, fehler = await klipper_lesen(
            self.hass, self._fund["ip"], self._fund["port"], self._api_key
        )
        self._lesung = lesung
        return fehler

    async def async_step_discovery_lesen(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if self._task is None:
            self._task = self.hass.async_create_task(self._lesen())
            # auch bei einer schon fertigen Aufgabe zuerst der Fortschritt, den Rest erledigt der Rückruf der Aufgabe
            return self.async_show_progress(
                step_id="discovery_lesen", progress_action="check", progress_task=self._task
            )
        if not self._task.done():
            return self.async_show_progress(
                step_id="discovery_lesen", progress_action="check", progress_task=self._task
            )
        fehler, self._task = self._task.result(), None
        if fehler.get("base") == "unknown":
            return self.async_show_progress_done(next_step_id="discovery_unbekannt")
        if fehler:
            # das Formular hat kein Adressfeld: nur Code und API-Key haben ein eigenes Feld
            self._code_feld = self._code_feld or CONF_ACCESS_CODE in fehler
            self._key_feld = self._key_feld or CONF_API_KEY in fehler
            self._code = "" if CONF_ACCESS_CODE in fehler else self._code
            self._fehler = {
                (k if k in (CONF_ACCESS_CODE, CONF_API_KEY, "base") else "base"): v for k, v in fehler.items()
            }
            return self.async_show_progress_done(next_step_id="discovery_confirm")
        return self.async_show_progress_done(next_step_id="discovery_pruefen")

    async def async_step_discovery_unbekannt(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        return self.async_abort(reason="unknown")

    async def async_step_discovery_pruefen(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Nach dem Lesen: Modell festhalten, Doppelte abfangen, Beta-Modelle nach dem Mitschnitt fragen."""
        if self._bambu:
            info = zusammenfassung(self._lesung["print"], self._lesung["info"])
            self._firmware = info["firmware"]
            self._model = self._fund.get("model") or info["modell"]
        else:
            self._hostname, self._firmware = self._lesung["hostname"], self._lesung["firmware"]
            self._model = self._lesung["model"]
            if self._schon_da(self._hostname):
                return self.async_abort(reason="printer_already_added")
        if self._model in self._fund["verified_models"]:
            return await self._anlegen("discovery_confirm")
        return await self.async_step_discovery_record()

    # Mitschnitt, nur bei Beta

    def _zeige_mitschnitt(self, fehler: dict[str, str]) -> ConfigFlowResult:
        # ohne Vorauswahl: ohne Antwort geht es nicht weiter
        schema = vol.Schema(
            {
                vol.Required(CONF_RECORD): SelectSelector(
                    SelectSelectorConfig(
                        options=["yes", "no"], mode=SelectSelectorMode.LIST, translation_key=CONF_RECORD
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="discovery_record",
            data_schema=schema,
            description_placeholders={"model": _sicher(self._model or self._name)},
            errors=fehler,
        )

    async def async_step_discovery_record(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is None:
            return self._zeige_mitschnitt({})
        self._record = user_input[CONF_RECORD] == "yes"
        return await self._anlegen("discovery_record")

    # Anmelden bei Spooly und den Unter-Eintrag anlegen

    async def _anlegen(self, schritt: str) -> ConfigFlowResult:
        if (entry := self._eintrag()) is None:
            return self.async_abort(reason="not_loaded")
        if self._schon_da(self._hostname):
            return self.async_abort(reason="printer_already_added")
        client = entry.runtime_data.client
        if self._bambu:
            antwort: dict[str, Any] = {}
            kennung = self._fund["serial"]
            fehler = await anmelden(client, kennung, self._name, self._model, self._firmware, antwort)
            daten = bambu_daten(
                kennung,
                self._fund["ip"],
                self._code,
                self._model,
                self._lesung["certs"],
                self._record,
                antwort.get("cloud") is True,
            )
        else:
            # bei einem zweiten Versuch bleibt es derselbe Schlüssel
            kennung = self._key = self._key or secrets.token_hex(16)
            fehler = await anmelden_klipper(client, kennung, self._name, self._hostname, self._firmware)
            daten = klipper_daten(
                kennung,
                self._fund["ip"],
                self._fund["port"],
                self._model,
                self._hostname,
                self._api_key,
                self._record,
            )
        if fehler == "cannot_connect":
            # der Nutzer darf es im selben Formular noch einmal versuchen
            if schritt == "discovery_record":
                return self._zeige_mitschnitt({"base": "cannot_connect"})
            return self._zeige_bestaetigen({"base": "cannot_connect"})
        if fehler == "reauth_needed":
            entry.async_start_reauth(self.hass)
        if fehler:
            return self.async_abort(reason=fehler, description_placeholders={"name": self._name})
        try:
            self.hass.config_entries.async_add_subentry(
                entry,
                ConfigSubentry(
                    data=MappingProxyType(daten),
                    subentry_type=SUBENTRY_PRINTER,
                    title=self._name,
                    unique_id=kennung,
                ),
            )
        except AbortFlow:
            return self.async_abort(reason="printer_already_added")
        return self.async_abort(reason="printer_added", description_placeholders={"name": self._name})
