"""关窗时序的两条组合测试：迟到的模式切换在真实排队下落后于 -1；准入在 quiesce 开始前就已关好。

背景：``test_mf_close_hooks`` 里图像处理替身和窗口在同一个线程，界面线程发 -1 是同线程直接调用，
单片机线程发 0 是跨线程排队；真实应用里图像处理对象在高速相机线程里，两边都是排队。
``_close_system_quiesce`` 的正确性依赖两件事，这里分别用真实的线程和真实的排队验证：

1. **迟到的 0 落后于 -1**：图像处理替身搬进一个真实的 ``QThread``，让该线程卡在一个槽里，单片机线程
   先投递一个 0（排在队列里），再走真实的 ``_close_system_requested`` → 置位关闭标志 →
   ``_close_system_quiesce``（先断开三条连接再发 -1）；quiesce 发 -1 的同一刻，单片机线程又投递一个 0
   （模拟“发 -1 之后、断开之前”的那个窗口：如果先发 -1 再断开，这个 0 会排到 -1 后面）。
   放开线程后，图像处理收到的最后一个模式必须是 -1，-1 之后没有 0；断开之后单片机线程再发的 0 到不了。
   对照组：不走 quiesce（不断开）时，-1 之后单片机线程发的 0 确实会到，说明这个测试看得见排序问题。
2. **准入关得够早**：单片机线程换成真实的 ``MCUTriggerThread``（假串口），线程先卡住，排进一个
   Capture ROI 结果，再走真实的 ``closeEvent``；在 ``_close_system_quiesce`` 的第一步（断开连接）里放开
   单片机线程，让排着的结果在 quiesce 进行中被执行：它不能接单（假串口没有收到 Capture 帧、没有发出
   “启动 trapped ROI 识别”的模式 1）；并且关闭标志置位时准入已经关了（``close_admission`` 在置位之前调用）。
   对照组：不关窗时同样的结果会发 Capture、启动 trapped ROI 识别。

协作关系：
    上游：pytest、PyQt5；环境类和替身从 ``test_main_window_hooks_integration``、``test_mcu_trigger_shutdown`` 导入
    （后者只读）。下游：``control_wangbo.main.MainWindow``、``control_wangbo.MCUTriggerThread``。
"""

from __future__ import annotations

import types
from unittest import mock

import pytest
from PyQt5.QtCore import Q_ARG, QMetaObject, QThread, Qt
from PyQt5.QtSerialPort import QSerialPort

from control_wangbo.MCUTriggerThread import MCUTriggerThread
from tests.sim_main_window_support import wait_for_qt_condition

from .main_window_support import patch_main_window_global
from .test_main_window_hooks_integration import (  # noqa: F401  (fixtures: app, harness, legacy_main)
    FakeFastCamera,
    FakeImageProcessor,
    app,
    harness,
    legacy_main,
)
from .test_mcu_trigger_shutdown import FakeSerialPort, SignalLog, WorkerThreadGate

# 测试线程和对象留到进程结束，不在测试中途销毁（对象里有刚结束的线程）。
_KEEP_ALIVE: list = []


def mark_closing(window):
    window._sim_stage_position_closing = True


class OpenablePort(FakeSerialPort):
    """能被真实 ``slot_btn_portConnect`` 当串口打开的假串口：设置口参数什么都不做，``open`` 总是成功。"""

    def setPortName(self, name):
        pass

    def setBaudRate(self, value):
        pass

    def setDataBits(self, value):
        pass

    def setStopBits(self, value):
        pass

    def setParity(self, value):
        pass

    def open(self, mode):
        self.open_state = True
        return True


def post_mode_from_mcu_thread(worker, mode, session=41):
    """让单片机线程发一次“切换识别模式”并等它发完（模式已排进接收方的队列）。"""
    QMetaObject.invokeMethod(worker, "emit_mode_switch", Qt.BlockingQueuedConnection, Q_ARG(int, session), Q_ARG(int, mode))


def pass_marker(gate):
    """让 gate 所在线程处理完排在它前面的全部事件。"""
    gate.marked.clear()
    QMetaObject.invokeMethod(gate, "mark", Qt.QueuedConnection)
    assert gate.marked.wait(5), "排着的事件没有处理完"


# ---- 1. 迟到的模式切换在真实排队下落后于 -1 ----

class ProcessorThreadEnv:
    """图像处理替身所在的真实 ``QThread``，以及让它卡住的 gate。"""

    def __init__(self):
        self.thread = QThread()
        self.processor = None
        self.gate = WorkerThreadGate()
        self.gate.moveToThread(self.thread)
        self.thread.start()
        _KEEP_ALIVE.extend([self.thread, self.gate])

    def make_camera(self, harness, camera_para):
        """``FastCameraThread.FastCameraThread`` 的替身工厂：图像处理对象搬进自己的线程。"""
        camera = FakeFastCamera(harness, camera_para)
        processor = FakeImageProcessor()  # 不带父对象才能搬线程
        processor.moveToThread(self.thread)
        camera.image_processor = processor
        self.processor = processor
        _KEEP_ALIVE.append(processor)
        return camera

    def block(self):
        QMetaObject.invokeMethod(self.gate, "block", Qt.QueuedConnection)
        assert self.gate.entered.wait(5), "图像处理线程没有进入卡住的槽"

    def release(self):
        self.gate.release.set()

    def stop(self):
        self.gate.release.set()
        self.thread.quit()
        self.thread.wait(3000)


@pytest.fixture
def processor_thread(harness):
    env = ProcessorThreadEnv()
    harness.stack.enter_context(patch_main_window_global(
        "FastCameraThread",
        types.SimpleNamespace(FastCameraThread=lambda camera_para: env.make_camera(harness, camera_para)),
    ))
    try:
        yield env
    finally:
        env.stop()


def connect_with_threaded_processor(harness, window, env):
    mcu, camera = harness.connect_mcu_and_camera(window)
    assert camera.image_processor is env.processor
    assert env.processor.thread() is env.thread, "图像处理对象没有在自己的线程里"
    env.processor.ways.clear()
    return mcu.worker, env.processor


def test_late_mode_zero_cannot_override_final_minus_one_during_quiesce(harness, processor_thread):
    window = harness.build_window()
    worker, processor = connect_with_threaded_processor(harness, window, processor_thread)
    window.btn_runScreenCell_continue_function()
    session = window._mf_auto_run_id
    assert wait_for_qt_condition(lambda: processor.auto_ways[-1:] == [(session, 0)], 3)
    processor.ways.clear()
    # Tagged mode is a direct, thread-safe state update; legacy local -1 is
    # queued. Block the processor event loop to make the ordering explicit.
    processor_thread.block()
    post_mode_from_mcu_thread(worker, 0, session)
    assert processor.ways == [0]

    zero_posts = []

    def mcu_posts_zero_when_minus_one_is_sent(mode):
        if mode == -1:
            post_mode_from_mcu_thread(worker, 0, session)
            zero_posts.append(mode)

    window.signal_setImageProcessingWay_UIThread.connect(mcu_posts_zero_when_minus_one_is_sent)

    window._close_system_requested()
    mark_closing(window)
    window._close_system_quiesce()
    assert zero_posts and all(mode == -1 for mode in zero_posts)
    assert processor.ways[0] == 0 and set(processor.ways[1:]) == {-1}  # Direct tagged stop before queue drains.
    assert processor.auto_ways[-1] == (window._mf_auto_run_id, -1)
    processor_thread.release()
    pass_marker(processor_thread.gate)
    assert processor.ways[-1] == -1 and set(processor.ways[1:]) == {-1}
    stopped_ways = list(processor.ways)  # Final local barrier delivered last.

    # Even mode updates emitted after the processor queue has drained cannot
    # reopen recognition after quiesce.
    post_mode_from_mcu_thread(worker, 0, session)
    pass_marker(processor_thread.gate)
    assert processor.ways == stopped_ways


def test_without_quiesce_a_zero_posted_after_minus_one_does_arrive(harness, processor_thread):
    window = harness.build_window()
    worker, processor = connect_with_threaded_processor(harness, window, processor_thread)
    window.btn_runScreenCell_continue_function()
    session = window._mf_auto_run_id
    assert wait_for_qt_condition(lambda: processor.auto_ways[-1:] == [(session, 0)], 3)
    processor.ways.clear()
    processor_thread.block()

    window.signal_setImageProcessingWay_UIThread.emit(-1)
    processor_thread.release()
    pass_marker(processor_thread.gate)
    assert processor.ways == [-1]

    post_mode_from_mcu_thread(worker, 0, session)
    assert processor.ways == [-1, 0]


# ---- 2. 准入关得够早 ----

class RealMcuEnv:
    """把窗口连的单片机线程换成真实的 ``MCUTriggerThread``（假串口、卡住线程用的 gate 都搬进该线程）。"""

    def __init__(self):
        self.thread = None
        self.port = None
        self.gate = None

    def make_thread(self):
        thread = MCUTriggerThread()
        port = OpenablePort(is_open=False)
        port.moveToThread(thread)
        gate = WorkerThreadGate()
        gate.moveToThread(thread)
        thread.worker.MCUSerialPort = port
        self.thread, self.port, self.gate = thread, port, gate
        _KEEP_ALIVE.extend([thread, port, gate])
        return thread


@pytest.fixture
def real_mcu(harness):
    env = RealMcuEnv()
    harness.stack.enter_context(patch_main_window_global(
        "MCUTriggerThread", types.SimpleNamespace(MCUTriggerThread=env.make_thread),
    ))
    return env


def connect_real_mcu(harness, window, env):
    """点 Connect：真实单片机线程“打开”假串口并报告状态 1，GUI 接着连上（替身）高速相机，参数下发到 worker。"""
    window.ui.btn_portConnect.click()
    assert wait_for_qt_condition(lambda: harness.camera_events == ["start"], 5), "单片机连上后高速相机没有启动"
    thread = window.MCUTriggerThread
    assert thread is env.thread and isinstance(thread, MCUTriggerThread) and thread.isRunning()
    worker = thread.worker
    assert wait_for_qt_condition(lambda: hasattr(worker, "send_data_capture"), 5), "参数没有下发到单片机线程"
    return worker


def queue_capture_roi_result_behind_a_blocked_mcu_thread(window, env):
    """单片机线程卡住后，排进一个 Capture ROI 的识别结果（高速相机的 ``signal_finishROIProcessing``）。"""
    QMetaObject.invokeMethod(env.gate, "block", Qt.QueuedConnection)
    assert env.gate.entered.wait(5), "单片机线程没有进入卡住的槽"
    window.FastCameraThread.image_processor.signal_finish_auto_ROI_processing.emit(window._mf_auto_run_id, 0, 1)


def test_capture_roi_result_is_accepted_when_nothing_is_closing(harness, real_mcu):
    """对照组：不关窗时排着的 Capture ROI 结果会发 Capture 帧、启动 trapped ROI 识别。"""
    window = harness.build_window()
    worker = connect_real_mcu(harness, window, real_mcu)
    window.btn_runScreenCell_continue_function()
    session = window._mf_auto_run_id
    assert wait_for_qt_condition(lambda: window.FastCameraThread.image_processor.auto_ways[-1:] == [(session, 0)], 3)
    log = SignalLog(worker)
    queue_capture_roi_result_behind_a_blocked_mcu_thread(window, real_mcu)

    real_mcu.gate.release.set()
    pass_marker(real_mcu.gate)

    assert real_mcu.port.writes == [worker.send_data_capture]
    assert ("signal_set_auto_processing_way", (session, 1)) in log.events

    window.disconnection_MCU_camera_function()
    assert wait_for_qt_condition(lambda: window.MCUTriggerThread is None, 5)


def test_admission_is_closed_before_quiesce_runs_a_queued_capture_roi_result(harness, real_mcu, legacy_main):
    window = harness.build_window()
    worker = connect_real_mcu(harness, window, real_mcu)
    port, gate = real_mcu.port, real_mcu.gate
    window.btn_runScreenCell_continue_function()
    session = window._mf_auto_run_id
    assert wait_for_qt_condition(lambda: window.FastCameraThread.image_processor.auto_ways[-1:] == [(session, 0)], 3)
    log = SignalLog(worker)

    # 记下关准入时关闭标志是什么状态：关窗第一次进入时应当先关准入，后置位。
    flag_when_admission_closed = []
    original_close_admission = worker.close_admission

    def spy_close_admission():
        flag_when_admission_closed.append(getattr(window, "_sim_stage_position_closing", False))
        original_close_admission()

    worker.close_admission = spy_close_admission

    queue_capture_roi_result_behind_a_blocked_mcu_thread(window, real_mcu)

    observed = {}
    original_disconnect = legacy_main._disconnect_signal_slot

    def disconnect_and_run_queued_result(owner, signal_name, slot):
        # 这是 quiesce 的第一步：此刻关闭标志应已置位、准入应已关；放开单片机线程，让排着的结果在这里被执行。
        if "first_step" not in observed:
            observed["first_step"] = signal_name
            observed["closing_flag"] = window._sim_stage_position_closing
            with worker._admission_lock:
                observed["accepting_new_rounds"] = worker._accepting_new_rounds
            gate.release.set()
            pass_marker(gate)
            observed["writes_after_result"] = list(port.writes)
            observed["events_after_result"] = list(log.events)
        return original_disconnect(owner, signal_name, slot)

    with mock.patch.object(legacy_main, "_disconnect_signal_slot", disconnect_and_run_queued_result):
        window.close()

    assert observed.get("first_step"), "quiesce 没有走到断开连接这一步"
    # 关闭标志置位时准入已经关了：关准入在置位之前（置位时 spy 看到的标志是 False），quiesce 开始时准入是关的。
    assert flag_when_admission_closed == [False]
    assert observed["closing_flag"] is True
    assert observed["accepting_new_rounds"] is False
    # quiesce 进行中放行的 Capture ROI 结果没有接单：没写 Capture 帧、没发背景更新和录像触发、没启动 trapped ROI 识别。
    assert observed["writes_after_result"] == []
    assert set(observed["events_after_result"]) <= {
        ("signal_set_auto_processing_way", (session, -1)),
        ("signal_auto_run_finished", (session,)),
    }
    assert wait_for_qt_condition(lambda: not window.isVisible(), 10), "窗口没有关掉"
    assert worker.send_data_capture not in port.writes
    assert ("signal_set_auto_processing_way", (session, 1)) not in log.events
