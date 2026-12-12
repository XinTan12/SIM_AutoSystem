"""集成主界面的自适应布局、配置页和相机画布测试。"""

import importlib
import sys
import types
import unittest
from pathlib import Path

from PyQt5 import QtCore, QtGui, QtTest, QtWidgets

from sim_control.main_window import SimMainWindow

from .test_ui_regressions import load_windows_gui_fonts


# 项目根与 control_wangbo 子目录都加入 sys.path，因 control_wangbo/main.py 用相对裸 import。
PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONTROL_ROOT = PROJECT_ROOT / "systems" / "microfluidics" / "control_wangbo"

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(CONTROL_ROOT) not in sys.path:
    sys.path.insert(0, str(CONTROL_ROOT))

# ``control_wangbo/main.py`` 启动时会 ``import MCUTriggerThread`` 等顶层模块；
# 测试机器可能缺失对应硬件 SDK 依赖，这里用空模块 stub 让 import 成功。
sys.modules.setdefault("MCUTriggerThread", types.ModuleType("MCUTriggerThread"))
sys.modules.setdefault("mvsdk", types.ModuleType("mvsdk"))
sys.modules.setdefault("FastCameraThread", types.ModuleType("FastCameraThread"))


def _setup_cellsorting_host(legacy_main, host, ui):
    """照微流控主窗口 ``_build_content`` 的做法装界面，返回 ``(scroll_area, content_widget)``。

    微流控表单里的 ``panel_sim`` 只是空容器，SIM 控件来自共用 SIM 面板：表单装好后由
    ``SimMainWindow._setup_sim_panel`` 把面板装进 ``panel_sim``、控件挂到 ``ui`` 上，再包进滚动区域。
    """
    host.ui = ui
    return legacy_main.setup_scrollable_cellsorting_ui(
        host, ui, after_setup=lambda: SimMainWindow._setup_sim_panel(host, ui.panel_sim)
    )


class MainWindowScrollAreaTests(unittest.TestCase):
    """验证宽窄窗口的布局和控件可达性。"""

    @classmethod
    def setUpClass(cls):
        # 1) 复用进程已有的 QApplication；不存在则新建。多 test 共享一个实例。
        cls.app = QtWidgets.QApplication.instance()
        if cls.app is None:
            cls.app = QtWidgets.QApplication([])
        load_windows_gui_fonts()

    def test_cellsorting_ui_wrapper_reflows_instead_of_scrolling_horizontally(self):
        legacy_main = importlib.import_module("control_wangbo.main")
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        host = QtWidgets.QWidget()
        ui = Ui_Single_Cell_Sorting()
        self.addCleanup(host.close)
        # SIM 那一列装上共用 SIM 面板，换栏宽度按搬家前同一组控件计算。
        scroll_area, content_widget = _setup_cellsorting_host(legacy_main, host, ui)
        self.assertIs(scroll_area.widget(), content_widget)
        self.assertTrue(scroll_area.widgetResizable())
        self.assertLessEqual(host.width(), min(1440, host.screen().availableGeometry().width()))
        self.assertLessEqual(host.height(), min(900, host.screen().availableGeometry().height()))

        fast_camera = ui.panel_fast_camera
        sim = ui.panel_sim
        columns = ui.layout_main_columns
        host.resize(1600, 900)
        host.show()
        self.app.processEvents()
        self.assertEqual(columns.direction(), QtWidgets.QBoxLayout.LeftToRight)
        self.assertEqual((columns.stretch(0), columns.stretch(1)), (3, 2))
        self.assertLess(fast_camera.geometry().right(), sim.geometry().left())
        self.assertEqual(scroll_area.viewport().width(), content_widget.width())

        host.resize(900, 600)
        self.app.processEvents()
        self.assertEqual(columns.direction(), QtWidgets.QBoxLayout.TopToBottom)
        self.assertLess(fast_camera.geometry().bottom(), sim.geometry().top())
        self.assertEqual(scroll_area.viewport().width(), content_widget.width())
        self.assertEqual(scroll_area.horizontalScrollBar().maximum(), 0)
        self.assertGreater(scroll_area.verticalScrollBar().maximum(), 0)

        host.resize(1280, 720)
        self.app.processEvents()
        self.assertEqual(columns.direction(), QtWidgets.QBoxLayout.LeftToRight)
        self.assertEqual(scroll_area.horizontalScrollBar().maximum(), 0)
        self.assertIs(columns.itemAt(0).widget(), fast_camera)
        self.assertIs(columns.itemAt(1).widget(), sim)

    def test_sim_configuration_tabs_are_clickable_in_small_window_and_keep_input(self):
        legacy_main = importlib.import_module("control_wangbo.main")
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        host = QtWidgets.QWidget()
        ui = Ui_Single_Cell_Sorting()
        # SIM 配置页签来自共用 SIM 面板，按主窗口的做法装进 panel_sim 后再测滚动区里的点击。
        scroll_area, _ = _setup_cellsorting_host(legacy_main, host, ui)
        try:
            tabs = ui.tabWidget_simConfiguration
            self.assertTrue(ui.panel_sim.isAncestorOf(ui.grp_simConfiguration))
            self.assertTrue(ui.panel_sim.isAncestorOf(ui.grp_simSummary))
            self.assertEqual(ui.verticalLayout_simConfiguration.count(), 1)
            self.assertIs(ui.verticalLayout_simConfiguration.itemAt(0).widget(), tabs)
            pages = (
                ("Save Path", ui.tab_sim_savePath, ui.grp_savePath),
                ("SLM", ui.tab_sim_slm, ui.grp_hardvareConnection_SLM),
                ("Z-Scan", ui.tab_sim_zscan, ui.grp_zscan),
                ("DAQ", ui.tab_sim_daq, ui.grp_daq),
                ("Recon", ui.tab_sim_recon, ui.grp_recon),
            )
            self.assertEqual(tabs.count(), len(pages))
            self.assertIs(tabs.currentWidget(), ui.tab_sim_savePath)
            self.assertEqual(tabs.tabToolTip(1), "Hardvare Connection (SLM)")
            self.assertTrue(tabs.usesScrollButtons())
            host.resize(900, 600)
            host.show()
            self.app.processEvents()
            scroll_area.ensureWidgetVisible(tabs.tabBar(), 0, 0)
            self.app.processEvents()

            suffix = ui.edit_main_savePath_prefix
            suffix.clear()
            QtTest.QTest.keyClicks(suffix, "sample-42")

            tab_bar = tabs.tabBar()
            viewport = scroll_area.viewport()

            def click_tab(index, scroll_arrow):
                scroll_area.ensureWidgetVisible(tab_bar, 0, 0)
                for _ in range(tabs.count()):
                    point = tab_bar.tabRect(index).center()
                    # QTest 会直接向指定控件发送事件，先确认点击位置没有被滚动按钮覆盖。
                    if tab_bar.rect().contains(point) and tab_bar.childAt(point) is None:
                        self.assertTrue(viewport.rect().contains(tab_bar.mapTo(viewport, point)))
                        QtTest.QTest.mouseClick(tab_bar, QtCore.Qt.LeftButton, pos=point)
                        self.app.processEvents()
                        return
                    scroll_button = next(
                        (
                            button for button in tab_bar.findChildren(QtWidgets.QToolButton)
                            if button.isVisible() and button.arrowType() == scroll_arrow
                        ),
                        None,
                    )
                    self.assertIsNotNone(scroll_button)
                    self.assertTrue(scroll_button.isEnabled())
                    QtTest.QTest.mouseClick(scroll_button, QtCore.Qt.LeftButton)
                    self.app.processEvents()
                self.fail(f"Could not reach the {tabs.tabText(index)} tab")

            for index, (title, page, panel) in enumerate(pages):
                with self.subTest(tab=title):
                    self.assertEqual(tabs.tabText(index), title)
                    self.assertIs(tabs.widget(index), page)
                    self.assertTrue(page.isAncestorOf(panel))
                    click_tab(index, QtCore.Qt.RightArrow)
                    self.assertIs(tabs.currentWidget(), page)
                    self.assertEqual(
                        [candidate.isVisible() for _, _, candidate in pages],
                        [candidate is panel for _, _, candidate in pages],
                    )
                    if page is not ui.tab_sim_daq:
                        self.assertTrue(page.rect().contains(panel.geometry()))

            host.resize(1600, 900)
            self.app.processEvents()
            self.assertIs(tabs.currentWidget(), ui.tab_sim_recon)
            click_tab(0, QtCore.Qt.LeftArrow)
            self.assertTrue(suffix.isVisible())
            self.assertEqual(suffix.text(), "sample-42")
        finally:
            host.close()

    def test_preview_pixmap_stays_complete_when_window_changes_shape(self):
        from sim_control.aspect_fit_label import AspectFitImageLabel

        view = AspectFitImageLabel()
        self.addCleanup(view.close)
        view.setStyleSheet("background: #131a21")
        background = QtGui.QColor("#131a21")
        base = QtGui.QColor("#aabbcc")
        mark = QtGui.QColor("#d34566")
        pixmap = QtGui.QPixmap(120, 60)
        pixmap.fill(base)
        painter = QtGui.QPainter(pixmap)
        painter.fillRect(20, 10, 20, 10, mark)
        painter.end()
        view.setPixmap(pixmap)
        view.show()

        for width, height in ((300, 180), (140, 240), (400, 95)):
            with self.subTest(width=width, height=height):
                view.resize(width, height)
                self.app.processEvents()
                rendered = view.grab()
                image = rendered.toImage()
                dpr = rendered.devicePixelRatio()

                def pixel(x, y):
                    return image.pixelColor(int(x * dpr), int(y * dpr))

                scale = min(width / 120, height / 60)
                x = (width - 120 * scale) / 2
                y = (height - 60 * scale) / 2
                self.assertEqual(pixel(x + 3, y + 3), base)
                self.assertEqual(pixel(x + 120 * scale - 4, y + 60 * scale - 4), base)
                self.assertEqual(pixel(x + 30 * scale, y + 15 * scale), mark)
                self.assertEqual(pixel(0, 0), background)
                self.assertEqual(view.pixmap().size(), pixmap.size())


if __name__ == "__main__":
    unittest.main()
