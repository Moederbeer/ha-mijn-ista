"""Sensor platform for mijn.ista.nl."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_USERNAME,
    PERCENTAGE,
    UnitOfEnergy,
    UnitOfTemperature,
    UnitOfVolume,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity_registry import async_entries_for_config_entry
from homeassistant.helpers.entity_registry import async_get as async_get_entity_registry
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, MANUFACTURER, SERVICE_NAME_TRANSLATIONS
from .coordinator import CustomerData, MijnIstaCoordinator, MonthEntry
from .history import async_import_missing_months, async_import_missing_periods

PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)

# Map API unit strings → HA unit constants
_UNIT_MAP: dict[str, str] = {
    "Gigajoule": UnitOfEnergy.GIGA_JOULE,
    "kWh": UnitOfEnergy.KILO_WATT_HOUR,
    "m3": UnitOfVolume.CUBIC_METERS,
    "m³": UnitOfVolume.CUBIC_METERS,
}

# Map API unit strings → HA SensorDeviceClass
_DEVICE_CLASS_MAP: dict[str, SensorDeviceClass | None] = {
    "Gigajoule": SensorDeviceClass.ENERGY,
    "kWh": SensorDeviceClass.ENERGY,
    "m3": SensorDeviceClass.WATER,
    "m³": SensorDeviceClass.WATER,
}


# Service description (lowercased, trimmed) → icon for that service's sensors.
# Applied to every sensor of the service; temperature sensors keep their
# device-class icon.
_SERVICE_ICONS: dict[str, str] = {
    "verwarming": "mdi:radiator",
    "heating": "mdi:radiator",
    "warm water": "mdi:water-boiler",
    "hot water": "mdi:water-boiler",
    "koud water": "mdi:water",
    "cold water": "mdi:water",
    "elektriciteit": "mdi:flash",
    "electricity": "mdi:flash",
    "gas": "mdi:flame",
}


def _service_icon(description: str | None) -> str | None:
    """Return the icon for a service description, or None when unknown."""
    if not description:
        return None
    return _SERVICE_ICONS.get(description.strip().lower())


def _meter_name(position: str | None, serial_nr: int, label: str) -> str:
    """Room-first name for a per-meter sensor.

    ista returns the room ("Position") with each meter reading; when it is
    absent (e.g. the whole-building hot-water meter) fall back to the
    service label. The serial stays in the name so two meters in one room
    remain distinguishable.
    """
    if position:
        return f"{position} {serial_nr}"
    return f"{label} {serial_nr}"


def _translate_service(description: str, ha_language: str) -> str:
    """Return English service name when HA language is English, otherwise pass through."""
    if ha_language.startswith("en"):
        return SERVICE_NAME_TRANSLATIONS.get(description, description)
    return description


def _ha_unit(api_unit: str) -> str | None:
    return _UNIT_MAP.get(api_unit)


def _ha_device_class(api_unit: str) -> SensorDeviceClass | None:
    return _DEVICE_CLASS_MAP.get(api_unit)


def _avg_state_class(device_class: SensorDeviceClass | None) -> SensorStateClass | None:
    """State class for a building-average sensor.

    Averages are reference values, not meter readings. HA only allows the
    energy/water device classes with a total state class (they feed the
    Energy dashboard), so those averages get no state class at all.
    """
    return None if device_class else SensorStateClass.MEASUREMENT


def _parse_dt(date_str: str) -> datetime | None:
    """Parse an API ISO date string to a UTC-aware datetime, or None."""
    if not date_str:
        return None
    dt = dt_util.parse_datetime(date_str)
    return dt_util.as_utc(dt) if dt else None


def _find_month(monthly: list[MonthEntry], service_id: int) -> MonthEntry | None:
    """Return the most recent MonthEntry that has data for service_id."""
    return next((me for me in monthly if service_id in me.services), None)


class MijnIstaSensor(CoordinatorEntity, SensorEntity):
    """A single mijn.ista.nl sensor backed by MijnIstaCoordinator."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: MijnIstaCoordinator,
        cuid: str,
        unique_id_suffix: str,
        name: str,
        unit: str | None,
        device_class: SensorDeviceClass | None,
        state_class: SensorStateClass | None,
        value_fn: Callable[[CustomerData], Any],
        attrs_fn: Callable[[CustomerData], dict[str, Any]] | None = None,
        last_reset_fn: Callable[[CustomerData], datetime | None] | None = None,
        entry_id: str | None = None,
        history_fn: Callable[[CustomerData], list[tuple[int, int, Any]]] | None = None,
        period_history_fn: (
            Callable[[CustomerData], list[tuple[str, str, Any]]] | None
        ) = None,
        icon: str | None = None,
        device_name: str | None = None,
        enabled_by_default: bool = True,
    ) -> None:
        super().__init__(coordinator)
        self._cuid = cuid
        self._value_fn = value_fn
        self._attrs_fn = attrs_fn
        self._last_reset_fn = last_reset_fn
        # Historic data import: when set, (year, month, value) triples for
        # past months are backfilled into the recorder (see history.py);
        # period_history_fn carries (start, end, value) billing-period
        # points for per-meter sensors.
        self._history_entry_id = entry_id
        self._history_fn = history_fn
        self._period_history_fn = period_history_fn
        self._history_pending = False
        self._device_name = device_name
        self._attr_unique_id = f"{DOMAIN}_{cuid}_{unique_id_suffix}"
        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        if icon:
            self._attr_icon = icon
        if not enabled_by_default:
            self._attr_entity_registry_enabled_default = False

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._cuid)},
            name=self._device_name or f"ista NL {self._cuid[:8]}",
            manufacturer=MANUFACTURER,
            model="mijn.ista.nl",
            entry_type=DeviceEntryType.SERVICE,
            configuration_url="https://mijn.ista.nl",
        )

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        customer = self.coordinator.data.get(self._cuid)
        if customer is None:
            return None
        try:
            return self._value_fn(customer)
        except (KeyError, IndexError, TypeError, AttributeError):
            return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if not self.coordinator.data or self._attrs_fn is None:
            return {}
        customer = self.coordinator.data.get(self._cuid)
        if customer is None:
            return {}
        try:
            return self._attrs_fn(customer)
        except (KeyError, IndexError, TypeError, AttributeError):
            return {}

    @property
    def last_reset(self) -> datetime | None:
        """Return the time when the sensor was last reset, for TOTAL state class sensors."""
        if self._last_reset_fn is None:
            return None
        if not self.coordinator.data:
            return None
        customer = self.coordinator.data.get(self._cuid)
        if customer is None:
            return None
        try:
            return self._last_reset_fn(customer)
        except (KeyError, IndexError, TypeError, AttributeError, ValueError):
            return None

    # ── historic data import ────────────────────────────────────────────────

    @property
    def _has_history_source(self) -> bool:
        """True when this sensor can backfill anything into the recorder."""
        return self._history_entry_id is not None and (
            self._history_fn is not None or self._period_history_fn is not None
        )

    async def async_added_to_hass(self) -> None:
        """Register with the coordinator and backfill historic data."""
        await super().async_added_to_hass()
        if self._has_history_source:
            await self._async_sync_history()

    def _handle_coordinator_update(self) -> None:
        """Write the new state and pick up months that arrived late.

        The first refresh can return only partial history (the API loads
        month shards over time), and ista publishes new months later on;
        both are picked up here so every reported month ends up recorded.
        """
        super()._handle_coordinator_update()
        if self._has_history_source and not self._history_pending:
            self._history_pending = True
            self.hass.async_create_task(self._async_sync_history_guarded())

    async def _async_sync_history_guarded(self) -> None:
        """Run the history sync, clearing the in-flight guard afterwards."""
        try:
            await self._async_sync_history()
        finally:
            self._history_pending = False

    async def _async_sync_history(self) -> None:
        """Import anything ista reports that the recorder has not seen yet."""
        if (
            not self.coordinator.data
            or self._history_entry_id is None
            or (self._history_fn is None and self._period_history_fn is None)
        ):
            return
        customer = self.coordinator.data.get(self._cuid)
        if customer is None:
            return
        if self._history_fn is not None:
            try:
                months = self._history_fn(customer)
            except (KeyError, IndexError, TypeError, AttributeError):
                months = []
            await async_import_missing_months(
                self.hass,
                self._history_entry_id,
                entity_id=self.entity_id,
                unique_id=self._attr_unique_id,
                months=months,
            )
        if self._period_history_fn is not None:
            try:
                points = self._period_history_fn(customer)
            except (KeyError, IndexError, TypeError, AttributeError):
                points = []
            await async_import_missing_periods(
                self.hass,
                self._history_entry_id,
                entity_id=self.entity_id,
                unique_id=self._attr_unique_id,
                points=points,
            )


# ── sensor factory ──────────────────────────────────────────────────────────


def _build_sensors(
    coordinator: MijnIstaCoordinator,
    cuid: str,
    customer: CustomerData,
    entry_id: str | None = None,
    username: str | None = None,
) -> list[MijnIstaSensor]:
    """Build the complete sensor list for one property (Cuid)."""
    sensors: list[MijnIstaSensor] = []
    svc_by_id = {s.id: s for s in customer.services}
    ha_lang = coordinator.hass.config.language
    # The device is named after the ista account so a second account can be
    # added without ambiguity ("ista <username>").
    device_name = f"ista {username}" if username else None

    # ── annual sensors (per service) ────────────────────────────────────────
    for sid, annual in customer.annual.items():
        svc = svc_by_id.get(sid)
        unit = _ha_unit(svc.unit) if svc else None
        dc = _ha_device_class(svc.unit) if svc else None
        label = (
            _translate_service(svc.description, ha_lang) if svc else f"Service {sid}"
        )
        icon = _service_icon(svc.description if svc else None)

        # Current-period total
        sensors.append(
            MijnIstaSensor(
                coordinator,
                cuid,
                f"svc{sid}_annual_current",
                f"{label} current period",
                unit,
                dc,
                SensorStateClass.TOTAL,
                icon=icon,
                value_fn=lambda c, s=sid: (
                    c.annual[s].total_now if s in c.annual else None
                ),
                attrs_fn=lambda c, s=sid: (
                    {
                        "period_start": c.annual[s].cur_meters[0].begin_date
                        if c.annual[s].cur_meters
                        else None,
                        "period_end": c.annual[s].cur_meters[0].end_date
                        if c.annual[s].cur_meters
                        else None,
                        "meters": [m.as_dict() for m in c.annual[s].cur_meters],
                    }
                    if s in c.annual
                    else {}
                ),
                last_reset_fn=lambda c, s=sid: (
                    _parse_dt(c.annual[s].cur_meters[0].begin_date)
                    if s in c.annual and c.annual[s].cur_meters
                    else None
                ),
            )
        )

        # Previous-period total
        sensors.append(
            MijnIstaSensor(
                coordinator,
                cuid,
                f"svc{sid}_annual_previous",
                f"{label} previous period",
                unit,
                dc,
                SensorStateClass.TOTAL,
                icon=icon,
                value_fn=lambda c, s=sid: (
                    c.annual[s].total_previous if s in c.annual else None
                ),
                attrs_fn=lambda c, s=sid: (
                    {
                        "total_whole_year": c.annual[s].total_whole_previous,
                        "meters": [m.as_dict() for m in c.annual[s].comp_meters],
                    }
                    if s in c.annual
                    else {}
                ),
                last_reset_fn=lambda c, s=sid: (
                    _parse_dt(c.annual[s].comp_meters[0].begin_date)
                    if s in c.annual and c.annual[s].comp_meters
                    else None
                ),
            )
        )

        # Period-over-period change %
        sensors.append(
            MijnIstaSensor(
                coordinator,
                cuid,
                f"svc{sid}_annual_diff_pct",
                f"{label} change vs last period",
                PERCENTAGE,
                None,
                SensorStateClass.MEASUREMENT,
                icon=icon,
                enabled_by_default=False,
                value_fn=lambda c, s=sid: (
                    c.annual[s].diff_pct if s in c.annual else None
                ),
            )
        )

        # Period building average (from ConsumptionAverages)
        if sid in customer.building_averages:
            sensors.append(
                MijnIstaSensor(
                    coordinator,
                    cuid,
                    f"svc{sid}_building_avg_annual",
                    f"{label} building average",
                    unit,
                    dc,
                    _avg_state_class(dc),
                    icon=icon,
                    enabled_by_default=False,
                    value_fn=lambda c, s=sid: c.building_averages.get(s),
                )
            )

        # Per-meter sensors (current period), named after ista's room field.
        # Historic totals per billing period are backfilled via
        # period_history_fn — ista exposes room-level history only per
        # period, never per month.
        for meter in annual.cur_meters:
            sensors.append(
                MijnIstaSensor(
                    coordinator,
                    cuid,
                    f"svc{sid}_dev{meter.meter_id}_annual",
                    _meter_name(meter.position, meter.serial_nr, label),
                    unit,
                    dc,
                    SensorStateClass.TOTAL,
                    icon=icon,
                    entry_id=entry_id,
                    period_history_fn=lambda c, s=sid, mid=meter.meter_id: [
                        (pc.start, pc.end, m.c_value)
                        for pc in c.period_consumption
                        for m in pc.services.get(s, [])
                        if m.meter_id == mid
                    ],
                    value_fn=lambda c, s=sid, mid=meter.meter_id: (
                        next(
                            (
                                m.c_value
                                for m in c.annual[s].cur_meters
                                if m.meter_id == mid
                            ),
                            None,
                        )
                        if s in c.annual
                        else None
                    ),
                    attrs_fn=lambda c, s=sid, mid=meter.meter_id: (
                        next(
                            (
                                m.as_dict()
                                for m in c.annual[s].cur_meters
                                if m.meter_id == mid
                            ),
                            {},
                        )
                        if s in c.annual
                        else {}
                    ),
                    last_reset_fn=lambda c, s=sid, mid=meter.meter_id: (
                        _parse_dt(
                            next(
                                (
                                    m.begin_date
                                    for m in c.annual[s].cur_meters
                                    if m.meter_id == mid
                                ),
                                "",
                            )
                        )
                        if s in c.annual
                        else None
                    ),
                )
            )

    # ── monthly sensors (per service) ───────────────────────────────────────
    # Scan all months newest-first; collect the first (most recent) MonthServiceData
    # per service so sensor creation is not blocked by an empty in-progress month.
    monthly_services: dict[int, Any] = {}  # sid → MonthServiceData
    for me in customer.monthly:
        for sid, msd in me.services.items():
            if sid not in monthly_services:
                monthly_services[sid] = msd

    for sid, month_svc in monthly_services.items():
        svc = svc_by_id.get(sid)
        unit = _ha_unit(svc.unit) if svc else None
        dc = _ha_device_class(svc.unit) if svc else None
        label = (
            _translate_service(svc.description, ha_lang) if svc else f"Service {sid}"
        )
        icon = _service_icon(svc.description if svc else None)

        # Monthly total (most recent month with data, prior months in attributes)
        sensors.append(
            MijnIstaSensor(
                coordinator,
                cuid,
                f"svc{sid}_month_latest",
                f"{label} month total",
                unit,
                dc,
                SensorStateClass.TOTAL,
                icon=icon,
                value_fn=lambda c, s=sid: (
                    me.services[s].total_consumption
                    if (me := _find_month(c.monthly, s)) is not None
                    else None
                ),
                attrs_fn=lambda c, s=sid: (
                    {
                        "month": f"{me.year}-{me.month:02d}",
                        "building_average": me.services[s].building_average,
                        "has_approximation": me.services[s].has_approximation,
                        "prior_months": [
                            {
                                "year": entry.year,
                                "month": entry.month,
                                "consumption": entry.services[s].total_consumption
                                if s in entry.services
                                else None,
                                "building_average": entry.services[s].building_average
                                if s in entry.services
                                else None,
                            }
                            for entry in c.monthly
                            if not (entry.year == me.year and entry.month == me.month)
                        ][:12],
                    }
                    if (me := _find_month(c.monthly, s)) is not None
                    else {}
                ),
                last_reset_fn=lambda c, s=sid: (
                    datetime(me.year, me.month, 1, tzinfo=UTC)
                    if (me := _find_month(c.monthly, s)) is not None
                    else None
                ),
                entry_id=entry_id,
                history_fn=lambda c, s=sid: [
                    (me.year, me.month, me.services[s].total_consumption)
                    for me in c.monthly
                    if s in me.services and me.services[s].total_consumption is not None
                ],
            )
        )

        # Monthly building average
        sensors.append(
            MijnIstaSensor(
                coordinator,
                cuid,
                f"svc{sid}_month_building_avg",
                f"{label} month building average",
                unit,
                dc,
                _avg_state_class(dc),
                icon=icon,
                enabled_by_default=False,
                value_fn=lambda c, s=sid: (
                    me.services[s].building_average
                    if (me := _find_month(c.monthly, s)) is not None
                    else None
                ),
                attrs_fn=lambda c, s=sid: (
                    {"month": f"{me.year}-{me.month:02d}"}
                    if (me := _find_month(c.monthly, s)) is not None
                    else {}
                ),
            )
        )

        # Per physical meter, latest month
        for dev in month_svc.device_consumptions:
            sensors.append(
                MijnIstaSensor(
                    coordinator,
                    cuid,
                    f"svc{sid}_dev{dev.meter_id}_month",
                    f"{_meter_name(dev.position, dev.serial_nr, label)} month",
                    unit,
                    dc,
                    SensorStateClass.TOTAL,
                    icon=icon,
                    value_fn=lambda c, s=sid, did=dev.meter_id: (
                        next(
                            (
                                d.c_value
                                for d in me.services[s].device_consumptions
                                if d.meter_id == did
                            ),
                            None,
                        )
                        if (me := _find_month(c.monthly, s)) is not None
                        else None
                    ),
                    attrs_fn=lambda c, s=sid, did=dev.meter_id: (
                        next(
                            (
                                d.as_dict()
                                for d in me.services[s].device_consumptions
                                if d.meter_id == did
                            ),
                            {},
                        )
                        if (me := _find_month(c.monthly, s)) is not None
                        else {}
                    ),
                    last_reset_fn=lambda c, s=sid: (
                        datetime(me.year, me.month, 1, tzinfo=UTC)
                        if (me := _find_month(c.monthly, s)) is not None
                        else None
                    ),
                )
            )

    # ── average temperature (per billing period, from KNMI via ista) ────────
    sensors.append(
        MijnIstaSensor(
            coordinator,
            cuid,
            "avg_temp_current_period",
            "Period avg temperature",
            UnitOfTemperature.CELSIUS,
            SensorDeviceClass.TEMPERATURE,
            SensorStateClass.MEASUREMENT,
            enabled_by_default=False,
            value_fn=lambda c: c.cur_period_temp,
            attrs_fn=lambda c: {
                "monthly_history": [
                    {"year": me.year, "month": me.month, "avg_temp": me.avg_temp}
                    for me in c.monthly[:24]
                    if me.avg_temp is not None
                ],
            },
            entry_id=entry_id,
            history_fn=lambda c: [
                (me.year, me.month, me.avg_temp)
                for me in c.monthly
                if me.avg_temp is not None
            ],
        )
    )
    sensors.append(
        MijnIstaSensor(
            coordinator,
            cuid,
            "avg_temp_previous_period",
            "Previous period avg temperature",
            UnitOfTemperature.CELSIUS,
            SensorDeviceClass.TEMPERATURE,
            SensorStateClass.MEASUREMENT,
            enabled_by_default=False,
            value_fn=lambda c: c.prev_period_temp,
        )
    )

    if device_name:
        for s in sensors:
            s._device_name = device_name

    return sensors


# ── platform setup ──────────────────────────────────────────────────────────


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up mijn.ista.nl sensors from a config entry."""
    coordinator: MijnIstaCoordinator = config_entry.runtime_data

    entities: list[MijnIstaSensor] = []
    username = config_entry.data.get(CONF_USERNAME) if config_entry.data else None
    if coordinator.data:
        for cuid, customer in coordinator.data.items():
            built = _build_sensors(
                coordinator,
                cuid,
                customer,
                entry_id=config_entry.entry_id,
                username=username,
            )
            _LOGGER.debug("Registering %d sensors for cuid=%s", len(built), cuid)
            entities.extend(built)

    async_add_entities(entities)
    _remove_stale_device_month_sensors(hass, config_entry, entities)


def _remove_stale_device_month_sensors(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    entities: list[MijnIstaSensor],
) -> None:
    """Remove per-meter Month sensors ista's API no longer supplies data for.

    ista dropped the per-device breakdown (DeviceConsumptions) from
    MonthValues entirely, so these entities (unique_id suffix
    "..._dev<meter_id>_month") can never be recreated — left alone they'd
    sit in the registry as permanently Unavailable.
    """
    current_unique_ids = {e.unique_id for e in entities}
    ent_reg = async_get_entity_registry(hass)
    for entry in async_entries_for_config_entry(ent_reg, config_entry.entry_id):
        if entry.unique_id in current_unique_ids:
            continue
        if "_dev" not in entry.unique_id or not entry.unique_id.endswith("_month"):
            continue
        _LOGGER.info(
            "Removing %s: ista no longer provides per-meter monthly data",
            entry.entity_id,
        )
        ent_reg.async_remove(entry.entity_id)
