from __future__ import annotations

import importlib
import json
import sys
import time
import types
from pathlib import Path
from threading import Event
from unittest import mock

import numpy as np
import pytest
import tifffile
from PyQt5 import QtTest, QtWidgets

from .test_ui_regressions import load_windows_gui_fonts

from sim_control.adapters import HardwareError
from sim_control.errors import SingleCaptureCleanupError
from sim_control.models import AppConfig, BackendConfig, CameraConfig, ZScanConfig
from sim_control.preview import SimPreviewController


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def main(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "systems" / "microfluidics" / "control_wangbo"))
    for name in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    return importlib.import_module("control_wangbo.main")


def wait_for(app, predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        QtTest.QTest.qWait(5)
    assert predicate()


class Camera:
    def __init__(self):
        self.calls = []
        self.started_capture = Event()
        self.allow_capture = Event()
        self.preview_active = False
        self.fail_capture = False

    def start_preview(self, config):
        self.calls.append(("live", config.exposure_us))
        self.preview_active = True

    def stop_preview(self):
        self.preview_active = False

    def read_preview_frame(self, _timeout_ms):
        time.sleep(0.005)
        return np.zeros((4, 8), dtype=np.uint16)

    def capture_single_frame(self, config, *, stop_event):
        self.calls.append(("capture", config.exposure_us))
        self.preview_active = False
        self.started_capture.set()
        while not self.allow_capture.wait(0.005):
            if stop_event.is_set():
                raise HardwareError("Cancelled")
        if self.fail_capture:
            raise HardwareError("Timed out")
        return np.full((4, 8), 42, dtype=np.uint16), config.exposure_us + 1


@pytest.mark.parametrize("live", [False, True])
def test_camera_thread_captures_one_fresh_frame_and_restores_live(app, live):
    camera = Camera()
    preview = SimPreviewController(camera)
    results = []
    statuses = []
    try:
        preview.signal_single_capture_finished.connect(results.append)
        preview.signal_status_changed.connect(lambda status, _data: statuses.append(status))
        if live:
            preview.start(CameraConfig(exposure_us=30_000))
            wait_for(app, lambda: statuses == ["preview_started"])
        preview.request_single_capture("single-1", CameraConfig(exposure_us=1375))
        wait_for(app, camera.started_capture.is_set)
        with pytest.raises(RuntimeError, match="capture"):
            preview.request_single_capture("duplicate", CameraConfig())
        camera.allow_capture.set()
        wait_for(app, lambda: bool(results))
        result = results[0]
        assert result.request_id == "single-1"
        assert result.exposure_us == 1376
        assert np.all(result.frame == 42)
        assert camera.calls == ([("live", 30_000)] if live else []) + [
            ("capture", 1375),
        ] + ([("live", 30_000)] if live else [])
        assert preview.active is live
        assert statuses == (["preview_started"] if live else [])
    finally:
        assert preview.shutdown(wait=True)


@pytest.mark.parametrize("abort_live", [False, True])
def test_single_capture_error_or_abort_finishes_once(app, abort_live):
    camera = Camera()
    camera.fail_capture = True
    preview = SimPreviewController(camera)
    results = []
    preview_errors = []
    statuses = []
    try:
        preview.signal_single_capture_finished.connect(results.append)
        preview.signal_error.connect(preview_errors.append)
        preview.signal_status_changed.connect(lambda status, _payload: statuses.append(status))
        preview.start(CameraConfig(exposure_us=30_000))
        wait_for(app, lambda: statuses == ["preview_started"])
        preview.request_single_capture("single-2", CameraConfig(exposure_us=10_000_000))
        wait_for(app, camera.started_capture.is_set)
        if abort_live:
            preview.stop()
        else:
            camera.allow_capture.set()
        wait_for(app, lambda: bool(results))
        assert len(results) == 1
        assert results[0].frame is None
        assert results[0].cancelled is abort_live
        assert preview_errors == []
        assert camera.calls.count(("live", 30_000)) == (1 if abort_live else 2)
    finally:
        assert preview.shutdown(wait=True)


def test_integrated_single_button_layout_wiring_and_interlock(app, main, monkeypatch):
    load_windows_gui_fonts()
    host = QtWidgets.QWidget()
    host.ui = main.CellSorting_ui.Ui_Single_Cell_Sorting()
    main.setup_scrollable_cellsorting_ui(host, host.ui)
    host.sim_app_config = AppConfig()
    host.sim_camera_connected = False
    host.sim_preview_controller = types.SimpleNamespace(active=False, stopping=False)
    host.sim_acquisition_controller = types.SimpleNamespace(is_busy=False)
    host.on_sim_camera_setting_changed = mock.Mock()
    host._on_main_red_laser_changed = mock.Mock()
    host._reset_immediate_ro_dropdown = mock.Mock()
    host.on_immediate_ro_changed = mock.Mock()
    host._update_immediate_ro_dropdown_tooltip = mock.Mock()
    trigger = mock.Mock()
    monkeypatch.setattr(main.MainWindow, "trigger_single_capture", trigger, raising=False)
    try:
        main.MainWindow._build_sim_immediate_and_acquire_controls(host)
        button = host.ui.btn_single_capture
        assert not button.isEnabled()
        assert host.ui.panel_sim.isAncestorOf(button)
        assert button.parentWidget() is host.ui.btn_widefield_acquire.parentWidget()
        host.sim_camera_connected = True
        main.MainWindow._update_single_capture_button(host)
        assert button.isEnabled()
        button.click()
        trigger.assert_called_once_with(host)
        host.sim_acquisition_in_progress = True
        main.MainWindow._update_single_capture_button(host)
        assert not button.isEnabled()
        host.resize(900, 600)
        host.show()
        app.processEvents()
        host.cellsorting_scroll_area.ensureWidgetVisible(button)
        assert button.visibleRegion().boundingRect() == button.rect()
    finally:
        host.close()


@pytest.fixture
def window(app, main, monkeypatch, tmp_path):
    config = AppConfig(
        backend=BackendConfig(simulation_mode=True),
        z_scan=ZScanConfig(enabled=True),
    )
    monkeypatch.setattr(main, "load_app_config", lambda: config)
    monkeypatch.setattr(main, "save_app_config", mock.Mock())
    monkeypatch.setattr(main, "RuntimeDiagnostics", mock.Mock())
    for name in (
        "btn_refresh_camera_function", "_refresh_initial_sim_devices",
        "load_configure_settings", "save_current_settings_to_default",
    ):
        monkeypatch.setattr(main.MainWindow, name, mock.Mock())
    monkeypatch.setattr(QtWidgets.QMessageBox, "warning", mock.Mock())
    window = main.MainWindow()
    window.ensure_sim_runtime()
    window.sim_stage_position_timer.stop()
    window.ui.edit_main_savePath_folder.setText(str(tmp_path))
    window.ui.edit_main_savePath_prefix.setText("grating")
    controller = window.sim_acquisition_controller
    controller.camera_adapter.connect()
    window.sim_camera_connected = True
    window.update_sim_camera_action_buttons()
    try:
        yield window
    finally:
        window.close()
        wait_for(app, lambda: not window.runtime_heartbeat_timer.isActive())


def activate_first_pattern(app, window):
    controller = window.sim_acquisition_controller
    controller.connect_slm()
    controller.refresh_immediate_running_orders()
    window.sim_slm_connected = True
    window.sim_immediate_ro_items = controller.list_immediate_dropdown_running_orders()
    window.refresh_immediate_ro_dropdown()
    combo = window.ui.cmb_SLM_immediateRO
    combo.setCurrentIndex(2)
    window.on_immediate_ro_changed()
    wait_for(app, lambda: controller.is_immediate_live_active)
    return combo.currentText()


def test_camera_connect_opens_live_view_and_close_turns_off_alignment(app, window, monkeypatch):
    controller = window.sim_acquisition_controller
    camera = controller.camera_adapter
    monkeypatch.setattr(camera, "_generate_frame", mock.Mock(return_value=np.zeros((4, 8), dtype=np.uint16)))
    window.ui.btn_sCMOS_connection.click()
    window.refresh_sim_camera_devices()
    window.show()

    assert window.ui.btn_sCMOS_live.text() == "Settings"
    assert not window.sim_preview_window.isVisible()
    window.ui.btn_sCMOS_live.click()
    viewer = window.sim_preview_window
    assert viewer.isVisible()
    assert viewer.ui.cmb_sCMOS_laser.isEnabled()
    assert all(not widget.isEnabled() for widget in (
        viewer.ui.cmb_sCMOS_imageSize, viewer.ui.cmb_sCMOS_bitDepth,
        viewer.ui.spb_sCMOS_ROI_X, viewer.ui.spb_sCMOS_ROI_Y, viewer.ui.spb_sCMOS_exposureTime,
    ))
    laser = viewer.ui.cmb_sCMOS_laser
    laser.setCurrentIndex(laser.findData(561))
    assert window.sim_app_config.selected_laser_nm == 561
    laser.setCurrentIndex(laser.findData(488))
    window.ui.btn_sCMOS_connection.click()
    wait_for(app, lambda: window.sim_last_preview_sequence > 0)

    assert viewer is window.sim_preview_window
    assert viewer.isWindow() and not viewer.isModal()
    assert viewer.isVisible() and window.isVisible()
    assert window.sim_preview_started_confirmed
    assert viewer.ui.spb_sCMOS_exposureTime.isEnabled()
    activate_first_pattern(app, window)

    viewer.close()
    wait_for(app, lambda: not window.sim_preview_controller.stopping)
    assert window.sim_camera_connected and camera.is_connected()
    assert not controller.is_immediate_live_engaged
    assert not window.sim_preview_requested
    assert not viewer.isVisible()

    window.ui.btn_sCMOS_live.click()
    wait_for(app, lambda: window.sim_last_preview_sequence > 0)
    assert viewer is window.sim_preview_window
    assert viewer.isVisible()
    assert not controller.is_immediate_live_engaged

    window.ui.btn_sCMOS_connection.click()
    wait_for(app, lambda: not window.sim_camera_connected)
    assert not viewer.isVisible()
    assert window.ui.btn_sCMOS_live.text() == "Settings"


def test_opening_and_closing_offline_settings_preserves_slm_alignment(app, window):
    window.ui.btn_sCMOS_connection.click()
    window.show()
    activate_first_pattern(app, window)
    controller = window.sim_acquisition_controller
    camera = controller.camera_adapter
    with (
        mock.patch.object(camera, "connect", wraps=camera.connect) as connect_camera,
        mock.patch.object(window, "start_sim_preview", wraps=window.start_sim_preview) as start_preview,
        mock.patch.object(window, "stop_sim_preview", wraps=window.stop_sim_preview) as stop_preview,
        mock.patch.object(controller.daq_adapter, "set_all_low", wraps=controller.daq_adapter.set_all_low) as turn_off,
        mock.patch.object(QtWidgets.QMessageBox, "information") as information,
    ):
        assert window.ui.btn_sCMOS_live.isEnabled()
        window.ui.btn_sCMOS_live.click()
        viewer = window.sim_preview_window
        assert viewer.isVisible()
        laser = viewer.ui.cmb_sCMOS_laser
        laser.setCurrentIndex(laser.findData(561))
        information.assert_called_once()
        assert laser.currentData() == window.sim_app_config.selected_laser_nm == 488
        viewer.close()

        connect_camera.assert_not_called()
        start_preview.assert_not_called()
        stop_preview.assert_not_called()
        turn_off.assert_not_called()
    assert controller.is_immediate_live_engaged
    assert not viewer.isVisible()


def test_offline_settings_can_be_used_after_camera_connection_fails(app, window, monkeypatch):
    window.ui.btn_sCMOS_connection.click()
    window.refresh_sim_camera_devices()
    window.show()
    window.ui.btn_sCMOS_live.click()
    viewer = window.sim_preview_window
    connect_started = Event()
    allow_failure = Event()

    def fail_connection(**_kwargs):
        connect_started.set()
        allow_failure.wait(2)
        raise HardwareError("Simulated connection failure")

    monkeypatch.setattr(window.sim_acquisition_controller, "connect_camera", fail_connection)
    try:
        window.ui.btn_sCMOS_connection.click()
        wait_for(app, connect_started.is_set)
        assert viewer.ui.label_status.text() == "Connecting…"
        assert not viewer.ui.cmb_sCMOS_laser.isEnabled()
        assert not window.ui.btn_sCMOS_live.isEnabled()
    finally:
        allow_failure.set()
    wait_for(app, lambda: window._cam_connect_thread is None)

    assert viewer.isVisible()
    assert viewer.ui.label_status.text() == "Camera connection failed"
    assert viewer.ui.cmb_sCMOS_laser.isEnabled()
    assert window.ui.btn_sCMOS_live.isEnabled()
    assert not window.sim_preview_requested


def test_legacy_fast_camera_still_renders_a_gray_frame(window):
    window.index_number = 0
    window.ui.spb_fastCamera_displayGray_max.setValue(4096)
    frame = np.full((4, 8), 2048, dtype=np.uint16)

    window._render_fast_camera_frame_index_fps(-1, 20, frame_16bit=frame)

    assert window.ui.lb_FPSshow.text() == "FPS:20"
    image = window.ui.lb_cameraView.pixmap().toImage()
    assert image.pixelColor(0, 0).red() == 127


@pytest.mark.parametrize("pattern_active", [False, True])
def test_button_saves_one_simulated_frame_using_click_time_exposure(app, window, monkeypatch, tmp_path, pattern_active):
    controller = window.sim_acquisition_controller
    camera = controller.camera_adapter
    generate_frame = mock.Mock(return_value=np.arange(32, dtype=np.uint16).reshape((4, 8)))
    monkeypatch.setattr(camera, "_generate_frame", generate_frame)
    capture = mock.Mock(wraps=camera.capture_single_frame)
    monkeypatch.setattr(camera, "capture_single_frame", capture)
    exposure = window.sim_preview_window.ui.spb_sCMOS_exposureTime
    exposure.setValue(13)
    pattern_name = None
    confirmed_wavelength = None
    exposure_ms = 13
    if pattern_active:
        pattern_name = activate_first_pattern(app, window)
        # A click can consume the exposure edit before the Live restart timer fires.
        exposure_ms = 17
        exposure.setValue(exposure_ms)
        assert window.sim_preview_restart_timer.isActive()
        # Make both sources distinguishable when checking filename precedence.
        confirmed_wavelength = 561
        assert window.sim_app_config.selected_laser_nm != confirmed_wavelength
        monkeypatch.setattr(window, "sim_immediate_active_wavelength", confirmed_wavelength)
    writes = []
    for adapter, names in (
        (controller.daq_adapter, ("set_line", "set_all_low", "play_waveform")),
        (controller.slm_adapter, ("select_running_order", "set_white_test_pattern", "activate_prepared_patterns")),
        (controller.stage_adapter, ("move_z_um",)),
    ):
        for name in names:
            method = mock.Mock(wraps=getattr(adapter, name))
            monkeypatch.setattr(adapter, name, method)
            writes.append(method)
    button = window.ui.btn_single_capture
    assert window.sim_app_config.z_scan.enabled
    assert button.isEnabled()
    button.click()
    assert not button.isEnabled()
    button.click()
    wait_for(app, lambda: button.isEnabled())

    capture.assert_called_once()
    assert capture.call_args.args[0].exposure_us == exposure_ms * 1000
    assert all(not method.called for method in writes)
    assert controller.is_immediate_live_active is pattern_active
    assert window.sim_preview_controller.active is pattern_active
    files = list(tmp_path.glob("*.tif"))
    assert len(files) == 1
    path = files[0]
    selected_wavelength = window.sim_app_config.selected_laser_nm
    expected_wavelength = confirmed_wavelength or selected_wavelength
    assert path.name == f"1_{expected_wavelength}_{exposure_ms}ms_8x4_100X-NA1.49-Oil_grating.tif"
    assert str(path) in button.toolTip()
    with tifffile.TiffFile(path) as tiff:
        assert len(tiff.pages) == 1
        assert np.array_equal(tiff.asarray(), generate_frame.return_value)
        metadata = json.loads(tiff.pages[0].description)
        assert metadata["requested_exposure_us"] == metadata["exposure_us"] == exposure_ms * 1000
        assert metadata["running_order"] == pattern_name
        assert metadata["selected_wavelength_nm"] == selected_wavelength
        assert metadata["wavelength_nm"] == confirmed_wavelength


def test_manual_pattern_off_cancels_exposure_without_waiting_for_camera(app, window, monkeypatch, tmp_path):
    controller = window.sim_acquisition_controller
    camera = controller.camera_adapter
    started, cancelled, release = Event(), Event(), Event()

    def capture(_config, *, stop_event):
        started.set()
        if stop_event.wait(3):
            cancelled.set()
        release.wait(3)
        raise HardwareError("Cancelled")

    monkeypatch.setattr(camera, "_generate_frame", lambda: np.zeros((4, 8), dtype=np.uint16))
    monkeypatch.setattr(camera, "capture_single_frame", capture)
    activate_first_pattern(app, window)
    window.ui.btn_single_capture.click()
    wait_for(app, started.is_set)
    try:
        combo = window.ui.cmb_SLM_immediateRO
        assert combo.isEnabled()
        combo.setCurrentIndex(0)
        window.on_immediate_ro_changed()
        wait_for(app, cancelled.is_set)
        assert not controller.is_immediate_live_engaged
    finally:
        release.set()
    wait_for(app, lambda: window.ui.btn_single_capture.isEnabled())
    assert window.sim_preview_controller.active
    assert not list(tmp_path.glob("*.tif"))


def test_closing_cancels_an_exposure_before_disconnecting_camera(app, window, monkeypatch, tmp_path):
    camera = window.sim_acquisition_controller.camera_adapter
    started, cancelled, release = Event(), Event(), Event()

    def capture(_config, *, stop_event):
        started.set()
        if stop_event.wait(3):
            cancelled.set()
        release.wait(3)
        raise HardwareError("Cancelled")

    monkeypatch.setattr(camera, "capture_single_frame", capture)
    disconnect = mock.Mock(wraps=camera.disconnect)
    monkeypatch.setattr(camera, "disconnect", disconnect)
    window.ui.btn_single_capture.click()
    wait_for(app, started.is_set)
    try:
        assert not window.close()
        wait_for(app, cancelled.is_set)
        disconnect.assert_not_called()
    finally:
        release.set()
    wait_for(app, lambda: not window.runtime_heartbeat_timer.isActive())
    disconnect.assert_called_once()
    assert not list(tmp_path.glob("*.tif"))


@pytest.mark.parametrize("closing", [False, True])
def test_cleanup_failure_during_cancel_is_preserved(app, window, monkeypatch, tmp_path, caplog, closing):
    started = Event()
    camera = window.sim_acquisition_controller.camera_adapter

    def capture(_config, *, stop_event):
        started.set()
        assert stop_event.wait(3)
        raise SingleCaptureCleanupError("buffer release failed")

    monkeypatch.setattr(camera, "capture_single_frame", capture)
    button = window.ui.btn_single_capture
    button.click()
    wait_for(app, started.is_set)
    if closing:
        assert not window.close()
        wait_for(app, lambda: not window.runtime_heartbeat_timer.isActive())
        assert "buffer release failed" in caplog.text
        QtWidgets.QMessageBox.warning.assert_not_called()
        assert not list(tmp_path.glob("*.tif"))
        return
    window.sim_preview_controller.cancel_single_capture()
    wait_for(app, lambda: window._single_capture_job is None)
    assert not button.isEnabled()
    assert not window.ui.btn_sCMOS_live.isEnabled()
    assert window._sim_runtime_busy()
    assert not list(tmp_path.glob("*.tif"))
    assert "buffer release failed" in QtWidgets.QMessageBox.warning.call_args.args[-1]

    assert window.ui.btn_sCMOS_connection.isEnabled()
    window.btn_sCMOS_connection_function()
    assert not window.sim_camera_connected
    assert not window._sim_runtime_busy()


def test_closing_drains_an_already_submitted_single_frame(app, window, monkeypatch, tmp_path):
    started, release = Event(), Event()
    write_tiff = tifffile.imwrite

    def blocked_write(*args, **kwargs):
        started.set()
        assert release.wait(3)
        return write_tiff(*args, **kwargs)

    monkeypatch.setattr(tifffile, "imwrite", blocked_write)
    camera = window.sim_acquisition_controller.camera_adapter
    monkeypatch.setattr(camera, "_generate_frame", lambda: np.zeros((4, 8), dtype=np.uint16))
    window.ui.btn_single_capture.click()
    wait_for(app, started.is_set)
    try:
        assert not window.close()
        assert window.sim_raw_stack_save_thread.isRunning()
        assert not list(tmp_path.glob("*.tif"))
    finally:
        release.set()
    wait_for(app, lambda: not window.runtime_heartbeat_timer.isActive())
    assert len(list(tmp_path.glob("*.tif"))) == 1
