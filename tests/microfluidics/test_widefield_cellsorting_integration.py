"""宽场按钮在微流控主窗口里的布局检查。

从 ``tests/test_widefield_integration.py`` 的 ``test_widefield_button_layout_wiring_and_interlock``
拆出来的、依赖微流控两列布局滚动区（``cellsorting_scroll_area``）的那一半：窗口 900×600 时没有
横向滚动，宽场按钮滚动到后完整可见。按钮接线、互锁和 SIM 面板内部的布局留在根目录那个文件里。
"""

from __future__ import annotations

import importlib
import sys
import types
from unittest import mock

import pytest
from PyQt5 import QtWidgets

from sim_control.main_window import SimMainWindow
from sim_control.models import AppConfig
from tests.sim_main_window_support import load_windows_gui_fonts


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def main(monkeypatch):
    # control_wangbo 目录已由 tests/microfluidics/__init__.py 放进 sys.path；
    # main.py 顶部会 import 单片机、高速相机模块，没加载过时换成空模块。
    for name in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    return importlib.import_module("control_wangbo.main")


def test_widefield_button_is_reachable_in_cellsorting_scroll_area(app, main):
    """拆自根目录 test_widefield_button_layout_wiring_and_interlock：微流控滚动区那一半。

    宿主按微流控主窗口 ``_build_content`` 的做法建；按钮状态与原测试做布局检查时相同
    （待重试关光，按钮文字是“重试关光”）。
    """
    load_windows_gui_fonts()
    host = QtWidgets.QWidget()
    host._setup_sim_panel = types.MethodType(SimMainWindow._setup_sim_panel, host)
    # Keep the lightweight host's real microfluidics panel, including burst controls.
    host._install_sim9_group_count = types.MethodType(main.MainWindow._install_sim9_group_count, host)
    host._sync_sim9_group_count_enabled = types.MethodType(main.MainWindow._sync_sim9_group_count_enabled, host)
    main.MainWindow._build_content(host)
    host.sim_app_config = AppConfig()
    host.sim_acquisition_controller = types.SimpleNamespace(is_busy=False, widefield_cleanup_pending=False)
    host.sim_camera_connected = host.sim_slm_connected = True
    host.on_sim_camera_setting_changed = mock.Mock()
    host._on_main_red_laser_changed = mock.Mock()
    host._reset_immediate_ro_dropdown = mock.Mock()
    host.on_immediate_ro_changed = mock.Mock()
    host._update_immediate_ro_dropdown_tooltip = mock.Mock()
    try:
        SimMainWindow._build_sim_immediate_and_acquire_controls(host)
        button = host.ui.btn_widefield_acquire
        host.sim_acquisition_in_progress = False
        host.sim_acquisition_controller.widefield_cleanup_pending = True
        SimMainWindow._update_widefield_button(host)

        host.resize(900, 600)
        host.show()
        app.processEvents()
        assert host.cellsorting_scroll_area.horizontalScrollBar().maximum() == 0
        host.cellsorting_scroll_area.ensureWidgetVisible(button)
        assert button.visibleRegion().boundingRect() == button.rect()
    finally:
        host.close()
