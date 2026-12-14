"""Exercise climate and selector behavior against in-memory Home Assistant states."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

if __package__:
    from .offline import api, climate, diagnostics, select
else:
    from offline import api, climate, diagnostics, select


class States(dict):
    def async_all(self, domains):
        return [s for s in self.values() if s.entity_id.partition(".")[0] in domains]

    def add(self, entity_id, name, state, **attributes):
        self[entity_id] = SimpleNamespace(
            entity_id=entity_id, name=name, state=state, attributes=attributes
        )


class EntityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.states = States()
        self.states.add("sensor.other", "Room", "14.1", unit_of_measurement="°C")
        self.states.add(
            "climate.self", "AC", "cool", current_temperature=22, temperature_unit="°C"
        )
        self.states.add(
            "climate.f",
            "External",
            "cool",
            current_temperature=68,
            temperature_unit="°F",
        )
        attrs = {
            "Roomtemp_indoor_PK4": 194,
            "Power_indoor_PK4": True,
            "Mode_indoor_PK4": 4,
            "Speed_indoor_PK4": 2,
            "Temp_indoor_PK4": 23.0,
        }
        device = {"did": "unit"}
        self.control = AsyncMock()
        self.data = {
            "store": SimpleNamespace(async_save=AsyncMock()),
            "state_cache": api.merge_state_cache({}, device, attrs),
            "client": SimpleNamespace(control_sequence=self.control),
        }
        self.hass = SimpleNamespace(
            config=SimpleNamespace(units=SimpleNamespace(temperature_unit="°C")),
            is_running=True,
            states=self.states,
            data={"fgcair": {"entry": self.data}},
            loop=asyncio.get_running_loop(),
            listeners={},
            cleanup=[],
        )
        entry = SimpleNamespace(
            entry_id="entry", data={"devices": [device], "selected_dids": ["unit"]}
        )
        self.ac = climate.FGCAirClimate(self.hass, entry, device)
        self.selector = select.FGCAirTemperatureSourceSelect(self.hass, entry, device)
        self.ac.entity_id = "climate.self"
        self.selector.entity_id = "select.self"
        await self.ac.async_added_to_hass()
        await self.selector.async_added_to_hass()

    async def asyncTearDown(self):
        await self.ac.async_will_remove_from_hass()
        for cleanup in self.hass.cleanup:
            cleanup()
        self.assertFalse(self.data["climate_ids"])
        self.assertFalse(any(self.hass.listeners.values()))

    async def test_startup_cleanup_is_safe_after_listener_fired(self):
        self.hass.is_running = False
        selector = select.FGCAirTemperatureSourceSelect(
            self.hass, self.ac.entry, self.ac.device
        )
        selector.async_write_ha_state = Mock()
        with unittest.mock.patch.object(select, "async_at_started") as register:
            cleanup = Mock()
            register.return_value = cleanup
            await selector.async_added_to_hass()
            register.assert_called_once_with(
                self.hass, selector._handle_sources_changed
            )
            register.call_args.args[1](self.hass)
            selector.async_write_ha_state.assert_called_once()
            self.hass.cleanup.pop()()
            cleanup.assert_called_once()

    async def test_diagnostics_only_include_the_last_device_report(self):
        self.data.update(
            ready=True,
            selected={"unit"},
            stale_dids=set(),
            full_reports={
                "unit": (
                    3,
                    self.hass.loop.time(),
                    {
                        "Temp_indoor_PK4": 25.5,
                        "Power_indoor_PK4": False,
                        "other": "private",
                    },
                )
            },
        )
        await self.ac.async_set_temperature(temperature=26)
        result = await diagnostics.async_get_config_entry_diagnostics(
            self.hass, self.ac.entry
        )
        self.assertEqual(self.ac.native_target_temperature, 26)
        self.assertEqual(len(result["units"]), 1)
        report = result["units"][0]
        self.assertEqual(report["setpoint"], 25.5)
        self.assertEqual(report["full_report_count"], 3)
        self.assertIs(report["power"], False)
        self.assertNotIn("private", str(result))
        self.assertNotIn("did", report)
        self.assertNotIn("mesh_id", report)

    def test_push_and_availability(self):
        self.assertFalse(self.ac._attr_should_poll)
        self.assertFalse(self.selector._attr_should_poll)
        self.assertFalse(getattr(self.ac, "_attr_force_update", False))
        self.assertTrue(self.ac.available)
        self.data["stale_dids"] = {"unit"}
        self.assertFalse(self.ac.available)
        self.data["stale_dids"].clear()
        self.assertTrue(self.ac.available)

    async def test_external_sensor_preserves_native_temperature_and_recovers(self):
        self.assertEqual(self.ac.native_current_temperature, 22)
        label = "Room (sensor.other)"
        await self.selector.async_select_option(label)
        self.assertTrue(self.hass.listeners["sensor.other"])
        self.assertEqual(self.ac.native_current_temperature, 14.1)
        cache = self.data["state_cache"]
        self.assertEqual(cache["unit"]["attrs"]["Roomtemp_indoor_PK4"], 194)
        for invalid in ("unavailable", "unknown", "nan", "inf", "bad"):
            with self.subTest(value=invalid):
                self.states["sensor.other"].state = invalid
                self.assertEqual(self.selector.current_option, label)
                self.assertIn(label, self.selector.options)
                self.assertEqual(self.ac.native_current_temperature, 22)
        self.states["sensor.other"].state = "16.4"
        self.assertEqual(self.ac.native_current_temperature, 16.4)
        api.merge_state_cache(cache, self.ac.device, {"Roomtemp_indoor_PK4": 198})
        self.ac._handle_state_updated("unit")
        self.assertEqual(self.ac.native_current_temperature, 16.4)
        await self.selector.async_select_option(select.SELF_OPTION)
        self.assertEqual(self.ac.native_current_temperature, 24)
        self.assertFalse(self.hass.listeners["sensor.other"])
        self.control.assert_not_awaited()

    async def test_temperature_units_and_invalid_inputs(self):
        self.states.add("sensor.k", "Kelvin", "295.15", unit_of_measurement="K")
        self.states.add("sensor.r", "RH", "42", unit_of_measurement="%")
        self.states.add("sensor.infinite", "Invalid", "inf", unit_of_measurement="°C")
        self.assertNotIn("RH (sensor.r)", self.selector.options)
        self.assertNotIn("Invalid (sensor.infinite)", self.selector.options)
        await self.selector.async_select_option("External (climate.f)")
        self.assertEqual(self.ac.native_current_temperature, 20)
        await self.selector.async_select_option("Kelvin (sensor.k)")
        self.assertEqual(self.ac.native_current_temperature, 22)

    async def test_reject_direct_and_cross_entry_cycles(self):
        self.data["state_cache"]["unit"]["temp_source_entity_id"] = "climate.self"
        self.assertEqual(self.ac.native_current_temperature, 22)
        self.assertEqual(self.selector.current_option, select.SELF_OPTION)
        self.hass.data["fgcair"]["other"] = {
            "climate_ids": {"b": "climate.f"},
            "state_cache": {"b": {"temp_source_entity_id": "climate.self"}},
        }
        for option in ("AC (climate.self)", "External (climate.f)"):
            self.assertNotIn(option, self.selector.options)
            with self.assertRaises(ValueError):
                await self.selector.async_select_option(option)

    async def test_power_off_takes_priority_over_temperature(self):
        await self.ac.async_set_temperature(hvac_mode="off", temperature=24)
        self.control.assert_awaited_once_with("unit", {"Power_indoor_PK4": False})
        self.assertEqual(self.ac.hvac_mode, "off")
        self.assertEqual(self.ac.native_target_temperature, 23)

    async def test_modes_auto_alias_and_fan_speeds(self):
        for mode, number in (("auto", 2), ("dry", 2), ("cool", 1), ("heat", 4)):
            with self.subTest(mode=mode):
                await self.ac.async_set_hvac_mode(mode)
                self.control.assert_awaited_with(
                    "unit", {"Power_indoor_PK4": True, "Mode_indoor_PK4": number}
                )
                self.assertEqual(self.ac.hvac_mode, "dry" if mode == "auto" else mode)
        for speed in range(7):
            with self.subTest(speed=speed):
                label = f"{speed}档" if speed else "自动"
                await self.ac.async_set_fan_mode(label)
                self.control.assert_awaited_with("unit", {"Speed_indoor_PK4": speed})
                self.assertEqual(self.ac.fan_mode, label)

    async def test_invalid_target_and_mode_send_nothing(self):
        for value in (float("nan"), float("inf"), float("-inf")):
            with self.assertRaises(ValueError):
                await self.ac.async_set_temperature(temperature=value)
        with self.assertRaises(ValueError):
            await self.ac.async_set_hvac_mode("fan_only")
        self.control.assert_not_awaited()

    async def test_target_rounding_and_clamping_do_not_change_report_time(self):
        cache = self.data["state_cache"]
        cache["unit"]["updated_at"] = 123
        for raw, expected in ((23.3, 23.5), (17, 18), (31.5, 30)):
            with self.subTest(value=raw):
                await self.ac.async_set_temperature(temperature=raw)
                self.control.assert_awaited_with("unit", {"Temp_indoor_PK4": expected})
                self.assertEqual(self.ac.native_target_temperature, expected)
                self.assertEqual(cache["unit"]["updated_at"], 123)

    async def test_newer_report_overrides_only_its_fields(self):
        async def report(did, attrs):
            revisions = self.data["reported_fields"][did]
            key = "Mode_indoor_PK4"
            revisions[key] = revisions.get(key, 0) + 1
            api.merge_state_cache(self.data["state_cache"], self.ac.device, {key: 4})
            self.ac._handle_state_updated(did)

        self.control.side_effect = report
        await self.ac.async_set_temperature(hvac_mode="cool", temperature=22.5)
        self.assertEqual(self.ac.hvac_mode, "heat")
        self.assertEqual(self.ac.native_target_temperature, 22.5)


if __name__ == "__main__":
    unittest.main()
