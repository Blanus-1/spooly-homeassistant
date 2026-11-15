"""Drucker hinzufügen für Creality (K1, K2): Adresse eingeben, den Drucker einmal lesen, bei Spooly anmelden.

Die Schritte hängen als Mixin an PrinterSubentryFlow. Der Drucker bietet seinen WebSocket ohne Zugangsdaten an, es gibt
darum weder eine Suche im Netz noch Passwörter. Die Adresse steht in keinem Log und keinem Text.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import SOURCE_RECONFIGURE, SubentryFlowResult
from homeassistant.const import CONF_NAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession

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
    CONF_HOST,
    CONF_MODEL,
    CONF_PORT,
    CONF_PRINTER_KEY,
    CONF_RECORD,
    CONF_RECORD_PRINTS,
    CONF_VENDOR,
    DEFAULT_CREALITY_PORT,
    MAX_NAME,
    RECORD_PRINTS,
    VENDOR_CREALITY,
)
from .drucker_flow_klipper import PORT
from .lan_manager import drucker_subentries
from .lokal.creality_stand import lies, modellname
from .lokal.creality_ws import einmal_lesen
from .lokal.klipper_stand import MAX_KOEPFE, info_felder
from .lokal.moonraker import KeineDaten, NichtErreichbar

_LOGGER = logging.getLogger(__name__)


async def anmelden_creality(
    client: SpoolyClient, key: str, name: str, hostname: str | None, model: str | None
) -> str | None:
    """Meldet den Drucker bei Spooly an. None bei Erfolg, sonst der Grund für Fehler oder Abbruch."""
    try:
        await client.register_creality_printer(key, name, hostname, None, model)
    except SpoolyApiDisabledError:
        return "not_enabled"
    except SpoolyScopeError:
        # die Verbindung hat das Recht Mitlesen nicht, die neue Anmeldung bringt es
        return "reauth_needed"
    except SpoolyHttpError as err:
        if err.status == 409 and err.code in ("bridge_active", "printer_limit"):
            return err.code
        if err.status == 409 and err.code == "cloud_active":
            return "creality_cloud_active"
        _LOGGER.warning("Spooly did not accept the printer (%s)", err)
        return "unknown"
    except (SpoolyConnectionError, SpoolyBusyError):
        return "cannot_connect"
    except SpoolyError as err:
        _LOGGER.warning("Registering the printer at Spooly failed (%s)", type(err).__name__)
        return "unknown"
    return None


class CrealitySchritte:
    """Die Schritte für Creality-Drucker, neu und neu verbunden."""

    _ws_port: int = DEFAULT_CREALITY_PORT
    _verified_creality: tuple[str, ...] = ()
    # CFS-Einheiten und Plätze, wie der Drucker sie meldet
    _cfs = 0
    _plaetze = 1

    def _creality_vorhanden(self) -> set[tuple[Any, Any]]:
        return {
            (sub.data.get(CONF_HOST), sub.data.get(CONF_PORT, DEFAULT_CREALITY_PORT))
            for sub in drucker_subentries(self._get_entry(), VENDOR_CREALITY).values()
        }

    # Adresse und Port

    async def async_step_creality_manual(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        self._formular = "creality_manual"
        fehler: dict[str, str] = {}
        if user_input is not None:
            self._host, self._ws_port = user_input[CONF_HOST].strip(), user_input[CONF_PORT]
            if not await self._host_aufloesen(self._host):
                fehler[CONF_HOST] = "invalid_host"
            elif (self._ip, self._ws_port) in self._creality_vorhanden():
                return self.async_abort(reason="already_configured")
            else:
                return await self.async_step_creality_check()
        else:
            fehler, self._fehler = self._fehler, {}
        schema = vol.Schema({vol.Required(CONF_HOST): str, vol.Required(CONF_PORT, default=DEFAULT_CREALITY_PORT): PORT})
        return self.async_show_form(
            step_id="creality_manual",
            data_schema=self.add_suggested_values_to_schema(schema, {CONF_HOST: self._host, CONF_PORT: self._ws_port}),
            errors=fehler,
        )

    # Einmal lesen

    async def _creality_lesen(self) -> dict[str, str]:
        """Liest den Drucker einmal. Leer bei Erfolg, sonst die Fehler fürs Formular."""
        try:
            roh = await einmal_lesen(async_get_clientsession(self.hass), self._ip, self._ws_port)
        except NichtErreichbar:
            return {CONF_HOST: "cannot_reach"}
        except KeineDaten:
            return {"base": "creality_no_data"}
        except Exception as err:  # noqa: BLE001 - nur der Typ ins Log, die Meldung könnte eine Adresse enthalten
            _LOGGER.warning("Reading the printer failed (%s)", type(err).__name__)
            return {"base": "unknown"}
        gelesen = lies(roh)
        self._hostname = info_felder({"hostname": gelesen["hostname"]})[0]
        self._model = modellname(gelesen)
        self._cfs = len([b for b in gelesen["boxes"] if b["box"] >= 1][: MAX_KOEPFE // 4])
        self._plaetze = 4 * self._cfs or 1
        return {}

    async def async_step_creality_check(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if self._task is None:
            self._task = self.hass.async_create_task(self._creality_lesen())
            return self.async_show_progress(step_id="creality_check", progress_action="check", progress_task=self._task)
        if not self._task.done():
            return self.async_show_progress(step_id="creality_check", progress_action="check", progress_task=self._task)
        fehler, self._task = self._task.result(), None
        if fehler.get("base") == "unknown":
            return self.async_show_progress_done(next_step_id="unknown")
        if fehler:
            self._fehler = fehler
            return self.async_show_progress_done(next_step_id=self._formular)
        if self.source == SOURCE_RECONFIGURE:
            return self.async_show_progress_done(next_step_id="creality_update")
        return self.async_show_progress_done(next_step_id="creality_result")

    # Ergebnis und Name

    def _zeige_creality_ergebnis(self, worte: dict[str, str], fehler: dict[str, str]) -> SubentryFlowResult:
        name = self._name or self._hostname or self._model or "Creality"
        schema = vol.Schema({vol.Required(CONF_NAME): str})
        return self.async_show_form(
            step_id="creality_result",
            data_schema=self.add_suggested_values_to_schema(schema, {CONF_NAME: name}),
            description_placeholders={
                "model": self._model or "Creality",
                "status": worte["verified"] if self._model in self._verified_creality else worte["beta"],
                "cfs": str(self._cfs),
                "slots": str(self._plaetze),
            },
            errors=fehler,
        )

    async def async_step_creality_result(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        fehler: dict[str, str] = {}
        if user_input is not None:
            self._name = user_input[CONF_NAME].strip()
            if not 1 <= len(self._name) <= MAX_NAME:
                fehler[CONF_NAME] = "invalid_name"
            elif self._model in self._verified_creality:
                return await self._creality_anmelden("creality_result")
            else:
                return await self.async_step_creality_record()
        return self._zeige_creality_ergebnis(await self._worte(), fehler)

    async def async_step_creality_record(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is not None:
            self._record = user_input[CONF_RECORD] == "yes"
            return await self._creality_anmelden("creality_record")
        return self._zeige_mitschnitt(await self._worte(), {}, "creality_record")

    # Anmelden bei Spooly

    async def _creality_anmelden(self, schritt: str) -> SubentryFlowResult:
        # bei einem zweiten Versuch bleibt es derselbe Schlüssel
        self._key = self._key or secrets.token_hex(16)
        fehler = await anmelden_creality(self._client, self._key, self._name, self._hostname, self._model)
        if fehler == "cannot_connect":
            # der Nutzer darf es im selben Formular noch einmal versuchen
            worte = await self._worte()
            if schritt == "creality_result":
                return self._zeige_creality_ergebnis(worte, {"base": "cannot_connect"})
            return self._zeige_mitschnitt(worte, {"base": "cannot_connect"}, schritt)
        if fehler == "reauth_needed":
            self._get_entry().async_start_reauth(self.hass)
        if fehler:
            return self.async_abort(reason=fehler, description_placeholders={"name": self._name})
        daten = {
            CONF_VENDOR: VENDOR_CREALITY,
            CONF_PRINTER_KEY: self._key,
            CONF_HOST: self._ip,
            CONF_PORT: self._ws_port,
            CONF_RECORD_PRINTS: RECORD_PRINTS if self._record else 0,
        }
        if self._model:
            daten[CONF_MODEL] = self._model
        return self.async_create_entry(
            title=self._name,
            data=daten,
            unique_id=self._key,
            description_placeholders={"name": self._name},
        )

    # Neu verbinden

    async def async_step_creality_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        sub = self._get_reconfigure_subentry()
        self._formular = "creality_reconfigure"
        fehler: dict[str, str] = {}
        if user_input is not None:
            self._host, self._ws_port = user_input[CONF_HOST].strip(), user_input[CONF_PORT]
            if await self._host_aufloesen(self._host):
                return await self.async_step_creality_check()
            fehler[CONF_HOST] = "invalid_host"
        else:
            fehler, self._fehler = self._fehler, {}
            if not self._host:
                self._host, self._ws_port = sub.data[CONF_HOST], sub.data.get(CONF_PORT, DEFAULT_CREALITY_PORT)
        schema = vol.Schema({vol.Required(CONF_HOST): str, vol.Required(CONF_PORT, default=DEFAULT_CREALITY_PORT): PORT})
        return self.async_show_form(
            step_id="creality_reconfigure",
            data_schema=self.add_suggested_values_to_schema(schema, {CONF_HOST: self._host, CONF_PORT: self._ws_port}),
            errors=fehler,
        )

    async def async_step_creality_update(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        entry, sub = self._get_entry(), self._get_reconfigure_subentry()
        neu = {CONF_HOST: self._ip, CONF_PORT: self._ws_port}
        gleich = all(sub.data.get(key) == wert for key, wert in neu.items())
        result = self.async_update_and_abort(entry, sub, data_updates=neu)
        if gleich:
            # nichts geändert, aber der Nutzer will es noch einmal versuchen
            await entry.runtime_data.lan.async_restart(sub.subentry_id)
        return result
