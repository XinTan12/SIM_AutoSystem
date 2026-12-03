"""主 GUI 相机连接后的 Z 位置显示、后台读取与关闭生命周期。"""

from __future__ import annotations

import importlib
import sys
import threading
import time
import types
from pathlib import Path
from unittest import mock

import pytest
from PyQt5 import QtCore, QtWidgets
from PyQt5.QtTest import QTest

from sim_control.models import AppConfig


CONTROL_ROOT = Path(__file__).resolve().parents[2] / "systems" / "microfluidics" / "control_wangbo"
if str(CONTROL_ROOT) not in sys.path:
    sys.path.insert(0, str(CONTROL_ROOT))
for module in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
    sys.modules.setdefault(module, types.ModuleType(module))
legacy_main = importlib.import_module("control_wangbo.main")


def wait_until(app, predicate, timeout_s=3.0):
    """让真实 Qt 信号和线程推进，以明确状态为完成条件。"""
    deadline = time.monotonic() + timeout_s
    while not predicate():
        app.processEvents(QtCore.QEventLoop.AllEvents, 10)
        if time.monotonic() >= deadline:
            pytest.fail("Timed out waiting for the Z position worker")
        QTest.qWait(1)


class FakeStage:
    """模拟真实 Ti2 的未连接拒读行为，并可暂停在途 SDK 调用。"""

    def __init__(self, position_um=4138.06, connected=False):
        self.is_connected = connected
        self.position_session_active = False
        self.latest_position_um = None
        self.position_um = position_um
        self.connect_entered = threading.Event()
        self.connect_completed = threading.Event()
        self.read_entered = threading.Event()
        self.read_completed = threading.Event()
        self.allow_connect = threading.Event()
        self.allow_read = threading.Event()
        self.allow_connect.set()
        self.allow_read.set()
        self.connect_failure = None
        self.connect_calls = 0
        self.read_calls = 0
        self.call_threads = []
        self.move_z_um = mock.Mock(side_effect=AssertionError("Display must not move Z"))

    def connect(self):
        self.connect_calls += 1
        self.call_threads.append(threading.get_ident())
        self.connect_entered.set()
        try:
            if not self.allow_connect.wait(5.0):
                raise RuntimeError("Blocked fake stage connection timed out")
            if self.connect_failure is not None:
                raise RuntimeError(self.connect_failure)
            self.is_connected = True
            return {"position_um": self.get_position_um()}
        finally:
            self.connect_completed.set()

    def get_position_um(self):
        self.read_calls += 1
        self.call_threads.append(threading.get_ident())
        self.read_entered.set()
        try:
            if not self.is_connected:
                raise RuntimeError("Z stage is not connected")
            if not self.allow_read.wait(5.0):
                raise RuntimeError("Blocked fake Z read timed out")
            self.latest_position_um = self.position_um
            return self.position_um
        finally:
            self.read_completed.set()


class FakeController:
    def __init__(self, stage):
        self.stage_adapter = stage
        self.is_busy = False
        self.disconnect_camera = mock.Mock()
        self.shutdown = mock.Mock()
        self.stop = mock.Mock()

    def connect_stage(self):
        return self.stage_adapter.connect()

    def get_stage_position_um(self):
        return self.stage_adapter.get_position_um()


class Host(QtWidgets.QWidget):
    """用真实标签和计时器执行 MainWindow 方法，隔离其它硬件。"""

    poll_sim_stage_position = legacy_main.MainWindow.poll_sim_stage_position

    def start_sim_stage_position_polling(self):
        legacy_main.MainWindow.start_sim_stage_position_polling(self)

    def __init__(self, stage):
        super().__init__()
        self.stages = [stage]
        self.sim_acquisition_controller = FakeController(stage)
        self.ui = types.SimpleNamespace(
            lbl_z_position_value=QtWidgets.QLabel("-- um", self),
            btn_sCMOS_connection=QtWidgets.QPushButton(self),
        )
        self.sim_camera_connected = True
        self.sim_acquisition_in_progress = False
        self._zscan_move_in_progress = False
        self._sim_stage_position_thread = None
        self._sim_stage_position_worker = None
        self._sim_stage_position_enabled = False
        self._sim_stage_position_closing = False
        self._sim_stage_position_retry_at = 0.0
        self.sim_stage_position_timer = QtCore.QTimer(self)
        self.sim_stage_position_timer.setInterval(500)
        self.sim_stage_position_timer.timeout.connect(self.poll_sim_stage_position)
        self.sim_preview_restart_timer = QtCore.QTimer(self)
        self.sim_preview_requested = False
        self.sim_preview_restart_requested = False
        self.sim_preview_active = False
        self.sim_preview_stop_in_progress = False
        self.ensure_sim_runtime = mock.Mock()
        self.stop_sim_preview = mock.Mock(return_value=True)
        self.set_sim_camera_controls_enabled = mock.Mock()
        self.update_sim_camera_action_buttons = mock.Mock()
        self.persist_sim_app_config_from_ui = mock.Mock()
        self.save_current_settings_to_default = mock.Mock()
        self.stop_immediate_live_mode = mock.Mock()
        self.shutdown_sim_raw_stack_save_worker = mock.Mock()
        self.shutdown_sim_reconstruction_worker = mock.Mock()
        self.MCUTriggerThread = None
        self.FastCameraThread = None
        self.sim_preview_controller = None


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def make_host(app):
    hosts = []

    def create(stage=None):
        host = Host(stage if stage is not None else FakeStage())
        hosts.append(host)
        return host

    yield create
    for host in hosts:
        host.sim_stage_position_timer.stop()
        host._sim_stage_position_enabled = False
        host._sim_stage_position_closing = True
        for stage in host.stages:
            stage.allow_connect.set()
            stage.allow_read.set()
        wait_until(app, lambda: host._sim_stage_position_thread is None)
        host.close()


def test_first_connection_displays_z_without_blocking_gui_or_moving_stage(app, make_host):
    stage = FakeStage()
    stage.allow_connect.clear()
    host = make_host(stage)
    gui_thread = threading.get_ident()
    host.start_sim_stage_position_polling()
    wait_until(app, stage.connect_entered.is_set)

    assert not stage.connect_completed.is_set()
    gui_responded = threading.Event()
    QtCore.QTimer.singleShot(0, gui_responded.set)
    wait_until(app, gui_responded.is_set)
    assert host.ui.lbl_z_position_value.text() == "-- um"
    assert host.sim_stage_position_timer.isActive()

    stage.allow_connect.set()
    wait_until(app, lambda: host._sim_stage_position_thread is None)
    assert host.ui.lbl_z_position_value.text() == "4138.06 um"
    assert stage.connect_calls == 1
    assert stage.read_calls >= 1
    assert all(worker_id != gui_thread for worker_id in stage.call_threads)
    stage.move_z_um.assert_not_called()


def test_startup_poll_does_not_open_stage_before_monitoring_is_enabled(make_host):
    stage = FakeStage()
    host = make_host(stage)
    host.sim_camera_connected = False

    host.poll_sim_stage_position()

    assert host.ui.lbl_z_position_value.text() == "-- um"
    assert host._sim_stage_position_thread is None
    assert stage.connect_calls == 0
    assert stage.read_calls == 0


def test_slow_read_keeps_gui_responsive_and_only_one_query_in_flight(app, make_host):
    stage = FakeStage(connected=True)
    stage.allow_read.clear()
    host = make_host(stage)
    host.start_sim_stage_position_polling()
    wait_until(app, stage.read_entered.is_set)
    assert not stage.read_completed.is_set()
    first_thread = host._sim_stage_position_thread

    host.start_sim_stage_position_polling()
    for _ in range(3):
        host.poll_sim_stage_position(force=True)
        host.sim_stage_position_timer.timeout.emit()
    gui_responded = threading.Event()
    QtCore.QTimer.singleShot(0, gui_responded.set)
    wait_until(app, gui_responded.is_set)
    assert host._sim_stage_position_thread is first_thread
    assert stage.read_calls == 1
    assert stage.connect_calls == 0

    stage.allow_read.set()
    wait_until(app, lambda: host._sim_stage_position_thread is None)
    assert host.ui.lbl_z_position_value.text() == "4138.06 um"


def test_stage_failure_preserves_camera_and_recovers_after_retry_delay(app, make_host):
    stage = FakeStage()
    stage.connect_failure = "fake stage unavailable"
    host = make_host(stage)
    host.start_sim_stage_position_polling()
    wait_until(app, lambda: host._sim_stage_position_thread is None)
    host.sim_stage_position_timer.stop()

    assert host.sim_camera_connected
    host.sim_acquisition_controller.disconnect_camera.assert_not_called()
    assert host.ui.lbl_z_position_value.text() == "-- um"
    assert "fake stage unavailable" in host.ui.lbl_z_position_value.toolTip()
    assert host._sim_stage_position_retry_at > time.monotonic()
    host.poll_sim_stage_position()
    assert stage.connect_calls == 1

    stage.connect_failure = None
    host._sim_stage_position_retry_at = time.monotonic() - 1.0
    host.poll_sim_stage_position()
    wait_until(app, lambda: host._sim_stage_position_thread is None)
    assert stage.connect_calls == 2
    assert host.ui.lbl_z_position_value.text() == "4138.06 um"
    assert "fake stage unavailable" not in host.ui.lbl_z_position_value.toolTip()


@pytest.mark.parametrize("position_um", [float("nan"), float("inf"), float("-inf")])
def test_invalid_position_is_unknown_instead_of_a_numeric_display(app, make_host, position_um):
    host = make_host(FakeStage(position_um=position_um, connected=True))
    host.start_sim_stage_position_polling()
    wait_until(app, lambda: host._sim_stage_position_thread is None)

    assert host.ui.lbl_z_position_value.text() == "-- um"
    assert "non-finite" in host.ui.lbl_z_position_value.toolTip()
    assert host._sim_stage_position_retry_at > time.monotonic()


@pytest.mark.parametrize(
    "owner, attribute",
    [
        ("host", "sim_acquisition_in_progress"),
        ("host", "_zscan_move_in_progress"),
        ("controller", "is_busy"),
        ("stage", "position_session_active"),
    ],
)
def test_busy_readers_use_cached_position_even_when_forced(make_host, owner, attribute):
    stage = FakeStage(connected=True)
    stage.latest_position_um = 4100.25
    host = make_host(stage)
    host._sim_stage_position_enabled = True
    target = {"host": host, "controller": host.sim_acquisition_controller, "stage": stage}[owner]
    setattr(target, attribute, True)

    host.poll_sim_stage_position(force=True)

    assert host.ui.lbl_z_position_value.text() == "4100.25 um"
    assert host._sim_stage_position_thread is None
    assert stage.connect_calls == 0
    assert stage.read_calls == 0


def test_disconnect_camera_keeps_reading_shared_stage(app, make_host):
    stage = FakeStage(connected=True)
    host = make_host(stage)
    host.start_sim_stage_position_polling()
    wait_until(app, lambda: host._sim_stage_position_thread is None)
    with mock.patch.object(legacy_main.MainWindow, "refresh_sim_camera_bit_depth_choices"):
        legacy_main.MainWindow.btn_sCMOS_connection_function(host)

    assert not host.sim_camera_connected
    assert host._sim_stage_position_enabled
    assert host.sim_stage_position_timer.isActive()
    stage.position_um = 4100.5
    host.poll_sim_stage_position()
    wait_until(app, lambda: host._sim_stage_position_thread is None)
    assert host.ui.lbl_z_position_value.text() == "4100.50 um"
    assert stage.connect_calls == 0


def test_old_controller_result_cannot_replace_current_position(app, make_host):
    old_stage = FakeStage(position_um=100.0, connected=True)
    old_stage.allow_read.clear()
    host = make_host(old_stage)
    host.start_sim_stage_position_polling()
    wait_until(app, old_stage.read_entered.is_set)
    host.sim_stage_position_timer.stop()
    new_stage = FakeStage(position_um=200.0, connected=True)
    host.stages.append(new_stage)
    host.sim_acquisition_controller = FakeController(new_stage)
    host.ui.lbl_z_position_value.setText("200.00 um")

    old_stage.allow_read.set()
    wait_until(app, lambda: host._sim_stage_position_thread is None)

    assert host.ui.lbl_z_position_value.text() == "200.00 um"
    assert new_stage.read_calls == 0


def test_backend_rebuild_waits_for_read_and_retries_action_with_new_controller(app, make_host):
    old_stage = FakeStage(position_um=100.0, connected=True)
    old_stage.allow_read.clear()
    host = make_host(old_stage)
    old_controller = host.sim_acquisition_controller
    completed_at_shutdown = []
    old_controller.shutdown.side_effect = lambda: completed_at_shutdown.append(old_stage.read_completed.is_set())
    host.sim_app_config = AppConfig()
    host.sim_runtime_backend_signature = ("old backend", "old SDK", True)
    host.ensure_sim_runtime = lambda: legacy_main.MainWindow.ensure_sim_runtime(host)
    host.connect_sim_reconstruction_worker_to_controller = mock.Mock()
    for method in (
        "slot_handle_sim_acquisition_status", "slot_handle_sim_z_scan_progress",
        "slot_handle_sim_z_scan_complete", "slot_handle_sim_acquisition_ready",
        "slot_handle_sim_acquisition_failed", "slot_handle_sim_acquisition_cancelled",
        "slot_handle_sim_preview_error", "slot_handle_sim_preview_status",
    ):
        setattr(host, method, mock.Mock())
    new_stage = FakeStage(position_um=200.0, connected=True)
    host.stages.append(new_stage)
    new_controller = FakeController(new_stage)
    new_controller.camera_adapter = object()
    for signal in (
        "signal_status_changed", "signal_z_scan_progress", "signal_z_scan_complete",
        "signal_acquisition_summary_ready", "signal_acquisition_failed", "signal_acquisition_cancelled",
    ):
        setattr(new_controller, signal, mock.Mock())
    new_preview = types.SimpleNamespace(
        signal_error=mock.Mock(), signal_status_changed=mock.Mock(), shutdown=mock.Mock(),
    )
    resumed_controllers = []
    retry_action = lambda: resumed_controllers.append(host.sim_acquisition_controller)

    with (
        mock.patch.object(legacy_main, "SimAcquisitionController", return_value=new_controller) as create,
        mock.patch.object(legacy_main, "SimPreviewController", return_value=new_preview),
    ):
        host.start_sim_stage_position_polling()
        wait_until(app, old_stage.read_entered.is_set)
        assert legacy_main.MainWindow._sim_runtime_ready(host, retry_action) is False
        assert host._sim_runtime_rebuild_pending
        assert not host.sim_stage_position_timer.isActive()
        old_controller.shutdown.assert_not_called()
        create.assert_not_called()

        old_stage.allow_read.set()
        wait_until(app, lambda: bool(resumed_controllers))
        wait_until(app, lambda: not getattr(host, "_sim_runtime_rebuild_retry_scheduled", False))

    assert completed_at_shutdown == [True]
    assert resumed_controllers == [new_controller]
    create.assert_called_once()
    assert host.sim_acquisition_controller is new_controller
    assert not host._sim_runtime_rebuild_pending
    assert host.ui.lbl_z_position_value.text() != "100.00 um"


def test_close_waits_for_slow_read_before_shutdown_and_discards_late_result(app, make_host):
    stage = FakeStage(connected=True)
    stage.allow_read.clear()
    host = make_host(stage)
    host.start_sim_stage_position_polling()
    wait_until(app, stage.read_entered.is_set)
    event = mock.Mock()
    with mock.patch.object(legacy_main.QTimer, "singleShot"), mock.patch.object(legacy_main.time, "sleep"):
        legacy_main.MainWindow.closeEvent(host, event)
        event.ignore.assert_called_once()
        event.accept.assert_not_called()
        assert host._sim_stage_position_closing
        assert not host.sim_stage_position_timer.isActive()
        host.sim_acquisition_controller.shutdown.assert_not_called()
        host.persist_sim_app_config_from_ui.assert_not_called()

        stage.allow_read.set()
        wait_until(app, lambda: host._sim_stage_position_thread is None)
        assert host.ui.lbl_z_position_value.text() == "-- um"
        legacy_main.MainWindow.closeEvent(host, event)

    host.sim_acquisition_controller.shutdown.assert_called_once()
    event.accept.assert_called_once()
