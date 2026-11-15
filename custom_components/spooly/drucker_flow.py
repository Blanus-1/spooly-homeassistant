"""Drucker hinzufügen: Hersteller wählen, im Netz suchen, einmal lesen, bei Spooly anmelden.

Adresse, Zugangscode, Zertifikat und Seriennummer stehen in keinem Log und keinem Text des Ablaufs.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState, ConfigSubentryFlow, SubentryFlowResult
from homeassistant.const import CONF_NAME
from homeassistant.helpers.selector import SelectOptionDict, SelectSelector, SelectSelectorConfig, SelectSelectorMode
from homeassistant.helpers.translation import async_get_translations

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
    CONF_HOST,
    CONF_MODEL,
    CONF_PRINTER,
    CONF_RECORD,
    CONF_RECORD_PRINTS,
    CONF_SERIAL,
    CONF_VENDOR,
    DOMAIN,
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
from .lan_manager import vendor_von
from .lokal.bambu_mqtt import SERIAL, CodeFalsch, KeineDaten, NichtErreichbar, ZertifikatAnders, einmal_lesen
from .lokal.bambu_stand import IM_DRUCK, zusammenfassung
from .lokal.bambu_suche import suche
from .lokal.tls import aufloesen

_LOGGER = logging.getLogger(__name__)

BEREIT = ("IDLE", "FINISH", "FAILED")


async def anmelden(client: SpoolyClient, serial: str, name: str, model: str | None, firmware: str | None) -> str | None:
    """Meldet den Drucker bei Spooly an. None bei Erfolg, sonst der Grund für Fehler oder Abbruch."""
    try:
        await client.register_bambu_printer(serial, name, model, firmware)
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

    @property
    def _client(self) -> SpoolyClient:
        return self._get_entry().runtime_data.client

    def _nicht_geladen(self) -> SubentryFlowResult | None:
        if self._get_entry().state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        return None

    async def _worte(self) -> dict[str, str]:
        """Die Wörter aus dem Auswahlfeld `word` in der Sprache von Home Assistant."""
        alle = await async_get_translations(self.hass, self.hass.config.language, "selector", [DOMAIN])
        prefix = f"component.{DOMAIN}.selector.word.options."
        return {key.removeprefix(prefix): text for key, text in alle.items() if key.startswith(prefix)}

    def _vorhandene(self) -> set[str]:
        return {sub.data.get(CONF_SERIAL, "").upper() for sub in self._get_entry().subentries.values()}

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
            funde = await self.hass.async_add_executor_job(suche)
        except Exception as err:  # noqa: BLE001 - eine misslungene Suche heißt nur: nichts gefunden
            _LOGGER.debug("Printer search failed: %s", type(err).__name__)
            return []
        vorhanden = self._vorhandene()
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
            return await self.async_step_details()
        worte = await self._worte()
        optionen = []
        for fund in self._treffer:
            status = worte["verified"] if fund["model"] in self._verified else worte["beta"]
            if fund["name"]:
                label = f"{fund['name']} ({fund['model'] or worte['printer']} · {fund['ip']})"
            else:
                label = f"{fund['model'] or worte['printer']} ({fund['ip']})"
            optionen.append(SelectOptionDict(value=fund["serial"], label=f"{label} · {status}"))
        optionen.append(SelectOptionDict(value=MANUAL, label=worte["manual"]))
        schema = vol.Schema(
            {
                vol.Required(CONF_PRINTER, default=optionen[0]["value"]): SelectSelector(
                    SelectSelectorConfig(options=optionen, mode=SelectSelectorMode.LIST)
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
            elif serial.upper() in self._vorhandene():
                return self.async_abort(reason="already_configured")
            elif not await self._host_aufloesen(host):
                fehler[CONF_HOST] = "invalid_host"
            else:
                self._code = user_input[CONF_ACCESS_CODE].strip()
                return await self.async_step_check()
        else:
            fehler, self._fehler = self._fehler, {}
            if not self._host and self._fund:
                self._host = self._fund["ip"]
        felder: dict[Any, Any] = {vol.Required(CONF_HOST): str}
        if manuell:
            felder[vol.Required(CONF_SERIAL)] = str
        felder[vol.Required(CONF_ACCESS_CODE)] = PASSWORD
        return self.async_show_form(
            step_id=schritt,
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(felder), {CONF_HOST: self._host, CONF_SERIAL: self._serial}
            ),
            errors=fehler,
        )

    # Einmal lesen

    async def _lesen(self) -> dict[str, str]:
        """Liest den Drucker einmal. Leer bei Erfolg, sonst die Fehler fürs Formular."""
        try:
            self._lesung = await self.hass.async_add_executor_job(
                einmal_lesen, self._ip, self._serial, self._code
            )
        except CodeFalsch:
            return {CONF_ACCESS_CODE: "wrong_code"}
        except (NichtErreichbar, ZertifikatAnders):
            return {CONF_HOST: "cannot_reach"}
        except KeineDaten:
            return {"base": "no_data"}
        except Exception as err:  # noqa: BLE001 - nur der Typ ins Log, die Meldung könnte eine Adresse enthalten
            _LOGGER.warning("Reading the printer failed (%s)", type(err).__name__)
            return {"base": "unknown"}
        return {}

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

    def _zeige_ergebnis(self, worte: dict[str, str], fehler: dict[str, str]) -> SubentryFlowResult:
        info = self._info
        zustand = info["zustand"]
        if zustand in BEREIT:
            zustand = worte["ready"]
        elif zustand in IM_DRUCK:
            zustand = worte["printing"]
        plaetze = (
            worte["with_ams"].format(ams=info["ams"], slots=info["plaetze"])
            if info["ams"]
            else worte["without_ams"]
        )
        fund = self._fund or {}
        name = self._name or fund.get("name") or self._model or "Bambu Lab"
        schema = vol.Schema({vol.Required(CONF_NAME): str})
        return self.async_show_form(
            step_id="result",
            data_schema=self.add_suggested_values_to_schema(schema, {CONF_NAME: name}),
            description_placeholders={
                "model": self._model or "Bambu Lab",
                "status": worte["verified"] if self._ist_geprueft else worte["beta"],
                "slots": plaetze,
                "firmware": info["firmware"] or worte["unknown"],
                "state": zustand or worte["unknown"],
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
        return self._zeige_ergebnis(await self._worte(), fehler)

    # Mitschnitt, nur bei Beta

    def _zeige_mitschnitt(
        self, worte: dict[str, str], fehler: dict[str, str], schritt: str = "record"
    ) -> SubentryFlowResult:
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
            description_placeholders={"model": self._model or worte["printer"]},
            errors=fehler,
        )

    async def async_step_record(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is not None:
            self._record = user_input[CONF_RECORD] == "yes"
            return await self._anmelden("record")
        return self._zeige_mitschnitt(await self._worte(), {})

    # Anmelden bei Spooly

    async def _anmelden(self, schritt: str) -> SubentryFlowResult:
        fehler = await anmelden(self._client, self._serial, self._name, self._model, self._info["firmware"])
        if fehler == "cannot_connect":
            # der Nutzer darf es im selben Formular noch einmal versuchen
            worte = await self._worte()
            zeige = self._zeige_ergebnis if schritt == "result" else self._zeige_mitschnitt
            return zeige(worte, {"base": "cannot_connect"})
        if fehler == "reauth_needed":
            self._get_entry().async_start_reauth(self.hass)
        if fehler:
            return self.async_abort(reason=fehler, description_placeholders={"name": self._name})
        return self.async_create_entry(
            title=self._name,
            data={
                CONF_VENDOR: VENDOR_BAMBU,
                CONF_SERIAL: self._serial,
                CONF_HOST: self._ip,
                CONF_ACCESS_CODE: self._code,
                CONF_MODEL: self._model,
                CONF_CERTS: self._lesung["certs"],
                CONF_RECORD_PRINTS: RECORD_PRINTS if self._record else 0,
            },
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
                self._code = user_input[CONF_ACCESS_CODE].strip()
                return await self.async_step_check()
            fehler[CONF_HOST] = "invalid_host"
        else:
            fehler, self._fehler = self._fehler, {}
            self._host = self._host or sub.data[CONF_HOST]
        schema = vol.Schema({vol.Required(CONF_HOST): str, vol.Required(CONF_ACCESS_CODE): PASSWORD})
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(schema, {CONF_HOST: self._host}),
            errors=fehler,
        )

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
