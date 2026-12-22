"""Tests for the historic data import (history.py, sensor wiring, service)."""

from __future__ import annotations

import asyncio
import copy
from datetime import UTC, datetime
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.recorder.history import state_changes_during_period
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_registry import async_entries_for_config_entry
from homeassistant.helpers.entity_registry import async_get as async_get_entity_registry
from homeassistant.helpers.recorder import async_initialize_recorder
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.mijn_ista.const import DOMAIN, SERVICE_IMPORT_HISTORY
from custom_components.mijn_ista.coordinator import (
    MonthEntry,
    MonthServiceData,
    _parse_customer,
)
from custom_components.mijn_ista.history import (
    _DATA_KEY,
    _async_get_store,
    async_import_missing_months,
    async_import_missing_periods,
    month_key,
    month_start,
    period_key,
)
from custom_components.mijn_ista.sensor import _build_sensors

from .conftest import (
    MOCK_AVG_VALUES,
    MOCK_CONSUMPTION_VALUES,
    MOCK_MONTH_VALUES,
    MOCK_USER_VALUES,
)

# ---------------------------------------------------------------------------
# Constants & helpers
# ---------------------------------------------------------------------------

ENTRY_DATA = {CONF_USERNAME: "test@example.com", CONF_PASSWORD: "secret"}
CUID = "test-cuid-abc123"

# Range that contains only imported historic rows (live states are written
# at "now", far outside it).
HISTORY_START = datetime(2024, 9, 30, tzinfo=UTC)
HISTORY_END = datetime(2025, 2, 1, tzinfo=UTC)

TS_OCT = datetime(2024, 10, 1, tzinfo=UTC)
TS_NOV = datetime(2024, 11, 1, tzinfo=UTC)
TS_DEC = datetime(2024, 12, 1, tzinfo=UTC)


def _entity_id_for(hass: HomeAssistant, entry, suffix: str) -> str:
    """Return the entity_id registered for a unique_id suffix."""
    ent_reg = async_get_entity_registry(hass)
    for reg in async_entries_for_config_entry(ent_reg, entry.entry_id):
        if reg.unique_id == f"{DOMAIN}_{CUID}_{suffix}":
            return reg.entity_id
    raise AssertionError(f"No entity registered for suffix {suffix!r}")


async def _imported_states(
    hass: HomeAssistant,
    entity_id: str,
    start: datetime = HISTORY_START,
    end: datetime = HISTORY_END,
) -> list:
    """Return recorder rows for one entity inside the given range."""
    result = await hass.async_add_executor_job(
        partial(
            state_changes_during_period,
            hass,
            start,
            end,
            entity_id=entity_id,
            include_start_time_state=False,
        )
    )
    return result.get(entity_id, [])


async def _wait_for_imports(
    hass: HomeAssistant,
    entity_id: str,
    expected_min: int,
    timeout: float = 15.0,
    start: datetime = HISTORY_START,
    end: datetime = HISTORY_END,
) -> list:
    """Poll the recorder until at least ``expected_min`` rows exist."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    states: list = []
    while loop.time() < deadline:
        states = await _imported_states(hass, entity_id, start, end)
        if len(states) >= expected_min:
            return states
        await asyncio.sleep(0.1)
    raise AssertionError(
        f"Expected >= {expected_min} historic rows for {entity_id}, "
        f"got {len(states)}: {[(str(s.last_updated), s.state) for s in states]}"
    )


@pytest.fixture
def patched_api():
    """Patch MijnIstaAPI in __init__ so entry setup makes no HTTP calls."""
    with patch("custom_components.mijn_ista.MijnIstaAPI") as mock_cls:
        instance = mock_cls.return_value
        instance.authenticate = AsyncMock()
        instance.get_user_values = AsyncMock(return_value=MOCK_USER_VALUES)
        instance.get_month_values = AsyncMock(return_value=MOCK_MONTH_VALUES)
        instance.get_consumption_averages = AsyncMock(return_value=MOCK_AVG_VALUES)
        instance.get_consumption_values = AsyncMock(
            return_value=MOCK_CONSUMPTION_VALUES
        )
        yield instance


async def _setup_entry(hass: HomeAssistant):
    """Set up a mijn_ista entry against the mocked API and settle."""
    entry = MockConfigEntry(domain=DOMAIN, data=dict(ENTRY_DATA))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


# ---------------------------------------------------------------------------
# Unit tests: marker helpers
# ---------------------------------------------------------------------------


class TestHistoryHelpers:
    def test_month_key_format(self):
        assert month_key(2024, 10) == "2024-10"
        assert month_key(2024, 1) == "2024-01"

    def test_month_start_is_utc_midnight(self):
        assert month_start(2024, 10) == datetime(2024, 10, 1, tzinfo=UTC)


class _FakeBus:
    def __init__(self):
        self.fired: list[tuple[str, dict]] = []

    def async_fire(self, event_type, data=None, **kwargs):
        self.fired.append((event_type, data))


class _FakeStore:
    def __init__(self, data):
        self._data = data
        self.saved: list[dict] = []

    async def async_load(self):
        return None

    async def async_save(self, data):
        self.saved.append(copy.deepcopy(data))


class _FakeHass:
    """Minimal hass stand-in for unit-testing the import function."""

    def __init__(self, components: set[str], marker_data: dict | None = None):
        self.bus = _FakeBus()
        self.config = MagicMock()
        self.config.components = components
        self.data: dict = {}
        if marker_data is not None:
            store = _FakeStore(marker_data)
            self.data[_DATA_KEY] = (store, marker_data)
            self._store = store


# ---------------------------------------------------------------------------
# Unit tests: async_import_missing_months
# ---------------------------------------------------------------------------


class TestImportMissingMonths:
    async def test_skips_without_recorder(self):
        """No recorder loaded → nothing fired, no marker written."""
        hass = _FakeHass(components=set())
        count = await async_import_missing_months(
            hass,
            "entry1",
            entity_id="sensor.x",
            unique_id="u",
            months=[(2024, 10, 3.8)],
        )
        assert count == 0
        assert hass.bus.fired == []

    async def test_fires_missing_months_oldest_first(self):
        """Only un-imported months fire; duplicates collapse; order is oldest-first."""
        marker = {"entry1": {"u": ["2024-10"]}}  # 2024-10 already imported
        hass = _FakeHass(components={"recorder"}, marker_data=marker)

        count = await async_import_missing_months(
            hass,
            "entry1",
            entity_id="sensor.x",
            unique_id="u",
            months=[
                (2024, 11, 4.2),
                (2024, 10, 3.8),  # already imported → skipped
                (2024, 9, 1.0),
                (2024, 11, 9.9),  # duplicate key → collapses with 4.2? no: last wins
            ],
        )

        assert count == 2  # 2024-09 and 2024-11
        fired = [
            (d["new_state"].last_updated, d["new_state"].state)
            for _, d in hass.bus.fired
        ]
        assert fired == [
            (datetime(2024, 9, 1, tzinfo=UTC), "1.0"),
            (datetime(2024, 11, 1, tzinfo=UTC), "9.9"),  # last wins
        ]
        _, data = await _async_get_store(hass)
        assert data["entry1"]["u"] == ["2024-09", "2024-10", "2024-11"]
        assert hass._store.saved, "marker must be persisted"

    async def test_noop_when_everything_imported(self):
        marker = {"entry1": {"u": ["2024-09", "2024-10", "2024-11"]}}
        hass = _FakeHass(components={"recorder"}, marker_data=marker)
        count = await async_import_missing_months(
            hass,
            "entry1",
            entity_id="sensor.x",
            unique_id="u",
            months=[(2024, 10, 3.8), (2024, 11, 4.2)],
        )
        assert count == 0
        assert hass.bus.fired == []

    async def test_no_entity_id_is_noop(self):
        hass = _FakeHass(components={"recorder"})
        count = await async_import_missing_months(
            hass,
            "entry1",
            entity_id=None,
            unique_id="u",
            months=[(2024, 10, 3.8)],
        )
        assert count == 0
        assert hass.bus.fired == []


class TestImportMissingPeriods:
    async def test_skips_without_recorder(self):
        """No recorder loaded → nothing fired, no marker written."""
        hass = _FakeHass(components=set())
        count = await async_import_missing_periods(
            hass,
            "entry1",
            entity_id="sensor.x",
            unique_id="u",
            points=[("2024-01-01T00:00:00", "2024-12-31T00:00:00", 1.0)],
        )
        assert count == 0
        assert hass.bus.fired == []

    async def test_fires_missing_periods_oldest_first(self):
        """Only un-imported periods fire; marker keys are period-namespaced."""
        marker = {"entry1": {"u": ["period-2024-01-01"]}}  # already imported
        hass = _FakeHass(components={"recorder"}, marker_data=marker)

        count = await async_import_missing_periods(
            hass,
            "entry1",
            entity_id="sensor.x",
            unique_id="u",
            points=[
                ("2025-01-01T00:00:00", "2025-12-31T00:00:00", 2.0),
                ("2024-01-01T00:00:00", "2024-12-31T00:00:00", 1.0),  # imported
                ("2023-01-01T00:00:00", "2023-12-31T00:00:00", 0.5),
            ],
        )

        assert count == 2
        fired = [
            (d["new_state"].last_updated, d["new_state"].state)
            for _, d in hass.bus.fired
        ]
        assert fired == [
            (datetime(2023, 1, 1, tzinfo=UTC), "0.5"),
            (datetime(2025, 1, 1, tzinfo=UTC), "2.0"),
        ]
        # The synthetic state carries the period window as attributes.
        attrs = hass.bus.fired[0][1]["new_state"].attributes
        assert attrs == {"period_start": "2023-01-01", "period_end": "2023-12-31"}
        _, data = await _async_get_store(hass)
        assert data["entry1"]["u"] == [
            "period-2023-01-01",
            "period-2024-01-01",
            "period-2025-01-01",
        ]

    async def test_period_keys_do_not_collide_with_month_keys(self):
        """A month key and a period key for the same date never clash."""
        marker = {"entry1": {"u": ["2024-10"]}}  # month key present
        hass = _FakeHass(components={"recorder"}, marker_data=marker)
        count = await async_import_missing_periods(
            hass,
            "entry1",
            entity_id="sensor.x",
            unique_id="u",
            points=[("2024-10-01T00:00:00", "2025-09-30T00:00:00", 3.0)],
        )
        assert count == 1
        _, data = await _async_get_store(hass)
        assert data["entry1"]["u"] == ["2024-10", "period-2024-10-01"]

    def test_period_key_format(self):
        assert period_key("2024-06-01T00:00:00") == "period-2024-06-01"


# ---------------------------------------------------------------------------
# Unit tests: sensor wiring (history_fn extraction)
# ---------------------------------------------------------------------------


class TestSensorHistoryWiring:
    def _build(self, hass: HomeAssistant):
        coord = MagicMock()
        coord.hass = hass
        coord.data = {}
        customer = _parse_customer(
            MOCK_USER_VALUES["Cus"][0], MOCK_MONTH_VALUES, MOCK_AVG_VALUES
        )
        sensors = _build_sensors(coord, CUID, customer, entry_id="entry1")
        return sensors, customer

    def test_month_sensor_history_fn(self, hass: HomeAssistant):
        sensors, customer = self._build(hass)
        month_sensor = next(
            s for s in sensors if s._attr_name == "Heating month total"
        )
        months = month_sensor._history_fn(customer)
        # Oct 2024 (3.8, service 1 only) and Nov 2024 (4.2); service 2 excluded.
        assert set(months) == {(2024, 10, 3.8), (2024, 11, 4.2)}

    def test_temperature_history_fn_skips_missing(self, hass: HomeAssistant):
        sensors, customer = self._build(hass)
        temp_sensor = next(
            s for s in sensors if s._attr_name == "Period avg temperature"
        )
        # Oct 2024 has at=None (KNMI not finalized) → excluded.
        assert set(temp_sensor._history_fn(customer)) == {(2024, 11, 8.2)}

    def test_non_history_sensors_have_no_history_fn(self, hass: HomeAssistant):
        sensors, _ = self._build(hass)
        for name in (
            "Heating month building average",
            "Heating current period",
            "Heating previous period",
            "Heating change vs last period",
            "Previous period avg temperature",
        ):
            sensor = next(s for s in sensors if s._attr_name == name)
            assert sensor._history_fn is None, name


# ---------------------------------------------------------------------------
# Integration tests: full entry setup against the recorder
# ---------------------------------------------------------------------------


class TestHistoryImportIntegration:
    @pytest.fixture(autouse=True)
    async def _recorder(self, hass: HomeAssistant, tmp_path):
        """Run the real recorder component so synthetic events become rows.

        The bootstrap normally does this; tests that set up components via
        ``async_setup_component`` must replicate it. commit_interval=1 keeps
        flushes fast, and a long purge_keep_days protects the 2024-timestamped
        synthetic rows from the default 10-day retention purge.
        """
        async_initialize_recorder(hass)
        assert await async_setup_component(
            hass,
            "recorder",
            {
                "recorder": {
                    "db_url": f"sqlite:///{tmp_path / 'test.db'}",
                    "commit_interval": 1,
                    "purge_keep_days": 3650,
                }
            },
        )
        await hass.async_block_till_done()

    async def test_setup_imports_historic_months(
        self, hass: HomeAssistant, patched_api
    ):
        entry = await _setup_entry(hass)
        assert hass.services.has_service(DOMAIN, SERVICE_IMPORT_HISTORY)

        entity_id = _entity_id_for(hass, entry, "svc1_month_latest")
        states = await _wait_for_imports(hass, entity_id, 2)
        assert len(states) == 2
        got = {s.last_updated: s.state for s in states}
        assert got == {TS_OCT: "3.8", TS_NOV: "4.2"}

        # Marker persisted for idempotency.
        _, data = await _async_get_store(hass)
        keys = data[entry.entry_id][f"{DOMAIN}_{CUID}_svc1_month_latest"]
        assert keys == ["2024-10", "2024-11"]

    async def test_temperature_history_only_when_available(
        self, hass: HomeAssistant, patched_api
    ):
        """Temperature sensors are disabled by default; enabling one triggers
        its historic backfill (the import markers make this safe)."""
        entry = await _setup_entry(hass)
        entity_id = _entity_id_for(hass, entry, "avg_temp_current_period")
        # Disabled by default → the entity is never added → no history yet.
        assert len(await _imported_states(hass, entity_id)) == 0

        ent_reg = async_get_entity_registry(hass)
        ent_reg.async_update_entity(entity_id, disabled_by=None)
        # The UI toggle lets HA's EntityRegistryDisabledHandler schedule the
        # pickup; reload explicitly so the test is deterministic.
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()

        states = await _wait_for_imports(hass, entity_id, 1)
        assert len(states) == 1
        assert states[0].last_updated == TS_NOV
        assert states[0].state == "8.2"

    async def test_reload_does_not_duplicate(self, hass: HomeAssistant, patched_api):
        entry = await _setup_entry(hass)
        entity_id = _entity_id_for(hass, entry, "svc1_month_latest")
        first = await _wait_for_imports(hass, entity_id, 2)
        assert len(first) == 2

        # Simulate a restart: unload and reload the entry.
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await asyncio.sleep(0.5)  # let the recorder write (wrongly) if it would

        second = await _imported_states(hass, entity_id)
        assert len(second) == 2

    async def test_new_month_imported_on_coordinator_update(
        self, hass: HomeAssistant, patched_api
    ):
        entry = await _setup_entry(hass)
        entity_id = _entity_id_for(hass, entry, "svc1_month_latest")
        await _wait_for_imports(hass, entity_id, 2)

        # ista publishes December later on (e.g. partial first shard).
        coord = entry.runtime_data
        customer = coord.data[CUID]
        customer.monthly.insert(
            0,
            MonthEntry(
                year=2024,
                month=12,
                avg_temp=7.1,
                services={
                    1: MonthServiceData(
                        service_id=1,
                        total_consumption=5.0,
                        building_average=5.5,
                        has_approximation=False,
                        device_consumptions=[],
                    )
                },
            ),
        )
        coord.async_set_updated_data(coord.data)
        await hass.async_block_till_done()

        states = await _wait_for_imports(hass, entity_id, 3)
        dec = [s for s in states if s.last_updated == TS_DEC]
        assert len(dec) == 1
        assert dec[0].state == "5.0"

    async def test_import_history_service_reimports(
        self, hass: HomeAssistant, patched_api
    ):
        entry = await _setup_entry(hass)
        entity_id = _entity_id_for(hass, entry, "svc1_month_latest")
        first = await _wait_for_imports(hass, entity_id, 2)
        assert len(first) == 2

        await hass.services.async_call(
            DOMAIN, SERVICE_IMPORT_HISTORY, {"force": True}, blocking=True
        )
        await hass.async_block_till_done()

        # force=True clears the markers → every month fires again, producing
        # duplicate rows at the same timestamps.
        states = await _wait_for_imports(hass, entity_id, 4)
        assert len(states) == 4

        # Marker repopulated after the re-import.
        _, data = await _async_get_store(hass)
        keys = data[entry.entry_id][f"{DOMAIN}_{CUID}_svc1_month_latest"]
        assert keys == ["2024-10", "2024-11"]

    async def test_period_backfill_imports_meter_totals(
        self, hass: HomeAssistant, patched_api
    ):
        """Per-meter billing-period totals are backfilled at period start."""
        entry = await _setup_entry(hass)
        entity_id = _entity_id_for(hass, entry, "svc1_dev101_annual")
        # The mocked ConsumptionValues covers both BillingPeriods (2023, 2024).
        states = await _wait_for_imports(
            hass, entity_id, 2, start=datetime(2022, 6, 1, tzinfo=UTC)
        )
        got = {s.last_updated: s.state for s in states}
        assert got == {
            datetime(2023, 1, 1, tzinfo=UTC): "42.5",
            datetime(2024, 1, 1, tzinfo=UTC): "42.5",
        }
        _, data = await _async_get_store(hass)
        keys = data[entry.entry_id][f"{DOMAIN}_{CUID}_svc1_dev101_annual"]
        assert keys == ["period-2023-01-01", "period-2024-01-01"]

    async def test_period_and_month_markers_do_not_collide(
        self, hass: HomeAssistant, patched_api
    ):
        """Month and period markers coexist in the same per-sensor store."""
        entry = await _setup_entry(hass)
        month_id = _entity_id_for(hass, entry, "svc1_month_latest")
        await _wait_for_imports(hass, month_id, 2)
        meter_id = _entity_id_for(hass, entry, "svc1_dev101_annual")
        await _wait_for_imports(
            hass, meter_id, 2, start=datetime(2022, 6, 1, tzinfo=UTC)
        )
        _, data = await _async_get_store(hass)
        marker = data[entry.entry_id]
        assert marker[f"{DOMAIN}_{CUID}_svc1_month_latest"] == ["2024-10", "2024-11"]
        assert marker[f"{DOMAIN}_{CUID}_svc1_dev101_annual"] == [
            "period-2023-01-01",
            "period-2024-01-01",
        ]

    async def test_import_history_catchup_is_noop_when_complete(
        self, hass: HomeAssistant, patched_api
    ):
        """Without force, a completed import stays completed (no duplicates)."""
        entry = await _setup_entry(hass)
        month_id = _entity_id_for(hass, entry, "svc1_month_latest")
        meter_id = _entity_id_for(hass, entry, "svc1_dev101_annual")
        await _wait_for_imports(hass, month_id, 2)
        await _wait_for_imports(
            hass, meter_id, 2, start=datetime(2022, 6, 1, tzinfo=UTC)
        )

        await hass.services.async_call(
            DOMAIN, SERVICE_IMPORT_HISTORY, {}, blocking=True
        )
        await hass.async_block_till_done()
        await asyncio.sleep(0.3)  # let the recorder write (wrongly) if it would

        assert len(await _imported_states(hass, month_id)) == 2
        meter_states = await _imported_states(
            hass, meter_id, start=datetime(2022, 6, 1, tzinfo=UTC)
        )
        assert len(meter_states) == 2
