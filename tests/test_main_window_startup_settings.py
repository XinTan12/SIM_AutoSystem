"""共用 SIM 主界面启动时用本系统配置里的设置（第二步 C3，方案第 6 项“启动”）。

作用：
    钉住 ``SimMainWindow`` 的构造参数和基类 ``_load_startup_settings``：
        - 给了 ``config`` 就直接用、不再 ``load_app_config()``；不给才读；``config_lock`` 原样保存；
        - 配置里的 ``save`` 段填进保存路径控件和保存位置状态，并发起一次编号扫描；
        - ``system_settings`` 先经 ``_validate_system_settings`` 检查再交给 ``_apply_system_settings``；
          基类（FLM 没有系统专用参数）原样经配置快照带回；
        - 检查报错时构造失败并列出原因，不悄悄用默认值覆盖用户的设置。

维护要点：
    - 只测 ``SimMainWindow``；微流控窗口读 ``lastConfiguration.json`` 的旧覆盖由 C2 删除。
    - 窗口构造和关窗的工具在 ``tests/test_main_window_config_writer.py``。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from sim_control.main_window import SimMainWindow  # noqa: E402
from sim_control.models import AppConfig, BackendConfig, SaveSettings  # noqa: E402
from tests.sim_main_window_support import patch_window_global, wait_for_qt_condition  # noqa: E402
from tests.test_main_window_config_writer import built_window, qt_app  # noqa: E402


class StartupSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config_path = str(self.root / "sim_control_config.json")

    def test_save_section_fills_the_save_path_controls_and_starts_a_scan(self):
        folder = self.root / "saved-images"
        folder.mkdir()
        (folder / "30_old.tif").write_bytes(b"")
        config = AppConfig(
            backend=BackendConfig(simulation_mode=True),
            save=SaveSettings(folder=str(folder), suffix="cos7", start_number=5, next_number=12),
        )
        with built_window(config, config_path=self.config_path) as (window, _save, _dialogs):
            ui = window.ui
            self.assertEqual(Path(ui.edit_main_savePath_folder.text()), folder)
            self.assertEqual(ui.edit_main_savePath_prefix.text(), "cos7")
            self.assertEqual(ui.spb_main_savePath_startNumber.value(), 5)
            state = window._sim_save_state
            self.assertEqual(Path(state.folder), folder)
            self.assertEqual(state.generation, 1)
            # 启动时发起了一次扫描：文件夹里最大号 30，下一个号往后调到 31。
            self.assertTrue(wait_for_qt_condition(lambda: state.check == "ok"))
            self.assertEqual(window.sim_save_next_number, 31)
            self.assertEqual(window._sim_save_state.request_counter, 1)

    def test_next_number_from_config_is_kept_when_folder_has_no_higher_number(self):
        config = AppConfig(
            backend=BackendConfig(simulation_mode=True),
            save=SaveSettings(folder=str(self.root / "new-folder"), suffix="", start_number=1, next_number=12),
        )
        with built_window(config, config_path=self.config_path) as (window, _save, _dialogs):
            self.assertTrue(wait_for_qt_condition(lambda: window._sim_save_state.check == "ok"))
            self.assertEqual(window.sim_save_next_number, 12)

    def test_given_config_is_used_without_loading_from_disk(self):
        config = AppConfig(backend=BackendConfig(simulation_mode=True))
        with patch_window_global("load_app_config") as load:
            with built_window(config, config_path=self.config_path) as (window, _save, _dialogs):
                # 启动后设备刷新会把配置换成副本，所以只核对写盘线程用的是传进来的配置的路径。
                self.assertEqual(window._config_write_path, Path(self.config_path))
                self.assertIsNone(window._config_lock)
        load.assert_not_called()

    def test_without_config_the_window_loads_it_itself(self):
        config = AppConfig(backend=BackendConfig(simulation_mode=True))
        config.config_path = self.config_path
        with patch_window_global("load_app_config", return_value=config) as load:
            with patch_window_global("save_app_config"):
                window = SimMainWindow()
                try:
                    load.assert_called_once_with()
                    self.assertEqual(window._config_write_path, Path(self.config_path))
                finally:
                    window.close()
                    wait_for_qt_condition(lambda: not window.runtime_heartbeat_timer.isActive())

    def test_config_lock_is_kept_for_the_close_flow(self):
        config = AppConfig(backend=BackendConfig(simulation_mode=True))
        config.config_path = self.config_path
        lock = mock.Mock()
        with patch_window_global("save_app_config"):
            window = SimMainWindow(config=config, config_lock=lock)
            try:
                self.assertIs(window._config_lock, lock)
                # 窗口构造和运行期间不释放锁：只在关窗流程里释放。
                lock.release.assert_not_called()
            finally:
                window.close()
                wait_for_qt_condition(lambda: not window.runtime_heartbeat_timer.isActive())
        # 关窗流程在写盘线程退出之后释放锁（第二步 C4）。
        lock.release.assert_called_once_with()

    def test_base_window_passes_system_settings_through_to_the_snapshot(self):
        settings = {"一项": 1, "嵌套": {"列表": [1, 2, 3], "标志": True}}
        config = AppConfig(backend=BackendConfig(simulation_mode=True), system_settings=settings)
        with built_window(config, config_path=self.config_path) as (window, _save, _dialogs):
            snapshot = SimMainWindow._build_sim_config_snapshot(window)
            self.assertEqual(snapshot.system_settings, settings)
            self.assertIsNot(snapshot.system_settings, window.sim_app_config.system_settings)

    def test_validated_result_is_what_gets_applied(self):
        applied = []

        class CheckedWindow(SimMainWindow):
            def _validate_system_settings(self, raw):
                return {"解析后": raw}, []

            def _apply_system_settings(self, parsed):
                applied.append(parsed)

        config = AppConfig(backend=BackendConfig(simulation_mode=True), system_settings={"x": 1})
        config.config_path = self.config_path
        with patch_window_global("save_app_config"):
            window = CheckedWindow(config=config)
            try:
                self.assertEqual(applied, [{"解析后": {"x": 1}}])
            finally:
                window.close()
                wait_for_qt_condition(lambda: not window.runtime_heartbeat_timer.isActive())

    def test_validation_errors_fail_the_construction_with_the_reasons(self):
        applied = []

        class RejectingWindow(SimMainWindow):
            def _validate_system_settings(self, raw):
                return None, ["阈值超出范围", "缺少串口号"]

            def _apply_system_settings(self, parsed):
                applied.append(parsed)

        config = AppConfig(backend=BackendConfig(simulation_mode=True), system_settings={"x": 1})
        config.config_path = self.config_path
        with patch_window_global("save_app_config") as save:
            with self.assertRaises(RuntimeError) as caught:
                RejectingWindow(config=config)
        message = str(caught.exception)
        self.assertIn("阈值超出范围", message)
        self.assertIn("缺少串口号", message)
        self.assertEqual(applied, [])
        # 不悄悄用默认值覆盖用户的设置：构造失败时没有写过配置。
        save.assert_not_called()
        self.assertEqual(config.system_settings, {"x": 1})


if __name__ == "__main__":
    unittest.main()
