"""共用 SIM 主界面接入配置写盘线程（第二步 C3）的测试。

作用：
    钉住 ``SimMainWindow`` 对本系统配置的写入方式：
        - 写盘在后台线程：慢盘时界面线程的提交立即返回，后台只写最新的一份；
        - 快照：补上 ``save`` 和 ``system_settings`` 段，DAQ 段取配置而不是下拉框，``config_path`` 不变，
          与运行中的配置不共用可变对象；没有写盘线程的假对象照旧同步写；
        - 写盘结局的分发 ``_watch_config_write``：写成、被合并、失败，登记时已写成的下一轮事件循环回调，
          关窗时清掉后不再回调；
        - 没人等结果的失败只在状态标签上提示、不弹窗；
        - 关窗：最终快照由写盘线程写一次，之后写盘线程封口、已退出（完整流程见 test_main_window_close_flow.py）。

维护要点：
    - 窗口用仿真配置构造，``patch_window_global`` 换掉 ``save_app_config``（后台写盘线程也经它写）和弹窗，
      不碰真实硬件、不写仓库里的文件。
    - 本文件在 ``tests/`` 根目录，不导入系统专用代码。
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtWidgets  # noqa: E402

from sim_control.main_window import SimMainWindow  # noqa: E402
from sim_control.models import AppConfig, BackendConfig  # noqa: E402
from tests.sim_main_window_support import patch_window_global, wait_for_qt_condition  # noqa: E402

STARTUP_THREAD_ATTRS = (
    "_sim_device_refresh_thread", "_main_daq_refresh_thread",
    "_sim_hardware_command_thread", "_sim_camera_apply_thread",
)


def qt_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def wait_idle(window) -> None:
    """等启动时的设备刷新线程收尾、写盘线程空闲（之后不再有自发的提交）。"""
    writer = window._config_writer
    assert wait_for_qt_condition(
        lambda: all(getattr(window, name, None) is None for name in STARTUP_THREAD_ATTRS)
        and not writer.busy and not writer.has_pending
    )


@contextlib.contextmanager
def built_window(config: AppConfig | None = None, *, save_side_effect=None, config_path: str = ""):
    """构造一个仿真配置的 ``SimMainWindow``：``save_app_config`` 和弹窗换成替身，退出时关窗。"""
    if config is None:
        config = AppConfig(backend=BackendConfig(simulation_mode=True))
    if config_path:
        config.config_path = config_path
    with contextlib.ExitStack() as stack:
        save = stack.enter_context(patch_window_global("save_app_config", side_effect=save_side_effect))
        dialogs = {
            name: stack.enter_context(mock.patch.object(QtWidgets.QMessageBox, name))
            for name in ("information", "warning", "critical", "question")
        }
        window = SimMainWindow(config=config)
        try:
            wait_idle(window)
            yield window, save, dialogs
        finally:
            window.close()
            wait_for_qt_condition(lambda: not window.runtime_heartbeat_timer.isActive())


class ConfigWriterWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config_path = str(Path(directory.name) / "sim_control_config.json")

    # ---- 后台写盘 ----

    def test_slow_disk_does_not_block_gui_and_only_the_latest_snapshot_is_written(self):
        gate = threading.Event()
        slow = {"on": False}
        written_numbers = []

        def fake_save(config, path=None):
            if slow["on"]:
                written_numbers.append(config.save.next_number)
                gate.wait(10)

        with built_window(save_side_effect=fake_save, config_path=self.config_path) as (window, _save, _dialogs):
            writer = window._config_writer
            slow["on"] = True
            window.sim_save_next_number = 5
            first = SimMainWindow._submit_sim_config_snapshot(window)
            self.assertTrue(wait_for_qt_condition(lambda: writer.busy))
            started = time.monotonic()
            window.sim_save_next_number = 6
            SimMainWindow._submit_sim_config_snapshot(window)
            window.sim_save_next_number = 7
            last = SimMainWindow._submit_sim_config_snapshot(window)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 1.0, "界面线程的提交不该等磁盘")
            self.assertEqual(last, first + 2)
            gate.set()
            self.assertTrue(wait_for_qt_condition(lambda: writer.written_version == last))
            # 第一份在写的时候又来了两份：较早的被合并，只写第 5 号和最新的第 7 号。
            self.assertEqual(written_numbers, [5, 7])

    def test_reservation_submit_is_merged_and_outcomes_are_written_and_merged(self):
        outcomes = {}
        with built_window(config_path=self.config_path) as (window, _save, _dialogs):
            writer = window._config_writer
            writer.pause()
            first = SimMainWindow._submit_sim_config_snapshot(window)
            window._watch_config_write(first, lambda outcome, detail: outcomes.setdefault("first", (outcome, detail)))
            # 编号预留又提交了一份更新的快照。
            window._reserve_next_sim_save_spec()
            second = writer.latest_version
            self.assertGreater(second, first)
            window._watch_config_write(second, lambda outcome, detail: outcomes.setdefault("second", (outcome, detail)))
            writer.resume()
            self.assertTrue(wait_for_qt_condition(lambda: len(outcomes) == 2))
            self.assertEqual(outcomes["first"], ("merged", ""))
            self.assertEqual(outcomes["second"], ("written", ""))

    def test_failed_write_reports_failure_to_every_waiting_request(self):
        outcomes = {}
        failing = {"on": False}

        def fake_save(config, path=None):
            if failing["on"]:
                raise OSError("磁盘已满")

        with built_window(save_side_effect=fake_save, config_path=self.config_path) as (window, _save, dialogs):
            writer = window._config_writer
            failing["on"] = True
            writer.pause()
            first = SimMainWindow._submit_sim_config_snapshot(window)
            window._watch_config_write(first, lambda outcome, detail: outcomes.setdefault("first", (outcome, detail)))
            second = SimMainWindow._submit_sim_config_snapshot(window)
            window._watch_config_write(second, lambda outcome, detail: outcomes.setdefault("second", (outcome, detail)))
            writer.resume()
            self.assertTrue(wait_for_qt_condition(lambda: len(outcomes) == 2))
            for key in ("first", "second"):
                with self.subTest(key=key):
                    self.assertEqual(outcomes[key][0], "failed")
                    self.assertIn("磁盘已满", outcomes[key][1])
            # 有人等结果：由等的人提示，窗口不再另外弹窗、也不写状态标签。
            for name, dialog in dialogs.items():
                with self.subTest(dialog=name):
                    dialog.assert_not_called()
            failing["on"] = False

    def test_watch_after_the_version_was_already_written_calls_back_on_next_loop(self):
        outcomes = []
        with built_window(config_path=self.config_path) as (window, _save, _dialogs):
            writer = window._config_writer
            version = SimMainWindow._submit_sim_config_snapshot(window)
            self.assertTrue(wait_for_qt_condition(lambda: writer.written_version >= version))
            self.app.processEvents()
            window._watch_config_write(version, lambda outcome, detail: outcomes.append((outcome, detail)))
            # 不在登记的这一步里回调，下一轮事件循环才来，而且只来一次。
            self.assertEqual(outcomes, [])
            self.assertTrue(wait_for_qt_condition(lambda: bool(outcomes)))
            self.assertEqual(outcomes, [("written", "")])
            # 登记在更早版本上：written_version 已经更大，按“被合并”回调。
            outcomes.clear()
            window._watch_config_write(max(1, version - 1) if version > 1 else version, lambda o, d: outcomes.append(o))
            self.assertTrue(wait_for_qt_condition(lambda: bool(outcomes)))
            self.assertEqual(len(outcomes), 1)

    def test_dropped_watchers_are_not_called_back(self):
        outcomes = []
        with built_window(config_path=self.config_path) as (window, _save, _dialogs):
            writer = window._config_writer
            writer.pause()
            version = SimMainWindow._submit_sim_config_snapshot(window)
            window._watch_config_write(version, lambda outcome, detail: outcomes.append(outcome))
            window._drop_config_write_watchers()
            writer.resume()
            self.assertTrue(wait_for_qt_condition(lambda: writer.written_version >= version))
            self.app.processEvents()
            self.assertEqual(outcomes, [])

    def test_unwatched_failure_only_updates_the_status_label_and_does_not_pop_up(self):
        failing = {"on": False}

        def fake_save(config, path=None):
            if failing["on"]:
                raise PermissionError("拒绝访问")

        with built_window(save_side_effect=fake_save, config_path=self.config_path) as (window, _save, dialogs):
            failing["on"] = True
            SimMainWindow._submit_sim_config_snapshot(window)
            label = window.ui.lbl_main_zscan_status
            self.assertTrue(wait_for_qt_condition(lambda: "配置写盘失败" in label.text()))
            self.assertIn("拒绝访问", label.text())
            self.assertIn("之后的改动会再写一次", label.text())
            for name, dialog in dialogs.items():
                with self.subTest(dialog=name):
                    dialog.assert_not_called()
            failing["on"] = False

    # ---- 快照 ----

    def test_snapshot_carries_save_and_system_settings_and_reads_daq_from_config(self):
        config = AppConfig(backend=BackendConfig(simulation_mode=True), system_settings={"threshold": 3, "nested": {"a": [1, 2]}})
        with built_window(config, config_path=self.config_path) as (window, _save, _dialogs):
            expected_line = window.sim_app_config.daq.slm_enable_line
            combo = window.ui.cmb_main_daq_slm_enable
            combo.blockSignals(True)
            combo.addItem("Dev9/port0/line31")
            combo.setCurrentIndex(combo.count() - 1)
            combo.blockSignals(False)
            window._set_sim_save_path_controls(
                folder="data/custom", suffix="cell", start_number=4, next_number=9,
            )
            config_path_before = window.sim_app_config.config_path

            snapshot = SimMainWindow._build_sim_config_snapshot(window)

            self.assertEqual(snapshot.daq.slm_enable_line, expected_line)
            self.assertEqual(snapshot.save.suffix, "cell")
            self.assertEqual((snapshot.save.start_number, snapshot.save.next_number), (4, 9))
            self.assertTrue(snapshot.save.folder.replace("\\", "/").endswith("data/custom"))
            self.assertEqual(snapshot.system_settings, {"threshold": 3, "nested": {"a": [1, 2]}})
            self.assertEqual(snapshot.config_path, config_path_before)
            self.assertEqual(window.sim_app_config.config_path, config_path_before)
            # 不共用任何可变对象：改快照不影响运行中的配置。
            self.assertIsNot(snapshot, window.sim_app_config)
            self.assertIsNot(snapshot.daq, window.sim_app_config.daq)
            self.assertIsNot(snapshot.camera, window.sim_app_config.camera)
            snapshot.system_settings["nested"]["a"].append(3)
            self.assertEqual(window.sim_app_config.system_settings["nested"]["a"], [1, 2])
            snapshot.daq.slm_enable_line = "changed"
            self.assertEqual(window.sim_app_config.daq.slm_enable_line, expected_line)

    def test_submit_returns_version_and_hands_the_snapshot_to_the_writer(self):
        saved = []
        with built_window(
            save_side_effect=lambda config, path=None: saved.append((config, path)), config_path=self.config_path,
        ) as (window, _save, _dialogs):
            saved.clear()
            window._set_sim_save_path_controls(folder="data/x", suffix="s", start_number=2, next_number=3)
            version = SimMainWindow._submit_sim_config_snapshot(window)
            self.assertIsInstance(version, int)
            self.assertTrue(wait_for_qt_condition(lambda: window._config_writer.written_version >= version))
            config, path = saved[-1]
            self.assertEqual(config.save.next_number, 3)
            self.assertEqual(Path(path), Path(os.path.abspath(self.config_path)))

    def test_submit_after_seal_returns_none(self):
        with built_window(config_path=self.config_path) as (window, _save, _dialogs):
            window._config_writer.seal()
            with mock.patch("builtins.print") as printed:
                self.assertIsNone(SimMainWindow._submit_sim_config_snapshot(window))
            printed.assert_called_once()
            # 写盘线程已封口：关窗交不出最终快照，会弹“写失败”窗（离屏平台上真弹窗会崩）；这里替用户选“不保存”。
            window._show_final_config_write_failed = lambda reason: window._on_final_config_write_choice("discard")

    def test_fake_self_without_writer_writes_synchronously(self):
        fake = types.SimpleNamespace(sim_app_config=types.SimpleNamespace(config_path="x.json"))
        with patch_window_global("save_app_config") as save:
            result = SimMainWindow._submit_sim_config_snapshot(fake)
        self.assertIsNone(result)
        save.assert_called_once_with(fake.sim_app_config, "x.json")

    # ---- 关窗 ----
    # 关窗最终保存阶段的完整流程（顺序、慢盘、写失败、弹窗）在 tests/test_main_window_close_flow.py。

    def test_close_writes_the_final_snapshot_once_and_stops_the_writer(self):
        with built_window(config_path=self.config_path) as (window, save, _dialogs):
            window._set_sim_save_path_controls(folder="data/final", suffix="z", start_number=1, next_number=77)
            save.reset_mock()
            writer = window._config_writer
            window.close()
            self.assertTrue(wait_for_qt_condition(lambda: getattr(window, "_close_accepted", False)))
            self.assertTrue(writer.sealed)
            self.assertTrue(writer.is_stopped)
            save.assert_called_once()
            final, path = save.call_args.args
            self.assertEqual(final.save.next_number, 77)
            self.assertEqual(Path(path), Path(os.path.abspath(self.config_path)))
            # 封口之后的提交被忽略。
            with mock.patch("builtins.print"):
                self.assertIsNone(SimMainWindow._submit_sim_config_snapshot(window))

if __name__ == "__main__":
    unittest.main()
