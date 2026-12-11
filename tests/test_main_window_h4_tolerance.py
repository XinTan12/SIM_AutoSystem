"""主界面建窗和 Load 回填对“业务上不合法”的值容错（第二步审查后 H4）。

作用：
    严格读取只查格式、结构、类型和控件收得下的范围，不查业务范围；业务上不合法但通过了严格读取的值
    （不在预设里的 Z-Scan 曝光预设、负的 DAQ 采样率）不能让窗口起不来或让 Load 回填中途出错，
    正式采集前由 worker 照旧用 ``validate_app_config`` 拒绝。这里钉住：
        - 用这两种配置都能建 ``SimMainWindow``，设置摘要框里写着生成失败的原因；
        - Load 一份带这两个值的 v25 文件，不抛异常，照常收尾（弹“已加载”，写盘线程恢复）。

维护要点：
    - 建窗和 Load 的工具来自 ``tests/test_main_window_config_writer.py``、``tests/load_save_support.py``。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from sim_control.models import AppConfig, BackendConfig  # noqa: E402
from tests.load_save_support import (  # noqa: E402
    candidate_config,
    load_world,
    qt_app,
    write_config_file,
)
from tests.test_main_window_config_writer import built_window  # noqa: E402

SUMMARY_FAILED_PREFIX = "SIM 设置摘要生成失败"


def _bad_preset_config() -> AppConfig:
    config = AppConfig(backend=BackendConfig(simulation_mode=True))
    config.z_scan.enabled = True
    config.z_scan.exposure_preset_ms = 2_147_483_647
    return config


def _bad_rate_config() -> AppConfig:
    config = AppConfig(backend=BackendConfig(simulation_mode=True))
    config.timing.sample_rate_hz = -2_147_483_648
    return config


# 名字 -> (造整份配置的函数, 带坏值的段名)
BAD_CONFIGS = {
    "Z-Scan 曝光预设不在预设表里": (_bad_preset_config, "z_scan"),
    "DAQ 采样率为负": (_bad_rate_config, "timing"),
}


class BusinessInvalidValueWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def test_window_builds_and_summary_box_shows_the_reason(self):
        for name, (make, _section) in BAD_CONFIGS.items():
            with self.subTest(name):
                with TemporaryDirectory() as directory:
                    path = str(Path(directory) / "sim_control_config.json")
                    with built_window(make(), config_path=path) as (window, _save, _dialogs):
                        text = window.ui.pte_simSummary.toPlainText()
                        self.assertIn(SUMMARY_FAILED_PREFIX, text)
                        self.assertIn("正式采集前会再检查这些设置", text)

    def test_load_of_a_v25_file_with_such_values_finishes_normally(self):
        for name, (make, section) in BAD_CONFIGS.items():
            with self.subTest(name):
                with TemporaryDirectory() as directory:
                    root = Path(directory)
                    candidate = candidate_config()
                    setattr(candidate, section, getattr(make(), section))
                    path = write_config_file(root / "candidate.json", candidate)
                    with load_world(root) as world:
                        world.load(path)
                        world.wait_idle()
                        self.assertEqual(world.levels(), ["information"], world.messages)
                        self.assertIn("已加载", world.texts()[0])
                        self.assertFalse(world.window._config_writer.paused)
                        self.assertIn(SUMMARY_FAILED_PREFIX, world.window.ui.pte_simSummary.toPlainText())


if __name__ == "__main__":
    unittest.main()
