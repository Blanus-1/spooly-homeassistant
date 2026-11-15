"""Reparatur-Meldung: ein Drucker wurde in Spooly entfernt, Home Assistant bietet Löschen oder Wieder-Anmelden."""

from __future__ import annotations

from typing import Any

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import (
    CONF_MODEL,
    CONF_PRINTER_KEY,
    CONF_SERIAL,
    CONF_VENDOR,
    DOMAIN,
    VENDOR_BAMBU,
    VENDOR_CREALITY,
    VENDOR_KLIPPER,
    VENDOR_PRUSA,
)
from .drucker_flow import anmelden
from .drucker_flow_creality import anmelden_creality
from .drucker_flow_klipper import anmelden_klipper
from .drucker_flow_prusa import anmelden_prusa

PREFIX = "printer_removed_"


@callback
def async_report_removed(hass: HomeAssistant, entry: ConfigEntry, subentry_id: str) -> None:
    sub = entry.subentries.get(subentry_id)
    if sub is None:
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"{PREFIX}{subentry_id}",
        is_fixable=True,
        severity=ir.IssueSeverity.WARNING,
        translation_key="printer_removed",
        translation_placeholders={"name": sub.title},
        data={"entry_id": entry.entry_id, "subentry_id": subentry_id},
    )


@callback
def _issues_of(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, str]:
    """Die Meldungen dieses Eintrags: Meldungs-Id zu Unter-Eintrag-Id."""
    return {
        issue.issue_id: issue.data["subentry_id"]
        for issue in ir.async_get(hass).issues.values()
        if issue.domain == DOMAIN and issue.data and issue.data.get("entry_id") == entry.entry_id
    }


@callback
def async_sync_issues(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Meldungen löschen, deren Drucker gelöscht ist oder wieder liest."""
    lan = entry.runtime_data.lan
    for issue_id, subentry_id in _issues_of(hass, entry).items():
        drucker = lan.drucker.get(subentry_id)
        if subentry_id not in entry.subentries or drucker is None or drucker.status != "removed":
            ir.async_delete_issue(hass, DOMAIN, issue_id)


@callback
def async_clear_issues(hass: HomeAssistant, entry: ConfigEntry) -> None:
    for issue_id in _issues_of(hass, entry):
        ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    return PrinterRemovedFlow(str((data or {}).get("entry_id")), str((data or {}).get("subentry_id")))


class PrinterRemovedFlow(RepairsFlow):
    def __init__(self, entry_id: str, subentry_id: str) -> None:
        super().__init__()
        self._entry_id = entry_id
        self._subentry_id = subentry_id

    def _entry(self) -> ConfigEntry | None:
        return self.hass.config_entries.async_get_entry(self._entry_id)

    def _name(self) -> str:
        entry = self._entry()
        sub = entry.subentries.get(self._subentry_id) if entry else None
        return sub.title if sub else ""

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["delete", "readd"], description_placeholders={"name": self._name()}
        )

    async def async_step_delete(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        entry = self._entry()
        if entry and self._subentry_id in entry.subentries:
            self.hass.config_entries.async_remove_subentry(entry, self._subentry_id)
        return self.async_create_entry(data={})

    async def async_step_readd(self, user_input: dict[str, Any] | None = None) -> RepairsFlowResult:
        entry = self._entry()
        sub = entry.subentries.get(self._subentry_id) if entry else None
        if entry is None or sub is None:
            # der Drucker ist schon weg, es gibt nichts mehr anzumelden
            return self.async_create_entry(data={})
        if entry.state is not ConfigEntryState.LOADED:
            return self.async_abort(reason="entry_not_loaded")
        coordinator = entry.runtime_data
        vendor = sub.data.get(CONF_VENDOR, VENDOR_BAMBU)
        if vendor == VENDOR_KLIPPER:
            # Hostname und Firmware meldet der Neustart danach selbst
            fehler = await anmelden_klipper(coordinator.client, sub.data[CONF_PRINTER_KEY], sub.title, None, None)
        elif vendor == VENDOR_CREALITY:
            fehler = await anmelden_creality(
                coordinator.client, sub.data[CONF_PRINTER_KEY], sub.title, None, sub.data.get(CONF_MODEL)
            )
        elif vendor == VENDOR_PRUSA:
            fehler = await anmelden_prusa(
                coordinator.client, sub.data[CONF_PRINTER_KEY], sub.title, None, None, sub.data.get(CONF_MODEL)
            )
        else:
            fehler = await anmelden(
                coordinator.client, sub.data[CONF_SERIAL], sub.title, sub.data.get(CONF_MODEL), None
            )
        if fehler == "reauth_needed":
            entry.async_start_reauth(self.hass)
        if fehler:
            return self.async_abort(reason=fehler, description_placeholders={"name": sub.title})
        await coordinator.lan.async_restart(self._subentry_id)
        return self.async_create_entry(data={})
