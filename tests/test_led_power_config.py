from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
import unittest

from sim_control.config_store import (
    CURRENT_CONFIG_VERSION,
    _migrate_v18_to_v19,
    app_config_from_dict,
    app_config_to_dict,
    load_app_config,
    save_app_config,
    validate_app_config,
    validate_led_power_config,
)
from sim_control.models import AppConfig, LedPowerConfig


class LedPowerConfigTests(unittest.TestCase):
    def test_default_config_uses_auto_detection_without_saved_output_state(self):
        config = AppConfig()
        self.assertEqual(config.config_version, 19)
        self.assertEqual(CURRENT_CONFIG_VERSION, 19)
        self.assertEqual(asdict(config.led_power), {
            "port": "", "baud_rate": 9600, "timeout_ms": 1000,
            "usb_vid": 0x0416, "usb_pid": 0x5011,
        })
        self.assertEqual(app_config_to_dict(config)["led_power"], asdict(config.led_power))
        self.assertIsNot(config.led_power, AppConfig().led_power)

    def test_migration_only_adds_missing_led_values_and_preserves_other_settings(self):
        payload = {
            "config_version": 18,
            "led_power": {"port": "COM17", "timeout_ms": 2250},
            "backend": {"simulation_mode": False, "fusion_bt_sdk_path": "camera-sdk"},
            "camera": {"exposure_us": 50000},
            "custom_top": {"keep": True},
        }
        original = deepcopy(payload)
        expected = deepcopy(payload)
        expected["config_version"] = 19
        expected["led_power"] = {**asdict(LedPowerConfig()), **payload["led_power"]}
        self.assertEqual(_migrate_v18_to_v19(deepcopy(payload)), expected)
        config = app_config_from_dict(payload)
        self.assertEqual(config.led_power.port, "COM17")
        self.assertEqual(config.led_power.timeout_ms, 2250)
        self.assertEqual(config.camera.exposure_us, 50000)
        self.assertFalse(config.backend.simulation_mode)
        self.assertEqual(config.backend.fusion_bt_sdk_path, "camera-sdk")
        self.assertEqual(payload, original)

    def test_legacy_migration_and_current_parse_supply_defaults(self):
        for version in (0, 12, 17, 18, 19):
            for simulation_mode in (False, True):
                with self.subTest(version=version, simulation_mode=simulation_mode):
                    config = app_config_from_dict({
                        "config_version": version,
                        "backend": {"simulation_mode": simulation_mode},
                    })
                    self.assertEqual(config.config_version, 19)
                    self.assertEqual(config.led_power, LedPowerConfig())
                    self.assertEqual(config.backend.simulation_mode, simulation_mode)

    def test_custom_config_round_trip_trims_port_and_preserves_backend(self):
        for version in (18, 19):
            with self.subTest(version=version):
                config = app_config_from_dict({
                    "config_version": version,
                    "backend": {"simulation_mode": False, "slm_sdk_path": "slm-sdk"},
                    "led_power": {
                        "port": "  COM27  ", "baud_rate": 19200, "timeout_ms": 2300,
                        "usb_vid": 65535, "usb_pid": 0,
                    },
                })
                expected = {
                    "port": "COM27", "baud_rate": 19200, "timeout_ms": 2300,
                    "usb_vid": 65535, "usb_pid": 0,
                }
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "config.json"
                    save_app_config(config, path)
                    saved = json.loads(path.read_text(encoding="utf-8"))
                    loaded = load_app_config(path)
                self.assertEqual(saved["led_power"], expected)
                self.assertEqual(asdict(loaded.led_power), expected)
                self.assertFalse(loaded.backend.simulation_mode)
                self.assertEqual(loaded.backend.slm_sdk_path, "slm-sdk")

    def test_invalid_sections_and_unknown_fields_fail_explicitly(self):
        for version in (18, 19):
            for value in (None, [], "COM1", False, {"output_enabled": True}, {"baudrate": 9600}):
                with self.subTest(version=version, value=value):
                    with self.assertRaisesRegex(ValueError, "led_power"):
                        app_config_from_dict({"config_version": version, "led_power": value})

    def test_invalid_values_fail_in_parser_and_connection_validator(self):
        invalid_values = {
            "port": (None, 7, False, []),
            "baud_rate": (None, True, False, 0, -1, 9600.0, "9600"),
            "timeout_ms": (None, True, 0, -1, 1000.0, "1000"),
            "usb_vid": (None, True, -1, 65536, 1046.0, "0x0416"),
            "usb_pid": (None, False, -1, 65536, 20497.0, "20497"),
        }
        for field, values in invalid_values.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    for version in (18, 19):
                        with self.assertRaisesRegex(ValueError, f"led_power\\.{field}"):
                            app_config_from_dict({"config_version": version, "led_power": {field: value}})
                    config = LedPowerConfig()
                    setattr(config, field, value)
                    with self.assertRaisesRegex(ValueError, f"led_power\\.{field}"):
                        validate_led_power_config(config)

    def test_led_configuration_does_not_gate_sim_acquisition(self):
        config = AppConfig()
        config.reconstruction.enabled = False
        config.led_power.timeout_ms = 0
        self.assertEqual(validate_app_config(config), [])
        with self.assertRaisesRegex(ValueError, "led_power.timeout_ms"):
            validate_led_power_config(config.led_power)


if __name__ == "__main__":
    unittest.main()
