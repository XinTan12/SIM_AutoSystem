"""Cell capture ownership: real worker/GUI, Qt event loop, fake serial and camera only."""
from __future__ import annotations

import importlib
from unittest import mock

import pytest
from PyQt5.QtCore import pyqtSlot
from PyQt5.QtSerialPort import QSerialPort
from PyQt5.QtTest import QTest

from .test_main_window_hooks_integration import app, harness, legacy_main  # noqa: F401
from .test_mcu_trigger_shutdown import FakeSerialPort, make_worker, qapp  # noqa: F401
from tests.sim_main_window_support import wait_for_qt_condition


CAPTURE = bytes.fromhex("FE 19")
RELEASE = bytes.fromhex("FB 1D")
SORT = bytes.fromhex("F7 07")
OFF = bytes.fromhex("FF FF")


def _parameters(mode):
    return {
        "runModel": mode,
        "spb_triggerCapture_time": 25,
        "spb_triggerRelease_time": 29,
        "spb_triggerSort_time": 7,
        "spb_triggerFunction_time": 60,
        "trapFrames": 3,
        "trapBalance_Time": 20,
        "isTarget": False,
    }


@pytest.mark.parametrize("mode", [1, 2])
@pytest.mark.parametrize("confirmed", [True, False])
def test_auto_capture_holds_indefinitely_without_release(qapp, mode, confirmed):
    worker, port = make_worker()
    worker.slot_MCU_updata_receive_parameter(_parameters(mode))
    held = []
    worker.signal_auto_capture_held.connect(lambda session, success, eligible: held.append((session, success, eligible)))
    worker.slot_set_auto_session(11, mode)
    worker.slot_finish_auto_ROI_processing(11, 0, 0)
    assert port.writes == [CAPTURE]
    worker.slot_finish_auto_ROI_processing(11, 1, int(confirmed))
    assert wait_for_qt_condition(lambda: held == [(11, confirmed, True)], 2)
    # Inject duplicate ROI messages and delayed results from the old Function/Release path.
    worker.slot_finish_auto_ROI_processing(11, 1, int(confirmed))
    worker.slot_finish_auto_ROI_processing(11, 7, -1)
    worker.slot_finish_auto_ROI_processing(11, 7, 1)
    worker.slot_finish_auto_ROI_processing(11, 2, 0)
    worker.slot_finish_ROI_processing(7, -1)
    worker.slot_finish_ROI_processing(7, 1)
    worker.slot_finish_ROI_processing(2, 0)
    QTest.qWait(250)
    assert port.writes == [CAPTURE]
    # Explicit release still writes the previously configured 29 ms protocol.
    worker.slot_btn_triggerRelease()
    assert port.writes == [CAPTURE, RELEASE]
    QTest.qWait(50)
    worker.slot_shutdown()
    assert port.writes[-1] == OFF


@pytest.fixture
def serial_window(harness, monkeypatch):
    """Existing test harness prevents ALL real hardware adapter construction."""
    mcu = importlib.import_module("control_wangbo.MCUTriggerThread")
    ports = []

    class Serial(FakeSerialPort):
        ReadWrite = QSerialPort.ReadWrite
        NoError = QSerialPort.NoError
        TimeoutError = QSerialPort.TimeoutError
        Input = QSerialPort.Input

        def __init__(self, parent):
            super().__init__(is_open=False)
            self.setParent(parent)
            self.name = ""
            self.settings = {}
            ports.append(self)

        def setPortName(self, name):
            self.name = name

        def portName(self):
            return self.name

        def setBaudRate(self, val):
            self.settings["baud"] = int(val)

        def setDataBits(self, val):
            self.settings["data"] = int(val)

        def setStopBits(self, val):
            self.settings["stop"] = int(val)

        def setParity(self, val):
            self.settings["parity"] = int(val)

        def open(self, mode):
            assert self.name == "COM-test"
            assert mode == self.ReadWrite
            self.open_state = True
            return True

        def flush(self):
            self.calls.append(("flush",))
            self.drain()
            return True

        def clear(self, direction=QSerialPort.AllDirections):
            if direction != QSerialPort.Input:
                return super().clear()
            return True

    harness.ports = ["COM-test"]
    harness.camera_names = ["MV-FAKE-A"]
    monkeypatch.setattr(mcu, "QSerialPort", Serial)
    monkeypatch.setattr(harness.main, "MCUTriggerThread", mcu)
    window = harness.build_window()
    ui = window.ui
    ui.cmb_singleChip.setCurrentIndex(0)
    ui.spb_triggerCapture_time.setValue(25)
    ui.spb_triggerRelease_time.setValue(29)
    assert not hasattr(ui, "spb_triggerReleaseSort_time")
    assert not hasattr(ui, "btn_triggerReleaseSort")
    ui.spb_triggerSort_time.setValue(7)
    ui.spb_triggerFunction_time.setValue(60)
    ui.spb_trapBalance_Time.setValue(20)
    ui.btn_portConnect.click()
    assert wait_for_qt_condition(lambda: ui.btn_triggerCapture.isEnabled(), 5)
    assert window.FastCameraThread is not None
    assert len(ports) == 1
    try:
        yield window, ports[0]
    finally:
        if window.MCUTriggerThread is not None:
            window.ui.btn_portConnect.click()
            assert wait_for_qt_condition(lambda: window.MCUTriggerThread is None, 5)


def _assert_bytes(port, expected):
    assert wait_for_qt_condition(lambda: bytes(port.transmitted) == expected, 3), port.writes


def _start_auto(window, mode):
    ui = window.ui
    if not window.btn_enterImageProcessingModel_state:
        ui.btn_enterImageProcessingModel.click()
    run = ui.btn_runScreenCell_single if mode == 1 else ui.btn_runScreenCell_continue
    assert run.isEnabled()
    run.click()
    session = window._mf_auto_run_id
    processor = window.FastCameraThread.image_processor
    assert wait_for_qt_condition(lambda: (session, 0) in processor.auto_ways, 2)
    return run, session, processor


@pytest.mark.parametrize("mode", [1, 2])
@pytest.mark.parametrize("confirmed", [True, False])
def test_real_gui_automatic_capture_allows_explicit_restart_without_release(serial_window, mode, confirmed):
    window, port = serial_window
    ui = window.ui
    ui.chb_isTarget.setChecked(confirmed)
    run, session, processor = _start_auto(window, mode)

    processor.signal_finish_auto_ROI_processing.emit(session, 0, 0)
    _assert_bytes(port, CAPTURE)
    assert wait_for_qt_condition(lambda: (session, 1) in processor.auto_ways, 2)
    processor.signal_finish_auto_ROI_processing.emit(session, 1, int(confirmed))
    assert wait_for_qt_condition(
        lambda: not window.btn_runScreenCell_continue_state and not window.btn_runScreenCell_single_state,
        2,
    )
    assert window._mf_capture_held
    # No stale automatic result, old raw result, checkbox change, or expired Function may release.
    ui.chb_isTarget.setChecked(not confirmed)
    for way, state in [(7, -1), (7, 1), (2, 0), (1, int(confirmed))]:
        processor.signal_finish_auto_ROI_processing.emit(session, way, state)
        processor.signal_finishROIProcessing.emit(way, state)
    QTest.qWait(250)
    assert bytes(port.transmitted) == CAPTURE
    # The occupied/possibly occupied trap is retained, but an explicit new Run
    # must start a fresh capture session without automatic Release.
    assert ui.btn_autoSort.isEnabled()
    assert ui.btn_runScreenCell_single.isEnabled()
    assert ui.btn_runScreenCell_continue.isEnabled()
    run.click()
    next_session = window._mf_auto_run_id
    assert next_session > session
    assert wait_for_qt_condition(lambda: (next_session, 0) in processor.auto_ways, 2)
    assert not ui.btn_autoSort.isEnabled()
    # Neither stale results nor waiting alone may issue a second Capture.
    for way, state in [(0, 0), (1, 1), (2, 0), (3, 1)]:
        processor.signal_finish_auto_ROI_processing.emit(session, way, state)
    QTest.qWait(100)
    assert bytes(port.transmitted) == CAPTURE
    processor.signal_finish_auto_ROI_processing.emit(next_session, 0, 0)
    _assert_bytes(port, CAPTURE * 2)
    assert wait_for_qt_condition(lambda: (next_session, 1) in processor.auto_ways, 2)
    processor.signal_finish_auto_ROI_processing.emit(next_session, 1, int(confirmed))
    assert wait_for_qt_condition(lambda: ui.btn_autoSort.isEnabled(), 2)
    assert window._mf_capture_held
    assert ui.btn_runScreenCell_single.isEnabled()
    assert ui.btn_runScreenCell_continue.isEnabled()
    QTest.qWait(200)
    assert bytes(port.transmitted) == CAPTURE * 2

    assert ui.btn_triggerRelease.isEnabled()
    ui.btn_triggerRelease.click()
    assert not ui.btn_runScreenCell_single.isEnabled()
    assert not ui.btn_runScreenCell_continue.isEnabled()
    _assert_bytes(port, CAPTURE * 2 + RELEASE)
    assert wait_for_qt_condition(lambda: ui.btn_triggerRelease.isEnabled(), 2)
    assert wait_for_qt_condition(lambda: not window._mf_capture_held, 2)
    assert run.isEnabled()
    ui.btn_portConnect.click()
    assert wait_for_qt_condition(lambda: window.MCUTriggerThread is None, 5)
    assert bytes(port.transmitted) == CAPTURE * 2 + RELEASE + OFF


@pytest.mark.parametrize("mode", [1, 2])
@pytest.mark.parametrize("takeover", [True, False])
def test_real_gui_stop_or_manual_takeover_rejects_stale_auto_roi(serial_window, mode, takeover):
    window, port = serial_window
    ui = window.ui
    run, session, processor = _start_auto(window, mode)
    processor.signal_finish_auto_ROI_processing.emit(session, 0, 0)
    _assert_bytes(port, CAPTURE)
    assert wait_for_qt_condition(lambda: (session, 1) in processor.auto_ways, 2)

    if not takeover:
        run.click()  # stop the active automatic round while trapped ROI is pending
    assert ui.btn_triggerCapture.isEnabled()
    ui.btn_triggerCapture.click()  # manual capture cannot inherit old automatic actions
    _assert_bytes(port, CAPTURE * 2)
    assert wait_for_qt_condition(
        lambda: not window.btn_runScreenCell_continue_state and not window.btn_runScreenCell_single_state,
        2,
    )
    for way, state in [(1, 1), (1, 0), (7, -1), (7, 1), (2, 0), (0, 0)]:
        processor.signal_finish_auto_ROI_processing.emit(session, way, state)
        processor.signal_finishROIProcessing.emit(way, state)
    QTest.qWait(250)
    assert bytes(port.transmitted) == CAPTURE * 2

    # Pulse timeout alone does not send OFF or RELEASE. A repeated explicit capture remains possible.
    ui.btn_triggerCapture.click()
    _assert_bytes(port, CAPTURE * 3)
    QTest.qWait(60)
    assert bytes(port.transmitted) == CAPTURE * 3
    ui.btn_triggerRelease.click()
    _assert_bytes(port, CAPTURE * 3 + RELEASE)
    assert wait_for_qt_condition(lambda: not window._mf_capture_held, 2)
    ui.btn_portConnect.click()
    assert wait_for_qt_condition(lambda: window.MCUTriggerThread is None, 5)
    assert bytes(port.transmitted) == CAPTURE * 3 + RELEASE + OFF



def test_real_gui_manual_capture_pulse_and_function_wait_never_release(serial_window):
    window, port = serial_window
    ui = window.ui
    ui.btn_triggerCapture.click()
    _assert_bytes(port, CAPTURE)
    QTest.qWait(100)
    assert bytes(port.transmitted) == CAPTURE
    for checked in (False, True):
        ui.chb_isTarget.setChecked(checked)
        assert ui.btn_triggerFunction.isEnabled()
        ui.btn_triggerFunction.click()
        assert wait_for_qt_condition(lambda: ui.btn_triggerFunction.isEnabled(), 2)
        QTest.qWait(100)
        assert bytes(port.transmitted) == CAPTURE
    ui.btn_triggerCapture.click()
    _assert_bytes(port, CAPTURE * 2)
    QTest.qWait(100)
    ui.btn_triggerRelease.click()
    _assert_bytes(port, CAPTURE * 2 + RELEASE)
    assert wait_for_qt_condition(lambda: ui.btn_triggerRelease.isEnabled(), 2)
    ui.btn_portConnect.click()
    assert wait_for_qt_condition(lambda: window.MCUTriggerThread is None, 5)
    assert bytes(port.transmitted) == CAPTURE * 2 + RELEASE + OFF


@pytest.mark.parametrize("mode", [1, 2])
@pytest.mark.parametrize("takeover", [True, False])
def test_queued_capture_result_cannot_cross_gui_stop_admission(serial_window, mode, takeover):
    """Old capture result already in the MCU queue must not issue FE after Stop."""
    import threading
    from PyQt5.QtCore import QObject, QMetaObject, Qt

    class Gate(QObject):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()

        @pyqtSlot()
        def block(self):
            self.entered.set()
            self.release.wait(5)

    window, port = serial_window
    ui = window.ui
    run, session, processor = _start_auto(window, mode)
    gate = Gate()
    gate.moveToThread(window.MCUTriggerThread)
    QMetaObject.invokeMethod(gate, "block", Qt.QueuedConnection)
    try:
        assert gate.entered.wait(2)
        # Queue the old ROI result while the MCU cannot process it. The
        # subsequent GUI stop/session update must revoke the old ticket
        # synchronously, not just queue another callback behind it.
        processor.signal_finish_auto_ROI_processing.emit(session, 0, 0)
        if takeover:
            ui.btn_triggerCapture.click()
        else:
            run.click()
        assert not window.btn_runScreenCell_continue_state
        assert not window.btn_runScreenCell_single_state
        assert not bytes(port.transmitted)
    finally:
        gate.release.set()
    QTest.qWait(250)
    expected = CAPTURE if takeover else b""
    assert bytes(port.transmitted) == expected, port.writes
    # Keep gate alive until queued work has drained; it owns no hardware.
    ui.btn_portConnect.click()
    assert wait_for_qt_condition(lambda: window.MCUTriggerThread is None, 5)
    assert bytes(port.transmitted) == expected + OFF


@pytest.mark.parametrize("write_result", [-1, 0])
def test_known_manual_release_write_failure_preserves_hold_and_allows_retry(serial_window, write_result):
    """A rejected serial write cannot silently clear the GUI/worker hold latch."""
    window, port = serial_window
    ui = window.ui
    ui.btn_enterImageProcessingModel.click()
    ui.btn_triggerCapture.click()
    _assert_bytes(port, CAPTURE)
    assert wait_for_qt_condition(lambda: ui.btn_triggerCapture.isEnabled(), 2)
    assert window._mf_capture_held

    fail_frame = RELEASE

    def reject_selected_frame(frame):
        port.write_result = write_result if frame == fail_frame else None

    port.on_write = reject_selected_frame
    action = ui.btn_triggerRelease
    assert action.isEnabled()
    action.click()
    assert wait_for_qt_condition(lambda: fail_frame in port.writes, 2)
    assert wait_for_qt_condition(
        lambda: window._mf_manual_release_pending is None and action.isEnabled(), 2
    ), "Known write failure must restore manual retry controls"
    expected = CAPTURE
    QTest.qWait(100)
    assert bytes(port.transmitted) == expected
    assert window._mf_capture_held, "Host-rejected release cannot count as completed"
    assert not ui.btn_runScreenCell_single.isEnabled()
    assert not ui.btn_runScreenCell_continue.isEnabled()
    assert not window.btn_runScreenCell_single_state
    assert not window.btn_runScreenCell_continue_state

    # Retry after the port recovers. Only a valid, explicitly requested
    # Release sequence may clear hold and enable a fresh automatic Run.
    port.on_write = None
    port.write_result = None
    action.click()
    tail = RELEASE
    _assert_bytes(port, expected + tail)
    assert wait_for_qt_condition(lambda: not window._mf_capture_held, 2)
    assert ui.btn_runScreenCell_single.isEnabled()
    assert ui.btn_runScreenCell_continue.isEnabled()
    assert not window.btn_runScreenCell_single_state
    assert not window.btn_runScreenCell_continue_state
    ui.btn_portConnect.click()
    assert wait_for_qt_condition(lambda: window.MCUTriggerThread is None, 5)
    assert bytes(port.transmitted) == expected + tail + OFF


def _held_sort_worker(timers=None):
    worker, port = make_worker()
    worker.slot_MCU_updata_receive_parameter(_parameters(1))
    worker.slot_set_auto_session(11, 1)
    worker.slot_finish_auto_ROI_processing(11, 0, 0)
    worker.slot_finish_auto_ROI_processing(11, 1, 1)
    if timers is not None:
        while worker._capture_pulse_pending:
            timers.pop(0)[1]()
    else:
        assert wait_for_qt_condition(lambda: not worker._capture_pulse_pending, 2)
    return worker, port


def _start_held_sort_worker(worker, session=12):
    worker.advance_auto_admission(session)
    worker.slot_set_auto_session(session, 3)


def test_auto_sort_requires_held_cell_and_explicit_session(qapp):
    worker, port = make_worker()
    completed = []
    worker.signal_auto_sort_finished.connect(lambda *args: completed.append(args))
    _start_held_sort_worker(worker)
    worker.slot_finish_auto_ROI_processing(12, 2, 0)
    worker.slot_finish_auto_ROI_processing(12, 3, 1)
    assert port.writes == []
    assert completed[0][:3] == (12, False, False)


@pytest.mark.parametrize("sort_hit", [True, False])
@pytest.mark.parametrize("early", [True, False])
def test_held_sort_starts_recognition_immediately_and_uses_independent_sort_pulse(qapp, sort_hit, early):
    timers = []
    with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot",
                    side_effect=lambda ms, _type, callback: timers.append((ms, callback))):
        worker, port = _held_sort_worker(timers)
        modes, results = [], []
        worker.signal_set_auto_processing_way.connect(lambda *args: modes.append(args))
        worker.signal_auto_sort_finished.connect(lambda *args: results.append(args))
        _start_held_sort_worker(worker)
        assert modes == [(12, 2)]
        assert port.writes == [CAPTURE]
        # Old sessions, unexpected results, and duplicate release results cannot issue commands.
        worker.slot_finish_auto_ROI_processing(11, 2, 0)
        worker.slot_finish_auto_ROI_processing(12, 3, 1)
        worker.slot_finish_auto_ROI_processing(12, 2, 1)
        assert port.writes == [CAPTURE]
        worker.slot_finish_auto_ROI_processing(12, 2, 0)
        worker.slot_finish_auto_ROI_processing(12, 2, 0)
        assert port.writes == [CAPTURE, RELEASE]
        assert modes == [(12, 2), (12, 3)]
        assert [ms for ms, _ in timers] == [29]
        if not early:
            timers.pop(0)[1]()
        worker.slot_finish_auto_ROI_processing(12, 3, int(sort_hit))
        if sort_hit:
            worker.slot_finish_auto_ROI_processing(12, 3, 1)
            assert port.writes == [CAPTURE, RELEASE, SORT]
            assert modes[-1] == (12, 3)
            assert [ms for ms, _ in timers] == ([29, 7] if early else [7])
            # Sort ends first; keep Release pending even if Collected finds the cell.
            timers.pop(-1)[1]()
            assert modes[-1] == (12, 4)
            worker.slot_finish_auto_ROI_processing(12, 4, 1)
        else:
            assert port.writes == [CAPTURE, RELEASE]
        if early:
            assert not results
            assert worker._auto_sort_session == 12
            assert worker._auto_sort_pulse_pending
            timers.pop(0)[1]()
        assert not timers
        assert modes[-1] == (12, -1)
        assert len(results) == 1 and results[0][:3] == (12, False, False)
        worker.slot_finish_auto_ROI_processing(12, 3, 1)
        assert port.writes == [CAPTURE, RELEASE] + ([SORT] if sort_hit else [])


def test_auto_sort_release_timer_can_finish_before_long_sort_pulse(qapp):
    timers = []
    with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot",
                    side_effect=lambda ms, _type, callback: timers.append((ms, callback))):
        worker, port = _held_sort_worker(timers)
        worker.sortTime = 100
        modes, results = [], []
        worker.signal_set_auto_processing_way.connect(lambda *args: modes.append(args))
        worker.signal_auto_sort_finished.connect(lambda *args: results.append(args))
        _start_held_sort_worker(worker)
        worker.slot_finish_auto_ROI_processing(12, 2, 0)
        assert modes[-1] == (12, 3)
        worker.slot_finish_auto_ROI_processing(12, 3, 1)
        assert port.writes == [CAPTURE, RELEASE, bytes.fromhex("F7 64")]
        assert [ms for ms, _ in timers] == [29, 100]
        timers.pop(0)[1]()
        assert modes[-1] == (12, 3)
        assert worker._auto_sort_pulse_pending and not results
        # Early Collected and duplicate Sort results must not advance the state.
        worker.slot_finish_auto_ROI_processing(12, 4, 1)
        worker.slot_finish_auto_ROI_processing(12, 3, 1)
        assert not results
        assert port.writes == [CAPTURE, RELEASE, bytes.fromhex("F7 64")]
        timers.pop(0)[1]()
        assert modes[-1] == (12, 4)
        worker.slot_finish_auto_ROI_processing(12, 4, 1)
        assert results[0][:3] == (12, False, False)
        assert modes[-1] == (12, -1)


@pytest.mark.parametrize("stage", ["release_roi", "release_pulse", "sort_roi", "sort_pulse", "overlap"])
def test_stopping_held_sort_cancels_every_subsequent_stage(qapp, stage):
    timers = []
    with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot",
                    side_effect=lambda ms, _type, callback: timers.append((ms, callback))):
        worker, port = _held_sort_worker(timers)
        results, modes = [], []
        worker.signal_auto_sort_finished.connect(lambda *args: results.append(args))
        worker.signal_set_auto_processing_way.connect(lambda *args: modes.append(args))
        _start_held_sort_worker(worker)
        if stage != "release_roi":
            worker.slot_finish_auto_ROI_processing(12, 2, 0)
        if stage in ("sort_roi", "sort_pulse"):
            timers.pop(0)[1]()
        if stage in ("sort_pulse", "overlap"):
            worker.slot_finish_auto_ROI_processing(12, 3, 1)
        expected = list(port.writes)
        # Revoke immediately, even while the queued Stop has yet to reach the MCU worker.
        worker.advance_auto_admission(13)
        worker.slot_finish_auto_ROI_processing(12, 2, 0)
        worker.slot_finish_auto_ROI_processing(12, 3, 1)
        worker.slot_set_auto_session(13, 0)
        if stage == "overlap":
            timers.pop(-1)[1]()  # Short Sort pulse ends before Release.
            assert not results and worker._auto_sort_pulse_pending
        for _, callback in timers:
            callback()
        assert port.writes == expected
        assert modes[-1] == (13, -1)
        held = stage == "release_roi"
        assert len(results) == 1 and results[0][:3] == (13, held, held)


@pytest.mark.parametrize("failed_stage", ["release", "sort", "early_sort"])
def test_auto_sort_short_write_requires_manual_recovery(qapp, failed_stage):
    timers = []
    with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot",
                    side_effect=lambda ms, _type, callback: timers.append((ms, callback))):
        worker, port = _held_sort_worker(timers)
        results = []
        worker.signal_auto_sort_finished.connect(lambda *args: results.append(args))
        _start_held_sort_worker(worker)
        if failed_stage == "release":
            port.write_result = 1
            worker.slot_finish_auto_ROI_processing(12, 2, 0)
        else:
            worker.slot_finish_auto_ROI_processing(12, 2, 0)
            if failed_stage == "sort":
                timers.pop(0)[1]()
            port.write_result = 1
            worker.slot_finish_auto_ROI_processing(12, 3, 1)
            if failed_stage == "early_sort":
                assert not results
                assert worker._auto_sort_pulse_pending
                timers.pop(0)[1]()
        assert timers == []
        assert results[0][:3] == (12, True, False)
        expected = list(port.writes)
        _start_held_sort_worker(worker, 13)
        assert results[-1][:3] == (13, True, False)
        assert port.writes == expected


def test_auto_sort_drains_serial_bytes_before_pulse_timers(qapp):
    timers = []
    with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot",
                    side_effect=lambda ms, _type, callback: timers.append((ms, callback))):
        worker, port = _held_sort_worker(timers)
        port.wait_behavior = lambda fake, _ms: fake.drain(1)
        port.calls.clear()
        _start_held_sort_worker(worker)
        worker.slot_finish_auto_ROI_processing(12, 2, 0)
        assert bytes(port.transmitted) == CAPTURE + RELEASE
        assert port.bytesToWrite() == 0
        assert "clear" not in port.call_names()
        assert [ms for ms, _ in timers] == [29]
        timers.pop(0)[1]()
        worker.slot_finish_auto_ROI_processing(12, 3, 1)
        assert bytes(port.transmitted) == CAPTURE + RELEASE + SORT
        assert port.bytesToWrite() == 0
        assert "clear" not in port.call_names()
        assert [ms for ms, _ in timers] == [7]


@pytest.mark.parametrize("phase", ["previous_frame", "release_frame"])
def test_auto_sort_drain_timeout_cannot_start_the_next_roi(qapp, phase):
    timers = []
    with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot",
                    side_effect=lambda ms, _type, callback: timers.append((ms, callback))):
        worker, port = _held_sort_worker(timers)
        results, modes = [], []
        worker.signal_auto_sort_finished.connect(lambda *args: results.append(args))
        worker.signal_set_auto_processing_way.connect(lambda *args: modes.append(args))
        worker._OFF_DRAIN_TIMEOUT_MS = 5

        def drain_previous_only(fake, _ms):
            if phase == "release_frame" and fake.writes[-1] == CAPTURE:
                return fake.drain()
            return False

        port.wait_behavior = drain_previous_only
        if phase == "previous_frame":
            port.pending.extend(b"\xaa\xbb")  # simulate an earlier accepted frame in the host buffer
        _start_held_sort_worker(worker)
        worker.slot_finish_auto_ROI_processing(12, 2, 0)
        expected = [CAPTURE, RELEASE] if phase == "release_frame" else [CAPTURE]
        assert port.writes == expected
        assert timers == []
        assert (12, 3) not in modes
        assert results[0][:3] == (12, True, False)


def test_stop_during_drain_of_previous_frame_revokes_new_release(qapp):
    worker, port = _held_sort_worker()
    _start_held_sort_worker(worker)
    port.pending.extend(b"\xaa\xbb")

    def stop_before_new_write(fake, _ms):
        worker.advance_auto_admission(13)
        return fake.drain()

    port.wait_behavior = stop_before_new_write
    worker.slot_finish_auto_ROI_processing(12, 2, 0)
    assert port.writes == [CAPTURE]
    worker.slot_set_auto_session(13, 0)
    assert worker._auto_sort_session is None
    assert worker._cell_held


def test_early_trapped_confirmation_does_not_allow_sort_before_capture_pulse_finishes(qapp):
    timers = []
    with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot",
                    side_effect=lambda ms, _type, callback: timers.append((ms, callback))):
        worker, port = make_worker()
        worker.slot_MCU_updata_receive_parameter(_parameters(1))
        worker.slot_set_auto_session(11, 1)
        worker.slot_finish_auto_ROI_processing(11, 0, 0)
        worker.slot_finish_auto_ROI_processing(11, 1, 1)
        assert worker._capture_pulse_pending
        _start_held_sort_worker(worker, 12)
        worker.slot_finish_auto_ROI_processing(12, 2, 0)
        assert port.writes == [CAPTURE]
        # Even if the initially pending bytes drain just before the original timer,
        # wait the full configured capture duration after verifying transmission.
        port.drain()
        assert timers[0][0] == 25
        timers.pop(0)[1]()
        assert worker._capture_pulse_pending
        _start_held_sort_worker(worker, 13)
        worker.slot_finish_auto_ROI_processing(13, 2, 0)
        assert port.writes == [CAPTURE]
        assert timers[0][0] == 25
        timers.pop(0)[1]()
        assert not worker._capture_pulse_pending
        _start_held_sort_worker(worker, 14)
        assert worker._auto_state == "await_release_roi"


@pytest.mark.parametrize("capture_mode,hit", [(1, True), (2, False)])
def test_real_gui_explicit_auto_sort_only_processes_the_held_cell(serial_window, capture_mode, hit):
    window, port = serial_window
    ui = window.ui
    assert not ui.btn_autoSort.isEnabled()
    run, session, processor = _start_auto(window, capture_mode)
    processor.signal_finish_auto_ROI_processing.emit(session, 0, 0)
    _assert_bytes(port, CAPTURE)
    assert wait_for_qt_condition(lambda: (session, 1) in processor.auto_ways, 2)
    processor.signal_finish_auto_ROI_processing.emit(session, 1, 1)
    assert wait_for_qt_condition(lambda: ui.btn_autoSort.isEnabled(), 2)
    assert run.isEnabled()
    assert bytes(port.transmitted) == CAPTURE
    # The fourth Trigger Control row regulates an independent sort pulse.
    assert ui.grp_triggerControl.isAncestorOf(ui.spb_triggerSort_time)
    assert ui.grp_triggerControl.isAncestorOf(ui.btn_autoSort)
    ui.spb_triggerSort_time.setValue(17)
    ui.spb_triggerRelease_time.setValue(200)
    ui.btn_autoSort.click()
    sort_session = window._mf_auto_run_id
    assert sort_session > session
    assert wait_for_qt_condition(lambda: (sort_session, 2) in processor.auto_ways, 2)
    assert not ui.btn_triggerRelease.isEnabled()
    assert not ui.btn_runScreenCell_single.isEnabled()
    assert not ui.btn_runScreenCell_continue.isEnabled()
    assert ui.btn_autoSort.isEnabled()  # Stop Sort remains reachable
    processor.signal_finish_auto_ROI_processing.emit(session, 2, 0)
    processor.signal_finish_auto_ROI_processing.emit(sort_session, 2, 0)
    expected = CAPTURE + bytes.fromhex("FB C8")
    _assert_bytes(port, expected)
    assert wait_for_qt_condition(lambda: (sort_session, 3) in processor.auto_ways, 2)
    processor.signal_finish_auto_ROI_processing.emit(sort_session, 3, int(hit))
    if hit:
        expected += bytes.fromhex("F7 11")
        _assert_bytes(port, expected)
        assert wait_for_qt_condition(lambda: (sort_session, 4) in processor.auto_ways, 2)
        processor.signal_finish_auto_ROI_processing.emit(sort_session, 4, 1)
    assert window._mf_sort_state == "running"
    assert not ui.btn_triggerRelease.isEnabled()
    assert wait_for_qt_condition(lambda: window._mf_sort_state == "idle", 2)
    assert not window._mf_capture_held
    assert not ui.btn_autoSort.isEnabled()
    assert run.isEnabled()
    QTest.qWait(100)
    assert bytes(port.transmitted) == expected


def test_real_gui_auto_sort_stop_during_release_waits_for_finite_pulse(serial_window):
    window, port = serial_window
    ui = window.ui
    run, session, processor = _start_auto(window, 1)
    processor.signal_finish_auto_ROI_processing.emit(session, 0, 0)
    _assert_bytes(port, CAPTURE)
    assert wait_for_qt_condition(lambda: (session, 1) in processor.auto_ways, 2)
    processor.signal_finish_auto_ROI_processing.emit(session, 1, 1)
    assert wait_for_qt_condition(lambda: ui.btn_autoSort.isEnabled(), 2)
    ui.spb_triggerRelease_time.setValue(200)
    ui.btn_autoSort.click()
    sort_session = window._mf_auto_run_id
    assert wait_for_qt_condition(lambda: (sort_session, 2) in processor.auto_ways, 2)
    processor.signal_finish_auto_ROI_processing.emit(sort_session, 2, 0)
    expected = CAPTURE + bytes.fromhex("FB C8")
    _assert_bytes(port, expected)
    ui.btn_autoSort.click()
    assert window._mf_sort_state == "stopping"
    assert not ui.btn_triggerRelease.isEnabled()
    processor.signal_finish_auto_ROI_processing.emit(sort_session, 3, 1)
    assert wait_for_qt_condition(lambda: window._mf_sort_state == "idle", 2)
    assert not window._mf_capture_held
    assert run.isEnabled()
    assert ui.btn_triggerRelease.isEnabled()
    assert bytes(port.transmitted) == expected


def test_real_gui_pressing_stop_during_failed_auto_sort_write_preserves_uncertainty(serial_window):
    import threading

    window, port = serial_window
    ui = window.ui
    _run, session, processor = _start_auto(window, 1)
    processor.signal_finish_auto_ROI_processing.emit(session, 0, 0)
    _assert_bytes(port, CAPTURE)
    assert wait_for_qt_condition(lambda: (session, 1) in processor.auto_ways, 2)
    processor.signal_finish_auto_ROI_processing.emit(session, 1, 1)
    assert wait_for_qt_condition(lambda: ui.btn_autoSort.isEnabled(), 2)
    ui.btn_autoSort.click()
    sort_session = window._mf_auto_run_id
    assert wait_for_qt_condition(lambda: (sort_session, 2) in processor.auto_ways, 2)

    gate = threading.Event()
    port.write_result = -1
    port.write_gate = gate
    try:
        processor.signal_finish_auto_ROI_processing.emit(sort_session, 2, 0)
        assert port.write_entered.wait(2)
        ui.btn_autoSort.click()
        assert window._mf_sort_state == "stopping"
    finally:
        gate.set()

    assert wait_for_qt_condition(lambda: window._mf_sort_state == "idle", 2)
    assert window._mf_capture_held and window._mf_auto_sort_blocked
    assert not ui.btn_triggerCapture.isEnabled()
    assert not ui.btn_autoSort.isEnabled()
    assert not ui.btn_runScreenCell_single.isEnabled()
    assert not ui.btn_runScreenCell_continue.isEnabled()
    assert ui.btn_triggerRelease.isEnabled()
    assert bytes(port.transmitted) == CAPTURE
    port.write_result = None
    ui.btn_triggerRelease.click()
    _assert_bytes(port, CAPTURE + RELEASE)
    assert wait_for_qt_condition(lambda: not window._mf_capture_held, 2)
    assert not window._mf_auto_sort_blocked


@pytest.mark.parametrize("manual", [True, False])
def test_real_gui_auto_sort_disabled_until_capture_pulse_finishes(serial_window, manual):
    window, port = serial_window
    ui = window.ui
    ui.spb_triggerCapture_time.setValue(200)
    ui.btn_enterImageProcessingModel.click()
    if manual:
        ui.btn_triggerCapture.click()
        assert window._mf_capture_pulse_pending
        assert not ui.btn_autoSort.isEnabled()
    else:
        _run, session, processor = _start_auto(window, 1)
        processor.signal_finish_auto_ROI_processing.emit(session, 0, 0)
    expected = bytes.fromhex("FE C8")
    _assert_bytes(port, expected)
    if not manual:
        assert wait_for_qt_condition(lambda: (session, 1) in processor.auto_ways, 2)
        processor.signal_finish_auto_ROI_processing.emit(session, 1, 1)
    assert wait_for_qt_condition(lambda: window._mf_capture_held, 2)
    assert window._mf_capture_pulse_pending
    assert not ui.btn_autoSort.isEnabled()
    assert not ui.btn_runScreenCell_single.isEnabled()
    assert not ui.btn_runScreenCell_continue.isEnabled()
    assert wait_for_qt_condition(lambda: ui.btn_autoSort.isEnabled(), 2)
    assert not window._mf_capture_pulse_pending
    assert ui.btn_runScreenCell_single.isEnabled()
    assert ui.btn_runScreenCell_continue.isEnabled()
    assert bytes(port.transmitted) == expected

@pytest.mark.parametrize("mode", [1, 2])
def test_real_gui_failed_automatic_capture_blocks_explicit_restart(serial_window, mode):
    window, port = serial_window
    ui = window.ui
    run, session, processor = _start_auto(window, mode)
    port.write_result = -1
    processor.signal_finish_auto_ROI_processing.emit(session, 0, 0)
    assert wait_for_qt_condition(lambda: window._mf_auto_sort_blocked, 2)
    assert window._mf_capture_held
    assert not ui.btn_runScreenCell_single.isEnabled()
    assert not ui.btn_runScreenCell_continue.isEnabled()
    assert not ui.btn_autoSort.isEnabled()
    assert ui.btn_triggerRelease.isEnabled()
    assert not bytes(port.transmitted)
    run.click()
    QTest.qWait(100)
    assert window._mf_auto_run_id == session
    assert not bytes(port.transmitted)
    # Release recovery after host failure remains explicit.
    port.write_result = None
    ui.btn_triggerRelease.click()
    _assert_bytes(port, RELEASE)
    assert wait_for_qt_condition(lambda: not window._mf_capture_held, 2)
    assert run.isEnabled()


@pytest.mark.parametrize("mode", [1, 2])
def test_real_gui_stop_pending_restart_preserves_held_cell_without_auto_release(serial_window, mode):
    window, port = serial_window
    ui = window.ui
    run, session, processor = _start_auto(window, mode)
    processor.signal_finish_auto_ROI_processing.emit(session, 0, 0)
    _assert_bytes(port, CAPTURE)
    assert wait_for_qt_condition(lambda: (session, 1) in processor.auto_ways, 2)
    processor.signal_finish_auto_ROI_processing.emit(session, 1, 1)
    assert wait_for_qt_condition(lambda: ui.btn_autoSort.isEnabled(), 2)
    # Explicit restart followed by an explicit stop before any fresh hit.
    run, second, processor = _start_auto(window, mode)
    assert second > session
    opposite = ui.btn_runScreenCell_continue if mode == 1 else ui.btn_runScreenCell_single
    assert not opposite.isEnabled()
    run.click()
    assert wait_for_qt_condition(lambda: ui.btn_autoSort.isEnabled(), 2)
    assert window._mf_capture_held
    processor.signal_finish_auto_ROI_processing.emit(second, 0, 0)
    QTest.qWait(100)
    assert bytes(port.transmitted) == CAPTURE
    assert ui.btn_runScreenCell_single.isEnabled()
    assert ui.btn_runScreenCell_continue.isEnabled()


@pytest.mark.parametrize("mode", [1, 2])
def test_real_gui_stop_during_capture_pulse_waits_for_completion(serial_window, mode):
    window, port = serial_window
    ui = window.ui
    ui.spb_triggerCapture_time.setValue(200)
    run, session, processor = _start_auto(window, mode)
    opposite = ui.btn_runScreenCell_continue if mode == 1 else ui.btn_runScreenCell_single
    processor.signal_finish_auto_ROI_processing.emit(session, 0, 0)
    expected = bytes.fromhex("FE C8")
    _assert_bytes(port, expected)
    assert wait_for_qt_condition(lambda: (session, 1) in processor.auto_ways, 2)
    # The worker may have advanced before its queued Qt GUI signal arrives.
    assert wait_for_qt_condition(lambda: window._mf_capture_pulse_pending, 2)
    assert run.isEnabled()
    assert not opposite.isEnabled()
    run.click()
    assert not run.isEnabled()
    assert not opposite.isEnabled()
    assert window._mf_capture_pulse_pending
    # Stop cancels the old session; a late registration must not issue a pulse.
    for way, state in [(0, 0), (1, 1), (2, 0), (3, 1)]:
        processor.signal_finish_auto_ROI_processing.emit(session, way, state)
    assert wait_for_qt_condition(lambda: not window._mf_capture_pulse_pending, 2)
    assert wait_for_qt_condition(lambda: run.isEnabled() and opposite.isEnabled(), 2)
    assert window._mf_capture_held
    assert bytes(port.transmitted) == expected
    run, next_session, processor = _start_auto(window, mode)
    assert next_session > session
    processor.signal_finish_auto_ROI_processing.emit(session, 0, 0)
    QTest.qWait(50)
    assert bytes(port.transmitted) == expected
    processor.signal_finish_auto_ROI_processing.emit(next_session, 0, 0)
    _assert_bytes(port, expected * 2)
    # Finish the second pulse to leave the fixture in an idle held state.
    assert wait_for_qt_condition(lambda: (next_session, 1) in processor.auto_ways, 2)
    processor.signal_finish_auto_ROI_processing.emit(next_session, 1, 1)
    assert wait_for_qt_condition(lambda: ui.btn_autoSort.isEnabled(), 2)
    assert bytes(port.transmitted) == expected * 2
