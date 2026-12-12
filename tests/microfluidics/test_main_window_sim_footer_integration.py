"""SIM 面板相关、必须用微流控主窗口（``CellSorting_ui`` 表单和两列布局滚动区）才能测的部分。

从 ``tests/test_main_window_sim_footer.py`` 拆出来：

- 高速相机的灰度上限控件在实时显示组里、实时显示组在高速相机面板里（微流控控件）；
- 微流控表单本身不含相机设置控件（这些控件在 SIM Live 窗口里）；
- SIM9 按钮在微流控两列布局的滚动区（``cellsorting_scroll_area``）里滚动后完整落在视口内。

SIM 面板内部的布局和接线留在根目录那个文件里测 ``SimMainWindow``。
"""

from __future__ import annotations

import importlib
import sys
import types
import unittest

from PyQt5 import QtCore, QtWidgets

from sim_control.main_window import SimMainWindow
from tests.sim_main_window_support import load_windows_gui_fonts

# control_wangbo 目录已由 tests/microfluidics/__init__.py 放进 sys.path；
# main.py 顶部会 import 单片机、高速相机模块，没加载过时换成空模块。
sys.modules.setdefault("MCUTriggerThread", types.ModuleType("MCUTriggerThread"))
sys.modules.setdefault("mvsdk", types.ModuleType("mvsdk"))
sys.modules.setdefault("FastCameraThread", types.ModuleType("FastCameraThread"))


class SimFooterMicrofluidicsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        load_windows_gui_fonts()

    def test_fast_camera_gray_max_sits_in_realtime_live_view(self):
        """拆自根目录 test_sim_camera_connection_sits_above_sim_configuration：微流控控件那一半。"""
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        host = QtWidgets.QWidget()
        self.addCleanup(host.close)
        ui = Ui_Single_Cell_Sorting()
        ui.setupUi(host)
        host.show()
        self.app.processEvents()

        self.assertTrue(ui.panel_fast_camera.isAncestorOf(ui.grp_realTimeLiveView))
        self.assertTrue(ui.grp_realTimeLiveView.isAncestorOf(ui.spb_fastCamera_displayGray_max))

    def test_cellsorting_form_hosts_no_camera_settings(self):
        """拆自根目录 test_main_ui_hosts_connection_and_live_ui_hosts_all_camera_settings：

        原测试检查的主界面表单当时就是微流控表单；SIM 控件搬进 SIM 面板表单后，根目录那条检查
        SIM 面板表单，这里检查微流控表单同样不含这些控件。Live 窗口一侧的检查在根目录那条里。
        """
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        host = QtWidgets.QWidget()
        self.addCleanup(host.close)
        ui = Ui_Single_Cell_Sorting()
        ui.setupUi(host)

        self.assertFalse(hasattr(ui, "grp_hardvareConnection_2"))
        for name in (
            "spb_sCMOS_ROI_X", "spb_sCMOS_ROI_Y", "spb_sCMOS_exposureTime",
            "cmb_sCMOS_imageSize", "cmb_sCMOS_bitDepth", "cmb_sCMOS_laser",
        ):
            with self.subTest(control=name):
                self.assertFalse(hasattr(ui, name))

    def test_static_sim9_button_is_reachable_in_scroll_content(self):
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        legacy_main = importlib.import_module("control_wangbo.main")

        host = QtWidgets.QWidget()
        ui = Ui_Single_Cell_Sorting()
        host.ui = ui
        try:
            # 和微流控主窗口的 _build_content 一样：表单装好后把共用 SIM 面板装进 panel_sim 容器，再包进滚动区。
            scroll_area, content_widget = legacy_main.setup_scrollable_cellsorting_ui(
                host, ui, after_setup=lambda: SimMainWindow._setup_sim_panel(host, ui.panel_sim),
            )
            button = ui.btn_sim9_acquire
            self.assertTrue(content_widget.isAncestorOf(button))
            host.resize(900, 600)
            host.show()
            self.app.processEvents()
            scroll_area.ensureWidgetVisible(button)
            self.app.processEvents()
            viewport = scroll_area.viewport()
            self.assertTrue(viewport.rect().contains(QtCore.QRect(
                button.mapTo(viewport, QtCore.QPoint()), button.size(),
            )))
        finally:
            host.close()


if __name__ == "__main__":
    unittest.main()
