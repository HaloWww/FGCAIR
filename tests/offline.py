"""Minimal in-memory HA support for the entity and protocol tests."""

import enum
import importlib
import os
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch


class HVACMode(enum.StrEnum):
    OFF = "off"
    HEAT = "heat"
    COOL = "cool"
    HEAT_COOL = "heat_cool"
    AUTO = "auto"
    DRY = "dry"
    FAN_ONLY = "fan_only"


class Feature(enum.IntFlag):
    TARGET_TEMPERATURE = 1
    FAN_MODE = 2
    TURN_ON = 4
    TURN_OFF = 8


class Entity:
    native_temperature_unit = "°C"

    @property
    def hvac_modes(self):
        return self._attr_hvac_modes

    def async_write_ha_state(self):
        pass

    def async_on_remove(self, callback):
        self.hass.cleanup.append(callback)


def connect(hass, signal, callback):
    callbacks = hass.listeners.setdefault(signal, [])
    callbacks.append(callback)
    return lambda: callbacks.remove(callback)


def send(hass, signal, *args):
    for callback in list(hass.listeners.get(signal, [])):
        callback(*args)


def track_state(hass, entity_ids, callback):
    (entity_id,) = entity_ids
    return connect(hass, entity_id, callback)


def _module(name, **members):
    module = ModuleType(name)
    module.__dict__.update(members)
    return module


def _load_components():
    """Import only the modules being tested and restore the process import table."""
    default = Path(__file__).resolve().parents[1] / "custom_components" / "fgcair"
    source = Path(os.environ.get("FG_COMPONENT_DIR", default)).resolve()
    modules = [
        _module("_test_fgcair", __path__=[str(source)]),
        _module("homeassistant", __path__=[]),
        _module("homeassistant.components", __path__=[]),
        _module("homeassistant.helpers", __path__=[]),
        _module(
            "homeassistant.components.climate",
            ClimateEntity=Entity,
            ClimateEntityFeature=Feature,
            HVACMode=HVACMode,
        ),
        _module("homeassistant.components.select", SelectEntity=Entity),
        _module("homeassistant.config_entries", ConfigEntry=SimpleNamespace),
        _module(
            "homeassistant.helpers.start",
            async_at_started=lambda h, cb: connect(h, "started", cb),
        ),
        _module(
            "homeassistant.const",
            ATTR_TEMPERATURE="temperature",
            UnitOfTemperature=SimpleNamespace(CELSIUS="°C", FAHRENHEIT="°F"),
        ),
        _module(
            "homeassistant.core", HomeAssistant=SimpleNamespace, callback=lambda f: f
        ),
        _module(
            "homeassistant.helpers.dispatcher",
            async_dispatcher_connect=connect,
            async_dispatcher_send=send,
        ),
        _module("homeassistant.helpers.entity_platform", AddEntitiesCallback=object),
        _module(
            "homeassistant.helpers.event", async_track_state_change_event=track_state
        ),
    ]
    stubs = {module.__name__: module for module in modules}
    stubs["paho.mqtt.client"] = None
    with patch.dict(sys.modules, stubs):
        api = importlib.import_module("_test_fgcair.api")
        api.API_BASE = "http://example.invalid"
        return (
            api,
            importlib.import_module("_test_fgcair.climate"),
            importlib.import_module("_test_fgcair.select"),
            importlib.import_module("_test_fgcair.diagnostics"),
        )


api, climate, select, diagnostics = _load_components()
