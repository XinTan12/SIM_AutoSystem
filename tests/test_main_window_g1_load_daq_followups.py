"""第二步审查后的补丁（G1）：Load 最终快照没交上、Refresh 补同步与配置不一致、``_load_abort`` 收尾、Save 锁内查身份。

作用：
    - Load 等硬件结果期间别处排进一份带候选线位的快照，硬件应用失败后最终快照生成抛错（或写盘线程已停止、
      提交返回 None）：排着的候选快照被丢掉，写盘线程恢复后没有写出候选线位，提示说明没有写盘；关窗时
      提交返回 None 同理；
    - controller 未同步时点 Refresh：补同步在途期间改线位和设备下拉框被还原（不写配置、不派发），补同步
      成功且三处一致才解除；补同步在途期间配置被别处直接改掉：成功回调不解除，而是用当前配置再同步一次；
    - ``_load_abort`` 登记了补同步：补同步做完、命令线程引用清空前不放开控件、不恢复写盘，做完后正常收尾；
    - Save 导出：另一个程序可能在“读目标身份”和“写文件”之间写入，所以读身份发生在拿到互斥量之后。

维护要点：
    - 真实后端路径的窗口、闸、占位命令等工具在 ``tests/load_save_support.py``；本文件在 ``tests/`` 根目录，
      不导入系统专用代码。
"""

from __future__ import annotations

import contextlib
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import sim_control.main_window.settings as settings_module  # noqa: E402
from sim_control.main_window import SimMainWindow  # noqa: E402
from tests.load_save_support import (  # noqa: E402
    BASE_DEVICE,
    CANDIDATE_DEVICE,
    Gate,
    attach_real_backend_controller,
    candidate_config,
    daq_config,
    load_world,
    qt_app,
    write_config_file,
)
from tests.sim_main_window_support import wait_for_qt_condition  # noqa: E402
from tests.main_window_close_support import FakeLed  # noqa: E402

BASE_LINE_0 = f"{BASE_DEVICE}/port0/line0"
LINE_13 = f"{BASE_DEVICE}/port0/line13"
LINE_7 = f"{BASE_DEVICE}/port0/line7"


@contextlib.contextmanager
def async_world(root: Path, **kwargs):
    with load_world(root, **kwargs) as world:
        controller = attach_real_backend_controller(world)
        yield world, controller


def edit_line(window, role: str, new_line: str) -> None:
    combo = window.main_daq_line_combos[role]
    combo.addItem(new_line)
    combo.setCurrentText(new_line)


def settle_writer(window, seconds: float = 0.4) -> None:
    """等写盘线程把能写的都写完（暂停着的不会写）。"""
    wait_for_qt_condition(lambda: False, seconds)
    writer = window._config_writer
    assert wait_for_qt_condition(lambda: not writer.busy and not writer.has_pending and not writer.paused)


class G1Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)


class LoadFinalSnapshotNotSubmittedTests(G1Base):
    """最终快照没交上：排着的候选线位快照不能落盘。"""

    def run_case(self, replacement) -> None:
        config = candidate_config()
        config.daq = daq_config(CANDIDATE_DEVICE)
        path = write_config_file(self.root / "candidate.json", config)
        with async_world(self.root) as (world, controller):
            window = world.window
            gate = Gate(controller, "apply_daq_config", fail="设备被占用")
            self.addCleanup(gate.stop)
            world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            # 等硬件结果期间别处提交一份快照：里面的 DAQ 段已经是候选线位，只排着不写。
            SimMainWindow._submit_sim_config_snapshot(window)
            self.assertTrue(window._config_writer.has_pending)
            self.assertEqual(window.sim_app_config.daq.device_name, CANDIDATE_DEVICE)
            with mock.patch.object(SimMainWindow, "_submit_sim_config_snapshot", replacement):
                gate.release()
                world.wait_idle()
            settle_writer(window)
            self.assertNotIn(CANDIDATE_DEVICE, [item["device"] for item in world.writes], world.writes)
            self.assertEqual(world.disk_device(), BASE_DEVICE)
            self.assertEqual(window.sim_app_config.daq.device_name, BASE_DEVICE)
            self.assertFalse(window._config_writer.paused)
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertIn("没有写入", world.texts()[0])
            # 之后任何一次提交都带着校正过的线位。
            SimMainWindow._submit_sim_config_snapshot(window)
            settle_writer(window)
            self.assertEqual({item["device"] for item in world.writes}, {BASE_DEVICE})

    def test_snapshot_generation_error_discards_the_pending_candidate_snapshot(self):
        def boom(_self):
            raise RuntimeError("snapshot boom")

        self.run_case(boom)

    def test_writer_refusing_the_final_snapshot_discards_the_pending_candidate_snapshot(self):
        self.run_case(lambda _self: None)


class LoadWriteOutcomeUnconfirmedTests(G1Base):
    """最终快照已经交给写盘线程、但登记写盘结局出错：提示说“无法确认”，不能说“没有交给写盘线程”。"""

    def test_registering_the_write_outcome_fails_after_the_final_snapshot_was_submitted(self):
        config = candidate_config()
        path = write_config_file(self.root / "candidate.json", config)
        with load_world(self.root) as world:
            window = world.window

            def boom(_self, version, callback):
                raise RuntimeError("登记坏了")

            with mock.patch.object(SimMainWindow, "_watch_config_write", boom):
                world.load(path)
                world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            text = world.texts()[0]
            self.assertIn("无法确认", text)
            self.assertIn("登记坏了", text)
            self.assertIn("关窗时会再写一次", text)
            self.assertNotIn("没有写入", text)
            # Load 已结束：写盘线程恢复，之后能再 Save 并拿到“已写入”。
            self.assertFalse(window._config_writer.paused)
            self.assertIsNone(window._load_session)
            world.save(world.config_path)
            world.wait_idle()
            self.assertEqual(world.levels(), ["warning", "information"], world.messages)
            self.assertIn("已写入", world.texts()[1])


class CloseFinalSnapshotRefusedTests(G1Base):
    def test_writer_refusing_the_final_snapshot_discards_the_stale_queued_snapshot(self):
        with load_world(self.root) as world:
            window = world.window
            led = FakeLed()
            led.is_shutdown = True
            window.led_power_controller = led
            writer = window._config_writer
            stale = SimMainWindow._build_sim_config_snapshot(window)
            stale.daq = daq_config(CANDIDATE_DEVICE)
            writer.pause()
            writer.submit(stale)
            self.assertTrue(writer.has_pending)
            # 写盘线程拒收最终快照（模拟已封口或已停止）。
            original_submit = writer.submit
            writer.submit = lambda snapshot: None
            with mock.patch.object(SimMainWindow, "_show_final_config_write_failed") as shown:
                window.close()
                self.assertTrue(wait_for_qt_condition(lambda: shown.call_count == 1, 5))
                settle_writer(window)
                self.assertFalse(writer.has_pending)
                self.assertNotIn(CANDIDATE_DEVICE, [item["device"] for item in world.writes], world.writes)
                self.assertFalse(writer.paused)
                writer.submit = original_submit
                window._on_final_config_write_choice("discard")
                self.assertTrue(wait_for_qt_condition(lambda: getattr(window, "_close_accepted", False), 5))


class RefreshResyncTests(G1Base):
    """controller 未同步时点 Refresh：补同步在途期间 DAQ 输入锁住，成功后核对配置才解除。"""

    def start_refresh(self, world, controller):
        window = world.window
        window._daq_controller_desynced = True
        gate = Gate(controller, "apply_daq_config")
        self.addCleanup(gate.stop)
        window.ui.btn_main_daq_refresh.click()
        self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
        self.assertTrue(window._daq_resync_in_progress())
        return gate

    def test_edits_during_the_resync_are_reverted_and_the_resync_clears_the_state_once_all_agree(self):
        with async_world(self.root) as (world, controller):
            window = world.window
            ui = window.ui
            gate = self.start_refresh(world, controller)
            self.assertEqual(window.sim_app_config.daq.slm_enable_line, BASE_LINE_0)
            # 改线位、改设备下拉框：还原，不写配置，不再派发硬件命令。
            dispatched = []
            original = SimMainWindow._start_sim_hardware_command

            def spy(owner, *args):
                dispatched.append(args[-1])
                return original(owner, *args)

            with mock.patch.object(SimMainWindow, "_start_sim_hardware_command", spy):
                edit_line(window, "slm_enable_line", LINE_13)
                self.assertEqual(window.main_daq_line_combos["slm_enable_line"].currentText(), BASE_LINE_0)
                ui.cmb_main_daq_device.addItem("Dev9")
                ui.cmb_main_daq_device.setCurrentText("Dev9")
                self.assertEqual(ui.cmb_main_daq_device.currentText(), BASE_DEVICE)
                window.on_main_daq_test_clicked()
            self.assertEqual(dispatched, [])
            self.assertIsNone(window._daq_test_thread)
            self.assertEqual(window.sim_app_config.daq.slm_enable_line, BASE_LINE_0)
            self.assertEqual(window.sim_app_config.daq.device_name, BASE_DEVICE)
            self.assertIsNotNone(window._daq_output_block_reason())
            gate.release()
            self.assertTrue(wait_for_qt_condition(
                lambda: not window._daq_resync_in_progress() and window._sim_hardware_command_thread is None
            ))
            self.assertIsNone(window._daq_output_block_reason())
            self.assertEqual(controller.daq_config, window.sim_app_config.daq)
            self.assertEqual(controller.daq_config.slm_enable_line, BASE_LINE_0)
            # 补同步结束后 DAQ 输入恢复：Test 按钮可用，改线位正常生效。
            self.assertTrue(ui.btn_main_daq_test.isEnabled())
            edit_line(window, "slm_enable_line", LINE_13)
            self.assertEqual(window.sim_app_config.daq.slm_enable_line, LINE_13)
            self.assertTrue(wait_for_qt_condition(lambda: window._sim_hardware_command_thread is None))
            self.assertEqual(controller.daq_config.slm_enable_line, LINE_13)

    def test_config_changed_elsewhere_during_the_resync_is_not_cleared_but_synced_again(self):
        with async_world(self.root) as (world, controller):
            window = world.window
            gate = self.start_refresh(world, controller)
            # 别处直接把配置改成 C：冻结的补同步只会把 controller 同步成 B。
            changed = daq_config(BASE_DEVICE)
            changed.slm_enable_line = LINE_13
            window.sim_app_config.daq = changed
            gate.release()
            self.assertTrue(wait_for_qt_condition(
                lambda: not window._daq_resync_in_progress() and window._sim_hardware_command_thread is None
            ))
            self.assertEqual(len(gate.calls), 2, "应该用当前配置再同步一次")
            self.assertEqual(gate.calls[0][0].slm_enable_line, BASE_LINE_0)
            self.assertEqual(gate.calls[1][0].slm_enable_line, LINE_13)
            self.assertEqual(controller.daq_config.slm_enable_line, LINE_13)
            self.assertIs(window._daq_controller_desynced, False)
            self.assertIsNone(window._daq_output_block_reason())

    def test_a_config_change_that_cannot_be_applied_keeps_the_unsynced_state(self):
        with async_world(self.root) as (world, controller):
            window = world.window
            gate = self.start_refresh(world, controller)
            changed = daq_config(BASE_DEVICE)
            changed.slm_enable_line = LINE_13
            window.sim_app_config.daq = changed
            original = controller.apply_daq_config
            calls = []

            def second_fails(daq):
                calls.append(daq.slm_enable_line)
                if daq.slm_enable_line == LINE_13:
                    raise RuntimeError("设备被占用")
                return original(daq)

            with mock.patch.object(controller, "apply_daq_config", second_fails):
                gate.release()
                self.assertTrue(wait_for_qt_condition(
                    lambda: not window._daq_resync_in_progress() and window._sim_hardware_command_thread is None
                ))
            self.assertIs(window._daq_controller_desynced, True)
            self.assertIsNotNone(window._daq_output_block_reason())
            self.assertEqual(controller.daq_config.slm_enable_line, BASE_LINE_0)


class LoadAbortWaitsForResyncTests(G1Base):
    def test_abort_with_a_registered_resync_finishes_only_after_the_resync_is_done(self):
        # 配置 B（line13）、controller A（line0），候选就是 A；Load 在发硬件命令时意外抛错：走 _load_abort，
        # 已确认的线位是 B，controller 是 A，登记并派发补同步。
        config = candidate_config()
        config.daq = daq_config(BASE_DEVICE)
        path = write_config_file(self.root / "candidate_a.json", config)
        with async_world(self.root) as (world, controller):
            window = world.window
            # 造 B / A：命令槽位被占时改一次线位，配置变 B，controller 仍是 A。
            blocker = threading.Event()
            started = SimMainWindow._start_sim_hardware_command(
                window, lambda: blocker.wait(10), lambda _r: None, lambda _m: None, "占位命令",
            )
            self.assertTrue(started)
            edit_line(window, "slm_enable_line", LINE_13)
            blocker.set()
            self.assertTrue(wait_for_qt_condition(lambda: window._sim_hardware_command_thread is None))
            settle_writer(window)
            self.assertEqual(window.sim_app_config.daq.slm_enable_line, LINE_13)
            self.assertEqual(controller.daq_config.slm_enable_line, BASE_LINE_0)
            world.messages.clear()
            gate = Gate(controller, "apply_daq_config")
            self.addCleanup(gate.stop)

            def boom(_self, _session):
                raise RuntimeError("dispatch boom")

            with mock.patch.object(SimMainWindow, "_load_dispatch_hardware", boom):
                world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            session = window._load_session
            # 补同步在途：Load 还没收尾，写盘线程仍暂停，没有提示。
            self.assertIsNotNone(session)
            self.assertFalse(session.finished)
            self.assertTrue(window._config_writer.paused)
            self.assertEqual(world.messages, [])
            self.assertIsNotNone(window._settings_op)
            gate.release()
            world.wait_idle()
            self.assertFalse(window._config_writer.paused)
            self.assertEqual(len(world.messages), 1, world.messages)
            self.assertIn("加载过程出错", world.texts()[0])
            self.assertEqual(controller.daq_config.slm_enable_line, LINE_13)
            self.assertEqual(window.sim_app_config.daq.slm_enable_line, LINE_13)
            settle_writer(window)
            self.assertEqual(world.disk()["daq"]["slm_enable_line"], LINE_13)
            self.assertIsNone(window._daq_output_block_reason())

    def test_abort_without_any_command_or_resync_finishes_right_away(self):
        config = candidate_config()
        config.daq = daq_config(CANDIDATE_DEVICE)
        path = write_config_file(self.root / "candidate.json", config)
        with async_world(self.root) as (world, controller):
            window = world.window

            def boom(_self, _session):
                raise RuntimeError("dispatch boom")

            with mock.patch.object(SimMainWindow, "_load_dispatch_hardware", boom):
                world.load(path)
            world.wait_idle()
            self.assertFalse(window._config_writer.paused)
            self.assertEqual(len(world.messages), 1, world.messages)
            self.assertEqual(window.sim_app_config.daq.device_name, BASE_DEVICE)
            self.assertEqual(controller.daq_config.device_name, BASE_DEVICE)


    def test_abort_after_the_command_was_dispatched_still_reconciles_with_the_late_result(self):
        # 现有代码里意外异常都在派发之前；这里用补丁造一个“派发之后才抛错”的中止。中止时命令卡在闸上，
        # 按 Load 之前的线位校正；之后命令把候选线位应用到 controller，迟到的结果仍按记录判定为候选：
        # 配置、磁盘和 controller 最后一致，不会留下 controller 已是候选而配置还是原线位的不一致。
        config = candidate_config()
        config.daq = daq_config(CANDIDATE_DEVICE)
        path = write_config_file(self.root / "candidate.json", config)
        with async_world(self.root) as (world, controller):
            window = world.window
            gate = Gate(controller, "apply_daq_config")
            self.addCleanup(gate.stop)
            original = SimMainWindow._load_dispatch_hardware

            def dispatch_then_boom(self_, session):
                original(self_, session)
                raise RuntimeError("boom after dispatch")

            with mock.patch.object(SimMainWindow, "_load_dispatch_hardware", dispatch_then_boom):
                world.load(path)
            self.assertTrue(wait_for_qt_condition(gate.entered.is_set))
            session = window._load_session
            self.assertIsNotNone(session)
            self.assertFalse(session.finished)
            self.assertTrue(window._config_writer.paused)
            gate.release()
            world.wait_idle()
            settle_writer(window)
            self.assertEqual(controller.daq_config.device_name, CANDIDATE_DEVICE)
            self.assertEqual(controller.daq_config, window.sim_app_config.daq)
            self.assertEqual(world.disk_device(), CANDIDATE_DEVICE)
            self.assertIsNone(window._daq_output_block_reason())
            self.assertFalse(window._config_writer.paused)


class SaveIdentityReadInsideTheLockTests(G1Base):
    def test_the_target_identity_is_read_while_the_lock_is_held(self):
        target = self.root / "export" / "mine.json"
        with load_world(self.root) as world:
            events: list[str] = []
            real_acquire = settings_module.acquire_config_lock

            @contextlib.contextmanager
            def recording_acquire(path):
                with real_acquire(path) as lock:
                    events.append("lock acquired")
                    try:
                        yield lock
                    finally:
                        events.append("lock released")

            def recording_identity(path):
                events.append("identity read")
                return None

            with mock.patch.object(settings_module, "acquire_config_lock", recording_acquire), mock.patch.object(
                SimMainWindow, "_existing_config_system", staticmethod(recording_identity),
            ):
                world.save(target)
                world.wait_idle()
            self.assertEqual(events, ["lock acquired", "identity read", "lock released"])
            self.assertTrue(target.exists())

    def test_another_systems_file_found_inside_the_lock_is_refused_and_the_lock_is_released(self):
        target = self.root / "other.json"
        with load_world(self.root) as world:
            events: list[str] = []
            real_acquire = settings_module.acquire_config_lock

            @contextlib.contextmanager
            def recording_acquire(path):
                with real_acquire(path) as lock:
                    events.append("lock acquired")
                    try:
                        yield lock
                    finally:
                        events.append("lock released")

            with mock.patch.object(settings_module, "acquire_config_lock", recording_acquire), mock.patch.object(
                SimMainWindow, "_existing_config_system", staticmethod(lambda path: "someone-else"),
            ):
                world.save(target)
                world.wait_idle()
            self.assertEqual(events, ["lock acquired", "lock released"])
            self.assertFalse(target.exists())
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertIn("someone-else", world.texts()[0])
            self.assertIn("的配置，不能覆盖", world.texts()[0], "按文件内容判断的措辞")
            self.assertNotIn("本机配置", world.texts()[0])


if __name__ == "__main__":
    unittest.main()
