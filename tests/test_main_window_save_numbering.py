"""共用 SIM 主界面的存图编号：不倒退、不覆盖（第二步 C3，方案第 5 项）。

作用：
    钉住 ``SimMainWindow`` 的保存位置状态和后台扫描：
        - 扫描结果按请求号认领：请求号不是当前的整个丢弃（A→B→A）；对得上就收核对状态；编号代次也对得上
          才往后调“下一个号”（手动改起始号后不再改号）；开始关窗时还没回来的扫描都作废；
        - “下一个号”只往后调：max(当前, 文件最大号 + 1, 本次已预留最大号 + 1)；读不了的文件夹标成“读不了”；
        - 预留编号用状态里记的文件夹，不读控件；预留时核对检查通过时的保存位置；
        - 预留门槛：核对中或读不了时，手动和单片机触发的存图入口都被拒，硬件和界面状态不动；
          读不了时每次被拒绝都重扫一次；
        - SIM9 原图的编号在启动采集之前预留，拿到任务号后绑定；宽场在检查通过时预留。

维护要点：
    - 扫描用 ``patch_window_global("scan_folder_max_number", ...)`` 换成可控替身（线程里调用时才取模块全局）；
      “读不了”用替身返回 ``unreadable`` 或抛 ``PermissionError``，也有把文件当文件夹的真实例子。
    - 窗口构造和关窗的工具在 ``tests/test_main_window_config_writer.py``。
"""

from __future__ import annotations

import os
import threading
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtWidgets  # noqa: E402

from sim_control.main_window import SimMainWindow  # noqa: E402
from sim_control.models import AppConfig, BackendConfig, SaveSettings  # noqa: E402
from sim_control.main_window.save_path import SAVE_SCAN_INFLIGHT_MAX_AGE_S  # noqa: E402
from sim_control.save_numbering import ScanResult  # noqa: E402
from tests.sim_main_window_support import patch_window_global, wait_for_qt_condition  # noqa: E402
from tests.test_main_window_config_writer import built_window, qt_app  # noqa: E402


def touch(folder: Path, *names: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(b"")


def save_settings(folder, next_number=1, start_number=1, suffix="") -> SaveSettings:
    return SaveSettings(folder=str(folder), suffix=suffix, start_number=start_number, next_number=next_number)


def wait_scan_done(window) -> None:
    state = window._sim_save_state
    assert wait_for_qt_condition(lambda: state.check != "checking"), "扫描没有在超时前返回"


class SaveNumberingWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config_path = str(self.root / "sim_control_config.json")

    def window(self, **kwargs):
        context = built_window(config_path=self.config_path, **kwargs)
        window, save, dialogs = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        wait_scan_done(window)
        return window, save, dialogs

    # ---- 扫描与编号 ----

    def test_scan_raises_next_number_past_existing_files_and_submits_a_snapshot(self):
        window, save, _dialogs = self.window()
        folder = self.root / "data"
        touch(folder, "3_a.tif", "10_b.tif", "x.tif", "99_c.tiff", "notes.txt")
        before = window._config_writer.latest_version
        SimMainWindow._apply_sim_save_settings(window, save_settings(folder, next_number=1), reason="test")
        self.assertEqual(window._sim_save_state.check, "checking")
        wait_scan_done(window)
        self.assertEqual(window._sim_save_state.check, "ok")
        self.assertEqual(window.sim_save_next_number, 11)
        self.assertIn("11_", window.ui.lbl_main_savePath_preview.text())
        self.assertGreater(window._config_writer.latest_version, before)
        self.assertTrue(wait_for_qt_condition(
            lambda: window._config_writer.written_version == window._config_writer.latest_version
        ))
        self.assertEqual(save.call_args.args[0].save.next_number, 11)

    def test_scan_never_lowers_next_number(self):
        window, _save, _dialogs = self.window()
        folder = self.root / "data"
        touch(folder, "10_b.tif")
        SimMainWindow._apply_sim_save_settings(window, save_settings(folder, next_number=50), reason="test")
        wait_scan_done(window)
        self.assertEqual(window.sim_save_next_number, 50)

    def test_missing_folder_with_listable_parent_is_ok_without_numbers(self):
        window, _save, _dialogs = self.window()
        SimMainWindow._apply_sim_save_settings(
            window, save_settings(self.root / "not" / "yet", next_number=4), reason="test",
        )
        wait_scan_done(window)
        self.assertEqual(window._sim_save_state.check, "ok")
        self.assertEqual(window.sim_save_next_number, 4)

    def test_folder_that_is_a_file_is_unreadable(self):
        window, _save, _dialogs = self.window()
        not_a_folder = self.root / "afile"
        not_a_folder.write_bytes(b"")
        SimMainWindow._apply_sim_save_settings(window, save_settings(not_a_folder, next_number=4), reason="test")
        wait_scan_done(window)
        self.assertEqual(window._sim_save_state.check, "unreadable")
        self.assertTrue(window._sim_save_state.reason)
        self.assertEqual(window.sim_save_next_number, 4)

    def test_scan_that_raises_is_unreadable_not_stuck_checking(self):
        window, _save, _dialogs = self.window()
        with patch_window_global("scan_folder_max_number", side_effect=PermissionError("拒绝访问")):
            SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "d"), reason="test")
            wait_scan_done(window)
        self.assertEqual(window._sim_save_state.check, "unreadable")
        self.assertIn("拒绝访问", window._sim_save_state.reason)

    def test_stale_scan_results_are_dropped_when_switching_a_to_b_to_a(self):
        window, _save, _dialogs = self.window()
        folder_a, folder_b = self.root / "A", self.root / "B"
        calls = []
        events = [threading.Event() for _ in range(3)]
        results = [ScanResult("ok", 50, ""), ScanResult("ok", 80, ""), ScanResult("ok", 5, "")]

        def scan(folder):
            index = len(calls)
            calls.append(folder)
            events[index].wait(10)
            return results[index]

        with patch_window_global("scan_folder_max_number", side_effect=scan):
            SimMainWindow._apply_sim_save_settings(window, save_settings(folder_a, next_number=1), reason="a")
            self.assertTrue(wait_for_qt_condition(lambda: len(calls) == 1))
            SimMainWindow._apply_sim_save_settings(window, save_settings(folder_b, next_number=1), reason="b")
            self.assertTrue(wait_for_qt_condition(lambda: len(calls) == 2))
            SimMainWindow._apply_sim_save_settings(window, save_settings(folder_a, next_number=1), reason="a2")
            self.assertTrue(wait_for_qt_condition(lambda: len(calls) == 3))
            # 第一次 A 和 B 的结果先回来：都不是当前请求，整个丢弃，核对状态也不变。
            events[0].set()
            events[1].set()
            wait_for_qt_condition(lambda: False, timeout_seconds=0.3)
            self.assertEqual(window._sim_save_state.check, "checking")
            self.assertEqual(window.sim_save_next_number, 1)
            events[2].set()
            wait_scan_done(window)
        self.assertEqual(window._sim_save_state.check, "ok")
        self.assertEqual(window.sim_save_next_number, 6)

    def test_manual_start_number_change_keeps_check_but_stops_number_adjustment(self):
        window, _save, _dialogs = self.window()
        folder = self.root / "data"
        touch(folder, "40_a.tif")
        release = threading.Event()
        started = threading.Event()

        def scan(path):
            started.set()
            release.wait(10)
            return ScanResult("ok", 40, "")

        with patch_window_global("scan_folder_max_number", side_effect=scan):
            SimMainWindow._apply_sim_save_settings(window, save_settings(folder, next_number=1), reason="test")
            self.assertTrue(started.wait(5))
            counter = window._sim_save_state.request_counter
            window.ui.spb_main_savePath_startNumber.setValue(3)
            # 手动改起始号：下一个号设成起始号，不另发扫描。
            self.assertEqual(window.sim_save_next_number, 3)
            self.assertEqual(window._sim_save_state.request_counter, counter)
            release.set()
            wait_scan_done(window)
        self.assertEqual(window._sim_save_state.check, "ok")
        self.assertEqual(window.sim_save_next_number, 3)

    def test_scans_that_have_not_returned_are_voided_on_close(self):
        window, _save, _dialogs = self.window()
        release = threading.Event()
        started = threading.Event()

        def scan(path):
            started.set()
            release.wait(10)
            return ScanResult("ok", 40, "")

        with patch_window_global("scan_folder_max_number", side_effect=scan):
            SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "d", next_number=1), reason="t")
            self.assertTrue(started.wait(5))
            SimMainWindow._cancel_sim_save_folder_scans(window)
            release.set()
            wait_for_qt_condition(lambda: False, timeout_seconds=0.3)
        self.assertEqual(window._sim_save_state.check, "checking")
        self.assertEqual(window.sim_save_next_number, 1)

    def test_reserved_numbers_count_even_if_files_are_not_written_yet(self):
        window, _save, _dialogs = self.window()
        folder_a, folder_b = self.root / "A", self.root / "B"
        touch(folder_a, "2_old.tif")
        SimMainWindow._apply_sim_save_settings(window, save_settings(folder_a, next_number=5, start_number=5), reason="t")
        wait_scan_done(window)
        self.assertEqual(window.sim_save_next_number, 5)
        first = window._reserve_next_sim_save_spec()
        second = window._reserve_next_sim_save_spec()
        self.assertEqual((first["number"], second["number"]), (5, 6))
        # 切到别的文件夹再切回来，或 Load 一份旧设置：图像文件还没写出来，只有已预留的号能拦住倒退。
        SimMainWindow._apply_sim_save_settings(window, save_settings(folder_b, next_number=1), reason="b")
        wait_scan_done(window)
        SimMainWindow._apply_sim_save_settings(window, save_settings(folder_a, next_number=1), reason="a")
        wait_scan_done(window)
        self.assertEqual(window.sim_save_next_number, 7)
        self.assertEqual(window._reserve_next_sim_save_spec()["number"], 7)

    def test_deferred_raw_reservation_commits_only_after_publication(self):
        window, _save, _dialogs = self.window()
        folder = self.root / "raw"
        folder.mkdir()
        SimMainWindow._apply_sim_save_settings(window, save_settings(folder), reason="test")
        wait_scan_done(window)

        failed = window._reserve_next_sim_save_spec(commit_on_publish=True)
        pending = window._reserve_next_sim_save_spec(commit_on_publish=True)
        self.assertEqual((failed["number"], pending["number"]), (1, 2))
        self.assertEqual(window.sim_save_next_number, 1)
        window._settle_sim_save_reservation(failed)
        retried = window._reserve_next_sim_save_spec(commit_on_publish=True)
        self.assertEqual(retried["number"], 1)

        window._assign_sim_raw_save_spec_to_task("retry", retried)
        window._clear_sim_raw_pending_save_path("retry", published=True)
        self.assertEqual(window.sim_save_next_number, 2)
        window._on_main_save_path_start_number_changed(1)
        window._settle_sim_save_reservation(pending, published=True)
        self.assertEqual(window.sim_save_next_number, 1)
        retry = window._reserve_next_sim_save_spec(commit_on_publish=True)
        later = window._reserve_next_sim_save_spec(commit_on_publish=True)
        self.assertEqual((retry["number"], later["number"]), (1, 3))
        window._settle_sim_save_reservation(retry)
        window._settle_sim_save_reservation(later)

    def test_complete_z_stack_with_report_warning_still_consumes_its_number(self):
        window, _save, _dialogs = self.window()
        folder = self.root / "stack"
        folder.mkdir()
        SimMainWindow._apply_sim_save_settings(window, save_settings(folder), reason="test")
        wait_scan_done(window)

        for name, expected in (("1_stack.partial-z3of3.tif", 1), ("1_stack.tif", 2)):
            spec = window._reserve_next_sim_save_spec(commit_on_publish=True)
            self.assertEqual(spec["number"], 1)
            window._assign_sim_raw_save_spec_to_task(name, spec)
            touch(folder, name)
            result = types.SimpleNamespace(task_id=name, status="failed", completed_layers=3,
                                           total_layers=3, output_paths=(folder / name,))
            with mock.patch.object(SimMainWindow, "poll_sim_stage_position"):
                window.slot_handle_sim_z_stack_result(result)
            self.assertEqual(window.sim_save_next_number, expected)

    def test_recovered_complete_autofocus_raw_commits_despite_acquisition_failure(self):
        window, _save, _dialogs = self.window()
        folder = self.root / "focus"
        folder.mkdir()
        SimMainWindow._apply_sim_save_settings(window, save_settings(folder), reason="test")
        wait_scan_done(window)
        spec = window._reserve_next_sim_save_spec(commit_on_publish=True)
        spec["_raw_recovery_path"] = str(folder / "1_raw.tif")
        window._assign_sim_raw_save_spec_to_task("capture", spec)

        window.slot_handle_sim_acquisition_status("z_position_completed_batch_preserved", {
            "task_id": "capture", "output_paths": [str(folder / "other.tif")],
        })
        self.assertEqual(window.sim_save_next_number, 1)
        touch(folder, "1_raw.tif")
        window.slot_handle_sim_acquisition_status("z_position_completed_batch_preserved", {
            "task_id": "capture", "output_paths": [spec["_raw_recovery_path"]],
        })
        window._clear_sim_raw_pending_save_path("capture")
        self.assertEqual(window.sim_save_next_number, 2)

    def test_reservation_uses_the_recorded_folder_not_the_control(self):
        window, _save, _dialogs = self.window()
        folder = self.root / "recorded"
        SimMainWindow._apply_sim_save_settings(window, save_settings(folder), reason="t")
        wait_scan_done(window)
        window.ui.edit_main_savePath_folder.setText(str(self.root / "typed-into-the-control"))
        self.assertEqual(Path(window._reserve_next_sim_save_spec()["folder"]), folder)

    def test_reservation_rechecks_the_location_seen_by_the_gate(self):
        window, _save, _dialogs = self.window()
        token = SimMainWindow._sim_save_location_token(window)
        self.assertEqual(window._reserve_next_sim_save_spec(expected_location=token)["number"], 1)
        token = SimMainWindow._sim_save_location_token(window)
        window.ui.spb_main_savePath_startNumber.setValue(9)  # 手动改起始号：编号代次变了
        with self.assertRaises(RuntimeError):
            window._reserve_next_sim_save_spec(expected_location=token)
        self.assertEqual(window.sim_save_next_number, 9)

    def test_browse_selection_starts_a_scan_of_the_new_folder(self):
        window, _save, _dialogs = self.window()
        folder = self.root / "picked"
        touch(folder, "20_x.tif")
        with mock.patch.object(QtWidgets.QFileDialog, "getExistingDirectory", return_value=str(folder)):
            window._browse_main_save_path_folder()
        self.assertEqual(Path(window._sim_save_state.folder), folder)
        wait_scan_done(window)
        self.assertEqual(window.sim_save_next_number, 21)

    def test_loaded_save_settings_go_through_the_same_scan(self):
        # Load 应用保存路径（旧参数文件的 sim_save_* 键由 legacy_settings 先换成 SaveSettings）走同一次扫描。
        window, _save, _dialogs = self.window()
        folder = self.root / "legacy"
        touch(folder, "8_x.tif")
        generation = window._sim_save_state.generation
        SimMainWindow._apply_sim_save_settings(
            window, save_settings(folder, next_number=2, start_number=4, suffix="SIM.raw"), reason="load",
        )
        self.assertEqual(window._sim_save_state.generation, generation + 1)
        wait_scan_done(window)
        self.assertEqual(window.ui.edit_main_savePath_prefix.text(), "SIM.raw")
        self.assertEqual(window.ui.spb_main_savePath_startNumber.value(), 4)
        self.assertEqual(window.sim_save_next_number, 9)

    # ---- 预留门槛 ----

    def hold_scan_checking(self, window):
        """让下一次扫描卡住，保存位置停在“核对中”；返回释放函数。"""
        release = threading.Event()
        started = threading.Event()

        def scan(path):
            started.set()
            release.wait(10)
            return ScanResult("ok", None, "")

        patcher = patch_window_global("scan_folder_max_number", side_effect=scan)
        patcher.__enter__()
        self.addCleanup(patcher.__exit__, None, None, None)
        SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "held"), reason="t")
        self.assertTrue(started.wait(5))
        self.addCleanup(release.set)
        return release

    def test_gate_refuses_while_checking_then_passes(self):
        window, _save, _dialogs = self.window()
        release = self.hold_scan_checking(window)
        with mock.patch("builtins.print") as printed:
            self.assertFalse(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))
        printed.assert_called_once()
        self.assertIn("正在核对", window.ui.lbl_main_zscan_status.text())
        # 非手动（单片机触发）只打印，不动界面状态标签。
        window.ui.lbl_main_zscan_status.setText("原状态")
        with mock.patch("builtins.print") as printed:
            self.assertFalse(SimMainWindow._sim_save_folder_gate(window, manual=False, what="测试采集"))
        printed.assert_called_once()
        self.assertEqual(window.ui.lbl_main_zscan_status.text(), "原状态")
        release.set()
        wait_scan_done(window)
        self.assertTrue(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))

    def test_gate_on_unreadable_folder_gives_reason_and_rescans_each_time(self):
        window, _save, _dialogs = self.window()
        readable = threading.Event()
        scans = []

        def scan(path):
            ok = readable.is_set()
            scans.append(path)
            return ScanResult("ok", None, "") if ok else ScanResult("unreadable", None, "盘符不在")

        with patch_window_global("scan_folder_max_number", side_effect=scan):
            SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "Z"), reason="t")
            wait_scan_done(window)
            self.assertEqual(window._sim_save_state.check, "unreadable")
            counter = window._sim_save_state.request_counter
            self.assertFalse(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))
            self.assertIn("盘符不在", window.ui.lbl_main_zscan_status.text())
            self.assertEqual(window._sim_save_state.request_counter, counter + 1)
            # 每次被拒绝都重扫一次；盘插回来之后再触发：这一次仍被拒，但重扫的结果回来后就能通过。
            self.assertTrue(wait_for_qt_condition(lambda: len(scans) == 2))
            self.app.processEvents()
            self.assertEqual(window._sim_save_state.check, "unreadable")
            readable.set()
            self.assertFalse(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))
            self.assertTrue(wait_for_qt_condition(lambda: window._sim_save_state.check == "ok"))
            self.assertTrue(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))

    def test_gate_retries_on_unreadable_folder_reuse_the_scan_in_flight(self):
        # 慢盘恢复期间连续触发门槛：已有一次同文件夹、同代次的扫描在途时不再发新请求，
        # 否则新请求号会把上一次作废，已经成功的结果可能一直被盖掉。
        window, _save, _dialogs = self.window()
        readable = threading.Event()
        hold = threading.Event()
        scans = []

        def scan(path):
            index = len(scans)
            scans.append(path)
            if index == 0:
                return ScanResult("unreadable", None, "盘符不在")
            hold.wait(10)
            return ScanResult("ok", None, "") if readable.is_set() else ScanResult("unreadable", None, "盘符不在")

        self.addCleanup(hold.set)
        with patch_window_global("scan_folder_max_number", side_effect=scan):
            SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "Z"), reason="t")
            wait_scan_done(window)
            state = window._sim_save_state
            self.assertEqual(state.check, "unreadable")
            counter = state.request_counter
            for _ in range(4):
                with mock.patch("builtins.print"):
                    self.assertFalse(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))
            self.assertTrue(wait_for_qt_condition(lambda: len(scans) == 2))
            self.assertEqual(state.request_counter, counter + 1, "连续触发只发起一次扫描")
            self.assertIn("盘符不在", window.ui.lbl_main_zscan_status.text())
            # 结果回来后，门槛按结果放行。
            readable.set()
            hold.set()
            self.assertTrue(wait_for_qt_condition(lambda: state.check == "ok"))
            self.assertEqual(len(scans), 2)
            self.assertTrue(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))

    def test_gate_retry_reuses_the_scan_in_flight_after_a_manual_start_number_change_but_not_one_of_another_scan_generation(self):
        # 重扫沿用被重扫那次的编号代次（scan_generation），所以手动改起始号（只让 generation 加一）之后，
        # 在途的重扫仍是“同一代次”，连续触发门槛不重复发请求；在途记录若来自别的扫描代次才重发。
        # 旧写法拿在途代次与 generation 比，手动改号后每次触发都重发、作废在途那次，这里改成与 scan_generation 比。
        window, _save, _dialogs = self.window()
        hold = threading.Event()
        scans = []

        def scan(path):
            index = len(scans)
            scans.append(path)
            if index == 0:
                return ScanResult("unreadable", None, "盘符不在")
            hold.wait(10)
            return ScanResult("unreadable", None, "盘符不在")

        self.addCleanup(hold.set)
        with patch_window_global("scan_folder_max_number", side_effect=scan):
            SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "Z"), reason="t")
            wait_scan_done(window)
            state = window._sim_save_state
            with mock.patch("builtins.print"):
                SimMainWindow._sim_save_folder_gate(window, manual=False, what="x")
            self.assertTrue(wait_for_qt_condition(lambda: len(scans) == 2))
            counter = state.request_counter
            window.ui.spb_main_savePath_startNumber.setValue(3)      # 手动改了起始号：只有 generation 加一
            self.assertNotEqual(state.generation, state.scan_generation)
            for _ in range(3):
                with mock.patch("builtins.print"):
                    SimMainWindow._sim_save_folder_gate(window, manual=False, what="x")
            self.assertEqual(state.request_counter, counter, "手动改号后在途的重扫仍被复用，不重复发请求")
            state.scan_generation += 1      # 在途记录来自别的扫描代次：不能当作这次的在途扫描
            with mock.patch("builtins.print"):
                SimMainWindow._sim_save_folder_gate(window, manual=False, what="x")
            self.assertEqual(state.request_counter, counter + 1)
            hold.set()

    # ---- 重扫沿用被重扫那次的编号代次：手动设的号不被重扫的最大号改掉 ----

    def stuck_first_scan_window(self, *, max_number_on_retry, manual_number=None):
        """首次扫描卡住（核对中），可选手动改起始号，超龄后触发门槛重扫；返回 (window, state, 释放函数, 时钟)。"""
        window, _save, _dialogs = self.window()
        hold_old = threading.Event()
        scans = []

        def scan(path):
            index = len(scans)
            scans.append(path)
            if index == 0:
                hold_old.wait(10)
                return ScanResult("unreadable", None, "旧调用迟到的结果")
            return ScanResult("ok", max_number_on_retry, "")

        clock = [1000.0]
        self.addCleanup(hold_old.set)
        patchers = (
            patch_window_global("scan_folder_max_number", side_effect=scan),
            patch_window_global("_monotonic", side_effect=lambda: clock[0]),
        )
        for patcher in patchers:
            patcher.__enter__()
            self.addCleanup(patcher.__exit__, None, None, None)
        SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "stuck"), reason="t")
        self.assertTrue(wait_for_qt_condition(lambda: len(scans) == 1))
        state = window._sim_save_state
        if manual_number is not None:
            window.ui.spb_main_savePath_startNumber.setValue(manual_number)
        clock[0] = 1000.0 + SAVE_SCAN_INFLIGHT_MAX_AGE_S + 1
        return window, state, scans

    def test_stale_gate_rescan_keeps_the_manually_set_number_when_the_folder_has_a_higher_max(self):
        window, state, scans = self.stuck_first_scan_window(max_number_on_retry=100, manual_number=3)
        self.assertEqual(window.sim_save_next_number, 3)
        version = window._config_writer.latest_version
        with mock.patch("builtins.print"):
            self.assertFalse(SimMainWindow._sim_save_folder_gate(window, manual=False, what="x"))
        self.assertTrue(wait_for_qt_condition(lambda: state.check == "ok"))
        self.assertEqual(len(scans), 2)
        self.assertEqual(window.sim_save_next_number, 3, "重扫沿用旧扫描的编号代次，手动设的号不被改掉")
        self.assertEqual(window._config_writer.latest_version, version, "没有为改号提交配置快照")
        self.assertTrue(SimMainWindow._sim_save_folder_gate(window, manual=False, what="x"))

    def test_stale_gate_rescan_still_raises_the_number_when_nobody_changed_it_by_hand(self):
        window, state, _scans = self.stuck_first_scan_window(max_number_on_retry=100)
        with mock.patch("builtins.print"):
            SimMainWindow._sim_save_folder_gate(window, manual=False, what="x")
        self.assertTrue(wait_for_qt_condition(lambda: state.check == "ok"))
        self.assertEqual(window.sim_save_next_number, 101)

    def unreadable_window(self, *, max_number_on_retry):
        """首次扫描读不了；之后的扫描返回 ok 和给定最大号（可被门槛重扫）。返回 (window, state, scans)。"""
        window, _save, _dialogs = self.window()
        scans = []

        def scan(path):
            scans.append(path)
            if len(scans) == 1:
                return ScanResult("unreadable", None, "盘符不在")
            return ScanResult("ok", max_number_on_retry, "")

        patcher = patch_window_global("scan_folder_max_number", side_effect=scan)
        patcher.__enter__()
        self.addCleanup(patcher.__exit__, None, None, None)
        SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "Z"), reason="t")
        wait_scan_done(window)
        state = window._sim_save_state
        self.assertEqual(state.check, "unreadable")
        return window, state, scans

    def test_unreadable_gate_retry_keeps_the_manually_set_number_when_the_folder_has_a_higher_max(self):
        window, state, scans = self.unreadable_window(max_number_on_retry=100)
        window.ui.spb_main_savePath_startNumber.setValue(3)
        version = window._config_writer.latest_version
        with mock.patch("builtins.print"):
            self.assertFalse(SimMainWindow._sim_save_folder_gate(window, manual=False, what="x"))
        self.assertTrue(wait_for_qt_condition(lambda: state.check == "ok"))
        self.assertEqual(len(scans), 2)
        self.assertEqual(window.sim_save_next_number, 3, "修好后的重试也保住手选的号")
        self.assertEqual(window._config_writer.latest_version, version)
        self.assertTrue(SimMainWindow._sim_save_folder_gate(window, manual=False, what="x"))

    def test_unreadable_gate_retry_still_raises_the_number_when_nobody_changed_it_by_hand(self):
        window, state, _scans = self.unreadable_window(max_number_on_retry=100)
        with mock.patch("builtins.print"):
            SimMainWindow._sim_save_folder_gate(window, manual=False, what="x")
        self.assertTrue(wait_for_qt_condition(lambda: state.check == "ok"))
        self.assertEqual(window.sim_save_next_number, 101)

    def test_formal_scan_after_a_manual_change_starts_a_new_number_generation(self):
        # 手动改号只让 generation 加一、不动 scan_generation；启动、Load、换文件夹发起的正式扫描才把两者对齐。
        window, _save, _dialogs = self.window()
        state = window._sim_save_state
        self.assertEqual(state.scan_generation, state.generation)
        window.ui.spb_main_savePath_startNumber.setValue(7)
        self.assertEqual(state.generation, state.scan_generation + 1)
        SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "data", next_number=7), reason="t")
        self.assertEqual(state.scan_generation, state.generation)
        self.assertEqual(state.inflight[2], state.generation)

    def test_gate_retry_reuses_a_young_scan_but_replaces_one_older_than_the_age_limit(self):
        # 扫描线程卡在失效的网络盘上时，盘恢复以后不能只等那次旧调用返回：在途扫描超过年龄上限，
        # 门槛就再发一次新请求（新请求号会把旧的作废）；没超过时仍复用在途那次。
        window, _save, _dialogs = self.window()
        hold = threading.Event()
        scans = []

        def scan(path):
            index = len(scans)
            scans.append(path)
            if index == 0:
                return ScanResult("unreadable", None, "盘符不在")
            hold.wait(10)
            return ScanResult("unreadable", None, "盘符不在")

        clock = [1000.0]
        self.addCleanup(hold.set)
        with patch_window_global("scan_folder_max_number", side_effect=scan), \
                patch_window_global("_monotonic", side_effect=lambda: clock[0]):
            SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "Z"), reason="t")
            wait_scan_done(window)
            state = window._sim_save_state
            with mock.patch("builtins.print"):
                SimMainWindow._sim_save_folder_gate(window, manual=False, what="x")     # 第二次扫描，t=1000 起算
            self.assertTrue(wait_for_qt_condition(lambda: len(scans) == 2))
            counter = state.request_counter
            clock[0] = 1000.0 + SAVE_SCAN_INFLIGHT_MAX_AGE_S - 1
            with mock.patch("builtins.print"):
                SimMainWindow._sim_save_folder_gate(window, manual=False, what="x")
            self.assertEqual(state.request_counter, counter, "没超过上限：复用在途的那次")
            clock[0] = 1000.0 + SAVE_SCAN_INFLIGHT_MAX_AGE_S + 1
            with mock.patch("builtins.print"):
                SimMainWindow._sim_save_folder_gate(window, manual=False, what="x")
            self.assertEqual(state.request_counter, counter + 1, "超过上限：发新请求")
            self.assertTrue(wait_for_qt_condition(lambda: len(scans) == 3))
            self.assertEqual(state.inflight[0], state.current_request, "在途记录换成了新请求")
            hold.set()

    def test_gate_rescans_a_first_scan_stuck_in_checking_once_it_is_older_than_the_age_limit(self):
        # 启动、Load 或换文件夹发起的第一次扫描卡在失效的网络盘上时，状态一直是“核对中”；
        # 超过年龄上限后门槛要再发一次新请求（状态仍是“核对中”），不能一直等旧调用返回。
        window, _save, _dialogs = self.window()
        hold_old = threading.Event()
        hold_new = threading.Event()
        scans = []

        def scan(path):
            index = len(scans)
            scans.append(path)
            if index == 0:
                hold_old.wait(10)
                return ScanResult("unreadable", None, "旧调用迟到的结果")
            hold_new.wait(10)
            return ScanResult("ok", None, "")

        clock = [1000.0]
        self.addCleanup(hold_old.set)
        self.addCleanup(hold_new.set)
        with patch_window_global("scan_folder_max_number", side_effect=scan), \
                patch_window_global("_monotonic", side_effect=lambda: clock[0]):
            SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "stuck"), reason="t")
            self.assertTrue(wait_for_qt_condition(lambda: len(scans) == 1))
            state = window._sim_save_state
            old_request = state.current_request
            self.assertEqual(state.check, "checking")
            counter = state.request_counter
            # 没超龄：不发新请求，提示不变。
            clock[0] = 1000.0 + SAVE_SCAN_INFLIGHT_MAX_AGE_S - 1
            with mock.patch("builtins.print"):
                self.assertFalse(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))
            self.assertEqual(state.request_counter, counter)
            self.assertIn("正在核对", window.ui.lbl_main_zscan_status.text())
            # 手动改起始号（代次变、请求号不变），仍未超龄：不发。
            window.ui.spb_main_savePath_startNumber.setValue(3)
            self.assertEqual(state.request_counter, counter)
            with mock.patch("builtins.print"):
                SimMainWindow._sim_save_folder_gate(window, manual=False, what="x")
            self.assertEqual(state.request_counter, counter)
            # 超龄：发一次新请求，状态仍是“核对中”，提示文字不变；旧请求号作废。
            clock[0] = 1000.0 + SAVE_SCAN_INFLIGHT_MAX_AGE_S + 1
            window.ui.lbl_main_zscan_status.setText("")
            with mock.patch("builtins.print"):
                self.assertFalse(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))
            self.assertEqual(state.request_counter, counter + 1)
            self.assertEqual(state.check, "checking")
            self.assertIn("正在核对", window.ui.lbl_main_zscan_status.text())
            self.assertTrue(wait_for_qt_condition(lambda: len(scans) == 2))
            new_request = state.current_request
            self.assertNotEqual(new_request, old_request)
            self.assertEqual(state.inflight[0], new_request)
            # 新请求还没回来、也未超龄：再触发不重复发。
            with mock.patch("builtins.print"):
                SimMainWindow._sim_save_folder_gate(window, manual=False, what="x")
            self.assertEqual(state.request_counter, counter + 1)
            self.assertEqual(len(scans), 2)
            # 新请求的结果回来：被采纳。
            hold_new.set()
            self.assertTrue(wait_for_qt_condition(lambda: state.check == "ok"))
            # 旧请求的结果迟到（若被采纳会把状态改成读不了）：被丢弃。
            hold_old.set()
            self.assertTrue(wait_for_qt_condition(
                lambda: not any(t.name == f"sim-save-scan-{old_request}" for t in threading.enumerate())
            ))
            self.app.processEvents()
            self.assertEqual(state.check, "ok")
            self.assertEqual(state.reason, "")
            self.assertTrue(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))

    def test_gate_does_not_rescan_a_stuck_scan_that_belongs_to_another_folder_or_request(self):
        # “核对中”的重扫只认请求号、文件夹和年龄：在途记录不是当前请求号或文件夹的，不当作这次的在途扫描去重扫判断。
        window, _save, _dialogs = self.window()
        release = self.hold_scan_checking(window)
        state = window._sim_save_state
        clock = [state.inflight[3] + SAVE_SCAN_INFLIGHT_MAX_AGE_S + 10]
        with patch_window_global("_monotonic", side_effect=lambda: clock[0]):
            self.assertTrue(SimMainWindow._sim_save_scan_inflight_is_stale(window))
            state.inflight = (state.inflight[0], state.inflight[1] + "_other", *state.inflight[2:])
            self.assertFalse(SimMainWindow._sim_save_scan_inflight_is_stale(window))
            state.inflight = (state.inflight[0] + 99, state.folder, *state.inflight[2:])
            self.assertFalse(SimMainWindow._sim_save_scan_inflight_is_stale(window))
            state.inflight = None
            self.assertFalse(SimMainWindow._sim_save_scan_inflight_is_stale(window))
        release.set()

    def test_thread_that_cannot_start_leaves_no_inflight_record_and_the_gate_scans_again(self):
        window, _save, _dialogs = self.window()
        scans = []

        def scan(path):
            scans.append(path)
            return ScanResult("unreadable", None, "盘符不在") if len(scans) == 1 else ScanResult("ok", None, "")

        class CannotStart:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError("can't start new thread")

        with patch_window_global("scan_folder_max_number", side_effect=scan):
            SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "Z"), reason="t")
            wait_scan_done(window)
            state = window._sim_save_state
            self.assertEqual(state.check, "unreadable")
            counter = state.request_counter
            with mock.patch.object(threading, "Thread", CannotStart), mock.patch("builtins.print"):
                self.assertFalse(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))
            self.assertIsNone(state.inflight, "线程没起来，不能留在途记录")
            self.assertEqual(state.check, "unreadable")
            self.assertEqual(state.request_counter, counter + 1)
            # 之后再触发门槛会重新发起扫描，这次成功。
            with mock.patch("builtins.print"):
                self.assertFalse(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))
            self.assertEqual(state.request_counter, counter + 2)
            self.assertTrue(wait_for_qt_condition(lambda: state.check == "ok"))
            self.assertTrue(SimMainWindow._sim_save_folder_gate(window, manual=True, what="测试采集"))

    def test_thread_that_cannot_start_when_applying_settings_becomes_unreadable_not_stuck_checking(self):
        window, _save, _dialogs = self.window()

        class CannotStart:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError("can't start new thread")

        with mock.patch.object(threading, "Thread", CannotStart), mock.patch("builtins.print"):
            SimMainWindow._apply_sim_save_settings(window, save_settings(self.root / "Y"), reason="t")
        state = window._sim_save_state
        self.assertIsNone(state.inflight)
        self.assertEqual(state.check, "unreadable")
        self.assertIn("can't start new thread", state.reason)

    def test_browse_after_close_started_neither_scans_nor_opens_the_dialog(self):
        window, _save, _dialogs = self.window()
        state = window._sim_save_state
        counter = state.request_counter
        window._sim_stage_position_closing = True
        try:
            with mock.patch.object(QtWidgets.QFileDialog, "getExistingDirectory") as dialog:
                window._browse_main_save_path_folder()
            dialog.assert_not_called()
            self.assertEqual(state.request_counter, counter)
        finally:
            window._sim_stage_position_closing = False

    def test_gate_without_state_lets_fake_hosts_through(self):
        fake = types.SimpleNamespace()
        self.assertTrue(SimMainWindow._sim_save_folder_gate(fake, manual=True, what="x"))

    def test_entries_refused_without_touching_hardware_or_ui_state(self):
        window, _save, dialogs = self.window()
        self.hold_scan_checking(window)
        mocked = (
            "stop_immediate_live_mode", "sync_sim_camera_config_from_ui", "stop_sim_preview",
            "update_sim_camera_action_buttons", "set_sim_camera_controls_enabled",
            "_immediate_live_active_or_pending",
        )
        for name in mocked:
            setattr(window, name, mock.Mock())
        window._immediate_live_active_or_pending.return_value = True  # 找样品正在出光
        # 关窗时窗口要走正常流程：用完就把实例上的替身撤掉。
        for name in mocked:
            self.addCleanup(delattr, window, name)

        with mock.patch.object(SimMainWindow, "_can_start_single_capture", return_value=True):
            self.assertFalse(SimMainWindow.trigger_single_capture(window))
        self.assertFalse(SimMainWindow.trigger_widefield_acquisition(window))
        self.assertFalse(SimMainWindow.trigger_sim_formal_acquisition(window, "mcu_function_trigger"))
        self.assertFalse(SimMainWindow.trigger_sim_raw_9frame_acquisition(window, "sim9_button"))

        window.stop_immediate_live_mode.assert_not_called()  # 没有发出关光请求
        window.sync_sim_camera_config_from_ui.assert_not_called()
        window.stop_sim_preview.assert_not_called()
        window.set_sim_camera_controls_enabled.assert_not_called()
        window.update_sim_camera_action_buttons.assert_not_called()
        self.assertIsNone(window._single_capture_job)
        self.assertFalse(window.sim_acquisition_in_progress)
        self.assertFalse(getattr(window, "_widefield_preparing", None))
        self.assertEqual(window.sim_save_next_number, 1)
        for name, dialog in dialogs.items():
            with self.subTest(dialog=name):
                dialog.assert_not_called()


class FormalAcquisitionNumberingTests(unittest.TestCase):
    """SIM9 原图的编号在启动采集之前预留，拿到任务号后绑定；预留失败按启动失败处理。"""

    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def host(self, *, order, reserve_error=None):
        from sim_control.models import ZScanConfig

        app_config = AppConfig(backend=BackendConfig(simulation_mode=True))
        app_config.z_scan = ZScanConfig(enabled=False)
        save_spec = {"folder": "F:/data", "suffix": "cell", "number": 4}

        def reserve(**kwargs):
            order.append(("reserve", kwargs))
            if reserve_error is not None:
                raise reserve_error
            return save_spec

        def start(*args, **kwargs):
            order.append(("start", None))
            return "raw-task-1"

        controller = types.SimpleNamespace(
            start_single_acquisition=mock.Mock(side_effect=start),
            require_slm_repertoire=lambda: types.SimpleNamespace(mask_radius_mm=1.75),
        )
        return types.SimpleNamespace(
            sim_camera_connected=True, sim_slm_connected=True, sim_preview_active=False,
            sim_preview_requested=False, sim_preview_restart_requested=False,
            sim_preview_stop_in_progress=False, sim_acquisition_in_progress=False,
            sim_resume_preview_after_acquisition=False, sim_current_task_id="",
            sim_current_acquisition_raw_only=False, sim_acquisition_controller=controller,
            sim_app_config=app_config, sync_sim_camera_config_from_ui=mock.Mock(),
            ensure_sim_runtime=mock.Mock(), stop_immediate_live_mode=mock.Mock(),
            _immediate_live_active_or_pending=mock.Mock(return_value=False),
            _select_immediate_ro_none_without_clearing=mock.Mock(),
            ensure_sim_raw_stack_save_worker=mock.Mock(),
            disconnect_sim_reconstruction_worker_from_controller=mock.Mock(),
            connect_sim_raw_stack_save_worker_to_controller=mock.Mock(),
            _reserve_next_sim_save_spec=mock.Mock(side_effect=reserve),
            _assign_sim_raw_save_spec_to_task=mock.Mock(
                side_effect=lambda task_id, spec: order.append(("assign", (task_id, spec)))
            ),
            _clear_sim_raw_pending_save_path=mock.Mock(),
            _restore_sim_post_acquisition_routing_after_raw_only=mock.Mock(),
            update_sim_camera_action_buttons=mock.Mock(), set_sim_camera_controls_enabled=mock.Mock(),
            sim_preview_restart_timer=mock.Mock(),
            # 保存位置状态：检查通过，凭据取自它。
            _sim_save_state=types.SimpleNamespace(check="ok", reason="", folder="F:/data", generation=3),
        ), save_spec

    def test_raw_number_is_reserved_before_start_and_assigned_after(self):
        order = []
        host, save_spec = self.host(order=order)
        SimMainWindow.trigger_sim_raw_9frame_acquisition(host, trigger_source="sim9_button")
        self.assertEqual([step for step, _ in order], ["reserve", "start", "assign"])
        self.assertEqual(order[0][1]["expected_location"], ("F:/data", 3))
        self.assertEqual(order[2][1], ("raw-task-1", save_spec))
        host._clear_sim_raw_pending_save_path.assert_not_called()

    def test_reservation_failure_is_a_start_failure_before_any_acquisition(self):
        order = []
        host, _spec = self.host(order=order, reserve_error=RuntimeError("保存文件夹或编号在检查之后变了"))
        with mock.patch.object(QtWidgets.QMessageBox, "warning") as warning:
            SimMainWindow.trigger_sim_raw_9frame_acquisition(host, trigger_source="sim9_button")
        host.sim_acquisition_controller.start_single_acquisition.assert_not_called()
        host._assign_sim_raw_save_spec_to_task.assert_not_called()
        self.assertFalse(host.sim_acquisition_in_progress)
        warning.assert_called_once()
        self.assertIn("编号", warning.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
