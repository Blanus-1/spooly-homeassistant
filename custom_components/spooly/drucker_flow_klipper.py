"""Drucker hinzufügen für Klipper: im Netz suchen, Moonraker einmal lesen, bei Spooly anmelden.

Die Schritte hängen als Mixin an PrinterSubentryFlow. Adresse und API-Key stehen in keinem Log und keinem Text.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

import voluptuous as vol

from homeassistant.components.zeroconf import async_get_async_instance
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntry, SubentryFlowResult
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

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
    CONF_API_KEY,
    CONF_HOST,
    CONF_HOSTNAME,
    CONF_MODEL,
    CONF_PORT,
    CONF_PRINTER,
    CONF_PRINTER_KEY,
    CONF_RECORD,
    CONF_RECORD_PRINTS,
    CONF_VENDOR,
    DEFAULT_MOONRAKER_PORT,
    MANUAL,
    MAX_NAME,
    RECORD_PRINTS,
    VENDOR_KLIPPER,
)
from .lan_manager import drucker_subentries
from .lokal import klipper_suche
from .lokal.klipper_stand import OBJEKTE, info_felder, modell, zaehle_extruder
from .lokal.moonraker import KeineDaten, Moonraker, NichtErreichbar, SchluesselFalsch

_LOGGER = logging.getLogger(__name__)

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
PORT = vol.All(vol.Coerce(int), vol.Range(min=1, max=65535))


async def anmelden_klipper(
    client: SpoolyClient, key: str, name: str, hostname: str | None, firmware: str | None
) -> str | None:
    """Meldet den Drucker bei Spooly an. None bei Erfolg, sonst der Grund für Fehler oder Abbruch."""
    try:
        await client.register_klipper_printer(key, name, hostname, firmware)
    except SpoolyApiDisabledError:
        return "not_enabled"
    except SpoolyScopeError:
        # die Verbindung hat das Recht Mitlesen nicht, die neue Anmeldung bringt es
        return "reauth_needed"
    except SpoolyHttpError as err:
        if err.status == 409 and err.code in ("bridge_active", "printer_limit"):
            return err.code
        if err.status == 409 and err.code == "cloud_active":
            return "klipper_cloud_active"
        _LOGGER.warning("Spooly did not accept the printer (%s)", err)
        return "unknown"
    except (SpoolyConnectionError, SpoolyBusyError):
        return "cannot_connect"
    except SpoolyError as err:
        _LOGGER.warning("Registering the printer at Spooly failed (%s)", type(err).__name__)
        return "unknown"
    return None


async def klipper_lesen(
    hass: HomeAssistant, ip: str, port: int, api_key: str
) -> tuple[dict[str, Any], dict[str, str]]:
    """Liest den Drucker einmal. (Lesung, {}) bei Erfolg, sonst ({}, Fehler fürs Formular).

    Die Lesung hat hostname, firmware, koepfe und model.
    """
    moon = Moonraker(async_get_clientsession(hass), ip, port, api_key or None)
    try:
        info = await moon.get("/printer/info")
        liste = await moon.get("/printer/objects/list")
        abfrage = await moon.get("/printer/objects/query", OBJEKTE)
    except NichtErreichbar:
        return {}, {CONF_HOST: "cannot_reach"}
    except SchluesselFalsch:
        return {}, {CONF_API_KEY: "wrong_key"}
    except KeineDaten:
        return {}, {"base": "klipper_no_data"}
    except Exception as err:  # noqa: BLE001 - nur der Typ ins Log, die Meldung könnte eine Adresse enthalten
        _LOGGER.warning("Reading the printer failed (%s)", type(err).__name__)
        return {}, {"base": "unknown"}
    koepfe = zaehle_extruder(liste)
    if not isinstance(info, dict) or not isinstance(abfrage, dict) or koepfe is None:
        return {}, {"base": "klipper_no_data"}
    hostname, firmware = info_felder(info)
    return {"hostname": hostname, "firmware": firmware, "koepfe": koepfe, "model": modell(hostname, firmware)}, {}


def klipper_vorhanden(entry: ConfigEntry) -> set[tuple[Any, Any]]:
    """(Adresse, Port) der Klipper-Drucker, die dieser Eintrag schon liest."""
    return {
        (sub.data.get(CONF_HOST), sub.data.get(CONF_PORT, DEFAULT_MOONRAKER_PORT))
        for sub in drucker_subentries(entry, VENDOR_KLIPPER).values()
    }


def klipper_hostnamen(entry: ConfigEntry) -> set[str]:
    """Die Moonraker-Hostnamen (klein geschrieben) der Klipper-Drucker dieses Eintrags, soweit gemerkt."""
    return {
        sub.data[CONF_HOSTNAME].lower()
        for sub in drucker_subentries(entry, VENDOR_KLIPPER).values()
        if sub.data.get(CONF_HOSTNAME)
    }


def klipper_daten(
    key: str, ip: str, port: int, model: str | None, hostname: str | None, api_key: str, aufzeichnen: bool
) -> dict[str, Any]:
    """Die Daten des Unter-Eintrags eines neuen Klipper-Druckers."""
    daten: dict[str, Any] = {
        CONF_VENDOR: VENDOR_KLIPPER,
        CONF_PRINTER_KEY: key,
        CONF_HOST: ip,
        CONF_PORT: port,
        CONF_MODEL: model,
        CONF_RECORD_PRINTS: RECORD_PRINTS if aufzeichnen else 0,
    }
    if hostname:
        daten[CONF_HOSTNAME] = hostname
    if api_key:
        daten[CONF_API_KEY] = api_key
    return daten


class KlipperSchritte:
    """Die Schritte für Klipper-Drucker, neu und neu verbunden."""

    # Eingaben und Lesung, der API-Key bleibt nur hier im Speicher
    _port: int = DEFAULT_MOONRAKER_PORT
    _api_key = ""
    _key = ""
    _hostname: str | None = None
    _firmware: str | None = None
    _koepfe = 0
    _verified_klipper: tuple[str, ...] = ()
    _nichts_gefunden = False

    # Suche

    async def _klipper_suche(self) -> list[dict[str, Any]]:
        try:
            # die gemeinsame Instanz von Home Assistant, kein zweiter mDNS-Dienst
            zc = (await async_get_async_instance(self.hass)).zeroconf
            funde = await klipper_suche.suche(zc)
        except Exception as err:  # noqa: BLE001 - eine misslungene Suche heißt nur: nichts gefunden
            _LOGGER.debug("Printer search failed: %s", type(err).__name__)
            return []
        vorhanden = klipper_vorhanden(self._get_entry())
        return [f for f in funde if (f["host"], f["port"]) not in vorhanden]

    async def async_step_klipper_search(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if self._task is None:
            self._task = self.hass.async_create_task(self._klipper_suche())
            return self.async_show_progress(
                step_id="klipper_search", progress_action="klipper_search", progress_task=self._task
            )
        if not self._task.done():
            return self.async_show_progress(
                step_id="klipper_search", progress_action="klipper_search", progress_task=self._task
            )
        self._treffer, self._task = self._task.result(), None
        self._nichts_gefunden = not self._treffer
        return self.async_show_progress_done(next_step_id="klipper_pick" if self._treffer else "klipper_manual")

    async def async_step_klipper_pick(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is not None:
            gewaehlt = user_input[CONF_PRINTER]
            self._fund = self._treffer[int(gewaehlt)] if gewaehlt.isdigit() else None
            return await self.async_step_klipper_manual()
        optionen = []
        for i, fund in enumerate(self._treffer):
            adresse = f"{fund['host']}:{fund['port']}"
            label = f"{fund['name']} ({adresse})" if fund["name"] else adresse
            optionen.append(SelectOptionDict(value=str(i), label=label))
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
            step_id="klipper_pick", data_schema=schema, description_placeholders={"count": str(len(self._treffer))}
        )

    # Adresse, Port und API-Key

    async def async_step_klipper_manual(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        self._formular = "klipper_manual"
        fehler: dict[str, str] = {}
        if user_input is not None:
            self._host, self._port = user_input[CONF_HOST].strip(), user_input[CONF_PORT]
            if not await self._host_aufloesen(self._host):
                fehler[CONF_HOST] = "invalid_host"
            elif (self._ip, self._port) in klipper_vorhanden(self._get_entry()):
                return self.async_abort(reason="already_configured")
            else:
                self._api_key = (user_input.get(CONF_API_KEY) or "").strip()
                return await self.async_step_klipper_check()
        else:
            fehler, self._fehler = self._fehler, {}
            if not self._host and self._fund:
                self._host, self._port = self._fund["host"], self._fund["port"]
            if self._nichts_gefunden:
                self._nichts_gefunden = False
                fehler = fehler or {"base": "klipper_none_found"}
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_PORT, default=DEFAULT_MOONRAKER_PORT): PORT,
                vol.Optional(CONF_API_KEY): PASSWORD,
            }
        )
        return self.async_show_form(
            step_id="klipper_manual",
            data_schema=self.add_suggested_values_to_schema(schema, {CONF_HOST: self._host, CONF_PORT: self._port}),
            errors=fehler,
        )

    # Einmal lesen

    async def _klipper_lesen(self) -> dict[str, str]:
        lesung, fehler = await klipper_lesen(self.hass, self._ip, self._port, self._api_key)
        if not fehler:
            self._hostname, self._firmware = lesung["hostname"], lesung["firmware"]
            self._koepfe, self._model = lesung["koepfe"], lesung["model"]
        return fehler

    async def async_step_klipper_check(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if self._task is None:
            self._task = self.hass.async_create_task(self._klipper_lesen())
            return self.async_show_progress(step_id="klipper_check", progress_action="check", progress_task=self._task)
        if not self._task.done():
            return self.async_show_progress(step_id="klipper_check", progress_action="check", progress_task=self._task)
        fehler, self._task = self._task.result(), None
        if fehler.get("base") == "unknown":
            return self.async_show_progress_done(next_step_id="unknown")
        if fehler:
            self._fehler = fehler
            return self.async_show_progress_done(next_step_id=self._formular)
        if self.source == SOURCE_RECONFIGURE:
            return self.async_show_progress_done(next_step_id="klipper_update")
        return self.async_show_progress_done(next_step_id="klipper_result")

    # Ergebnis und Name

    def _zeige_klipper_ergebnis(self, fehler: dict[str, str]) -> SubentryFlowResult:
        name = self._name or (self._fund or {}).get("name") or self._model
        schema = vol.Schema({vol.Required(CONF_NAME): str})
        return self.async_show_form(
            step_id="klipper_result",
            data_schema=self.add_suggested_values_to_schema(schema, {CONF_NAME: name}),
            description_placeholders={
                "model": self._model,
                "firmware": self._firmware or "?",
                "heads": str(self._koepfe),
            },
            errors=fehler,
        )

    async def async_step_klipper_result(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        fehler: dict[str, str] = {}
        if user_input is not None:
            self._name = user_input[CONF_NAME].strip()
            if not 1 <= len(self._name) <= MAX_NAME:
                fehler[CONF_NAME] = "invalid_name"
            elif self._model in self._verified_klipper:
                return await self._klipper_anmelden("klipper_result")
            else:
                return await self.async_step_klipper_record()
        return self._zeige_klipper_ergebnis(fehler)

    async def async_step_klipper_record(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is not None:
            self._record = user_input[CONF_RECORD] == "yes"
            return await self._klipper_anmelden("klipper_record")
        return self._zeige_mitschnitt({}, "klipper_record")

    # Anmelden bei Spooly

    async def _klipper_anmelden(self, schritt: str) -> SubentryFlowResult:
        # bei einem zweiten Versuch bleibt es derselbe Schlüssel
        self._key = self._key or secrets.token_hex(16)
        fehler = await anmelden_klipper(self._client, self._key, self._name, self._hostname, self._firmware)
        if fehler == "cannot_connect":
            # der Nutzer darf es im selben Formular noch einmal versuchen
            if schritt == "klipper_result":
                return self._zeige_klipper_ergebnis({"base": "cannot_connect"})
            return self._zeige_mitschnitt({"base": "cannot_connect"}, schritt)
        if fehler == "reauth_needed":
            self._get_entry().async_start_reauth(self.hass)
        if fehler:
            return self.async_abort(reason=fehler, description_placeholders={"name": self._name})
        daten = klipper_daten(
            self._key, self._ip, self._port, self._model, self._hostname, self._api_key, self._record
        )
        return self.async_create_entry(
            title=self._name,
            data=daten,
            unique_id=self._key,
            description_placeholders={"name": self._name},
        )

    # Neu verbinden

    async def async_step_klipper_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        sub = self._get_reconfigure_subentry()
        self._formular = "klipper_reconfigure"
        fehler: dict[str, str] = {}
        if user_input is not None:
            self._host, self._port = user_input[CONF_HOST].strip(), user_input[CONF_PORT]
            if await self._host_aufloesen(self._host):
                # leer heißt: den gespeicherten Key behalten
                self._api_key = (user_input.get(CONF_API_KEY) or "").strip() or sub.data.get(CONF_API_KEY, "")
                return await self.async_step_klipper_check()
            fehler[CONF_HOST] = "invalid_host"
        else:
            fehler, self._fehler = self._fehler, {}
            if not self._host:
                self._host, self._port = sub.data[CONF_HOST], sub.data.get(CONF_PORT, DEFAULT_MOONRAKER_PORT)
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_PORT, default=DEFAULT_MOONRAKER_PORT): PORT,
                vol.Optional(CONF_API_KEY): PASSWORD,
            }
        )
        return self.async_show_form(
            step_id="klipper_reconfigure",
            data_schema=self.add_suggested_values_to_schema(schema, {CONF_HOST: self._host, CONF_PORT: self._port}),
            errors=fehler,
        )

    async def async_step_klipper_update(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        entry, sub = self._get_entry(), self._get_reconfigure_subentry()
        neu: dict[str, Any] = {CONF_HOST: self._ip, CONF_PORT: self._port}
        if self._api_key:
            neu[CONF_API_KEY] = self._api_key
        gleich = all(sub.data.get(key) == wert for key, wert in neu.items())
        result = self.async_update_and_abort(entry, sub, data_updates=neu)
        if gleich:
            # nichts geändert, aber der Nutzer will es noch einmal versuchen, zum Beispiel nach einem abgelehnten Key
            await entry.runtime_data.lan.async_restart(sub.subentry_id)
        return result
