import importlib
import sys
import types
import unittest
from pathlib import Path

from PyQt5 import QtCore, QtWidgets

from .test_ui_regressions import load_windows_gui_fonts


PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONTROL_ROOT = PROJECT_ROOT / "systems" / "microfluidics" / "control_wangbo"
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(CONTROL_ROOT) not in sys.path:
    sys.path.insert(0, str(CONTROL_ROOT))

sys.modules.setdefault("MCUTriggerThread", types.ModuleType("MCUTriggerThread"))
sys.modules.setdefault("mvsdk", types.ModuleType("mvsdk"))
sys.modules.setdefault("FastCameraThread", types.ModuleType("FastCameraThread"))


class SimFooterHarmonizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        load_windows_gui_fonts()

    def test_sim_camera_connection_sits_above_sim_configuration(self):
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        host = QtWidgets.QWidget()
        self.addCleanup(host.close)
        ui = Ui_Single_Cell_Sorting()
        ui.setupUi(host)
        host.show()
        self.app.processEvents()

        self.assertTrue(ui.panel_fast_camera.isAncestorOf(ui.grp_realTimeLiveView))
        self.assertTrue(ui.grp_realTimeLiveView.isAncestorOf(ui.spb_fastCamera_displayGray_max))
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

    def test_main_ui_hosts_connection_and_live_ui_hosts_all_camera_settings(self):
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting
        from sim_control.live_view import SimLiveViewWindow

        host = QtWidgets.QWidget()
        ui = Ui_Single_Cell_Sorting()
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
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        legacy_main = importlib.import_module("control_wangbo.main")

        class RuntimeControlHost(QtWidgets.QWidget):
            def __init__(self):
                super().__init__()
                self.ui = Ui_Single_Cell_Sorting()
                self.ui.setupUi(self)
                self.raw_acquire_calls = []
                # _build_... 现按本机红光（默认 638）填充波长下拉并接红光切换下拉。
                self.sim_app_config = types.SimpleNamespace(red_laser_nm=638)

            def _reset_immediate_ro_dropdown(self):
                legacy_main.MainWindow._reset_immediate_ro_dropdown(self)

            def _update_immediate_ro_dropdown_tooltip(self, text=None):
                legacy_main.MainWindow._update_immediate_ro_dropdown_tooltip(self, text)

            def _on_main_red_laser_changed(self, *_args):
                pass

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

            legacy_main.MainWindow._build_sim_immediate_and_acquire_controls(host)
            host.show()
            self.app.processEvents()
            self.assertTrue(button.isVisible())
            self.assertEqual(button.font().family(), "Segoe UI")
            self.assertEqual(button.font().pixelSize(), 13)
            button.click()
            self.assertEqual(host.raw_acquire_calls, ["sim9_button"])
        finally:
            host.close()

    def test_static_sim9_button_is_reachable_in_scroll_content(self):
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        legacy_main = importlib.import_module("control_wangbo.main")

        host = QtWidgets.QWidget()
        ui = Ui_Single_Cell_Sorting()
        try:
            scroll_area, content_widget = legacy_main.setup_scrollable_cellsorting_ui(host, ui)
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

    def test_static_slm_two_row_layout_and_wiring(self):
        """检查 SLM 两行布局、图案下拉伸缩和运行时接线。"""
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        legacy_main = importlib.import_module("control_wangbo.main")
        activated_calls = []

        class RuntimeControlHost(QtWidgets.QWidget):
            def __init__(self):
                super().__init__()
                self.ui = Ui_Single_Cell_Sorting()
                self.ui.setupUi(self)
                # _build_... 现按本机红光（默认 638）填充波长下拉并接红光切换下拉。
                self.sim_app_config = types.SimpleNamespace(red_laser_nm=638)

            def _reset_immediate_ro_dropdown(self):
                legacy_main.MainWindow._reset_immediate_ro_dropdown(self)

            def _update_immediate_ro_dropdown_tooltip(self, text=None):
                legacy_main.MainWindow._update_immediate_ro_dropdown_tooltip(self, text)

            def _on_main_red_laser_changed(self, *_args):
                pass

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
            expected_positions = (
                (ui.lbl_SLM_device, (0, 0, 1, 1)),
                (ui.cmb_SLM_device, (0, 1, 1, 1)),
                (ui.btn_SLM_connection, (0, 2, 1, 1)),
                (ui.btn_SLM_refresh, (0, 3, 1, 1)),
                (ui.lbl_SLM_pattern, (1, 0, 1, 1)),
                (pattern, (1, 1, 1, 3)),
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

            legacy_main.MainWindow._build_sim_immediate_and_acquire_controls(host)
            ui.tabWidget_simConfiguration.setCurrentWidget(ui.tab_sim_slm)
            host.show()
            self.app.processEvents()

            self.assertEqual([grid.columnStretch(col) for col in range(4)], stretch)
            self.assertFalse(hasattr(ui, "lbl_SLM_immediateRO"), "不应再创建 RO 文字标签")
            self.assertEqual(pattern.geometry().left(), ui.cmb_SLM_device.geometry().left())
            self.assertEqual(pattern.geometry().right(), ui.btn_SLM_refresh.geometry().right())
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
        legacy_main = importlib.import_module("control_wangbo.main")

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
            legacy_main.MainWindow.refresh_immediate_ro_dropdown(host)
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
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting
        from sim_control.live_view import SimLiveViewWindow

        legacy_main = importlib.import_module("control_wangbo.main")
        change_calls = []

        class RuntimeControlHost(QtWidgets.QWidget):
            def __init__(self):
                super().__init__()
                self.ui = Ui_Single_Cell_Sorting()
                self.ui.setupUi(self)
                self.live = SimLiveViewWindow(self)
                self.ui.cmb_sCMOS_laser = self.live.ui.cmb_sCMOS_laser
                # 638 机器：supported_lasers_for(638) == (405, 488, 561, 638)，与下方断言一致。
                self.sim_app_config = types.SimpleNamespace(red_laser_nm=638)

            def _reset_immediate_ro_dropdown(self):
                legacy_main.MainWindow._reset_immediate_ro_dropdown(self)

            def _update_immediate_ro_dropdown_tooltip(self, text=None):
                legacy_main.MainWindow._update_immediate_ro_dropdown_tooltip(self, text)

            def _on_main_red_laser_changed(self, *_args):
                pass

            def on_immediate_ro_changed(self, _index=None):
                pass

            def on_sim_camera_setting_changed(self, *_args):
                change_calls.append(1)

            def trigger_sim_raw_9frame_acquisition(self, *_args):
                pass

        host = RuntimeControlHost()
        try:
            legacy_main.MainWindow._build_sim_immediate_and_acquire_controls(host)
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
