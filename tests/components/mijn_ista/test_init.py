"""Tests for mijn_ista __init__ (setup, unload, migration)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant

from custom_components.mijn_ista.const import CONF_UPDATE_INTERVAL, DOMAIN

from .conftest import MOCK_AVG_VALUES, MOCK_MONTH_VALUES, MOCK_USER_VALUES

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

ENTRY_DATA = {CONF_USERNAME: "test@example.com", CONF_PASSWORD: "secret"}
ENTRY_OPTIONS = {CONF_UPDATE_INTERVAL: 24}


def _make_mock_coordinator(hass):
    """Return a coordinator stub that doesn't make real HTTP calls."""
    coord = MagicMock()
    coord.async_config_entry_first_refresh = AsyncMock()
    coord.async_unload = AsyncMock(return_value=True)
    coord.async_request_refresh = AsyncMock()
    coord.data = {"test-cuid": MagicMock()}
    coord.hass = hass
    return coord


# ---------------------------------------------------------------------------
# async_setup_entry
# ---------------------------------------------------------------------------


class TestSetupEntry:
    async def test_setup_entry_stores_coordinator_in_runtime_data(
        self, hass: HomeAssistant
    ):
        entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, options=ENTRY_OPTIONS)
        entry.add_to_hass(hass)

        with (
            patch("custom_components.mijn_ista.MijnIstaAPI"),
            patch(
                "custom_components.mijn_ista.MijnIstaCoordinator",
                return_value=_make_mock_coordinator(hass),
            ),
            patch(
                "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
                return_value=True,
            ),
        ):
            result = await hass.config_entries.async_setup(entry.entry_id)

        assert result is True
        assert entry.runtime_data is not None

    async def test_setup_entry_uses_nl_lang_for_dutch_hass(self, hass: HomeAssistant):
        """When HA language is Dutch, API should be initialised with nl-NL."""
        hass.config.language = "nl"
        entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, options=ENTRY_OPTIONS)
        entry.add_to_hass(hass)

        captured_lang = {}

        def _capture_api(session, username, password, lang="en-GB"):
            captured_lang["lang"] = lang
            m = MagicMock()
            return m

        with (
            patch(
                "custom_components.mijn_ista.MijnIstaAPI", side_effect=_capture_api
            ),
            patch(
                "custom_components.mijn_ista.MijnIstaCoordinator",
                return_value=_make_mock_coordinator(hass),
            ),
            patch(
                "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
                return_value=True,
            ),
        ):
            await hass.config_entries.async_setup(entry.entry_id)

        assert captured_lang.get("lang") == "nl-NL"

    async def test_setup_entry_uses_en_gb_for_english_hass(self, hass: HomeAssistant):
        hass.config.language = "en"
        entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, options=ENTRY_OPTIONS)
        entry.add_to_hass(hass)

        captured_lang = {}

        def _capture_api(session, username, password, lang="en-GB"):
            captured_lang["lang"] = lang
            return MagicMock()

        with (
            patch(
                "custom_components.mijn_ista.MijnIstaAPI", side_effect=_capture_api
            ),
            patch(
                "custom_components.mijn_ista.MijnIstaCoordinator",
                return_value=_make_mock_coordinator(hass),
            ),
            patch(
                "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
                return_value=True,
            ),
        ):
            await hass.config_entries.async_setup(entry.entry_id)

        assert captured_lang.get("lang") == "en-GB"


# ---------------------------------------------------------------------------
# async_unload_entry
# ---------------------------------------------------------------------------


class TestUnloadEntry:
    async def test_unload_entry_succeeds(self, hass: HomeAssistant):
        entry = MockConfigEntry(domain=DOMAIN, data=ENTRY_DATA, options=ENTRY_OPTIONS)
        entry.add_to_hass(hass)

        coord = _make_mock_coordinator(hass)

        with (
            patch("custom_components.mijn_ista.MijnIstaAPI"),
            patch(
                "custom_components.mijn_ista.MijnIstaCoordinator",
                return_value=coord,
            ),
            patch(
                "homeassistant.config_entries.ConfigEntries.async_forward_entry_setups",
                return_value=True,
            ),
        ):
            await hass.config_entries.async_setup(entry.entry_id)

        with patch(
            "homeassistant.config_entries.ConfigEntries.async_unload_platforms",
            return_value=True,
        ):
            result = await hass.config_entries.async_unload(entry.entry_id)

        assert result is True


# ---------------------------------------------------------------------------
# async_migrate_entry
# ---------------------------------------------------------------------------


class TestMigrateEntry:
    async def test_migrate_v1_removes_language_field(self, hass: HomeAssistant):
        """Version 1 entries have a 'language' key that must be removed in v2."""
        entry = MockConfigEntry(
            domain=DOMAIN,
            data={**ENTRY_DATA, "language": "en"},
            options=ENTRY_OPTIONS,
            version=1,
        )
        entry.add_to_hass(hass)

        from custom_components.mijn_ista import async_migrate_entry

        result = await async_migrate_entry(hass, entry)

        assert result is True
        assert "language" not in entry.data
        # v1 chains through v2, v3 and v4 to the current version.
        assert entry.version == 4

    async def test_migrate_v2_clears_names_and_reenables(self, hass: HomeAssistant):
        """v2→v3 clears friendly-name overrides and re-enables entities that
        the integration disabled; the user's own choices are preserved."""
        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers.entity_registry import RegistryEntryDisabler

        entry = MockConfigEntry(
            domain=DOMAIN, data=ENTRY_DATA, options=ENTRY_OPTIONS, version=2
        )
        entry.add_to_hass(hass)
        reg = er.async_get(hass)
        renamed = reg.async_get_or_create(
            "sensor", DOMAIN, "u-renamed", config_entry=entry
        )
        reg.async_update_entity(renamed.entity_id, name="Old Custom Name")
        int_disabled = reg.async_get_or_create(
            "sensor", DOMAIN, "u-int-disabled", config_entry=entry
        )
        reg.async_update_entity(
            int_disabled.entity_id, disabled_by=RegistryEntryDisabler.INTEGRATION
        )
        user_disabled = reg.async_get_or_create(
            "sensor", DOMAIN, "u-user-disabled", config_entry=entry
        )
        reg.async_update_entity(
            user_disabled.entity_id, disabled_by=RegistryEntryDisabler.USER
        )

        from custom_components.mijn_ista import async_migrate_entry

        result = await async_migrate_entry(hass, entry)

        assert result is True
        assert entry.version == 4
        assert reg.async_get(renamed.entity_id).name is None
        assert reg.async_get(int_disabled.entity_id).disabled_by is None
        assert (
            reg.async_get(user_disabled.entity_id).disabled_by
            == RegistryEntryDisabler.USER
        )

    async def test_migrate_v3_disables_dlist_entities(self, hass: HomeAssistant):
        """v3→v4 disables the v1.2.0 disabled-by-default set on registry
        entries that predate it; entities the user disabled keep their state."""
        from homeassistant.helpers import entity_registry as er
        from homeassistant.helpers.entity_registry import RegistryEntryDisabler

        entry = MockConfigEntry(
            domain=DOMAIN, data=ENTRY_DATA, options=ENTRY_OPTIONS, version=3
        )
        entry.add_to_hass(hass)
        reg = er.async_get(hass)
        dlist_change = reg.async_get_or_create(
            "sensor", DOMAIN, "cuid1_svc1_annual_diff_pct", config_entry=entry
        )
        dlist_temp = reg.async_get_or_create(
            "sensor", DOMAIN, "cuid1_avg_temp_current_period", config_entry=entry
        )
        regular = reg.async_get_or_create(
            "sensor", DOMAIN, "cuid1_svc1_annual_current", config_entry=entry
        )
        user_off = reg.async_get_or_create(
            "sensor", DOMAIN, "cuid1_svc2_building_avg_annual", config_entry=entry
        )
        reg.async_update_entity(user_off.entity_id, disabled_by=RegistryEntryDisabler.USER)

        from custom_components.mijn_ista import async_migrate_entry

        result = await async_migrate_entry(hass, entry)

        assert result is True
        assert entry.version == 4
        assert (
            reg.async_get(dlist_change.entity_id).disabled_by
            == RegistryEntryDisabler.INTEGRATION
        )
        assert (
            reg.async_get(dlist_temp.entity_id).disabled_by
            == RegistryEntryDisabler.INTEGRATION
        )
        assert reg.async_get(regular.entity_id).disabled_by is None
        assert (
            reg.async_get(user_off.entity_id).disabled_by
            == RegistryEntryDisabler.USER
        )

    async def test_migrate_v4_is_noop(self, hass: HomeAssistant):
        """Already-v4 entries should pass through unchanged."""
        entry = MockConfigEntry(
            domain=DOMAIN, data=ENTRY_DATA, options=ENTRY_OPTIONS, version=4
        )
        entry.add_to_hass(hass)

        from custom_components.mijn_ista import async_migrate_entry

        result = await async_migrate_entry(hass, entry)
        assert result is True
        assert entry.version == 4


# ---------------------------------------------------------------------------
# Import helper (avoids importing pytest_homeassistant_custom_component everywhere)
# ---------------------------------------------------------------------------


from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402
