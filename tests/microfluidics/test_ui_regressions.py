"""PyQt5 UI 布局与生成文件回归测试。

作用：
    覆盖 ``control_wangbo`` 主窗口与 ``sim_control`` 居中下拉/控制窗口的 UI 不变量，避免后续 UI 调整时：
        - 误删除已弃用控件后又被恢复（``test_cellsorting_ui_removes_legacy_*``）。
        - 居中只读下拉的点击展开/幂等配置/索引-数据同步行为退化。
        - SimControlWindow 的 prepare/acquisition 入口绕过 worker 在 GUI 线程做硬件预备。
        - SLM 未连接时仍能发起采集（必须被阻止）。
        - ``running_order_selected`` 状态信号能反写 ``self.config.selected_running_order``。

    注：原 ``SimSettingsDialog`` 设置弹窗（含 ``Ui_SimSettingsDialog`` 的 DAQ/Recon 页）已删除、
    其 DAQ/Recon 功能迁移到 ``control_wangbo`` 主界面一级模块；对应弹窗 UI/行为测试随之移除。

    注：SIM 控件已从微流控表单搬到两套共用的 SIM 面板表单（``sim_control.ui_sim_main_panel.Ui_panel_sim``），
    微流控表单里只剩空的 ``panel_sim`` 容器；SIM 面板的静态约定（Save Path 网格、SIM 相机/SLM 控件）
    在 ``tests/test_sim_main_panel_ui.py``。

协作关系：
    上游：``unittest``、``unittest.mock``、PyQt5 真实 QApplication。
    下游：``control_wangbo.CellSorting_ui``（pyuic5 生成）、``sim_control.gui.SimControlWindow``。

维护要点：
    - 直接读取 pyuic5 生成的 Ui_* 类；这些类**绝不能手改**，本测试通过 ``hasattr``
      与几何断言锁定 .ui 设计意图。
    - SimControlWindow 的几个测试都用 ``SimpleNamespace`` mock 整个 controller，
      把"GUI 不应再做的事情"标成 ``AssertionError``；若实现回归会立即失败。
    - 修改 .ui 文件后须重新生成 ``.py`` 并运行测试，检查控件归组和交互约束。
"""

import re
import sys
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from PyQt5 import QtCore, QtTest, QtWidgets


PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


# 字体、下拉框文字宽度和等待工具搬到了 tests/sim_main_window_support.py（根目录的测试也要用）；
# 这里保留原名字，微流控目录下其他测试照旧从本模块导入。
from tests.sim_main_window_support import (  # noqa: E402
    load_windows_gui_fonts,
    wait_for_qt_condition as _wait_for_qt_condition,
)


class UiRegressionTests(unittest.TestCase):
    """锁定 PyQt5 设置界面和生成 UI 文件的布局/控件回归行为。"""

    @classmethod
    def setUpClass(cls):
        # 共用一个 QApplication 实例；多个 test 共享避免 Qt 重复初始化。
        cls.app = QtWidgets.QApplication.instance()
        if cls.app is None:
            cls.app = QtWidgets.QApplication([])
        load_windows_gui_fonts()

    def _close_sim_control_window(self, window):
        window.close()
        # close() initially ignores the event while the worker threads drain.
        self.assertTrue(
            _wait_for_qt_condition(
                lambda: window._close_ready and not window.runtime_heartbeat_timer.isActive()
            ),
            "SimControlWindow did not finish closing before test teardown",
        )

    # Save Path 三列网格的静态约定测的是 SIM 面板，已原名搬到 tests/test_sim_main_panel_ui.py
    # （SimMainPanelUiTests.test_save_path_three_columns_and_two_line_preview_are_static_ui_contract）。

    def test_cellsorting_ui_removes_legacy_elasticity_widgets_and_restructures_sim_controls(self):
        """旧 ``Elasticity Measurement`` 控件被移除；SIM 控件已搬出微流控表单，``panel_sim`` 只剩空容器。

        新 SIM 相机/SLM（``sCMOS_*``）和 Save Path 控件现在在共用 SIM 面板表单里，结构断言见
        ``tests/test_sim_main_panel_ui.py::SimMainPanelUiTests::test_sim_panel_restructures_sim_controls``。
        """
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting
        from sim_control.ui_sim_main_panel import Ui_panel_sim

        # 1) 实例化生成 UI 并 setupUi 到一个 QWidget 上；后续在它上做 findChildren。
        widget = QtWidgets.QWidget()
        ui = Ui_Single_Cell_Sorting()
        ui.setupUi(widget)

        # 2) 旧 Elasticity 相关 GroupBox 必须**不存在**：曾经的字段命名。
        self.assertFalse(hasattr(ui, "grp_collectedCellsROI_2"))
        self.assertFalse(hasattr(ui, "grp_sortROIView_2"))
        self.assertFalse(hasattr(ui, "groupBox_2"))
        self.assertTrue(hasattr(ui, "grp_sortROI"))
        self.assertTrue(hasattr(ui, "grp_sortROIView"))
        self.assertTrue(hasattr(ui, "spb_sortROI_X"))
        self.assertTrue(hasattr(ui, "btn_sortROI_view"))
        self.assertTrue(ui.grp_triggerControl.isAncestorOf(ui.btn_autoSort))
        self.assertFalse(ui.btn_autoSort.isEnabled())
        self.assertTrue(ui.grp_sortROI.isAncestorOf(ui.lb_autoSortStatus))
        self.assertTrue(ui.grp_triggerControl.isAncestorOf(ui.spb_triggerSort_time))
        self.assertFalse(ui.grp_sortROI.isAncestorOf(ui.spb_triggerSort_time))
        self.assertIs(ui.gridLayout.itemAtPosition(4, 0).widget(), ui.spb_triggerSort_time)
        self.assertIs(ui.gridLayout.itemAtPosition(4, 1).widget(), ui.btn_autoSort)
        self.assertEqual(ui.gridLayout.rowCount(), 5)
        self.assertFalse(hasattr(ui, "btn_triggerReleaseSort"))
        self.assertFalse(hasattr(ui, "spb_triggerReleaseSort_time"))
        self.assertFalse(hasattr(ui, "lb_triggerSort_time"))
        self.assertEqual(ui.spb_triggerSort_time.toolTip(), "Sort Pulse (ms)")
        self.assertEqual(ui.spb_triggerSort_time.accessibleName(), "Sort Pulse (ms)")
        self.assertEqual(ui.spb_triggerSort_time.minimum(), 1)
        self.assertEqual(ui.spb_triggerSort_time.maximum(), 254)
        self.assertEqual(ui.spb_triggerSort_time.singleStep(), 1)
        self.assertEqual(ui.spb_triggerSort_time.value(), 1)
        self.assertEqual(ui.spb_triggerSort_time.decimals(), 0)

        # 3) 收集所有 QLabel/QPushButton/QGroupBox 文本，做"不应出现 / 应出现"集合断言。
        texts = {
            child.text()
            for child in widget.findChildren((QtWidgets.QLabel, QtWidgets.QPushButton))
            if hasattr(child, "text")
        }
        titles = {group.title() for group in widget.findChildren(QtWidgets.QGroupBox)}
        all_text = texts | titles

        # 4) 旧 Elasticity / SIM Preview 等字符串必须不出现。
        self.assertNotIn("Elasticity Measurement ROI", all_text)
        self.assertNotIn("Elasticity Measurement ROI View (sCMOS)", all_text)
        self.assertNotIn("Elasticity ROI Live View", all_text)

        self.assertNotIn("ROI Width", all_text)
        self.assertNotIn("ROI Height", all_text)
        self.assertNotIn("Start SIM Preview", all_text)
        self.assertNotIn("SIM Preview", all_text)
        self.assertNotIn("Delay(us)", all_text)
        self.assertNotIn("Save (sCMOS)", all_text)
        self.assertNotIn("#Pre_T", all_text)
        self.assertNotIn("#Post_T", all_text)
        self.assertIn("Sort ROI", all_text)
        self.assertIn("Sort ROI View", all_text)
        self.assertIn("Auto Sort", all_text)
        self.assertNotIn("Rel+Sort", all_text)

        # 5) 微流控表单自己的文字必须出现：Fast Camera 各 ROI 的 Width/Height、视频保存区的
        #    Save/Pre_T/Post_T（搬家前就在微流控那一列和隐藏区里）。新 SIM 相机/SLM 文字随 SIM 控件
        #    搬到共用 SIM 面板，在 test_sim_panel_restructures_sim_controls 里断言。
        self.assertIn("Width", all_text)
        self.assertIn("Height", all_text)
        self.assertIn("Save", all_text)
        self.assertIn("Pre_T", all_text)
        self.assertIn("Post_T", all_text)

        # 6) SIM 控件已全部搬出微流控表单：panel_sim 只是空容器（运行时由 SimMainWindow._setup_sim_panel
        #    装入共用 SIM 面板），表单里也没有任何 Ui_panel_sim 的属性名（Designer 自动起名的
        #    layoutWidget* 两份表单都有，运行时挂到 self.ui 时跳过，不算重名）。
        self.assertEqual(ui.panel_sim.findChildren(QtWidgets.QWidget), [])
        sim_host = QtWidgets.QWidget()
        sim_ui = Ui_panel_sim()
        sim_ui.setupUi(sim_host)
        sim_names = {name for name in vars(sim_ui) if not re.fullmatch(r"layoutWidget\d*", name)}
        self.assertTrue(sim_names)
        self.assertEqual(sorted(sim_names & set(vars(ui))), [])
        self.assertFalse(hasattr(ui, "grp_simRuntime"))
        # 7) 已废弃的旧 sCMOS 字段不应存在。
        self.assertFalse(hasattr(ui, "spb_sCMOS_ringBufferCapacity"))
        self.assertFalse(hasattr(ui, "spb_sCMOS_delayTime"))
        self.assertFalse(hasattr(ui, "spb_sCMOS_pixelWidth"))
        self.assertFalse(hasattr(ui, "spb_sCMOS_pixelHeight"))
        for preview_name in (
            "grp_realTimeLiveView_2", "lb_sCMOS_cameraView", "lb_sCMOS_FPSshow",
            "chb_sCMOS_autoContrast", "lbl_sCMOS_maxRawLabel", "lbl_sCMOS_maxRawValue",
        ):
            self.assertFalse(hasattr(ui, preview_name), preview_name)

        self.assertIsInstance(ui.spb_triggerFunction_time, QtWidgets.QDoubleSpinBox)
        self.assertEqual(ui.spb_triggerFunction_time.maximum(), 600_000)
        trigger_time_spinboxes = [
            ui.spb_triggerCapture_time,
            ui.spb_triggerFunction_time,
            ui.spb_triggerRelease_time,
            ui.spb_triggerSort_time,
        ]
        for spinbox in trigger_time_spinboxes:
            with self.subTest(trigger_time_spinbox=spinbox.objectName()):
                self.assertIsInstance(spinbox, QtWidgets.QDoubleSpinBox)
                self.assertEqual(spinbox.decimals(), 0)
                self.assertEqual(spinbox.minimum(), 1)
                self.assertEqual(spinbox.singleStep(), 1)

    def test_cellsorting_main_title_matches_super_resolution_product_name(self):
        """主窗口标题应为产品名 ``Intelligent Super-Resolution Imaging``；``.ui`` 源文件也要含同一字符串。"""
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        widget = QtWidgets.QWidget()
        ui = Ui_Single_Cell_Sorting()
        ui.setupUi(widget)

        # 窗口标题与顶部 label 文本都锁定。
        self.assertEqual(widget.windowTitle(), "Intelligent Super-Resolution Imaging")
        self.assertEqual(ui.label.text(), "Intelligent Super-Resolution Imaging")

        # 同时检查 .ui 源文件是否含该字符串（避免有人只改了生成的 .py 而忘了 .ui）。
        ui_source = PROJECT_ROOT / "systems" / "microfluidics" / "control_wangbo" / "CellSorting_ui.ui"
        self.assertIn(
            "<string>Intelligent Super-Resolution Imaging</string>",
            ui_source.read_text(encoding="utf-8"),
        )

    def test_cellsorting_fast_camera_groups_controls_with_their_roi_views(self):
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        widget = QtWidgets.QWidget()
        self.addCleanup(widget.close)
        ui = Ui_Single_Cell_Sorting()
        ui.setupUi(widget)
        widget.show()
        self.app.processEvents()

        panel = ui.panel_fast_camera
        for control in (
            ui.grp_hardvareConnection, ui.grp_realTimeLiveView, ui.grp_triggerControl,
            ui.grp_rinseChannel, ui.grp_videoSave, ui.groupBox,
        ):
            self.assertTrue(panel.isAncestorOf(control), control.objectName())
            self.assertTrue(control.isVisible(), control.objectName())
        trigger, rinse = (
            QtCore.QRect(group.mapTo(panel, QtCore.QPoint()), group.size())
            for group in (ui.grp_triggerControl, ui.grp_rinseChannel)
        )
        self.assertEqual(trigger.top(), rinse.top())
        self.assertLess(trigger.right(), rinse.left())
        for settings, view in (
            (ui.grp_releaseROI, ui.grp_captureROIView),
            (ui.grp_captureROI, ui.grp_releaseROIView),
            (ui.grp_trappedROI, ui.grp_trappedROIView),
            (ui.grp_sortROI, ui.grp_sortROIView),
            (ui.grp_collectedCellsROI, ui.grp_collectedROIView),
        ):
            self.assertTrue(panel.isAncestorOf(settings), settings.objectName())
            self.assertTrue(settings.isAncestorOf(view), view.objectName())
            self.assertTrue(settings.rect().contains(QtCore.QRect(
                view.mapTo(settings, QtCore.QPoint()), view.size(),
            )), view.objectName())
        trapped, sort, save, experiment = (
            QtCore.QRect(group.mapTo(panel, QtCore.QPoint()), group.size())
            for group in (ui.grp_trappedROI, ui.grp_sortROI, ui.grp_videoSave, ui.groupBox)
        )
        self.assertEqual(trapped.left(), sort.left())
        self.assertLess(trapped.bottom(), sort.top())
        self.assertLess(sort.right(), save.left())
        self.assertEqual(sort.top(), save.top())
        self.assertEqual(save.left(), experiment.left())
        self.assertEqual(save.width(), experiment.width())
        self.assertLess(save.bottom(), experiment.top())
        self.assertLessEqual(abs(experiment.bottom() - sort.bottom()), 1)
        self.assertGreaterEqual(ui.pte_experiment_infomation.height(), 45)
        for control in ui.groupBox.findChildren((QtWidgets.QPlainTextEdit, QtWidgets.QPushButton)):
            rect = QtCore.QRect(control.mapTo(ui.groupBox, QtCore.QPoint()), control.size())
            self.assertTrue(control.isVisible())
            self.assertTrue(ui.groupBox.rect().contains(rect), control.objectName())
        self.assertTrue(ui.grp_videoSave.isAncestorOf(ui.btn_enterSaveModel))
        self.assertTrue(ui.groupBox.isAncestorOf(ui.btn_saveExperimentInfo))

    def test_flow_rate_detection_widgets_removed(self):
        """Flow Rate Detection ROI 模块已整体删除：相关控件与分隔线均不存在。"""
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        widget = QtWidgets.QWidget()
        self.addCleanup(widget.close)
        ui = Ui_Single_Cell_Sorting()
        ui.setupUi(widget)

        removed = [
            "grp_flowRateDetection",
            "grp_releaseROIView_2",
            "line_23",
            "spb_flowRateROI_X",
            "spb_flowRateROI_Y",
            "spb_flowRateROI_width",
            "spb_flowRateROI_height",
            "spb_flowRateDetectFramesNumber",
            "spb_flowRateValue",
            "spb_cellSpeedValue",
            "cmb_objective",
            "spb_chipChannel_width",
            "spb_chipChannel_height",
            "btn_flowRateROI_view",
            "btn_flowRateImageProcessing",
            "btn_enterSettingPara_flowRateDetection",
            "lb_flowRateDetectROIView_original_start",
            "lb_flowRateROI_state",
        ]
        for name in removed:
            self.assertFalse(hasattr(ui, name), f"{name} should have been removed")

    def test_cellsorting_background_diff_collected_label_aligns_with_roi(self):
        """Fast Camera 背景差分区不再显示 Sort 标签，Collected 标签与 ROI 图像居中对齐。"""
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        widget = QtWidgets.QWidget()
        self.addCleanup(widget.close)
        ui = Ui_Single_Cell_Sorting()
        ui.setupUi(widget)
        widget.show()
        self.app.processEvents()

        self.assertFalse(hasattr(ui, "lb_cameraState_48"))
        self.assertEqual(ui.lb_cameraState_49.text(), "Collected")
        self.assertEqual(ui.lb_cameraState_49.alignment(), QtCore.Qt.AlignCenter)
        self.assertAlmostEqual(
            ui.lb_cameraState_49.geometry().center().x(),
            ui.lb_collectedROIView_BgDiff_Bi.geometry().center().x(),
            delta=1,
        )

    def test_cellsorting_collected_roi_has_no_angle_control(self):
        """Collected ROI no longer exposes rotation controls."""
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting

        widget = QtWidgets.QWidget()
        self.addCleanup(widget.close)
        ui = Ui_Single_Cell_Sorting()
        ui.setupUi(widget)
        widget.show()
        self.app.processEvents()

        self.assertFalse(hasattr(ui, "label_collectedROI_angle"))
        self.assertFalse(hasattr(ui, "spb_collectedROI_angle"))
        labels = [
            ui.label_53,
            ui.label_54,
            ui.label_55,
            ui.label_56,
        ]
        spinboxes = [
            ui.spb_collectedROI_X,
            ui.spb_collectedROI_Y,
            ui.spb_collectedROI_width,
            ui.spb_collectedROI_height,
        ]
        settings = ui.grp_collectedCellsROI
        for control in (*labels, *spinboxes, ui.btn_collectedROI_view):
            self.assertTrue(settings.isAncestorOf(control), control.objectName())
            self.assertTrue(settings.rect().contains(QtCore.QRect(
                control.mapTo(settings, QtCore.QPoint()), control.size(),
            )), control.objectName())
        for label, spinbox in zip(labels, spinboxes):
            label_rect = QtCore.QRect(label.mapTo(settings, QtCore.QPoint()), label.size())
            spinbox_rect = QtCore.QRect(spinbox.mapTo(settings, QtCore.QPoint()), spinbox.size())
            self.assertLess(label_rect.right(), spinbox_rect.left())
            self.assertAlmostEqual(label_rect.center().y(), spinbox_rect.center().y(), delta=1)

    def test_sim_test_capture_root_lives_under_data_directory(self):
        from sim_control.gui import TEST_CAPTURE_ROOT

        self.assertEqual(TEST_CAPTURE_ROOT, PROJECT_ROOT / "data" / "test_captures")

    def test_centered_combobox_text_area_click_opens_popup(self):
        """Clicking the read-only centered text area should toggle the combo popup."""
        from sim_control.gui import configure_centered_combobox

        class PopupStateView:
            def __init__(self, combo):
                self._combo = combo

            def isVisible(self):
                return self._combo.popup_visible

        class PopupTrackingCombo(QtWidgets.QComboBox):
            def __init__(self):
                super().__init__()
                self.popup_count = 0
                self.hide_count = 0
                self.popup_visible = False
                self._popup_state_view = PopupStateView(self)

            def view(self):
                return self._popup_state_view

            def showPopup(self):
                self.popup_count += 1
                self.popup_visible = True

            def hidePopup(self):
                self.hide_count += 1
                self.popup_visible = False

        combo = PopupTrackingCombo()
        try:
            combo.addItems(["A", "B"])
            configure_centered_combobox(combo)
            combo.resize(200, 36)
            combo.show()
            self.app.processEvents()

            line_edit = combo.lineEdit()
            self.assertIsNotNone(line_edit)
            QtTest.QTest.mousePress(
                line_edit,
                QtCore.Qt.LeftButton,
                pos=line_edit.rect().center(),
            )
            self.app.processEvents()
            self.assertEqual(combo.popup_count, 0)

            QtTest.QTest.mouseRelease(
                line_edit,
                QtCore.Qt.LeftButton,
                pos=line_edit.rect().center(),
            )
            self.app.processEvents()

            self.assertEqual(combo.popup_count, 1)
            self.assertEqual(combo.hide_count, 0)
            self.assertTrue(combo.popup_visible)

            QtTest.QTest.mousePress(
                line_edit,
                QtCore.Qt.LeftButton,
                pos=line_edit.rect().center(),
            )
            self.app.processEvents()

            QtTest.QTest.mouseRelease(
                line_edit,
                QtCore.Qt.LeftButton,
                pos=line_edit.rect().center(),
            )
            self.app.processEvents()

            self.assertEqual(combo.popup_count, 1)
            self.assertEqual(combo.hide_count, 1)
            self.assertFalse(combo.popup_visible)
        finally:
            combo.close()

    def test_centered_combobox_configuration_is_idempotent(self):
        """Reconfiguring centered combos must not accumulate popup filters."""
        from sim_control.gui import _ComboLineEditPopupFilter, configure_centered_combobox

        combo = QtWidgets.QComboBox()
        try:
            combo.addItems(["A", "B"])
            configure_centered_combobox(combo)
            configure_centered_combobox(combo)

            self.assertEqual(len(combo.findChildren(_ComboLineEditPopupFilter)), 1)
        finally:
            combo.close()

    def test_centered_combobox_text_selection_keeps_index_and_data_in_sync(self):
        """Index-based combo selection prevents stale currentData on centered combos."""
        from sim_control.gui import configure_centered_combobox, set_combobox_current_text

        combo = QtWidgets.QComboBox()
        combo.addItem("A", "data-a")
        combo.addItem("B", "data-b")
        configure_centered_combobox(combo)

        self.assertTrue(set_combobox_current_text(combo, "B"))

        self.assertEqual(combo.currentText(), "B")
        self.assertEqual(combo.currentIndex(), 1)
        self.assertEqual(combo.currentData(), "data-b")

    def test_sim_control_window_limits_runtime_log_blocks(self):
        """``SimControlWindow.log_output`` 必须把 maximumBlockCount 锁定为 1000，避免日志吞内存。"""
        import tempfile

        from sim_control.config_store import save_app_config
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "sim_config.json"
            # 仿真 backend 让 controller 不会真的去连接 NI / DCAM。
            save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), config_path)
            window = SimControlWindow(config_path=str(config_path))
            try:
                self.assertEqual(window.log_output.document().maximumBlockCount(), 1000)
            finally:
                self._close_sim_control_window(window)

    def test_sim_control_window_propagates_machine_red_identity_to_controller(self):
        import tempfile

        from sim_control.config_store import save_app_config
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "sim_config.json"
            save_app_config(
                AppConfig(
                    backend=BackendConfig(simulation_mode=True),
                    red_laser_nm=647,
                    selected_laser_nm=647,
                ),
                config_path,
            )
            window = SimControlWindow(config_path=str(config_path))
            try:
                self.assertEqual(window.controller.red_laser_nm, 647)
                window.config.red_laser_nm = 638
                window._sync_config_from_widgets()
                self.assertEqual(window.controller.red_laser_nm, 638)
            finally:
                self._close_sim_control_window(window)

    def test_sim_control_window_load_ignores_saved_radius_and_running_order(self):
        import json
        import tempfile

        from sim_control.config_store import app_config_to_dict, save_app_config
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "sim_config.json"
            save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), config_path)
            window = SimControlWindow(config_path=str(config_path))
            try:
                window.controller.slm_adapter.load_repertoire(1.2)
                window.controller.connect_slm()
                original_profile = window.controller.require_slm_repertoire()
                # Load Config 是严格读取：必须写合法的 v25（旧写法的 v21 会被拒绝，异常被
                # ``_catch_to_error`` 吞掉，``window.config`` 根本没换，后面的断言空转）。
                # 多出来的 ``mask_radius_mm`` 只记日志不拒绝；``selected_running_order`` 是 v25 字段。
                original_config = window.config
                payload = app_config_to_dict(window.config)
                payload.update(mask_radius_mm=1.75, selected_running_order="488_1.75_2d_10ms")
                payload["camera"]["exposure_us"] = int(window.config.camera.exposure_us) + 1000
                config_path.write_text(json.dumps(payload), encoding="utf-8")

                window._load_config_from_disk()

                # 先确认配置真的被磁盘上的新文件替换了，再看“忽略半径和 RO”。
                self.assertEqual(window.lbl_current_error.text(), "-")  # 无错误时的占位
                self.assertIsNot(window.config, original_config)
                self.assertEqual(
                    window.config.camera.exposure_us, original_config.camera.exposure_us + 1000
                )
                self.assertIs(window.controller.require_slm_repertoire(), original_profile)
                self.assertEqual(window._task_from_current_config().mask_radius_mm, 1.2)
                self.assertEqual(window.config.selected_running_order, "")
                self.assertFalse(hasattr(window.config, "mask_radius_mm"))
            finally:
                self._close_sim_control_window(window)

    def test_sim_control_window_prepare_experiment_uses_running_order_not_manual_patterns(self):
        """``_prepare_experiment`` 必须把 4 个预备开关都置 True，且**不**直接调 ``prepare_patterns``。"""
        import tempfile

        from sim_control.config_store import save_app_config
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "sim_config.json"
            save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), config_path)
            window = SimControlWindow(config_path=str(config_path))
            original_controller = window.controller
            # 用 SimpleNamespace mock 整个 controller：除了 start_prepare_experiment，其它"GUI 旧路径"
            # 都被替成 AssertionError，确认 GUI 不再绕过 worker 做硬件预备。
            controller = SimpleNamespace(
                is_busy=False,
                slm_adapter=SimpleNamespace(is_connected=mock.Mock(return_value=True)),
                start_prepare_experiment=mock.Mock(return_value="prepare-1"),
                require_slm_repertoire=mock.Mock(return_value=SimpleNamespace(mask_radius_mm=1.2)),
                apply_daq_config=mock.Mock(side_effect=AssertionError("DAQ preflight should run in worker")),
                initialize_hardware=mock.Mock(side_effect=AssertionError("hardware init should run in worker")),
                apply_camera_config=mock.Mock(side_effect=AssertionError("camera preflight should run in worker")),
                select_running_order_for_task=mock.Mock(side_effect=AssertionError("RO selection should run in worker")),
                prepare_patterns=mock.Mock(side_effect=AssertionError("manual pattern path should not be used")),
            )
            window.controller = controller

            try:
                window._prepare_experiment()
            finally:
                # 还原 controller 保证 closeEvent 能干净退出。
                window.controller = original_controller
                self._close_sim_control_window(window)

        # 1) start_prepare_experiment 必须被调用一次，且 4 个预备开关都为 True。
        controller.start_prepare_experiment.assert_called_once()
        self.assertEqual(controller.start_prepare_experiment.call_args.args[0].mask_radius_mm, 1.2)
        self.assertEqual(controller.start_prepare_experiment.call_args.args[0].running_order_name, "")
        prepare_kwargs = controller.start_prepare_experiment.call_args.kwargs
        self.assertTrue(prepare_kwargs["prepare_running_order"])
        self.assertTrue(prepare_kwargs["initialize_hardware"])
        self.assertTrue(prepare_kwargs["apply_daq_config"])
        self.assertTrue(prepare_kwargs["apply_camera_config"])
        # 2) prepare_patterns 不应被调（GUI 已禁用手动 pattern 编程路径）。
        controller.prepare_patterns.assert_not_called()

    def test_sim_control_window_initializes_and_identifies_slm_in_worker_thread(self):
        import tempfile
        import threading
        import time

        from sim_control.config_store import save_app_config
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "sim_config.json"
            save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), config_path)
            window = SimControlWindow(config_path=str(config_path))
            original_controller = window.controller
            records = []
            controller = SimpleNamespace(
                is_busy=False,
                apply_daq_config=mock.Mock(),
                initialize_hardware=mock.Mock(side_effect=lambda: records.append(("initialize", threading.get_ident()))),
                connect_slm=mock.Mock(side_effect=lambda: records.append(("identify", threading.get_ident()))),
                refresh_immediate_running_orders=mock.Mock(),
                select_running_order_for_task=mock.Mock(side_effect=lambda *_: records.append(("select", threading.get_ident()))),
            )
            window.controller = controller
            try:
                window._initialize_hardware()
                deadline = time.monotonic() + 5.0
                while window._hw_init_thread is not None and time.monotonic() < deadline:
                    QtTest.QTest.qWait(10)
                self.assertIsNone(window._hw_init_thread)
            finally:
                window.controller = original_controller
                self._close_sim_control_window(window)

        self.assertEqual([step for step, _ in records], ["initialize", "identify", "select"])
        self.assertTrue(all(ident != threading.get_ident() for _, ident in records))
        controller.select_running_order_for_task.assert_called_once_with(488, 10_000)

    def test_sim_control_window_prepare_blocks_while_slm_initialization_is_running(self):
        from sim_control.gui import SimControlWindow

        controller = SimpleNamespace(
            is_busy=False,
            slm_adapter=SimpleNamespace(is_connected=mock.Mock(return_value=True)),
            require_slm_repertoire=mock.Mock(),
            start_prepare_experiment=mock.Mock(),
        )
        host = SimpleNamespace(
            controller=controller,
            _hw_init_thread=object(),
            _program_patterns_thread=None,
            _sync_config_from_widgets=mock.Mock(),
            _ensure_slm_connected_for_running_order=lambda: SimControlWindow._ensure_slm_connected_for_running_order(host),
            _set_error=mock.Mock(),
        )

        SimControlWindow._prepare_experiment(host)

        controller.start_prepare_experiment.assert_not_called()
        controller.require_slm_repertoire.assert_not_called()
        host._set_error.assert_called_once()

    def test_sim_control_window_initialize_camera_runs_in_worker_thread(self):
        """``_initialize_camera`` 必须在 worker 线程调 controller.initialize_camera，不阻塞 GUI 线程。"""
        import tempfile
        import threading
        import time

        from sim_control.config_store import save_app_config
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "sim_config.json"
            save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), config_path)
            window = SimControlWindow(config_path=str(config_path))
            original_controller = window.controller
            call_thread_idents = []
            controller = SimpleNamespace(
                initialize_camera=mock.Mock(side_effect=lambda: call_thread_idents.append(threading.get_ident())),
            )
            window.controller = controller

            try:
                window._initialize_camera()
                # worker 完成后 _on_cam_init_finished（GUI 线程 queued slot）清理 thread 引用。
                deadline = time.monotonic() + 5.0
                while window._cam_init_thread is not None and time.monotonic() < deadline:
                    QtTest.QTest.qWait(10)
                self.assertIsNone(window._cam_init_thread)
                self.assertIsNone(window._cam_init_worker)
            finally:
                window.controller = original_controller
                self._close_sim_control_window(window)

        controller.initialize_camera.assert_called_once()
        # 必须在非 GUI 线程执行（阻塞的 DCAM 初始化不冻结界面）。
        self.assertEqual(len(call_thread_idents), 1)
        self.assertNotEqual(call_thread_idents[0], threading.get_ident())

    def test_sim_control_window_program_patterns_runs_snapshot_in_worker_thread(self):
        """``_program_patterns`` 在 GUI 线程快照 pattern_files，worker 线程调 prepare_patterns。"""
        import tempfile
        import threading
        import time

        from sim_control.config_store import save_app_config
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "sim_config.json"
            save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), config_path)
            window = SimControlWindow(config_path=str(config_path))
            original_controller = window.controller
            call_records = []
            controller = SimpleNamespace(
                prepare_patterns=mock.Mock(
                    side_effect=lambda files: call_records.append((threading.get_ident(), list(files)))
                ),
            )
            window.controller = controller

            try:
                window._program_patterns()
                deadline = time.monotonic() + 5.0
                while window._program_patterns_thread is not None and time.monotonic() < deadline:
                    QtTest.QTest.qWait(10)
                self.assertIsNone(window._program_patterns_thread)
                self.assertIsNone(window._program_patterns_worker)
                expected_files = list(window.config.pattern_files)
            finally:
                window.controller = original_controller
                self._close_sim_control_window(window)

        controller.prepare_patterns.assert_called_once()
        self.assertEqual(len(call_records), 1)
        worker_ident, received_files = call_records[0]
        # 1) 非 GUI 线程执行（阻塞的 SLM 烧录不冻结界面）。
        self.assertNotEqual(worker_ident, threading.get_ident())
        # 2) worker 收到的是 GUI 线程快照的 9 个 pattern 路径列表。
        self.assertEqual(received_files, expected_files)
        self.assertEqual(len(received_files), 9)

    def test_sim_control_window_run_acquisition_defers_preflight_to_worker(self):
        """``_run_single_acquisition`` 必须把所有预备开关都置 True，且不在 GUI 线程做硬件操作。"""
        import tempfile

        from sim_control.config_store import save_app_config
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "sim_config.json"
            save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), config_path)
            window = SimControlWindow(config_path=str(config_path))
            original_controller = window.controller
            controller = SimpleNamespace(
                is_busy=False,
                slm_adapter=SimpleNamespace(is_connected=mock.Mock(return_value=True)),
                start_single_acquisition=mock.Mock(return_value="task-1"),
                require_slm_repertoire=mock.Mock(return_value=SimpleNamespace(mask_radius_mm=1.3)),
                apply_daq_config=mock.Mock(side_effect=AssertionError("DAQ preflight should run in worker")),
                initialize_hardware=mock.Mock(side_effect=AssertionError("hardware init should run in worker")),
                apply_camera_config=mock.Mock(side_effect=AssertionError("camera preflight should run in worker")),
                select_running_order_for_task=mock.Mock(side_effect=AssertionError("RO selection should run in worker")),
                prepare_patterns=mock.Mock(side_effect=AssertionError("manual pattern path should not be used")),
            )
            window.controller = controller

            try:
                window._run_single_acquisition()
            finally:
                window.controller = original_controller
                self._close_sim_control_window(window)

        # start_single_acquisition 必须被调一次；4 个预备开关都为 True。
        controller.start_single_acquisition.assert_called_once()
        self.assertEqual(controller.start_single_acquisition.call_args.args[0].mask_radius_mm, 1.3)
        self.assertEqual(controller.start_single_acquisition.call_args.args[0].running_order_name, "")
        run_kwargs = controller.start_single_acquisition.call_args.kwargs
        self.assertTrue(run_kwargs["prepare_running_order"])
        self.assertTrue(run_kwargs["initialize_hardware"])
        self.assertTrue(run_kwargs["apply_daq_config"])
        self.assertTrue(run_kwargs["apply_camera_config"])
        self.assertEqual(run_kwargs["position_output_directory"], Path("data/reconstruction"))
        self.assertEqual(run_kwargs["raw_output_path"].parent, run_kwargs["position_output_directory"])
        self.assertTrue(run_kwargs["raw_output_path"].name.startswith("raw-sim9-"))

    def test_sim_control_window_close_waits_for_position_report_without_joining_sdk(self):
        from sim_control import gui

        controller = SimpleNamespace(is_busy=True, stop=mock.Mock(), shutdown=mock.Mock())
        host = SimpleNamespace(controller=controller, _log=mock.Mock(), close=mock.Mock())
        event = mock.Mock()
        with mock.patch.object(gui.QTimer, "singleShot") as later:
            gui.SimControlWindow.closeEvent(host, event)
        event.ignore.assert_called_once()
        controller.stop.assert_called_once()
        controller.shutdown.assert_not_called()
        later.assert_called_once_with(50, host.close)

    def test_sim_control_window_closes_after_final_device_line_refresh(self):
        import tempfile
        import threading

        from sim_control.config_store import save_app_config
        from sim_control.controller import SimAcquisitionController
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        refresh_started = threading.Event()
        release_refresh = threading.Event()

        def refresh_available_lines(_controller):
            refresh_started.set()
            if not release_refresh.wait(15.0):
                raise TimeoutError("Test did not release simulated line enumeration")
            return []

        with (
            tempfile.TemporaryDirectory() as temp_dir,
            mock.patch.object(SimAcquisitionController, "refresh_available_lines", refresh_available_lines),
        ):
            config_path = Path(temp_dir) / "sim_config.json"
            save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), config_path)
            window = SimControlWindow(config_path=str(config_path))
            try:
                finished = set()
                for owner, signal in (
                    ("controller", window.controller.signal_shutdown_finished),
                    ("reconstruction", window.recon_thread.finished),
                    ("features", window.feature_thread.finished),
                ):
                    signal.connect(lambda owner=owner: finished.add(owner), QtCore.Qt.QueuedConnection)
                window.show()
                self.assertTrue(_wait_for_qt_condition(refresh_started.is_set))
                self.assertFalse(window.close())
                self.assertTrue(_wait_for_qt_condition(lambda: len(finished) == 3))
                self.assertIsNotNone(window._line_refresh_thread)
                self.assertTrue(window.isVisible())

                release_refresh.set()
                self.assertTrue(
                    _wait_for_qt_condition(lambda: window._close_ready and not window.isVisible()),
                    "The window stayed open after the final device-line refresh finished",
                )
            finally:
                release_refresh.set()
                if window._closing and not window._close_ready:
                    # Let a failing regression finish cleanup after the worker exits.
                    _wait_for_qt_condition(lambda: window._line_refresh_thread is None)
                    window._maybe_finish_close()
                self._close_sim_control_window(window)

    def test_sim_control_window_run_acquisition_blocks_when_slm_is_disconnected(self):
        """SLM 未连接时 ``_run_single_acquisition`` 应抛错（或被装饰器吞掉），且不发起采集。"""
        import tempfile

        from sim_control.config_store import save_app_config
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "sim_config.json"
            save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), config_path)
            window = SimControlWindow(config_path=str(config_path))
            original_controller = window.controller
            # is_connected=False → ``_ensure_slm_connected_for_running_order`` 抛 HardwareError；
            # ``_catch_to_error`` 装饰器把错误打到状态标签而不传播。
            controller = SimpleNamespace(
                is_busy=False,
                slm_adapter=SimpleNamespace(is_connected=mock.Mock(return_value=False)),
                start_single_acquisition=mock.Mock(return_value="task-1"),
            )
            window.controller = controller

            try:
                window._run_single_acquisition()
            finally:
                window.controller = original_controller
                self._close_sim_control_window(window)

        # start_single_acquisition 不应被调用：SLM 未连接已经在前置检查时抛错。
        controller.start_single_acquisition.assert_not_called()

    def test_sim_control_window_handles_acquisition_summary_without_raw_stack(self):
        """GUI 状态槽只消费轻量 summary，不要求拿到 ``AcquisitionBatch.stack``。"""
        import tempfile

        from sim_control.config_store import save_app_config
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "sim_config.json"
            save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), config_path)
            window = SimControlWindow(config_path=str(config_path))
            try:
                summary = {
                    "task_id": "summary-task",
                    "stack_shape": [9, 16, 20],
                    "stack_dtype": "uint16",
                    "metadata": {"running_order_name": "488_1.75_2d_10ms"},
                }

                window._handle_acquisition_ready(summary)

                self.assertEqual(window.pipeline_labels["task_id"].text(), "summary-task")
                self.assertEqual(window.pipeline_labels["stack_shape"].text(), "[9, 16, 20]")
                self.assertEqual(window.pipeline_labels["stack_dtype"].text(), "uint16")
                self.assertEqual(window.pipeline_labels["reconstruction"].text(), "Running")
            finally:
                self._close_sim_control_window(window)

    def test_sim_control_window_syncs_running_order_selected_from_worker_status(self):
        """worker 广播 ``running_order_selected`` 状态时，GUI 应把 RO 名同步到 ``self.config``。"""
        import tempfile

        from sim_control.config_store import save_app_config
        from sim_control.gui import SimControlWindow
        from sim_control.models import AppConfig, BackendConfig

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "sim_config.json"
            save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), config_path)
            window = SimControlWindow(config_path=str(config_path))
            try:
                # 先把 selected_running_order 清空，再触发状态信号。
                window.config.selected_running_order = ""
                window._handle_status_changed(
                    "running_order_selected",
                    {"running_order_name": "488_1.75_2d_1ms"},
                )
                # GUI 必须把 RO 名写回 config，便于摘要刷新与下次采集复用。
                self.assertEqual(window.config.selected_running_order, "488_1.75_2d_1ms")
            finally:
                self._close_sim_control_window(window)


if __name__ == "__main__":
    unittest.main()
