"""共用 SIM 主界面的 SIM 面板（``Ui_panel_sim``）：相机连接、SIM9 按钮、SLM 两行布局和波长下拉。

只测 SIM，放在 ``tests/`` 根目录，不导入微流控主窗口。宿主用 ``SimMainWindow._build_content``
建出和 ``SimMainWindow`` 一样的控件树（SIM 面板放进可滚动区域、套 SIM 窗口样式表），方法调用
``SimMainWindow`` 上的函数。需要微流控主窗口的部分（高速相机显示组、微流控表单不含相机设置、
SIM9 按钮在微流控两列布局滚动区里的可达性）在
``tests/microfluidics/test_main_window_sim_footer_integration.py``。
"""

import sys
import types
import unittest
from pathlib import Path

from PyQt5 import QtCore, QtWidgets


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sim_control.main_window import SimMainWindow  # noqa: E402
from sim_control.ui_sim_main_panel import Ui_panel_sim  # noqa: E402
from tests.sim_main_window_support import load_windows_gui_fonts  # noqa: E402


class SimFooterHarmonizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        load_windows_gui_fonts()

    def test_config_button_shares_tab_row_and_calls_existing_handlers(self):
        host = QtWidgets.QWidget()
        self.addCleanup(host.close)
        calls = []
        host.btn_loadConfigureSettings_function = lambda: calls.append("load")
        host.btn_saveConfigureSettings_function = lambda: calls.append("save")
        SimMainWindow._build_content(host)
        SimMainWindow._install_config_menu(host)
        host.show()
        self.app.processEvents()

        self.assertIsNone(host.layout().menuBar())
        tabs = host.ui.tabWidget_simConfiguration
        bar = tabs.tabBar()
        button = tabs.cornerWidget(QtCore.Qt.TopRightCorner)
        self.assertIsInstance(button, QtWidgets.QPushButton)
        self.assertTrue(button.isVisible())
        self.assertEqual(button.text(), "配置")
        self.assertGreaterEqual(button.geometry().left(), bar.geometry().right())
        self.assertLessEqual(button.geometry().top(), bar.geometry().bottom())
        self.assertFalse(hasattr(host.ui, "btn_loadConfigureSettingsMain"))
        self.assertFalse(hasattr(host.ui, "btn_saveConfigureSettingsMain"))
        menu = button.menu()
        load, save = menu.actions()
        self.assertEqual([load.text(), save.text()], ["导入配置", "导出配置"])
        load.trigger()
        save.trigger()
        self.assertEqual(calls, ["load", "save"])

    def test_initial_height_only_scrolls_when_needed(self):
        host = QtWidgets.QWidget()
        self.addCleanup(host.close)
        host.btn_loadConfigureSettings_function = lambda: None
        host.btn_saveConfigureSettings_function = lambda: None
        SimMainWindow._build_content(host)
        host._content_widget = lambda: host.sim_content_widget
        SimMainWindow._install_config_menu(host)
        host.resize(900, 600)
        host.show()
        self.app.processEvents()

        SimMainWindow._fit_initial_window_height(host, available_height=4000)
        self.app.processEvents()
        area = host.sim_scroll_area
        fit = host.height()
        self.assertEqual(area.verticalScrollBar().maximum(), 0)
        self.assertEqual(area.horizontalScrollBar().maximum(), 0)
        host.resize(host.width(), fit - 1)
        self.app.processEvents()
        self.assertGreater(area.verticalScrollBar().maximum(), 0)

        SimMainWindow._fit_initial_window_height(host, available_height=fit - 50)
        self.app.processEvents()
        self.assertEqual(host.height(), fit - 50)
        self.assertGreater(area.verticalScrollBar().maximum(), 0)

    def test_sim_camera_connection_sits_above_sim_configuration(self):
        host = QtWidgets.QWidget()
        self.addCleanup(host.close)
        SimMainWindow._build_content(host)
        ui = host.ui
        host.show()
        self.app.processEvents()

        # 高速相机显示组（panel_fast_camera / grp_realTimeLiveView）的两条断言是微流控控件，拆到了
        # tests/microfluidics/test_main_window_sim_footer_integration.py。
        controls = (ui.grp_hardvareConnection_sCMOS, ui.btn_sim9_acquire, ui.grp_simConfiguration)
        for control in controls:
            self.assertTrue(ui.panel_sim.isAncestorOf(control), control.objectName())
        rectangles = [
            QtCore.QRect(control.mapTo(ui.panel_sim, QtCore.QPoint()), control.size())
            for control in controls
        ]
        for upper, lower in zip(rectangles, rectangles[1:]):
            self.assertLess(upper.bottom(), lower.top())
        self.assertTrue(ui.grp_hardvareConnection_sCMOS.isAncestorOf(ui.btn_sCMOS_live))

    def test_daq_tab_has_room_for_every_control_and_no_red_selector(self):
        host = QtWidgets.QWidget()
        self.addCleanup(host.close)
        SimMainWindow._build_content(host)
        ui = host.ui
        host.show()
        ui.tabWidget_simConfiguration.setCurrentWidget(ui.tab_sim_daq)
        self.app.processEvents()

        self.assertFalse(hasattr(ui, "cmb_main_red_laser"))
        self.assertFalse(hasattr(ui, "lbl_main_red_laser"))
        self.assertIsInstance(ui.cmb_main_daq_laser_red, QtWidgets.QComboBox)
        self.assertEqual(ui.tab_sim_daq.verticalScrollBar().maximum(), 0)
        self.assertEqual(ui.tab_sim_daq.horizontalScrollBar().maximum(), 0)
        viewport = ui.tab_sim_daq.viewport()
        for control in (ui.cmb_main_daq_laser_red, ui.btn_main_daq_test):
            rect = QtCore.QRect(control.mapTo(viewport, QtCore.QPoint()), control.size())
            self.assertTrue(viewport.rect().contains(rect), control.objectName())

    def test_main_ui_hosts_connection_and_live_ui_hosts_all_camera_settings(self):
        from sim_control.live_view import SimLiveViewWindow

        # 主界面的 SIM 控件现在都在 SIM 面板表单里；微流控表单的同样检查在
        # tests/microfluidics/test_main_window_sim_footer_integration.py。
        host = QtWidgets.QWidget()
        ui = Ui_panel_sim()
        ui.setupUi(host)

        live = SimLiveViewWindow(host)
        self.addCleanup(host.close)
        self.assertFalse(hasattr(ui, "grp_hardvareConnection_2"))
        for name in (
            "spb_sCMOS_ROI_X", "spb_sCMOS_ROI_Y", "spb_sCMOS_exposureTime",
            "cmb_sCMOS_imageSize", "cmb_sCMOS_bitDepth", "cmb_sCMOS_laser",
        ):
            with self.subTest(control=name):
                self.assertFalse(hasattr(ui, name))
                self.assertTrue(live.ui.group_camera_settings.isAncestorOf(getattr(live.ui, name)))

    def test_static_sim9_button_stays_in_acquisition_group_and_fires_once(self):
        class RuntimeControlHost(QtWidgets.QWidget):
            def __init__(self):
                super().__init__()
                # 和 SimMainWindow 一样建窗口内容（SIM 面板、滚动区、窗口样式表），self.ui.panel_sim 是面板。
                SimMainWindow._build_content(self)
                self.raw_acquire_calls = []
                # _build_... 现按本机红光（默认 638）填充波长下拉。
                self.sim_app_config = types.SimpleNamespace(red_laser_nm=638)

            def _reset_immediate_ro_dropdown(self):
                SimMainWindow._reset_immediate_ro_dropdown(self)

            def _update_immediate_ro_dropdown_tooltip(self, text=None):
                SimMainWindow._update_immediate_ro_dropdown_tooltip(self, text)

            def on_immediate_ro_changed(self, _index=None):
                pass

            def on_sim_camera_setting_changed(self, *_args):
                pass

            def trigger_sim_raw_9frame_acquisition(self, trigger_source="manual"):
                self.raw_acquire_calls.append(trigger_source)

        host = RuntimeControlHost()
        try:
            button = host.ui.btn_sim9_acquire
            self.assertTrue(host.ui.panel_sim.isAncestorOf(button))
            self.assertIs(button.parentWidget(), host.ui.btn_single_capture.parentWidget())
            self.assertIs(button.parentWidget(), host.ui.btn_widefield_acquire.parentWidget())

            SimMainWindow._build_sim_immediate_and_acquire_controls(host)
            host.show()
            self.app.processEvents()
            self.assertTrue(button.isVisible())
            self.assertEqual(button.font().family(), "Segoe UI")
            self.assertEqual(button.font().pixelSize(), 13)
            button.click()
            self.assertEqual(host.raw_acquire_calls, ["sim9_button"])
        finally:
            host.close()

    # test_static_sim9_button_is_reachable_in_scroll_content（微流控两列布局的滚动区）搬到了
    # tests/microfluidics/test_main_window_sim_footer_integration.py。

    def test_static_slm_two_row_layout_and_wiring(self):
        """检查 SLM 两行布局、图案下拉伸缩和运行时接线。"""
        activated_calls = []

        class RuntimeControlHost(QtWidgets.QWidget):
            def __init__(self):
                super().__init__()
                # 和 SimMainWindow 一样建窗口内容（SIM 面板、滚动区、窗口样式表），self.ui 是 SIM 面板的 Ui 对象。
                SimMainWindow._build_content(self)
                # _build_... 现按本机红光（默认 638）填充波长下拉。
                self.sim_app_config = types.SimpleNamespace(red_laser_nm=638)

            def _reset_immediate_ro_dropdown(self):
                SimMainWindow._reset_immediate_ro_dropdown(self)

            def _update_immediate_ro_dropdown_tooltip(self, text=None):
                SimMainWindow._update_immediate_ro_dropdown_tooltip(self, text)

            def on_immediate_ro_changed(self, index=None):
                activated_calls.append(index)

            def on_sim_camera_setting_changed(self, *_args):
                pass

            def trigger_sim_raw_9frame_acquisition(self, *_args):
                pass

        host = RuntimeControlHost()
        try:
            ui = host.ui
            grid = ui.gridLayout_SLMConnection
            pattern = ui.cmb_SLM_immediateRO
            laser = ui.cmb_SLM_laser
            expected_positions = (
                (ui.lbl_SLM_device, (0, 0, 1, 1)),
                (ui.cmb_SLM_device, (0, 1, 1, 1)),
                (ui.btn_SLM_connection, (0, 2, 1, 1)),
                (ui.btn_SLM_refresh, (0, 3, 1, 1)),
                (ui.lbl_SLM_pattern, (1, 0, 1, 1)),
                (pattern, (1, 1, 1, 2)),
                (laser, (1, 3, 1, 1)),
            )
            self.assertEqual(grid.rowCount(), 2)
            self.assertEqual(grid.columnCount(), 4)
            for control, expected in expected_positions:
                with self.subTest(control=control.objectName()):
                    index = grid.indexOf(control)
                    self.assertGreaterEqual(index, 0)
                    self.assertEqual(grid.getItemPosition(index), expected)
            self.assertEqual(ui.lbl_SLM_device.text(), "Device")
            self.assertEqual(ui.lbl_SLM_pattern.text(), "Pattern")
            stretch = [0, 1, 0, 0]
            self.assertEqual([grid.columnStretch(col) for col in range(4)], stretch)
            self.assertEqual(grid.indexOf(ui.lbl_SLM_status), -1)
            self.assertTrue(ui.lbl_SLM_status.isHidden())
            self.assertGreaterEqual(ui.btn_SLM_connection.minimumWidth(), 112)
            self.assertGreaterEqual(ui.btn_SLM_refresh.minimumWidth(), 64)

            SimMainWindow._build_sim_immediate_and_acquire_controls(host)
            ui.tabWidget_simConfiguration.setCurrentWidget(ui.tab_sim_slm)
            host.show()
            self.app.processEvents()

            self.assertEqual([grid.columnStretch(col) for col in range(4)], stretch)
            self.assertFalse(hasattr(ui, "lbl_SLM_immediateRO"), "不应再创建 RO 文字标签")
            self.assertEqual(pattern.geometry().left(), ui.cmb_SLM_device.geometry().left())
            self.assertTrue(laser.isVisible())
            self.assertLess(pattern.geometry().right(), laser.geometry().left())
            self.assertEqual(laser.geometry().right(), ui.btn_SLM_refresh.geometry().right())
            option = QtWidgets.QStyleOptionComboBox()
            laser.initStyleOption(option)
            field = laser.style().subControlRect(
                QtWidgets.QStyle.CC_ComboBox, option, QtWidgets.QStyle.SC_ComboBoxEditField, laser
            )
            self.assertGreaterEqual(field.width(), laser.fontMetrics().horizontalAdvance("488 nm"))
            self.assertLessEqual(
                grid.minimumSize().width(),
                ui.grp_hardvareConnection_SLM.contentsRect().width(),
            )

            # 下拉浮层保留较长项目的省略与全文提示。
            self.assertEqual(pattern.view().minimumWidth(), 190)
            self.assertGreaterEqual(pattern.view().maximumWidth(), pattern.width())
            self.assertEqual(pattern.view().textElideMode(), QtCore.Qt.ElideRight)
            self.assertEqual(pattern.itemData(0, QtCore.Qt.ToolTipRole), "(none)")

            pattern.activated.emit(0)
            self.assertEqual(activated_calls, [0])
        finally:
            host.close()

    def test_immediate_ro_dropdown_allows_647_item_for_638_wavelength_only(self):
        """638 nm 可选择兼容的 647 nm 图案，561 nm 隐藏该图案。"""

        def _populate_for_wavelength(wavelength):
            combo = QtWidgets.QComboBox()
            host = types.SimpleNamespace(
                ui=types.SimpleNamespace(cmb_SLM_immediateRO=combo),
                sim_app_config=types.SimpleNamespace(selected_laser_nm=wavelength),
                sim_immediate_ro_items=[
                    {
                        "name": "647_1.75_2d_imm_f1",
                        "index": 17,
                        "parsed_wavelength_nm": 647,
                        "is_immediate": True,
                    }
                ],
                _update_immediate_ro_dropdown_tooltip=lambda _text=None: None,
            )
            SimMainWindow.refresh_immediate_ro_dropdown(host)
            return combo

        combo_638 = _populate_for_wavelength(638)
        self.assertEqual(combo_638.itemText(2), "647_1.75_2d_imm_f1")
        self.assertTrue(combo_638.model().item(2).isEnabled())
        combo_638.setCurrentIndex(2)
        self.assertEqual(combo_638.currentData(), 17)

        combo_561 = _populate_for_wavelength(561)
        self.assertEqual(combo_561.findData(17), -1)
        self.assertEqual(combo_561.count(), 2)

    def test_static_laser_dropdown_populated_and_single_callback(self):
        from sim_control.live_view import SimLiveViewWindow

        change_calls = []

        class RuntimeControlHost(QtWidgets.QWidget):
            def __init__(self):
                super().__init__()
                # 和 SimMainWindow 一样建窗口内容（SIM 面板、滚动区、窗口样式表），self.ui 是 SIM 面板的 Ui 对象。
                SimMainWindow._build_content(self)
                self.live = SimLiveViewWindow(self)
                self.ui.cmb_sCMOS_laser = self.live.ui.cmb_sCMOS_laser
                # 638 机器：supported_lasers_for(638) == (405, 488, 561, 638)，与下方断言一致。
                self.sim_app_config = types.SimpleNamespace(red_laser_nm=638)

            def _reset_immediate_ro_dropdown(self):
                SimMainWindow._reset_immediate_ro_dropdown(self)

            def _update_immediate_ro_dropdown_tooltip(self, text=None):
                SimMainWindow._update_immediate_ro_dropdown_tooltip(self, text)

            def on_immediate_ro_changed(self, _index=None):
                pass

            def on_sim_camera_setting_changed(self, *_args):
                change_calls.append(1)

            def trigger_sim_raw_9frame_acquisition(self, *_args):
                pass

        host = RuntimeControlHost()
        try:
            SimMainWindow._build_sim_immediate_and_acquire_controls(host)
            combo = host.ui.cmb_sCMOS_laser
            self.assertEqual(combo.count(), 4)
            self.assertEqual(
                [combo.itemData(i) for i in range(combo.count())],
                [405, 488, 561, 638],
            )
            self.assertEqual(combo.currentText(), "488")
            # 填充期 blockSignals，_build 不应触发 on_sim_camera_setting_changed。
            self.assertEqual(change_calls, [])
            # 单次用户切换只回调一次（无重复 connect）。
            combo.setCurrentIndex(0)
            self.assertEqual(len(change_calls), 1)
        finally:
            host.close()


if __name__ == "__main__":
    unittest.main()
