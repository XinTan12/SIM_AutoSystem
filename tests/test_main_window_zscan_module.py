"""主 GUI Z-Scan 页的回归测试。

复用 test_main_window_sim_footer 的 stub/host 模式：用一个持有真实 SIM 面板（``Ui_panel_sim``）的
QWidget 宿主，把待测方法以 ``SimMainWindow.<m>(host)`` 直接调用，外部依赖打桩。
覆盖：控件存在/选项、页签位置、不越界、配置初值/回写往返、
blockSignals 防回环、独立位置测试、保存失败、硬件互斥、取消、轮询让路。
"""

import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import mock

from PyQt5 import QtCore, QtWidgets
from PyQt5.QtCore import Qt, pyqtSignal

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sim_control.config_store import CURRENT_CONFIG_VERSION, app_config_to_dict, load_app_config  # noqa: E402
from sim_control.main_window import SimMainWindow, load_window_style  # noqa: E402
from sim_control.main_window.helpers import classify_sim_z_scan_acquisition  # noqa: E402
from sim_control.models import AppConfig, ZScanConfig, Z_SCAN_EXPOSURE_PRESETS_MS  # noqa: E402
from sim_control.ui_sim_main_panel import Ui_panel_sim  # noqa: E402
from tests.load_save_support import apply_sim_payload_to_host  # noqa: E402
from tests.sim_main_window_support import (  # noqa: E402
    combo_text_width,
    load_windows_gui_fonts,
    patch_window_global,
)

# 搬家前的宿主是整张微流控表单（1440×900，左右两列），SIM 面板在其中显示为 564×1162（宽×高）。
# 宿主现在只装 SIM 面板，按这个大小显示，Z-Scan 页各控件的几何与搬家前逐个相同。不指定大小时，
# offscreen 虚拟屏只有 800×600，宿主按面板的最小尺寸显示：方向下拉框会超出网格容器 1 像素，
# 换行后的状态标签在一轮事件处理内长不到所需高度，与搬家前的条件不同。
_SIM_PANEL_SIZE = (564, 1162)


class _ZScanHost(QtWidgets.QWidget):
    """持有真实 SIM 面板的宿主；Z-Scan 相关方法委托给 SimMainWindow，外部依赖打桩。"""

    signal_zscan_status = pyqtSignal(str, dict)
    # closeEvent 会调用的系统钩子：挂上 SimMainWindow 的默认实现（什么都不做）。
    _close_system_begin = SimMainWindow._close_system_begin
    _system_busy_threads = SimMainWindow._system_busy_threads
    _close_system_workers = SimMainWindow._close_system_workers
    _close_system_final = SimMainWindow._close_system_final

    def __init__(self, app_config=None):
        super().__init__()
        # SIM 面板作为子控件铺满宿主（与 SimMainWindow 一样，setupUi 不改宿主本身），宿主套 SIM 窗口
        # 样式表，字体和控件尺寸与真实窗口相同。宿主按 _SIM_PANEL_SIZE 显示，几何断言在与搬家前相同的
        # 面板尺寸下检查。
        panel = QtWidgets.QWidget(self)
        self.ui = Ui_panel_sim()
        self.ui.setupUi(panel)
        self.ui.panel_sim = panel
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(panel)
        self.setObjectName("zscan_test_host")
        self.setStyleSheet(load_window_style(self.objectName()))
        self.resize(*_SIM_PANEL_SIZE)
        self.sim_app_config = app_config if app_config is not None else AppConfig()
        self._zscan_test_config_dir = TemporaryDirectory()
        self.sim_app_config.config_path = str(
            Path(self._zscan_test_config_dir.name) / "sim_control_config.json"
        )
        self.sim_acquisition_controller = None
        self.sim_acquisition_in_progress = False
        self.sim_preview_active = False
        self.sim_preview_stop_in_progress = False
        self.sim_slm_connected = False
        self.sim_camera_connected = False
        self._loading_configure_settings = False
        self.setting_changed_calls = 0
        # 外部依赖默认 no-op，单测按需覆盖。
        self.ensure_sim_runtime = mock.Mock(name="ensure_sim_runtime")
        self.stop_immediate_live_mode = mock.Mock(name="stop_immediate_live_mode")
        self.apply_connected_sim_camera_config = mock.Mock(name="apply_connected_sim_camera_config")
        self.stop_sim_preview = mock.Mock(name="stop_sim_preview", return_value=True)
        self.sync_sim_camera_config_from_ui = mock.Mock(name="sync_sim_camera_config_from_ui")
        self.sync_sim_camera_controls_from_config = mock.Mock(name="sync_sim_camera_controls_from_config")
        self._persist_main_recon_config_from_ui = mock.Mock(name="persist_main_recon")
        self._apply_sim_red_laser_options = mock.Mock(name="apply_red_laser_options")
        self._immediate_live_active_or_pending = mock.Mock(return_value=False)
        self.refresh_sim_settings_summary = mock.Mock(name="refresh_summary")

    def close(self):
        try:
            return super().close()
        finally:
            self._zscan_test_config_dir.cleanup()

    # --- 委托被测方法 ---
    def setup_sim_zscan_module(self):
        SimMainWindow.setup_sim_zscan_module(self)

    def _init_zscan_module_from_config(self):
        SimMainWindow._init_zscan_module_from_config(self)

    def on_main_zscan_setting_changed(self, *args):
        self.setting_changed_calls += 1
        SimMainWindow.on_main_zscan_setting_changed(self, *args)

    def on_main_zscan_direction_changed(self, *args):
        SimMainWindow.on_main_zscan_direction_changed(self, *args)

    def _persist_main_zscan_config_from_ui(self):
        SimMainWindow._persist_main_zscan_config_from_ui(self)

    def persist_sim_app_config_from_ui(self):
        SimMainWindow.persist_sim_app_config_from_ui(self)

    def _set_zscan_inputs_enabled(self, enabled):
        SimMainWindow._set_zscan_inputs_enabled(self, enabled)

    def _set_zscan_formal_controls_enabled(self, enabled):
        SimMainWindow._set_zscan_formal_controls_enabled(self, enabled)

    def _run_zscan_blocking(self, *args, **kwargs):
        return SimMainWindow._run_zscan_blocking(self, *args, **kwargs)

    def on_main_zscan_run_clicked(self):
        SimMainWindow.on_main_zscan_run_clicked(self)

    def _on_zscan_status(self, event, payload):
        SimMainWindow._on_zscan_status(self, event, payload)

    def _on_zscan_move_success(self, result):
        SimMainWindow._on_zscan_move_success(self, result)

    def _on_zscan_move_error(self, message):
        SimMainWindow._on_zscan_move_error(self, message)

    def _on_zscan_move_finished(self):
        SimMainWindow._on_zscan_move_finished(self)

    def poll_sim_stage_position(self, force=False):
        SimMainWindow.poll_sim_stage_position(self, force=force)

    def setup_sim_z_position_widgets(self):
        SimMainWindow.setup_sim_z_position_widgets(self)


class _FakeSignal:
    def __init__(self):
        self._cbs = []

    def connect(self, cb):
        self._cbs.append(cb)

    def emit(self, *args):
        for cb in list(self._cbs):
            cb(*args)


class _FakeThread:
    def __init__(self, *args, **kwargs):
        self.started = _FakeSignal()
        self.start_called = False

    def start(self):
        self.start_called = True  # 故意不触发 started → 不真正跑 worker，状态转换可确定性断言

    def quit(self):
        pass

    def wait(self, *args):
        pass


class _FakeConnectWorker:
    def __init__(self, fn):
        self._fn = fn
        self.signal_success = _FakeSignal()
        self.signal_error = _FakeSignal()
        self.signal_finished = _FakeSignal()

    def moveToThread(self, thread):
        pass

    def run(self):
        try:
            self.signal_success.emit(self._fn())
        except Exception as exc:  # noqa: BLE001
            self.signal_error.emit(str(exc))
        finally:
            self.signal_finished.emit()


class MainWindowZScanModuleTests(unittest.TestCase):
    def test_formal_acquisition_mode_matrix_matches_three_state_contract(self):
        disabled = ZScanConfig(enabled=False)
        autofocus = ZScanConfig(enabled=True, select_focus_plane=True)
        stack = ZScanConfig(enabled=True, select_focus_plane=False)

        self.assertEqual(
            classify_sim_z_scan_acquisition(disabled, raw_only=False),
            "single",
        )
        self.assertEqual(
            classify_sim_z_scan_acquisition(disabled, raw_only=True),
            "single",
        )
        self.assertEqual(
            classify_sim_z_scan_acquisition(autofocus, raw_only=False),
            "autofocus",
        )
        self.assertEqual(
            classify_sim_z_scan_acquisition(autofocus, raw_only=True),
            "autofocus",
        )
        self.assertEqual(
            classify_sim_z_scan_acquisition(stack, raw_only=True),
            "z_stack",
        )
        self.assertEqual(
            classify_sim_z_scan_acquisition(stack, raw_only=False),
            "blocked_z_stack",
        )

    def test_formal_acquisition_interlock_disables_and_restores_every_zscan_control(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            control_names = (
                "cmb_main_zscan_direction",
                "spb_main_zscan_step_nm",
                "spb_main_zscan_num_steps",
                "cmb_main_zscan_exposure",
                "chk_main_zscan_enabled",
                "chk_main_zscan_return",
                "chk_main_zscan_capture",
                "btn_main_zscan_run",
            )

            host._set_zscan_formal_controls_enabled(False)
            self.assertTrue(all(not getattr(host.ui, name).isEnabled() for name in control_names))

            host._set_zscan_formal_controls_enabled(True)
            self.assertTrue(all(getattr(host.ui, name).isEnabled() for name in control_names))
        finally:
            host.close()

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        load_windows_gui_fonts()

    # ---- UI 结构 ----
    def test_module_controls_exist_with_expected_options(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            ui = host.ui
            self.assertIsNotNone(getattr(ui, "grp_zscan", None))
            for name in (
                "cmb_main_zscan_direction",
                "spb_main_zscan_step_nm",
                "spb_main_zscan_num_steps",
                "cmb_main_zscan_exposure",
                "chk_main_zscan_enabled",
                "chk_main_zscan_return",
                "chk_main_zscan_capture",
                "btn_main_zscan_run",
                "lbl_main_zscan_status",
            ):
                self.assertTrue(hasattr(ui, name), name)
            directions = [ui.cmb_main_zscan_direction.itemData(i) for i in range(ui.cmb_main_zscan_direction.count())]
            direction_texts = [ui.cmb_main_zscan_direction.itemText(i) for i in range(ui.cmb_main_zscan_direction.count())]
            self.assertEqual(directions, ["positive_z", "negative_z", "center", "center_down"])
            self.assertEqual(direction_texts, ["Up", "Down", "Center(Up)", "Center(Down)"])
            exposures = [ui.cmb_main_zscan_exposure.itemData(i) for i in range(ui.cmb_main_zscan_exposure.count())]
            self.assertEqual(exposures, [int(ms) for ms in Z_SCAN_EXPOSURE_PRESETS_MS])
            exposure_texts = [ui.cmb_main_zscan_exposure.itemText(i) for i in range(ui.cmb_main_zscan_exposure.count())]
            self.assertEqual(exposure_texts, [str(int(ms)) for ms in Z_SCAN_EXPOSURE_PRESETS_MS])
            self.assertEqual(ui.spb_main_zscan_step_nm.suffix(), "")
            self.assertEqual(ui.chk_main_zscan_return.text(), "Return")
            self.assertTrue(ui.chk_main_zscan_return.isChecked())
            self.assertIn("raw Z-stack", ui.chk_main_zscan_return.toolTip())
            self.assertIn("best-focus layer", ui.chk_main_zscan_return.toolTip())
            self.assertEqual(ui.chk_main_zscan_capture.text(), "Select Focus Plane")
            self.assertEqual(ui.btn_main_zscan_run.text(), "Test Z-Scan")
            mode_tooltips = (
                ui.chk_main_zscan_enabled.toolTip(),
                ui.chk_main_zscan_capture.toolTip(),
            )
            self.assertTrue(all(mode_tooltips))
            self.assertEqual(len(set(mode_tooltips)), 1)
            for tooltip in mode_tooltips:
                self.assertIn("Off: formal acquisition captures one SIM9 at the current Z.", tooltip)
                self.assertIn("On + Select Focus Plane:", tooltip)
                self.assertIn("SML focus scan", tooltip)
                self.assertIn("On + Select Focus Plane cleared:", tooltip)
                self.assertIn("one SIM9 per layer", tooltip)
                self.assertIn("records SDK Z position readback before, during and after every move", tooltip)
                self.assertIn("immediately after a successful SDK return, with no intentional delay", tooltip)
                self.assertIn("one reading within +/-10 nm immediately permits the next move", tooltip)
                self.assertIn("target 1 ms period", tooltip)
                self.assertIn("2000 ms timeout stops the scan", tooltip)
                self.assertIn("No continuous stability confirmation or observation", tooltip)
                self.assertIn("ignores Enable and Select Focus Plane", tooltip)
                self.assertNotIn("routing will be added separately", tooltip)
                self.assertNotIn("reserved", tooltip)
            self.assertIn("No camera capture, SLM playback or laser activation", ui.btn_main_zscan_run.toolTip())
            self.assertIn("data/test_captures/z_stability_tests", ui.btn_main_zscan_run.toolTip())

            panel_layout = ui.grp_zscan.layout()
            self.assertIs(panel_layout, ui.verticalLayout_zscan)
            top_row = ui.horizontalLayout_simZStatus
            self.assertIs(panel_layout.itemAt(0).layout(), top_row)
            self.assertIs(top_row.itemAt(0).widget(), ui.chk_main_zscan_enabled)
            self.assertEqual(top_row.stretch(1), 1)
            self.assertIs(top_row.itemAt(2).widget(), ui.lbl_z_position_label)
            self.assertIs(top_row.itemAt(3).widget(), ui.lbl_z_position_value)

            layout_widget = ui.cmb_main_zscan_direction.parentWidget()
            self.assertIs(layout_widget.parentWidget(), ui.grp_zscan)
            self.assertIs(panel_layout.itemAt(1).widget(), layout_widget)
            grid = layout_widget.layout()
            self.assertIs(grid, ui.gridLayout_zscan)
            self.assertEqual(grid.columnCount(), 4)
            self.assertEqual(grid.rowCount(), 2)

            actions = ui.hbox_zscan_run
            self.assertIs(panel_layout.itemAt(2).layout(), actions)
            self.assertIs(actions.itemAt(0).widget(), ui.chk_main_zscan_return)
            self.assertIs(actions.itemAt(1).widget(), ui.chk_main_zscan_capture)
            self.assertEqual(actions.stretch(2), 1)
            self.assertIs(actions.itemAt(3).widget(), ui.btn_main_zscan_run)
            self.assertGreaterEqual(ui.btn_main_zscan_run.minimumWidth(), 88)
            self.assertIs(panel_layout.itemAt(3).widget(), ui.lbl_main_zscan_status)
            self.assertTrue(ui.lbl_main_zscan_status.wordWrap())

            ui.tabWidget_simConfiguration.setCurrentWidget(ui.tab_sim_zscan)
            host.show()
            self.app.processEvents()
            for label in (ui.lbl_z_position_label, ui.lbl_z_position_value):
                self.assertTrue(ui.grp_zscan.rect().contains(label.geometry()))
                self.assertLess(label.geometry().bottom(), layout_widget.geometry().top())
            self.assertLess(ui.chk_main_zscan_enabled.geometry().right(), ui.lbl_z_position_label.x())
            self.assertLess(ui.lbl_z_position_label.geometry().right(), ui.lbl_z_position_value.x())
            self.assertEqual(ui.lbl_z_position_label.text(), "Z:")
            self.assertEqual(ui.lbl_z_position_value.text(), "-- um")

            fields = (
                (ui.cmb_main_zscan_direction, "Direction"),
                (ui.spb_main_zscan_step_nm, "Step (nm)"),
                (ui.spb_main_zscan_num_steps, "Layers"),
                (ui.cmb_main_zscan_exposure, "Exposure (ms)"),
            )
            for col, (control, expected_text) in enumerate(fields):
                self.assertIs(grid.itemAtPosition(1, col).widget(), control)
                label_above = grid.itemAtPosition(0, col).widget()
                self.assertIsInstance(label_above, QtWidgets.QLabel)
                self.assertEqual(label_above.text(), expected_text)
                self.assertTrue(label_above.alignment() & Qt.AlignLeft)
                self.assertGreaterEqual(
                    label_above.contentsRect().width(),
                    label_above.fontMetrics().horizontalAdvance(expected_text),
                )

            self.assertEqual(ui.spb_main_zscan_num_steps.minimum(), 2)
            self.assertEqual(ui.spb_main_zscan_num_steps.maximum(), 1001)
            self.assertLess(ui.chk_main_zscan_return.geometry().right(), ui.chk_main_zscan_capture.x())
            self.assertLess(ui.chk_main_zscan_capture.geometry().right(), ui.btn_main_zscan_run.x())
            self.assertLess(ui.btn_main_zscan_run.geometry().bottom(), ui.lbl_main_zscan_status.y())
        finally:
            host.close()

    def test_zscan_module_is_in_the_third_tab(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            ui = host.ui
            self.assertIs(ui.grp_zscan.parentWidget(), ui.tab_sim_zscan)
            self.assertIs(ui.tabWidget_simConfiguration.widget(2), ui.tab_sim_zscan)
        finally:
            host.close()

    def test_module_idempotent(self):
        host = _ZScanHost()
        try:
            host.on_main_zscan_run_clicked = mock.Mock()
            host.setup_sim_zscan_module()
            first = host.ui.grp_zscan
            host.setup_sim_zscan_module()  # 二次调用应直接返回，不重建
            self.assertIs(host.ui.grp_zscan, first)
            host.ui.btn_main_zscan_run.click()
            host.on_main_zscan_run_clicked.assert_called_once_with()
        finally:
            host.close()

    def test_zscan_four_column_grid_expands_within_the_panel(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host.ui.tabWidget_simConfiguration.setCurrentWidget(host.ui.tab_sim_zscan)
            host.show()
            self.app.processEvents()
            layout_widget = host.ui.cmb_main_zscan_direction.parentWidget()
            self.assertIs(layout_widget.parentWidget(), host.ui.grp_zscan)
            original_width = layout_widget.width()
            host.resize(host.width() + 160, host.height())
            self.app.processEvents()
            self.assertGreater(layout_widget.width(), original_width)
            self.assertTrue(host.ui.grp_zscan.rect().contains(layout_widget.geometry()))
        finally:
            host.close()

    # ---- 配置初值 / 回写 ----
    def test_init_fills_controls_from_config(self):
        z_scan = ZScanConfig(
            direction="negative_z", step_um=0.3, num_steps=7, exposure_preset_ms=14, enabled=False,
        )
        z_scan.select_focus_plane = False
        z_scan.return_to_initial_z = True
        cfg = AppConfig(z_scan=z_scan)
        host = _ZScanHost(app_config=cfg)
        try:
            host.setup_sim_zscan_module()  # 末尾调 _init_zscan_module_from_config
            ui = host.ui
            self.assertEqual(ui.cmb_main_zscan_direction.currentData(), "negative_z")
            self.assertAlmostEqual(ui.spb_main_zscan_step_nm.value(), 300.0)
            self.assertEqual(ui.spb_main_zscan_num_steps.value(), 8)
            self.assertEqual(ui.cmb_main_zscan_exposure.currentData(), 14)
            self.assertFalse(ui.chk_main_zscan_enabled.isChecked())
            self.assertTrue(ui.chk_main_zscan_return.isChecked())
            self.assertFalse(ui.chk_main_zscan_capture.isChecked())
        finally:
            host.close()

    def test_maximum_move_count_round_trips_as_1001_layers_without_clamping(self):
        host = _ZScanHost(app_config=AppConfig(z_scan=ZScanConfig(num_steps=1000)))
        try:
            host.setup_sim_zscan_module()
            self.assertEqual(host.ui.spb_main_zscan_num_steps.value(), 1001)

            host._persist_main_zscan_config_from_ui()

            self.assertEqual(host.sim_app_config.z_scan.num_steps, 1000)
        finally:
            host.close()

    def test_init_fills_32_bit_extreme_num_steps_without_overflow(self):
        # QSpinBox.setValue 只收 32 位有符号整数：num_steps + 1 超出时 PyQt 会抛 OverflowError（在 Qt 夹到
        # 控件范围之前），所以回填前要先夹到刚设好的控件范围。
        for direction, expected_range, expected_value in (
            ("positive_z", (2, 1001), 1001),
            ("center", (1, 500), 500),
        ):
            for num_steps in (2_147_483_647, 2_147_483_646):
                with self.subTest(direction=direction, num_steps=num_steps):
                    z_scan = ZScanConfig(direction=direction, num_steps=num_steps)
                    host = _ZScanHost(app_config=AppConfig(z_scan=z_scan))
                    try:
                        host.setup_sim_zscan_module()
                        layers = host.ui.spb_main_zscan_num_steps
                        self.assertEqual((layers.minimum(), layers.maximum()), expected_range)
                        self.assertEqual(layers.value(), expected_value)
                    finally:
                        host.close()

    def test_init_fills_32_bit_minimum_num_steps_without_overflow(self):
        z_scan = ZScanConfig(direction="positive_z", num_steps=-2_147_483_648)
        host = _ZScanHost(app_config=AppConfig(z_scan=z_scan))
        try:
            host.setup_sim_zscan_module()
            self.assertEqual(host.ui.spb_main_zscan_num_steps.value(), 2)
        finally:
            host.close()

    def test_center_init_displays_single_side_layers_and_center_range(self):
        z_scan = ZScanConfig(direction="center", num_steps=10)
        host = _ZScanHost(app_config=AppConfig(z_scan=z_scan))
        try:
            host.setup_sim_zscan_module()

            layers = host.ui.spb_main_zscan_num_steps
            self.assertEqual(host.ui.cmb_main_zscan_direction.currentData(), "center")
            self.assertEqual((layers.minimum(), layers.maximum()), (1, 500))
            self.assertEqual(layers.value(), 5)
        finally:
            host.close()

    def test_direction_change_updates_layers_range_and_clamps_before_persisting(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            layers = host.ui.spb_main_zscan_num_steps

            with patch_window_global("save_app_config"):
                layers.setValue(1001)
                host.ui.cmb_main_zscan_direction.setCurrentIndex(
                    host.ui.cmb_main_zscan_direction.findData("center")
                )
                self.assertEqual((layers.minimum(), layers.maximum()), (1, 500))
                self.assertEqual(layers.value(), 500)
                self.assertEqual(host.sim_app_config.z_scan.direction, "center")
                self.assertEqual(host.sim_app_config.z_scan.num_steps, 1000)

                layers.setValue(1)
                host.ui.cmb_main_zscan_direction.setCurrentIndex(
                    host.ui.cmb_main_zscan_direction.findData("positive_z")
                )
                self.assertEqual((layers.minimum(), layers.maximum()), (2, 1001))
                self.assertEqual(layers.value(), 2)
                self.assertEqual(host.sim_app_config.z_scan.num_steps, 1)
        finally:
            host.close()

    def test_center_layers_persist_as_twice_the_single_side_count(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            with patch_window_global("save_app_config"):
                host.ui.cmb_main_zscan_direction.setCurrentIndex(
                    host.ui.cmb_main_zscan_direction.findData("center")
                )
                host.ui.spb_main_zscan_num_steps.setValue(7)

            self.assertEqual(host.sim_app_config.z_scan.direction, "center")
            self.assertEqual(host.sim_app_config.z_scan.num_steps, 14)
        finally:
            host.close()

    def test_both_center_directions_initialize_and_round_trip_boundary_layers(self):
        for direction in ("center", "center_down"):
            for single_side_layers in (1, 7, 500):
                with self.subTest(direction=direction, layers=single_side_layers):
                    host = _ZScanHost(app_config=AppConfig(z_scan=ZScanConfig(
                        direction=direction, num_steps=2 * single_side_layers,
                        return_to_initial_z=False, enabled=True, select_focus_plane=False,
                    )))
                    try:
                        host.setup_sim_zscan_module()
                        layers = host.ui.spb_main_zscan_num_steps
                        self.assertEqual(host.ui.cmb_main_zscan_direction.currentData(), direction)
                        self.assertEqual((layers.minimum(), layers.maximum()), (1, 500))
                        self.assertEqual(layers.value(), single_side_layers)

                        host.on_main_zscan_setting_changed()
                        loaded = load_app_config(host.sim_app_config.config_path)
                        self.assertEqual(loaded.z_scan.direction, direction)
                        self.assertEqual(loaded.z_scan.num_steps, 2 * single_side_layers)
                        self.assertEqual(loaded.config_version, CURRENT_CONFIG_VERSION)
                        self.assertFalse(loaded.z_scan.return_to_initial_z)
                        self.assertTrue(loaded.z_scan.enabled)
                        self.assertFalse(loaded.z_scan.select_focus_plane)

                        payload = {"sim_control": app_config_to_dict(loaded)}
                        apply_sim_payload_to_host(host, payload)
                        self.assertEqual(host.ui.cmb_main_zscan_direction.currentData(), direction)
                        self.assertEqual(layers.value(), single_side_layers)
                        self.assertFalse(host.ui.chk_main_zscan_return.isChecked())
                    finally:
                        host.close()

    def test_center_direction_switch_preserves_single_side_layers_and_return(self):
        host = _ZScanHost(app_config=AppConfig(z_scan=ZScanConfig(direction="center", num_steps=14)))
        try:
            host.setup_sim_zscan_module()
            for direction in ("center_down", "center", "center_down"):
                host.ui.cmb_main_zscan_direction.setCurrentIndex(
                    host.ui.cmb_main_zscan_direction.findData(direction)
                )
                self.assertEqual(host.ui.spb_main_zscan_num_steps.value(), 7)
                self.assertEqual(host.sim_app_config.z_scan.direction, direction)
                self.assertEqual(host.sim_app_config.z_scan.num_steps, 14)
                self.assertTrue(host.ui.chk_main_zscan_return.isChecked())
                host._set_zscan_formal_controls_enabled(False)
                self.assertFalse(host.ui.cmb_main_zscan_direction.isEnabled())
                self.assertFalse(host.ui.chk_main_zscan_return.isEnabled())
                host._set_zscan_formal_controls_enabled(True)
                self.assertTrue(host.ui.cmb_main_zscan_direction.isEnabled())
                self.assertTrue(host.ui.chk_main_zscan_return.isEnabled())
        finally:
            host.close()

    def test_direction_changes_and_save_load_preserve_custom_stability(self):
        from sim_control.z_stability import ZStabilitySettings

        settings = ZStabilitySettings(
            position_tolerance_um=0.03,
            stability_band_um=0.01,
            stable_duration_ms=250.0,
            poll_interval_ms=5.0,
            timeout_ms=3500.0,
        )
        host = _ZScanHost(app_config=AppConfig(z_scan=ZScanConfig(
            direction="center", num_steps=14, stability=settings,
        )))
        try:
            host.setup_sim_zscan_module()
            for direction in ("center_down", "negative_z", "positive_z", "center"):
                with self.subTest(direction=direction):
                    host.ui.cmb_main_zscan_direction.setCurrentIndex(
                        host.ui.cmb_main_zscan_direction.findData(direction)
                    )
                    self.assertIs(host.sim_app_config.z_scan.stability, settings)
                    loaded = load_app_config(host.sim_app_config.config_path)
                    self.assertEqual(loaded.z_scan.stability, settings)
                    self.assertEqual(loaded.z_scan.direction, direction)

            payload = {"sim_control": app_config_to_dict(loaded)}
            apply_sim_payload_to_host(host, payload)
            self.assertEqual(host.sim_app_config.z_scan.stability, settings)
        finally:
            host.close()

    def test_center_down_switch_clamps_only_when_entering_different_layers_semantics(self):
        host = _ZScanHost(app_config=AppConfig(z_scan=ZScanConfig(num_steps=1000)))
        try:
            host.setup_sim_zscan_module()
            direction = host.ui.cmb_main_zscan_direction
            layers = host.ui.spb_main_zscan_num_steps
            direction.setCurrentIndex(direction.findData("center_down"))
            self.assertEqual((layers.minimum(), layers.maximum(), layers.value()), (1, 500, 500))
            self.assertEqual(host.sim_app_config.z_scan.num_steps, 1000)
            layers.setValue(1)
            direction.setCurrentIndex(direction.findData("negative_z"))
            self.assertEqual((layers.minimum(), layers.maximum(), layers.value()), (2, 1001, 2))
            self.assertEqual(host.sim_app_config.z_scan.num_steps, 1)
        finally:
            host.close()

    def test_center_direction_tooltip_and_control_text_fit_four_column_grid(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host.ui.tabWidget_simConfiguration.setCurrentWidget(host.ui.tab_sim_zscan)
            host.show()
            self.app.processEvents()
            combo = host.ui.cmb_main_zscan_direction
            for token in ("Center(Up)", "Center(Down)", "2N+1", "z0-N", "z0+N"):
                self.assertIn(token, combo.toolTip())
            self.assertGreaterEqual(
                combo_text_width(combo), combo.fontMetrics().horizontalAdvance("Center(Down)"),
            )
            controls = (combo, host.ui.spb_main_zscan_step_nm,
                        host.ui.spb_main_zscan_num_steps, host.ui.cmb_main_zscan_exposure)
            for left, right in zip(controls, controls[1:]):
                self.assertFalse(left.geometry().intersects(right.geometry()))
            container = combo.parentWidget()
            panel = host.ui.grp_zscan
            self.assertTrue(panel.rect().contains(container.geometry()))
            for control in controls:
                self.assertTrue(container.rect().contains(control.geometry()), control.objectName())
            for control in (
                host.ui.chk_main_zscan_return, host.ui.chk_main_zscan_capture, host.ui.btn_main_zscan_run,
            ):
                self.assertTrue(panel.rect().contains(control.geometry()), control.objectName())
        finally:
            host.close()

    def test_blocksignals_during_init_does_not_trigger_writeback(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host.setting_changed_calls = 0
            z_scan = ZScanConfig(
                direction="negative_z", step_um=0.9, num_steps=3, exposure_preset_ms=20, enabled=False,
            )
            z_scan.select_focus_plane = False
            z_scan.return_to_initial_z = True
            host.sim_app_config = AppConfig(z_scan=z_scan)
            host._init_zscan_module_from_config()
            self.assertEqual(host.setting_changed_calls, 0)
            # 控件确已被填充为新值（证明 _init 真改了控件，只是没触发回写）。
            self.assertEqual(host.ui.spb_main_zscan_num_steps.value(), 4)
            self.assertTrue(host.ui.chk_main_zscan_return.isChecked())
            self.assertFalse(host.ui.chk_main_zscan_capture.isChecked())
        finally:
            host.close()

    def test_init_restores_each_widgets_existing_blocksignals_state(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            already_blocked = host.ui.chk_main_zscan_return
            initially_unblocked = host.ui.chk_main_zscan_capture
            already_blocked.blockSignals(True)
            self.assertTrue(already_blocked.signalsBlocked())
            self.assertFalse(initially_unblocked.signalsBlocked())

            host._init_zscan_module_from_config()

            self.assertTrue(already_blocked.signalsBlocked())
            self.assertFalse(initially_unblocked.signalsBlocked())
        finally:
            host.ui.chk_main_zscan_return.blockSignals(False)
            host.close()

    def test_setting_change_writes_back_to_config_and_saves(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host.sim_app_config.z_scan.start_um = 1234.5
            with patch_window_global("save_app_config") as save_mock:
                host.ui.cmb_main_zscan_direction.setCurrentIndex(
                    host.ui.cmb_main_zscan_direction.findData("negative_z")
                )
                host.ui.spb_main_zscan_step_nm.setValue(500.0)
                host.ui.spb_main_zscan_num_steps.setValue(4)
                host.ui.cmb_main_zscan_exposure.setCurrentIndex(
                    host.ui.cmb_main_zscan_exposure.findData(20)
                )
                host.ui.chk_main_zscan_enabled.setChecked(True)
                host.ui.chk_main_zscan_return.setChecked(False)
                host.ui.chk_main_zscan_capture.setChecked(False)
            cfg = host.sim_app_config.z_scan
            self.assertEqual(cfg.direction, "negative_z")
            self.assertAlmostEqual(cfg.step_um, 0.5)
            self.assertEqual(cfg.num_steps, 3)
            self.assertEqual(cfg.exposure_preset_ms, 20)
            self.assertTrue(cfg.enabled)
            self.assertFalse(cfg.return_to_initial_z)
            self.assertFalse(cfg.select_focus_plane)
            self.assertIsNone(cfg.start_um)
            self.assertTrue(save_mock.called)
        finally:
            host.close()

    def test_save_config_defensively_persists_layers_and_focus_selection(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host.ui.spb_main_zscan_num_steps.blockSignals(True)
            host.ui.chk_main_zscan_capture.blockSignals(True)
            try:
                host.ui.spb_main_zscan_num_steps.setValue(6)
                host.ui.chk_main_zscan_capture.setChecked(False)
            finally:
                host.ui.spb_main_zscan_num_steps.blockSignals(False)
                host.ui.chk_main_zscan_capture.blockSignals(False)

            with patch_window_global("save_app_config") as save_mock:
                host.persist_sim_app_config_from_ui()

            self.assertEqual(host.sim_app_config.z_scan.num_steps, 5)
            self.assertFalse(host.sim_app_config.z_scan.select_focus_plane)
            save_mock.assert_called_once()
        finally:
            host.close()

    def test_load_payload_refills_layers_and_focus_selection(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            z_scan = ZScanConfig(num_steps=2)
            z_scan.select_focus_plane = False
            loaded = AppConfig(z_scan=z_scan)
            payload = {"sim_control": app_config_to_dict(loaded)}

            with patch_window_global("save_app_config"):
                apply_sim_payload_to_host(host, payload)

            self.assertEqual(host.ui.spb_main_zscan_num_steps.value(), 3)
            self.assertFalse(host.ui.chk_main_zscan_capture.isChecked())
            self.assertFalse(host.sim_app_config.z_scan.select_focus_plane)
        finally:
            host.close()

    def test_setting_change_suppressed_while_loading(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host._loading_configure_settings = True
            with patch_window_global("save_app_config") as save_mock:
                host.ui.spb_main_zscan_num_steps.setValue(9)
                self.assertFalse(save_mock.called)  # 加载期不回写
        finally:
            host.close()

    # ---- 运行分派（无 Qt 依赖的薄方法）----
    def test_run_blocking_uses_position_test_and_writer_for_both_focus_settings(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            stage = SimpleNamespace(is_connected=True)
            cfg = host.sim_app_config.z_scan
            stop_event = Event()
            status = mock.Mock()
            for selected in (False, True):
                with self.subTest(selected=selected):
                    cfg.select_focus_plane = selected
                    core_result = SimpleNamespace(as_dict=lambda: {"status": "complete", "completed_steps": 3})
                    with patch_window_global("run_z_scan_stability_test", return_value=core_result) as core, \
                            patch_window_global("ZStabilityTestWriter") as writer_class:
                        writer = writer_class.return_value
                        writer.finish.return_value = {"save_status": "saved", "output_dir": "report"}
                        result = host._run_zscan_blocking(
                            stage, cfg, stop_event, status,
                            output_dir="report", task_id="test-task", simulation_mode=True,
                        )
                    self.assertEqual(result["report"]["save_status"], "saved")
                    self.assertEqual(result["completed_steps"], 3)
                    writer.start.assert_called_once()
                    writer.finish.assert_called_once()
                    kwargs = core.call_args.kwargs
                    self.assertIs(kwargs["stage_adapter"], stage)
                    self.assertIsNot(kwargs["z_scan_config"], cfg)
                    self.assertEqual(kwargs["z_scan_config"], cfg)
                    self.assertIs(kwargs["stop_event"], stop_event)
                    self.assertIs(kwargs["on_status"], status)
                    self.assertIs(kwargs["on_record"], writer.submit_record)
                    self.assertIs(kwargs["check_health"], writer.check_health)
                    self.assertFalse(any(name in kwargs for name in ("camera_adapter", "slm_adapter", "daq_adapter")))
        finally:
            host.close()

    def test_run_blocking_snapshots_fixed_test_settings_without_overwriting_formal_settings(self):
        from sim_control.z_stability import ZStabilitySettings

        host = _ZScanHost()
        try:
            cfg = host.sim_app_config.z_scan
            cfg.stability = ZStabilitySettings(
                position_tolerance_um=0.05, stable_duration_ms=100.0, poll_interval_ms=10.0,
            )
            core_result = SimpleNamespace(as_dict=lambda: {"status": "complete"})
            with patch_window_global("run_z_scan_stability_test", return_value=core_result) as core, \
                    patch_window_global("ZStabilityTestWriter") as writer_class:
                host._run_zscan_blocking(
                    SimpleNamespace(), cfg, Event(), mock.Mock(),
                    output_dir="report", task_id="fixed-test", simulation_mode=True,
                )
            snapshot = core.call_args.kwargs["z_scan_config"]
            metadata = writer_class.call_args.args[1]
            self.assertIsNot(snapshot, cfg)
            self.assertEqual(snapshot.stability, cfg.stability)
            self.assertEqual(metadata["z_scan"]["stability"], metadata["requested_stability"])
            self.assertEqual(metadata["effective_position_check"], {
                "mode": "single_read_after_return",
                "position_tolerance_um": 0.01,
                "first_query_delay_ms": 0.0,
                "poll_interval_ms": 1.0,
                "timeout_ms": 2000.0,
                "timeout_action": "stop",
                "observation_enabled": False,
            })
            terminal = writer_class.return_value.finish.call_args.args[0]
            self.assertEqual(terminal["effective_position_check"], metadata["effective_position_check"])
            self.assertEqual(terminal["requested_stability"], metadata["requested_stability"])
            self.assertNotIn("effective_stability", metadata)
            self.assertEqual(metadata["requested_stability"]["position_tolerance_um"], 0.05)
            self.assertEqual(cfg.stability.position_tolerance_um, 0.05)
            self.assertEqual(cfg.stability.stable_duration_ms, 100.0)
        finally:
            host.close()

    def test_report_start_failure_blocks_the_core_and_report_finish_failure_is_visible(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            stage = SimpleNamespace(is_connected=True)
            cfg = host.sim_app_config.z_scan
            with patch_window_global("run_z_scan_stability_test") as core, \
                    patch_window_global("ZStabilityTestWriter") as writer_class:
                writer_class.return_value.start.side_effect = OSError("report directory unavailable")
                with self.assertRaisesRegex(OSError, "unavailable"):
                    host._run_zscan_blocking(
                        stage, cfg, Event(), mock.Mock(),
                        output_dir="report", task_id="test-task", simulation_mode=True,
                    )
                core.assert_not_called()
                writer_class.return_value.start.side_effect = None
                writer_class.return_value.finish.side_effect = OSError("disk full")
                core.return_value.as_dict.return_value = {
                    "status": "complete", "completed_steps": 3, "failed_steps": 1,
                }
                result = host._run_zscan_blocking(
                    stage, cfg, Event(), mock.Mock(),
                    output_dir="report", task_id="test-task", simulation_mode=True,
                )
            host._on_zscan_move_success(result)
            self.assertIn("save failed", host.ui.lbl_main_zscan_status.text())
            self.assertIn("disk full", host.ui.lbl_main_zscan_status.toolTip())
            self.assertNotIn("Report saved", host.ui.lbl_main_zscan_status.toolTip())
        finally:
            host.close()

    def test_run_click_blocks_other_workers_and_failed_light_shutdown(self):
        for busy_attr in ("_daq_test_thread", "_slm_connect_thread", "_cam_connect_thread"):
            with self.subTest(worker=busy_attr):
                host = _ZScanHost()
                try:
                    host.setup_sim_zscan_module()
                    setattr(host, busy_attr, object())
                    with mock.patch.object(QtWidgets.QMessageBox, "information"):
                        host.on_main_zscan_run_clicked()
                    host.stop_immediate_live_mode.assert_not_called()
                    host.ensure_sim_runtime.assert_not_called()
                    self.assertIsNone(host._zscan_move_thread)
                finally:
                    host.close()
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host._immediate_live_active_or_pending.return_value = True
            with mock.patch.object(QtWidgets.QMessageBox, "warning") as warning:
                host.on_main_zscan_run_clicked()
            warning.assert_called_once()
            host.ensure_sim_runtime.assert_not_called()
            self.assertIsNone(host._zscan_move_thread)
        finally:
            host.close()

    def test_preview_must_stop_before_starting_a_test(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host.sim_preview_active = True
            host.stop_sim_preview.return_value = False
            with mock.patch.object(QtWidgets.QMessageBox, "warning"):
                host.on_main_zscan_run_clicked()
            host.stop_sim_preview.assert_called_once_with(wait=True)
            host.ensure_sim_runtime.assert_not_called()
            self.assertIsNone(host._zscan_move_thread)
        finally:
            host.close()

    def test_position_test_blocks_camera_slm_preview_and_daq_entrypoints(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host._zscan_move_in_progress = True
            host.sim_acquisition_controller = mock.Mock()
            with mock.patch.object(QtWidgets.QMessageBox, "information"):
                SimMainWindow.on_main_daq_test_clicked(host)
            self.assertFalse(SimMainWindow.start_sim_preview(host))
            SimMainWindow._activate_immediate_now(host, 1, 488)
            SimMainWindow.on_immediate_ro_changed(host)
            SimMainWindow.toggle_sim_slm_connection(host)
            SimMainWindow.btn_sCMOS_connection_function(host)
            host.ensure_sim_runtime.assert_not_called()
            self.assertEqual(host.sim_acquisition_controller.mock_calls, [])
        finally:
            host.close()

    # ---- 运行按钮：互斥 / 取消 / 进入运行态 ----
    def test_run_click_blocked_during_acquisition(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host.sim_acquisition_in_progress = True
            with mock.patch.object(QtWidgets.QMessageBox, "information") as info_mock:
                host.on_main_zscan_run_clicked()
            self.assertTrue(info_mock.called)
            self.assertFalse(getattr(host, "_zscan_move_in_progress"))
            self.assertIsNone(getattr(host, "_zscan_move_thread"))
        finally:
            host.close()

    def test_run_click_cancels_active_worker(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host._zscan_move_thread = object()
            stop_event = Event()
            host._zscan_move_stop_event = stop_event
            host.on_main_zscan_run_clicked()
            self.assertTrue(stop_event.is_set())
            self.assertFalse(host.ui.btn_main_zscan_run.isEnabled())
        finally:
            host.close()

    def test_run_click_enters_running_state_and_starts_thread(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host.ui.edit_main_savePath_folder.setText(str(PROJECT_ROOT / "data" / "sim_9frames"))
            # Select Focus Plane is ON by default but no camera/SLM is connected.
            host.sim_acquisition_controller = SimpleNamespace(
                stage_adapter=SimpleNamespace(is_connected=True),
                connect_stage=mock.Mock(),
            )
            with patch_window_global("QThread", _FakeThread), \
                    patch_window_global("_ConnectWorker", _FakeConnectWorker):
                host.on_main_zscan_run_clicked()
            self.assertTrue(host._zscan_move_in_progress)
            self.assertEqual(host.ui.btn_main_zscan_run.text(), "Cancel")
            self.assertFalse(host.ui.cmb_main_zscan_direction.isEnabled())
            self.assertFalse(host.ui.btn_main_daq_test.isEnabled())
            self.assertTrue(host._zscan_move_thread.start_called)
            host.sim_acquisition_controller.connect_stage.assert_not_called()
            host.apply_connected_sim_camera_config.assert_not_called()
            with mock.patch.object(host, "_run_zscan_blocking") as run:
                host._zscan_move_worker._fn()
            cfg_snapshot = run.call_args.args[1]
            self.assertIsNot(cfg_snapshot, host.sim_app_config.z_scan)
            self.assertEqual(cfg_snapshot.direction, host.sim_app_config.z_scan.direction)
            self.assertEqual(cfg_snapshot.num_steps, host.sim_app_config.z_scan.num_steps)
            self.assertIsNone(cfg_snapshot.start_um)
            self.assertEqual(
                run.call_args.kwargs["output_dir"].parent,
                PROJECT_ROOT / "data" / "test_captures" / "z_stability_tests",
            )
        finally:
            host.close()

    def test_finished_slot_resets_state(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host._zscan_move_thread = _FakeThread()
            host._zscan_move_worker = object()
            host._zscan_move_stop_event = Event()
            host._zscan_move_in_progress = True
            host.sim_acquisition_controller = SimpleNamespace(
                get_stage_position_um=mock.Mock(return_value=3.0),
            )
            host.setup_sim_z_position_widgets()
            host._on_zscan_move_finished()
            self.assertFalse(host._zscan_move_in_progress)
            self.assertIsNone(host._zscan_move_thread)
            self.assertTrue(host.ui.btn_main_zscan_run.isEnabled())
            self.assertEqual(host.ui.btn_main_zscan_run.text(), "Test Z-Scan")
            self.assertTrue(host.ui.cmb_main_zscan_direction.isEnabled())
        finally:
            host.close()

    def test_return_status_events_update_the_zscan_status_label(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()

            host._on_zscan_status("z_scan_return_starting", {"target_z_um": 12.5})
            self.assertIn("Returning to initial Z", host.ui.lbl_main_zscan_status.text())

            host._on_zscan_status("z_scan_returned", {"final_z_um": 12.49})
            self.assertIn("Returned to initial Z", host.ui.lbl_main_zscan_status.text())
            self.assertIn("12.49", host.ui.lbl_main_zscan_status.text())

            host._on_zscan_status("z_scan_return_failed", {"error": "stage timeout"})
            self.assertIn("Return failed", host.ui.lbl_main_zscan_status.text())
            self.assertIn("stage timeout", host.ui.lbl_main_zscan_status.text())
        finally:
            host.close()

    def test_position_progress_and_saved_result_keep_details_in_tooltip(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            for phase, label in (
                ("position_check", "到位检查"),
                ("position_passed", "到位通过"),
            ):
                with self.subTest(phase=phase):
                    host._on_zscan_status("z_stability_test_progress", {
                        "step_index": 2, "total_steps": 61, "phase": phase,
                        "error_nm": 10.0, "failed_steps": 1, "record_kind": "step",
                    })
                    self.assertIn(f"{label} 2/61 +10.0 nm; F1", host.ui.lbl_main_zscan_status.text())
                    self.assertNotIn("稳定", host.ui.lbl_main_zscan_status.text())
            host._on_zscan_status("z_stability_test_progress", {
                "step_index": 2, "total_steps": 61, "phase": "waiting_for_sdk",
                "error_nm": None, "failed_steps": 1, "record_kind": "step",
            })
            self.assertIn("Wait SDK 2/61", host.ui.lbl_main_zscan_status.text())
            host._on_zscan_move_success({
                "status": "complete", "completed_steps": 61, "failed_steps": 2,
                "return_outcome": {"requested": True, "attempted": True, "succeeded": False, "error": "timeout"},
                "report": {"save_status": "saved", "output_dir": "reports/test"},
            })
            self.assertIn("2 failed", host.ui.lbl_main_zscan_status.text())
            self.assertIn("Return failed", host.ui.lbl_main_zscan_status.text())
            self.assertIn("Return failed", host.ui.lbl_main_zscan_status.toolTip())
            self.assertIn("reports/test", host.ui.lbl_main_zscan_status.toolTip())
            self.assertTrue(host.ui.lbl_main_zscan_status.text().startswith("Return failed;"))
            host._on_zscan_move_success({
                "status": "cancelled", "completed_steps": 0, "failed_steps": 0,
                "return_outcome": {"requested": True, "attempted": False, "succeeded": False},
                "report": {"save_status": "saved", "output_dir": "reports/test"},
            })
            self.assertTrue(host.ui.lbl_main_zscan_status.text().startswith("Return not attempted;"))
            self.assertNotIn("Return failed", host.ui.lbl_main_zscan_status.toolTip())
        finally:
            host.close()

    def test_close_waits_for_test_return_and_report_before_hardware_shutdown(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host._zscan_move_thread = _FakeThread()
            host._zscan_move_in_progress = True
            host._zscan_move_stop_event = Event()
            close_event = mock.Mock()
            SimMainWindow.closeEvent(host, close_event)
            close_event.ignore.assert_called_once()
            close_event.accept.assert_not_called()
            self.assertTrue(host._zscan_move_stop_event.is_set())
            self.assertTrue(host._zscan_close_pending)
            with mock.patch.object(QtCore.QTimer, "singleShot") as later:
                host._on_zscan_move_finished()
            self.assertFalse(host._zscan_close_pending)
            later.assert_called_once_with(0, host.close)
        finally:
            host.close()

    def test_scan_failure_keeps_primary_status_and_includes_return_warning(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host.ui.tabWidget_simConfiguration.setCurrentWidget(host.ui.tab_sim_zscan)
            host.show()
            self.app.processEvents()
            host._on_zscan_status("z_scan_return_failed", {"error": "stage timeout"})

            host._on_zscan_move_error(
                "camera failed while transferring the frame after waiting for the acquisition worker. "
                "The scan stopped before it could save the remaining image planes."
            )
            self.app.processEvents()

            status = host.ui.lbl_main_zscan_status
            self.assertIn("camera failed", status.text())
            self.assertIn("Return failed", status.text())
            self.assertIn("stage timeout", status.text())
            required_height = status.heightForWidth(status.width())
            self.assertGreater(required_height, status.fontMetrics().height())
            self.assertGreaterEqual(status.height(), required_height)
        finally:
            host.close()

    def test_move_success_reads_return_outcome_from_attribute_or_metadata(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            result_with_attribute = SimpleNamespace(
                positions_visited=(1.0, 2.0),
                return_outcome=SimpleNamespace(
                    requested=True,
                    attempted=True,
                    succeeded=True,
                    target_z_um=1.0,
                    final_z_um=1.01,
                    error="",
                ),
            )
            host._on_zscan_move_success(result_with_attribute)
            self.assertIn("moved 2 positions", host.ui.lbl_main_zscan_status.text())
            self.assertIn("returned to initial Z", host.ui.lbl_main_zscan_status.text())

            result_with_metadata = SimpleNamespace(
                best_z_um=2.0,
                metadata={
                    "z_scan": {
                        "return_outcome": {
                            "requested": True,
                            "attempted": True,
                            "succeeded": False,
                            "error": "stage timeout",
                        }
                    }
                },
            )
            host._on_zscan_move_success(result_with_metadata)
            self.assertIn("best focus z=2.00 um", host.ui.lbl_main_zscan_status.text())
            self.assertIn("return failed", host.ui.lbl_main_zscan_status.text())
            self.assertIn("stage timeout", host.ui.lbl_main_zscan_status.text())
        finally:
            host.close()

    # ---- 轮询让路 ----
    def test_poll_skips_during_zscan_move_even_when_forced(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            host.setup_sim_z_position_widgets()
            host.sim_acquisition_controller = SimpleNamespace(
                get_stage_position_um=mock.Mock(return_value=5.0),
            )
            host._zscan_move_in_progress = True
            host.ui.lbl_z_position_value.setText("-- um")
            host.poll_sim_stage_position(force=False)
            self.assertEqual(host.ui.lbl_z_position_value.text(), "-- um")
            host.poll_sim_stage_position(force=True)
            self.assertEqual(host.ui.lbl_z_position_value.text(), "-- um")
            host.sim_acquisition_controller.get_stage_position_um.assert_not_called()
        finally:
            host.close()

    def test_formal_position_reader_cache_prevents_even_forced_sdk_queries(self):
        host = _ZScanHost()
        try:
            host.setup_sim_zscan_module()
            read_position = mock.Mock(side_effect=AssertionError("GUI must not query the active SDK"))
            stage = SimpleNamespace(position_session_active=True, latest_position_um=4138.06)
            host.sim_acquisition_controller = SimpleNamespace(
                get_stage_position_um=read_position, stage_adapter=stage, is_busy=True,
            )
            host.poll_sim_stage_position(force=True)
            self.assertEqual(host.ui.lbl_z_position_value.text(), "4138.06 um")
            SimMainWindow.slot_handle_sim_z_scan_complete(host, 4137.96, [])
            self.assertEqual(host.ui.lbl_z_position_value.text(), "4137.96 um")
            for phase in ("pre_capture_check", "capture_monitor", "post_capture_check", "position_check_passed"):
                host._on_zscan_status(phase, {"position_um": 4137.86, "error_nm": 0.0, "plane_index": 2})
                self.assertEqual(host.ui.lbl_z_position_value.text(), "4137.86 um")
            read_position.assert_not_called()
        finally:
            host.close()

    def test_formal_close_requests_cancel_and_reschedules_without_shutdown(self):
        host = _ZScanHost()
        try:
            host.sim_acquisition_controller = SimpleNamespace(
                is_busy=True, stage_adapter=SimpleNamespace(position_session_active=True),
                stop=mock.Mock(), shutdown=mock.Mock(),
            )
            event = mock.Mock()
            with mock.patch.object(QtCore.QTimer, "singleShot") as later:
                SimMainWindow.closeEvent(host, event)
                SimMainWindow.closeEvent(host, event)
            self.assertEqual(event.ignore.call_count, 2)
            event.accept.assert_not_called()
            host.sim_acquisition_controller.stop.assert_called_once()
            host.sim_acquisition_controller.shutdown.assert_not_called()
            self.assertEqual(later.call_count, 1)
            self.assertEqual(later.call_args.args[0], 50)
            self.assertTrue(callable(later.call_args.args[1]))
        finally:
            host.close()

    def test_formal_report_events_show_saved_images_errors_and_finalizing(self):
        host = _ZScanHost()
        try:
            cases = [
                ("z_position_completed_batch_preserved", {"output_paths": ["F:/data/1_488_1.09_10ms_512.tif"]}, "完整 SIM9 已保留", "F:/data/1_488_1.09_10ms_512.tif"),
                ("z_position_report_failed", {"errors": ["disk full", "report incomplete"]}, "保存失败", "disk full\nreport incomplete"),
                ("z_position_report_finalizing", {"message": "Waiting for writer"}, "正在保存", "Waiting for writer"),
            ]
            for event, payload, status_text, detail in cases:
                with self.subTest(event=event):
                    SimMainWindow.slot_handle_sim_acquisition_status(host, event, payload)
                    self.assertIn(status_text, host.ui.lbl_main_zscan_status.text())
                    self.assertIn(detail, host.ui.lbl_main_zscan_status.toolTip())
        finally:
            host.close()


if __name__ == "__main__":
    unittest.main()
