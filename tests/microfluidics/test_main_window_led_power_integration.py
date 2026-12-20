"""LED 电源按钮相关、必须用微流控主窗口才能测的部分。

从 ``tests/test_main_window_led_power.py`` 拆出来：

- LED 两个按钮在微流控两列布局的滚动区（``cellsorting_scroll_area``）里滚动后都在视口内；
- 第二次关窗走完整个收尾：经过微流控的单片机/高速相机收尾钩子（``MCUTriggerThread``、
  ``FastCameraThread``），最终配置经写盘线程写成一次、窗口内容容器被禁用；
- 关窗重试超时后，高速相机枚举线程（``_legacy_camera_refresh_*``）的引用原样保留。

LED 接线、提示和关灯顺序本身只碰 SIM，留在根目录那个文件里。宿主按微流控主窗口的
``_build_content`` 建控件树，``closeEvent`` 调用的系统钩子用微流控 ``MainWindow`` 的实现。
"""

from __future__ import annotations

import importlib
import sys
import time
import types
from pathlib import Path
from unittest import mock

import pytest
from PyQt5 import QtCore, QtTest, QtWidgets

from sim_control.config_writer import ConfigWriter
from sim_control.main_window import SimMainWindow
from sim_control.models import AppConfig
from tests.sim_main_window_support import load_windows_gui_fonts

from .main_window_support import patch_main_window_global

# control_wangbo 目录已由 tests/microfluidics/__init__.py 放进 sys.path；
# main.py 顶部会 import 单片机、高速相机模块，没加载过时换成空模块。
for module in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
    sys.modules.setdefault(module, types.ModuleType(module))
legacy_main = importlib.import_module("control_wangbo.main")


@pytest.fixture(scope="module")
def app():
    instance = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    load_windows_gui_fonts()
    return instance


class FakeController(QtCore.QObject):
    """LED 电源 controller 的替身（与根目录测试里的同名类相同）。"""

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
    # closeEvent 会调用的系统钩子，用微流控主窗口的实现（停高速相机显示、等枚举线程、
    # 停单片机和高速相机 worker、关 ROI 写盘线程池）。
    _close_system_begin = legacy_main.MainWindow._close_system_begin
    _system_busy_threads = legacy_main.MainWindow._system_busy_threads
    _close_system_workers = legacy_main.MainWindow._close_system_workers
    _close_system_final = legacy_main.MainWindow._close_system_final
    _content_widget = legacy_main.MainWindow._content_widget
    # 微流控 _build_content 用它把共用 SIM 面板装进表单里的 panel_sim 容器。
    _setup_sim_panel = SimMainWindow._setup_sim_panel
    _install_sim9_group_count = legacy_main.MainWindow._install_sim9_group_count
    _sync_sim9_group_count_enabled = legacy_main.MainWindow._sync_sim9_group_count_enabled

    def __init__(self):
        super().__init__()
        # 和微流控主窗口一样建控件树：微流控表单 + 装进 panel_sim 的 SIM 面板 + cellsorting_scroll_area。
        legacy_main.MainWindow._build_content(self)
        self.sim_app_config = AppConfig()
        self.sim_acquisition_controller = None


@pytest.fixture
def host(app):
    widget = Host()
    with patch_main_window_global("LedPowerController", FakeController):
        widget.setup_led_power_control()
    app.processEvents()
    yield widget
    widget.close()


def test_led_buttons_are_reachable_in_cellsorting_scroll_area(app):
    """拆自根目录 test_led_buttons_are_stacked_beside_sim9_in_scroll_content：微流控滚动区那一半。"""
    widget = Host()
    try:
        led = widget.ui.btn_led_power
        connect = widget.ui.btn_led_connect
        widget.resize(900, 600)
        widget.show()
        app.processEvents()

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


def test_close_reentry_finishes_cleanup_after_led_shutdown(host):
    """第二次关窗走完整个收尾：微流控的单片机/高速相机收尾钩子，然后最终配置经写盘线程写成一次。"""
    saved = []
    writer = ConfigWriter("final_config.json", save_func=lambda config, path: saved.append((config, Path(path))))
    host._config_writer = writer
    host._config_lock = None
    host.persist_sim_app_config_from_ui = mock.Mock()
    host.sync_sim_camera_config_from_ui = mock.Mock()
    host._persist_main_recon_config_from_ui = mock.Mock()
    host._persist_main_zscan_config_from_ui = mock.Mock()
    host.stop_immediate_live_mode = mock.Mock()
    host.MCUTriggerThread = None
    host.FastCameraThread = None
    host.sim_preview_controller = mock.Mock()
    host.shutdown_sim_raw_stack_save_worker = mock.Mock()
    host.shutdown_sim_reconstruction_worker = mock.Mock()
    final_config = AppConfig()
    final_config.save.next_number = 4242
    first = mock.Mock()
    try:
        with mock.patch.object(SimMainWindow, "_build_sim_config_snapshot", return_value=final_config):
            legacy_main.MainWindow.closeEvent(host, first)
            first.ignore.assert_called_once()
            # 等 LED 关灯这一阶段还没有最终快照，内容容器仍可用。
            assert getattr(host, "_close_final_save", None) is None
            assert host.cellsorting_content_widget.isEnabled()
            assert saved == []
            controller = host.led_power_controller
            controller.is_shutdown = True
            with mock.patch.object(QtCore.QTimer, "singleShot") as later:
                controller.shutdown_finished.emit()
            later.assert_called_once_with(0, host.close)
            # 最终保存阶段：写盘线程写完之前窗口保持打开，之后才接受关闭。
            accepted = None
            deadline = time.monotonic() + 5
            with mock.patch.object(time, "sleep"), mock.patch.object(
                QtWidgets.QMessageBox, "warning",
            ) as warning:
                while time.monotonic() < deadline:
                    accepted = mock.Mock()
                    legacy_main.MainWindow.closeEvent(host, accepted)
                    if accepted.accept.called:
                        break
                    QtTest.QTest.qWait(10)
            warning.assert_not_called()
            accepted.accept.assert_called_once()
            controller.shutdown.assert_called_once()
            # 最终快照只写了一次，由写盘线程写成；写盘线程之后已退出。
            assert [config.save.next_number for config, _path in saved] == [4242]
            assert writer.is_stopped
            assert not host.cellsorting_content_widget.isEnabled()
            host.persist_sim_app_config_from_ui.assert_not_called()
            # 等写盘期间每次再进入关窗都会重新提交这三个（幂等的）关闭请求。
            host.sim_preview_controller.shutdown.assert_called_with(wait=False)
            host.shutdown_sim_raw_stack_save_worker.assert_called()
            host.shutdown_sim_reconstruction_worker.assert_called()
    finally:
        writer.stop(2.0)


def test_close_retry_timeout_keeps_legacy_camera_refresh_references(app):
    """拆自根目录 test_close_retry_timeout_keeps_gui_responsive_without_synthetic_close：
    关窗重试到时限放弃后，不释放仍在运行的高速相机枚举线程、worker 和回调桥的引用。"""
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
    with mock.patch.object(time, "monotonic", return_value=106.0), mock.patch.object(
        QtCore.QTimer, "singleShot"
    ):
        retry_scheduled = legacy_main.MainWindow._schedule_close_retry(host, delay_ms=50)

    # 先确认走的是超时放弃那条路（这一条与根目录那一半相同），再检查引用。
    assert retry_scheduled is False
    assert host._legacy_camera_refresh_thread is legacy_thread
    assert host._legacy_camera_refresh_worker is legacy_worker
    assert host._legacy_camera_refresh_bridge is legacy_bridge
