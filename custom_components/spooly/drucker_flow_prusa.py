"""Drucker hinzufügen für Prusa (PrusaLink): Adresse und Zugang eingeben, den Drucker einmal lesen, bei Spooly anmelden.

Die Schritte hängen als Mixin an PrinterSubentryFlow. Es gibt keine Suche im Netz. PrusaLink nennt weder Modell noch
Zahl der Werkzeuge, darum wählt der Nutzer beides im Formular. Adresse und Zugang stehen in keinem Log und keinem Text.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import SOURCE_RECONFIGURE, SubentryFlowResult
from homeassistant.const import CONF_NAME, CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import SelectSelector, SelectSelectorConfig, SelectSelectorMode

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
    CONF_MODEL,
    CONF_PORT,
    CONF_PRINTER_KEY,
    CONF_RECORD,
    CONF_RECORD_PRINTS,
    CONF_TOOLS,
    CONF_VENDOR,
    DEFAULT_PRUSA_PORT,
    DEFAULT_PRUSA_USER,
    MAX_NAME,
    MAX_TOOLS,
    PRUSA_MODELS,
    RECORD_PRINTS,
    VENDOR_PRUSA,
)
from .drucker_flow_klipper import PASSWORD, PORT
from .lan_manager import drucker_subentries
from .lokal.moonraker import KeineDaten, NichtErreichbar, SchluesselFalsch
from .lokal.prusa_stand import kennung
from .lokal.prusalink import PrusaLink

_LOGGER = logging.getLogger(__name__)

TOOLS = vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_TOOLS))
ZUGANG = (CONF_API_KEY, CONF_USERNAME, CONF_PASSWORD)


async def anmelden_prusa(
    client: SpoolyClient, key: str, name: str, hostname: str | None, firmware: str | None, model: str | None
) -> str | None:
    """Meldet den Drucker bei Spooly an. None bei Erfolg, sonst der Grund für Fehler oder Abbruch."""
    try:
        await client.register_prusa_printer(key, name, hostname, firmware, model)
    except SpoolyApiDisabledError:
        return "not_enabled"
    except SpoolyScopeError:
        # die Verbindung hat das Recht Mitlesen nicht, die neue Anmeldung bringt es
        return "reauth_needed"
    except SpoolyHttpError as err:
        if err.status == 409 and err.code in ("bridge_active", "printer_limit"):
            return err.code
        if err.status == 409 and err.code == "cloud_active":
            return "prusa_cloud_active"
        _LOGGER.warning("Spooly did not accept the printer (%s)", err)
        return "unknown"
    except (SpoolyConnectionError, SpoolyBusyError):
        return "cannot_connect"
    except SpoolyError as err:
        _LOGGER.warning("Registering the printer at Spooly failed (%s)", type(err).__name__)
        return "unknown"
    return None


class PrusaSchritte:
    """Die Schritte für Prusa-Drucker, neu und neu verbunden."""

    # Eingaben, Benutzer, Passwort und API-Key (_api_key aus KlipperSchritte) bleiben nur hier im Speicher
    _prusa_port: int = DEFAULT_PRUSA_PORT
    _benutzer = ""
    _passwort = ""
    _werkzeuge = 1
    _modellwahl: str | None = None
    _vorschlag: str | None = None
    _verified_prusa: tuple[str, ...] = ()

    def _prusa_vorhanden(self) -> set[tuple[Any, Any]]:
        return {
            (sub.data.get(CONF_HOST), sub.data.get(CONF_PORT, DEFAULT_PRUSA_PORT))
            for sub in drucker_subentries(self._get_entry(), VENDOR_PRUSA).values()
        }

    def _zugang(self) -> dict[str, str]:
        """Was der Unter-Eintrag über den Zugang speichert: entweder der API-Key oder Benutzer und Passwort."""
        if self._api_key:
            return {CONF_API_KEY: self._api_key}
        zugang = {CONF_USERNAME: self._benutzer or DEFAULT_PRUSA_USER}
        if self._passwort:
            zugang[CONF_PASSWORD] = self._passwort
        return zugang

    # Adresse, Port und Zugang

    async def async_step_prusa_manual(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        self._formular = "prusa_manual"
        fehler: dict[str, str] = {}
        if user_input is not None:
            self._host, self._prusa_port = user_input[CONF_HOST].strip(), user_input[CONF_PORT]
            self._benutzer = (user_input.get(CONF_USERNAME) or "").strip()
            self._passwort = user_input.get(CONF_PASSWORD) or ""
            self._api_key = (user_input.get(CONF_API_KEY) or "").strip()
            self._modellwahl, self._werkzeuge = user_input[CONF_MODEL], user_input[CONF_TOOLS]
            self._model = f"Prusa {self._modellwahl}"
            if not await self._host_aufloesen(self._host):
                fehler[CONF_HOST] = "invalid_host"
            elif (self._ip, self._prusa_port) in self._prusa_vorhanden():
                return self.async_abort(reason="already_configured")
            else:
                return await self.async_step_prusa_check()
        else:
            fehler, self._fehler = self._fehler, {}
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_PORT, default=DEFAULT_PRUSA_PORT): PORT,
                vol.Required(CONF_USERNAME, default=DEFAULT_PRUSA_USER): str,
                vol.Optional(CONF_PASSWORD): PASSWORD,
                vol.Optional(CONF_API_KEY): PASSWORD,
                vol.Required(CONF_MODEL): SelectSelector(
                    SelectSelectorConfig(options=list(PRUSA_MODELS), mode=SelectSelectorMode.DROPDOWN)
                ),
                vol.Required(CONF_TOOLS, default=1): TOOLS,
            }
        )
        vorschlag = {
            CONF_HOST: self._host,
            CONF_PORT: self._prusa_port,
            CONF_USERNAME: self._benutzer or DEFAULT_PRUSA_USER,
            CONF_MODEL: self._modellwahl,
            CONF_TOOLS: self._werkzeuge,
        }
        return self.async_show_form(
            step_id="prusa_manual",
            data_schema=self.add_suggested_values_to_schema(schema, vorschlag),
            errors=fehler,
        )

    # Einmal lesen

    async def _prusa_lesen(self) -> dict[str, str]:
        """Liest den Drucker einmal. Leer bei Erfolg, sonst die Fehler fürs Formular."""
        link = PrusaLink(
            async_get_clientsession(self.hass),
            self._ip,
            self._prusa_port,
            self._api_key or None,
            self._benutzer or DEFAULT_PRUSA_USER,
            self._passwort or None,
        )
        try:
            version = await link.get("/api/version")
            info = await link.get("/api/v1/info")
            status = await link.get("/api/v1/status")
        except NichtErreichbar:
            return {CONF_HOST: "cannot_reach"}
        except SchluesselFalsch:
            return {"base": "prusa_wrong_login"}
        except KeineDaten:
            return {"base": "prusa_no_data"}
        except Exception as err:  # noqa: BLE001 - nur der Typ ins Log, die Meldung könnte eine Adresse enthalten
            _LOGGER.warning("Reading the printer failed (%s)", type(err).__name__)
            return {"base": "unknown"}
        if (
            not isinstance(version, dict)
            or not isinstance(info, dict)
            or not isinstance(status, dict)
            or not isinstance(status.get("printer"), dict)
        ):
            return {"base": "prusa_no_data"}
        self._hostname, self._firmware = kennung(info, version)
        name = info.get("name")
        self._vorschlag = name.strip()[:MAX_NAME] if isinstance(name, str) and name.strip() else None
        return {}

    async def async_step_prusa_check(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if self._task is None:
            self._task = self.hass.async_create_task(self._prusa_lesen())
            return self.async_show_progress(step_id="prusa_check", progress_action="check", progress_task=self._task)
        if not self._task.done():
            return self.async_show_progress(step_id="prusa_check", progress_action="check", progress_task=self._task)
        fehler, self._task = self._task.result(), None
        if fehler.get("base") == "unknown":
            return self.async_show_progress_done(next_step_id="unknown")
        if fehler:
            self._fehler = fehler
            return self.async_show_progress_done(next_step_id=self._formular)
        if self.source == SOURCE_RECONFIGURE:
            return self.async_show_progress_done(next_step_id="prusa_update")
        return self.async_show_progress_done(next_step_id="prusa_result")

    # Ergebnis und Name

    def _zeige_prusa_ergebnis(self, worte: dict[str, str], fehler: dict[str, str]) -> SubentryFlowResult:
        name = self._name or self._vorschlag or self._hostname or self._model
        schema = vol.Schema({vol.Required(CONF_NAME): str})
        return self.async_show_form(
            step_id="prusa_result",
            data_schema=self.add_suggested_values_to_schema(schema, {CONF_NAME: name}),
            description_placeholders={
                "model": self._model or "Prusa",
                "status": worte["verified"] if self._model in self._verified_prusa else worte["beta"],
                "firmware": self._firmware or worte["unknown"],
                "tools": str(self._werkzeuge),
            },
            errors=fehler,
        )

    async def async_step_prusa_result(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        fehler: dict[str, str] = {}
        if user_input is not None:
            self._name = user_input[CONF_NAME].strip()
            if not 1 <= len(self._name) <= MAX_NAME:
                fehler[CONF_NAME] = "invalid_name"
            elif self._model in self._verified_prusa:
                return await self._prusa_anmelden("prusa_result")
            else:
                return await self.async_step_prusa_record()
        return self._zeige_prusa_ergebnis(await self._worte(), fehler)

    async def async_step_prusa_record(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        if user_input is not None:
            self._record = user_input[CONF_RECORD] == "yes"
            return await self._prusa_anmelden("prusa_record")
        return self._zeige_mitschnitt(await self._worte(), {}, "prusa_record")

    # Anmelden bei Spooly

    async def _prusa_anmelden(self, schritt: str) -> SubentryFlowResult:
        # bei einem zweiten Versuch bleibt es derselbe Schlüssel
        self._key = self._key or secrets.token_hex(16)
        fehler = await anmelden_prusa(
            self._client, self._key, self._name, self._hostname, self._firmware, self._model
        )
        if fehler == "cannot_connect":
            # der Nutzer darf es im selben Formular noch einmal versuchen
            worte = await self._worte()
            if schritt == "prusa_result":
                return self._zeige_prusa_ergebnis(worte, {"base": "cannot_connect"})
            return self._zeige_mitschnitt(worte, {"base": "cannot_connect"}, schritt)
        if fehler == "reauth_needed":
            self._get_entry().async_start_reauth(self.hass)
        if fehler:
            return self.async_abort(reason=fehler, description_placeholders={"name": self._name})
        daten = {
            CONF_VENDOR: VENDOR_PRUSA,
            CONF_PRINTER_KEY: self._key,
            CONF_HOST: self._ip,
            CONF_PORT: self._prusa_port,
            CONF_MODEL: self._model,
            CONF_TOOLS: self._werkzeuge,
            CONF_RECORD_PRINTS: RECORD_PRINTS if self._record else 0,
            **self._zugang(),
        }
        return self.async_create_entry(
            title=self._name,
            data=daten,
            unique_id=self._key,
            description_placeholders={"name": self._name},
        )

    # Neu verbinden

    async def async_step_prusa_reconfigure(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        sub = self._get_reconfigure_subentry()
        self._formular = "prusa_reconfigure"
        fehler: dict[str, str] = {}
        gespeichert = sub.data.get(CONF_USERNAME, DEFAULT_PRUSA_USER)
        if user_input is not None:
            self._host, self._prusa_port = user_input[CONF_HOST].strip(), user_input[CONF_PORT]
            self._benutzer = (user_input.get(CONF_USERNAME) or "").strip() or gespeichert
            if await self._host_aufloesen(self._host):
                neuer_key = (user_input.get(CONF_API_KEY) or "").strip()
                neues_passwort = user_input.get(CONF_PASSWORD) or ""
                if neuer_key:
                    self._api_key, self._passwort = neuer_key, ""
                elif neues_passwort:
                    self._api_key, self._passwort = "", neues_passwort
                else:
                    # leer heißt: den gespeicherten Zugang behalten
                    self._api_key, self._passwort = sub.data.get(CONF_API_KEY, ""), sub.data.get(CONF_PASSWORD, "")
                return await self.async_step_prusa_check()
            fehler[CONF_HOST] = "invalid_host"
        else:
            fehler, self._fehler = self._fehler, {}
            if not self._host:
                self._host, self._prusa_port = sub.data[CONF_HOST], sub.data.get(CONF_PORT, DEFAULT_PRUSA_PORT)
        schema = vol.Schema(
            {
                vol.Required(CONF_HOST): str,
                vol.Required(CONF_PORT, default=DEFAULT_PRUSA_PORT): PORT,
                vol.Required(CONF_USERNAME, default=DEFAULT_PRUSA_USER): str,
                vol.Optional(CONF_PASSWORD): PASSWORD,
                vol.Optional(CONF_API_KEY): PASSWORD,
            }
        )
        vorschlag = {CONF_HOST: self._host, CONF_PORT: self._prusa_port, CONF_USERNAME: self._benutzer or gespeichert}
        return self.async_show_form(
            step_id="prusa_reconfigure",
            data_schema=self.add_suggested_values_to_schema(schema, vorschlag),
            errors=fehler,
        )

    async def async_step_prusa_update(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        entry, sub = self._get_entry(), self._get_reconfigure_subentry()
        neu = {
            **{k: v for k, v in sub.data.items() if k not in ZUGANG},
            CONF_HOST: self._ip,
            CONF_PORT: self._prusa_port,
            **self._zugang(),
        }
        gleich = neu == dict(sub.data)
        result = self.async_update_and_abort(entry, sub, data=neu)
        if gleich:
            # nichts geändert, aber der Nutzer will es noch einmal versuchen, zum Beispiel nach einem abgelehnten Zugang
            await entry.runtime_data.lan.async_restart(sub.subentry_id)
        return result
