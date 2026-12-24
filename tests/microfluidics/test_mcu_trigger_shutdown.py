"""单片机线程在关窗、停止和手动断开时的三处改动（第二步，用户 12-09 授权，只改这三处）。

1. 准入：界面线程直接调用 ``close_admission()`` 关掉“接受新一轮”，之后 ``slot_btn_triggerCapture``
   什么都不发（不发背景更新、不写串口、不发录像触发、不安排定时），返回 ``False``；
   ``slot_finish_ROI_processing`` 的 Capture ROI 分支据此不再启动 trapped ROI 识别。关窗前已排进
   单片机线程队列、关窗后才执行的识别结果同样接不了单；单片机线程卡在串口写入时，关准入也不等串口。
2. ``slot_shutdown`` 与 3. ``slot_btn_portConnect`` 的断开分支：先递增代次，作废还没到点的定时步骤；
   串口开着就直接 ``write()`` 一条 OFF（``FF FF``），不调用 ``clear()``，从写入开始最多等 200 ms 写完，
   再照原来的顺序关串口、发信号。失败（抛异常、``write()`` 返回 -1 或短写、串口报错、等待超时）只记日志，
   照常关闭；串口没打开时一个字节都不写。

假串口 ``FakeSerialPort`` 按顺序记下 ``write``/``flush``/``clear``/``clearError``/``waitForBytesWritten``/
``close``，并模拟主机的发送队列：``write()`` 接受的字节先排队，``waitForBytesWritten`` 把它们“发到线上”
（``transmitted``），``clear()`` 和 ``close()`` 丢掉还没发出的字节。``errorOccurred`` 是真的 ``pyqtSignal``。
worker 的日志是 ``print``，用 ``capsys`` 断言。
"""

from __future__ import annotations

import os
import threading
import time
from unittest import mock

# 只用 offscreen 平台，不在桌面上弹出任何东西；外部已指定平台时不覆盖。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PyQt5 import QtCore, QtTest, QtWidgets  # noqa: E402
from PyQt5.QtCore import Q_ARG, QMetaObject, QObject, Qt, pyqtSignal, pyqtSlot  # noqa: E402
from PyQt5.QtSerialPort import QSerialPort  # noqa: E402

from control_wangbo.MCUTriggerThread import (  # noqa: E402
    MCU_CMD_CAPTURE,
    MCU_CMD_OFF,
    MCU_CMD_RELEASE,
    MCU_CMD_RELEASE_SORT,
    MCU_TIME_CONTINUOUS,
    MCUTriggerThread,
    MCUTriggerWorker,
)

CAPTURE_TIME_MS = 5
RELEASE_TIME_MS = 250
SORT_TIME_MS = 10
OFF_FRAME = bytes([MCU_CMD_OFF, MCU_TIME_CONTINUOUS])
CAPTURE_FRAME = bytes([MCU_CMD_CAPTURE, CAPTURE_TIME_MS])
RELEASE_FRAME = bytes([MCU_CMD_RELEASE, RELEASE_TIME_MS])
CONTINUOUS_RELEASE_FRAME = bytes([MCU_CMD_RELEASE, MCU_TIME_CONTINUOUS])
OFF_WAIT_LIMIT_MS = 200

REFUSED_TEXT = "不再接受新一轮 Capture"
NOT_OPEN_TEXT = "串口没有打开，不发送 OFF"
SUCCESS_TEXT = "OFF（FF FF）已写完"
FAILURE_TEXT = "OFF 发送失败"

MCU_PARAMETERS = {
    "runModel": 2,
    "spb_triggerCapture_time": CAPTURE_TIME_MS,
    "spb_triggerRelease_time": RELEASE_TIME_MS,
    "spb_triggerSort_time": SORT_TIME_MS,
    "spb_triggerFunction_time": 1,
    "trapFrames": 3,
    "trapBalance_Time": 1,
    "isTarget": False,
}
# main.py 打开串口时发的参数；串口已连接（MCUPort_state == 1）时再发一次就走断开分支。
PORT_PARAMETER = {"comPort": "COM9", "baud": "115200", "data": "8", "stop": "1", "check": "0"}

RECORDED_SIGNALS = (
    "signal_sCMOS_BgUpdata_captureTrigger",
    "signal_sendTriggerforVideoSaving",
    "signal_setImageProcessingWay_MCUThread",
    "signal_set_auto_processing_way",
    "signal_auto_capture_held",
    "signal_auto_run_finished",
    "signal_btn_triggerCapture_finish",
    "signal_btn_triggerRelease_finish",
    "signal_closeVideoSavingModel",
    "signal_btn_portConnect_MCU_state",
    "signal_shutdown_finished",
)


@pytest.fixture(scope="module")
def qapp():
    return QtCore.QCoreApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def mcu_threads():
    """测试里启动的单片机线程；测试失败时也在这里停掉，不留下还在运行的 QThread。"""
    threads = []
    yield threads
    for thread in threads:
        if thread.isRunning():
            thread.stop(wait=True, timeout_ms=3000)
        if thread.isRunning():
            thread.quit()
            thread.wait(3000)


class FakeSerialPort(QObject):
    """假串口：按顺序记下调用，模拟主机的发送队列和串口的错误状态。"""

    errorOccurred = pyqtSignal(int)

    def __init__(
        self,
        *,
        is_open=True,
        error=QSerialPort.NoError,
        error_string="",
        write_result=None,
        wait_behavior=None,
    ):
        super().__init__()
        self.calls = []
        self.writes = []
        self.pending = bytearray()
        self.transmitted = bytearray()
        self.open_state = is_open
        self.error_value = int(error)
        self.error_string = error_string
        # None：整帧接受；整数：write() 的返回值；异常对象：write() 抛出它。
        self.write_result = write_result
        # wait_behavior(port, msecs) -> bool；None 时一次把发送队列全部发出。
        self.wait_behavior = wait_behavior
        self.on_write = None
        self.pending_at_close = None
        # 设成一个 threading.Event 时，下一次 write() 卡到它置位为止。
        self.write_gate = None
        self.write_entered = threading.Event()

    def isOpen(self):
        return self.open_state

    def error(self):
        return self.error_value

    def errorString(self):
        return self.error_string

    def raise_error(self, code, text):
        self.error_value = int(code)
        self.error_string = text
        self.errorOccurred.emit(int(code))

    def clearError(self):
        self.calls.append(("clearError",))
        # 和 Qt 一样：复位也发一次 errorOccurred(NoError)。
        self.raise_error(QSerialPort.NoError, "")

    def clear(self):
        self.calls.append(("clear",))
        # Windows 上 clear() 清掉发送缓冲、中止在途写入：还没发出的字节丢了。
        self.pending.clear()
        return True

    def write(self, frame):
        frame = bytes(frame)
        self.calls.append(("write", frame))
        self.writes.append(frame)
        if self.on_write is not None:
            self.on_write(frame)
        gate = self.write_gate
        if gate is not None:
            self.write_gate = None
            self.write_entered.set()
            gate.wait(5)
        result = self.write_result
        if isinstance(result, BaseException):
            raise result
        accepted = len(frame) if result is None else int(result)
        if accepted > 0:
            self.pending += frame[:accepted]
        return accepted

    def flush(self):
        self.calls.append(("flush",))
        return True

    def bytesToWrite(self):
        return len(self.pending)

    def waitForBytesWritten(self, msecs):
        self.calls.append(("waitForBytesWritten", msecs))
        if self.wait_behavior is not None:
            return self.wait_behavior(self, msecs)
        return self.drain()

    def drain(self, count=None):
        """把发送队列里的字节“发到线上”；返回这次有没有发出字节。"""
        count = len(self.pending) if count is None else min(count, len(self.pending))
        self.transmitted += self.pending[:count]
        del self.pending[:count]
        return count > 0

    def close(self):
        self.calls.append(("close",))
        # 关串口时还没发出的字节被截断。
        self.pending_at_close = bytes(self.pending)
        self.pending.clear()
        self.open_state = False

    def call_names(self):
        return [call[0] for call in self.calls]


def drain_one_byte_per_wait(port, msecs):
    """每次等待只发出一个字节：worker 要循环等到发送队列排空。"""
    return port.drain(1)


def wait_until_timeout(port, msecs):
    """一直发不出去：等满给定时间，像 Windows 上那样把错误状态改写成 TimeoutError。"""
    time.sleep(msecs / 1000.0)
    port.raise_error(QSerialPort.TimeoutError, "Operation timed out")
    return False


def device_error_then_timeout(port, msecs):
    """等待中先报设备错误，之后又等到超时：最后的错误状态被改写成 TimeoutError。"""
    port.raise_error(QSerialPort.ResourceError, "设备被拔出")
    port.raise_error(QSerialPort.TimeoutError, "Operation timed out")
    return False


class SignalLog:
    """用直接连接记下 worker 发出的信号（在哪个线程发就在哪个线程记）。"""

    def __init__(self, worker):
        self._lock = threading.Lock()
        self.events = []
        for name in RECORDED_SIGNALS:
            getattr(worker, name).connect(self._recorder(name), type=Qt.DirectConnection)

    def _recorder(self, name):
        def record(*args):
            with self._lock:
                self.events.append((name, args))

        return record

    def names(self):
        with self._lock:
            return [name for name, _args in self.events]

    def clear(self):
        with self._lock:
            self.events.clear()


class WorkerThreadGate(QObject):
    """搬进单片机线程：``block()`` 让该线程卡在一个槽里；``mark()`` 执行时，排在它前面的事件都处理完了。"""

    def __init__(self):
        super().__init__()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.marked = threading.Event()

    @pyqtSlot()
    def block(self):
        self.entered.set()
        self.release.wait(5)

    @pyqtSlot()
    def mark(self):
        self.marked.set()


class RoiResultSender(QObject):
    """在测试线程里发识别结果，排队送进单片机线程（和高速相机的 ``signal_finishROIProcessing`` 一样）。"""

    finished = pyqtSignal(int, int, int)


def make_worker(*, with_port=True, **port_options):
    """在测试线程里直接构造 worker：参数已收到，串口按“已连接”注入假串口。"""
    worker = MCUTriggerWorker()
    worker.slot_MCU_updata_receive_parameter(dict(MCU_PARAMETERS))
    port = FakeSerialPort(**port_options) if with_port else None
    worker.MCUSerialPort = port
    worker.MCUPort_state = 1
    return worker, port


def start_mcu_thread(mcu_threads, port):
    """用真实的 ``MCUTriggerThread`` 跑 worker，假串口和卡住用的 gate 都搬进该线程。"""
    thread = MCUTriggerThread()
    mcu_threads.append(thread)
    worker = thread.worker
    worker.slot_MCU_updata_receive_parameter(dict(MCU_PARAMETERS))
    worker.MCUSerialPort = port
    worker.MCUPort_state = 1
    port.moveToThread(thread)
    gate = WorkerThreadGate()
    gate.moveToThread(thread)
    thread.start()
    return thread, worker, gate


def wait_until(predicate, timeout_seconds):
    deadline = time.monotonic() + timeout_seconds
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        QtTest.QTest.qWait(10)
    return True


def process_events_for(ms):
    """处理事件，直到在它之后排的 ``ms`` 毫秒单次定时器到点：比它早到点的定时器都已处理过。"""
    fired = []
    QtCore.QTimer.singleShot(int(ms), Qt.PreciseTimer, lambda: fired.append(True))
    assert wait_until(lambda: fired, 5.0), "定时器没有到点"


def stop_by_shutdown(worker):
    worker.slot_shutdown()


def stop_by_disconnect(worker):
    worker.slot_btn_portConnect(dict(PORT_PARAMETER))


STOPS = [
    pytest.param(stop_by_shutdown, id="slot_shutdown"),
    pytest.param(stop_by_disconnect, id="portConnect_disconnect"),
]


def assert_closed_as_usual(stop, worker, port, log):
    """不论 OFF 成败，都照常关串口、置状态、发信号。"""
    assert worker.MCUPort_state == 0
    if port is not None:
        assert port.open_state is False
        assert port.receivers(port.errorOccurred) == 0, "OFF 结束后错误记录函数没有断开"
    if stop is stop_by_shutdown:
        assert worker._stopping is True
        assert log.names().count("signal_shutdown_finished") == 1
        assert ("signal_btn_portConnect_MCU_state", (2,)) in log.events
    else:
        assert worker._stopping is False
        assert log.events[-1] == ("signal_btn_portConnect_MCU_state", (2,))
        assert "signal_shutdown_finished" not in log.names()


def off_lines(output):
    return [line for line in output.splitlines() if "OFF" in line]


# ---------------------------------------------------------------- 准入


def test_capture_refused_after_close_admission_sends_nothing(qapp, capsys):
    worker, port = make_worker()
    log = SignalLog(worker)

    with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot") as single_shot:
        # 关准入之前：照旧发背景更新、写 Capture、发录像触发、安排收尾定时，返回 True。
        assert worker.slot_btn_triggerCapture() is True
        assert port.writes == [CAPTURE_FRAME]
        assert log.names() == ["signal_sCMOS_BgUpdata_captureTrigger", "signal_sendTriggerforVideoSaving"]
        assert single_shot.call_count == 1

        worker.close_admission()
        port.calls.clear()
        port.writes.clear()
        log.clear()
        single_shot.reset_mock()
        capsys.readouterr()

        assert worker.slot_btn_triggerCapture() is False

    assert port.calls == []
    assert log.events == []
    single_shot.assert_not_called()
    assert REFUSED_TEXT in capsys.readouterr().out


def test_capture_roi_result_after_close_admission_does_not_start_trapped_roi(qapp):
    worker, port = make_worker()
    log = SignalLog(worker)

    with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot"):
        worker.slot_set_auto_session(41, 1)
        assert ("signal_set_auto_processing_way", (41, 0)) in log.events
        worker.close_admission()
        port.calls.clear()
        port.writes.clear()
        log.clear()

        worker.slot_finish_auto_ROI_processing(41, 0, 1)

    assert port.calls == []
    assert set(log.events) <= {
        ("signal_set_auto_processing_way", (41, -1)),
        ("signal_auto_run_finished", (41,)),
    }



def test_close_admission_leaves_steps_already_in_progress_running(qapp):
    """Closing capture admission must allow an already-started explicit Release to finish."""
    worker, port = make_worker()
    log = SignalLog(worker)

    worker.slot_btn_triggerRelease()
    worker.close_admission()

    assert wait_until(lambda: "signal_btn_triggerRelease_finish" in log.names(), 5.0)
    assert port.writes == [RELEASE_FRAME]



@pytest.mark.parametrize("close_admission", [True, False], ids=["closed_while_queued", "control_open"])
def test_capture_result_queued_before_close_and_run_after_close(qapp, capsys, mcu_threads, close_admission):
    """关窗前入队、关窗后执行：单片机线程卡在一个槽里时排进 Capture ROI 结果，关准入后再放开。"""
    port = FakeSerialPort()
    thread, worker, gate = start_mcu_thread(mcu_threads, port)
    log = SignalLog(worker)
    sender = RoiResultSender()
    sender.finished.connect(worker.slot_finish_auto_ROI_processing)
    QMetaObject.invokeMethod(worker, "slot_set_auto_session", Qt.BlockingQueuedConnection, Q_ARG(int, 41), Q_ARG(int, 1))
    log.clear()

    QMetaObject.invokeMethod(gate, "block", Qt.QueuedConnection)
    assert gate.entered.wait(5), "单片机线程没有进入卡住的槽"
    sender.finished.emit(41, 0, 1)
    if close_admission:
        worker.close_admission()
    gate.release.set()
    QMetaObject.invokeMethod(gate, "mark", Qt.QueuedConnection)
    assert gate.marked.wait(5), "排着的识别结果没有处理完"

    if close_admission:
        assert port.writes == []
        assert set(log.events) <= {
            ("signal_set_auto_processing_way", (41, -1)),
            ("signal_auto_run_finished", (41,)),
        }
        assert REFUSED_TEXT in capsys.readouterr().out
    else:
        assert port.writes == [CAPTURE_FRAME]
        assert ("signal_set_auto_processing_way", (41, 1)) in log.events

    # 单片机线程照旧停止：先发 OFF，再关串口。
    assert thread.stop(wait=True, timeout_ms=3000)
    assert port.writes[-1] == OFF_FRAME
    assert port.call_names()[-1] == "close"
    if close_admission:
        assert port.writes == [OFF_FRAME]


def test_close_admission_does_not_wait_for_a_stuck_serial_write(qapp, capsys, mcu_threads):
    """串口写入卡住：单片机线程正在写一轮已接单的 Capture，关准入不等串口；排在后面的结果接不了单。"""
    port = FakeSerialPort()
    release_write = threading.Event()
    port.write_gate = release_write
    thread, worker, gate = start_mcu_thread(mcu_threads, port)
    log = SignalLog(worker)
    sender = RoiResultSender()
    sender.finished.connect(worker.slot_finish_auto_ROI_processing)
    QMetaObject.invokeMethod(worker, "slot_set_auto_session", Qt.BlockingQueuedConnection, Q_ARG(int, 41), Q_ARG(int, 1))
    log.clear()

    try:
        sender.finished.emit(41, 0, 1)
        assert port.write_entered.wait(5), "Capture 没有走到串口写入"
        sender.finished.emit(41, 0, 1)

        closer = threading.Thread(target=worker.close_admission, daemon=True)
        started = time.monotonic()
        closer.start()
        closer.join(1.0)
        assert not closer.is_alive(), "关准入在等卡住的串口写入"
        assert time.monotonic() - started < 1.0
    finally:
        release_write.set()

    QMetaObject.invokeMethod(gate, "mark", Qt.QueuedConnection)
    assert gate.marked.wait(5), "排着的识别结果没有处理完"
    assert port.writes == [CAPTURE_FRAME]
    assert log.events.count(("signal_set_auto_processing_way", (41, 1))) == 1

    assert thread.stop(wait=True, timeout_ms=3000)
    assert port.writes == [CAPTURE_FRAME, OFF_FRAME]


# ---------------------------------------------------------------- 停止和断开时先发 OFF


@pytest.mark.parametrize("stop", STOPS)
def test_stop_during_release_sends_off_before_close_and_drops_pending_callback(qapp, capsys, stop):
    """Stopping during a Release pulse sends OFF and invalidates its completion callback."""
    worker, port = make_worker()
    log = SignalLog(worker)
    state_at_off = []

    def on_write(frame):
        if frame == OFF_FRAME:
            state_at_off.append((worker._generation, worker._stopping))

    port.on_write = on_write
    worker.slot_btn_triggerRelease()
    assert port.writes == [RELEASE_FRAME]
    generation = worker._generation

    stop(worker)

    names = port.call_names()
    off_at = port.calls.index(("write", OFF_FRAME))
    close_at = names.index("close")
    assert off_at < close_at
    assert "waitForBytesWritten" in names[off_at:close_at], "关串口之前没有等 OFF 写完"
    assert "clear" not in names[off_at:close_at]
    assert port.pending_at_close == b""
    assert bytes(port.transmitted) == RELEASE_FRAME + OFF_FRAME
    # 先递增代次作废定时步骤，再在置 _stopping 之前写 OFF。
    assert state_at_off == [(generation + 1, False)]

    # 处理事件超过切换定时器的到点时间：没有切换帧，也没有 Release 完成信号。
    process_events_for(RELEASE_TIME_MS + 150)
    assert port.writes == [RELEASE_FRAME, OFF_FRAME]
    assert "signal_btn_triggerRelease_finish" not in log.names()
    output = capsys.readouterr().out
    assert SUCCESS_TEXT in output
    assert FAILURE_TEXT not in output
    assert_closed_as_usual(stop, worker, port, log)


@pytest.mark.parametrize("stop", STOPS)
def test_stop_during_continuous_rinse_release_sends_off(qapp, stop):
    worker, port = make_worker()
    log = SignalLog(worker)
    worker.slot_btn_rinseChannelRelease()
    assert port.writes == [CONTINUOUS_RELEASE_FRAME]
    stop(worker)
    assert bytes(port.transmitted) == CONTINUOUS_RELEASE_FRAME + OFF_FRAME
    assert port.calls.index(("write", OFF_FRAME)) < port.call_names().index("close")
    assert_closed_as_usual(stop, worker, port, log)


@pytest.mark.parametrize("stop", STOPS)
def test_stop_while_previous_frame_is_still_queued_keeps_order_without_clear(qapp, capsys, stop):
    """前一帧还没发完时停止：OFF 排在它后面，不清缓冲，循环等到发送队列排空。"""
    worker, port = make_worker(wait_behavior=drain_one_byte_per_wait)
    log = SignalLog(worker)
    with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot"):
        assert worker.slot_btn_triggerCapture() is True
    assert port.bytesToWrite() == 2
    port.calls.clear()

    stop(worker)

    names = port.call_names()
    assert "clear" not in names
    assert port.writes == [CAPTURE_FRAME, OFF_FRAME]
    assert bytes(port.transmitted) == CAPTURE_FRAME + OFF_FRAME
    waits = [call[1] for call in port.calls if call[0] == "waitForBytesWritten"]
    assert len(waits) == 4
    assert 0 < waits[0] <= OFF_WAIT_LIMIT_MS
    assert waits == sorted(waits, reverse=True), "每次只等剩下的时间"
    assert names.index("close") > names.index("waitForBytesWritten")
    assert port.pending_at_close == b""
    output = capsys.readouterr().out
    assert SUCCESS_TEXT in output
    assert_closed_as_usual(stop, worker, port, log)


@pytest.mark.parametrize("stop", STOPS)
def test_old_serial_error_is_logged_and_cleared_before_off(qapp, capsys, stop):
    """串口带着旧错误：先记日志、clearError() 复位再写；OFF 完整写入并排空就判为成功。"""
    worker, port = make_worker(error=QSerialPort.WriteError, error_string="上一次写入失败")
    log = SignalLog(worker)

    stop(worker)

    names = port.call_names()
    assert names.index("clearError") < names.index("write")
    assert port.writes == [OFF_FRAME]
    assert bytes(port.transmitted) == OFF_FRAME
    assert port.pending_at_close == b""
    output = capsys.readouterr().out
    old_error_lines = [line for line in output.splitlines() if "旧错误" in line]
    assert len(old_error_lines) == 1
    assert "WriteError" in old_error_lines[0]
    assert "上一次写入失败" in old_error_lines[0]
    assert SUCCESS_TEXT in output
    assert FAILURE_TEXT not in output
    assert_closed_as_usual(stop, worker, port, log)


@pytest.mark.parametrize("stop", STOPS)
def test_device_error_during_wait_is_logged_even_after_timeout_overwrites_it(qapp, capsys, stop):
    """等待中先报设备错误、之后又超时：最后的错误状态是 TimeoutError，日志写的是那个设备错误。"""
    worker, port = make_worker(wait_behavior=device_error_then_timeout)
    log = SignalLog(worker)

    stop(worker)

    assert port.error() == QSerialPort.TimeoutError
    output = capsys.readouterr().out
    failures = [line for line in output.splitlines() if FAILURE_TEXT in line]
    assert len(failures) == 1
    assert "ResourceError" in failures[0]
    assert "设备被拔出" in failures[0]
    assert "超时" not in failures[0]
    assert SUCCESS_TEXT not in output
    assert_closed_as_usual(stop, worker, port, log)


FAILURE_CASES = [
    pytest.param({"write_result": -1}, "write() 返回 -1", id="write_returns_minus_one"),
    pytest.param({"write_result": 1}, "短写", id="short_write"),
    pytest.param({"write_result": RuntimeError("模拟串口异常")}, "抛出异常", id="write_raises"),
    pytest.param({"wait_behavior": wait_until_timeout}, "等待写完超时", id="wait_timeout"),
]


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize(("port_options", "kind"), FAILURE_CASES)
def test_off_failures_are_logged_by_kind_and_close_as_usual(qapp, capsys, stop, port_options, kind):
    worker, port = make_worker(**port_options)
    log = SignalLog(worker)

    started = time.perf_counter()
    stop(worker)
    elapsed = time.perf_counter() - started

    assert port.writes == [OFF_FRAME]
    assert "clear" not in port.call_names()
    output = capsys.readouterr().out
    failures = [line for line in output.splitlines() if FAILURE_TEXT in line]
    assert len(failures) == 1, off_lines(output)
    assert kind in failures[0]
    assert SUCCESS_TEXT not in output
    if kind == "短写":
        assert "1/2" in failures[0]
    if kind == "抛出异常":
        assert "RuntimeError" in failures[0] and "模拟串口异常" in failures[0]
    if kind == "等待写完超时":
        waits = [call[1] for call in port.calls if call[0] == "waitForBytesWritten"]
        assert waits and sum(waits) <= OFF_WAIT_LIMIT_MS
        assert 0.15 <= elapsed < 1.0
        assert "截断" in failures[0]
        assert port.pending_at_close == OFF_FRAME
    else:
        assert "waitForBytesWritten" not in port.call_names()
        assert elapsed < 0.15
    assert_closed_as_usual(stop, worker, port, log)


@pytest.mark.parametrize("stop", STOPS)
@pytest.mark.parametrize("port_state", ["no_port", "port_closed"])
def test_no_byte_is_written_when_the_port_is_not_open(qapp, capsys, stop, port_state):
    if port_state == "no_port":
        worker, port = make_worker(with_port=False)
    else:
        worker, port = make_worker(is_open=False)
    log = SignalLog(worker)

    stop(worker)

    if port is not None:
        assert port.calls == []
        assert port.writes == []
    output = capsys.readouterr().out
    assert NOT_OPEN_TEXT in output
    assert SUCCESS_TEXT not in output
    assert FAILURE_TEXT not in output
    assert worker.MCUPort_state == 0
    if stop is stop_by_shutdown:
        assert log.names().count("signal_shutdown_finished") == 1
    else:
        assert log.events[-1] == ("signal_btn_portConnect_MCU_state", (2,))


def test_port_connect_disconnect_branch_sends_off_before_closing_in_worker_thread(qapp, capsys, mcu_threads):
    """槽级测试：和 main.py 一样经 ``signal_btn_portConnect`` 排队送进单片机线程，已连接时走断开分支。"""
    port = FakeSerialPort()
    thread, worker, gate = start_mcu_thread(mcu_threads, port)
    worker.signal_btn_portConnect.connect(worker.slot_btn_portConnect)
    log = SignalLog(worker)

    worker.signal_btn_portConnect.emit(dict(PORT_PARAMETER))
    assert wait_until(lambda: ("signal_btn_portConnect_MCU_state", (2,)) in log.events, 5.0), "断开分支没有执行"

    assert port.call_names() == ["write", "flush", "waitForBytesWritten", "close"]
    assert port.writes == [OFF_FRAME]
    assert bytes(port.transmitted) == OFF_FRAME
    assert worker.MCUPort_state == 0
    assert port.receivers(port.errorOccurred) == 0

    # 之后停止线程：串口已关，不再写任何字节。
    assert thread.stop(wait=True, timeout_ms=3000)
    assert port.writes == [OFF_FRAME]
    output = capsys.readouterr().out
    assert SUCCESS_TEXT in output
    assert NOT_OPEN_TEXT in output
