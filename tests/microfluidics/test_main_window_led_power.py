from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path
from unittest import mock

import pytest
from PyQt5 import QtCore, QtWidgets

from sim_control.models import AppConfig
from .test_ui_regressions import load_windows_gui_fonts


CONTROL_ROOT = Path(__file__).resolve().parents[2] / "systems" / "microfluidics" / "control_wangbo"
if str(CONTROL_ROOT) not in sys.path:
    sys.path.insert(0, str(CONTROL_ROOT))
for module in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
    sys.modules.setdefault(module, types.ModuleType(module))
legacy_main = importlib.import_module("control_wangbo.main")


@pytest.fixture(scope="module")
def app():
    instance = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    load_windows_gui_fonts()
    return instance


class FakeController(QtCore.QObject):
    state_changed = QtCore.pyqtSignal(object)
    busy_changed = QtCore.pyqtSignal(bool)
    error = QtCore.pyqtSignal(str)
    shutdown_finished = QtCore.pyqtSignal()

    def __init__(self, config, backend, parent):
        super().__init__(parent)
        self.is_closing = False
        self.is_shutdown = False
        self.is_connected = False
        self.busy = False
        self.last_error = ""
        self.output_on = None
        self.initialize = mock.Mock(side_effect=self._start)
        self.disconnect = mock.Mock(side_effect=self._start)
        self.toggle = mock.Mock(side_effect=self._start)
        self.shutdown = mock.Mock(side_effect=self._shutdown)

    def _start(self):
        self.busy = True
        self.busy_changed.emit(True)
        return True

    def complete(self, output, *, connected=True, error=""):
        # Mirror the real controller: update snapshots, state, busy, then error.
        self.output_on = output
        self.is_connected = connected
        self.last_error = error
        self.state_changed.emit(output)
        self.busy = False
        self.busy_changed.emit(False)
        if error:
            self.error.emit(error)

    def _shutdown(self):
        self.is_closing = True
        self._start()


class Host(QtWidgets.QWidget):
    setup_led_power_control = legacy_main.MainWindow.setup_led_power_control
    _on_led_connect_clicked = legacy_main.MainWindow._on_led_connect_clicked
    _refresh_led_power_controls = legacy_main.MainWindow._refresh_led_power_controls
    _on_led_power_state_changed = legacy_main.MainWindow._on_led_power_state_changed
    _led_power_tooltip = legacy_main.MainWindow._led_power_tooltip
    _on_led_power_busy_changed = legacy_main.MainWindow._on_led_power_busy_changed
    _on_led_power_error = legacy_main.MainWindow._on_led_power_error
    _on_led_power_shutdown_finished = legacy_main.MainWindow._on_led_power_shutdown_finished

    def __init__(self):
        super().__init__()
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting
        self.ui = Ui_Single_Cell_Sorting()
        legacy_main.setup_scrollable_cellsorting_ui(self, self.ui)
        self.sim_app_config = AppConfig()
        self.sim_acquisition_controller = None


@pytest.fixture
def host(app):
    widget = Host()
    with mock.patch.object(legacy_main, "LedPowerController", FakeController):
        widget.setup_led_power_control()
    app.processEvents()
    yield widget
    widget.close()


def test_led_buttons_are_stacked_beside_sim9_in_scroll_content(app):
    widget = Host()
    try:
        led, sim9 = widget.ui.btn_led_power, widget.ui.btn_sim9_acquire
        connect = widget.ui.btn_led_connect
        assert connect.text() == "LED连接"
        assert connect.isEnabled()
        assert not led.isEnabled()
        assert led.text() == "LED：OFF"
        assert connect.parentWidget() is led.parentWidget()

        widget.resize(900, 600)
        widget.show()
        app.processEvents()
        panel = widget.ui.panel_sim
        controls = (connect, led, sim9, widget.ui.grp_simConfiguration)
        assert all(panel.isAncestorOf(control) for control in controls)
        connect_rect, led_rect, sim9_rect, config_rect = (
            QtCore.QRect(control.mapTo(panel, QtCore.QPoint()), control.size())
            for control in controls
        )
        assert connect_rect.center().x() == led_rect.center().x()
        assert connect_rect.bottom() < led_rect.top()
        assert sim9_rect.right() < led_rect.left()
        assert led_rect.bottom() < config_rect.top()

        scroll_area = widget.cellsorting_scroll_area
        scroll_area.ensureWidgetVisible(led.parentWidget(), 0, 0)
        app.processEvents()
        viewport = scroll_area.viewport()
        for button in (connect, led):
            assert viewport.rect().contains(QtCore.QRect(
                button.mapTo(viewport, QtCore.QPoint()), button.size(),
            ))
    finally:
        widget.close()


def test_wiring_is_idempotent_and_text_uses_confirmed_state(host):
    controller = host.led_power_controller
    host.setup_led_power_control()
    controller.initialize.assert_not_called()
    assert not host.ui.btn_led_power.isEnabled()
    assert host.ui.btn_led_power.text() == "LED：OFF"
    host.ui.btn_led_power.click()
    controller.toggle.assert_not_called()
    host.ui.btn_led_connect.click()
    controller.initialize.assert_called_once()
    assert not host.ui.btn_led_connect.isEnabled()
    host.ui.btn_led_connect.click()
    controller.initialize.assert_called_once()
    controller.complete(False)
    assert host.ui.btn_led_connect.text() == "断开LED"
    host.ui.btn_led_power.click()
    controller.toggle.assert_called_once()
    assert host.ui.btn_led_power.text() == "LED：OFF"
    assert not host.ui.btn_led_connect.isEnabled()
    host.ui.btn_led_power.click()
    controller.toggle.assert_called_once()
    controller.complete(True)
    assert host.ui.btn_led_power.text() == "LED：ON"
    host.ui.btn_led_power.click()
    assert controller.toggle.call_count == 2
    controller.complete(False)
    assert host.ui.btn_led_power.text() == "LED：OFF"


def test_manual_disconnect_then_reconnect_keeps_output_off(host):
    controller = host.led_power_controller
    host.ui.btn_led_connect.click()
    controller.complete(False)
    host.ui.btn_led_power.click()
    controller.complete(True)
    host.ui.btn_led_connect.click()
    controller.disconnect.assert_called_once()
    assert not host.ui.btn_led_power.isEnabled()
    controller.complete(False, connected=False)
    assert host.ui.btn_led_connect.text() == "LED连接"
    assert host.ui.btn_led_power.text() == "LED：OFF"
    assert not host.ui.btn_led_power.isEnabled()
    assert "已确认输出关闭并断开" in host.ui.btn_led_power.toolTip()
    host.ui.btn_led_connect.click()
    assert controller.initialize.call_count == 2
    controller.complete(False)
    assert host.ui.btn_led_power.isEnabled()
    assert host.ui.btn_led_power.text() == "LED：OFF"


@pytest.mark.parametrize("operation", ["connect", "on", "off", "disconnect"])
def test_only_failed_manual_operation_shows_error_and_allows_reconnection(host, operation, caplog):
    controller = host.led_power_controller
    if operation != "connect":
        controller.complete(operation in ("off", "disconnect"))
    button = host.ui.btn_led_connect if operation in ("connect", "disconnect") else host.ui.btn_led_power
    with mock.patch.object(legacy_main.qw.QMessageBox, "warning") as warning:
        button.click()
        controller.complete(None, connected=False, error="LED 电源控制失败：status timeout")
    warning.assert_called_once()
    assert "status timeout" in caplog.text
    assert host.ui.btn_led_power.text() == "LED：未知"
    assert "status timeout" in host.ui.btn_led_power.toolTip()
    assert not host.ui.btn_led_power.isEnabled()
    assert host.ui.btn_led_connect.isEnabled()
    assert host.ui.btn_led_connect.text() == "LED连接"
    host.ui.btn_led_connect.click()
    assert "status timeout" in host.ui.btn_led_power.toolTip()
    assert "OVP" in host.ui.btn_led_power.toolTip()
    controller.complete(False)
    assert "status timeout" not in host.ui.btn_led_power.toolTip()
    assert host.ui.btn_led_power.text() == "LED：OFF"


def test_existing_button_tooltip_describes_preparation_and_configured_values(host):
    controller = host.led_power_controller
    tooltip = host.ui.btn_led_power.toolTip()
    assert "2.7 V / 0.3 A" in tooltip
    assert "OVP 开启" in tooltip
    assert "OCP 开启" in tooltip
    assert "尚未回读" in tooltip
    assert "先点击" in tooltip
    assert host.ui.btn_led_power.text() == "LED：OFF"
    host.ui.btn_led_connect.click()
    assert "设置电压" in host.ui.btn_led_power.toolTip()
    controller.complete(False)
    assert "重新设置" in host.ui.btn_led_power.toolTip()
    controller.complete(True)
    host.ui.btn_led_power.click()
    assert "回读确认输出状态" in host.ui.btn_led_power.toolTip()
    controller.shutdown()
    assert "取消 LED 准备" in host.ui.btn_led_power.toolTip()


def test_tooltip_does_not_validate_bad_configuration_before_safe_off(host):
    host.sim_app_config.led_power.voltage_v = "invalid"
    host.sim_app_config.led_power.current_a = None
    host._on_led_power_state_changed(None)
    assert "invalid V / None A" in host.ui.btn_led_power.toolTip()


def test_close_waits_for_led_before_saving_and_other_hardware_cleanup(host):
    controller = host.led_power_controller
    host.persist_sim_app_config_from_ui = mock.Mock()
    host.stop_immediate_live_mode = mock.Mock()
    event = mock.Mock()
    legacy_main.MainWindow.closeEvent(host, event)
    controller.shutdown.assert_called_once()
    event.ignore.assert_called_once()
    host.persist_sim_app_config_from_ui.assert_not_called()
    host.stop_immediate_live_mode.assert_called_once_with(reset_dropdown=False)
    assert not host.ui.btn_led_power.isEnabled()
    assert not host.ui.btn_led_connect.isEnabled()
    controller.is_shutdown = True
    with mock.patch.object(legacy_main.QTimer, "singleShot") as later:
        controller.shutdown_finished.emit()
    later.assert_called_once_with(0, host.close)


@pytest.mark.parametrize("closing_state", ["is_closing", "is_shutdown", "_led_close_pending"])
def test_shutdown_and_late_errors_are_logged_without_a_popup(host, closing_state, caplog):
    controller = host.led_power_controller
    target = host if closing_state == "_led_close_pending" else controller
    setattr(target, closing_state, True)
    with mock.patch.object(legacy_main.qw.QMessageBox, "warning") as warning:
        controller.complete(None, connected=False, error="退出关灯失败：status timeout")
    warning.assert_not_called()
    assert "退出关灯失败" in caplog.text
    assert "status timeout" in host.ui.btn_led_power.toolTip()
    assert not host.ui.btn_led_connect.isEnabled()
    assert not host.ui.btn_led_power.isEnabled()


def test_close_reentry_finishes_cleanup_after_led_shutdown(host):
    host.persist_sim_app_config_from_ui = mock.Mock()
    host.save_current_settings_to_default = mock.Mock()
    host.stop_immediate_live_mode = mock.Mock()
    host.MCUTriggerThread = None
    host.FastCameraThread = None
    host.sim_preview_controller = mock.Mock()
    host.shutdown_sim_raw_stack_save_worker = mock.Mock()
    host.shutdown_sim_reconstruction_worker = mock.Mock()
    first, second = mock.Mock(), mock.Mock()
    legacy_main.MainWindow.closeEvent(host, first)
    first.ignore.assert_called_once()
    controller = host.led_power_controller
    controller.is_shutdown = True
    with mock.patch.object(legacy_main.QTimer, "singleShot") as later:
        controller.shutdown_finished.emit()
    later.assert_called_once_with(0, host.close)
    with mock.patch.object(legacy_main.time, "sleep"), mock.patch.object(
        legacy_main.qw.QMessageBox, "warning",
    ) as warning:
        legacy_main.MainWindow.closeEvent(host, second)
    warning.assert_not_called()
    second.accept.assert_called_once()
    controller.shutdown.assert_called_once()
    host.persist_sim_app_config_from_ui.assert_called_once()
    host.save_current_settings_to_default.assert_called_once()
    host.sim_preview_controller.shutdown.assert_called_once()
    host.shutdown_sim_raw_stack_save_worker.assert_called_once()
    host.shutdown_sim_reconstruction_worker.assert_called_once()


def test_close_starts_led_off_alongside_existing_acquisition_cancel(host):
    acquisition = types.SimpleNamespace(is_busy=True, stop=mock.Mock(), stage_adapter=None)
    host.sim_acquisition_controller = acquisition
    event = mock.Mock()
    with mock.patch.object(legacy_main.QTimer, "singleShot"):
        legacy_main.MainWindow.closeEvent(host, event)
    acquisition.stop.assert_called_once()
    host.led_power_controller.shutdown.assert_called_once()
    event.ignore.assert_called_once()


def test_close_retry_timeout_keeps_gui_responsive_without_synthetic_close(app):
    status = QtWidgets.QLabel()
    legacy_thread = object()
    legacy_worker = object()
    legacy_bridge = object()
    host = types.SimpleNamespace(
        _close_retry_started_at=100.0,
        _close_retry_timeout_reported=False,
        _close_retry_timeout_s=5.0,
        _legacy_close_retry_scheduled=False,
        _legacy_camera_refresh_thread=legacy_thread,
        _legacy_camera_refresh_worker=legacy_worker,
        _legacy_camera_refresh_bridge=legacy_bridge,
        ui=types.SimpleNamespace(lbl_main_zscan_status=status),
        close=mock.Mock(),
    )
    with mock.patch.object(legacy_main.time, "monotonic", return_value=106.0), mock.patch.object(
        legacy_main.QTimer, "singleShot"
    ) as single_shot:
        retry_scheduled = legacy_main.MainWindow._schedule_close_retry(host, delay_ms=50)

    assert retry_scheduled is False
    host.close.assert_not_called()
    single_shot.assert_not_called()
    assert host._close_retry_timeout_reported is True
    assert "后台硬件操作仍在收尾" in status.text()
    assert host._legacy_camera_refresh_thread is legacy_thread
    assert host._legacy_camera_refresh_worker is legacy_worker
    assert host._legacy_camera_refresh_bridge is legacy_bridge


def test_loading_legacy_experiment_preserves_machine_led_settings():
    config = AppConfig()
    config.led_power.port = "COM4"
    config.led_power.voltage_v = 2.7
    config.led_power.current_a = 0.3
    merged = legacy_main.merge_legacy_sim_control_payload(
        config, {"led_power": {"port": "COM99"}},
    )
    assert merged.led_power.port == "COM4"
    assert merged.led_power.voltage_v == 2.7
    assert merged.led_power.current_a == 0.3
    assert merged.led_power is not config.led_power
