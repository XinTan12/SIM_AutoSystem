import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class ZScanConfigMigrationTests(unittest.TestCase):
    def test_v17_migration_adds_independent_acquisition_gate_and_preserves_payload(self):
        from copy import deepcopy
        from dataclasses import asdict
        from sim_control.config_store import _migrate_v17_to_v18, app_config_from_dict, app_config_to_dict
        from sim_control.z_stability import ZAcquisitionPositionSettings

        payload = {
            "config_version": 17, "custom_top": {"mode": "retain"},
            "z_scan": {"direction": "center_down", "num_steps": 60,
                       "test_observation_ms": 4321, "custom_z": [1, 2],
                       "stability": {"position_tolerance_um": .05, "stable_duration_ms": 100,
                                     "poll_interval_ms": 10}},
        }
        expected = deepcopy(payload)
        expected["config_version"] = 18
        expected["z_scan"]["acquisition_position_check"] = asdict(ZAcquisitionPositionSettings())
        self.assertEqual(_migrate_v17_to_v18(deepcopy(payload)), expected)
        config = app_config_from_dict(payload)
        self.assertEqual(config.z_scan.acquisition_position_check, ZAcquisitionPositionSettings())
        self.assertEqual(config.z_scan.stability.position_tolerance_um, .05)
        self.assertEqual(config.z_scan.stability.stable_duration_ms, 100)
        self.assertEqual(config.z_scan.test_observation_ms, 4321)
        self.assertEqual(app_config_to_dict(config)["z_scan"]["acquisition_position_check"], expected["z_scan"]["acquisition_position_check"])

    def test_acquisition_gate_partial_custom_values_round_trip_and_invalid_values_fail(self):
        from sim_control.config_store import app_config_from_dict, app_config_to_dict
        for version in (17, 18):
            config = app_config_from_dict({"config_version": version, "z_scan": {
                "acquisition_position_check": {"timeout_ms": 1500.0}}})
            self.assertEqual(app_config_to_dict(config)["z_scan"]["acquisition_position_check"], {
                "position_tolerance_um": .01, "poll_interval_ms": 1.0, "timeout_ms": 1500.0})
            for bad in (None, [], {"stable_duration_ms": 10}, {"poll_interval_ms": 0},
                        {"timeout_ms": float("inf")}, {"position_tolerance_um": True}):
                with self.subTest(version=version, value=bad):
                    with self.assertRaises(ValueError):
                        app_config_from_dict({"config_version": version, "z_scan": {"acquisition_position_check": bad}})

    def test_v16_migration_only_adds_missing_test_observation_time(self):
        from copy import deepcopy

        from sim_control.config_store import _migrate_v16_to_v17, app_config_from_dict, app_config_to_dict

        payload = {
            "config_version": 16,
            "camera": {"roi_width": 2048, "roi_height": 2048, "exposure_us": 50000},
            "selected_running_order": "561_1.75_2d_50ms",
            "z_scan": {
                "enabled": False,
                "select_focus_plane": False,
                "return_to_initial_z": False,
                "direction": "center_down",
                "step_um": 0.1,
                "num_steps": 60,
                "stability": {
                    "position_tolerance_um": 0.05,
                    "stability_band_um": 0.02,
                    "stable_duration_ms": 100.0,
                    "poll_interval_ms": 10.0,
                    "timeout_ms": 2000.0,
                },
            },
        }
        original = deepcopy(payload)
        expected = deepcopy(payload)
        expected["config_version"] = 17
        expected["z_scan"]["test_observation_ms"] = 1000.0

        self.assertEqual(_migrate_v16_to_v17(deepcopy(payload)), expected)
        config = app_config_from_dict(payload)
        saved = app_config_to_dict(config)
        self.assertEqual(saved["z_scan"], {
            **expected["z_scan"], "start_um": None, "exposure_preset_ms": 8, "focus_metric": "sml",
            "acquisition_position_check": {"position_tolerance_um": 0.01, "poll_interval_ms": 1.0, "timeout_ms": 2000.0},
        })
        self.assertEqual(config.camera.roi_width, 2048)
        self.assertEqual(config.camera.exposure_us, 50000)
        self.assertEqual(config.selected_running_order, "561_1.75_2d_50ms")
        self.assertEqual(payload, original)

    def test_new_config_uses_ten_nanometre_gate_and_one_second_test_observation(self):
        from sim_control.config_store import CURRENT_CONFIG_VERSION, app_config_from_dict
        from sim_control.models import AppConfig

        self.assertEqual(CURRENT_CONFIG_VERSION, 24)
        for config in (AppConfig(), app_config_from_dict({"config_version": 17})):
            with self.subTest(source=type(config).__name__):
                self.assertEqual(config.config_version, 24)
                self.assertEqual(config.z_scan.test_observation_ms, 1000.0)
                self.assertEqual(config.z_scan.stability.position_tolerance_um, 0.01)
                self.assertEqual(config.z_scan.stability.stable_duration_ms, 10.0)
                self.assertEqual(config.z_scan.stability.poll_interval_ms, 1.0)
                self.assertEqual(config.z_scan.stability.stability_band_um, 0.02)
                self.assertEqual(config.z_scan.stability.timeout_ms, 2000.0)

    def test_test_observation_parser_rejects_non_positive_or_non_finite_numbers(self):
        from sim_control.config_store import app_config_from_dict

        invalid_values = (
            None, True, False, "1000", "", [], {}, 0, -1.0,
            float("nan"), float("inf"), -float("inf"), 10 ** 1000,
        )
        for version in (16, 17):
            for value in invalid_values:
                with self.subTest(version=version, value=value):
                    with self.assertRaisesRegex(ValueError, r"z_scan\.test_observation_ms"):
                        app_config_from_dict({
                            "config_version": version,
                            "z_scan": {"test_observation_ms": value},
                        })

    def test_runtime_observation_validation_rejects_invalid_values(self):
        from sim_control.config_store import validate_app_config, validate_z_scan_test_observation_ms
        from sim_control.models import AppConfig

        config = AppConfig()
        config.reconstruction.enabled = False
        for value in (False, None, "1000", 0, -1, float("nan"), float("inf")):
            with self.subTest(value=value):
                config.z_scan.test_observation_ms = value
                self.assertTrue(any(
                    "z_scan.test_observation_ms" in error for error in validate_app_config(config)
                ))
                with self.assertRaisesRegex(ValueError, r"z_scan\.test_observation_ms"):
                    validate_z_scan_test_observation_ms(value)
        for value in (1, 0.5, 1000.0, 2500):
            with self.subTest(valid_value=value):
                config.z_scan.test_observation_ms = value
                self.assertEqual(validate_z_scan_test_observation_ms(value), float(value))
                self.assertEqual(validate_app_config(config), [])

    def test_v15_stability_migration_adds_defaults_without_rewriting_scan_settings(self):
        from dataclasses import asdict

        from sim_control.config_store import app_config_from_dict, app_config_to_dict
        from sim_control.z_stability import ZStabilitySettings

        legacy_scan = {
            "enabled": True,
            "select_focus_plane": False,
            "return_to_initial_z": False,
            "direction": "center_down",
            "step_um": 0.1,
            "num_steps": 60,
        }
        payload = {"config_version": 15, "z_scan": dict(legacy_scan)}

        config = app_config_from_dict(payload)
        migrated = app_config_to_dict(config)

        self.assertEqual(migrated["config_version"], 24)
        self.assertEqual(migrated["z_scan"]["stability"], asdict(ZStabilitySettings()))
        for name, value in legacy_scan.items():
            self.assertEqual(migrated["z_scan"][name], value)
        self.assertEqual(payload, {"config_version": 15, "z_scan": legacy_scan})

    def test_partial_stability_settings_fill_only_missing_fields(self):
        from dataclasses import asdict

        from sim_control.config_store import app_config_from_dict, app_config_to_dict
        from sim_control.z_stability import ZStabilitySettings

        for version in (15, 16, 17):
            with self.subTest(version=version):
                payload = {
                    "config_version": version,
                    "z_scan": {"stability": {"stable_duration_ms": 250.0}},
                }
                config = app_config_from_dict(payload)
                self.assertEqual(
                    app_config_to_dict(config)["z_scan"]["stability"],
                    asdict(ZStabilitySettings(stable_duration_ms=250.0)),
                )
                self.assertEqual(payload["z_scan"]["stability"], {"stable_duration_ms": 250.0})

    def test_custom_stability_settings_survive_json_save_and_reload(self):
        from tempfile import TemporaryDirectory

        from sim_control.config_store import load_app_config, save_app_config, validate_app_config
        from sim_control.models import AppConfig, ZScanConfig
        from sim_control.z_stability import ZStabilitySettings

        settings = ZStabilitySettings(
            position_tolerance_um=0.03,
            stability_band_um=0.01,
            stable_duration_ms=250.0,
            poll_interval_ms=5.0,
            timeout_ms=3500.0,
        )
        config = AppConfig(z_scan=ZScanConfig(
            direction="center_down", num_steps=60, stability=settings, test_observation_ms=1234.5,
        ))
        config.reconstruction.enabled = False
        with TemporaryDirectory() as directory:
            path = Path(directory) / "sim.json"
            save_app_config(config, path)
            reloaded = load_app_config(path)

        self.assertEqual(reloaded.z_scan.stability, settings)
        self.assertEqual(reloaded.z_scan.direction, "center_down")
        self.assertEqual(reloaded.z_scan.num_steps, 60)
        self.assertEqual(reloaded.z_scan.test_observation_ms, 1234.5)
        self.assertEqual(reloaded.config_version, 24)
        self.assertEqual(validate_app_config(reloaded), [])

    def test_stability_parser_rejects_null_non_objects_and_unknown_keys(self):
        from sim_control.config_store import app_config_from_dict

        for version in (15, 16, 17):
            for value in (None, False, 0, "", [], [["stable_duration_ms", 100.0]], {"settle_ms": 100.0}):
                with self.subTest(version=version, value=value):
                    with self.assertRaisesRegex(ValueError, r"z_scan\.stability"):
                        app_config_from_dict({"config_version": version, "z_scan": {"stability": value}})

    def test_invalid_stability_values_are_reported_by_app_config_validation(self):
        from dataclasses import asdict

        from sim_control.config_store import app_config_from_dict, validate_app_config
        from sim_control.z_stability import ZStabilitySettings

        invalid_values = (None, True, "0.1", -1.0, float("nan"), float("inf"))
        for name in asdict(ZStabilitySettings()):
            for value in invalid_values:
                with self.subTest(name=name, value=value):
                    config = app_config_from_dict({
                        "config_version": 16,
                        "z_scan": {"stability": {name: value}},
                    })
                    errors = validate_app_config(config)
                    self.assertTrue(
                        any("z_scan.stability" in error and name in error for error in errors),
                        errors,
                    )

    def test_stability_timing_relations_are_validated_before_acquisition(self):
        from sim_control.config_store import app_config_from_dict, validate_app_config

        for invalid in (
            {"poll_interval_ms": 0.0},
            {"timeout_ms": 0.0},
            {"stable_duration_ms": 2001.0, "timeout_ms": 2000.0},
            {"poll_interval_ms": 2001.0, "timeout_ms": 2000.0},
        ):
            with self.subTest(invalid=invalid):
                config = app_config_from_dict({"config_version": 16, "z_scan": {"stability": invalid}})
                errors = validate_app_config(config)
                self.assertTrue(any("z_scan.stability" in error for error in errors), errors)

    def test_wrong_runtime_stability_type_is_a_validation_error(self):
        from sim_control.config_store import validate_app_config
        from sim_control.models import AppConfig

        for invalid in (None, {}):
            with self.subTest(invalid=invalid):
                config = AppConfig()
                config.z_scan.stability = invalid
                errors = validate_app_config(config)
                self.assertTrue(any("z_scan.stability" in error for error in errors), errors)

    def test_summary_exposes_stability_settings_and_marks_eta_as_an_estimate(self):
        from dataclasses import asdict

        from sim_control.models import AppConfig
        from sim_control.summary import build_sim_settings_summary

        config = AppConfig()
        summary = build_sim_settings_summary(config, z_scan_timing_records=[])

        for name, value in asdict(config.z_scan.acquisition_position_check).items():
            self.assertIn(f"acquisition_position_check.{name}: {value}", summary)
        for line in summary.splitlines():
            if "estimated_move_" in line:
                self.assertIn("历史估算", line)
        self.assertIn("ETA 不作为层停留时间", summary)
        self.assertIn("实际 Z 到位检查", summary)

    def test_v3_config_migrates_to_current_schema_with_z_scan_defaults(self):
        from sim_control.config_store import app_config_from_dict, app_config_to_dict

        config = app_config_from_dict({"config_version": 3})
        payload = app_config_to_dict(config)

        self.assertEqual(config.config_version, 24)
        self.assertTrue(config.z_scan.enabled)
        self.assertIsNone(config.z_scan.start_um)
        self.assertTrue(hasattr(config.z_scan, "select_focus_plane"))
        self.assertTrue(config.z_scan.select_focus_plane)
        self.assertEqual(config.z_scan.direction, "positive_z")
        self.assertEqual(config.z_scan.step_um, 0.3)
        self.assertEqual(config.z_scan.num_steps, 10)
        self.assertEqual(config.z_scan.exposure_preset_ms, 8)
        self.assertEqual(config.z_scan.focus_metric, "sml")
        self.assertTrue(config.z_scan.return_to_initial_z)
        self.assertFalse(hasattr(config.z_scan, "return_to_start_on_cancel"))
        self.assertEqual(payload["config_version"], 24)
        self.assertIn("z_scan", payload)
        self.assertTrue(payload["z_scan"]["return_to_initial_z"])
        self.assertNotIn("return_to_start_on_cancel", payload["z_scan"])
        self.assertIn("reconstruction", payload)
        self.assertIn("output_path", payload["reconstruction"])
        self.assertEqual(payload["reconstruction"]["output_path"], "data/reconstruction")

    def test_v7_return_to_start_on_cancel_is_dropped_in_v8(self):
        from sim_control.config_store import app_config_from_dict, app_config_to_dict

        config = app_config_from_dict(
            {
                "config_version": 7,
                "z_scan": {
                    "enabled": True,
                    "start_um": None,
                    "direction": "positive_z",
                    "step_um": 0.5,
                    "num_steps": 3,
                    "exposure_preset_ms": 8,
                    "focus_metric": "sml",
                    "return_to_start_on_cancel": True,
                },
            }
        )
        payload = app_config_to_dict(config)

        self.assertEqual(config.config_version, 24)
        self.assertTrue(config.z_scan.return_to_initial_z)
        self.assertFalse(hasattr(config.z_scan, "return_to_start_on_cancel"))
        self.assertNotIn("return_to_start_on_cancel", payload["z_scan"])

    def test_v14_config_defaults_return_on_without_reviving_legacy_cancel_flag(self):
        from sim_control.config_store import app_config_from_dict, app_config_to_dict

        config = app_config_from_dict(
            {
                "config_version": 14,
                "z_scan": {
                    "return_to_start_on_cancel": False,
                },
            }
        )
        payload = app_config_to_dict(config)

        self.assertEqual(config.config_version, 24)
        self.assertTrue(config.z_scan.return_to_initial_z)
        self.assertFalse(hasattr(config.z_scan, "return_to_start_on_cancel"))
        self.assertTrue(payload["z_scan"]["return_to_initial_z"])
        self.assertNotIn("return_to_start_on_cancel", payload["z_scan"])

    def test_v13_z_scan_migration_defaults_focus_selection_and_drops_stale_start(self):
        from sim_control.config_store import app_config_from_dict, app_config_to_dict

        config = app_config_from_dict(
            {
                "config_version": 13,
                "z_scan": {
                    "enabled": False,
                    "start_um": 2674.74,
                    "direction": "negative_z",
                    "step_um": 0.5,
                    "num_steps": 4,
                    "exposure_preset_ms": 14,
                    "focus_metric": "sml",
                },
            }
        )
        payload = app_config_to_dict(config)

        self.assertEqual(config.config_version, 24)
        self.assertIsNone(config.z_scan.start_um)
        self.assertTrue(hasattr(config.z_scan, "select_focus_plane"))
        self.assertTrue(config.z_scan.select_focus_plane)
        self.assertFalse(config.z_scan.enabled)
        self.assertEqual(config.z_scan.direction, "negative_z")
        self.assertEqual(config.z_scan.num_steps, 4)
        self.assertTrue(config.z_scan.return_to_initial_z)
        self.assertEqual(payload["config_version"], 24)
        self.assertIsNone(payload["z_scan"]["start_um"])
        self.assertTrue(payload["z_scan"]["select_focus_plane"])
        self.assertTrue(payload["z_scan"]["return_to_initial_z"])

    def test_select_focus_plane_false_round_trips(self):
        from sim_control.config_store import app_config_from_dict, app_config_to_dict
        from sim_control.models import AppConfig, ZScanConfig

        z_scan = ZScanConfig()
        z_scan.select_focus_plane = False
        payload = app_config_to_dict(AppConfig(z_scan=z_scan))
        reloaded = app_config_from_dict(payload)

        self.assertIn("select_focus_plane", payload["z_scan"])
        self.assertFalse(payload["z_scan"]["select_focus_plane"])
        self.assertFalse(reloaded.z_scan.select_focus_plane)

    def test_return_to_initial_z_false_round_trips(self):
        from sim_control.config_store import app_config_from_dict, app_config_to_dict
        from sim_control.models import AppConfig, ZScanConfig

        z_scan = ZScanConfig(return_to_initial_z=False)
        payload = app_config_to_dict(AppConfig(z_scan=z_scan))
        reloaded = app_config_from_dict(payload)

        self.assertIn("return_to_initial_z", payload["z_scan"])
        self.assertFalse(payload["z_scan"]["return_to_initial_z"])
        self.assertFalse(reloaded.z_scan.return_to_initial_z)

    def test_z_scan_boolean_fields_accept_only_supported_legacy_encodings(self):
        from sim_control.config_store import app_config_from_dict

        for raw_value, expected in (
            (False, False),
            (0, False),
            ("false", False),
            ("FALSE", False),
            ("0", False),
            (True, True),
            (1, True),
            ("true", True),
            ("TrUe", True),
            ("1", True),
        ):
            with self.subTest(raw_value=raw_value):
                config = app_config_from_dict(
                    {
                        "config_version": 14,
                        "z_scan": {
                            "enabled": raw_value,
                            "select_focus_plane": raw_value,
                            "return_to_initial_z": raw_value,
                        },
                    }
                )
                self.assertIs(config.z_scan.enabled, expected)
                self.assertIs(config.z_scan.select_focus_plane, expected)
                self.assertIs(config.z_scan.return_to_initial_z, expected)

    def test_z_scan_boolean_fields_reject_invalid_values_with_field_name(self):
        from sim_control.config_store import app_config_from_dict

        for field_name, raw_value in (
            ("enabled", "yes"),
            ("select_focus_plane", 2),
            ("return_to_initial_z", "on"),
        ):
            with self.subTest(field_name=field_name, raw_value=raw_value):
                with self.assertRaisesRegex(ValueError, rf"z_scan\.{field_name}"):
                    app_config_from_dict(
                        {
                            "config_version": 14,
                            "z_scan": {field_name: raw_value},
                        }
                    )

    def test_workspace_v17_preserves_formal_stability_and_return_choices(self):
        from dataclasses import asdict
        import json

        from sim_control.config_store import CURRENT_CONFIG_VERSION, app_config_from_dict
        from sim_control.z_stability import validate_z_stability_settings

        payload = json.loads(
            (PROJECT_ROOT / "systems" / "microfluidics" / "config" / "sim_control_config.json").read_text(encoding="utf-8")
        )

        # 仓库里跟踪的是 v23；在工作区运行过主界面后，配置会按当前 schema 写回（v24 起），两种都正常。
        self.assertGreaterEqual(payload["config_version"], 23)
        self.assertLessEqual(payload["config_version"], CURRENT_CONFIG_VERSION)
        self.assertIsNone(payload["z_scan"]["start_um"])
        self.assertIsInstance(payload["z_scan"]["return_to_initial_z"], bool)
        self.assertEqual(
            app_config_from_dict(payload).z_scan.return_to_initial_z,
            payload["z_scan"]["return_to_initial_z"],
        )
        loaded = app_config_from_dict(payload).z_scan
        validate_z_stability_settings(loaded.stability)
        self.assertEqual(asdict(loaded.stability), payload["z_scan"]["stability"])
        self.assertEqual(loaded.test_observation_ms, payload["z_scan"]["test_observation_ms"])
        self.assertGreater(loaded.test_observation_ms, 0.0)

    def test_production_example_uses_v17_z_scan_stability_defaults(self):
        from dataclasses import asdict
        import json

        from sim_control.z_stability import ZStabilitySettings

        payload = json.loads(
            (PROJECT_ROOT / "systems" / "microfluidics" / "config" / "sim_control_config.production.example.json").read_text(
                encoding="utf-8"
            )
        )

        self.assertEqual(payload["config_version"], 23)
        self.assertIsNone(payload["z_scan"]["start_um"])
        self.assertTrue(payload["z_scan"]["select_focus_plane"])
        self.assertTrue(payload["z_scan"]["return_to_initial_z"])
        self.assertEqual(payload["z_scan"]["stability"], asdict(ZStabilitySettings()))
        self.assertEqual(payload["z_scan"]["test_observation_ms"], 1000.0)

    def test_center_directions_are_supported_and_require_an_even_inter_layer_move_count(self):
        from sim_control.config_store import validate_app_config
        from sim_control.models import AppConfig, ZScanConfig, Z_SCAN_DIRECTIONS

        self.assertEqual(Z_SCAN_DIRECTIONS, ("positive_z", "negative_z", "center", "center_down"))

        for direction in ("center", "center_down"):
            for num_steps in (2, 1000):
                with self.subTest(direction=direction, num_steps=num_steps, validity="valid"):
                    errors = validate_app_config(
                        AppConfig(z_scan=ZScanConfig(direction=direction, num_steps=num_steps))
                    )
                    self.assertFalse(any("z_scan.direction" in error for error in errors))
                    self.assertFalse(any("z_scan.num_steps" in error for error in errors))

            for num_steps in (1, 999):
                with self.subTest(direction=direction, num_steps=num_steps, validity="odd"):
                    errors = validate_app_config(
                        AppConfig(z_scan=ZScanConfig(direction=direction, num_steps=num_steps))
                    )
                    self.assertTrue(
                        any("z_scan.num_steps" in error and "even" in error for error in errors),
                        errors,
                    )

    def test_center_direction_group_is_shared_without_changing_legacy_center_value(self):
        from sim_control import models

        self.assertEqual(
            getattr(models, "Z_SCAN_CENTER_DIRECTIONS", ()),
            ("center", "center_down"),
        )

    def test_both_center_directions_round_trip_with_return_in_current_schema(self):
        from sim_control.config_store import app_config_from_dict, app_config_to_dict

        for direction in ("center", "center_down"):
            for return_enabled in (False, True):
                with self.subTest(direction=direction, return_enabled=return_enabled):
                    config = app_config_from_dict(
                        {
                            "config_version": 16,
                            "z_scan": {
                                "direction": direction,
                                "num_steps": 4,
                                "return_to_initial_z": return_enabled,
                            },
                        }
                    )
                    payload = app_config_to_dict(config)
                    reloaded = app_config_from_dict(payload)

                    self.assertEqual(payload["config_version"], 24)
                    self.assertEqual(reloaded.z_scan.direction, direction)
                    self.assertEqual(reloaded.z_scan.num_steps, 4)
                    self.assertIs(reloaded.z_scan.return_to_initial_z, return_enabled)

    def test_z_scan_move_count_is_bounded_to_at_most_1000_for_every_direction(self):
        from sim_control.config_store import validate_app_config
        from sim_control.models import AppConfig, ZScanConfig

        for direction in ("positive_z", "negative_z", "center", "center_down"):
            with self.subTest(direction=direction):
                valid_errors = validate_app_config(
                    AppConfig(z_scan=ZScanConfig(direction=direction, num_steps=1000))
                )
                invalid_errors = validate_app_config(
                    AppConfig(z_scan=ZScanConfig(direction=direction, num_steps=1001))
                )

                self.assertFalse(any("z_scan.num_steps" in error for error in valid_errors))
                self.assertTrue(
                    any("z_scan.num_steps" in error and "1000" in error for error in invalid_errors),
                    invalid_errors,
                )

    def test_z_scan_validation_reports_invalid_fields(self):
        from sim_control.config_store import validate_app_config
        from sim_control.models import AppConfig, ZScanConfig

        config = AppConfig(
            z_scan=ZScanConfig(
                direction="toward_sample",
                step_um=0,
                num_steps=0,
                exposure_preset_ms=10,
                focus_metric="variance",
            )
        )

        errors = validate_app_config(config)

        self.assertTrue(any("z_scan.direction" in error for error in errors))
        self.assertTrue(any("z_scan.step_um" in error for error in errors))
        self.assertTrue(any("z_scan.num_steps" in error for error in errors))
        self.assertTrue(any("z_scan.exposure_preset_ms" in error for error in errors))
        self.assertTrue(any("z_scan.focus_metric" in error for error in errors))


if __name__ == "__main__":
    unittest.main()
