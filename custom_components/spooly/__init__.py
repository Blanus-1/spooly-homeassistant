"""Spooly: Spulen und Slots in Home Assistant anzeigen und ändern."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import (
    ImplementationUnavailableError,
    OAuth2Session,
    async_get_config_entry_implementation,
    async_register_implementation,
)
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.typing import ConfigType

from .api import SpoolyClient
from .const import CONF_API_KEY, CONF_URL, DEFAULT_URL, DOMAIN, SIGNAL_DRUCKENDE, UPDATE_INTERVAL

DRUCKENDE_ABGLEICH_S = (15, 90)
from .coordinator import SpoolyConfigEntry, SpoolyCoordinator, events_store
from .entdeckung import async_start as async_start_entdeckung
from .entity import device_ids, hub_fields
from .lan_manager import async_remove_lan
from .oauth import SpoolyImplementation, origin, token_getter
from .repairs import async_clear_issues, async_report_removed, async_sync_issues
from .services import async_register_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS = [Platform.BINARY_SENSOR, Platform.EVENT, Platform.SENSOR]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SpoolyConfigEntry) -> bool:
    url = entry.data.get(CONF_URL, DEFAULT_URL)
    if CONF_API_KEY in entry.data:
        token = entry.data[CONF_API_KEY]
    else:
        # Anmeldung per OAuth: die Implementierung gehört zur Adresse des Eintrags
        async_register_implementation(hass, DOMAIN, SpoolyImplementation(hass, origin(url)))
        try:
            implementation = await async_get_config_entry_implementation(hass, entry)
        except ImplementationUnavailableError as err:
            raise ConfigEntryNotReady from err
        token = token_getter(OAuth2Session(hass, entry, implementation))

    client = SpoolyClient(async_get_clientsession(hass), token, url)
    coordinator = SpoolyCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    # das Hub-Gerät muss vor den Spulen- und Druckergeräten da sein (via_device_id)
    hub = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, **hub_fields(entry))
    coordinator.hub_device_id = hub.id

    entry.runtime_data = coordinator
    # wird ein Drucker in Spooly entfernt, bietet Home Assistant Löschen oder Wieder-Anmelden an
    coordinator.lan.on_removed = lambda subentry_id: async_report_removed(hass, entry, subentry_id)
    entry.async_on_unload(lambda: async_clear_issues(hass, entry))
    # die lokalen Drucker laufen vor den Plattformen, damit ihre Sensoren gleich da sind
    await coordinator.lan.async_start()
    entry.async_on_unload(coordinator.lan.async_stop)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # Drucker im Heimnetz suchen und als „Neu entdeckt“ anbieten (eine Suche je Home Assistant)
    entry.async_on_unload(async_start_entdeckung(hass, entry))
    # eigener Takt, damit ein langsamer Drucker die Sensoren nie aufhält; ist die Option aus, passiert nichts
    entry.async_on_unload(async_track_time_interval(hass, coordinator.local.async_run, UPDATE_INTERVAL))
    # Druckende: die Gramm gleich holen statt bis zu 5 Minuten zu warten (der Server legt den Druck beim Ende an;
    # der zweite Anlauf fängt einen Lauf ab, der gerade schon lief und den neuen Druck noch nicht kannte)
    timer: list[CALLBACK_TYPE] = []

    @callback
    def _druckende() -> None:
        timer[:] = [async_call_later(hass, s, coordinator.local.async_run) for s in DRUCKENDE_ABGLEICH_S]

    @callback
    def _timer_weg() -> None:
        for abbrechen in timer:
            abbrechen()

    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_DRUCKENDE, _druckende))
    entry.async_on_unload(_timer_weg)
    # kein Neuladen hier: der Listener feuert auch bei jeder Erneuerung des OAuth-Tokens
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    return True


async def _async_entry_updated(hass: HomeAssistant, entry: SpoolyConfigEntry) -> None:
    await entry.runtime_data.lan.async_sync()
    async_sync_issues(hass, entry)


async def async_unload_entry(hass: HomeAssistant, entry: SpoolyConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: SpoolyConfigEntry) -> None:
    await async_remove_lan(hass, entry)
    await events_store(hass, entry).async_remove()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: SpoolyConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Geräte von archivierten oder gelöschten Spulen darf man von Hand entfernen."""
    coordinator = getattr(entry, "runtime_data", None)
    if coordinator is None or coordinator.data is None:
        return False
    current = device_ids(entry, coordinator.data)
    return not any(
        domain == DOMAIN and ident in current for domain, ident in device_entry.identifiers
    )
