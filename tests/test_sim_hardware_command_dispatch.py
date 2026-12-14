"""SIM 硬件命令派发要可靠（第二步第 6 项：``_start_sim_hardware_command``）。

契约：
- 只在命令槽位被占时返回 ``False``，之后不会有任何回调；其余情况都返回 ``True``，
  并保证之后恰好一次完成回调（成功或出错）和恰好一次线程结束处理。
- 线程没能启动分三种：登记引用之后、``thread.start()`` 之前抛错；``start()`` 返回后线程不在运行；
  标为运行却一直没开始执行。三种都当作“命令立即出错”：先投递出错回调，再投递线程结束处理。
- 第三种线程标为运行，不能析构（Qt 会中止进程），移进保留列表，日后真跑起来 worker 不执行操作。
- 操作已经返回且 GUI 已处理完结果即可让出命令槽。信号遗漏、模态重入、线程退得慢均不能破坏此顺序。

线程替身：``NoRunThread`` 的 ``start()`` 什么都不做；``StuckThread`` 标为运行却不执行，``release()`` 才真启动。
"""

from __future__ import annotations

import sys
import threading
import time
import weakref
import unittest
from pathlib import Path
from types import FunctionType, SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PyQt5 import QtCore, QtWidgets, sip
from PyQt5.QtCore import QThread

import sim_control.main_window.runtime as runtime
from sim_control.controller import SimAcquisitionController
from sim_control.main_window import SimMainWindow
from sim_control.main_window.helpers import _ConnectWorker, _GuiCallbackBridge
from sim_control.models import BackendConfig

NOT_STARTED = "SIM 硬件命令线程没有启动，命令未执行"


def pump(predicate=None, timeout=5.0):
    """跑事件循环（含 deleteLater）直到条件成立；不给条件就只跑一小会儿。"""
    app = QtWidgets.QApplication.instance()
    deadline = time.monotonic() + (timeout if predicate is not None else 0.05)
    while time.monotonic() < deadline:
        app.processEvents()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        if predicate is not None and predicate():
            return True
        time.sleep(0.003)
    return predicate() if predicate is not None else True


class Registry:
    """记录被创建的对象和已析构的标签。"""

    def __init__(self):
        self.destroyed: set[str] = set()
        # 只存弱引用：测试自己不能让这些对象多活一刻，否则“已析构”的断言没有意义
        self.thread_refs: list = []

    @property
    def threads(self):
        return [thread for thread in (ref() for ref in self.thread_refs) if thread is not None]

    def track(self, obj, label):
        # 直连：worker 在别的线程里被删除时，也能立刻记下来
        obj.destroyed.connect(lambda *_: self.destroyed.add(label), QtCore.Qt.DirectConnection)


class TrackedThread(QThread):
    registry: Registry

    def __init__(self, parent, registry):
        super().__init__(parent)
        self.registry = registry
        registry.track(self, "thread")
        registry.thread_refs.append(weakref.ref(self))


class NoRunThread(TrackedThread):
    """``start()`` 返回后线程不在运行（第二种）。"""

    def start(self, *args):
        return


class StuckThread(TrackedThread):
    """``start()`` 返回后标为运行却一直不执行（第三种）；``release()`` 才真的启动。"""

    stuck = True

    def start(self, *args):
        if self.stuck:
            return
        super().start(*args)

    def isRunning(self):
        return True if self.stuck else super().isRunning()

    def release(self):
        self.stuck = False
        self.start()


class InFinishThread(TrackedThread):
    """模拟 Qt 5.15 的 ``isInFinish`` 阶段：``isRunning()`` 已为假，``wait()`` 仍拿不到“已退出”（``~QThread`` 会无限等）。

    ``start()`` 什么都不做（线程从不真的跑），``finishing`` 置假后 ``wait()`` 才返回真，相当于原生线程退完了。
    """

    finishing = True

    def start(self, *args):
        return

    def isRunning(self):
        return False

    def wait(self, *args):
        if self.finishing:
            return False
        return super().wait(*args)


class StartRaisesThread(TrackedThread):
    """``start()`` 抛错（第一种）。"""

    def start(self, *args):
        raise RuntimeError("start boom")


class Host(QtWidgets.QWidget):
    """用真实 QObject 作父对象，执行 SimMainWindow 的派发方法；其余入口换成计数的替身。"""

    def __init__(self):
        super().__init__()
        self._sim_hardware_command_thread = None
        self._sim_hardware_command_worker = None
        self._sim_hardware_command_bridge = None
        self.update_sim_slm_controls = mock.Mock()
        self.update_sim_camera_action_buttons = mock.Mock()
        self.stop_immediate_live_mode = mock.Mock()

    def __getattr__(self, name):
        method = getattr(SimMainWindow, name, None)
        if isinstance(method, FunctionType):
            return method.__get__(self)
        raise AttributeError(name)

    @property
    def finished_count(self):
        """线程结束处理的有效次数（处理函数每次有效执行都会刷新相机按钮）。"""
        return self.update_sim_camera_action_buttons.call_count


class DispatchTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])

    def setUp(self):
        self.registry = Registry()
        registry = self.registry

        class RecordingWorker(_ConnectWorker):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                registry.track(self, "worker")

        class RecordingBridge(_GuiCallbackBridge):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                registry.track(self, "bridge")

        for name, replacement in (("_ConnectWorker", RecordingWorker), ("_GuiCallbackBridge", RecordingBridge)):
            patcher = mock.patch.object(runtime, name, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.factories: list = []
        patcher = mock.patch.object(runtime, "_create_sim_hardware_command_thread", self._create_thread)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.host = Host()
        self.addCleanup(self._drop_host)
        self.ok: list = []
        self.err: list = []
        self.op_calls = 0

    def _drop_host(self):
        """收尾：不留下仍在运行或被保留的线程、worker 和待处理的投递。"""
        host = self.host
        pump()
        thread = host._sim_hardware_command_thread
        if thread is not None and not sip.isdeleted(thread):
            thread.quit()
            thread.wait(1000)
        # 保留列表里的线程（C++ 所有、不随窗口销毁）：替身线程放开让它退出，真线程等它结束，再同步删除
        for entry in list(getattr(host, "_sim_hardware_command_retained", [])):
            kept_thread, kept_worker = entry[0], entry[1]
            if not sip.isdeleted(kept_thread):
                if getattr(kept_thread, "stuck", False):
                    kept_thread.stuck = False
                kept_thread.quit()
                kept_thread.wait(1000)
                sip.delete(kept_thread)
            if kept_worker is not None and not sip.isdeleted(kept_worker):
                kept_worker.moveToThread(QThread.currentThread())
                sip.delete(kept_worker)
        if hasattr(host, "_sim_hardware_command_retained"):
            host._sim_hardware_command_retained.clear()
        if not sip.isdeleted(host):
            host.deleteLater()
        pump()

    def _create_thread(self, parent):
        factory = self.factories.pop(0) if self.factories else QThread
        if factory is QThread:
            return QThread(parent)
        return factory(parent, self.registry)

    def operation(self, value=1):
        def _op():
            self.op_calls += 1
            return value

        return _op

    def dispatch(self, operation=None, title="test"):
        return SimMainWindow._start_sim_hardware_command(
            self.host, operation or self.operation(), self.ok.append, self.err.append, title
        )

    def slot_empty(self):
        return self.host._sim_hardware_command_thread is None


class NormalDispatchTests(DispatchTestBase):
    def test_success_runs_once_and_slot_is_released(self):
        self.factories.append(TrackedThread)
        self.assertTrue(self.dispatch(self.operation(7)))
        self.assertIsNotNone(self.host._sim_hardware_command_thread)
        self.assertTrue(pump(self.slot_empty))
        self.assertEqual(self.ok, [7])
        self.assertEqual(self.err, [])
        self.assertEqual(self.op_calls, 1)
        self.assertEqual(self.host.finished_count, 1)
        self.assertTrue(pump(lambda: {"thread", "worker", "bridge"} <= self.registry.destroyed))

    def test_error_reports_once(self):
        def failing():
            raise RuntimeError("laser fault")

        self.assertTrue(self.dispatch(failing))
        self.assertTrue(pump(self.slot_empty))
        self.assertEqual(self.ok, [])
        self.assertEqual(self.err, ["laser fault"])
        self.assertEqual(self.host.finished_count, 1)

    def test_busy_slot_returns_false_without_callbacks(self):
        gate = threading.Event()
        self.assertTrue(self.dispatch(lambda: gate.wait(5)))
        self.assertFalse(self.dispatch(self.operation(2)))
        gate.set()
        self.assertTrue(pump(self.slot_empty))
        self.assertEqual(len(self.ok), 1)
        self.assertEqual(self.err, [])
        self.assertEqual(self.op_calls, 0)
        self.assertEqual(self.host.finished_count, 1)

    def test_thread_that_ends_immediately_is_not_mistaken_for_a_failed_start(self):
        for index in range(5):
            self.assertTrue(self.dispatch(self.operation(index)))
            self.assertTrue(pump(self.slot_empty))
        self.assertEqual(self.ok, [0, 1, 2, 3, 4])
        self.assertEqual(self.err, [])
        self.assertEqual(self.host.finished_count, 5)

    def test_success_callback_exception_is_logged_and_thread_still_finishes(self):
        def bad_success(_result):
            raise RuntimeError("handler bug")

        with mock.patch("builtins.print") as printed:
            SimMainWindow._start_sim_hardware_command(
                self.host, self.operation(), bad_success, self.err.append, "test"
            )
            self.assertTrue(pump(self.slot_empty))
        self.assertTrue(any("handler bug" in str(call) for call in printed.call_args_list))
        self.assertEqual(self.host.finished_count, 1)

    def test_lost_worker_signals_recover_only_after_real_operation_returns(self):
        class SilentWorker(runtime._ConnectWorker):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                # 全部丢失，包括原本直连 QThread.quit 的 finished。
                self.blockSignals(True)

        for fail in (False, True):
            with self.subTest(fail=fail):
                gate = threading.Event()
                entered = threading.Event()

                def operation():
                    entered.set()
                    gate.wait(5)
                    if fail:
                        raise RuntimeError("delayed failure")
                    return None

                thread_ids = []

                def collect(values):
                    def callback(result):
                        thread_ids.append(threading.get_ident())
                        values.append(result)
                    return callback

                self.factories.append(TrackedThread)
                with (
                    mock.patch.object(runtime, "_ConnectWorker", SilentWorker),
                    mock.patch.object(runtime, "_SIM_HARDWARE_COMMAND_RESULT_POLL_MS", 5),
                ):
                    self.assertTrue(SimMainWindow._start_sim_hardware_command(
                        self.host, operation, collect(self.ok), collect(self.err), "silent"
                    ))
                    thread = self.host._sim_hardware_command_thread
                    try:
                        self.assertTrue(pump(entered.is_set))
                        # 即使误收到完成通知，操作也没有返回。
                        self.host._sim_hardware_command_bridge.slot_finished()
                        self.host._on_sim_hardware_command_thread_finished(thread)
                        pump()
                        self.assertFalse(self.slot_empty())
                        self.assertEqual(thread_ids, [])
                        self.assertFalse(self.dispatch())
                    finally:
                        gate.set()
                    self.assertTrue(pump(self.slot_empty))
                    self.assertTrue(pump(lambda: sip.isdeleted(thread)))
                self.assertEqual(thread_ids, [threading.get_ident()])
        self.assertEqual(self.ok, [None])
        self.assertEqual(self.err, ["delayed failure"])
        self.assertEqual(self.host.finished_count, 2)

    def test_delayed_native_exit_does_not_block_next_command_or_release_it_late(self):
        exit_gate = threading.Event()

        class DelayedExitThread(TrackedThread):
            def run(self):
                # started 已在本线程执行了 worker，原生线程暂不退出。
                exit_gate.wait(5)

        self.factories.append(DelayedExitThread)
        next_gate = threading.Event()
        try:
            self.assertTrue(self.dispatch(self.operation(8)))
            thread = self.host._sim_hardware_command_thread
            bridge = self.host._sim_hardware_command_bridge
            late_signals = bridge._on_success, bridge._on_error, bridge._on_finished
            self.assertTrue(pump(self.slot_empty, timeout=1))
            self.assertEqual(self.ok, [8])
            self.assertTrue(thread.isRunning())
            self.assertIsNone(thread.parent())
            self.assertFalse(SimMainWindow._sim_runtime_busy(self.host))
            self.assertTrue(self.dispatch(lambda: next_gate.wait(5)))
            current = self.host._sim_hardware_command_thread
            exit_gate.set()
            self.assertTrue(pump(lambda: sip.isdeleted(thread)))
            late_signals[0](9)
            late_signals[1]("late error")
            late_signals[2]()
            self.assertIs(self.host._sim_hardware_command_thread, current)
            self.assertEqual(self.host.finished_count, 1)
        finally:
            exit_gate.set()
            next_gate.set()
        self.assertTrue(pump(self.slot_empty))
        self.assertEqual(self.ok, [8, True])
        self.assertEqual(self.err, [])
        self.assertEqual(self.host.finished_count, 2)
        self.assertTrue(pump(lambda: {"thread", "worker", "bridge"} <= self.registry.destroyed))

    def test_returned_command_waits_for_native_exit_only_when_reclaiming_thread(self):
        waits = []

        class FinishingThread(TrackedThread):
            finishing = True

            def wait(self, *args):
                waits.append(args)
                if self.finishing and args == (0,):
                    return False
                return super().wait(*args)

        self.factories.append(FinishingThread)
        self.assertTrue(self.dispatch())
        thread = self.host._sim_hardware_command_thread
        try:
            self.assertTrue(pump(lambda: self.slot_empty() and bool(waits)))
            self.assertEqual(self.ok, [1])
            self.assertFalse(thread.isRunning())
            self.assertIsNone(thread.parent())
            self.assertEqual(self.host.finished_count, 1)
        finally:
            thread.finishing = False
        self.assertTrue(pump(lambda: sip.isdeleted(thread)))
        self.assertTrue(all(args == (0,) for args in waits), waits)
        self.assertEqual(self.host.finished_count, 1)

    def test_nested_gui_loop_in_error_callback_keeps_slot_until_callback_returns(self):
        state = []

        def fail():
            raise RuntimeError("device error")

        def on_error(message):
            self.err.append(message)
            pump()  # 模拟模态框继续派发 finished 和定时器事件。
            self.host._on_sim_hardware_command_thread_finished(self.host._sim_hardware_command_thread)
            state.append((self.slot_empty(), self.host.finished_count, self.dispatch()))
            raise RuntimeError("handler bug")

        with (
            mock.patch.object(runtime, "_SIM_HARDWARE_COMMAND_RESULT_POLL_MS", 5),
            mock.patch("builtins.print") as printed,
        ):
            self.assertTrue(SimMainWindow._start_sim_hardware_command(
                self.host, fail, self.ok.append, on_error, "nested"
            ))
            self.assertTrue(pump(self.slot_empty))
        self.assertTrue(any("handler bug" in str(call) for call in printed.call_args_list))
        self.assertEqual(state, [(False, 0, False)])
        self.assertEqual(self.err, ["device error"])
        self.assertEqual(self.host.finished_count, 1)


class DispatchRecordTests(unittest.TestCase):
    def test_begin_and_void_are_mutually_exclusive(self):
        record = runtime._SimHardwareDispatch(thread=object())
        self.assertTrue(record.begin())
        self.assertFalse(record.void_if_pending())
        self.assertTrue(record.is_running)
        other = runtime._SimHardwareDispatch(thread=object())
        self.assertTrue(other.void_if_pending())
        self.assertFalse(other.begin())
        self.assertTrue(other.is_void)

    def test_begin_and_void_race_has_exactly_one_winner(self):
        for _ in range(200):
            record = runtime._SimHardwareDispatch(thread=object())
            results = []
            barrier = threading.Barrier(2)

            def worker():
                barrier.wait()
                results.append(("begin", record.begin()))

            thread = threading.Thread(target=worker)
            thread.start()
            barrier.wait()
            results.append(("void", record.void_if_pending()))
            thread.join()
            self.assertEqual(sum(1 for _name, won in results if won), 1)


class LaunchFailureTests(DispatchTestBase):
    def assert_failed_once(self, reason_text):
        self.assertTrue(pump(self.slot_empty))
        pump()
        self.assertEqual(self.ok, [])
        self.assertEqual(len(self.err), 1)
        self.assertIn(NOT_STARTED, self.err[0])
        self.assertIn(reason_text, self.err[0])
        self.assertEqual(self.op_calls, 0)
        self.assertEqual(self.host.finished_count, 1)

    def assert_can_dispatch_again(self):
        before = len(self.ok)
        self.assertTrue(self.dispatch(self.operation(99)))
        self.assertTrue(pump(self.slot_empty))
        self.assertEqual(len(self.ok), before + 1)
        self.assertEqual(self.ok[-1], 99)

    def test_exception_after_registration_before_start(self):
        calls = []

        def controls_fail_once():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("controls boom")

        self.host.update_sim_slm_controls.side_effect = controls_fail_once
        self.factories.append(TrackedThread)
        self.assertTrue(self.dispatch())
        # 引用照旧登记，出错回调和线程结束处理都要等事件循环
        self.assertIsNotNone(self.host._sim_hardware_command_thread)
        self.assertEqual(self.err, [])
        self.assert_failed_once("controls boom")
        self.assertIsNone(self.host._sim_hardware_command_worker)
        self.assertIsNone(self.host._sim_hardware_command_bridge)
        self.assertTrue(pump(lambda: {"thread", "worker"} <= self.registry.destroyed))
        self.assert_can_dispatch_again()

    def test_start_raises_rolls_back_thread_worker_and_bridge(self):
        self.factories.append(StartRaisesThread)
        self.assertTrue(self.dispatch())
        self.assertIsNotNone(self.host._sim_hardware_command_thread)
        self.assertEqual(self.err, [])
        self.assert_failed_once("start boom")
        pump(lambda: {"thread", "worker", "bridge"} <= self.registry.destroyed)
        self.assertEqual({"thread", "worker", "bridge"} - self.registry.destroyed, set())
        self.assertEqual(getattr(self.host, "_sim_hardware_command_retained", []), [])
        self.assert_can_dispatch_again()

    def test_thread_not_running_after_start(self):
        self.factories.append(NoRunThread)
        self.assertTrue(self.dispatch())
        self.assertIsNotNone(self.host._sim_hardware_command_thread)
        self.assertEqual(self.err, [])
        self.assert_failed_once("不在运行")
        self.assertTrue(pump(lambda: {"thread", "worker", "bridge"} <= self.registry.destroyed))
        self.assertEqual(getattr(self.host, "_sim_hardware_command_retained", []), [])
        self.assert_can_dispatch_again()

    def test_late_real_finished_signal_after_the_thread_object_was_deleted_does_not_raise(self):
        # 作废的线程在合成结束处理之前恰好跑完、线程对象已经被同步删除：迟到的真实 ``finished`` 回调
        # 不能再对已删除的 QThread 调 ``quit()``（会抛 RuntimeError，在 Qt 槽里可能让进程退出）。
        captured = {}
        recording_bridge = runtime._GuiCallbackBridge

        class CapturingBridge(recording_bridge):
            def __init__(self, *args, **kwargs):
                captured["on_finished"] = kwargs["on_finished"]
                super().__init__(*args, **kwargs)

        self.factories.append(NoRunThread)
        with mock.patch.object(runtime, "_GuiCallbackBridge", CapturingBridge):
            self.assertTrue(self.dispatch())
        thread = self.host._sim_hardware_command_thread
        self.assert_failed_once("不在运行")
        self.assertTrue(sip.isdeleted(thread), "合成结束处理已把线程对象删除")
        captured["on_finished"]()      # 迟到的真实 finished：不抛异常
        pump()
        self.assert_can_dispatch_again()

    def test_synthetic_error_is_delivered_before_thread_finished_handling(self):
        self.factories.append(NoRunThread)
        order = []
        self.host.update_sim_camera_action_buttons.side_effect = lambda: order.append("finished")
        SimMainWindow._start_sim_hardware_command(
            self.host, self.operation(), self.ok.append, lambda message: order.append("error"), "test"
        )
        self.assertTrue(pump(self.slot_empty))
        self.assertEqual(order, ["error", "finished"])

    def test_error_callback_exception_does_not_skip_thread_finished_handling(self):
        self.factories.append(NoRunThread)

        def bad_error(_message):
            raise RuntimeError("error handler bug")

        with mock.patch("builtins.print"):
            SimMainWindow._start_sim_hardware_command(self.host, self.operation(), self.ok.append, bad_error, "t")
            self.assertTrue(pump(self.slot_empty))
        self.assertEqual(self.host.finished_count, 1)


class StuckThreadTests(DispatchTestBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(runtime, "_SIM_HARDWARE_COMMAND_START_TIMEOUT_MS", 80)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._cleanup_stuck)

    def _cleanup_stuck(self):
        for thread in self.registry.threads:
            if isinstance(thread, StuckThread) and not sip.isdeleted(thread):
                if thread.stuck:
                    thread.stuck = False
                else:
                    thread.quit()
                    thread.wait(1000)
                thread.stuck = False
                sip.delete(thread)

    def retained(self):
        return list(getattr(self.host, "_sim_hardware_command_retained", []))

    def test_error_comes_only_after_the_timeout_and_the_thread_is_retained_not_destroyed(self):
        self.factories.append(StuckThread)
        self.assertTrue(self.dispatch())
        thread = self.host._sim_hardware_command_thread
        pump()
        self.assertEqual(self.err, [])
        self.assertIsNotNone(self.host._sim_hardware_command_thread)
        self.assertTrue(pump(lambda: len(self.err) == 1))
        self.assertIn(NOT_STARTED, self.err[0])
        self.assertIn("没有开始执行", self.err[0])
        self.assertTrue(pump(self.slot_empty))
        pump()
        self.assertEqual(self.host.finished_count, 1)
        self.assertEqual(self.ok, [])
        self.assertEqual(self.op_calls, 0)
        self.assertEqual(len(self.retained()), 1)
        self.assertNotIn("thread", self.registry.destroyed)
        self.assertFalse(sip.isdeleted(thread))
        self.assertIsNone(thread.parent())
        # 保留列表里的线程不挡路：命令槽位已空，可以再派发
        self.factories.append(QThread)
        self.assertTrue(self.dispatch(self.operation(5)))
        self.assertTrue(pump(self.slot_empty))
        self.assertEqual(self.ok, [5])
        self.assertEqual(self.host.finished_count, 2)
        self.assertEqual(len(self.retained()), 1)

    def test_late_start_does_not_execute_operation_and_thread_is_then_destroyed(self):
        self.factories.append(StuckThread)
        self.assertTrue(self.dispatch())
        thread = self.host._sim_hardware_command_thread
        self.assertTrue(pump(lambda: len(self.err) == 1 and self.slot_empty()))
        pump()
        self.assertEqual(len(self.retained()), 1)
        thread.release()
        self.assertTrue(pump(lambda: self.retained() == []))
        self.assertTrue(pump(lambda: "thread" in self.registry.destroyed))
        self.assertEqual(self.op_calls, 0)
        self.assertEqual(self.ok, [])
        self.assertEqual(len(self.err), 1)
        # 迟到的线程结束处理不再有第二次
        self.assertEqual(self.host.finished_count, 1)
        self.assertIsNone(self.host._sim_hardware_command_thread)

    def test_never_started_thread_survives_window_destruction(self):
        self.factories.append(StuckThread)
        self.assertTrue(self.dispatch())
        thread = self.host._sim_hardware_command_thread
        self.assertTrue(pump(lambda: len(self.err) == 1 and self.slot_empty()))
        pump()
        self.assertEqual(len(self.retained()), 1)
        self.host.deleteLater()
        pump()
        pump()
        self.assertFalse(sip.isdeleted(thread))
        self.assertNotIn("thread", self.registry.destroyed)

    def test_real_callbacks_ahead_of_synthetic_ones_are_handled_once(self):
        """作废之后线程立刻跑完：真实的出错回调和线程结束排在合成回调之前，结果只处理一次。"""
        self.factories.append(StuckThread)
        with mock.patch.object(runtime, "_SIM_HARDWARE_COMMAND_START_TIMEOUT_MS", 60_000):
            self.assertTrue(self.dispatch())
            thread = self.host._sim_hardware_command_thread
            record = self.host._sim_hardware_command_dispatch
            SimMainWindow._fail_sim_hardware_command_launch(self.host, record, "测试作废")
            self.assertEqual(self.err, [])
            thread.release()
            self.assertTrue(thread.wait(3000))
            self.assertTrue(pump(self.slot_empty))
            pump()
            self.assertTrue(pump(lambda: "thread" in self.registry.destroyed))
        self.assertEqual(len(self.err), 1)
        self.assertIn(NOT_STARTED, self.err[0])
        self.assertEqual(self.ok, [])
        self.assertEqual(self.op_calls, 0)
        self.assertEqual(self.host.finished_count, 1)
        self.assertEqual(self.retained(), [])
        self.assertIsNone(self.host._sim_hardware_command_thread)

    def test_void_dispatch_whose_thread_is_still_in_finish_is_retained_not_deleted_synchronously(self):
        """线程已处于 Qt 的收尾阶段（``isRunning()`` 为假、原生线程还没退完）：不能同步析构，进保留列表等它退出。"""
        self.factories.append(InFinishThread)
        deleted = []
        real_delete = sip.delete
        self.dispatch()
        thread = self.host._sim_hardware_command_thread
        worker = self.host._sim_hardware_command_worker
        self.addCleanup(self._drop_fake_worker, worker)
        with mock.patch.object(runtime.sip, "delete", side_effect=lambda obj: (deleted.append(obj), real_delete(obj))):
            self.assertTrue(pump(lambda: len(self.err) == 1 and self.slot_empty()))
            pump()
            self.assertEqual(deleted, [], "没有同步 sip.delete 任何对象")
        self.assertFalse(sip.isdeleted(thread))
        self.assertNotIn("thread", self.registry.destroyed)
        self.assertEqual([entry[0] for entry in self.retained()], [thread])
        self.assertIsNone(thread.parent())
        # 保留期间轮询不销毁它；原生线程退完（wait 返回真）后，轮询把它移出列表并销毁
        pump(timeout=0.2)
        self.assertEqual(len(self.retained()), 1)
        self.assertNotIn("thread", self.registry.destroyed)
        thread.finishing = False
        self.assertTrue(pump(lambda: self.retained() == []))
        self.assertTrue(pump(lambda: "thread" in self.registry.destroyed))
        self.assertEqual(self.host.finished_count, 1)

    def _drop_fake_worker(self, worker):
        if isinstance(worker, QtCore.QObject) and not sip.isdeleted(worker):
            worker.moveToThread(QThread.currentThread())
            sip.delete(worker)

    def test_retained_poll_uses_a_nonblocking_wait_so_finish_phase_is_not_taken_for_exited(self):
        self.factories.append(InFinishThread)
        self.dispatch()
        worker = self.host._sim_hardware_command_worker
        self.addCleanup(self._drop_fake_worker, worker)
        thread = self.host._sim_hardware_command_thread
        waits = []
        original = InFinishThread.wait

        def recording_wait(self_, *args):
            waits.append(args)
            return original(self_, *args)

        with mock.patch.object(InFinishThread, "wait", recording_wait):
            self.assertTrue(pump(lambda: len(self.retained()) == 1))
            pump(timeout=0.2)
            thread.finishing = False
            self.assertTrue(pump(lambda: self.retained() == []))
        self.assertTrue(waits)
        self.assertTrue(all(args == (0,) for args in waits), waits)

    def test_close_logic_ignores_retained_threads(self):
        """关窗只看命令槽位；保留列表里的线程不碰硬件，不挡关窗。"""
        self.factories.append(StuckThread)
        self.assertTrue(self.dispatch())
        self.assertTrue(pump(lambda: len(self.err) == 1 and self.slot_empty()))
        self.assertEqual(len(self.retained()), 1)
        self.assertFalse(SimMainWindow._sim_runtime_busy(self.host))


class _CloseHost(Host):
    closeEvent = SimMainWindow.closeEvent


class ShutterOffDispatchFailureTests(DispatchTestBase):
    """关光命令没能启动：窗口保持打开，出光状态未知，端口占用保留，下一次关窗重试能再派发。"""

    def setUp(self):
        super().setUp()
        self.controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
        self.addCleanup(self.controller.shutdown)
        self.controller.connect_slm()
        self.controller.refresh_immediate_running_orders()
        self.combo = QtWidgets.QComboBox()
        self.addCleanup(self.combo.deleteLater)
        host = _CloseHost()
        del host.stop_immediate_live_mode  # 用真实的找样品关光入口
        self.host.deleteLater()
        self.host = host
        host.ui = SimpleNamespace(cmb_SLM_immediateRO=self.combo)
        host.sim_camera_connected = False
        host.sim_slm_connected = True
        host.sim_app_config = SimpleNamespace(
            selected_laser_nm=488, backend=BackendConfig(simulation_mode=False)
        )
        host.sim_acquisition_controller = self.controller
        host.sim_immediate_ro_items = self.controller.list_immediate_dropdown_running_orders()
        host.sim_immediate_live_active = False
        host.sim_immediate_active_ro_index = None
        host.sim_immediate_active_wavelength = None
        host._immediate_pending = None
        host._immediate_pending_token = 0
        host.sim_preview_started_confirmed = False
        host.sim_preview_active = False
        host.sim_preview_stop_in_progress = False
        host.start_sim_preview = mock.Mock()
        host.refresh_immediate_ro_dropdown()
        for patcher in (
            mock.patch.object(SimMainWindow, "_async_sim_hardware_available", return_value=True),
            mock.patch.object(SimMainWindow, "_schedule_close_retry", return_value=True),
            mock.patch.object(QtWidgets.QMessageBox, "warning"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _laser_on(self):
        ro_index = self.host.sim_immediate_ro_items[0]["index"]
        self.controller.activate_immediate_running_order(int(ro_index), 488)
        self.host.sim_immediate_live_active = True
        self.host.sim_immediate_active_ro_index = ro_index
        self.host.sim_immediate_active_wavelength = 488
        self.host._sim_alignment_owned = True
        self.assertTrue(self.controller.is_immediate_live_engaged)

    def _close_once(self):
        event = mock.Mock()
        self.host.closeEvent(event)
        return event

    def test_alignment_off_command_not_started_keeps_window_open_and_retry_turns_laser_off(self):
        for factory in (StartRaisesThread, NoRunThread, StuckThread):
            with self.subTest(factory=factory.__name__):
                self.err.clear()
                self.host._sim_stage_position_closing = False
                self.host._sim_alignment_fault = False
                self.host.update_sim_camera_action_buttons.reset_mock()
                self._laser_on()
                self.factories.append(factory)
                with mock.patch.object(runtime, "_SIM_HARDWARE_COMMAND_START_TIMEOUT_MS", 60):
                    event = self._close_once()
                    event.ignore.assert_called_once()
                    event.accept.assert_not_called()
                    self.assertTrue(pump(lambda: self.slot_empty() and self.host._sim_alignment_fault))
                    pump()
                # 激光还亮着：出光状态未知，端口占用保留，不能误以为已经关了
                self.assertTrue(self.controller.is_immediate_live_engaged)
                self.assertTrue(self.host._sim_alignment_owned)
                self.assertTrue(self.host._sim_alignment_fault)
                self.assertTrue(self.host._sim_stage_position_closing)
                # 关窗路径照常安排重试
                self.assertGreaterEqual(SimMainWindow._schedule_close_retry.call_count, 1)

                # 下一次关窗：关光命令真的派发出去，关光成功
                event = self._close_once()
                event.ignore.assert_called()
                self.assertTrue(pump(self.slot_empty))
                pump()
                self.assertFalse(self.controller.is_immediate_live_engaged)
                self.assertFalse(self.host._sim_alignment_owned)
                self.assertFalse(self.host._sim_alignment_fault)
                # 之后的关窗不再需要关光命令
                self.host._sim_stage_position_closing = False

    def test_find_sample_laser_off_not_started_goes_through_its_own_error_handler(self):
        for factory in (StartRaisesThread, NoRunThread, StuckThread):
            with self.subTest(factory=factory.__name__):
                self.host._sim_preview_pattern_stop_failed = False
                self.host._sim_alignment_owned = False
                self._laser_on()
                self.host._sim_alignment_owned = False
                self.factories.append(factory)
                with mock.patch.object(runtime, "_SIM_HARDWARE_COMMAND_START_TIMEOUT_MS", 60):
                    self.assertIs(self.host.stop_immediate_live_mode(), False)
                    self.assertFalse(self.slot_empty())
                    self.assertTrue(pump(lambda: self.slot_empty() and self.host._sim_preview_pattern_stop_failed))
                    pump()
                # 现有出错处理：保留 GUI 的出光状态，留待重试，不误清
                self.assertTrue(self.host._sim_preview_pattern_stop_failed)
                self.assertTrue(self.host.sim_immediate_live_active)
                self.assertTrue(self.controller.is_immediate_live_engaged)
                # 重试：这次命令派发得出去，关光成功
                self.host.stop_immediate_live_mode()
                self.assertTrue(pump(self.slot_empty))
                pump()
                self.assertFalse(self.controller.is_immediate_live_engaged)
                self.assertFalse(self.host.sim_immediate_live_active)


if __name__ == "__main__":
    unittest.main()
