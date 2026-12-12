"""共用 SIM 面板表单（``sim_control/sim_main_panel.ui`` → ``Ui_panel_sim``）的静态约定。

作用：
    SIM 控件从微流控表单 ``CellSorting_ui`` 搬进两套系统共用的 ``Ui_panel_sim`` 后，原来在
    ``tests/microfluidics/test_ui_regressions.py`` 里针对 SIM 控件的断言改测这份表单：
        - Save Path 三列网格和两行预览的静态约定（原测试整体搬来，测试名不变）；
        - 旧 sCMOS/Elasticity 控件和文字不在 SIM 面板里，新的 SIM 相机/SLM/Save Path 控件在
          （从原测试 ``test_cellsorting_ui_removes_legacy_elasticity_widgets_and_restructures_sim_controls``
          拆出；微流控表单那一半留在原文件原测试里）。

协作关系：
    上游：``unittest``、PyQt5 真实 QApplication。
    下游：``sim_control.ui_sim_main_panel``（pyuic5 生成，不手改）。

维护要点：
    - 本文件在 ``tests/`` 根目录，不导入微流控代码。
    - 修改 ``sim_main_panel.ui`` 后须重新生成 ``ui_sim_main_panel.py`` 再跑本测试。
"""

from __future__ import annotations

import unittest

from PyQt5 import QtCore, QtWidgets

from sim_control.ui_sim_main_panel import Ui_panel_sim
from tests.sim_main_window_support import load_windows_gui_fonts


class SimMainPanelUiTests(unittest.TestCase):
    """锁定共用 SIM 面板表单的控件归组和静态属性。"""

    @classmethod
    def setUpClass(cls):
        # 与原测试类相同：共用一个 QApplication，并加载 Windows 字体。
        cls.app = QtWidgets.QApplication.instance()
        if cls.app is None:
            cls.app = QtWidgets.QApplication([])
        load_windows_gui_fonts()

    def test_save_path_three_columns_and_two_line_preview_are_static_ui_contract(self):
        host = QtWidgets.QWidget()
        ui = Ui_panel_sim()
        ui.setupUi(host)
        try:
            grid = ui.gridLayout_savePath
            self.assertEqual(grid.columnCount(), 3)
            expected_positions = (
                (ui.lbl_main_savePath_folder, (0, 0, 1, 1)),
                (ui.edit_main_savePath_folder, (0, 1, 1, 1)),
                (ui.btn_main_savePath_browse, (0, 2, 1, 1)),
                (ui.lbl_main_savePath_prefix, (2, 0, 1, 1)),
                (ui.edit_main_savePath_prefix, (2, 1, 1, 1)),
                (ui.lbl_main_savePath_startNumber, (3, 0, 1, 1)),
                (ui.lbl_main_savePath_preview, (5, 0, 1, 3)),
            )
            for control, expected in expected_positions:
                self.assertEqual(grid.getItemPosition(grid.indexOf(control)), expected)
            row = grid.itemAtPosition(3, 1).layout()
            self.assertIs(row, ui.horizontalLayout_savePath_startObjective)
            self.assertIs(row.itemAt(0).widget(), ui.spb_main_savePath_startNumber)
            self.assertIs(row.itemAt(1).widget(), ui.lbl_main_savePath_objective)
            self.assertIs(row.itemAt(2).widget(), ui.cmb_main_savePath_objective)
            self.assertEqual(ui.lbl_main_savePath_objective.text(), "OBJ")
            self.assertEqual(ui.edit_main_savePath_folder.sizePolicy().horizontalPolicy(), QtWidgets.QSizePolicy.Expanding)
            self.assertTrue(ui.edit_main_savePath_folder.isReadOnly())
            self.assertEqual(ui.lbl_main_savePath_prefix.text(), "Suffix")
            label = ui.lbl_main_savePath_preview
            self.assertTrue(label.wordWrap())
            self.assertTrue(label.alignment() & QtCore.Qt.AlignLeft)
            self.assertEqual(label.sizePolicy().horizontalPolicy(), QtWidgets.QSizePolicy.Ignored)
        finally:
            host.close()

    def test_sim_panel_restructures_sim_controls(self):
        """旧 sCMOS/Elasticity 控件不在 SIM 面板里；新 SIM 相机/SLM 控件以 ``sCMOS_*`` 名字命名。

        从 ``test_cellsorting_ui_removes_legacy_elasticity_widgets_and_restructures_sim_controls`` 拆出：
        SIM 控件现在只在这份表单里，所以“旧控件不存在”的断言在这里也做一遍，“新 SIM 控件存在”的断言
        只在这里做；微流控表单的那一半（含 Fast Camera 的 Width/Height、视频保存的 Save/Pre_T/Post_T
        文字和触发时间输入框）留在原测试。
        """
        # 1) 实例化生成 UI 并 setupUi 到一个 QWidget 上；后续在它上做 findChildren。
        widget = QtWidgets.QWidget()
        self.addCleanup(widget.close)
        ui = Ui_panel_sim()
        ui.setupUi(widget)

        # 2) 旧 Elasticity 相关 GroupBox 必须**不存在**：曾经的字段命名。
        self.assertFalse(hasattr(ui, "grp_collectedCellsROI_2"))
        self.assertFalse(hasattr(ui, "grp_sortROIView_2"))
        self.assertFalse(hasattr(ui, "groupBox_2"))
        self.assertFalse(hasattr(ui, "grp_sortROI"))
        self.assertFalse(hasattr(ui, "grp_sortROIView"))
        self.assertFalse(hasattr(ui, "spb_sortROI_X"))
        self.assertFalse(hasattr(ui, "btn_sortROI_view"))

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
        self.assertNotIn("Sort ROI", all_text)
        self.assertNotIn("Sort ROI View", all_text)

        # 5) 新 SIM 相机/SLM 文本必须出现（确认重新设计后的 UI 没漏掉）。
        self.assertIn("Hardware Connection (SIM Camera)", all_text)
        self.assertIn("Hardvare Connection (SLM)", all_text)
        self.assertIn("Connect SIM Camera", all_text)
        self.assertIn("Connect SLM", all_text)
        self.assertIn("Live", all_text)

        # 6) 新控件属性应存在（名字与 .ui 设计师中保持一致）。
        self.assertTrue(hasattr(ui, "grp_hardvareConnection_sCMOS"))
        self.assertTrue(hasattr(ui, "grp_hardvareConnection_SLM"))
        self.assertTrue(hasattr(ui, "cmb_sCMOS_camera"))
        self.assertTrue(hasattr(ui, "cmb_SLM_device"))
        self.assertTrue(hasattr(ui, "btn_sCMOS_refresh"))
        self.assertTrue(hasattr(ui, "btn_SLM_refresh"))
        self.assertTrue(hasattr(ui, "btn_SLM_connection"))
        self.assertTrue(hasattr(ui, "lbl_SLM_status"))
        self.assertTrue(hasattr(ui, "btn_sCMOS_live"))
        self.assertFalse(hasattr(ui, "grp_simRuntime"))
        self.assertTrue(hasattr(ui, "grp_savePath"))
        self.assertTrue(hasattr(ui, "edit_main_savePath_folder"))
        self.assertTrue(hasattr(ui, "edit_main_savePath_prefix"))
        self.assertTrue(hasattr(ui, "spb_main_savePath_startNumber"))
        self.assertTrue(hasattr(ui, "btn_main_savePath_browse"))
        self.assertTrue(hasattr(ui, "lbl_main_savePath_preview"))
        self.assertTrue(ui.edit_main_savePath_folder.isReadOnly())
        self.assertEqual(ui.btn_main_savePath_browse.text(), "...")
        self.assertEqual(ui.spb_main_savePath_startNumber.minimum(), 1)
        self.assertEqual(ui.spb_main_savePath_startNumber.maximum(), 99999)
        self.assertEqual(ui.lbl_main_savePath_preview.text(), "Next: 1_NA_NA_100X-NA1.49-Oil_NAms_NA.tif")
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


if __name__ == "__main__":
    unittest.main()
