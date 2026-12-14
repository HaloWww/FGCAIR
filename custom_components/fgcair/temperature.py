"""Read external temperatures without changing the indoor unit's own readings."""

from __future__ import annotations

from math import isfinite
from typing import Any

from homeassistant.const import UnitOfTemperature

from .const import CONF_TEMP_SOURCE_ENTITY_ID, DOMAIN

SIGNAL_SOURCES_CHANGED = f"{DOMAIN}_temperature_sources_changed"


def temperature_from_state(
    state: Any, default_unit: str = UnitOfTemperature.CELSIUS
) -> float | None:
    """Return degrees Celsius, or None if this source cannot currently be used."""
    if state is None or state.state in ("unknown", "unavailable"):
        return None
    attrs = state.attributes
    if state.entity_id.startswith("climate."):
        raw = attrs.get("current_temperature")
        unit = (
            attrs.get("temperature_unit")
            or attrs.get("unit_of_measurement")
            or default_unit
        )
    elif state.entity_id.startswith("sensor."):
        raw = state.state
        unit = attrs.get("unit_of_measurement")
        if unit is None and attrs.get("device_class") == "temperature":
            unit = default_unit
    else:
        return None
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if not isfinite(value):
        return None
    if unit == UnitOfTemperature.FAHRENHEIT:
        return round((value - 32) / 1.8, 1)
    if unit == "K":
        return round(value - 273.15, 1)
    return value if unit == UnitOfTemperature.CELSIUS else None


def configured_source(cache: dict[str, Any], did: str) -> str | None:
    record = cache.get(did)
    source = (
        record.get(CONF_TEMP_SOURCE_ENTITY_ID) if isinstance(record, dict) else None
    )
    return (
        source
        if isinstance(source, str) and source.startswith(("sensor.", "climate."))
        else None
    )


def source_links(hass: Any) -> dict[str, str | None]:
    """Include other FGCAir entries, since sources are chosen across HA."""
    return {
        entity_id: configured_source(data["state_cache"], did)
        for data in hass.data[DOMAIN].values()
        if isinstance(data, dict)
        for did, entity_id in data.get("climate_ids", {}).items()
    }


def would_cycle(links: dict[str, str | None], owner: str | None, source: str) -> bool:
    seen: set[str] = set()
    while source:
        if source == owner or source in seen:
            return True
        seen.add(source)
        source = links.get(source) or ""
    return False
