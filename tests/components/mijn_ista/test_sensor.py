"""Tests for mijn_ista sensor platform."""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant

from custom_components.mijn_ista.const import DOMAIN
from custom_components.mijn_ista.coordinator import _parse_customer
from custom_components.mijn_ista.sensor import (
    MijnIstaSensor,
    _avg_state_class,
    _build_sensors,
    _find_month,
    _parse_dt,
    _translate_service,
    async_setup_entry,
)

from .conftest import (
    MOCK_AVG_VALUES,
    MOCK_CONSUMPTION_VALUES,
    MOCK_MONTH_VALUES,
    MOCK_USER_VALUES,
)


# ---------------------------------------------------------------------------
# Unit helpers
# ---------------------------------------------------------------------------


class TestTranslateService:
    def test_english_translates_verwarming(self):
        assert _translate_service("Verwarming", "en") == "Heating"

    def test_english_translates_warm_water(self):
        assert _translate_service("Warm water", "en") == "Hot water"

    def test_english_unknown_service_passes_through(self):
        assert _translate_service("Zonnepanelen", "en") == "Zonnepanelen"

    def test_dutch_passes_through(self):
        assert _translate_service("Verwarming", "nl") == "Verwarming"

    def test_german_passes_through(self):
        assert _translate_service("Verwarming", "de") == "Verwarming"

    def test_en_gb_locale_translates(self):
        assert _translate_service("Verwarming", "en-GB") == "Heating"


class TestFindMonth:
    def test_returns_most_recent_entry_with_data(self):
        from custom_components.mijn_ista.coordinator import MonthEntry, MonthServiceData
        empty = MonthEntry(year=2024, month=12, avg_temp=None, services={})
        has_data = MonthEntry(
            year=2024, month=11, avg_temp=8.2,
            services={1: MonthServiceData(service_id=1, total_consumption=4.2,
                                          building_average=5.0, has_approximation=False,
                                          device_consumptions=[])}
        )
        result = _find_month([empty, has_data], 1)
        assert result is has_data

    def test_returns_none_when_no_entry_has_data(self):
        from custom_components.mijn_ista.coordinator import MonthEntry
        empty = MonthEntry(year=2024, month=12, avg_temp=None, services={})
        assert _find_month([empty], 99) is None

    def test_returns_none_for_empty_list(self):
        assert _find_month([], 1) is None

    def test_skips_empty_first_month(self):
        """Most recent month with empty services should be skipped."""
        from custom_components.mijn_ista.coordinator import MonthEntry, MonthServiceData
        current = MonthEntry(year=2024, month=12, avg_temp=None, services={})
        prior = MonthEntry(
            year=2024, month=11, avg_temp=8.2,
            services={1: MonthServiceData(service_id=1, total_consumption=4.2,
                                          building_average=5.0, has_approximation=False,
                                          device_consumptions=[])}
        )
        result = _find_month([current, prior], 1)
        assert result is prior


class TestParseDt:
    def test_valid_iso_string(self):
        result = _parse_dt("2024-01-01T00:00:00")
        assert isinstance(result, datetime)
        assert result.tzinfo is not None  # UTC-aware

    def test_empty_string_returns_none(self):
        assert _parse_dt("") is None

    def test_invalid_string_returns_none(self):
        assert _parse_dt("not-a-date") is None


# ---------------------------------------------------------------------------
# Sensor factory
# ---------------------------------------------------------------------------


def _make_customer_data():
    cus = MOCK_USER_VALUES["Cus"][0]
    return _parse_customer(cus, MOCK_MONTH_VALUES, MOCK_AVG_VALUES)


class TestBuildSensors:
    @pytest.fixture
    def coordinator(self, hass: HomeAssistant):
        """Minimal coordinator stub for sensor factory tests."""
        from unittest.mock import MagicMock
        coord = MagicMock()
        coord.hass = hass
        coord.data = {"test-cuid-abc123": _make_customer_data()}
        return coord

    def test_returns_list_of_sensors(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        assert len(sensors) > 0
        assert all(isinstance(s, MijnIstaSensor) for s in sensors)

    def test_unique_ids_are_unique(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        uids = [s._attr_unique_id for s in sensors]
        assert len(uids) == len(set(uids))

    def test_unique_id_format(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        for s in sensors:
            assert s._attr_unique_id.startswith(f"{DOMAIN}_test-cuid-abc123_")

    def test_temperature_sensors_present(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        names = [s._attr_name for s in sensors]
        assert "Period avg temperature" in names
        assert "Previous period avg temperature" in names

    def test_annual_current_sensor_english(self, hass: HomeAssistant):
        from unittest.mock import MagicMock
        coord = MagicMock()
        coord.hass = hass
        hass.config.language = "en"
        customer = _make_customer_data()
        coord.data = {"test-cuid-abc123": customer}
        sensors = _build_sensors(coord, "test-cuid-abc123", customer)
        names = [s._attr_name for s in sensors]
        assert "Heating current period" in names
        assert "Hot water current period" in names

    def test_annual_current_sensor_dutch(self, hass: HomeAssistant):
        from unittest.mock import MagicMock
        coord = MagicMock()
        coord.hass = hass
        hass.config.language = "nl"
        customer = _make_customer_data()
        coord.data = {"test-cuid-abc123": customer}
        sensors = _build_sensors(coord, "test-cuid-abc123", customer)
        names = [s._attr_name for s in sensors]
        assert "Verwarming current period" in names
        assert "Warm water current period" in names

    def test_heating_sensor_has_energy_device_class(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        heating_current = next(
            s for s in sensors if s._attr_name == "Heating current period"
        )
        assert heating_current._attr_device_class == SensorDeviceClass.ENERGY
        assert heating_current._attr_native_unit_of_measurement == UnitOfEnergy.GIGA_JOULE

    def test_water_sensor_has_water_device_class(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        water_current = next(
            s for s in sensors if s._attr_name == "Hot water current period"
        )
        assert water_current._attr_device_class == SensorDeviceClass.WATER
        assert water_current._attr_native_unit_of_measurement == UnitOfVolume.CUBIC_METERS

    def test_change_sensor_uses_measurement_state_class(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        change = next(s for s in sensors if s._attr_name == "Heating change vs last period")
        assert change._attr_state_class == SensorStateClass.MEASUREMENT

    def test_annual_sensor_uses_total_state_class(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        current = next(s for s in sensors if s._attr_name == "Heating current period")
        assert current._attr_state_class == SensorStateClass.TOTAL

    @pytest.mark.parametrize("name", ["Heating building average", "Heating month building average"])
    def test_avg_sensor_with_device_class_has_no_state_class(self, coordinator, name):
        # energy/water device classes only allow total/total_increasing/None.
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        avg = next(s for s in sensors if s._attr_name == name)
        assert avg._attr_device_class == SensorDeviceClass.ENERGY
        assert avg._attr_state_class is None

    def test_avg_state_class_without_device_class_is_measurement(self):
        assert _avg_state_class(None) == SensorStateClass.MEASUREMENT

    def test_monthly_sensors_present(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        names = [s._attr_name for s in sensors]
        assert "Heating month total" in names
        assert "Heating month building average" in names

    def test_monthly_sensors_created_when_first_month_is_empty(
        self, hass: HomeAssistant
    ):
        """Monthly sensors must be created even if monthly[0] has no ServiceConsumptions."""
        import copy
        from unittest.mock import MagicMock
        from custom_components.mijn_ista.coordinator import MonthEntry

        # Prepend a current-month entry with no service data (in-progress month)
        cus = MOCK_USER_VALUES["Cus"][0]
        month_data = copy.deepcopy(MOCK_MONTH_VALUES)
        month_data["mc"].insert(
            0, {"y": 2024, "m": 12, "at": None, "ServiceConsumptions": []}
        )
        customer = _parse_customer(cus, month_data, MOCK_AVG_VALUES)

        # monthly[0] is now December with empty services
        assert customer.monthly[0].month == 12
        assert customer.monthly[0].services == {}

        coord = MagicMock()
        coord.hass = hass
        coord.data = {"test-cuid-abc123": customer}

        sensors = _build_sensors(coord, "test-cuid-abc123", customer)
        names = [s._attr_name for s in sensors]
        assert "Heating month total" in names
        assert "Heating month building average" in names

    def test_monthly_sensor_value_skips_empty_first_month(self, hass: HomeAssistant):
        """native_value for Month sensor must use the most recent month with data."""
        import copy
        from unittest.mock import MagicMock

        cus = MOCK_USER_VALUES["Cus"][0]
        month_data = copy.deepcopy(MOCK_MONTH_VALUES)
        month_data["mc"].insert(
            0, {"y": 2024, "m": 12, "at": None, "ServiceConsumptions": []}
        )
        customer = _parse_customer(cus, month_data, MOCK_AVG_VALUES)

        coord = MagicMock()
        coord.hass = hass
        coord.data = {"test-cuid-abc123": customer}

        sensors = _build_sensors(coord, "test-cuid-abc123", customer)
        month_sensor = next(s for s in sensors if s._attr_name == "Heating month total")
        # Should return Nov 2024 value (4.2), not None from empty Dec entry
        assert month_sensor.native_value == 4.2


# ---------------------------------------------------------------------------
# MijnIstaSensor.native_value
# ---------------------------------------------------------------------------


class TestSensorNativeValue:
    @pytest.fixture
    def coordinator(self, hass: HomeAssistant):
        from unittest.mock import MagicMock
        coord = MagicMock()
        coord.hass = hass
        coord.data = {"test-cuid-abc123": _make_customer_data()}
        return coord

    def test_annual_current_value(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        current = next(s for s in sensors if s._attr_name == "Heating current period")
        assert current.native_value == 42.5

    def test_annual_previous_value(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        previous = next(s for s in sensors if s._attr_name == "Heating previous period")
        assert previous.native_value == 48.0

    def test_change_pct_value(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        change = next(s for s in sensors if s._attr_name == "Heating change vs last period")
        assert change.native_value == -11.5

    def test_monthly_value(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        month = next(s for s in sensors if s._attr_name == "Heating month total")
        assert month.native_value == 4.2

    def test_temperature_current(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        temp = next(s for s in sensors if s._attr_name == "Period avg temperature")
        assert temp.native_value == 10.5

    def test_temperature_previous(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        temp_prev = next(s for s in sensors if s._attr_name == "Previous period avg temperature")
        assert temp_prev.native_value == 9.8

    def test_returns_none_when_coordinator_data_empty(self, coordinator):
        coordinator.data = {}
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        current = next(s for s in sensors if s._attr_name == "Heating current period")
        # coordinator.data is now {} — cuid not found
        assert current.native_value is None

    def test_returns_none_when_coordinator_data_is_none(self, coordinator):
        coordinator.data = None
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        current = next(s for s in sensors if s._attr_name == "Heating current period")
        assert current.native_value is None


# ---------------------------------------------------------------------------
# last_reset
# ---------------------------------------------------------------------------


class TestLastReset:
    @pytest.fixture
    def coordinator(self, hass: HomeAssistant):
        from unittest.mock import MagicMock
        coord = MagicMock()
        coord.hass = hass
        coord.data = {"test-cuid-abc123": _make_customer_data()}
        return coord

    def test_annual_current_last_reset(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        current = next(s for s in sensors if s._attr_name == "Heating current period")
        lr = current.last_reset
        assert lr is not None
        assert isinstance(lr, datetime)
        assert lr.year == 2024
        assert lr.month == 1
        assert lr.day == 1

    def test_monthly_last_reset_is_first_of_month(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        month_sensor = next(s for s in sensors if s._attr_name == "Heating month total")
        lr = month_sensor.last_reset
        assert lr is not None
        assert lr == datetime(2024, 11, 1, tzinfo=timezone.utc)

    def test_measurement_sensor_has_no_last_reset(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        change = next(s for s in sensors if s._attr_name == "Heating change vs last period")
        assert change.last_reset is None

    def test_temperature_has_no_last_reset(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        temp = next(s for s in sensors if s._attr_name == "Period avg temperature")
        assert temp.last_reset is None


# ---------------------------------------------------------------------------
# extra_state_attributes
# ---------------------------------------------------------------------------


class TestExtraStateAttributes:
    @pytest.fixture
    def coordinator(self, hass: HomeAssistant):
        from unittest.mock import MagicMock
        coord = MagicMock()
        coord.hass = hass
        coord.data = {"test-cuid-abc123": _make_customer_data()}
        return coord

    def test_annual_current_has_period_dates(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        current = next(s for s in sensors if s._attr_name == "Heating current period")
        attrs = current.extra_state_attributes
        assert "period_start" in attrs
        assert "period_end" in attrs
        assert "meters" in attrs

    def test_monthly_has_prior_months(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        month = next(s for s in sensors if s._attr_name == "Heating month total")
        attrs = month.extra_state_attributes
        assert "prior_months" in attrs
        assert "month" in attrs

    def test_temperature_has_monthly_history(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        temp = next(s for s in sensors if s._attr_name == "Period avg temperature")
        attrs = temp.extra_state_attributes
        assert "monthly_history" in attrs
        # Only months with non-None avg_temp should be included
        for entry in attrs["monthly_history"]:
            assert entry["avg_temp"] is not None

    def test_no_attrs_fn_returns_empty_dict(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        temp_prev = next(s for s in sensors if s._attr_name == "Previous period avg temperature")
        # Temperature Previous has no attrs_fn
        assert temp_prev.extra_state_attributes == {}


# ---------------------------------------------------------------------------
# Stale per-meter Month sensor cleanup
# ---------------------------------------------------------------------------


class TestRemoveStaleDeviceMonthSensors:
    """ista dropped per-device breakdown from MonthValues; orphaned
    "<meter> Month" entities left behind from before that change must be
    removed from the entity registry, not just left showing Unavailable.
    """

    async def test_removes_entity_no_longer_produced(self, hass: HomeAssistant):
        from unittest.mock import MagicMock

        from homeassistant.helpers import entity_registry as er
        from pytest_homeassistant_custom_component.common import MockConfigEntry

        entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
        entry.add_to_hass(hass)

        ent_reg = er.async_get(hass)
        stale = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DOMAIN}_test-cuid-abc123_svc6_dev999999_month",
            config_entry=entry,
        )
        kept_annual = ent_reg.async_get_or_create(
            "sensor",
            DOMAIN,
            f"{DOMAIN}_test-cuid-abc123_svc6_dev999999_annual",
            config_entry=entry,
        )

        coord = MagicMock()
        coord.hass = hass
        coord.data = {"test-cuid-abc123": _make_customer_data()}
        entry.runtime_data = coord

        await async_setup_entry(hass, entry, MagicMock())

        assert ent_reg.async_get(stale.entity_id) is None
        assert ent_reg.async_get(kept_annual.entity_id) is not None

    async def test_keeps_entity_still_produced_this_session(self, hass: HomeAssistant):
        """A per-meter month entity that IS still produced must not be touched."""
        from unittest.mock import MagicMock

        from homeassistant.helpers import entity_registry as er
        from pytest_homeassistant_custom_component.common import MockConfigEntry

        customer = _make_customer_data()
        sensors = _build_sensors(MagicMock(hass=hass), "test-cuid-abc123", customer)
        still_produced = next(
            s for s in sensors if s._attr_unique_id.endswith("_month") and "_dev" in s._attr_unique_id
        )

        entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
        entry.add_to_hass(hass)

        ent_reg = er.async_get(hass)
        existing = ent_reg.async_get_or_create(
            "sensor", DOMAIN, still_produced._attr_unique_id, config_entry=entry
        )

        coord = MagicMock()
        coord.hass = hass
        coord.data = {"test-cuid-abc123": customer}
        entry.runtime_data = coord

        await async_setup_entry(hass, entry, MagicMock())

        assert ent_reg.async_get(existing.entity_id) is not None


# ---------------------------------------------------------------------------
# v1.2.0: room naming, icons, defaults, device name, period history
# ---------------------------------------------------------------------------


class TestRoomNamingIconsDefaults:
    """Position-based room names, service icons, disabled-by-default set and
    the account-named device."""

    @pytest.fixture
    def coordinator(self, hass: HomeAssistant):
        coord = MagicMock()
        coord.hass = hass
        coord.data = {"test-cuid-abc123": _make_customer_data()}
        return coord

    def test_meter_sensors_use_room_names(self, coordinator):
        """Per-meter sensors are named after ista's Position field."""
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        names = [s._attr_name for s in sensors]
        # The service-1 meter carries Position "Keuken" (conftest mock).
        assert "Keuken 12345" in names
        # The service-2 (hot water) building meter has no Position → the
        # translated service label is used as fallback.
        assert "Hot water 67890" in names

    def test_service_icons(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        heating = next(s for s in sensors if s._attr_name == "Heating current period")
        assert heating._attr_icon == "mdi:radiator"
        water = next(s for s in sensors if s._attr_name == "Hot water current period")
        assert water._attr_icon == "mdi:water-boiler"
        # Temperature keeps its device-class icon (no _attr_icon is set).
        temp = next(s for s in sensors if s._attr_name == "Period avg temperature")
        assert getattr(temp, "_attr_icon", None) is None

    def test_disabled_by_default(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        by_name = {s._attr_name: s for s in sensors}
        for name in (
            "Heating change vs last period",
            "Heating building average",
            "Heating month building average",
            "Period avg temperature",
            "Previous period avg temperature",
        ):
            assert by_name[name].entity_registry_enabled_default is False, name
        for name in (
            "Heating current period",
            "Heating previous period",
            "Heating month total",
            "Keuken 12345",
        ):
            assert by_name[name].entity_registry_enabled_default is True, name

    def test_device_name_uses_username(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(
            coordinator, "test-cuid-abc123", customer, username="pauldgroot"
        )
        assert {s.device_info["name"] for s in sensors} == {"ista pauldgroot"}

    def test_device_name_falls_back_without_username(self, coordinator):
        customer = _make_customer_data()
        sensors = _build_sensors(coordinator, "test-cuid-abc123", customer)
        assert {s.device_info["name"] for s in sensors} == {"ista NL test-cui"}


class TestPeriodHistoryWiring:
    """Per-meter sensors carry period_history_fn fed by ConsumptionValues."""

    def test_meter_sensor_period_history_fn(self, hass: HomeAssistant):
        coord = MagicMock()
        coord.hass = hass
        coord.data = {}
        period_data = [
            (
                {"y": 2025, "s": "2024-06-01T00:00:00", "e": "2025-05-31T00:00:00"},
                MOCK_CONSUMPTION_VALUES,
            )
        ]
        customer = _parse_customer(
            MOCK_USER_VALUES["Cus"][0],
            MOCK_MONTH_VALUES,
            MOCK_AVG_VALUES,
            period_data,
        )
        sensors = _build_sensors(coord, "test-cuid-abc123", customer, entry_id="e1")
        meter_sensor = next(s for s in sensors if s._attr_name == "Keuken 12345")
        assert meter_sensor._period_history_fn(customer) == [
            ("2024-06-01T00:00:00", "2025-05-31T00:00:00", 42.5)
        ]
        # Service-level sensors carry no period history.
        cur = next(s for s in sensors if s._attr_name == "Heating current period")
        assert cur._period_history_fn is None
