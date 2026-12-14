"""真实 Qt 派发 + 仿真 SLM，GUI 心跳正常时也能诊断单条硬件命令。"""

import json
import time
from threading import Event
from unittest.mock import Mock

import pytest
from PyQt5.QtWidgets import QMessageBox
from PyQt5.QtTest import QTest

from sim_control.adapters import NIDaqAdapter
from sim_control.errors import HardwareError
from sim_control.runtime_diagnostics import (
    HardwareCommandTrace, RuntimeDiagnostics, command_stage, command_trace_scope,
)
from tests.test_single_capture_integration import app, offline_slm, pick_offline_pattern, wait_for, window


def test_stage_exception_and_nested_restore():
    trace = HardwareCommandTrace("SLM alignment", "example", 561)
    with command_trace_scope(trace):
        with command_stage("外层"):
            with pytest.raises(RuntimeError, match="offline"):
                with command_stage("内层"):
                    raise RuntimeError("offline")
            assert trace.status()[0] == "外层"
    trace.finish()
    events, finished = trace.drain()
    assert finished
    ends = [e for e in events if e["event"] == "stage_end"]
    assert [e["stage"] for e in ends] == ["内层", "外层"]
    assert ends[0]["error"] == "RuntimeError: offline" and ends[1]["error"] is None
    assert ends[1]["duration_s"] >= ends[0]["duration_s"]


def test_slow_activation_with_responsive_gui(app, offline_slm, tmp_path, monkeypatch):
    gui = offline_slm
    diag = RuntimeDiagnostics("integrated_gui", log_dir=tmp_path, check_interval_s=0.05)
    gui.runtime_diagnostics = diag
    diag.start()
    slm = gui.sim_acquisition_controller.slm_adapter
    entered, release = Event(), Event()

    def stalled_activation():
        entered.set()
        assert release.wait(12)

    monkeypatch.setattr(slm, "activate_prepared_patterns", stalled_activation)
    combo = gui.ui.cmb_SLM_immediateRO
    group = gui.ui.grp_hardvareConnection_SLM
    name = "488_1.75_2d_imm_f1"
    path = tmp_path / "integrated_gui_commands.log"
    try:
        combo.setCurrentIndex(combo.findText(name))
        combo.activated.emit(combo.currentIndex())
        wait_for(app, entered.is_set)
        wait_for(app, lambda: "激活 SLM 图案" in group.title())
        gui.ui.btn_SLM_connection.click()
        assert "等待断开" in group.title() and not gui.ui.btn_SLM_connection.isEnabled()
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            if path.exists() and "stalled_activation" in path.read_text(encoding="utf-8"):
                break
            QTest.qWait(30)
        assert not combo.isEnabled() and gui.sim_slm_connected
        assert diag.snapshot()["heartbeat_age_s"] < 1
    finally:
        release.set()
        wait_for(app, lambda: gui._sim_hardware_command_thread is None)
        diag.stop()
        diag._thread.join(2)
    assert not gui.sim_slm_connected
    assert not gui.sim_acquisition_controller.daq_adapter.set_line_calls
    log = path.read_text(encoding="utf-8")
    assert "stalled_activation" in log and not (tmp_path / "integrated_gui_stall.log").exists()
    events = [json.loads(line) for line in log.splitlines() if line.startswith("{")]
    stall, = [e for e in events if e["event"] == "command_stall"]
    assert (stall["pattern"], stall["wavelength_nm"], stall["stage"]) == (name, 488, "激活 SLM 图案")
    assert stall["elapsed_s"] >= 5 and stall["thread_running"] and stall["cancel_requested"]
    assert stall["disabled_reason"] == "等待断开"
    assert not stall["pattern_enabled"] and not stall["disconnect_enabled"]
    assert any(e["event"] == "released" and e["command_id"] == stall["command_id"] for e in events)


def test_delayed_slm_disconnect_resumes_close_after_retry_deadline(app, offline_slm, monkeypatch):
    gui = offline_slm
    pick_offline_pattern(app, gui, "488_1.75_2d_imm_f1")
    controller = gui.sim_acquisition_controller
    entered, release = Event(), Event()
    disconnect = controller.slm_adapter.disconnect

    def delayed_disconnect():
        entered.set()
        assert release.wait(6)
        disconnect()

    monkeypatch.setattr(controller.slm_adapter, "disconnect", delayed_disconnect)
    gui._close_retry_timeout_s = 0.25
    try:
        assert not gui.close()
        wait_for(app, entered.is_set)
        wait_for(app, lambda: gui._close_retry_timeout_reported)
        assert gui.isVisible() and not controller.is_immediate_live_engaged
        assert controller.shutdown_trace.status()[0] == "断开 SLM"
    finally:
        release.set()
    wait_for(app, lambda: not gui.isVisible())
    assert not controller.slm_adapter.is_connected()


@pytest.mark.parametrize("action", ["timeout", "disconnect", "close"])
@pytest.mark.parametrize("pattern", ["488_1.75_2d_imm_f1", "Test Pattern"])
def test_daq_open_failure_recovers_slm_controls(app, offline_slm, monkeypatch, action, pattern):
    gui = offline_slm
    controller = gui.sim_acquisition_controller
    entered, release, cancelled = Event(), Event(), Event()

    def open_port(_device, *, cancel_event=None):
        entered.set()
        if action == "timeout":
            assert release.wait(5)
            raise HardwareError("创建 DAQ 任务超时")
        assert cancel_event.wait(5)
        cancelled.set()
        if action == "disconnect":
            raise HardwareError("作废的 DAQ 任务返回失败")
        return False

    port = Mock()
    port.open.side_effect = open_port
    daq = NIDaqAdapter()
    monkeypatch.setattr(daq, "_available", True)
    monkeypatch.setattr(daq, "_immediate_port", port)
    monkeypatch.setattr(controller, "daq_adapter", daq)
    activate = Mock(wraps=controller.slm_adapter.activate_prepared_patterns)
    white = Mock(wraps=controller.slm_adapter.set_white_test_pattern)
    monkeypatch.setattr(controller.slm_adapter, "activate_prepared_patterns", activate)
    monkeypatch.setattr(controller.slm_adapter, "set_white_test_pattern", white)
    warning = QMessageBox.warning
    warning.reset_mock()
    combo = gui.ui.cmb_SLM_immediateRO
    index = combo.findText(pattern)
    assert index > 0
    try:
        combo.setCurrentIndex(index)
        combo.activated.emit(index)
        wait_for(app, entered.is_set)
        assert not combo.isEnabled()
        if action == "disconnect":
            gui.ui.btn_SLM_connection.click()
            wait_for(app, lambda: not gui.sim_slm_connected and gui._sim_hardware_command_thread is None)
        elif action == "close":
            assert not gui.close()
            wait_for(app, lambda: not gui.isVisible())
        else:
            release.set()
            wait_for(app, lambda: gui._sim_hardware_command_thread is None)
            assert combo.isEnabled() and combo.currentData() is None
            assert gui.ui.btn_SLM_connection.isEnabled()
            assert "创建 DAQ 任务超时" in gui.ui.grp_hardvareConnection_SLM.toolTip()
    finally:
        release.set()

    assert cancelled.is_set() == (action != "timeout")
    assert not controller.is_immediate_live_engaged
    assert controller.slm_adapter.is_connected() == (action == "timeout")
    port.write.assert_not_called()
    activate.assert_not_called()
    white.assert_not_called()
    warning.assert_not_called()


def test_cold_start_daq_timeout_resumes_close_after_retry_deadline(app, window, monkeypatch):
    controller = window.sim_acquisition_controller
    window.ui.btn_sCMOS_connection.click()
    window.show()
    window.refresh_sim_slm_devices()
    entered, release = Event(), Event()

    def delayed_reset():
        entered.set()
        assert release.wait(5)
        raise HardwareError("创建 DAQ 任务超时")

    monkeypatch.setattr(controller, "reset_all_daq_low", delayed_reset)
    window._close_retry_timeout_s = 0.25
    try:
        window.ui.btn_SLM_connection.click()
        wait_for(app, entered.is_set)
        assert not window.close()
        wait_for(app, lambda: window._close_retry_timeout_reported)
        assert window.isVisible()
    finally:
        release.set()
    wait_for(app, lambda: not window.isVisible())
    assert not controller.slm_adapter.is_connected()


@pytest.mark.parametrize("partial_connect", [False, True], ids=["R11-connected", "R11-info-error"])
def test_cold_start_daq_timeout_blocks_slm_changes_until_refresh_confirms_low(
    app, window, monkeypatch, partial_connect,
):
    controller = window.sim_acquisition_controller
    window.show()
    window.refresh_sim_slm_devices()
    timeout = HardwareError("创建 DAQ 任务超时")
    reset = Mock(side_effect=[timeout, timeout, None])
    slm = controller.slm_adapter
    scan = Mock(wraps=slm.list_running_orders_with_activation)
    select = Mock(wraps=slm.select_running_order)
    monkeypatch.setattr(controller, "reset_all_daq_low", reset)
    monkeypatch.setattr(slm, "list_running_orders_with_activation", scan)
    monkeypatch.setattr(slm, "select_running_order", select)
    if partial_connect:
        connect = slm.connect

        def fail_after_open(**kwargs):
            connect(**kwargs)
            raise HardwareError("R11 repertoire read failed after opening WinUSB")

        monkeypatch.setattr(slm, "connect", fail_after_open)

    window.ui.btn_SLM_connection.click()
    wait_for(app, lambda: window.sim_slm_connected and window._slm_connect_thread is None)
    combo = window.ui.cmb_SLM_immediateRO
    refresh = window.ui.btn_SLM_refresh
    widefield = window.ui.btn_widefield_acquire
    assert controller.repertoire_profile is None
    assert window.ui.btn_SLM_connection.isEnabled() and refresh.isEnabled() and not combo.isEnabled()
    assert "点击 Refresh" in window.ui.grp_hardvareConnection_SLM.title()
    assert not widefield.isEnabled()
    assert not window.trigger_widefield_acquisition()
    scan.assert_not_called()
    select.assert_not_called()

    refresh.click()
    wait_for(app, lambda: reset.call_count == 2 and window._sim_hardware_command_thread is None)
    scan.assert_not_called()
    select.assert_not_called()
    assert not combo.isEnabled()

    refresh.click()
    wait_for(app, lambda: window._sim_hardware_command_thread is None and combo.isEnabled())
    assert reset.call_count == 3
    scan.assert_called_once()
    select.assert_called_once()
    assert controller.repertoire_profile is not None
    assert not controller.is_immediate_live_engaged
    assert widefield.isEnabled()


def test_disconnect_while_selecting_formal_order_after_wavelength_change(app, offline_slm, monkeypatch):
    gui = offline_slm
    controller = gui.sim_acquisition_controller
    entered, release = Event(), Event()
    select = controller.select_running_order_for_task

    def delayed_select(*args):
        entered.set()
        assert release.wait(6)
        return select(*args)

    monkeypatch.setattr(controller, "select_running_order_for_task", delayed_select)
    laser = gui.ui.cmb_SLM_laser
    try:
        laser.setCurrentIndex(laser.findData(561))
        wait_for(app, entered.is_set)
        wait_for(app, lambda: "选择正式图案" in gui.ui.grp_hardvareConnection_SLM.title())
        gui.ui.btn_SLM_connection.click()
        assert "等待断开" in gui.ui.grp_hardvareConnection_SLM.title()
        assert gui.sim_slm_connected and not gui.ui.btn_SLM_connection.isEnabled()
    finally:
        release.set()
    wait_for(app, lambda: not gui.sim_slm_connected and gui._sim_hardware_command_thread is None)
    assert not controller.daq_adapter.set_line_calls


@pytest.mark.parametrize("async_daq", [False, True], ids=["sync", "async"])
def test_missing_daq_names_device_and_retries_only_after_correct_mapping(app, window, monkeypatch, async_daq):
    """The SLM may connect to USB without a usable DAQ; don't guess a replacement card."""
    controller = window.sim_acquisition_controller
    daq = controller.daq_adapter
    scan = Mock(wraps=controller.slm_adapter.list_running_orders_with_activation)
    monkeypatch.setattr(controller.slm_adapter, "list_running_orders_with_activation", scan)
    monkeypatch.setattr(daq, "list_devices", lambda **kwargs: ["Dev2"])
    attempts = []

    def reset(device):
        attempts.append(device)
        if device == "Dev1":
            raise HardwareError("Device Specified: Dev1\n\nStatus Code: -201003")

    monkeypatch.setattr(daq, "set_all_low", reset)
    window.show()
    window.refresh_sim_slm_devices()
    ui = window.ui
    ui.btn_SLM_connection.click()
    wait_for(app, lambda: window.sim_slm_connected and window._slm_connect_thread is None)
    group = ui.grp_hardvareConnection_SLM
    assert "Dev1" in group.title() and "DAQ" in group.title()
    assert "DAQ" in ui.btn_SLM_refresh.toolTip() and "-201003" in group.toolTip()
    assert "Refresh" in ui.btn_SLM_refresh.toolTip()
    assert not ui.cmb_SLM_immediateRO.isEnabled()
    scan.assert_not_called()
    assert attempts == ["Dev1"]

    # Exercise the production dispatch path without replacing the simulation backend.
    monkeypatch.setattr(type(window), "_daq_sync_uses_async_command", lambda self: async_daq)

    def refresh_daq():
        ui.btn_main_daq_refresh.click()
        if async_daq:
            assert window._main_daq_refresh_thread is not None
        wait_for(app, lambda: window._main_daq_refresh_thread is None and window._sim_hardware_command_thread is None)

    def select_dev2():
        index = ui.cmb_main_daq_device.findText("Dev2")
        assert index >= 0
        ui.cmb_main_daq_device.setCurrentIndex(index)
        wait_for(app, lambda: window._main_daq_refresh_thread is None and window._sim_hardware_command_thread is None)

    # Discovery alone may not select a replacement device or apply mapping.
    apply = controller.apply_daq_config
    rejected = Mock(side_effect=HardwareError("rejected"))
    monkeypatch.setattr(controller, "apply_daq_config", rejected)
    refresh_daq()
    rejected.assert_not_called()
    assert window.sim_app_config.daq.device_name == controller.daq_config.device_name == "Dev1"
    assert attempts == ["Dev1"]

    # A rejected explicit edit leaves the previous effective mapping in place.
    select_dev2()
    rejected.assert_called_once()
    assert window.sim_app_config.daq.device_name == controller.daq_config.device_name == "Dev1"
    assert ui.cmb_main_daq_device.currentText() == "Dev1"
    assert not ui.cmb_SLM_immediateRO.isEnabled()
    scan.assert_not_called()
    assert attempts == ["Dev1"]

    monkeypatch.setattr(controller, "apply_daq_config", apply)
    select_dev2()
    assert window.sim_app_config.daq.device_name == "Dev2"
    assert controller.daq_config.device_name == "Dev2"
    assert "Dev2" in group.title() and "Refresh" in group.title()
    assert not ui.cmb_SLM_immediateRO.isEnabled()
    scan.assert_not_called()
    ui.btn_SLM_refresh.click()
    wait_for(app, lambda: window._sim_hardware_command_thread is None and ui.cmb_SLM_immediateRO.isEnabled())
    scan.assert_called_once()
    assert attempts == ["Dev1", "Dev2"]
    assert not daq.set_line_calls and not controller.is_immediate_live_engaged
    assert "Dev1" not in group.toolTip() and "Dev1" not in ui.btn_SLM_refresh.toolTip()
