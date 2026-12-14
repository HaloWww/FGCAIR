from __future__ import annotations

from typing import Any

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import (
    async_dispatcher_connect,
    async_dispatcher_send,
)
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.start import async_at_started

from .api import indoor_index
from .const import CONF_DEVICES, CONF_SELECTED_DIDS, CONF_TEMP_SOURCE_ENTITY_ID, DOMAIN
from .temperature import (
    SIGNAL_SOURCES_CHANGED,
    configured_source,
    source_links,
    temperature_from_state,
    would_cycle,
)

SELF_OPTION = "自身室温"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    selected = set(entry.data.get(CONF_SELECTED_DIDS, []))
    devices = _configured_devices(entry)
    async_add_entities(
        [
            FGCAirTemperatureSourceSelect(hass, entry, device)
            for device in devices
            if device.get("did") in selected
        ],
        True,
    )


def _configured_devices(entry: ConfigEntry) -> list[dict[str, Any]]:
    devices = entry.data.get(CONF_DEVICES)
    if isinstance(devices, list) and devices:
        return [device for device in devices if isinstance(device, dict)]
    selected = set(entry.data.get(CONF_SELECTED_DIDS, []))
    return [
        {"did": did, "product_name": "FGCAir 室内机", "mac": "", "dev_alias": ""}
        for did in selected
    ]


class FGCAirTemperatureSourceSelect(SelectEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_icon = "mdi:thermometer"
    _attr_translation_key = "temperature_source"

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, device: dict[str, Any]
    ) -> None:
        self.hass = hass
        self.entry = entry
        self.device = device
        self.did = str(device["did"])
        self.index = indoor_index(device)
        self._attr_unique_id = f"fgcair_{self.did}_temperature_source"
        self._attr_name = "当前室温来源"
        device_name = _device_name(device, self.index)
        self._attr_device_info = {
            "identifiers": {(DOMAIN, self.did)},
            "name": device_name,
            "manufacturer": "FGCAir",
            "model": device.get("product_name"),
        }

    @property
    def _cache(self) -> dict[str, Any]:
        return self.hass.data[DOMAIN][self.entry.entry_id]["state_cache"]

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, SIGNAL_SOURCES_CHANGED, self._handle_sources_changed
            )
        )
        if not self.hass.is_running:
            self.async_on_remove(
                async_at_started(self.hass, self._handle_sources_changed)
            )

    @callback
    def _handle_sources_changed(self, event: Any = None) -> None:
        self.async_write_ha_state()

    @property
    def options(self) -> list[str]:
        return [SELF_OPTION, *self._temperature_entity_options().keys()]

    @property
    def current_option(self) -> str | None:
        entity_id = self._valid_source()
        return self._label(entity_id) if entity_id else SELF_OPTION

    def _valid_source(self) -> str | None:
        source = configured_source(self._cache, self.did)
        owner = (
            self.hass.data[DOMAIN][self.entry.entry_id]
            .get("climate_ids", {})
            .get(self.did)
        )
        if source and would_cycle(source_links(self.hass), owner, source):
            return None
        return source

    def _label(self, entity_id: str) -> str:
        state = self.hass.states.get(entity_id)
        name = state.name if state and state.name else entity_id
        return f"{name} ({entity_id})"

    async def async_select_option(self, option: str) -> None:
        data = self.hass.data[DOMAIN][self.entry.entry_id]
        cache = data["state_cache"]
        device_cache = (
            cache.get(self.did, {}) if isinstance(cache.get(self.did), dict) else {}
        )
        if option == SELF_OPTION:
            device_cache.pop(CONF_TEMP_SOURCE_ENTITY_ID, None)
        else:
            entity_id = self._temperature_entity_options().get(option)
            owner = data.get("climate_ids", {}).get(self.did)
            if not entity_id or would_cycle(source_links(self.hass), owner, entity_id):
                raise ValueError("室温来源无效或构成循环引用")
            device_cache[CONF_TEMP_SOURCE_ENTITY_ID] = entity_id
        cache[self.did] = device_cache
        data["state_cache"] = cache
        await data["store"].async_save(cache)
        async_dispatcher_send(self.hass, SIGNAL_SOURCES_CHANGED)

    def _temperature_entity_options(self) -> dict[str, str]:
        options: dict[str, str] = {}
        owner = (
            self.hass.data[DOMAIN][self.entry.entry_id]
            .get("climate_ids", {})
            .get(self.did)
        )
        links = source_links(self.hass)
        for state in self.hass.states.async_all(("sensor", "climate")):
            if (
                temperature_from_state(state, self.hass.config.units.temperature_unit)
                is None
            ):
                continue
            if state.entity_id.startswith("climate.") and would_cycle(
                links, owner, state.entity_id
            ):
                continue
            name = state.name or state.entity_id
            label = f"{name} ({state.entity_id})"
            options[label] = state.entity_id
        # Keep the selection stable through a short outage. The climate entity
        # falls back to its own room reading until the source returns.
        source = self._valid_source()
        if source:
            options[self._label(source)] = source
        return dict(sorted(options.items(), key=lambda item: item[0]))


def _device_name(device: dict[str, Any], index: int | None) -> str:
    if index is not None:
        return f"室内机 {index}"
    return str(device.get("dev_alias") or device.get("product_name") or "FGCAir 室内机")
