"""Expose the last full device report separately from optimistic HA state."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .api import indoor_index
from .const import CONF_DEVICES, DOMAIN


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, config_entry: ConfigEntry
) -> dict[str, Any]:
    """Allowlist only operational fields. Never expose credentials or device IDs."""
    data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id)
    if not data or not data.get("ready"):
        return {"ready": False}
    now = hass.loop.time()
    units = []
    for device in config_entry.data.get(CONF_DEVICES, []):
        if not isinstance(device, dict):
            continue
        did = device.get("did")
        if did not in data["selected"]:
            continue
        snapshot = data["full_reports"].get(did)
        unit = {"index": indoor_index(device), "stale": did in data["stale_dids"]}
        if snapshot:
            sequence, stamp, attrs = snapshot
            unit.update(
                full_report_count=sequence,
                age_s=round(now - stamp, 2),
                power=attrs.get("Power_indoor_PK4"),
                mode=attrs.get("Mode_indoor_PK4"),
                speed=attrs.get("Speed_indoor_PK4"),
                setpoint=attrs.get("Temp_indoor_PK4"),
                room_raw=attrs.get("Roomtemp_indoor_PK4"),
            )
        units.append(unit)
    return {"ready": True, "units": units}
