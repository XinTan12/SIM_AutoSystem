"""单张采集：预览线程的单帧采集，以及共用 SIM 主界面 ``SimMainWindow`` 上的单张采集按钮。

只测 SIM，放在 ``tests/`` 根目录，不导入微流控主窗口。需要微流控主窗口的两条（单张采集按钮在
微流控滚动区里的可见性、旧版高速相机灰度显示）在
``tests/microfluidics/test_single_capture_cellsorting_integration.py``。
"""

from __future__ import annotations

import dataclasses
import json
import time
import types
from threading import Event
from unittest import mock

import numpy as np
import pytest
import tifffile
from PyQt5 import QtTest, QtWidgets

from sim_control.adapters import HardwareError
from sim_control.errors import SingleCaptureCleanupError
from sim_control.main_window import SimMainWindow
from sim_control.models import AppConfig, BackendConfig, CameraConfig, SaveSettings, ZScanConfig
from sim_control.preview import SimPreviewController
from tests.sim_main_window_support import load_windows_gui_fonts, patch_window_global


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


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


def test_integrated_single_button_layout_wiring_and_interlock(app, monkeypatch):
    load_windows_gui_fonts()
    host = QtWidgets.QWidget()
    # 和 SimMainWindow 一样建窗口内容：SIM 面板（Ui_panel_sim）放进可滚动区域，host.ui.panel_sim 是面板。
    SimMainWindow._build_content(host)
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
    # 按钮接线是 ``SimMainWindow.trigger_single_capture(self)`` 的显式调用，所以补在 SimMainWindow 上。
    monkeypatch.setattr(SimMainWindow, "trigger_single_capture", trigger, raising=False)
    try:
        SimMainWindow._build_sim_immediate_and_acquire_controls(host)
        button = host.ui.btn_single_capture
        assert not button.isEnabled()
        assert host.ui.panel_sim.isAncestorOf(button)
        assert button.parentWidget() is host.ui.btn_widefield_acquire.parentWidget()
        host.sim_camera_connected = True
        SimMainWindow._update_single_capture_button(host)
        assert button.isEnabled()
        button.click()
        trigger.assert_called_once_with(host)
        host.sim_acquisition_in_progress = True
        SimMainWindow._update_single_capture_button(host)
        assert not button.isEnabled()
        # 在微流控两列布局滚动区（cellsorting_scroll_area）里滚动后完整可见的检查拆到了
        # tests/microfluidics/test_single_capture_cellsorting_integration.py。
    finally:
        host.close()


@pytest.fixture
def window(app, monkeypatch, tmp_path):
    config = AppConfig(
        backend=BackendConfig(simulation_mode=True),
        z_scan=ZScanConfig(enabled=True),
    )
    # 窗口模块的全局名字分散在 sim_control.main_window 的多个模块里，一起替换。
    with (
        patch_window_global("load_app_config", lambda: config),
        patch_window_global("save_app_config", mock.Mock()),
        patch_window_global("RuntimeDiagnostics", mock.Mock()),
    ):
        # 原来还补了微流控的 btn_refresh_camera_function（高速相机枚举），SimMainWindow 没有它；
        # 写配置都走后台写盘线程，上面已替换 window.py 的 save_app_config。
        for name in ("_refresh_initial_sim_devices",):
            monkeypatch.setattr(SimMainWindow, name, mock.Mock())
        monkeypatch.setattr(QtWidgets.QMessageBox, "warning", mock.Mock())
        window = SimMainWindow()
        window.ensure_sim_runtime()
        window.sim_stage_position_timer.stop()
        # 保存位置按配置里的 save 段填，并等后台扫描核对完（核对中或读不了时不开始存图）。
        SimMainWindow._apply_sim_save_settings(
            window, SaveSettings(folder=str(tmp_path), suffix="grating", start_number=1, next_number=1),
            reason="test",
        )
        wait_for(app, lambda: window._sim_save_state.check == "ok")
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
    pattern_name = activate_first_pattern(app, window)

    viewer.close()
    wait_for(app, lambda: not window.sim_preview_controller.stopping)
    assert window.sim_camera_connected and camera.is_connected()
    assert not controller.is_immediate_live_engaged
    assert not window.sim_preview_requested
    assert not viewer.isVisible()
    combo = window.ui.cmb_SLM_immediateRO
    assert combo.currentData() is None
    assert combo.findText(pattern_name) > 0

    window.ui.btn_sCMOS_live.click()
    wait_for(app, lambda: window.sim_last_preview_sequence > 0)
    assert viewer is window.sim_preview_window
    assert viewer.isVisible()
    assert not controller.is_immediate_live_engaged

    window.ui.btn_sCMOS_connection.click()
    wait_for(app, lambda: not window.sim_camera_connected)
    assert not viewer.isVisible()
    assert window.ui.btn_sCMOS_live.text() == "Settings"


def test_simulated_none_retries_pending_disconnect(app, window):
    window.ui.btn_sCMOS_connection.click()
    activate_first_pattern(app, window)
    controller = window.sim_acquisition_controller
    with mock.patch.object(controller.daq_adapter, "set_all_low", side_effect=HardwareError("DAQ offline")):
        window.ui.btn_SLM_connection.click()
        assert controller.is_immediate_live_engaged and window._sim_alignment_disconnect_pending
    combo = window.ui.cmb_SLM_immediateRO
    combo.setCurrentIndex(0)
    combo.activated.emit(0)
    assert not controller.is_immediate_live_engaged
    assert not window._sim_alignment_disconnect_pending
    assert not window.sim_slm_connected
    assert window.ui.cmb_SLM_laser.isEnabled()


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
    ):
        assert window.ui.btn_sCMOS_live.isEnabled()
        window.ui.btn_sCMOS_live.click()
        viewer = window.sim_preview_window
        assert viewer.isVisible()
        viewer.close()

        connect_camera.assert_not_called()
        start_preview.assert_not_called()
        stop_preview.assert_not_called()
        turn_off.assert_not_called()
    assert controller.is_immediate_live_engaged
    assert not viewer.isVisible()


def use_async_sim_controller(window, monkeypatch):
    """保持仿真适配器，单独覆盖 UI 使用的异步派发条件。"""
    monkeypatch.setattr(window, "ensure_sim_runtime", lambda: True)
    backend = window.sim_app_config.backend
    monkeypatch.setattr(window.sim_app_config, "backend", dataclasses.replace(backend, simulation_mode=False))
    monkeypatch.setattr(QtWidgets.QMessageBox, "information", mock.Mock())


@pytest.mark.parametrize("failure", [False, True])
def test_live_wavelength_change_waits_for_shutdown(app, window, monkeypatch, failure):
    controller = window.sim_acquisition_controller
    activate_first_pattern(app, window)
    use_async_sim_controller(window, monkeypatch)
    laser = window.ui.cmb_SLM_laser
    daq = controller.daq_adapter
    high_calls = list(daq.set_line_calls)
    with mock.patch.object(daq, "set_all_low", wraps=daq.set_all_low) as low:
        if failure:
            low.side_effect = HardwareError("DAQ offline")
        laser.setCurrentIndex(laser.findData(561))
        assert window.sim_app_config.selected_laser_nm == laser.currentData() == 488
        wait_for(app, lambda: window._sim_hardware_command_thread is None)
        low.assert_called_once()
        if failure:
            assert controller.is_immediate_live_engaged
            assert window.ui.btn_SLM_refresh.text() == "重试关光"
            low.side_effect = None
            window.ui.btn_SLM_refresh.click()
            wait_for(app, lambda: window._sim_hardware_command_thread is None)
    expected = 488 if failure else 561
    assert window.sim_app_config.selected_laser_nm == window.ui.cmb_sCMOS_laser.currentData() == expected
    assert laser.currentData() == expected
    assert not controller.is_immediate_live_engaged
    assert window.ui.cmb_SLM_immediateRO.currentData() is None
    assert window.ui.cmb_SLM_immediateRO.findText(f"{expected}_1.75_2d_imm_f1") > 0
    assert daq.set_line_calls == high_calls


@pytest.mark.parametrize("closing", [False, True])
def test_failed_preview_shutdown_needs_one_explicit_retry_despite_camera_fault(app, window, monkeypatch, closing):
    controller = window.sim_acquisition_controller
    activate_first_pattern(app, window)
    use_async_sim_controller(window, monkeypatch)
    window._single_capture_camera_fault = True
    retry = window.ui.btn_SLM_refresh
    daq = controller.daq_adapter
    with mock.patch.object(daq, "set_all_low", wraps=daq.set_all_low) as low:
        low.side_effect = HardwareError("DAQ unavailable")
        if closing:
            assert not window.close()
        else:
            window._abort_sim_live_view()
        wait_for(app, lambda: window._sim_hardware_command_thread is None and low.called)
        window.slot_handle_sim_preview_error("late preview error")
        window.slot_handle_sim_preview_status("preview_stopped", {})
        QtTest.QTest.qWait(180)
        low.assert_called_once()
        assert controller.is_immediate_live_engaged and window._sim_runtime_busy()
        assert retry.text() == "重试关光" and retry.isEnabled()
        assert not window.ui.cmb_SLM_laser.isEnabled()
        low.side_effect = None
        retry.click()
        wait_for(app, lambda: window._sim_hardware_command_thread is None)
        assert not controller.is_immediate_live_engaged
        assert low.call_count == 2
    if closing:
        wait_for(app, lambda: not window.runtime_heartbeat_timer.isActive())
    else:
        assert window._single_capture_camera_fault
        assert not window.ui.btn_single_capture.isEnabled()


@pytest.fixture
def offline_slm(app, window, monkeypatch):
    """用仿真设备走真实的 QThread 命令派发和主窗口完成回调。"""
    window.ui.btn_sCMOS_connection.click()
    assert not window.sim_camera_connected
    window.show()
    window.refresh_sim_slm_devices()
    window.ui.btn_SLM_connection.click()
    wait_for(app, lambda: window.sim_slm_connected and window._slm_connect_thread is None)
    use_async_sim_controller(window, monkeypatch)
    return window


def pick_offline_pattern(app, window, name):
    combo = window.ui.cmb_SLM_immediateRO
    index = combo.findText(name)
    assert combo.isEnabled() and index >= 0
    combo.setCurrentIndex(index)
    combo.activated.emit(index)
    assert window._sim_hardware_command_thread is not None
    wait_for(app, lambda: window._sim_hardware_command_thread is None)
    assert combo.isEnabled() and combo.currentText() == name
    assert window.ui.btn_SLM_connection.isEnabled()
    assert window.sim_acquisition_controller.is_immediate_live_engaged == (index != 0)


def test_offline_laser_changes_are_synced_and_never_relight(app, offline_slm):
    window = offline_slm
    controller = window.sim_acquisition_controller
    slm_laser = window.ui.cmb_SLM_laser
    settings_laser = window.sim_preview_window.ui.cmb_sCMOS_laser
    combo = window.ui.cmb_SLM_immediateRO
    assert [slm_laser.itemData(i) for i in range(slm_laser.count())] == [405, 488, 561, 638]
    assert slm_laser.currentData() == settings_laser.currentData() == 488
    daq = controller.daq_adapter
    with (
        mock.patch.object(controller.camera_adapter, "connect") as connect_camera,
        mock.patch.object(controller, "apply_camera_config") as configure_camera,
        mock.patch.object(window, "start_sim_preview") as preview,
    ):
        for laser, old, new in ((slm_laser, 488, 561), (settings_laser, 561, 405)):
            if laser is settings_laser:
                window.ui.btn_sCMOS_live.click()
                assert window.sim_preview_window.isVisible()
            else:
                assert not window.sim_preview_window.isVisible()
            pick_offline_pattern(app, window, f"{old}_1.75_2d_imm_f1")
            assert laser.isEnabled()
            high_calls = list(daq.set_line_calls)
            lows_before = daq.set_all_low_calls
            laser.setCurrentIndex(laser.findData(new))
            # 硬件命令的完成回调尚未投递到主线程，两处仍须回显旧波长。
            assert window._sim_hardware_command_thread is not None
            assert slm_laser.currentData() == settings_laser.currentData() == window.sim_app_config.selected_laser_nm == old
            wait_for(app, lambda: window._sim_hardware_command_thread is None)
            assert daq.set_all_low_calls > lows_before
            assert daq.set_line_calls == high_calls
            assert not controller.is_immediate_live_engaged
            assert slm_laser.currentData() == settings_laser.currentData() == window.sim_app_config.selected_laser_nm == new
            assert combo.currentData() is None
            assert combo.findText(f"{old}_1.75_2d_imm_f1") == -1
            assert combo.findText(f"{new}_1.75_2d_imm_f1") > 0
        connect_camera.assert_not_called()
        configure_camera.assert_not_called()
        preview.assert_not_called()


def test_offline_laser_change_failure_keeps_old_selection(app, offline_slm):
    window = offline_slm
    controller = window.sim_acquisition_controller
    pick_offline_pattern(app, window, "488_1.75_2d_imm_f1")
    laser = window.ui.cmb_SLM_laser
    settings_laser = window.sim_preview_window.ui.cmb_sCMOS_laser
    high_calls = list(controller.daq_adapter.set_line_calls)
    with mock.patch.object(controller.daq_adapter, "set_all_low", side_effect=HardwareError("DAQ offline")):
        laser.setCurrentIndex(laser.findData(561))
        wait_for(app, lambda: window._sim_hardware_command_thread is None)
        assert controller.is_immediate_live_engaged
        assert laser.currentData() == settings_laser.currentData() == window.sim_app_config.selected_laser_nm == 488
        assert window.ui.btn_SLM_refresh.text() == "重试关光"
    window.ui.btn_SLM_refresh.click()
    wait_for(app, lambda: window._sim_hardware_command_thread is None)
    assert not controller.is_immediate_live_engaged
    assert laser.currentData() == settings_laser.currentData() == window.sim_app_config.selected_laser_nm == 488
    assert controller.daq_adapter.set_line_calls == high_calls
    assert laser.isEnabled()


def test_offline_slm_laser_tracks_machine_red_without_starting_illumination(app, offline_slm):
    window = offline_slm
    laser = window.ui.cmb_SLM_laser
    settings_laser = window.sim_preview_window.ui.cmb_sCMOS_laser
    red = window.ui.cmb_main_red_laser
    combo = window.ui.cmb_SLM_immediateRO
    laser.setCurrentIndex(laser.findData(638))
    wait_for(app, lambda: window._sim_hardware_command_thread is None)
    assert laser.currentData() == settings_laser.currentData() == 638
    assert combo.findText("647_1.75_2d_imm_f1") > 0
    red.setCurrentIndex(red.findData(647))
    wait_for(app, lambda: window._sim_hardware_command_thread is None)
    assert [laser.itemData(i) for i in range(laser.count())] == [405, 488, 561, 647]
    assert laser.currentData() == settings_laser.currentData() == window.sim_app_config.selected_laser_nm == 647
    assert combo.currentData() is None and combo.findText("647_1.75_2d_imm_f1") > 0
    assert not window.sim_acquisition_controller.daq_adapter.set_line_calls


@pytest.mark.parametrize("name", ["488_1.75_2d_imm_f1", "Test Pattern"])
def test_offline_daq_preflight_failure_does_not_lock_slm(app, offline_slm, name):
    window = offline_slm
    controller = window.sim_acquisition_controller
    combo = window.ui.cmb_SLM_immediateRO
    with mock.patch.object(controller.daq_adapter, "set_all_low", side_effect=HardwareError("DAQ offline")):
        combo.setCurrentIndex(combo.findText(name))
        combo.activated.emit(combo.currentIndex())
        wait_for(app, lambda: window._sim_hardware_command_thread is None)
        assert "DAQ" in window.ui.grp_hardvareConnection_SLM.toolTip()
        QtWidgets.QMessageBox.warning.assert_not_called()
        assert not controller.daq_adapter.set_line_calls
        assert not controller.is_immediate_live_engaged and not window._sim_alignment_engaged()
        assert combo.isEnabled() and combo.currentData() is None
        assert combo.findText("488_1.75_2d_imm_f2") > 0
        assert window.ui.btn_SLM_connection.isEnabled()
        window.ui.btn_SLM_connection.click()
        wait_for(app, lambda: not window.sim_slm_connected and window._sim_hardware_command_thread is None)


def test_offline_pattern_switch_preserves_choices(app, offline_slm):
    window = offline_slm
    combo = window.ui.cmb_SLM_immediateRO
    original_items = [combo.itemText(i) for i in range(combo.count())]
    daq = window.sim_acquisition_controller.daq_adapter
    calls = mock.Mock()
    with (
        mock.patch.object(daq, "set_line", wraps=daq.set_line) as high,
        mock.patch.object(daq, "set_all_low", wraps=daq.set_all_low) as low,
    ):
        calls.attach_mock(high, "high")
        calls.attach_mock(low, "low")
        pick_offline_pattern(app, window, "488_1.75_2d_imm_f1")
        pick_offline_pattern(app, window, "488_1.75_2d_imm_f2")
        pick_offline_pattern(app, window, "无图案")
        # 首次写高前预检；换图已确认旧照明关光，直接复用该结果。
        assert [call[0] for call in calls.mock_calls] == ["low", "high", "low", "high", "low"]
    assert [combo.itemText(i) for i in range(combo.count())] == original_items
    pick_offline_pattern(app, window, "Test Pattern")
    pick_offline_pattern(app, window, "488_1.75_2d_imm_f3")
    assert not window.sim_acquisition_controller.slm_adapter.white_test_pattern_enabled


def test_offline_slm_switches_50_times_without_staying_busy(app, offline_slm):
    window = offline_slm
    controller = window.sim_acquisition_controller
    slm = controller.slm_adapter
    combo = window.ui.cmb_SLM_immediateRO
    choices = [combo.itemText(i) for i in range(combo.count())]
    for i in range(50):
        name = "Test Pattern" if i % 5 == 4 else f"488_1.75_2d_imm_f{i % 9 + 1}"
        pick_offline_pattern(app, window, name)
        assert window.ui.cmb_SLM_laser.isEnabled()
        assert not window.sim_camera_connected
        assert [combo.itemText(j) for j in range(combo.count())] == choices
        assert slm.white_test_pattern_enabled == (name == "Test Pattern")
        if name != "Test Pattern":
            assert slm.prepared_summary()["metadata"]["running_order_name"] == name
        assert len(controller.daq_adapter.set_line_calls) == i + 1
    pick_offline_pattern(app, window, "无图案")
    assert not slm.white_test_pattern_enabled


@pytest.mark.parametrize("closing", [False, True], ids=["disconnect", "close"])
@pytest.mark.parametrize("stage", [
    "stop_old", "white_off", "validate", "preflight", "select", "verify", "activate",
    "white_on", "high", "high_retry",
])
def test_offline_slm_cancel_at_each_stage(app, offline_slm, monkeypatch, stage, closing):
    window = offline_slm
    controller = window.sim_acquisition_controller
    slm, daq = controller.slm_adapter, controller.daq_adapter
    if stage in ("stop_old", "white_off"):
        pick_offline_pattern(app, window, "Test Pattern" if stage == "white_off" else "488_1.75_2d_imm_f1")

    fail_first_reset = stage == "high_retry"
    if fail_first_reset:
        stage = "high"
    entered, release = Event(), Event()
    calls = []

    def watch(target, method, step):
        original = getattr(target, method)

        def delayed(*args, **kwargs):
            # 设备已执行但驱动尚未返回。特别是写高，取消时只能等返回后再写低。
            if fail_first_reset and step == "low" and calls[-1:] == ["high"]:
                calls.append("low_failed")
                raise HardwareError("Delayed DAQ reset failed")
            result = original(*args, **kwargs)
            name = step
            if step == "low" and not entered.is_set():
                name = "stop_old" if stage in ("stop_old", "white_off") else "preflight"
            if step == "white":
                name = "white_on" if slm.white_test_pattern_enabled else "white_off"
            calls.append(name)
            if name == stage and not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise TimeoutError(f"Test did not release {stage}")
            return result

        monkeypatch.setattr(target, method, delayed)

    watch(daq, "set_all_low", "low")
    watch(controller, "validate_slm_repertoire", "validate")
    watch(slm, "select_running_order", "select")
    if stage == "verify":
        # R11 额外回读索引。保持仿真适配器，只让控制器走该分支。
        monkeypatch.setattr("sim_control.controller.KopinSlmAdapter", type(slm))
        monkeypatch.setattr(slm, "verify_selected_running_order", mock.Mock(), raising=False)
        watch(slm, "verify_selected_running_order", "verify")
    watch(slm, "activate_prepared_patterns", "activate")
    watch(slm, "set_white_test_pattern", "white")
    watch(daq, "set_line", "high")
    watch(slm, "disconnect", "disconnect")
    combo = window.ui.cmb_SLM_immediateRO
    disconnect = window.ui.btn_SLM_connection
    combo.setCurrentIndex(combo.findText("Test Pattern" if stage == "white_on" else "488_1.75_2d_imm_f2"))
    try:
        combo.activated.emit(combo.currentIndex())
        wait_for(app, entered.is_set)
        assert not combo.isEnabled() and disconnect.isEnabled()
        if closing:
            if stage == "activate":
                # 覆盖关窗自动轮询已超时，此后驱动才返回的路径。
                window._close_retry_timeout_s = 0.03
            assert not window.close()
            if stage == "activate":
                wait_for(app, lambda: window._close_retry_timeout_reported)
                window._close_retry_timeout_s = 5
        else:
            disconnect.click()
        title = window.ui.grp_hardvareConnection_SLM.title()
        assert window._sim_hardware_command_thread is not None
        assert window.isVisible() and slm.is_connected()
        assert calls[-1] == stage
    finally:
        release.set()

    if fail_first_reset:
        retry = window.ui.btn_SLM_refresh
        wait_for(app, lambda: window._sim_hardware_command_thread is None)
        QtTest.QTest.qWait(180)
        assert calls[-1] == "low_failed"
        assert window.isVisible() and slm.is_connected() and controller.is_immediate_live_engaged
        assert retry.isEnabled() and retry.text() == "重试关光"
        retry.click()
    if closing:
        wait_for(app, lambda: not window.runtime_heartbeat_timer.isActive())
        assert not window.isVisible()
    else:
        wait_for(app, lambda: not window.sim_slm_connected and window._sim_hardware_command_thread is None)
        assert window.isVisible()
    assert not slm.is_connected() and not controller.is_immediate_live_engaged
    after_cancel = calls[calls.index(stage) + 1:calls.index("disconnect")]
    assert set(after_cancel) <= {"low", "white_off", "low_failed"}
    if stage == "high":
        assert "low" in after_cancel
    if stage == "white_on":
        assert "white_off" in after_cancel
    assert calls.count("high") == (1 if stage == "high" else 0)
    assert ("等待退出" if closing else "等待断开") in title


@pytest.mark.parametrize("closing", [False, True], ids=["disconnect", "close"])
@pytest.mark.parametrize("fail_stop", [False, True], ids=["normal", "retry"])
def test_offline_slm_release_requires_confirmed_laser_off(app, offline_slm, closing, fail_stop):
    window = offline_slm
    controller = window.sim_acquisition_controller
    pick_offline_pattern(app, window, "488_1.75_2d_imm_f1")
    daq = controller.daq_adapter
    with mock.patch.object(daq, "set_all_low", wraps=daq.set_all_low) as low:
        if fail_stop:
            low.side_effect = HardwareError("simulated laser stop failure")
        if closing:
            assert not window.close()
        else:
            window.ui.btn_SLM_connection.click()
        if fail_stop:
            retry = window.ui.btn_SLM_refresh
            wait_for(app, lambda: window._sim_hardware_command_thread is None and low.called)
            # 跨过关窗的 100 ms 自动重试周期，失败后须等待操作者主动重试。
            QtTest.QTest.qWait(180)
            low.assert_called_once()
            assert retry.text() == "重试关光" and retry.isEnabled()
            assert window.isVisible() and controller.slm_adapter.is_connected()
            assert controller.is_immediate_live_engaged
            low.side_effect = None
            retry.click()
        if closing:
            wait_for(app, lambda: not window.runtime_heartbeat_timer.isActive())
            assert not window.isVisible()
        else:
            wait_for(app, lambda: not window.sim_slm_connected and window._sim_hardware_command_thread is None)
            assert window.isVisible()
        assert low.called and not controller.is_immediate_live_engaged
        assert not controller.slm_adapter.is_connected()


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


# test_legacy_fast_camera_still_renders_a_gray_frame（旧版高速相机显示，微流控控件）搬到了
# tests/microfluidics/test_single_capture_cellsorting_integration.py。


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
