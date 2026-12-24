"""单张采集相关、必须用微流控主窗口才能测的部分。

从 ``tests/test_single_capture_integration.py`` 拆出来：

- 单张采集按钮在微流控两列布局的滚动区（``cellsorting_scroll_area``）里滚动后能完整显示；
- 旧版高速相机帧仍按灰度上限渲染（微流控控件 ``spb_fastCamera_displayGray_max``、``lb_cameraView``）。

按钮接线、互锁和单张采集流程只碰 SIM，留在根目录那个文件里测 ``SimMainWindow``。
"""

from __future__ import annotations

import importlib
import sys
import time
import types
from unittest import mock

import numpy as np
import pytest
from PyQt5 import QtTest, QtWidgets

from sim_control.main_window import SimMainWindow
from sim_control.models import AppConfig, BackendConfig, ZScanConfig
from tests.sim_main_window_support import load_windows_gui_fonts

from .main_window_support import patch_main_window_global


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


def wait_for(app, predicate):
    deadline = time.monotonic() + 3
    while not predicate() and time.monotonic() < deadline:
        app.processEvents()
        QtTest.QTest.qWait(5)
    assert predicate()


def build_cellsorting_host(main):
    """按微流控主窗口 ``_build_content`` 的做法建宿主（不构造整个主窗口）。

    先装微流控表单，再把共用 SIM 面板装进表单里的 ``panel_sim`` 容器，最后包进
    ``cellsorting_scroll_area``，和真实主窗口的控件树一致。
    """
    host = QtWidgets.QWidget()
    host._setup_sim_panel = types.MethodType(SimMainWindow._setup_sim_panel, host)
    # Keep the lightweight host's real microfluidics panel, including burst controls.
    host._install_sim9_group_count = types.MethodType(main.MainWindow._install_sim9_group_count, host)
    host._sync_sim9_group_count_enabled = types.MethodType(main.MainWindow._sync_sim9_group_count_enabled, host)
    main.MainWindow._build_content(host)
    return host


def test_single_capture_button_is_fully_visible_in_cellsorting_scroll_area(app, main):
    """拆自根目录 test_integrated_single_button_layout_wiring_and_interlock：微流控滚动区那一半。

    宿主和按钮状态与原测试做布局检查时相同（已接线、相机已连接、采集进行中）。
    """
    load_windows_gui_fonts()
    host = build_cellsorting_host(main)
    host.sim_app_config = AppConfig()
    host.sim_camera_connected = False
    host.sim_preview_controller = types.SimpleNamespace(active=False, stopping=False)
    host.sim_acquisition_controller = types.SimpleNamespace(is_busy=False)
    host.on_sim_camera_setting_changed = mock.Mock()
    host._on_main_red_laser_changed = mock.Mock()
    host._reset_immediate_ro_dropdown = mock.Mock()
    host.on_immediate_ro_changed = mock.Mock()
    host._update_immediate_ro_dropdown_tooltip = mock.Mock()
    try:
        SimMainWindow._build_sim_immediate_and_acquire_controls(host)
        button = host.ui.btn_single_capture
        host.sim_camera_connected = True
        host.sim_acquisition_in_progress = True
        SimMainWindow._update_single_capture_button(host)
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
    # 同时替换 control_wangbo.main 和共用 SIM 主界面各模块里的同名全局名字。
    with (
        patch_main_window_global("load_app_config", lambda: config),
        patch_main_window_global("save_app_config", mock.Mock()),
        patch_main_window_global("RuntimeDiagnostics", mock.Mock()),
    ):
        # 高速相机枚举的方法在微流控 MainWindow 上；
        # 启动时刷新 SIM 设备是 SIM 方法，补在 SimMainWindow 上。
        monkeypatch.setattr(main.MainWindow, "btn_refresh_camera_function", mock.Mock())
        monkeypatch.setattr(SimMainWindow, "_refresh_initial_sim_devices", mock.Mock())
        monkeypatch.setattr(QtWidgets.QMessageBox, "warning", mock.Mock())
        # ROI 记录目录按 main.py 的 __file__ 定位：指到临时目录，不在源码目录里建当天的文件夹。
        control_dir = tmp_path / "control_wangbo"
        control_dir.mkdir()
        monkeypatch.setattr(main, "__file__", str(control_dir / "main.py"))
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


def test_legacy_fast_camera_still_renders_a_gray_frame(window):
    window.index_number = 0
    window.ui.spb_fastCamera_displayGray_max.setValue(4096)
    frame = np.full((4, 8), 2048, dtype=np.uint16)

    window._render_fast_camera_frame_index_fps(-1, 20, frame_16bit=frame)

    assert window.ui.lb_FPSshow.text() == "FPS:20"
    image = window.ui.lb_cameraView.pixmap().toImage()
    assert image.pixelColor(0, 0).red() == 127
