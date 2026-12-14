"""Drucker hinzufügen: Hersteller wählen, im Netz suchen, einmal lesen, bei Spooly anmelden.

Adresse, Zugangscode, Zertifikat und Seriennummer stehen in keinem Log und keinem Text des Ablaufs.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigEntry,
    ConfigEntryState,
    ConfigSubentryFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.selector import SelectOptionDict, SelectSelector, SelectSelectorConfig, SelectSelectorMode

from .api import (
    SpoolyApiDisabledError,
    SpoolyBusyError,
    SpoolyClient,
    SpoolyConnectionError,
    SpoolyError,
    SpoolyHttpError,
    SpoolyScopeError,
)
from .const import (
    CONF_ACCESS_CODE,
    CONF_CERTS,
    CONF_CLOUD,
    CONF_HOST,
    CONF_MODEL,
    CONF_PRINTER,
    CONF_RECORD,
    CONF_RECORD_PRINTS,
    CONF_SERIAL,
    CONF_VENDOR,
    MANUAL,
    MAX_NAME,
    RECORD_PRINTS,
    VENDOR_BAMBU,
    VENDOR_CREALITY,
    VENDOR_KLIPPER,
    VENDOR_PRUSA,
)
from .drucker_flow_creality import CrealitySchritte
from .drucker_flow_klipper import PASSWORD, KlipperSchritte
from .drucker_flow_prusa import PrusaSchritte
from .lan_manager import drucker_subentries, vendor_von
from .lokal.bambu_mqtt import SERIAL, CodeFalsch, KeineDaten, NichtErreichbar, ZertifikatAnders, einmal_lesen
from .lokal.bambu_stand import zusammenfassung
from .lokal.bambu_suche import suche
from .lokal.tls import aufloesen

_LOGGER = logging.getLogger(__name__)


async def anmelden(
    client: SpoolyClient,
    serial: str,
    name: str,
    model: str | None,
    firmware: str | None,
    antwort: dict[str, Any] | None = None,
) -> str | None:
    """Meldet den Drucker bei Spooly an. None bei Erfolg, sonst der Grund für Fehler oder Abbruch.

    Die Antwort von Spooly landet bei Bedarf in `antwort` (zum Beispiel `cloud`).
    """
    try:
        gemeldet = await client.register_bambu_printer(serial, name, model, firmware)
        if antwort is not None and isinstance(gemeldet, dict):
            antwort.update(gemeldet)
    except SpoolyApiDisabledError:
        return "not_enabled"
    except SpoolyScopeError:
        # die Verbindung hat das Recht Mitlesen nicht, die neue Anmeldung bringt es
        return "reauth_needed"
    except SpoolyHttpError as err:
        if err.status == 409 and err.code in ("cloud_active", "printer_limit"):
            return err.code
        _LOGGER.warning("Spooly did not accept the printer (%s)", err)
        return "unknown"
    except (SpoolyConnectionError, SpoolyBusyError):
        return "cannot_connect"
    except SpoolyError as err:
        _LOGGER.warning("Registering the printer at Spooly failed (%s)", type(err).__name__)
        return "unknown"
    return None


async def bambu_lesen(hass: HomeAssistant, ip: str, serial: str, code: str) -> tuple[dict[str, Any], dict[str, str]]:
    """Liest den Drucker einmal. (Lesung, {}) bei Erfolg, sonst ({}, Fehler fürs Formular)."""
    try:
        lesung = await hass.async_add_executor_job(einmal_lesen, ip, serial, code)
    except CodeFalsch:
        return {}, {CONF_ACCESS_CODE: "wrong_code"}
    except (NichtErreichbar, ZertifikatAnders):
        return {}, {CONF_HOST: "cannot_reach"}
    except KeineDaten:
        return {}, {"base": "no_data"}
    except Exception as err:  # noqa: BLE001 - nur der Typ ins Log, die Meldung könnte eine Adresse enthalten
        _LOGGER.warning("Reading the printer failed (%s)", type(err).__name__)
        return {}, {"base": "unknown"}
    return lesung, {}


def adresse_gleich(lan_ip: str | None, ip: str) -> bool:
    """Passt die Adresse, die der Drucker über die Bambu-Cloud meldet, zur gefundenen? Unbekannt (None) heißt nein."""
    if not lan_ip:
        return False
    try:
        return ipaddress.ip_address(lan_ip) == ipaddress.ip_address(ip)
    except ValueError:
        return False


def bambu_vorhanden(entry: ConfigEntry) -> set[str]:
    """Die Seriennummern (groß geschrieben) der Drucker, die dieser Eintrag schon liest."""
    return {sub.data[CONF_SERIAL].upper() for sub in drucker_subentries(entry, VENDOR_BAMBU).values()}


def bambu_daten(
    serial: str, ip: str, code: str, model: str | None, certs: list[str], aufzeichnen: bool, cloud: bool
) -> dict[str, Any]:
    """Die Daten des Unter-Eintrags eines neuen Bambu-Druckers."""
    return {
        CONF_VENDOR: VENDOR_BAMBU,
        CONF_SERIAL: serial,
        CONF_HOST: ip,
        CONF_ACCESS_CODE: code,
        CONF_MODEL: model,
        CONF_CERTS: certs,
        CONF_RECORD_PRINTS: RECORD_PRINTS if aufzeichnen else 0,
        **({CONF_CLOUD: True} if cloud else {}),
    }


class PrinterSubentryFlow(PrusaSchritte, CrealitySchritte, KlipperSchritte, ConfigSubentryFlow):
    """Ein Drucker als Unter-Eintrag, neu oder neu verbunden (Adresse, Code, Zertifikat)."""

    def __init__(self) -> None:
        super().__init__()
        self._verified: list[str] = []
        self._task: asyncio.Task | None = None
        self._treffer: list[dict[str, Any]] = []
        self._fund: dict[str, Any] | None = None
        # das Formular, zu dem ein Fehler beim Lesen zurückführt: details, manual oder reconfigure
        self._formular = "manual"
        self._fehler: dict[str, str] = {}
        # Eingaben, der Code bleibt nur hier im Speicher
        self._host = ""
        self._serial = ""
        self._code = ""
        self._ip = ""
        self._lesung: dict[str, Any] = {}
        self._info: dict[str, Any] = {}
        self._model: str | None = None
        self._name = ""
        self._record = False
        # Spooly kennt Drucker am Bambu-Konto und gibt ihren Zugangscode heraus (ältere Server nicht)
        self._cloud = False
        self._antwort: dict[str, Any] = {}

    @property
    def _client(self) -> SpoolyClient:
        return self._get_entry().runtime_data.client

    def _nicht_geladen(self) -> SubentryFlowResult | None:
        if self._get_entry().state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        return None

    # Hersteller

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._hersteller("user", user_input)

    async def async_step_user_beta(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._hersteller("user_beta", user_input)

    async def _hersteller(self, schritt: str, user_input: dict[str, Any] | None) -> SubentryFlowResult:
        if abbruch := self._nicht_geladen():
            return abbruch
        if user_input is not None:
            if user_input[CONF_VENDOR] == VENDOR_KLIPPER:
                return await self.async_step_klipper_search()
            if user_input[CONF_VENDOR] == VENDOR_CREALITY:
                return await self.async_step_creality_manual()
            if user_input[CONF_VENDOR] == VENDOR_PRUSA:
                return await self.async_step_prusa_manual()
            return await self.async_step_search()
        entry = self._get_entry()
        # ältere Server melden can_follow nicht: dann gilt das Recht als da
        if entry.runtime_data.data.me.get("can_follow", True) is False:
            entry.async_start_reauth(self.hass)
            return self.async_abort(reason="reauth_needed")
        try:
            vendors = (await self._client.get_lan_capabilities()).get("vendors") or {}
        except SpoolyHttpError as err:
            if err.status == 404:
                # ein älterer Server kennt Drucker im Heimnetz noch nicht
                return self.async_abort(reason="not_enabled")
            _LOGGER.warning("Spooly did not answer the capabilities (%s)", err)
            return self.async_abort(reason="unknown")
        except SpoolyApiDisabledError:
            return self.async_abort(reason="not_enabled")
        except (SpoolyConnectionError, SpoolyBusyError):
            return self.async_abort(reason="cannot_connect")
        except SpoolyError as err:
            _LOGGER.warning("Spooly did not answer the capabilities (%s)", type(err).__name__)
            return self.async_abort(reason="unknown")
        # ein älterer Server kennt Klipper, Creality und Prusa nicht: dann sind sie aus
        an = [
            v
            for v in (VENDOR_BAMBU, VENDOR_KLIPPER, VENDOR_CREALITY, VENDOR_PRUSA)
            if (vendors.get(v) or {}).get("enabled") is True
        ]
        if not an:
            return self.async_abort(reason="not_enabled")
        self._cloud = (vendors.get(VENDOR_BAMBU) or {}).get("cloud") is True
        modelle = {v: [m for m in (vendors[v].get("verified_models") or []) if isinstance(m, str)] for v in an}
        self._verified = modelle.get(VENDOR_BAMBU, [])
        self._verified_klipper = tuple(modelle.get(VENDOR_KLIPPER, []))
        self._verified_creality = tuple(modelle.get(VENDOR_CREALITY, []))
        self._verified_prusa = tuple(modelle.get(VENDOR_PRUSA, []))
        geprueft = [m for liste in modelle.values() for m in liste]
        schritt = "user" if geprueft else "user_beta"
        schema = vol.Schema(
            {
                vol.Required(CONF_VENDOR, default=an[0]): SelectSelector(
                    SelectSelectorConfig(options=an, mode=SelectSelectorMode.LIST, translation_key=CONF_VENDOR)
                )
            }
        )
        return self.async_show_form(
            step_id=schritt,
            data_schema=schema,
            description_placeholders={"models": ", ".join(geprueft)},
        )

    # Suche

    async def _suche(self) -> list[dict[str, Any]]:
        try:
            funde = await self.hass.async_add_executor_job(suche, 6.0, True)
        except Exception as err:  # noqa: BLE001 - eine misslungene Suche heißt nur: nichts gefunden
            _LOGGER.debug("Printer search failed: %s", type(err).__name__)
            return []
        vorhanden = bambu_vorhanden(self._get_entry())
        return [f for f in funde if f["serial"].upper() not in vorhanden]

    async def async_step_search(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if self._task is None:
            self._task = self.hass.async_create_task(self._suche())
            # auch bei einer schon fertigen Aufgabe zuerst der Fortschritt, den Rest erledigt der Rückruf der Aufgabe
            return self.async_show_progress(step_id="search", progress_action="search", progress_task=self._task)
        if not self._task.done():
            return self.async_show_progress(step_id="search", progress_action="search", progress_task=self._task)
        self._treffer, self._task = self._task.result(), None
        return self.async_show_progress_done(next_step_id="pick" if self._treffer else "none_found")

    async def async_step_none_found(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return self.async_show_menu(step_id="none_found", menu_options=["search", MANUAL])

    async def async_step_pick(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is not None:
            if user_input[CONF_PRINTER] == MANUAL:
                return await self.async_step_manual()
            self._fund = next((f for f in self._treffer if f["serial"] == user_input[CONF_PRINTER]), None)
            if self._fund is None:
                return await self.async_step_manual()
            if self._cloud:
                # Drucker am Bambu-Konto: Code von Spooly holen und gleich lesen, sonst das Formular
                # shortcut: die Adresse aus der Suche gilt ungeprüft wie beim Eintippen (siehe einmal_lesen), bei Bedarf die Seriennummer im Zertifikat prüfen
                self._host, self._serial, self._formular = self._fund["ip"], self._fund["serial"], "details"
                if await self._code_holen(self._host) and await self._host_aufloesen(self._host):
                    return await self.async_step_check()
            return await self.async_step_details()
        optionen = []
        for fund in self._treffer:
            modell = fund["model"] or "Bambu Lab"
            if fund["name"]:
                label = f"{fund['name']} ({modell} · {fund['ip']})"
            else:
                label = f"{modell} ({fund['ip']})"
            optionen.append(SelectOptionDict(value=fund["serial"], label=label))
        # der Text von "manual" kommt aus den Übersetzungen (selector.pick), in der Sprache des Nutzers
        optionen.append(SelectOptionDict(value=MANUAL, label=MANUAL))
        schema = vol.Schema(
            {
                vol.Required(CONF_PRINTER, default=optionen[0]["value"]): SelectSelector(
                    SelectSelectorConfig(options=optionen, mode=SelectSelectorMode.LIST, translation_key="pick")
                )
            }
        )
        return self.async_show_form(
            step_id="pick", data_schema=schema, description_placeholders={"count": str(len(self._treffer))}
        )

    # Adresse und Zugangscode

    async def async_step_details(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._angaben("details", user_input)

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return await self._angaben("manual", user_input)

    async def _host_aufloesen(self, host: str) -> bool:
        try:
            self._ip = await self.hass.async_add_executor_job(aufloesen, host)
        except OSError:
            return False
        return True

    async def _code_holen(self, ip: str) -> bool:
        """Holt den Zugangscode bei Spooly. False, wenn Spooly ihn nicht liefert (kein Konto, nicht bereit, alter Server)
        oder der Drucker über das Bambu-Konto eine andere Adresse meldet: dorthin geht der Code nicht."""
        try:
            self._code, lan_ip = await self._client.get_bambu_access_code(self._serial)
        except SpoolyError as err:
            _LOGGER.debug("Spooly gave no access code (%s)", type(err).__name__)
            return False
        if lan_ip and not adresse_gleich(lan_ip, ip):
            self._code = ""
            return False
        return True

    async def _angaben(self, schritt: str, user_input: dict[str, Any] | None) -> SubentryFlowResult:
        manuell = schritt == "manual"
        self._formular = schritt
        fehler: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            serial = user_input[CONF_SERIAL].strip() if manuell else (self._fund or {}).get("serial", "")
            self._host, self._serial = host, serial
            if manuell and not SERIAL.match(serial):
                fehler[CONF_SERIAL] = "invalid_serial"
            elif serial.upper() in bambu_vorhanden(self._get_entry()):
                return self.async_abort(reason="already_configured")
            elif not await self._host_aufloesen(host):
                fehler[CONF_HOST] = "invalid_host"
            else:
                self._code = user_input.get(CONF_ACCESS_CODE, "").strip()
                # leer heißt bei Spooly nachfragen, wenn der Drucker am Bambu-Konto laufen kann
                if self._code or (self._cloud and await self._code_holen(self._ip)):
                    return await self.async_step_check()
                fehler[CONF_ACCESS_CODE] = "code_missing"
        else:
            fehler, self._fehler = self._fehler, {}
            if not self._host and self._fund:
                self._host = self._fund["ip"]
        felder: dict[Any, Any] = {vol.Required(CONF_HOST): str}
        if manuell:
            felder[vol.Required(CONF_SERIAL)] = str
        felder[vol.Optional(CONF_ACCESS_CODE) if self._cloud else vol.Required(CONF_ACCESS_CODE)] = PASSWORD
        return self.async_show_form(
            step_id=schritt,
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(felder), {CONF_HOST: self._host, CONF_SERIAL: self._serial}
            ),
            errors=fehler,
        )

    # Einmal lesen

    async def _lesen(self) -> dict[str, str]:
        self._lesung, fehler = await bambu_lesen(self.hass, self._ip, self._serial, self._code)
        return fehler

    async def async_step_check(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if self._task is None:
            self._task = self.hass.async_create_task(self._lesen())
            return self.async_show_progress(step_id="check", progress_action="check", progress_task=self._task)
        if not self._task.done():
            return self.async_show_progress(step_id="check", progress_action="check", progress_task=self._task)
        fehler, self._task = self._task.result(), None
        if fehler.get("base") == "unknown":
            return self.async_show_progress_done(next_step_id="unknown")
        if fehler:
            self._fehler = fehler
            return self.async_show_progress_done(next_step_id=self._formular)
        if self.source == SOURCE_RECONFIGURE:
            return self.async_show_progress_done(next_step_id="update")
        self._info = zusammenfassung(self._lesung["print"], self._lesung["info"])
        fund = self._fund or {}
        self._model = fund.get("model") or self._info["modell"]
        return self.async_show_progress_done(next_step_id="result")

    async def async_step_unknown(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        return self.async_abort(reason="unknown")

    # Ergebnis und Name

    def _zeige_ergebnis(self, fehler: dict[str, str]) -> SubentryFlowResult:
        info = self._info
        fund = self._fund or {}
        name = self._name or fund.get("name") or self._model or "Bambu Lab"
        schema = vol.Schema({vol.Required(CONF_NAME): str})
        return self.async_show_form(
            step_id="result",
            data_schema=self.add_suggested_values_to_schema(schema, {CONF_NAME: name}),
            description_placeholders={
                "model": self._model or "Bambu Lab",
                "ams": str(info["ams"] or 0),
                "slots": str(info["plaetze"] if info["ams"] else 1),
                "firmware": info["firmware"] or "?",
            },
            errors=fehler,
        )

    @property
    def _ist_geprueft(self) -> bool:
        return self._model in self._verified

    async def async_step_result(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        fehler: dict[str, str] = {}
        if user_input is not None:
            self._name = user_input[CONF_NAME].strip()
            if not 1 <= len(self._name) <= MAX_NAME:
                fehler[CONF_NAME] = "invalid_name"
            elif self._ist_geprueft:
                return await self._anmelden("result")
            else:
                return await self.async_step_record()
        return self._zeige_ergebnis(fehler)

    # Mitschnitt, nur bei Beta

    def _zeige_mitschnitt(self, fehler: dict[str, str], schritt: str = "record") -> SubentryFlowResult:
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
            step_id=schritt,
            data_schema=schema,
            description_placeholders={"model": self._model or self._name},
            errors=fehler,
        )

    async def async_step_record(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is not None:
            self._record = user_input[CONF_RECORD] == "yes"
            return await self._anmelden("record")
        return self._zeige_mitschnitt({})

    # Anmelden bei Spooly

    async def _anmelden(self, schritt: str) -> SubentryFlowResult:
        self._antwort = {}
        fehler = await anmelden(
            self._client, self._serial, self._name, self._model, self._info["firmware"], self._antwort
        )
        if fehler == "cannot_connect":
            # der Nutzer darf es im selben Formular noch einmal versuchen
            zeige = self._zeige_ergebnis if schritt == "result" else self._zeige_mitschnitt
            return zeige({"base": "cannot_connect"})
        if fehler == "reauth_needed":
            self._get_entry().async_start_reauth(self.hass)
        if fehler:
            return self.async_abort(reason=fehler, description_placeholders={"name": self._name})
        return self.async_create_entry(
            title=self._name,
            data=bambu_daten(
                self._serial,
                self._ip,
                self._code,
                self._model,
                self._lesung["certs"],
                self._record,
                self._antwort.get("cloud") is True,
            ),
            unique_id=self._serial,
            description_placeholders={"name": self._name},
        )

    # Neu verbinden

    async def async_step_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if abbruch := self._nicht_geladen():
            return abbruch
        sub = self._get_reconfigure_subentry()
        if vendor_von(sub) == VENDOR_KLIPPER:
            return await self.async_step_klipper_reconfigure()
        if vendor_von(sub) == VENDOR_CREALITY:
            return await self.async_step_creality_reconfigure()
        if vendor_von(sub) == VENDOR_PRUSA:
            return await self.async_step_prusa_reconfigure()
        self._serial = sub.data[CONF_SERIAL]
        self._formular = "reconfigure"
        fehler: dict[str, str] = {}
        if user_input is not None:
            self._host = user_input[CONF_HOST].strip()
            if await self._host_aufloesen(self._host):
                self._code = user_input.get(CONF_ACCESS_CODE, "").strip()
                if self._code or (self._cloud and await self._code_holen(self._ip)):
                    return await self.async_step_check()
                fehler[CONF_ACCESS_CODE] = "code_missing"
            else:
                fehler[CONF_HOST] = "invalid_host"
        else:
            fehler, self._fehler = self._fehler, {}
            self._host = self._host or sub.data[CONF_HOST]
            await self._cloud_fragen()
        code = vol.Optional(CONF_ACCESS_CODE) if self._cloud else vol.Required(CONF_ACCESS_CODE)
        schema = vol.Schema({vol.Required(CONF_HOST): str, code: PASSWORD})
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(schema, {CONF_HOST: self._host}),
            errors=fehler,
        )

    async def _cloud_fragen(self) -> None:
        """Neu verbinden startet ohne Herstellerwahl: dann fragt der Ablauf die Fähigkeiten selbst."""
        try:
            vendors = (await self._client.get_lan_capabilities()).get("vendors") or {}
        except SpoolyError:
            return
        self._cloud = (vendors.get(VENDOR_BAMBU) or {}).get("cloud") is True

    async def async_step_update(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        entry, sub = self._get_entry(), self._get_reconfigure_subentry()
        neu = {CONF_HOST: self._ip, CONF_ACCESS_CODE: self._code, CONF_CERTS: self._lesung["certs"]}
        gleich = all(sub.data.get(key) == wert for key, wert in neu.items())
        # shortcut: Neuladen des Eintrags gibt es nicht, der Update-Listener startet nur diesen Drucker neu
        result = self.async_update_and_abort(entry, sub, data_updates=neu)
        if gleich:
            # nichts geändert, aber der Nutzer will es noch einmal versuchen, zum Beispiel nach einem abgelehnten Code
            await entry.runtime_data.lan.async_restart(sub.subentry_id)
        return result
