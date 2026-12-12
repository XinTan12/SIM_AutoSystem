"""主界面（``SimMainWindow``，仿真）对 32 位整数范围的两条回归（codex 第 5 条）。

作用：
    1. ``z_scan.num_steps = 2147483647`` 的配置能建窗：回填 Z-Scan 层数时 ``num_steps + 1`` 先夹到控件范围，
       不再让 ``QSpinBox.setValue`` 抛 ``OverflowError``，``spb_main_zscan_num_steps`` 是 1001；
    2. Load 一份整数超出 32 位范围的 v25 文件：整份拒绝，界面、配置、写盘线程都不动，提示里写明字段和原因。

维护要点：
    - 本文件在 tests 根目录，只用共用核心；窗口和对话框的工具来自 ``tests/load_save_support.py``。
    - 严格读取、旧参数文件、独立 GUI 的同类检查分别在 ``test_config_v25.py``、``test_legacy_settings_v25.py``、
      ``test_sim_control_window_strict_config.py``。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from sim_control.config_store import load_app_config_strict, parse_v25_payload  # noqa: E402
from sim_control.main_window import SimMainWindow  # noqa: E402
from sim_control.models import AppConfig, BackendConfig, SaveSettings, ZScanConfig  # noqa: E402
from tests.load_save_support import (  # noqa: E402
    candidate_config,
    load_world,
    qt_app,
    v25_payload,
    write_payload,
)
from tests.sim_main_window_support import wait_for_qt_condition  # noqa: E402
from tests.test_main_window_config_writer import built_window  # noqa: E402


class WindowBuildWithExtremeIntegersTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def test_window_builds_with_num_steps_at_the_32_bit_maximum(self):
        for direction, expected in (("positive_z", 1001), ("center", 500)):
            with self.subTest(direction=direction), TemporaryDirectory() as directory:
                config = AppConfig(
                    backend=BackendConfig(simulation_mode=True),
                    z_scan=ZScanConfig(direction=direction, num_steps=2_147_483_647),
                )
                config_path = str(Path(directory) / "sim_control_config.json")
                with built_window(config, config_path=config_path) as (window, _save, _dialogs):
                    self.assertEqual(window.ui.spb_main_zscan_num_steps.value(), expected)


class LoadRejectsIntegersBeyond32BitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def test_load_rejects_the_whole_file_and_changes_nothing(self):
        cases = {
            "z_scan.num_steps": lambda payload: payload["z_scan"].__setitem__("num_steps", 2**40),
            "camera.roi_width": lambda payload: payload["camera"].__setitem__("roi_width", 2**31),
            "save.start_number": lambda payload: payload["save"].__setitem__("start_number", 2**40),
        }
        for field_path, mutate in cases.items():
            with self.subTest(field_path), TemporaryDirectory() as directory:
                root = Path(directory)
                payload = v25_payload(candidate_config())
                mutate(payload)
                path = write_payload(root / "too_big.json", payload)
                with load_world(root) as world:
                    window = world.window
                    before = (world.config_dump(), world.ui_snapshot(), window._config_writer.latest_version)
                    world.load(path)
                    world.wait_idle()
                    self.assertEqual(world.config_dump(), before[0], "配置变了")
                    self.assertEqual(world.ui_snapshot(), before[1], "界面变了")
                    self.assertEqual(window._config_writer.latest_version, before[2], "提交过快照")
                    self.assertFalse(window._config_writer.paused)
                    self.assertEqual(world.writes, [])
                    self.assertEqual(len(world.messages), 1, world.messages)
                    text = world.texts()[0]
                    self.assertNotIn("已加载", text)
                    self.assertIn(field_path, text)
                    self.assertIn("32 位", text)

    def test_load_accepts_num_steps_at_the_32_bit_maximum_and_fills_1001_layers(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            payload = v25_payload(candidate_config())
            payload["z_scan"]["direction"] = "positive_z"
            payload["z_scan"]["num_steps"] = 2**31 - 1
            path = write_payload(root / "max.json", payload)
            with load_world(root) as world:
                world.load(path)
                world.wait_idle()
                self.assertIn("已加载", world.texts()[-1])
                self.assertEqual(world.window.ui.spb_main_zscan_num_steps.value(), 1001)

    def test_load_accepts_save_next_number_beyond_32_bit(self):
        # “下一个号”不套 32 位范围（它不交给控件，只进文件名和预览标签）。
        with TemporaryDirectory() as directory:
            root = Path(directory)
            payload = v25_payload(candidate_config())
            payload["save"]["next_number"] = 20261211143001
            path = write_payload(root / "timestamp_number.json", payload)
            with load_world(root) as world:
                world.load(path)
                world.wait_idle()
                self.assertIn("已加载", world.texts()[-1])
                self.assertEqual(world.window.sim_save_next_number, 20261211143001)

    def test_the_same_file_within_the_32_bit_range_is_accepted_by_the_parser(self):
        # 对照：同一份文件把值放回 32 位范围内就能解析，说明上面的拒绝确实来自范围检查。
        payload = v25_payload(candidate_config())
        payload["z_scan"]["num_steps"] = 2**31 - 1
        self.assertEqual(parse_v25_payload(payload, system="microfluidics").z_scan.num_steps, 2**31 - 1)


class TimestampNamedFileTests(unittest.TestCase):
    """保存文件夹里有别的软件存的、14 位时间戳开头的 TIFF：下一个号超过 32 位，写出的配置仍能严格读取。"""

    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def test_scan_result_beyond_32_bit_is_written_and_read_back_strictly(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            folder = root / "data"
            folder.mkdir()
            (folder / "20261211143000_x.tif").write_bytes(b"")
            with load_world(root) as world:
                window = world.window
                state = window._sim_save_state
                SimMainWindow._apply_sim_save_settings(
                    window,
                    SaveSettings(folder=str(folder), suffix="", start_number=1, next_number=1),
                    reason="test",
                )
                self.assertTrue(
                    wait_for_qt_condition(lambda: state.check == "ok"), "扫描没有在超时前返回"
                )
                self.assertEqual(window.sim_save_next_number, 20261211143001)
                writer = window._config_writer
                self.assertTrue(
                    wait_for_qt_condition(lambda: writer.written_version == writer.latest_version > 0),
                    "配置没有写成",
                )
                self.assertEqual(world.disk()["save"]["next_number"], 20261211143001)
                reloaded = load_app_config_strict(world.config_path)
                self.assertEqual(reloaded.save.next_number, 20261211143001)


if __name__ == "__main__":
    unittest.main()
