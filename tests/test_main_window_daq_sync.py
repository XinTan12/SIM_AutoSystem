"""Load 的硬件交接和 DAQ 同步状态（第二步 C5，方案第 6 项第 6、7 步）。

作用：
    窗口装上仿真后端的真实 ``SimAcquisitionController``，后端标成“非仿真”，Load 走生产代码里的后台硬件命令
    路径（controller 和各 adapter 仍是仿真的）。本机配置用 ``Dev2``（非默认线位），候选文件用 ``Dev3``。

    钉住：
        - 硬件命令故意延迟：期间 DAQ 控件不可用，直接改 DAQ 下拉框也被还原；完成后下拉框、配置文件和
          controller 三处一致；成功和失败各一次，失败时三处都是原线位；
        - 命令线程的 ``finished`` 故意延迟：结果已回来、引用没清空的间隙里改 DAQ 被还原，清空后改动正常生效；
        - 等硬件结果期间别处提交快照（改 Recon 参数等）只排着不写：磁盘上从未出现还没应用的线位；
        - 配置 B、controller A（命令槽位被占时改 DAQ 下拉框造出来），Load 候选 A 而命令线程没能启动（三种）：
          配置和磁盘是 B，补同步把 controller 同步成 B；补同步也失败时进入“DAQ 未同步”，``_daq_output_block_reason``
          给出原因，点 Refresh 成功后恢复；对照组命令正常执行：三处都是 A；
        - 补同步的派发时机：结果回调里不派发，引用清空后恰好一次；待派发时开始关窗就不再派发；
        - 收尾刷新 DAQ 控件出错：DAQ 测试不派发、改线位和设备都被还原，Refresh 后恢复；
        - 派发被拒绝：走收尾，写盘恢复；``_settle_load_for_close`` 的行为；
        - 关窗后各入口（Save/Load、DAQ 测试、Refresh、设备刷新）不启动新 worker、不发硬件命令。

维护要点：
    - 线程替身（``NoRunThread`` 等）复用 ``tests/test_sim_hardware_command_dispatch.py`` 里的。
"""

from __future__ import annotations

import contextlib
import copy
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import sip  # noqa: E402

import sim_control.main_window.runtime as runtime  # noqa: E402
from sim_control.main_window import SimMainWindow  # noqa: E402
from tests.load_save_support import (  # noqa: E402
    BASE_DEVICE,
    CANDIDATE_DEVICE,
    Gate,
    attach_real_backend_controller,
    busy_command,
    candidate_config,
    daq_config,
    load_world,
    qt_app,
    write_config_file,
)
from tests.sim_main_window_support import wait_for_qt_condition  # noqa: E402
from tests.test_sim_hardware_command_dispatch import NoRunThread, Registry, StuckThread  # noqa: E402

LINE_13 = f"{BASE_DEVICE}/port0/line13"     # 配置 B 的 slm_enable 线（本机默认是 line0）
BASE_LINE_0 = f"{BASE_DEVICE}/port0/line0"
UNSYNCED_REASON = "DAQ 线位还没有同步到硬件控制，请点 Refresh 重试"


@contextlib.contextmanager
def async_world(root: Path, **kwargs):
    with load_world(root, **kwargs) as world:
        controller = attach_real_backend_controller(world)
        yield world, controller


def edit_line(window, role: str, new_line: str) -> None:
    """像用户一样改一条 DAQ 线位：往下拉框加一项并选中，触发 ``currentTextChanged``。"""
    combo = window.main_daq_line_combos[role]
    combo.addItem(new_line)
    combo.setCurrentText(new_line)


def wait_slot_empty(window, timeout: float = 8.0) -> None:
    assert wait_for_qt_condition(lambda: window._sim_hardware_command_thread is None, timeout)


def wait_writer_idle(window) -> None:
    writer = window._config_writer
    assert wait_for_qt_condition(lambda: not writer.busy and not writer.has_pending and not writer.paused)


def three_places(world, controller) -> dict:
    """下拉框、配置文件和 controller 三处的线位（设备名和 slm_enable 线）。"""
    window = world.window
    return {
        "ui": (window.ui.cmb_main_daq_device.currentText(), window.main_daq_line_combos["slm_enable_line"].currentText()),
        "config": (window.sim_app_config.daq.device_name, window.sim_app_config.daq.slm_enable_line),
        "disk": (world.disk()["daq"]["device_name"], world.disk()["daq"]["slm_enable_line"]),
        "controller": (controller.daq_config.device_name, controller.daq_config.slm_enable_line),
    }


class SyncBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def candidate_file(self, name: str = "candidate.json", *, device: str = CANDIDATE_DEVICE) -> str:
        config = candidate_config()
        config.daq = daq_config(device)
        return write_config_file(self.root / name, config)

    def spy_dispatch(self):
        """记下每次派发硬件命令的标题（照常派发）。"""
        titles = []
        original = SimMainWindow._start_sim_hardware_command

        def spy(owner, operation, on_success, on_error, title):
            titles.append(title)
            return original(owner, operation, on_success, on_error, title)

        patcher = mock.patch.object(SimMainWindow, "_start_sim_hardware_command", spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return titles

    def make_config_b_controller_a(self, world, controller) -> None:
        """Inject an old inconsistent state; busy UI edits no longer create it."""
        window = world.window
        changed = copy.copy(window.sim_app_config.daq)
        changed.slm_enable_line = LINE_13
        window.sim_app_config.daq = changed
        window._init_daq_module_from_config()
        SimMainWindow._submit_sim_config_snapshot(window)
        wait_writer_idle(window)
        self.assertEqual(window.sim_app_config.daq.slm_enable_line, LINE_13)
        self.assertEqual(controller.daq_config.slm_enable_line, BASE_LINE_0)


class LoadHardwareTests(SyncBase):
    def test_busy_daq_edit_never_updates_config_or_controller(self):
        with async_world(self.root) as (world, controller):
            window = world.window
            initial = window._config_writer.latest_version
            gate = threading.Event()
            busy_command(window, gate)
            try:
                edit_line(window, "slm_enable_line", LINE_13)
                self.assertEqual(window.main_daq_line_combos["slm_enable_line"].currentText(), BASE_LINE_0)
                self.assertEqual(window._config_writer.latest_version, initial)
                self.assertEqual(window.sim_app_config.daq, controller.daq_config)
            finally:
                gate.set()
                wait_slot_empty(window)

    def test_starting_controller_uses_the_machines_own_lines(self):
        with async_world(self.root) as (world, controller):
            self.assertEqual(controller.daq_config.device_name, BASE_DEVICE)
            self.assertIsNone(world.window._daq_output_block_reason())

    def test_delayed_command_locks_daq_controls_and_reverts_edits_then_all_three_agree(self):
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            window = world.window
            gate = Gate(controller, "apply_daq_config")
            self.addCleanup(gate.stop)
            world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            self.assertTrue(window._daq_waiting_for_load())
            # 等硬件结果：DAQ 控件不可用，写盘线程暂停。
            ui = window.ui
            for combo in window.main_daq_line_combos.values():
                self.assertFalse(combo.isEnabled())
            for widget in (ui.cmb_main_daq_device, ui.btn_main_daq_refresh, ui.btn_main_daq_test):
                self.assertFalse(widget.isEnabled())
            self.assertTrue(window._config_writer.paused)
            # 直接改线位和设备下拉框：被还原成配置里的值（Load 的候选）。
            edit_line(window, "slm_enable_line", f"{CANDIDATE_DEVICE}/port0/line13")
            self.assertEqual(window.main_daq_line_combos["slm_enable_line"].currentText(), f"{CANDIDATE_DEVICE}/port0/line0")
            ui.cmb_main_daq_device.addItem("Dev9")
            ui.cmb_main_daq_device.setCurrentText("Dev9")
            self.assertEqual(ui.cmb_main_daq_device.currentText(), CANDIDATE_DEVICE)
            self.assertEqual(window.sim_app_config.daq.slm_enable_line, f"{CANDIDATE_DEVICE}/port0/line0")
            # 另外：等硬件结果期间 Refresh 不枚举，DAQ 测试直接拒绝。
            window._refresh_main_daq_devices()
            window.on_main_daq_test_clicked()
            self.assertIsNone(window._main_daq_refresh_thread)
            self.assertIsNone(window._daq_test_thread)
            self.assertIn("还没有确定", window._daq_output_block_reason())
            gate.release()
            world.wait_idle()
            self.assertEqual(world.levels(), ["information"], world.messages)
            places = three_places(world, controller)
            expected = (CANDIDATE_DEVICE, f"{CANDIDATE_DEVICE}/port0/line0")
            self.assertEqual(set(places.values()), {expected}, places)
            # 控件放开了。
            for combo in window.main_daq_line_combos.values():
                self.assertTrue(combo.isEnabled())
            self.assertTrue(ui.btn_main_daq_test.isEnabled())
            self.assertFalse(window._config_writer.paused)

    def test_failed_command_leaves_all_three_at_the_original_lines(self):
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            window = world.window
            gate = Gate(controller, "apply_daq_config", fail="设备被占用")
            self.addCleanup(gate.stop)
            world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            gate.release()
            world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertIn("DAQ 线位没有应用成功", world.texts()[0])
            self.assertIn("已恢复为原线位", world.texts()[0])
            places = three_places(world, controller)
            expected = (BASE_DEVICE, BASE_LINE_0)
            self.assertEqual(set(places.values()), {expected}, places)
            self.assertIsNone(window._daq_output_block_reason())
            self.assertFalse(window._config_writer.paused)

    def test_edit_in_the_gap_between_result_and_thread_finish_is_reverted(self):
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            window = world.window
            held = []
            window._on_sim_hardware_command_thread_finished = lambda thread: held.append(thread)
            world.load(path)
            session_done = lambda: getattr(window._load_session, "result_done", False)  # noqa: E731
            self.assertTrue(wait_for_qt_condition(lambda: session_done() and bool(held)))
            # 结果已回来，线程引用还没清空：改线位被还原，不写配置、不派发。
            self.assertIsNotNone(window._sim_hardware_command_thread)
            self.assertTrue(window._daq_waiting_for_load())
            edit_line(window, "slm_enable_line", f"{CANDIDATE_DEVICE}/port0/line13")
            self.assertEqual(window.main_daq_line_combos["slm_enable_line"].currentText(), f"{CANDIDATE_DEVICE}/port0/line0")
            self.assertEqual(window.sim_app_config.daq.slm_enable_line, f"{CANDIDATE_DEVICE}/port0/line0")
            self.assertEqual(controller.daq_config.slm_enable_line, f"{CANDIDATE_DEVICE}/port0/line0")
            # 放行线程结束：Load 收尾；之后再改，正常生效、三处一致。
            del window.__dict__["_on_sim_hardware_command_thread_finished"]
            SimMainWindow._on_sim_hardware_command_thread_finished(window, held[0])
            world.wait_idle()
            self.assertFalse(window._daq_waiting_for_load())
            line13 = f"{CANDIDATE_DEVICE}/port0/line13"
            edit_line(window, "slm_enable_line", line13)
            wait_slot_empty(window)
            wait_writer_idle(window)
            places = three_places(world, controller)
            self.assertEqual(set(places.values()), {(CANDIDATE_DEVICE, line13)}, places)

    def test_snapshots_submitted_while_waiting_never_reach_the_disk_before_the_final_one(self):
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            window = world.window
            gate = Gate(controller, "apply_daq_config")
            self.addCleanup(gate.stop)
            world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            # 扫描调高编号、改 Recon 参数：都提交快照，只排着不写。
            window.sim_save_next_number = 77
            SimMainWindow._submit_sim_config_snapshot(window)
            window.ui.spb_main_recon_wiener.setValue(0.55)
            wait_for_qt_condition(lambda: False, 0.3)
            self.assertTrue(window._config_writer.paused)
            self.assertEqual(world.writes, [], "暂停期间不该落盘")
            gate.release()
            world.wait_idle()
            wait_writer_idle(window)
            self.assertTrue(world.writes)
            self.assertEqual({item["device"] for item in world.writes}, {CANDIDATE_DEVICE})
            self.assertGreaterEqual(world.disk()["save"]["next_number"], 77)
            self.assertAlmostEqual(world.disk()["reconstruction"]["wiener"], 0.55)

    def test_dispatch_refused_finishes_the_load_and_the_next_load_works(self):
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            window = world.window
            with mock.patch.object(SimMainWindow, "_start_sim_hardware_command", return_value=False):
                world.load(path)
                world.wait_idle()
            self.assertFalse(window._config_writer.paused)
            self.assertEqual(window.sim_app_config.daq.device_name, BASE_DEVICE)
            self.assertEqual(controller.daq_config.device_name, BASE_DEVICE)
            self.assertEqual(world.disk_device(), BASE_DEVICE)
            self.assertEqual(world.levels(), ["warning"], world.messages)
            world.load(path)
            world.wait_idle()
            self.assertEqual(world.levels()[-1], "information")
            self.assertEqual(set(three_places(world, controller).values()), {(CANDIDATE_DEVICE, f"{CANDIDATE_DEVICE}/port0/line0")})

    def test_dispatch_error_report_reads_as_whole_sentences(self):
        # 派发硬件命令时抛异常：提示里每条问题自带句号，开头说明“有问题”而不是单说“已加载。”。
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            with mock.patch.object(SimMainWindow, "_start_sim_hardware_command", side_effect=RuntimeError("dispatch boom")):
                world.load(path)
                world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertEqual(
                world.texts()[0],
                "已加载，但有问题：硬件命令没有完成：派发硬件命令时出错：dispatch boom。"
                "DAQ 线位没有应用成功，已恢复为原线位。配置文件已写入。",
            )

    def test_second_load_and_save_are_refused_while_the_command_is_pending(self):
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            gate = Gate(controller, "apply_daq_config")
            self.addCleanup(gate.stop)
            world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            world.load(path)
            world.save(self.root / "export.json")
            self.assertEqual(sum("还没有完成" in text for text in world.texts()), 2, world.messages)
            gate.release()
            world.wait_idle()
            self.assertFalse((self.root / "export.json").exists())


class MismatchedControllerTests(SyncBase):
    """配置 B、controller A 早已不一致时 Load 候选 A，而命令线程没能启动。"""

    def candidate_a(self) -> str:
        return self.candidate_file(device=BASE_DEVICE)   # 候选的线位 = controller 现在用的 A

    @contextlib.contextmanager
    def thread_plan(self, kinds):
        registry = Registry()
        plan = list(kinds)

        def create(parent):
            kind = plan.pop(0) if plan else None
            return runtime.QThread(parent) if kind is None else kind(parent, registry)

        with mock.patch.object(runtime, "_create_sim_hardware_command_thread", create), \
                mock.patch.object(runtime, "_SIM_HARDWARE_COMMAND_START_TIMEOUT_MS", 50):
            try:
                yield registry
            finally:
                pass

    def release_retained(self, window):
        for entry in list(getattr(window, "_sim_hardware_command_retained", [])):
            thread, worker = entry[0], entry[1]
            if not sip.isdeleted(thread):
                if getattr(thread, "stuck", False):
                    thread.stuck = False
                thread.quit()
                thread.wait(1000)
                sip.delete(thread)
            if worker is not None and not sip.isdeleted(worker):
                worker.moveToThread(runtime.QThread.currentThread())
                sip.delete(worker)
        if hasattr(window, "_sim_hardware_command_retained"):
            window._sim_hardware_command_retained.clear()

    def assert_resynced_to_b(self, world, controller):
        window = world.window
        self.assertEqual(window.sim_app_config.daq.slm_enable_line, LINE_13)
        self.assertEqual(world.disk()["daq"]["slm_enable_line"], LINE_13)
        self.assertEqual(controller.daq_config.slm_enable_line, LINE_13)
        self.assertEqual(window.main_daq_line_combos["slm_enable_line"].currentText(), LINE_13)
        self.assertIsNone(window._daq_output_block_reason())

    def test_control_group_command_runs_normally_and_all_three_are_a(self):
        path = self.candidate_a()
        with async_world(self.root) as (world, controller):
            self.make_config_b_controller_a(world, controller)
            titles = self.spy_dispatch()
            world.load(path)
            world.wait_idle()
            self.assertEqual(titles, ["load hardware configuration"])
            places = three_places(world, controller)
            self.assertEqual(set(places.values()), {(BASE_DEVICE, BASE_LINE_0)}, places)

    def test_each_kind_of_launch_failure_keeps_config_b_and_resyncs_the_controller(self):
        path = self.candidate_a()
        for label in ("登记引用之后抛错", "start() 后线程不在运行", "线程标为运行却一直不执行"):
            with self.subTest(label), TemporaryDirectory() as directory:
                self.root = Path(directory)
                path = self.candidate_a()
                with async_world(self.root) as (world, controller):
                    window = world.window
                    self.make_config_b_controller_a(world, controller)
                    titles = self.spy_dispatch_once()
                    if label == "登记引用之后抛错":
                        armed = {"on": True}
                        original = window.update_sim_slm_controls

                        def controls():
                            if armed["on"] and window._sim_hardware_command_thread is not None:
                                armed["on"] = False
                                raise RuntimeError("controls boom")
                            return original()

                        window.update_sim_slm_controls = controls
                        plan = []
                    elif label == "start() 后线程不在运行":
                        plan = [NoRunThread]
                    else:
                        plan = [StuckThread]
                    with self.thread_plan(plan):
                        world.load(path)
                        world.wait_idle()
                        wait_slot_empty(window)
                    self.assertEqual(titles(), ["load hardware configuration", "DAQ resync"], label)
                    self.assert_resynced_to_b(world, controller)
                    self.assertFalse(window._config_writer.paused)
                    self.assertIn("没有应用成功", world.texts()[-1])
                    self.release_retained(window)

    def spy_dispatch_once(self):
        titles = []
        original = SimMainWindow._start_sim_hardware_command

        def spy(owner, operation, on_success, on_error, title):
            titles.append(title)
            return original(owner, operation, on_success, on_error, title)

        patcher = mock.patch.object(SimMainWindow, "_start_sim_hardware_command", spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return lambda: list(titles)

    def test_resync_failure_enters_unsynced_state_and_refresh_recovers(self):
        path = self.candidate_a()
        with async_world(self.root) as (world, controller):
            window = world.window
            self.make_config_b_controller_a(world, controller)
            with self.thread_plan([NoRunThread, NoRunThread]):
                world.load(path)
                world.wait_idle()
                wait_slot_empty(window)
            # 配置和磁盘是 B，controller 还是 A，进入“DAQ 未同步”。
            self.assertEqual(window.sim_app_config.daq.slm_enable_line, LINE_13)
            self.assertEqual(world.disk()["daq"]["slm_enable_line"], LINE_13)
            self.assertEqual(controller.daq_config.slm_enable_line, BASE_LINE_0)
            self.assertEqual(window._daq_output_block_reason(), UNSYNCED_REASON)
            self.assertIn("还没有同步到硬件控制", world.texts()[-1])
            # 点 Refresh：把配置线位同步给 controller，成功后恢复。
            window.ui.btn_main_daq_refresh.click()
            self.assertTrue(wait_for_qt_condition(lambda: window._daq_output_block_reason() is None))
            wait_slot_empty(window)
            self.assert_resynced_to_b(world, controller)
            self.assertTrue(window.ui.btn_main_daq_test.isEnabled())

    def test_a_later_good_load_clears_the_controller_unsynced_state(self):
        # 配置 B、controller A，Load 候选 A 且补同步也失败 → “DAQ 未同步”；再正常 Load 一份 Dev3：
        # 这次命令成功，controller、配置、界面都是 Dev3，状态必须清掉（不能还要用户去点 Refresh）。
        path_a = self.candidate_a()
        path_dev3 = self.candidate_file("dev3.json")
        with async_world(self.root) as (world, controller):
            window = world.window
            self.make_config_b_controller_a(world, controller)
            with self.thread_plan([NoRunThread, NoRunThread]):
                world.load(path_a)
                world.wait_idle()
                wait_slot_empty(window)
            self.assertEqual(window._daq_output_block_reason(), UNSYNCED_REASON)
            world.messages.clear()
            world.load(path_dev3)
            world.wait_idle()
            wait_slot_empty(window)
            self.assertEqual(world.levels(), ["information"], world.messages)
            self.assertNotIn("还没有同步", world.texts()[0])
            places = three_places(world, controller)
            self.assertEqual(set(places.values()), {(CANDIDATE_DEVICE, f"{CANDIDATE_DEVICE}/port0/line0")}, places)
            self.assertIs(window._daq_controller_desynced, False)
            self.assertIsNone(window._daq_output_block_reason())
            self.assertTrue(window.ui.btn_main_daq_test.isEnabled())
            for combo in window.main_daq_line_combos.values():
                self.assertTrue(combo.isEnabled())

    def test_each_kind_of_launch_failure_of_the_resync_itself_enters_the_unsynced_state(self):
        # 补同步自己的命令线程也没能启动（三种）：进入“DAQ 未同步”，引用清空，之后能再次 Load 并清掉状态。
        for label in ("登记引用之后抛错", "start() 后线程不在运行", "线程标为运行却一直不执行"):
            with self.subTest(label), TemporaryDirectory() as directory:
                self.root = Path(directory)
                path_a = self.candidate_a()
                path_dev3 = self.candidate_file("dev3.json")
                with async_world(self.root) as (world, controller):
                    window = world.window
                    self.make_config_b_controller_a(world, controller)
                    current = {"title": None}
                    original_start = SimMainWindow._start_sim_hardware_command

                    def spy(owner, operation, on_success, on_error, title, _current=current):
                        _current["title"] = title
                        return original_start(owner, operation, on_success, on_error, title)

                    if label == "登记引用之后抛错":
                        armed = {"on": True}
                        original_controls = window.update_sim_slm_controls

                        def controls():
                            if (armed["on"] and current["title"] == "DAQ resync"
                                    and window._sim_hardware_command_thread is not None):
                                armed["on"] = False
                                raise RuntimeError("controls boom")
                            return original_controls()

                        window.update_sim_slm_controls = controls
                        plan = [NoRunThread]
                    elif label == "start() 后线程不在运行":
                        plan = [NoRunThread, NoRunThread]
                    else:
                        plan = [NoRunThread, StuckThread]
                    with mock.patch.object(SimMainWindow, "_start_sim_hardware_command", spy), self.thread_plan(plan):
                        world.load(path_a)
                        world.wait_idle()
                        wait_slot_empty(window)
                    self.assertEqual(current["title"], "DAQ resync", label)
                    self.assertEqual(window._daq_output_block_reason(), UNSYNCED_REASON, label)
                    self.assertIs(window._daq_controller_desynced, True, label)
                    self.assertIs(window._daq_resync_inflight, False, label)
                    self.assertIsNone(window._daq_resync_pending, label)
                    self.assertIsNone(window._daq_resync_thread, label)
                    self.assertIsNone(window._sim_hardware_command_thread, label)
                    self.assertFalse(window._daq_resync_in_progress(), label)
                    self.assertFalse(window._config_writer.paused, label)
                    self.assertEqual(window.sim_app_config.daq.slm_enable_line, LINE_13, label)
                    self.assertEqual(controller.daq_config.slm_enable_line, BASE_LINE_0, label)
                    self.assertIn("还没有同步到硬件控制", world.texts()[-1], label)
                    # 之后能再次 Load：这次命令成功，状态清掉。
                    self.release_retained(window)
                    world.messages.clear()
                    world.load(path_dev3)
                    world.wait_idle()
                    wait_slot_empty(window)
                    self.assertEqual(world.levels(), ["information"], (label, world.messages))
                    self.assertIsNone(window._daq_output_block_reason(), label)
                    places = three_places(world, controller)
                    self.assertEqual(
                        set(places.values()), {(CANDIDATE_DEVICE, f"{CANDIDATE_DEVICE}/port0/line0")}, (label, places),
                    )

    def test_resync_is_dispatched_right_away_when_the_first_command_never_took_the_slot(self):
        # 首条 Load 命令派发前抛异常、或被拒绝而槽位空着：登记补同步后当场派发一次，完成后 Load 结束、写盘恢复。
        for label in ("派发前抛异常", "被拒绝但槽位空着"):
            with self.subTest(label), TemporaryDirectory() as directory:
                self.root = Path(directory)
                path_a = self.candidate_a()
                with async_world(self.root) as (world, controller):
                    window = world.window
                    self.make_config_b_controller_a(world, controller)
                    titles = []
                    original_start = SimMainWindow._start_sim_hardware_command

                    def wrapper(owner, operation, on_success, on_error, title, _label=label):
                        titles.append(title)
                        if len(titles) == 1:
                            if _label == "派发前抛异常":
                                raise RuntimeError("dispatch boom")
                            return False
                        return original_start(owner, operation, on_success, on_error, title)

                    with mock.patch.object(SimMainWindow, "_start_sim_hardware_command", wrapper):
                        world.load(path_a)
                        world.wait_idle()
                        wait_slot_empty(window)
                    self.assertEqual(titles, ["load hardware configuration", "DAQ resync"], label)
                    self.assert_resynced_to_b(world, controller)
                    self.assertFalse(window._config_writer.paused, label)
                    self.assertTrue(world.idle(), label)
                    self.assertEqual(world.levels(), ["warning"], (label, world.messages))
                    self.assertIn("没有应用成功", world.texts()[0], label)
                    self.assertNotIn("还没有同步", world.texts()[0], label)

    def test_resync_waits_for_the_occupying_command_and_is_dispatched_once_after_it_ends(self):
        # 首条 Load 命令被拒绝是因为槽位被别的命令占着：补同步等那条命令结束之后再派发一次。
        path_a = self.candidate_a()
        with async_world(self.root) as (world, controller):
            window = world.window
            self.make_config_b_controller_a(world, controller)
            titles = []
            gate = threading.Event()
            self.addCleanup(gate.set)
            original_start = SimMainWindow._start_sim_hardware_command

            def wrapper(owner, operation, on_success, on_error, title):
                titles.append(title)
                if len(titles) == 1:
                    # 这一刻槽位被别的命令占住（不经过本包装，不计入 titles），本次派发被拒绝。
                    assert original_start(owner, lambda: gate.wait(10), lambda _r: None, lambda _m: None, "占位命令") is True
                    return False
                return original_start(owner, operation, on_success, on_error, title)

            with mock.patch.object(SimMainWindow, "_start_sim_hardware_command", wrapper):
                world.load(path_a)
                # 槽位还被占着：补同步已登记但没派发，Load 还没结束。
                self.assertIsInstance(window._daq_resync_pending, dict)
                self.assertEqual(titles, ["load hardware configuration"])
                self.assertFalse(world.idle())
                wait_for_qt_condition(lambda: False, 0.2)
                self.assertEqual(titles, ["load hardware configuration"], "占着槽位时不能派发")
                gate.set()
                world.wait_idle()
                wait_slot_empty(window)
            self.assertEqual(titles, ["load hardware configuration", "DAQ resync"])
            self.assert_resynced_to_b(world, controller)
            self.assertFalse(window._config_writer.paused)
            self.assertEqual(world.levels(), ["warning"], world.messages)

    def test_unsynced_state_blocks_every_output_entry_that_checks_the_reason(self):
        path = self.candidate_a()
        with async_world(self.root) as (world, controller):
            window = world.window
            self.make_config_b_controller_a(world, controller)
            with self.thread_plan([NoRunThread, NoRunThread]):
                world.load(path)
                world.wait_idle()
                wait_slot_empty(window)
            self.assertEqual(window._daq_output_block_reason(), UNSYNCED_REASON)
            # 点 Refresh 但同步命令也失败：仍是“DAQ 未同步”。
            with self.thread_plan([NoRunThread]):
                window.ui.btn_main_daq_refresh.click()
                wait_slot_empty(window)
                wait_for_qt_condition(lambda: False, 0.2)
            self.assertEqual(window._daq_output_block_reason(), UNSYNCED_REASON)
            self.assertEqual(controller.daq_config.slm_enable_line, BASE_LINE_0)
            window.ui.btn_main_daq_refresh.click()
            self.assertTrue(wait_for_qt_condition(lambda: window._daq_output_block_reason() is None))

    def test_resync_is_not_dispatched_in_the_result_callback_but_exactly_once_after_the_thread_clears(self):
        path = self.candidate_a()
        with async_world(self.root) as (world, controller):
            window = world.window
            self.make_config_b_controller_a(world, controller)
            titles = self.spy_dispatch_once()
            gate = Gate(controller, "apply_daq_config", fail="设备被占用")
            self.addCleanup(gate.stop)
            held = []
            window._on_sim_hardware_command_thread_finished = lambda thread: held.append(thread)
            world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            gate.release()
            self.assertTrue(wait_for_qt_condition(lambda: bool(held) and window._load_session.result_done))
            # 结果回调已处理、补同步已登记，但线程引用还没清空：不派发。
            self.assertIsInstance(window._daq_resync_pending, dict)
            self.assertEqual(titles(), ["load hardware configuration"])
            gate.stop()
            del window.__dict__["_on_sim_hardware_command_thread_finished"]
            SimMainWindow._on_sim_hardware_command_thread_finished(window, held[0])
            world.wait_idle()
            wait_slot_empty(window)
            self.assertEqual(titles(), ["load hardware configuration", "DAQ resync"])
            self.assert_resynced_to_b(world, controller)

    def test_closing_with_a_pending_resync_drops_it_and_keeps_the_confirmed_lines(self):
        path = self.candidate_a()
        with async_world(self.root) as (world, controller):
            window = world.window
            self.make_config_b_controller_a(world, controller)
            titles = self.spy_dispatch_once()
            gate = Gate(controller, "apply_daq_config", fail="设备被占用")
            self.addCleanup(gate.stop)
            held = []
            window._on_sim_hardware_command_thread_finished = lambda thread: held.append(thread)
            world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            gate.release()
            self.assertTrue(wait_for_qt_condition(lambda: bool(held) and window._load_session.result_done))
            self.assertIsInstance(window._daq_resync_pending, dict)
            window._sim_stage_position_closing = True
            try:
                gate.stop()
                del window.__dict__["_on_sim_hardware_command_thread_finished"]
                SimMainWindow._on_sim_hardware_command_thread_finished(window, held[0])
                wait_for_qt_condition(lambda: False, 0.2)
                self.assertEqual(titles(), ["load hardware configuration"])
                self.assertIsNone(window._daq_resync_pending)
                self.assertEqual(window.sim_app_config.daq.slm_enable_line, LINE_13)
                self.assertEqual(world.messages, [], "关窗期间不弹提示")
            finally:
                window._sim_stage_position_closing = False


class NoControllerAndResultErrorTests(SyncBase):
    def test_without_a_controller_the_candidate_lines_count_as_confirmed(self):
        path = self.candidate_file()
        with load_world(self.root) as world:
            window = world.window
            old = window.sim_acquisition_controller
            window.sim_acquisition_controller = None
            window.sim_runtime_backend_signature = None
            old.shutdown(wait=False)
            locked = []
            original = SimMainWindow._load_lock_controls

            def spy(owner, session):
                locked.append(True)
                return original(owner, session)

            with mock.patch.object(SimMainWindow, "_load_lock_controls", spy):
                world.load(path)
                world.wait_idle()
            self.assertEqual(locked, [], "没有 controller 时不进“等硬件结果”状态")
            self.assertEqual(world.levels(), ["information"], world.messages)
            self.assertEqual(window.sim_app_config.daq.device_name, CANDIDATE_DEVICE)
            self.assertEqual(window.ui.cmb_main_daq_device.currentText(), CANDIDATE_DEVICE)
            self.assertEqual(world.disk_device(), CANDIDATE_DEVICE)
            self.assertIsNone(window._daq_output_block_reason())
            # 之后建 controller 时拿配置里的线位。
            window.ensure_sim_runtime()
            self.assertTrue(wait_for_qt_condition(lambda: window.sim_acquisition_controller is not None))
            self.assertEqual(window.sim_acquisition_controller.daq_config.device_name, CANDIDATE_DEVICE)

    def test_a_new_controller_that_rejects_the_configured_lines_enters_the_unsynced_state(self):
        # 新建 controller 时赋配置线位失败：只打印会让它停在默认线位却没人知道；要进“DAQ 未同步”，Refresh 可重试。
        with load_world(self.root) as world:
            window = world.window
            old = window.sim_acquisition_controller
            window.sim_acquisition_controller = None
            window.sim_runtime_backend_signature = None
            old.shutdown(wait=False)
            with mock.patch.object(type(old), "apply_daq_config", side_effect=ValueError("线位冲突")):
                window.ensure_sim_runtime()
                self.assertTrue(wait_for_qt_condition(lambda: window.sim_acquisition_controller is not None))
            self.assertEqual(window._daq_output_block_reason(), UNSYNCED_REASON)
            self.assertIn("线位冲突", window.ui.lbl_main_daq_status.text())
            # Refresh 是重试入口：把配置线位同步给 controller，成功后恢复。
            window.ui.btn_main_daq_refresh.click()
            self.assertTrue(wait_for_qt_condition(lambda: window._daq_output_block_reason() is None))
            self.assertEqual(window.sim_acquisition_controller.daq_config.device_name, BASE_DEVICE)

    def test_a_new_controller_that_takes_the_configured_lines_clears_a_stale_unsynced_flag(self):
        with load_world(self.root) as world:
            window = world.window
            window._daq_controller_desynced = True
            controller = mock.Mock()
            SimMainWindow._apply_configured_daq_to_new_controller(window, controller)
            controller.apply_daq_config.assert_called_once_with(window.sim_app_config.daq)
            self.assertIs(window._daq_controller_desynced, False)
            self.assertIsNone(window._daq_output_block_reason())

    def test_result_handling_exception_still_corrects_and_finishes_the_load(self):
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            window = world.window
            with mock.patch.object(SimMainWindow, "_load_process_result", side_effect=RuntimeError("结果处理 bug")):
                world.load(path)
                world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertIn("结果处理 bug", world.texts()[0])
            # 赋值已经成功，controller 在用候选：按候选算。
            places = three_places(world, controller)
            self.assertEqual(set(places.values()), {(CANDIDATE_DEVICE, f"{CANDIDATE_DEVICE}/port0/line0")}, places)
            self.assertFalse(window._config_writer.paused)

    def test_controller_replaced_after_dispatch_is_resynced_to_the_original_lines(self):
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            window = world.window
            gate = Gate(controller, "apply_daq_config")
            self.addCleanup(gate.stop)
            world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            gate.release()
            # 结果回来之前，窗口里的 controller 被换成了另一个（重建）：候选不算已确认，按 Load 之前的线位补同步。
            replacement = type(controller)(controller.backend if hasattr(controller, "backend") else window.sim_app_config.backend)
            try:
                replacement.apply_daq_config(daq_config("Dev7"))
                window.sim_acquisition_controller = replacement
                world.wait_idle()
                self.assertEqual(window.sim_app_config.daq.device_name, BASE_DEVICE)
                self.assertEqual(world.disk_device(), BASE_DEVICE)
                wait_slot_empty(window)
                self.assertEqual(replacement.daq_config.device_name, BASE_DEVICE)
            finally:
                window.sim_acquisition_controller = controller
                replacement.shutdown(wait=False)


class RefillFailureTests(SyncBase):
    def test_refill_failure_at_the_end_keeps_the_test_disabled_and_refresh_recovers(self):
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            window = world.window
            original = SimMainWindow._init_daq_module_from_config
            calls = {"n": 0}

            def init(owner=None):
                calls["n"] += 1
                if calls["n"] == 2:     # 第 1 次是 Load 回填 SIM 部分，第 2 次是收尾的校正刷新
                    raise RuntimeError("刷新 DAQ 控件出错")
                return original(window)

            window._init_daq_module_from_config = init
            titles = self.spy_dispatch()
            world.load(path)
            world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertIn("DAQ 控件没有同步成功", world.texts()[0])
            self.assertTrue(window._daq_controls_unsynced)
            ui = window.ui
            self.assertFalse(ui.btn_main_daq_test.isEnabled())
            self.assertFalse(ui.cmb_main_daq_device.isEnabled())
            self.assertTrue(ui.btn_main_daq_refresh.isEnabled())
            # DAQ 测试不派发。
            before = len(titles)
            window.on_main_daq_test_clicked()
            self.assertIsNone(window._daq_test_thread)
            self.assertEqual(len(titles), before)
            # 改线位、改设备下拉框都被还原。
            edit_line(window, "slm_enable_line", f"{CANDIDATE_DEVICE}/port0/line14")
            self.assertEqual(window.main_daq_line_combos["slm_enable_line"].currentText(), f"{CANDIDATE_DEVICE}/port0/line0")
            ui.cmb_main_daq_device.addItem("Dev9")
            ui.cmb_main_daq_device.setCurrentText("Dev9")
            self.assertEqual(ui.cmb_main_daq_device.currentText(), CANDIDATE_DEVICE)
            self.assertEqual(len(titles), before, "还原时不能发硬件命令")
            # 点 Refresh：下拉框与配置一致，DAQ 测试恢复可用。
            ui.btn_main_daq_refresh.click()
            self.assertFalse(window._daq_controls_unsynced)
            self.assertEqual(ui.cmb_main_daq_device.currentText(), window.sim_app_config.daq.device_name)
            self.assertTrue(ui.btn_main_daq_test.isEnabled())
            self.assertTrue(ui.cmb_main_daq_device.isEnabled())
            for combo in window.main_daq_line_combos.values():
                self.assertTrue(combo.isEnabled())

    def test_a_later_good_load_clears_the_controls_unsynced_state(self):
        # 第一次 Load 收尾刷新 DAQ 控件出错 → “DAQ 控件未同步”；第二次 Load 刷新成功，状态清掉、控件放开。
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            window = world.window
            original = SimMainWindow._init_daq_module_from_config
            calls = {"n": 0}

            def init(owner=None):
                calls["n"] += 1
                if calls["n"] == 2:
                    raise RuntimeError("刷新 DAQ 控件出错")
                return original(window)

            window._init_daq_module_from_config = init
            world.load(path)
            world.wait_idle()
            self.assertTrue(window._daq_controls_unsynced)
            self.assertFalse(window.ui.btn_main_daq_test.isEnabled())
            world.messages.clear()
            other = self.candidate_file("other.json", device="Dev4")
            world.load(other)
            world.wait_idle()
            wait_slot_empty(window)
            self.assertEqual(world.levels(), ["information"], world.messages)
            self.assertNotIn("DAQ 控件没有同步成功", world.texts()[0])
            self.assertIs(window._daq_controls_unsynced, False)
            self.assertIsNone(window._daq_output_block_reason())
            ui = window.ui
            self.assertEqual(ui.cmb_main_daq_device.currentText(), "Dev4")
            self.assertTrue(ui.btn_main_daq_test.isEnabled())
            self.assertTrue(ui.cmb_main_daq_device.isEnabled())
            for combo in window.main_daq_line_combos.values():
                self.assertTrue(combo.isEnabled())
            self.assertNotIn("没有同步成功", ui.lbl_main_daq_status.text())


class ResyncRefilledFlagTests(SyncBase):
    def test_a_failed_resync_recomputes_the_test_button_after_an_edit_was_reverted_during_it(self):
        """补同步在途时改线位被还原（重填把测试按钮当“已锁住”禁用），随后补同步失败：

        Refresh 的“做完就退出”此时没有登记，只有 ``_daq_resync_refilled`` 能让测试按钮按当前状态重算。
        按 ``_refresh_main_daq_test_targets`` 的条件：只有“控件未同步 / 等 Load / 补同步在途”会锁住按钮，
        controller 未同步（补同步失败）本身不锁，所以失败后测试按钮应当可用。
        """
        with async_world(self.root) as (world, controller):
            window = world.window
            ui = window.ui
            self.make_config_b_controller_a(world, controller)
            self.assertTrue(ui.btn_main_daq_test.isEnabled())
            gate = Gate(controller, "apply_daq_config", fail="设备被占用")
            self.addCleanup(gate.stop)
            SimMainWindow._register_daq_resync(window, window.sim_app_config.daq)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            self.assertTrue(SimMainWindow._daq_resync_in_progress(window))
            # 在途时改线位：被还原回配置，测试按钮因“已锁住”被禁用。
            edit_line(window, "slm_enable_line", f"{BASE_DEVICE}/port0/line14")
            self.assertEqual(window.main_daq_line_combos["slm_enable_line"].currentText(), LINE_13)
            self.assertFalse(ui.btn_main_daq_test.isEnabled())
            self.assertIsNot(getattr(window, "_daq_resync_exit_when_done", False), True, "这个场景没有 Refresh 的“做完就退出”")
            gate.release()
            wait_slot_empty(window)
            self.assertTrue(wait_for_qt_condition(lambda: window._daq_controller_desynced is True))
            self.assertFalse(SimMainWindow._daq_resync_in_progress(window))
            self.assertTrue(ui.btn_main_daq_test.isEnabled(), "补同步失败后按钮应按当前状态重算")


class SettleForCloseTests(SyncBase):
    def test_settle_with_a_pending_command_keeps_the_confirmed_lines_and_does_not_resume_the_writer(self):
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            window = world.window
            gate = Gate(controller, "apply_daq_config")
            self.addCleanup(gate.stop)
            titles = self.spy_dispatch()
            world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            self.assertEqual(window.sim_app_config.daq.device_name, CANDIDATE_DEVICE)   # 等结果期间配置里是候选
            window._daq_resync_pending = {"daq": daq_config("Dev8")}                  # 还没派发的补同步
            SimMainWindow._settle_load_for_close(window)
            self.assertEqual(window.sim_app_config.daq.device_name, BASE_DEVICE)
            self.assertEqual(window.ui.cmb_main_daq_device.currentText(), BASE_DEVICE)
            self.assertIsNone(window._daq_resync_pending)
            self.assertTrue(window._config_writer.paused, "不由它恢复写盘线程")
            self.assertIsNone(window._load_session)
            self.assertIsNone(window._settings_op)
            self.assertEqual(world.messages, [])
            self.assertEqual(titles, ["load hardware configuration"])
            # 命令晚些才回来：迟到的结果不再处理。
            gate.release()
            wait_slot_empty(window)
            self.assertEqual(world.messages, [])
            self.assertEqual(window.sim_app_config.daq.device_name, BASE_DEVICE)
            self.assertTrue(window._config_writer.paused)
            # 关窗流程（C4）先提交最终快照、再恢复写盘：磁盘上从没出现过候选线位。
            window._config_writer.resume()
            wait_writer_idle(window)
        self.assertEqual({item["device"] for item in world.writes}, {BASE_DEVICE})
        self.assertEqual(json_device(world.config_path), BASE_DEVICE)

    def test_settle_without_a_load_does_nothing(self):
        with async_world(self.root) as (world, _controller):
            window = world.window
            SimMainWindow._settle_load_for_close(window)
            self.assertFalse(window._config_writer.paused)
            self.assertEqual(world.messages, [])

    def test_settle_swallows_a_refill_error(self):
        path = self.candidate_file()
        with async_world(self.root) as (world, controller):
            window = world.window
            gate = Gate(controller, "apply_daq_config")
            self.addCleanup(gate.stop)
            world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            window._init_daq_module_from_config = mock.Mock(side_effect=RuntimeError("刷新出错"))
            SimMainWindow._settle_load_for_close(window)
            self.assertEqual(window.sim_app_config.daq.device_name, BASE_DEVICE)
            del window.__dict__["_init_daq_module_from_config"]
            gate.release()
            wait_slot_empty(window)
            window._config_writer.resume()


def json_device(path: str) -> str:
    import json

    return json.loads(Path(path).read_text(encoding="utf-8"))["daq"]["device_name"]


class ClosingEntryTests(SyncBase):
    """关窗开始后：DAQ 测试、Refresh、设备刷新、Save/Load 都不启动新 worker、不发硬件命令。"""

    def test_entries_do_nothing_after_closing_starts(self):
        with async_world(self.root) as (world, controller):
            window = world.window
            titles = self.spy_dispatch()
            window._sim_stage_position_closing = True
            try:
                window.on_main_daq_test_clicked()
                window.ui.btn_main_daq_refresh.click()
                self.assertFalse(window._start_main_daq_refresh(lambda: [], lambda _r: None))
                window._refresh_main_daq_devices()
                window._refresh_main_daq_lines()
                window.btn_sCMOS_refresh_function()
                self.assertFalse(SimMainWindow._start_sim_device_refresh(window, "camera", lambda: []))
                world.load(self.candidate_file())
                world.save(self.root / "export.json")
                # DAQ 改值：从配置重填后返回，不派发命令、不写配置。
                version = window._config_writer.latest_version
                edit_line(window, "slm_enable_line", f"{BASE_DEVICE}/port0/line13")
                self.assertEqual(window.main_daq_line_combos["slm_enable_line"].currentText(), BASE_LINE_0)
                self.assertEqual(window._config_writer.latest_version, version)
            finally:
                window._sim_stage_position_closing = False
            self.assertEqual(titles, [])
            self.assertIsNone(window._daq_test_thread)
            self.assertIsNone(window._main_daq_refresh_thread)
            self.assertIsNone(window._sim_device_refresh_thread)
            self.assertEqual(world.asked, [], "关窗后不弹选文件对话框")
            self.assertEqual(world.messages, [])


if __name__ == "__main__":
    unittest.main()
