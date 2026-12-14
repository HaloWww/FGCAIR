from __future__ import annotations

import asyncio
import logging
import math
from datetime import datetime, timedelta
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .api import FGCAirClient, FGCAirSession, merge_state_cache
from .const import (
    CONF_DEVICES,
    CONF_SELECTED_DIDS,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    PLATFORMS,
    SIGNAL_STATE_UPDATED,
    SPEED_TO_FAN,
)

_LOGGER = logging.getLogger(__name__)


def _integer(lo: int, hi: int):
    def validate(value: Any) -> int:
        if (
            type(value) not in (int, float)
            or not lo <= value <= hi
            or int(value) != value
        ):
            raise vol.Invalid(f"请输入 {lo} 到 {hi} 之间的整数")
        return int(value)

    return validate


def _temperature(value: Any) -> float:
    if isinstance(value, bool):
        raise vol.Invalid("无效的温度")
    v = vol.Coerce(float)(value)
    if not math.isfinite(v) or not 18 <= v <= 30 or not (2 * v).is_integer():
        raise vol.Invalid("温度范围 18–30°C，步长 0.5°C")
    return v


def _client_for(hass: HomeAssistant, call: ServiceCall) -> FGCAirClient:
    """Resolve current entry at call time, including after an options reload."""
    entry_id = call.data.get("config_entry_id")
    did = call.data.get("did")
    matches = [
        data["client"]
        for key, data in hass.data.get(DOMAIN, {}).items()
        if data.get("ready")
        and (entry_id is None or entry_id == key)
        and (did is None or did in data["selected"])
    ]
    if len(matches) != 1:
        raise ServiceValidationError("请选择一个已加载的 FGCAir 配置项及其中的设备")
    return matches[0]


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    if _patch_homekit_climate():
        hass.async_create_task(_async_reload_homekit_after_patch(hass))

    async def refresh_token(call: ServiceCall) -> None:
        await _client_for(hass, call).ensure_session(force=True)

    async def test_control(call: ServiceCall) -> None:
        names = {
            "power": "Power",
            "mode": "Mode",
            "temperature": "Temp",
            "speed": "Speed",
        }
        attrs = {
            f"{prefix}_indoor_PK{call.data['pk_index']}": call.data[key]
            for key, prefix in names.items()
            if key in call.data
        }
        if not attrs:
            raise ServiceValidationError("请提供开关、模式、温度或风速")
        await _client_for(hass, call).control_sequence(call.data["did"], attrs)

    hass.services.async_register(
        DOMAIN,
        "refresh_token",
        refresh_token,
        schema=vol.Schema({vol.Optional("config_entry_id"): str}),
    )
    hass.services.async_register(
        DOMAIN,
        "test_control",
        test_control,
        schema=vol.Schema(
            {
                vol.Optional("config_entry_id"): str,
                vol.Required("did"): vol.All(str, vol.Length(min=1)),
                vol.Optional("pk_index", default=4): _integer(0, 12),
                vol.Optional("power"): bool,
                vol.Optional("mode"): _integer(0, 4),
                vol.Optional("temperature"): _temperature,
                vol.Optional("speed"): _integer(0, 6),
            }
        ),
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if _patch_homekit_climate():
        hass.async_create_task(_async_reload_homekit_after_patch(hass))
    session = None
    if entry.data.get("uid") and entry.data.get("token"):
        session = FGCAirSession(
            entry.data["uid"], entry.data["token"], entry.data.get("expire_at")
        )
    client = FGCAirClient(entry.data["username"], entry.data["password"], session)
    store: Store[dict] = Store(
        hass, 1, f"{DOMAIN}_{entry.entry_id}_state", serialize_in_event_loop=True
    )
    cache = await store.async_load() or {}
    interval = int(entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))
    selected = set(entry.data.get(CONF_SELECTED_DIDS, []))
    devices = [d for d in entry.data.get(CONF_DEVICES, []) if isinstance(d, dict)]
    by_did = {str(d.get("did")): d for d in devices}
    # A restored cache or a local write does not prove the device is online.
    stale = set(selected)
    full_reports: dict[str, tuple[int, float, dict[str, Any]]] = {}
    versions: dict[str, dict[str, int]] = {}
    runtime = {
        "client": client,
        "store": store,
        "state_cache": cache,
        "ready": False,
        "selected": selected,
        "reported_fields": versions,
        "full_reports": full_reports,
        "stale_dids": stale,
    }
    table = hass.data.setdefault(DOMAIN, {})
    table[entry.entry_id] = runtime

    def active() -> bool:
        return table.get(entry.entry_id) is runtime and runtime["ready"]

    @callback
    def save_session(fresh: FGCAirSession) -> None:
        if not active():
            return
        values = {"uid": fresh.uid, "token": fresh.token, "expire_at": fresh.expire_at}
        if any(entry.data.get(k) != v for k, v in values.items()):
            hass.config_entries.async_update_entry(entry, data={**entry.data, **values})

    async def handle_report(did: str, attrs: dict[str, Any]) -> None:
        if not active() or did not in selected or not attrs:
            return
        revisions = versions.setdefault(did, {})
        for key in attrs:
            revisions[key] = revisions.get(key, 0) + 1
        # The short speed/mode broadcasts do not confirm power or setpoint.
        was_stale = did in stale
        if "Power_indoor_PK4" in attrs:
            previous = full_reports.get(did)
            sequence = previous[0] + 1 if previous else 1
            full_reports[did] = (sequence, hass.loop.time(), attrs.copy())
            stale.discard(did)
        old = cache.get(did, {}).get("attrs", {})
        changed = any(k not in old or old[k] != v for k, v in attrs.items())
        merge_state_cache(cache, by_did.get(did, {"did": did}), attrs)
        if changed or was_stale != (did in stale):
            async_dispatcher_send(hass, SIGNAL_STATE_UPDATED, did)
            # Coalesce bursts from multiple units into a single disk write.
            store.async_delay_save(lambda: cache, 3)

    @callback
    def check_freshness(_now: datetime) -> None:
        if not active():
            return
        now = hass.loop.time()
        max_age = max(90, 3 * (interval + 0.35 * len(selected)))
        for did, (_, stamp, _) in full_reports.items():
            if did not in stale and now - stamp > max_age:
                stale.add(did)
                async_dispatcher_send(hass, SIGNAL_STATE_UPDATED, did)

    async def options_changed(hass: HomeAssistant, changed: ConfigEntry) -> None:
        if (
            active()
            and int(changed.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL))
            != interval
        ):
            await hass.config_entries.async_reload(changed.entry_id)

    client.on_session_refresh = save_session
    client.set_ws_message_callback(handle_report)
    try:
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        runtime["ready"] = True
        runtime["remove_listener"] = entry.add_update_listener(options_changed)
        runtime["remove_timer"] = async_track_time_interval(
            hass, check_freshness, timedelta(seconds=30)
        )
        await client.start_ws_listener(list(selected), interval, devices)
    except (Exception, asyncio.CancelledError):
        runtime["ready"] = False
        for key in ("remove_listener", "remove_timer"):
            if key in runtime:
                runtime[key]()
        table.pop(entry.entry_id, None)
        await client.stop_ws_listener()
        raise
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    data = hass.data[DOMAIN][entry.entry_id]
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    data["ready"] = False
    data["remove_listener"]()
    data["remove_timer"]()
    data["client"].on_session_refresh = None
    await data["client"].stop_ws_listener()
    await data["store"].async_save(data["state_cache"])
    hass.data[DOMAIN].pop(entry.entry_id, None)
    return True


def _patch_homekit_climate() -> bool:
    fan_modes_changed = _patch_homekit_climate_fan_modes()
    modes_changed = _patch_homekit_climate_modes()
    names_changed = _patch_homekit_climate_configured_names()
    return fan_modes_changed or modes_changed or names_changed


def _patch_homekit_climate_fan_modes() -> bool:
    try:
        # Home Assistant moved the shared fan tables out of type_thermostats.
        try:
            from homeassistant.components.homekit import climate_util as fan_defs
        except ImportError:
            from homeassistant.components.homekit import type_thermostats as fan_defs
    except (ImportError, RuntimeError) as exc:
        _LOGGER.debug("FGCAir HomeKit climate fan mode patch skipped: %s", exc)
        return False

    modes = getattr(fan_defs, "PRE_DEFINED_FAN_MODES", None)
    speeds = getattr(fan_defs, "ORDERED_FAN_SPEEDS", None)
    if not isinstance(modes, set) or not isinstance(speeds, list):
        _LOGGER.warning("FGCAir HomeKit fan tables unavailable; skipping speed mapping")
        return False

    ordered = [SPEED_TO_FAN[i].lower() for i in (1, 2, 3, 4, 5, 6, 0)]
    merged = [key for key in speeds if key not in ordered] + ordered
    changed = not modes.issuperset(ordered) or speeds != merged
    modes.update(ordered)
    speeds[:] = merged
    if changed:
        _LOGGER.info(
            "FGCAir HomeKit climate fan modes enabled: %s", list(SPEED_TO_FAN.values())
        )
    return changed


def _patch_homekit_climate_modes() -> bool:
    try:
        from homeassistant.components.homekit import type_thermostats
        from homeassistant.helpers import entity_registry as er
    except (ImportError, RuntimeError) as exc:
        _LOGGER.debug("FGCAir HomeKit climate mode patch skipped: %s", exc)
        return False

    thermostat_cls = type_thermostats.Thermostat
    if getattr(thermostat_cls, "_fgcair_dry_auto_patch", False):
        return False

    dry_auto_entities: set[str] = set()
    original_configure_hvac_modes = thermostat_cls._configure_hvac_modes
    original_hk_hvac_mode_from_state = type_thermostats._hk_hvac_mode_from_state

    def is_fgcair_entity(self: Any, entity_id: str) -> bool:
        entity_entry = er.async_get(self.hass).async_get(entity_id)
        return entity_entry is not None and entity_entry.platform == DOMAIN

    def fgcair_configure_hvac_modes(self: Any, state: Any) -> None:
        raw_modes = (
            state.attributes.get("hvac_modes") or type_thermostats.DEFAULT_HVAC_MODES
        )
        hvac_modes = set(raw_modes)
        if (
            is_fgcair_entity(self, state.entity_id)
            and type_thermostats.HVACMode.DRY in hvac_modes
        ):
            dry_auto_entities.add(state.entity_id)
            mapping = {}
            for homekit_mode, hass_mode in (
                (type_thermostats.HC_HEAT_COOL_OFF, type_thermostats.HVACMode.OFF),
                (type_thermostats.HC_HEAT_COOL_HEAT, type_thermostats.HVACMode.HEAT),
                (type_thermostats.HC_HEAT_COOL_COOL, type_thermostats.HVACMode.COOL),
                (type_thermostats.HC_HEAT_COOL_AUTO, type_thermostats.HVACMode.DRY),
            ):
                if hass_mode in hvac_modes:
                    mapping[homekit_mode] = hass_mode
            self.hc_homekit_to_hass = mapping
            self.hc_hass_to_homekit = {
                hass_mode: homekit_mode for homekit_mode, hass_mode in mapping.items()
            }
            return

        dry_auto_entities.discard(state.entity_id)
        original_configure_hvac_modes(self, state)

    def fgcair_hk_hvac_mode_from_state(state: Any) -> int | None:
        if (
            state.entity_id in dry_auto_entities
            and state.state == type_thermostats.HVACMode.DRY.value
        ):
            return type_thermostats.HC_HEAT_COOL_AUTO
        return original_hk_hvac_mode_from_state(state)

    thermostat_cls._configure_hvac_modes = fgcair_configure_hvac_modes
    thermostat_cls._fgcair_dry_auto_patch = True
    type_thermostats._hk_hvac_mode_from_state = fgcair_hk_hvac_mode_from_state
    _LOGGER.info("FGCAir HomeKit climate dry mode exposed as Auto")
    return True


def _patch_homekit_climate_configured_names() -> bool:
    try:
        from homeassistant.components.homekit import type_thermostats
        from homeassistant.components.homekit.const import (
            CHAR_CONFIGURED_NAME,
            SERV_FANV2,
            SERV_THERMOSTAT,
        )
        from homeassistant.components.homekit.util import cleanup_name_for_homekit
        from homeassistant.helpers import entity_registry as er
    except (ImportError, RuntimeError) as exc:
        _LOGGER.debug("FGCAir HomeKit configured name patch skipped: %s", exc)
        return False

    thermostat_cls = type_thermostats.Thermostat
    if getattr(thermostat_cls, "_fgcair_configured_name_patch", False):
        return False

    original_init = thermostat_cls.__init__

    def is_fgcair_entity(self: Any) -> bool:
        entity_entry = er.async_get(self.hass).async_get(self.entity_id)
        return entity_entry is not None and entity_entry.platform == DOMAIN

    def fgcair_thermostat_init(self: Any, *args: Any, **kwargs: Any) -> None:
        original_init(self, *args, **kwargs)
        if not is_fgcair_entity(self):
            return

        name = cleanup_name_for_homekit(self.display_name)
        for service_name in (SERV_THERMOSTAT, SERV_FANV2):
            service = self.get_service(service_name)
            if service is None:
                continue
            char = self.driver.loader.get_char(CHAR_CONFIGURED_NAME)
            service.add_characteristic(char)
            if char.broker is None:
                char.broker = self
                self.iid_manager.assign(char)
            service.configure_char(
                CHAR_CONFIGURED_NAME,
                value=name,
            )

    thermostat_cls.__init__ = fgcair_thermostat_init
    thermostat_cls._fgcair_configured_name_patch = True
    _LOGGER.info("FGCAir HomeKit configured names enabled for climate services")
    return True


def _bridge_can_include_climate(options: dict[str, Any]) -> bool:
    """Skip bridges whose filter explicitly excludes every climate entity."""
    f = options.get("filter") or {}
    includes = f.get("include_entities", ())
    domains = f.get("include_domains", ())
    if "climate" in domains or any(key.startswith("climate.") for key in includes):
        return True
    if f.get("include_entity_globs"):
        return True
    if includes or domains:
        return False
    return "climate" not in f.get("exclude_domains", ())


async def _async_reload_homekit_after_patch(hass: HomeAssistant) -> None:
    key = f"{DOMAIN}_homekit_reloaded"
    if hass.data.get(key):
        return
    hass.data[key] = True
    await asyncio.sleep(15)
    for entry in hass.config_entries.async_entries("homekit"):
        # Only loaded bridges need the changed climate mapping. Do not reload
        # camera accessories or restart bridges the administrator disabled.
        if (
            entry.disabled_by is not None
            or entry.state.value != "loaded"
            or entry.options.get("mode") == "accessory"
            or not _bridge_can_include_climate(entry.options)
        ):
            continue
        await hass.config_entries.async_reload(entry.entry_id)
        _LOGGER.info("FGCAir reloaded a HomeKit bridge for climate compatibility")
