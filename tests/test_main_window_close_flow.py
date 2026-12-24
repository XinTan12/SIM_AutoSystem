"""共用 SIM 主界面关窗流程（第二步 C4）：第一次进入的顺序和最终保存阶段。

作用：
    钉住 ``SimMainWindow.closeEvent`` 的两段新行为（方案第二步第 4 项“关窗”）：
        1. 第一次进入：``_close_system_requested`` → 置位关闭标志 → ``_close_system_quiesce`` → 取消 Live、
           隐藏 Live 窗口、作废存图编号扫描、清掉等写盘结局的请求；钩子抛异常不挡关窗；
        2. 最终保存阶段：所有硬件收尾完成后生成最终快照，只提交一次，先提交后恢复写盘线程，封口，禁用内容；
           写成 → 写盘线程退出 → 释放互斥量 → 接受关闭；5 秒上限到了窗口保持打开，迟到的信号再触发关闭；
           写失败 → 弹窗（重试 / 不保存直接关闭），弹窗开着时再次进入不出第二个弹窗、不生成新快照。

维护要点：
    - 窗口用仿真配置构造，``save_app_config`` 换成 ``FakeSave``（后台写盘线程经它写，可卡住或失败），
      LED 换成 ``FakeLed`` 来造“等硬件收尾”阶段；弹窗方法换成替身，不开真实对话框；
    - 本文件在 ``tests/`` 根目录，不导入系统专用代码；微流控的组合测试在
      ``tests/microfluidics/test_mf_close_final_save.py``。
"""

from __future__ import annotations

import logging
import threading
import types
from unittest import mock

import pytest
from PyQt5.QtCore import QMetaObject, QObject, Qt, pyqtSlot

from sim_control.main_window import SimMainWindow
from tests.main_window_close_support import (
    FakeLed,
    FakeLock,
    FakeSave,
    built_window,
    close_accepted,
    qt_app,
)
from tests.sim_main_window_support import wait_for_qt_condition

FINAL_MARKER = 777


@pytest.fixture(scope="module", autouse=True)
def _qt_application():
    return qt_app()


def skip_led(window) -> FakeLed:
    """LED 已经关好：关窗不再等它。"""
    led = FakeLed()
    led.is_shutdown = True
    window.led_power_controller = led
    return led


def mark_final(window) -> None:
    """把保存编号设成一个标记值，之后能认出哪次写盘写的是最终快照。"""
    window._set_sim_save_path_controls(folder="data/final", suffix="z", start_number=1, next_number=FINAL_MARKER)


# ---- 第一次进入 ----

def test_first_entry_runs_hooks_in_order_around_the_closing_flag_and_clears_pending_requests():
    with built_window() as (window, _save, _dialogs):
        led = FakeLed()
        window.led_power_controller = led
        seen: list[tuple] = []
        window._close_system_requested = lambda: seen.append(
            ("requested", bool(getattr(window, "_sim_stage_position_closing", False)))
        )
        window._close_system_quiesce = lambda: seen.append(
            ("quiesce", bool(getattr(window, "_sim_stage_position_closing", False)))
        )
        window._sim_save_state.current_request = 5
        window._config_write_watchers.append((99, lambda *_args: None))
        epoch = window._config_watch_epoch

        def cancel_live(self):
            seen.append(("cancel_live", bool(getattr(self, "_sim_stage_position_closing", False))))

        with mock.patch.object(SimMainWindow, "_cancel_sim_live_request", cancel_live):
            window.close()
            assert seen == [("requested", False), ("quiesce", True), ("cancel_live", True)]
            # 作废还没回来的存图编号扫描，清掉等写盘结局的请求（包括排进事件循环的）。
            assert window._sim_save_state.current_request == 0
            assert window._config_write_watchers == []
            assert window._config_watch_epoch == epoch + 1
            # 第二次进入不再重复这些。
            window.close()
        assert len(seen) == 3
        led.shutdown.assert_called()


def test_hook_exceptions_are_logged_and_do_not_stop_the_window_from_closing(caplog):
    with built_window() as (window, _save, _dialogs):
        skip_led(window)

        def broken():
            raise RuntimeError("钩子故意出错")

        window._close_system_requested = broken
        window._close_system_quiesce = broken
        with caplog.at_level(logging.ERROR):
            window.close()
            assert wait_for_qt_condition(lambda: close_accepted(window), 5)
        assert "_close_system_requested" in caplog.text and "_close_system_quiesce" in caplog.text
        assert window._sim_stage_position_closing


# ---- 最终保存阶段 ----

def test_final_snapshot_is_submitted_once_and_later_submissions_are_ignored():
    with built_window() as (window, save, _dialogs):
        skip_led(window)
        mark_final(window)
        builds = []
        original = SimMainWindow._build_sim_config_snapshot

        def counting_build(self):
            builds.append(1)
            return original(self)

        gate = save.block()
        with mock.patch.object(SimMainWindow, "_build_sim_config_snapshot", counting_build):
            assert window.close() is False
            assert wait_for_qt_condition(save.entered.is_set, 5)
            writer = window._config_writer
            version = writer.latest_version
            # 再次进入（用户再点关闭、重试定时器）只核对结局，不再生成新快照。
            window.close()
            window.close()
            assert len(builds) == 1
            assert writer.latest_version == version
            assert writer.sealed
            with mock.patch("builtins.print"):
                assert SimMainWindow._submit_sim_config_snapshot(window) is None
            assert writer.latest_version == version
            gate.set()
            assert wait_for_qt_condition(lambda: close_accepted(window), 5)
        assert [marker[0] for marker in save.done] == [FINAL_MARKER]
        assert len(save.calls) == 1


def test_paused_writer_gets_the_final_snapshot_first_and_the_stale_queued_snapshot_never_reaches_disk():
    with built_window() as (window, save, _dialogs):
        skip_led(window)
        mark_final(window)
        writer = window._config_writer
        order: list[str] = []
        # 模拟一次没收尾的 Load：写盘线程暂停着，排着一份带候选线位的旧快照。
        stale = SimMainWindow._build_sim_config_snapshot(window)
        stale.daq.slm_enable_line = "Dev9/port0/line31"
        stale.save.next_number = 111
        writer.pause()
        writer.submit(stale)

        def settle(self):
            order.append("settle")
            assert writer.paused

        original_build = SimMainWindow._build_sim_config_snapshot

        def build(self):
            order.append("build")
            return original_build(self)

        original_submit, original_resume = writer.submit, writer.resume
        writer.submit = lambda snapshot: (order.append("submit"), original_submit(snapshot))[1]
        writer.resume = lambda: (order.append("resume"), original_resume())[1]
        with mock.patch.object(SimMainWindow, "_settle_load_for_close", settle), mock.patch.object(
            SimMainWindow, "_build_sim_config_snapshot", build,
        ):
            window.close()
            assert wait_for_qt_condition(lambda: close_accepted(window), 5)
        # 先校正 Load、再生成、先提交后恢复。
        assert order == ["settle", "build", "submit", "resume"]
        assert [marker[0] for marker in save.done] == [FINAL_MARKER]
        assert all(marker[1] != "Dev9/port0/line31" for marker in save.calls)


def test_close_order_after_write_is_stop_then_lock_release_then_final_cleanup_and_stop_never_waits():
    with built_window() as (window, save, _dialogs):
        skip_led(window)
        mark_final(window)
        order: list = []
        window._config_lock = FakeLock(window, order)
        writer = window._config_writer
        original_stop = writer.stop

        def recording_stop(timeout_s=0.0):
            order.append(("stop", timeout_s))
            return original_stop(timeout_s)

        writer.stop = recording_stop
        original_final = window._close_system_final
        window._close_system_final = lambda: (order.append("final"), original_final())[1]
        window.close()
        assert wait_for_qt_condition(lambda: close_accepted(window), 5)
        stops = [item for item in order if isinstance(item, tuple)]
        assert stops and all(item[1] == 0.0 for item in stops), "界面线程不等写盘线程退出，stop 的超时必须是 0"
        assert order.index("lock.release") > order.index(stops[0])
        assert order.index("final") > order.index("lock.release")
        assert window._config_lock.releases == 1
        # 释放互斥量时写盘线程已经退出。
        assert window._config_lock.writer_stopped_at_release == [True]
        # 已经接受过关闭：迟到的信号再触发关闭，不重复做收尾。
        window.close()
        assert order.count("final") == 1
        assert window._config_lock.releases == 1


def test_slow_disk_keeps_window_writer_and_lock_until_the_late_written_signal_closes_it():
    with built_window() as (window, save, _dialogs):
        skip_led(window)
        mark_final(window)
        window._config_lock = FakeLock(window)
        window._close_retry_timeout_s = 0.3
        gate = save.block()
        window.close()
        assert wait_for_qt_condition(lambda: window._close_retry_timeout_reported, 5)
        assert not close_accepted(window)
        assert not window._config_writer.is_stopped
        assert window._config_lock.releases == 0
        assert "正在保存配置" in window.ui.lbl_main_zscan_status.text()
        assert "之后的设置改动不会保存" in window.ui.lbl_main_zscan_status.text()
        # 慢盘放开后迟到的 written 信号再触发关闭。
        gate.set()
        assert wait_for_qt_condition(lambda: close_accepted(window), 5)
        assert window._config_lock.releases == 1
        assert window._config_lock.writer_stopped_at_release == [True]
        assert [marker[0] for marker in save.done] == [FINAL_MARKER]


class SlowLoad(QObject):
    """占住重建线程，模拟首次在线重建正在加载 PyTorch。"""

    def __init__(self):
        super().__init__()
        self.started, self.gate = threading.Event(), threading.Event()

    @pyqtSlot()
    def run(self):
        self.started.set()
        self.gate.wait(30)


def test_reconstruction_still_loading_past_the_retry_limit_closes_the_window_when_it_finishes():
    with built_window() as (window, save, _dialogs):
        skip_led(window)
        mark_final(window)
        window._close_retry_timeout_s = 0.3
        window.ensure_sim_reconstruction_worker()
        load = SlowLoad()
        load.moveToThread(window.sim_recon_thread)
        try:
            QMetaObject.invokeMethod(load, "run", Qt.QueuedConnection)
            assert wait_for_qt_condition(load.started.is_set, 5)
            window.close()
            assert wait_for_qt_condition(lambda: window._close_retry_timeout_reported, 5)
            assert not close_accepted(window)
        finally:
            load.gate.set()
        # 加载完成、重建线程退出后自动接着关，不用再点一次关闭。
        assert wait_for_qt_condition(lambda: close_accepted(window), 5)


def test_content_is_enabled_while_waiting_for_hardware_and_disabled_in_the_final_save_stage():
    with built_window() as (window, save, _dialogs):
        led = FakeLed()
        window.led_power_controller = led
        mark_final(window)
        content = window.sim_content_widget
        assert window._content_widget() is content
        window.close()
        # 等 LED 关灯：还在等硬件收尾，没有最终快照，内容仍可用。
        assert window._close_final_save is None
        assert content.isEnabled()
        gate = save.block()
        led.finish()
        window.close()
        assert wait_for_qt_condition(save.entered.is_set, 5)
        assert window._close_final_save is not None
        assert not content.isEnabled()
        gate.set()
        assert wait_for_qt_condition(lambda: close_accepted(window), 5)


# ---- 写失败 ----

def test_write_failure_shows_one_dialog_and_retry_writes_again_then_closes():
    with built_window() as (window, save, _dialogs):
        skip_led(window)
        mark_final(window)
        window._config_lock = FakeLock(window)
        builds = []
        original = SimMainWindow._build_sim_config_snapshot

        def counting_build(self):
            builds.append(1)
            return original(self)

        save.fail = OSError("磁盘已满")
        with mock.patch.object(SimMainWindow, "_show_final_config_write_failed") as shown, mock.patch.object(
            SimMainWindow, "_build_sim_config_snapshot", counting_build,
        ):
            window.close()
            assert wait_for_qt_condition(lambda: shown.call_count == 1, 5)
            assert "磁盘已满" in shown.call_args.args[0]
            # 弹窗开着时再次进入：只忽略，不出第二个弹窗、不生成新快照。
            event = mock.Mock()
            SimMainWindow.closeEvent(window, event)
            event.ignore.assert_called_once()
            event.accept.assert_not_called()
            window.close()
            wait_for_qt_condition(lambda: False, 0.2)
            assert shown.call_count == 1
            assert len(builds) == 1
            assert not close_accepted(window)
            assert window._config_lock.releases == 0
            # 重试：下一次写成功，之后关闭。
            save.fail = None
            window._on_final_config_write_choice("retry")
            assert wait_for_qt_condition(lambda: close_accepted(window), 5)
            assert shown.call_count == 1
            assert len(builds) == 1
        assert [marker[0] for marker in save.calls] == [FINAL_MARKER, FINAL_MARKER]
        assert [marker[0] for marker in save.done] == [FINAL_MARKER]
        assert window._config_lock.releases == 1 and window._config_lock.writer_stopped_at_release == [True]


def test_submit_raising_on_close_enters_the_write_failed_flow_drops_the_queued_snapshot_and_retry_closes():
    """关窗时 ``writer.submit`` 本身抛错（深拷贝失败等）：与生成快照失败同样处理，不卡在等版本，重试能再提交。"""
    with built_window() as (window, save, _dialogs):
        skip_led(window)
        mark_final(window)
        window._config_lock = FakeLock(window)
        writer = window._config_writer
        # 暂停着、排着一份旧快照：提交失败时它必须被丢掉，恢复写盘后不能落盘。
        stale = SimMainWindow._build_sim_config_snapshot(window)
        stale.save.next_number = 111
        writer.pause()
        writer.submit(stale)
        original_submit = writer.submit
        broken = {"on": True}

        def flaky_submit(snapshot):
            if broken["on"]:
                raise RuntimeError("深拷贝失败")
            return original_submit(snapshot)

        writer.submit = flaky_submit
        with mock.patch.object(SimMainWindow, "_show_final_config_write_failed") as shown:
            window.close()
            assert wait_for_qt_condition(lambda: shown.call_count == 1, 5)
            state = window._close_final_save
            assert state.outcome == "failed" and state.version is None
            assert "深拷贝失败" in state.reason and "深拷贝失败" in shown.call_args.args[0]
            assert not writer.has_pending and not writer.paused
            assert not writer.sealed, "没有交出快照，不能封口，重试才能再提交"
            assert not close_accepted(window)
            # 弹窗开着时再次进入只忽略。
            window.close()
            wait_for_qt_condition(lambda: False, 0.2)
            assert shown.call_count == 1
            # 重试：这次提交成功，最终快照落盘后关闭。
            broken["on"] = False
            window._on_final_config_write_choice("retry")
            assert wait_for_qt_condition(lambda: close_accepted(window), 5)
            assert shown.call_count == 1
        assert [marker[0] for marker in save.done] == [FINAL_MARKER]
        assert all(marker[0] != 111 for marker in save.calls)
        assert window._config_lock.releases == 1 and window._config_lock.writer_stopped_at_release == [True]


def test_discard_without_a_write_in_progress_stops_the_writer_releases_the_lock_and_closes():
    with built_window() as (window, save, _dialogs):
        skip_led(window)
        mark_final(window)
        window._config_lock = FakeLock(window)
        save.fail = OSError("拒绝访问")
        with mock.patch.object(SimMainWindow, "_show_final_config_write_failed") as shown:
            window.close()
            assert wait_for_qt_condition(lambda: shown.call_count == 1, 5)
            assert not window._config_writer.busy
            window._on_final_config_write_choice("discard")
            assert wait_for_qt_condition(lambda: close_accepted(window), 5)
        assert window._config_writer.is_stopped
        assert window._config_lock.releases == 1 and window._config_lock.writer_stopped_at_release == [True]
        assert save.done == []


def test_discard_with_a_write_in_progress_keeps_the_lock_until_the_writer_thread_has_exited():
    with built_window() as (window, save, _dialogs):
        skip_led(window)
        mark_final(window)
        window._config_lock = FakeLock(window)
        save.fail = OSError("拒绝访问")
        with mock.patch.object(SimMainWindow, "_show_final_config_write_failed") as shown:
            window.close()
            assert wait_for_qt_condition(lambda: shown.call_count == 1, 5)
            # 重试一次，让这次写入卡在慢盘里。
            save.fail = None
            gate = save.block()
            window._on_final_config_write_choice("retry")
            assert wait_for_qt_condition(save.entered.is_set, 5)
            assert window._config_writer.busy
            window._on_final_config_write_choice("discard")
            wait_for_qt_condition(lambda: False, 0.3)
            # 写入还在进行：线程没退出，互斥量不能放，窗口不能关。
            assert not close_accepted(window)
            assert not window._config_writer.is_stopped
            assert window._config_lock.releases == 0
            gate.set()
            assert wait_for_qt_condition(lambda: close_accepted(window), 5)
        assert window._config_lock.releases == 1 and window._config_lock.writer_stopped_at_release == [True]
        assert shown.call_count == 1


def test_failed_signal_for_an_older_version_is_ignored_and_a_later_written_closes():
    """等的版本是 w：版本比 w 小的 failed/written 忽略，第一个版本 ≥ w 的信号说了算。"""
    with built_window() as (window, save, _dialogs):
        skip_led(window)
        mark_final(window)
        state_holder = {}
        with mock.patch.object(SimMainWindow, "_show_final_config_write_failed") as shown:
            gate = save.block()
            window.close()
            assert wait_for_qt_condition(save.entered.is_set, 5)
            state = window._close_final_save
            state_holder["state"] = state
            window._on_config_failed(state.version - 1, "旧版本失败")
            window._on_config_written(state.version - 1)
            wait_for_qt_condition(lambda: False, 0.2)
            assert state.outcome is None
            assert shown.call_count == 0
            gate.set()
            assert wait_for_qt_condition(lambda: close_accepted(window), 5)
        assert state_holder["state"].outcome == "written"


# ---- 没有写盘线程的假对象 ----

def test_fake_self_without_a_writer_keeps_the_interim_fallback():
    persist = mock.Mock()
    fake = types.SimpleNamespace(persist_sim_app_config_from_ui=persist)
    event = mock.Mock()
    assert SimMainWindow._finish_config_on_close(fake, event) is True
    persist.assert_called_once_with()
    event.ignore.assert_not_called()
