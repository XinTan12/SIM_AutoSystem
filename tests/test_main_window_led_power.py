"""LED 电源按钮：共用 SIM 主界面 ``SimMainWindow`` 上的接线、提示和关窗时的 LED 关灯顺序。

只测 SIM，放在 ``tests/`` 根目录，不导入微流控主窗口。需要微流控主窗口的部分（LED 按钮在微流控
两列布局滚动区里的可达性、走到单片机/高速相机收尾钩子和参数文件保存的关窗重入、关窗重试超时后
高速相机枚举线程的引用）在 ``tests/microfluidics/test_main_window_led_power_integration.py``。
"""

from __future__ import annotations

import time
import types
from unittest import mock

import pytest
from PyQt5 import QtCore, QtWidgets

from sim_control.legacy_settings import merge_legacy_sim_control_payload
from sim_control.main_window import SimMainWindow
from sim_control.models import AppConfig
from tests.sim_main_window_support import load_windows_gui_fonts, patch_window_global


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
    setup_led_power_control = SimMainWindow.setup_led_power_control
    _on_led_connect_clicked = SimMainWindow._on_led_connect_clicked
    _refresh_led_power_controls = SimMainWindow._refresh_led_power_controls
    _on_led_power_state_changed = SimMainWindow._on_led_power_state_changed
    _led_power_tooltip = SimMainWindow._led_power_tooltip
    _on_led_power_busy_changed = SimMainWindow._on_led_power_busy_changed
    _on_led_power_error = SimMainWindow._on_led_power_error
    _on_led_power_shutdown_finished = SimMainWindow._on_led_power_shutdown_finished
    # closeEvent 会调用的系统钩子，用 SimMainWindow 的默认实现（什么都不做）。
    _close_system_begin = SimMainWindow._close_system_begin
    _system_busy_threads = SimMainWindow._system_busy_threads
    _close_system_workers = SimMainWindow._close_system_workers
    _close_system_final = SimMainWindow._close_system_final

    def __init__(self):
        super().__init__()
        # 和 SimMainWindow 一样建窗口内容：SIM 面板（Ui_panel_sim）放进可滚动区域，self.ui.panel_sim 是面板。
        SimMainWindow._build_content(self)
        self.sim_app_config = AppConfig()
        self.sim_acquisition_controller = None


@pytest.fixture
def host(app):
    widget = Host()
    with patch_window_global("LedPowerController", FakeController):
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
        # 在微流控两列布局滚动区（cellsorting_scroll_area）里滚动后两个按钮都在视口内的检查拆到了
        # tests/microfluidics/test_main_window_led_power_integration.py。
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
    with mock.patch.object(QtWidgets.QMessageBox, "warning") as warning:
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
    SimMainWindow.closeEvent(host, event)
    controller.shutdown.assert_called_once()
    event.ignore.assert_called_once()
    host.persist_sim_app_config_from_ui.assert_not_called()
    host.stop_immediate_live_mode.assert_called_once_with(reset_dropdown=False)
    assert not host.ui.btn_led_power.isEnabled()
    assert not host.ui.btn_led_connect.isEnabled()
    controller.is_shutdown = True
    with mock.patch.object(QtCore.QTimer, "singleShot") as later:
        controller.shutdown_finished.emit()
    later.assert_called_once_with(0, host.close)


@pytest.mark.parametrize("closing_state", ["is_closing", "is_shutdown", "_led_close_pending"])
def test_shutdown_and_late_errors_are_logged_without_a_popup(host, closing_state, caplog):
    controller = host.led_power_controller
    target = host if closing_state == "_led_close_pending" else controller
    setattr(target, closing_state, True)
    with mock.patch.object(QtWidgets.QMessageBox, "warning") as warning:
        controller.complete(None, connected=False, error="退出关灯失败：status timeout")
    warning.assert_not_called()
    assert "退出关灯失败" in caplog.text
    assert "status timeout" in host.ui.btn_led_power.toolTip()
    assert not host.ui.btn_led_connect.isEnabled()
    assert not host.ui.btn_led_power.isEnabled()


# test_close_reentry_finishes_cleanup_after_led_shutdown（第二次关窗走到单片机/高速相机收尾钩子
# 和参数文件保存）搬到了 tests/microfluidics/test_main_window_led_power_integration.py。


def test_close_starts_led_off_alongside_existing_acquisition_cancel(host):
    acquisition = types.SimpleNamespace(is_busy=True, stop=mock.Mock(), stage_adapter=None)
    host.sim_acquisition_controller = acquisition
    event = mock.Mock()
    with mock.patch.object(QtCore.QTimer, "singleShot"):
        SimMainWindow.closeEvent(host, event)
    acquisition.stop.assert_called_once()
    host.led_power_controller.shutdown.assert_called_once()
    event.ignore.assert_called_once()


def test_close_retry_timeout_keeps_gui_responsive_without_synthetic_close(app):
    # 原测试还断言高速相机枚举线程（_legacy_camera_refresh_*）的引用保留，那一半拆到了
    # tests/microfluidics/test_main_window_led_power_integration.py。
    status = QtWidgets.QLabel()
    host = types.SimpleNamespace(
        _close_retry_started_at=100.0,
        _close_retry_timeout_reported=False,
        _close_retry_timeout_s=5.0,
        _legacy_close_retry_scheduled=False,
        ui=types.SimpleNamespace(lbl_main_zscan_status=status),
        close=mock.Mock(),
    )
    with mock.patch.object(time, "monotonic", return_value=106.0), mock.patch.object(
        QtCore.QTimer, "singleShot"
    ) as single_shot:
        retry_scheduled = SimMainWindow._schedule_close_retry(host, delay_ms=50)

    assert retry_scheduled is False
    host.close.assert_not_called()
    single_shot.assert_not_called()
    assert host._close_retry_timeout_reported is True
    assert "后台硬件操作仍在收尾" in status.text()


def test_loading_legacy_experiment_preserves_machine_led_settings():
    config = AppConfig()
    config.led_power.port = "COM4"
    config.led_power.voltage_v = 2.7
    config.led_power.current_a = 0.3
    merged = merge_legacy_sim_control_payload(
        config, {"led_power": {"port": "COM99"}},
    )
    assert merged.led_power.port == "COM4"
    assert merged.led_power.voltage_v == 2.7
    assert merged.led_power.current_a == 0.3
    assert merged.led_power is not config.led_power
