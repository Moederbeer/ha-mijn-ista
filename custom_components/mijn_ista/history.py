"""Historic data import for mijn.ista.nl.

ista's MonthValues endpoint returns roughly 12-24 months of history, but
the integration only exposes the most recent month as sensor *state* —
older months live in attributes and never reach the recorder. This module
backfills those months into Home Assistant's history by firing synthetic
``state_changed`` events with past timestamps: the recorder builds its
rows from ``State.last_updated``/``State.last_changed``, so the points
land at the correct position in time, while the live state machine is
left untouched (only the entity's own writes update that).

Idempotency: imported month keys are persisted per config entry in a
storage collection (``.storage/<DOMAIN>_history_import``), so restarts
and reloads never duplicate rows. Months that appear later — ista
publishes a new month, or KNMI finalises a temperature value — are picked
up on the next coordinator update; only keys that were not imported yet
are fired.

Per-meter totals for past *billing periods* are imported the same way by
``async_import_missing_periods``; ista exposes room-level history only per
period (never per month). Their marker keys carry a ``period-`` prefix so
they can never collide with month keys in the same per-sensor marker list.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any, Final

from homeassistant.core import (
    EVENT_STATE_CHANGED,
    Context,
    HomeAssistant,
    State,
)
from homeassistant.helpers.storage import Store

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION: Final = 1
STORAGE_KEY: Final = f"{DOMAIN}_history_import"

# hass.data cache holding (Store, {entry_id: {unique_id: [month keys]}}).
_DATA_KEY: Final = f"{DOMAIN}_imported_history_cache"


def month_key(year: int, month: int) -> str:
    """Return the marker key for a calendar month."""
    return f"{year:04d}-{month:02d}"


def month_start(year: int, month: int) -> datetime:
    """Return UTC midnight at the start of a calendar month."""
    return datetime(year, month, 1, tzinfo=UTC)


async def _async_get_store(
    hass: HomeAssistant,
) -> tuple[Store[dict[str, dict[str, list[str]]]], dict[str, dict[str, list[str]]]]:
    """Return the (cached) marker store and its loaded contents."""
    cached = hass.data.get(_DATA_KEY)
    if cached is None:
        store: Store[dict[str, dict[str, list[str]]]] = Store(
            hass, STORAGE_VERSION, STORAGE_KEY
        )
        data = await store.async_load() or {}
        cached = (store, data)
        hass.data[_DATA_KEY] = cached
    return cached


async def async_clear_imported(hass: HomeAssistant, entry_id: str) -> None:
    """Forget which months were imported for one config entry.

    Used by the ``import_history`` service to force a re-import; already
    recorded months will be fired again (duplicating those rows).
    """
    store, data = await _async_get_store(hass)
    if data.pop(entry_id, None) is not None:
        await store.async_save(data)


async def async_import_missing_months(
    hass: HomeAssistant,
    entry_id: str,
    *,
    entity_id: str | None,
    unique_id: str,
    months: list[tuple[int, int, Any]],
) -> int:
    """Import months ista reports that the recorder has not seen yet.

    ``months`` is a list of ``(year, month, value)`` triples; order does
    not matter (duplicates collapse, events fire oldest-first). Returns
    the number of months imported. Does nothing when the recorder is not
    loaded or no entity_id is known yet.
    """
    if not entity_id:
        return 0
    if "recorder" not in hass.config.components:
        # Without a recorder there is nowhere to backfill history into;
        # leave the marker untouched so a later run can still import.
        _LOGGER.debug(
            "Recorder not loaded — skipping historic import for %s", entity_id
        )
        return 0

    store, data = await _async_get_store(hass)
    entry_marker: dict[str, list[str]] = data.setdefault(entry_id, {})
    imported = set(entry_marker.get(unique_id, []))

    # Collapse duplicate month keys (last value wins), drop imported ones.
    todo: dict[str, tuple[int, int, Any]] = {}
    for year, month, value in months:
        key = month_key(year, month)
        if key not in imported:
            todo[key] = (year, month, value)
    if not todo:
        return 0

    for key in sorted(todo):  # oldest first
        year, month, value = todo[key]
        ts = month_start(year, month)
        state = State(
            entity_id,
            str(value),
            {"month": key},
            last_changed=ts,
            last_updated=ts,
            context=Context(),
        )
        hass.bus.async_fire(
            EVENT_STATE_CHANGED,
            {"entity_id": entity_id, "old_state": None, "new_state": state},
        )

    entry_marker[unique_id] = sorted({*imported, *todo})
    await store.async_save(data)
    _LOGGER.info(
        "Imported %d historic month(s) into %s: %s",
        len(todo),
        entity_id,
        ", ".join(sorted(todo)),
    )
    return len(todo)


PERIOD_KEY_PREFIX: Final = "period-"


def period_key(start_iso: str) -> str:
    """Return the marker key for a billing period (namespaced)."""
    return f"{PERIOD_KEY_PREFIX}{start_iso[:10]}"


def _parse_period_ts(iso: str) -> datetime:
    """Parse an API ISO timestamp to a UTC-aware datetime."""
    dt = datetime.fromisoformat(iso)
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


async def async_import_missing_periods(
    hass: HomeAssistant,
    entry_id: str,
    *,
    entity_id: str | None,
    unique_id: str,
    points: list[tuple[str, str, Any]],
) -> int:
    """Import billing-period meter totals the recorder has not seen yet.

    ``points`` is a list of ``(start_iso, end_iso, value)`` triples — one
    per billing period ista reports for a meter. Each un-imported point is
    fired as a past-dated state at the period's start; marker keys carry a
    ``period-`` prefix so they can never collide with month keys in the
    same per-sensor marker list. Returns the number of periods imported.
    Does nothing when the recorder is not loaded or no entity_id is known.
    """
    if not entity_id:
        return 0
    if "recorder" not in hass.config.components:
        # Without a recorder there is nowhere to backfill history into;
        # leave the marker untouched so a later run can still import.
        _LOGGER.debug("Recorder not loaded — skipping period import for %s", entity_id)
        return 0

    store, data = await _async_get_store(hass)
    entry_marker: dict[str, list[str]] = data.setdefault(entry_id, {})
    imported = set(entry_marker.get(unique_id, []))

    # Collapse duplicate period keys (last value wins), drop imported ones.
    todo: dict[str, tuple[str, str, Any]] = {}
    for start_iso, end_iso, value in points:
        if not start_iso:
            continue
        key = period_key(start_iso)
        if key not in imported:
            todo[key] = (start_iso, end_iso, value)
    if not todo:
        return 0

    for key in sorted(todo):  # oldest first (ISO dates sort chronologically)
        start_iso, end_iso, value = todo[key]
        ts = _parse_period_ts(start_iso)
        state = State(
            entity_id,
            str(value),
            {"period_start": start_iso[:10], "period_end": (end_iso or "")[:10]},
            last_changed=ts,
            last_updated=ts,
            context=Context(),
        )
        hass.bus.async_fire(
            EVENT_STATE_CHANGED,
            {"entity_id": entity_id, "old_state": None, "new_state": state},
        )

    entry_marker[unique_id] = sorted({*imported, *todo})
    await store.async_save(data)
    _LOGGER.info(
        "Imported %d historic billing period(s) into %s: %s",
        len(todo),
        entity_id,
        ", ".join(sorted(todo)),
    )
    return len(todo)
