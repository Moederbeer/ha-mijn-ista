"""mijn.ista.nl — ista Nederland Home Assistant integration."""

from __future__ import annotations

import asyncio
import logging

# Imported after homeassistant on purpose: HA's package init replaces
# sys.modules["voluptuous"] with its probatio shim, and this module must
# resolve to the same Schema implementation the rest of HA uses.
import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.helpers import entity_registry
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.entity_registry import RegistryEntryDisabler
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
        vol.Optional("force", default=False): vol.Boolean,
    }
)

# The first coordinator refresh uses ista's "quick" mode for speed; this
# follow-up full fetch (non-quick) completes the historic backfill with
# months quick mode omits. Only items the recorder has not seen yet are
# imported, so the extra fetch never duplicates history.
_FULL_FETCH_DELAY = 15

# Entities that v1.2.0 made "disabled by default" (change-vs-last-period,
# building averages, month building averages, temperature sensors). Entries
# created before that keep their registry state — ``enabled_default`` only
# applies when a registry entry is first created — so a one-time migration
# applies the new default to them. The unique_id suffixes are
# language-independent and shared by every entry version since v1.
_D_LIST_UNIQUE_ID_SUFFIXES = (
    "_annual_diff_pct",
    "_building_avg_annual",
    "_month_building_avg",
    "_avg_temp_current_period",
    "_avg_temp_previous_period",
)


async def _async_handle_import_history(call: ServiceCall) -> None:
    """Catch up on historic data; with ``force``, re-import everything.

    Without ``force`` the import markers are kept: only months and billing
    periods the recorder has not seen yet are imported on the next update
    (e.g. months a quick first fetch missed). With ``force`` the markers
    are cleared first, so every month and period ista reports fires again;
    already-recorded items get a duplicate row at the same timestamp,
    which is harmless for history charts and statistics.
    """
    hass = call.hass
    target_id = call.data.get("config_entry_id")
    force = bool(call.data.get("force"))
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
        if force:
            await async_clear_imported(hass, entry.entry_id)
        if entry.runtime_data is not None:
            await entry.runtime_data.async_request_refresh()


async def _async_full_fetch_after_delay(
    hass: HomeAssistant, entry: MijnIstaConfigEntry, coordinator: MijnIstaCoordinator
) -> None:
    """Run one full (non-quick) refresh shortly after setup.

    The first refresh is "quick" for speed; ista's quick mode omits older
    months, which would leave gaps in the historic backfill until the user
    calls import_history. This follow-up fetch fills those gaps; the
    marker-based import makes it duplicate-free.
    """
    await asyncio.sleep(_FULL_FETCH_DELAY)
    if entry.state is not ConfigEntryState.LOADED:
        return
    _LOGGER.debug("Running delayed full fetch to complete historic backfill")
    await coordinator.async_request_refresh()


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate old config entry versions.

    v1 → v2: drop the stored ``language`` field (language is now derived from
    ``hass.config.language`` at runtime, not stored per-entry).
    v2 → v3: clear user-friendly-name overrides so entities pick up the new
    readable default names (service sensors were renamed; per-meter sensors
    are now named after ista's room field), and re-enable entities that the
    integration had disabled so the new disabled-by-default set applies. The
    user's own enable/disable choices are preserved.
    v3 → v4: apply the v1.2.0 disabled-by-default set to registry entries
    that predate it (HA only honours ``enabled_default`` when an entry is
    first created). Entities the user disabled themselves keep their state.
    """
    if config_entry.version > 4:
        _LOGGER.error(
            "mijn_ista config entry version %s is newer than supported (4)",
            config_entry.version,
        )
        return False

    if config_entry.version < 2:
        _LOGGER.debug("Migrating mijn_ista config entry to version 2")
        hass.config_entries.async_update_entry(
            config_entry,
            data={k: v for k, v in config_entry.data.items() if k != "language"},
            version=2,
        )

    if config_entry.version < 3:
        _LOGGER.debug("Migrating mijn_ista config entry to version 3")
        registry = entity_registry.async_get(hass)
        for ent in list(registry.entities.values()):
            if ent.config_entry_id != config_entry.entry_id:
                continue
            updates: dict = {}
            if ent.name:
                updates["name"] = None
            if ent.disabled_by == RegistryEntryDisabler.INTEGRATION:
                updates["disabled_by"] = None
            if updates:
                registry.async_update_entity(ent.entity_id, **updates)
        hass.config_entries.async_update_entry(config_entry, version=3)

    if config_entry.version < 4:
        _LOGGER.debug("Migrating mijn_ista config entry to version 4")
        registry = entity_registry.async_get(hass)
        for ent in list(registry.entities.values()):
            if ent.config_entry_id != config_entry.entry_id:
                continue
            if not ent.unique_id or not ent.unique_id.endswith(
                _D_LIST_UNIQUE_ID_SUFFIXES
            ):
                continue
            if ent.disabled_by is None:
                registry.async_update_entity(
                    ent.entity_id, disabled_by=RegistryEntryDisabler.INTEGRATION
                )
        hass.config_entries.async_update_entry(config_entry, version=4)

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

    # Complete the historic backfill with one full fetch shortly after setup.
    task = hass.async_create_background_task(
        _async_full_fetch_after_delay(hass, entry, coordinator),
        name="mijn_ista_full_fetch",
    )

    @callback
    def _cancel_full_fetch() -> None:
        """Cancel the delayed full-fetch task when the entry unloads."""
        task.cancel()

    entry.async_on_unload(_cancel_full_fetch)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: MijnIstaConfigEntry) -> bool:
    """Unload a mijn.ista.nl config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload_entry(hass: HomeAssistant, entry: MijnIstaConfigEntry) -> None:
    """Reload the entry when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
