"""mijn.ista.nl — ista Nederland Home Assistant integration."""

from __future__ import annotations

import logging

# Imported after homeassistant on purpose: HA's package init replaces
# sys.modules["voluptuous"] with its probatio shim, and this module must
# resolve to the same Schema implementation the rest of HA uses.
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import selector
from mijn_ista_api import MijnIstaAPI

from .const import DOMAIN, SERVICE_IMPORT_HISTORY
from .coordinator import MijnIstaCoordinator
from .history import async_clear_imported

PLATFORMS = [Platform.SENSOR]

_LOGGER = logging.getLogger(__name__)

type MijnIstaConfigEntry = ConfigEntry[MijnIstaCoordinator]

IMPORT_HISTORY_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): selector(
            {"config_entry": {"integration": DOMAIN}}
        ),
    }
)


async def _async_handle_import_history(call: ServiceCall) -> None:
    """Force a historic re-import: clear the marker, then refresh.

    Clearing the marker makes every month sensor fire all months ista
    reports again on its next update. Already-recorded months get a
    duplicate row at the same timestamp, which is harmless for history
    charts and statistics.
    """
    hass = call.hass
    target_id = call.data.get("config_entry_id")
    entries = [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
        and (target_id is None or entry.entry_id == target_id)
    ]
    if not entries:
        _LOGGER.warning(
            "import_history: no loaded %s config entry%s",
            DOMAIN,
            f" matching {target_id}" if target_id else "",
        )
        return
    for entry in entries:
        await async_clear_imported(hass, entry.entry_id)
        if entry.runtime_data is not None:
            await entry.runtime_data.async_request_refresh()


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate old config entry versions.

    v1 → v2: drop the stored ``language`` field (language is now derived from
    ``hass.config.language`` at runtime, not stored per-entry).
    """
    if config_entry.version < 2:
        _LOGGER.debug("Migrating mijn_ista config entry to version 2")
        hass.config_entries.async_update_entry(
            config_entry,
            data={k: v for k, v in config_entry.data.items() if k != "language"},
            version=2,
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: MijnIstaConfigEntry) -> bool:
    """Set up mijn.ista.nl from a config entry."""
    session = async_create_clientsession(hass)
    # Derive API language from the HA language setting.
    api_lang = "nl-NL" if hass.config.language.startswith("nl") else "en-GB"
    api = MijnIstaAPI(
        session,
        entry.data[CONF_USERNAME],
        entry.data[CONF_PASSWORD],
        lang=api_lang,
    )
    coordinator = MijnIstaCoordinator(hass, entry, api)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))

    if not hass.services.has_service(DOMAIN, SERVICE_IMPORT_HISTORY):
        hass.services.async_register(
            DOMAIN,
            SERVICE_IMPORT_HISTORY,
            _async_handle_import_history,
            schema=IMPORT_HISTORY_SCHEMA,
        )

    return True


async def async_unload_entry(hass: HomeAssistant, entry: MijnIstaConfigEntry) -> bool:
    """Unload a mijn.ista.nl config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload_entry(hass: HomeAssistant, entry: MijnIstaConfigEntry) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
