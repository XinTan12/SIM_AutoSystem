"""配置顶层 ``system``（系统身份，schema v24）与进程级默认配置路径覆盖的测试。

作用：
    1. v23 → v24 迁移：没有 ``system``（或为空）时按第四路红光推断（647 → ``flm``，其余 →
       ``microfluidics``）；更老的配置走完整条迁移链（含 640 → 638 归一、按 647 证据推断红光）
       后身份正确；已有值原样保留。
    2. ``app_config_from_dict`` 显式解析 ``system``：去首尾空白，缺失或为空时按解析后的红光推断，
       格式不合法（须匹配 ``^[a-z][a-z0-9_]*$``）时报 ``ValueError``；round-trip 保留。
    3. ``set_default_config_path`` / ``default_config_path``：设了覆盖后，无参加载、
       ``config_path`` 为空的保存、``app_config_from_dict`` 的路径回落都落到覆盖路径；覆盖文件
       不存在时无参 ``load_app_config()`` 报 ``FileNotFoundError``，不新建文件、不走旧路径回落；
       没有覆盖时保持原行为。

协作关系：
    上游：``unittest``、``tempfile``、``json``。
    下游：``sim_control.config_store``、``sim_control.models``。

维护要点：
    - 用到覆盖路径的测试都在 ``addCleanup`` 里复位覆盖，避免泄漏到其它测试。
    - 本文件是共用核心测试，不 import 任何系统专用代码（``systems.*``、``control_wangbo``）。
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sim_control import config_store  # noqa: E402
from sim_control.config_store import (  # noqa: E402
    CURRENT_CONFIG_VERSION,
    DEFAULT_CONFIG_PATH,
    _migrate_v23_to_v24,
    app_config_from_dict,
    app_config_to_dict,
    default_config_path,
    infer_system_from_red_laser,
    load_app_config,
    load_app_config_strict,
    save_app_config,
    set_default_config_path,
)
from sim_control.models import DEFAULT_SYSTEM, AppConfig  # noqa: E402


class SystemIdentityTests(unittest.TestCase):
    """``system`` 字段的迁移、解析、校验与 round-trip。"""

    def test_infer_system_from_red_laser(self):
        cases = (
            (647, "flm"),
            ("647", "flm"),
            (" 647 ", "flm"),
            (638, "microfluidics"),
            ("638", "microfluidics"),
            (640, "microfluidics"),
            (None, "microfluidics"),
            ("abc", "microfluidics"),
            ("", "microfluidics"),
        )
        for value, expected in cases:
            with self.subTest(red_laser_nm=value):
                self.assertEqual(infer_system_from_red_laser(value), expected)

    def test_v23_without_system_and_red_647_becomes_flm(self):
        payload = {"config_version": 23, "red_laser_nm": 647, "selected_laser_nm": 647}
        original = copy.deepcopy(payload)

        migrated = _migrate_v23_to_v24(copy.deepcopy(payload))
        config = app_config_from_dict(payload)

        self.assertEqual(migrated["system"], "flm")
        self.assertEqual(migrated["config_version"], 24)
        self.assertEqual(config.system, "flm")
        self.assertEqual(config.red_laser_nm, 647)
        self.assertEqual(config.config_version, 25)
        self.assertEqual(app_config_to_dict(config)["system"], "flm")
        # 迁移在副本上做，调用方传入的 dict 不被改动。
        self.assertEqual(payload, original)

    def test_v23_without_system_and_red_638_becomes_microfluidics(self):
        for payload in ({"config_version": 23, "red_laser_nm": 638}, {"config_version": 23}):
            with self.subTest(payload=payload):
                self.assertEqual(_migrate_v23_to_v24(copy.deepcopy(payload))["system"], "microfluidics")
                config = app_config_from_dict(payload)
                self.assertEqual(config.system, "microfluidics")
                self.assertEqual(config.red_laser_nm, 638)

    def test_v23_red_laser_string_647_becomes_flm(self):
        config = app_config_from_dict({"config_version": 23, "red_laser_nm": "647"})

        self.assertEqual(config.system, "flm")
        self.assertEqual(config.red_laser_nm, 647)

    def test_v23_empty_system_is_inferred_from_red_laser(self):
        for value in ("", "   "):
            with self.subTest(system=value):
                payload = {"config_version": 23, "system": value, "red_laser_nm": 647}
                self.assertEqual(_migrate_v23_to_v24(copy.deepcopy(payload))["system"], "flm")
                self.assertEqual(app_config_from_dict(payload).system, "flm")

    def test_older_configs_get_identity_after_full_migration_chain(self):
        """更老的配置先经 v12→v13 的红光归一/推断，v23→v24 用的是归一后的红光。"""
        cases = (
            # 最老的错误命名 640 归一到 638 → microfluidics。
            (
                "v0 selected 640",
                {"selected_laser_nm": 640, "daq": {"laser_640_line": "Dev2/port0/line12"}},
                638,
                "microfluidics",
            ),
            # 显式写了非法红光 640、又没有 647 证据 → 默认 638 → microfluidics。
            ("v1 red 640", {"config_version": 1, "red_laser_nm": 640}, 638, "microfluidics"),
            # 647 证据（选中波长 / DAQ 线键 / 重建文件）→ v13 推断红光 647 → flm。
            ("v0 selected 647", {"selected_laser_nm": 647}, 647, "flm"),
            (
                "v11 laser_647_line",
                {"config_version": 11, "daq": {"laser_647_line": "Dev2/port0/line12"}},
                647,
                "flm",
            ),
            (
                "v12 otf_647_path",
                {"config_version": 12, "reconstruction": {"otf_647_path": "E:/calibration/647_otf.tif"}},
                647,
                "flm",
            ),
            # 原始值是非法的 640，但有 647 证据：归一后是 647，按归一后的值推断。
            (
                "v12 red 640 with selected 647",
                {"config_version": 12, "red_laser_nm": 640, "selected_laser_nm": 647},
                647,
                "flm",
            ),
            ("v15 red 647", {"config_version": 15, "red_laser_nm": 647, "selected_laser_nm": 647}, 647, "flm"),
            ("v5 without red evidence", {"config_version": 5}, 638, "microfluidics"),
        )
        for label, payload, expected_red, expected_system in cases:
            with self.subTest(label):
                config = app_config_from_dict(payload)
                self.assertEqual(config.red_laser_nm, expected_red)
                self.assertEqual(config.system, expected_system)
                self.assertEqual(config.config_version, CURRENT_CONFIG_VERSION)
                self.assertEqual(app_config_to_dict(config)["system"], expected_system)

    def test_existing_system_is_preserved(self):
        cases = (
            ({"config_version": 23, "system": "flm", "red_laser_nm": 638}, "flm"),
            (
                {"config_version": 23, "system": "microfluidics", "red_laser_nm": 647, "selected_laser_nm": 647},
                "microfluidics",
            ),
            (
                {"config_version": 24, "system": "microfluidics", "red_laser_nm": 647, "selected_laser_nm": 647},
                "microfluidics",
            ),
            # 核心只校验格式、不认识系统登记表：格式合法的其它 key 也原样保留。
            ({"config_version": 24, "system": "future_sim_2"}, "future_sim_2"),
        )
        for payload, expected in cases:
            with self.subTest(payload=payload):
                if payload["config_version"] == 23:
                    self.assertEqual(_migrate_v23_to_v24(copy.deepcopy(payload))["system"], expected)
                self.assertEqual(app_config_from_dict(payload).system, expected)

    def test_v24_missing_or_empty_system_is_inferred_from_parsed_red_laser(self):
        cases = (
            ({"config_version": 24, "red_laser_nm": 647, "selected_laser_nm": 647}, "flm"),
            ({"config_version": 24, "red_laser_nm": "647"}, "flm"),
            ({"config_version": 24, "system": "", "red_laser_nm": 647}, "flm"),
            ({"config_version": 24, "system": "   ", "red_laser_nm": 647}, "flm"),
            ({"config_version": 24, "red_laser_nm": 638}, "microfluidics"),
            ({"config_version": 24}, "microfluidics"),
        )
        for payload, expected in cases:
            with self.subTest(payload=payload):
                self.assertEqual(app_config_from_dict(payload).system, expected)

    def test_system_value_is_stripped(self):
        for version in (23, 24):
            with self.subTest(version=version):
                config = app_config_from_dict({"config_version": version, "system": " flm ", "red_laser_nm": 638})

                self.assertEqual(config.system, "flm")
                self.assertEqual(app_config_to_dict(config)["system"], "flm")

    def test_invalid_system_format_raises_value_error(self):
        invalid_values = ("FLM", "1abc", "a-b", "Microfluidics", "_flm", "fl m", "flm!", None, 647)
        for version in (23, 24):
            for value in invalid_values:
                with self.subTest(version=version, system=value):
                    with self.assertRaisesRegex(ValueError, "system"):
                        app_config_from_dict({"config_version": version, "system": value})

    def test_system_round_trips_through_dict_and_json_file(self):
        config = AppConfig(system="flm", red_laser_nm=647, selected_laser_nm=647)

        payload = app_config_to_dict(config)
        self.assertEqual(payload["system"], "flm")
        self.assertEqual(app_config_from_dict(payload).system, "flm")
        # ``system`` 与 ``red_laser_nm`` 并存：已有的 system 不会被红光推断覆盖。
        mismatched = app_config_from_dict(app_config_to_dict(AppConfig(system="flm")))
        self.assertEqual((mismatched.system, mismatched.red_laser_nm), ("flm", 638))

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sim_control_config.json"
            save_app_config(config, path)
            on_disk = json.loads(path.read_text(encoding="utf-8"))
            reloaded = load_app_config(path)

        self.assertEqual(on_disk["system"], "flm")
        self.assertEqual(on_disk["config_version"], 25)
        self.assertEqual(reloaded.system, "flm")
        self.assertEqual(reloaded.red_laser_nm, 647)

    def test_app_config_defaults_to_microfluidics_and_current_version(self):
        self.assertEqual(DEFAULT_SYSTEM, "microfluidics")
        self.assertEqual(AppConfig().system, "microfluidics")
        self.assertEqual(CURRENT_CONFIG_VERSION, 25)
        self.assertEqual(AppConfig().config_version, CURRENT_CONFIG_VERSION)
        payload = app_config_to_dict(AppConfig())
        self.assertEqual(payload["system"], "microfluidics")
        self.assertEqual(payload["config_version"], 25)

    def test_tracked_microfluidics_template_passes_strict_read_and_example_loads_as_microfluidics(self):
        """受跟踪的是 v25 模板（严格读取通过）和 v23 production 示例（只作字段参考，内存迁移后是微流控）。

        本机配置 ``sim_control_config.json`` 不入库，这里不读它。
        """
        config_dir = PROJECT_ROOT / "systems" / "microfluidics" / "config"
        template = load_app_config_strict(config_dir / "sim_control_config.default.json", system="microfluidics")
        self.assertEqual(template.system, "microfluidics")
        self.assertEqual(template.config_version, 25)

        payload = json.loads((config_dir / "sim_control_config.production.example.json").read_text(encoding="utf-8"))
        config = app_config_from_dict(payload)
        self.assertEqual(config.system, "microfluidics")
        self.assertEqual(config.config_version, 25)


class DefaultConfigPathOverrideTests(unittest.TestCase):
    """进程级默认配置路径覆盖：``set_default_config_path`` / ``default_config_path``。"""

    def setUp(self):
        # 每个测试结束都复位覆盖，避免泄漏到其它测试（主窗口相关测试依赖默认路径）。
        self.addCleanup(set_default_config_path, None)
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.temp_root = Path(temp_dir.name)

    @staticmethod
    def _write_config(path: Path, **fields) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(app_config_to_dict(AppConfig(**fields))), encoding="utf-8")

    def test_without_override_default_is_microfluidics_config(self):
        self.assertEqual(default_config_path(), DEFAULT_CONFIG_PATH)
        self.assertEqual(
            DEFAULT_CONFIG_PATH,
            PROJECT_ROOT / "systems" / "microfluidics" / "config" / "sim_control_config.json",
        )

    def test_override_is_returned_and_none_resets_it(self):
        override = self.temp_root / "flm" / "sim_control_config.json"

        set_default_config_path(override)
        self.assertEqual(default_config_path(), override)
        set_default_config_path(str(override))
        self.assertEqual(default_config_path(), override)

        set_default_config_path(None)
        self.assertEqual(default_config_path(), DEFAULT_CONFIG_PATH)

    def test_empty_override_is_rejected_without_changing_current_value(self):
        override = self.temp_root / "sim_control_config.json"
        set_default_config_path(override)

        for value in ("", "   "):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    set_default_config_path(value)
                self.assertEqual(default_config_path(), override)

    def test_load_app_config_without_path_reads_override_file(self):
        override = self.temp_root / "flm" / "sim_control_config.json"
        self._write_config(override, system="flm", red_laser_nm=647, selected_laser_nm=647)
        set_default_config_path(override)

        config = load_app_config()

        self.assertEqual(config.system, "flm")
        self.assertEqual(config.red_laser_nm, 647)
        self.assertEqual(Path(config.config_path), override)

    def test_missing_override_file_raises_without_creating_files(self):
        override = self.temp_root / "missing_dir" / "sim_control_config.json"
        legacy = self.temp_root / "legacy_sim_control_config.json"
        # 旧路径有文件也不能回落。
        self._write_config(legacy)
        set_default_config_path(override)

        with mock.patch.object(config_store, "LEGACY_CONFIG_PATH", legacy), mock.patch.object(
            config_store, "save_app_config", side_effect=AssertionError("must not write a config")
        ) as save_mock:
            with self.assertRaises(FileNotFoundError) as caught:
                load_app_config()

        self.assertIn(str(override), str(caught.exception))
        save_mock.assert_not_called()
        self.assertFalse(override.exists())
        self.assertFalse(override.parent.exists())

    def test_explicit_path_ignores_override(self):
        override = self.temp_root / "override.json"
        explicit = self.temp_root / "explicit.json"
        self._write_config(override, system="flm", red_laser_nm=647, selected_laser_nm=647)
        self._write_config(explicit)
        set_default_config_path(override)

        config = load_app_config(explicit)

        self.assertEqual(config.system, "microfluidics")
        self.assertEqual(Path(config.config_path), explicit)

    def test_without_override_missing_default_still_creates_default_config(self):
        """没有覆盖时保持原行为：默认路径和旧路径都没有文件 → 新建默认配置并写盘。"""
        default_path = self.temp_root / "default" / "sim_control_config.json"
        legacy = self.temp_root / "no_legacy.json"

        with mock.patch.object(config_store, "DEFAULT_CONFIG_PATH", default_path), mock.patch.object(
            config_store, "LEGACY_CONFIG_PATH", legacy
        ):
            config = load_app_config()

        self.assertTrue(default_path.exists())
        self.assertEqual(Path(config.config_path), default_path)
        self.assertEqual(config.system, "microfluidics")

    def test_without_override_legacy_fallback_is_unchanged(self):
        """没有覆盖时保持原行为：默认路径没有文件、旧路径有 → 读旧路径并另存到默认路径。"""
        default_path = self.temp_root / "default" / "sim_control_config.json"
        legacy = self.temp_root / "legacy.json"
        self._write_config(legacy, system="flm", red_laser_nm=647, selected_laser_nm=647)

        with mock.patch.object(config_store, "DEFAULT_CONFIG_PATH", default_path), mock.patch.object(
            config_store, "LEGACY_CONFIG_PATH", legacy
        ):
            config = load_app_config()

        self.assertEqual(config.system, "flm")
        self.assertEqual(Path(config.config_path), default_path)
        self.assertEqual(json.loads(default_path.read_text(encoding="utf-8"))["system"], "flm")

    def test_save_without_config_path_writes_to_override(self):
        override = self.temp_root / "flm" / "sim_control_config.json"
        fallback_default = self.temp_root / "default" / "sim_control_config.json"
        set_default_config_path(override)
        config = AppConfig(system="flm", red_laser_nm=647, selected_laser_nm=647)
        self.assertEqual(config.config_path, "")

        with mock.patch.object(config_store, "DEFAULT_CONFIG_PATH", fallback_default):
            saved = save_app_config(config)

        self.assertEqual(saved, override)
        self.assertEqual(Path(config.config_path), override)
        self.assertEqual(json.loads(override.read_text(encoding="utf-8"))["system"], "flm")
        self.assertFalse(fallback_default.exists())

    def test_app_config_from_dict_without_config_path_falls_back_to_override(self):
        override = self.temp_root / "flm" / "sim_control_config.json"
        set_default_config_path(override)

        config = app_config_from_dict({"config_version": 24, "system": "flm", "red_laser_nm": 647})
        self.assertEqual(Path(config.config_path), override)
        # 主界面用 to_dict → from_dict 克隆配置会丢掉 config_path；克隆也要回落到覆盖路径。
        clone = app_config_from_dict(app_config_to_dict(config))
        self.assertEqual(Path(clone.config_path), override)
        # 显式 config_path 仍优先。
        explicit = app_config_from_dict({"config_version": 24, "config_path": "E:/explicit.json"})
        self.assertEqual(explicit.config_path, "E:/explicit.json")

        set_default_config_path(None)
        self.assertEqual(Path(app_config_from_dict({"config_version": 24}).config_path), DEFAULT_CONFIG_PATH)


if __name__ == "__main__":
    unittest.main()
