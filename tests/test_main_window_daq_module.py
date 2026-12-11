"""主 GUI DAQ 页的回归测试。

复用 ``test_main_window_zscan_module`` 的 stub/host 模式：持有 SIM 面板表单（``Ui_panel_sim``）的
QWidget 宿主，把待测 ``SimMainWindow`` 方法以 ``SimMainWindow.<m>(host)`` 直接调用，外部依赖打桩。

覆盖：控件存在、8 路线位下拉从配置初始化、测试目标下拉（5 脉冲 + SIM采集 + SLM激活时序）、
页签位置、幂等、配置改值往返（写回 + 落盘 + 同步
controller + 刷新摘要）、DAQ 测试按钮的 B1 安全互锁（关 immediate-live + 暂停 preview + 结束恢复）、
与 SIM9 采集互斥。注意：用 ``_PulseTestWorker`` / ``QThread`` 的 fake 替身，断言状态转换而不真正跑硬件。
"""

import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from PyQt5 import QtCore, QtWidgets

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sim_control.config_store import app_config_to_dict  # noqa: E402
from sim_control.main_window import SimMainWindow, load_window_style  # noqa: E402
from sim_control.models import AppConfig  # noqa: E402
from sim_control.ui_sim_main_panel import Ui_panel_sim  # noqa: E402
from tests.load_save_support import apply_sim_payload_to_host  # noqa: E402
from tests.sim_main_window_support import (  # noqa: E402
    combo_text_width as _combo_text_width,
    load_windows_gui_fonts,
    patch_window_global,
    wait_for_qt_condition as _wait_for_qt_condition,
)


class _FakeSignal:
    def __init__(self):
        self._cbs = []

    def connect(self, cb):
        self._cbs.append(cb)

    def emit(self, *args):
        for cb in list(self._cbs):
            cb(*args)


class _FakeThread:
    """不真正起线程：start() 不触发 started，故 worker.run 不执行，状态转换可确定性断言。"""

    def __init__(self, *args, **kwargs):
        self.started = _FakeSignal()
        self.start_called = False

    def start(self):
        self.start_called = True

    def quit(self):
        pass

    def wait(self, *args):
        pass


class _FakePulseWorker:
    def __init__(self, fn, stop_event, parent=None):
        self._fn = fn
        self._stop_event = stop_event
        self.cancel_called = False
        self.signal_success = _FakeSignal()
        self.signal_error = _FakeSignal()
        self.signal_finished = _FakeSignal()

    def cancel(self):
        self.cancel_called = True
        self._stop_event.set()

    def moveToThread(self, thread):
        pass

    def run(self):
        try:
            self.signal_success.emit(self._fn(self._stop_event))
        except Exception as exc:  # noqa: BLE001
            self.signal_error.emit(str(exc))
        finally:
            self.signal_finished.emit()


class _DaqHost(QtWidgets.QWidget):
    """持有 SIM 面板表单的宿主；DAQ 模块方法委托给 SimMainWindow，外部依赖打桩。"""

    def __init__(self, app_config=None):
        super().__init__()
        self.ui = Ui_panel_sim()
        self.ui.setupUi(self)
        # SIM 面板表单不带样式表（正式界面的样式表挂在窗口上）；套同一份窗口样式表，字体和控件内边距
        # 与正式界面一致（搬家前宿主装的是整张微流控表单，样式表随表单一起来）。
        self.setStyleSheet(load_window_style(self.objectName()))
        self.sim_app_config = app_config if app_config is not None else AppConfig()
        # 测试隔离：配置落盘指向临时文件，避免改值触发的 save_app_config 写到真实 config。
        self.sim_app_config.config_path = str(Path(tempfile.gettempdir()) / "sim_daq_module_test_config.json")
        self.sim_acquisition_controller = None
        self.sim_acquisition_in_progress = False
        self.sim_preview_active = False
        self.sim_preview_stop_in_progress = False
        self.sim_preview_requested = False
        self.sim_camera_connected = False
        self._loading_configure_settings = False
        self.ensure_sim_runtime = mock.Mock(name="ensure_sim_runtime")
        self.stop_immediate_live_mode = mock.Mock(name="stop_immediate_live_mode")
        self.stop_sim_preview = mock.Mock(name="stop_sim_preview", return_value=True)
        self.start_sim_preview = mock.Mock(name="start_sim_preview")
        self.refresh_sim_settings_summary = mock.Mock(name="refresh_sim_settings_summary")
        self.update_sim_slm_controls = mock.Mock(name="update_sim_slm_controls")

    # --- 委托被测方法 ---
    def setup_sim_daq_module(self):
        SimMainWindow.setup_sim_daq_module(self)

    def _init_daq_module_from_config(self):
        SimMainWindow._init_daq_module_from_config(self)

    def _refresh_main_daq_test_targets(self):
        SimMainWindow._refresh_main_daq_test_targets(self)

    def _daq_test_role_for_wavelength(self, wavelength_nm):
        return SimMainWindow._daq_test_role_for_wavelength(self, wavelength_nm)

    def _select_daq_test_target_for_wavelength(self):
        SimMainWindow._select_daq_test_target_for_wavelength(self)

    def on_main_daq_setting_changed(self, *args):
        SimMainWindow.on_main_daq_setting_changed(self, *args)

    def _persist_main_daq_config_from_ui(self):
        SimMainWindow._persist_main_daq_config_from_ui(self)

    def _set_main_daq_inputs_enabled(self, enabled):
        SimMainWindow._set_main_daq_inputs_enabled(self, enabled)

    def _apply_sim_red_laser_options(self, red_laser_nm):
        # Load 回填会先按机器红光重建"按红光"的 UI 选项（纯 UI、全程 blockSignals）。
        SimMainWindow._apply_sim_red_laser_options(self, red_laser_nm)

    def on_main_daq_test_clicked(self):
        SimMainWindow.on_main_daq_test_clicked(self)

    def _on_main_daq_test_success(self, message):
        SimMainWindow._on_main_daq_test_success(self, message)

    def _on_main_daq_test_error(self, message):
        SimMainWindow._on_main_daq_test_error(self, message)

    def _on_main_daq_test_finished(self):
        SimMainWindow._on_main_daq_test_finished(self)


def _fake_controller():
    """提供 DAQ 测试需要的共享 adapter + immediate RO 索引。"""
    return types.SimpleNamespace(
        camera_adapter=mock.Mock(name="camera_adapter"),
        slm_adapter=mock.Mock(name="slm_adapter"),
        daq_adapter=mock.Mock(name="daq_adapter"),
        _immediate_ro_indices=set(),
        apply_daq_config=mock.Mock(name="apply_daq_config"),
        require_slm_repertoire=mock.Mock(name="require_slm_repertoire"),
        invalidate_slm_repertoire=mock.Mock(name="invalidate_slm_repertoire"),
    )


class MainWindowDaqModuleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        load_windows_gui_fonts()

    # ---- UI 结构 ----
    def test_module_controls_exist(self):
        host = _DaqHost()
        try:
            host.setup_sim_daq_module()
            ui = host.ui
            self.assertIsNotNone(getattr(ui, "grp_daq", None))
            for name in (
                "cmb_main_daq_device", "btn_main_daq_refresh",
                "cmb_main_daq_slm_enable", "cmb_main_daq_slm_trigger", "cmb_main_daq_slm_finish",
                "cmb_main_daq_camera_trigger", "cmb_main_daq_laser_405", "cmb_main_daq_laser_488",
                "cmb_main_daq_laser_561", "cmb_main_daq_laser_red",
                # 红光机器切换下拉（638/647）+ 标签，移入 row 0 设备行 hbox_daq_device。
                "cmb_main_red_laser", "lbl_main_red_laser",
                "cmb_main_daq_test_target", "btn_main_daq_test", "lbl_main_daq_status",
            ):
                self.assertTrue(hasattr(ui, name), name)
            self.assertTrue(host._daq_module_wired)
        finally:
            host.close()

    def test_line_combos_populated_from_config(self):
        host = _DaqHost()
        try:
            host.setup_sim_daq_module()
            ui = host.ui
            daq = host.sim_app_config.daq
            self.assertEqual(ui.cmb_main_daq_slm_enable.currentText(), daq.slm_enable_line)
            self.assertEqual(ui.cmb_main_daq_slm_trigger.currentText(), daq.slm_trigger_line)
            self.assertEqual(ui.cmb_main_daq_slm_finish.currentText(), daq.slm_finish_line)
            self.assertEqual(ui.cmb_main_daq_camera_trigger.currentText(), daq.camera_trigger_line)
            self.assertEqual(ui.cmb_main_daq_laser_405.currentText(), daq.laser_405_line)
            self.assertEqual(ui.cmb_main_daq_laser_red.currentText(), daq.laser_red_line)
            self.assertEqual(ui.cmb_main_daq_device.currentText(), daq.device_name)
        finally:
            host.close()

    def test_test_targets_built_with_expected_order(self):
        host = _DaqHost()
        try:
            host.setup_sim_daq_module()
            combo = host.ui.cmb_main_daq_test_target
            ids = [combo.itemData(i) for i in range(combo.count())]
            # "Camera Trigger + Capture" 项已删除；只剩 4 路激光 + SIM采集 + SLM激活时序。
            self.assertEqual(
                ids,
                ["laser_405_line", "laser_488_line", "laser_561_line",
                 "laser_red_line", "sim_acquisition", "slm_activation_timing"],
            )
            # 默认选中项跟随当前采集波长（_DaqHost 默认 selected_laser_nm=488 → laser_488_line）。
            self.assertEqual(combo.currentData(), "laser_488_line")
        finally:
            host.close()

    def test_default_target_follows_acquisition_wavelength(self):
        """DAQ Test 下拉默认项=当前采集波长；切波长调 _select 后强制跟随（638/647→laser_red_line）。"""
        host = _DaqHost()
        try:
            host.sim_app_config.selected_laser_nm = 561
            host.setup_sim_daq_module()
            combo = host.ui.cmb_main_daq_test_target
            self.assertEqual(combo.currentData(), "laser_561_line")
            # 切到本机红光波长，调联动方法后下拉跟随到红光激光项。
            host.sim_app_config.selected_laser_nm = host.sim_app_config.red_laser_nm
            host._select_daq_test_target_for_wavelength()
            self.assertEqual(combo.currentData(), "laser_red_line")
        finally:
            host.close()

    def test_daq_labels_and_line_names_fit_in_two_columns(self):
        host = _DaqHost()
        try:
            host.setup_sim_daq_module()
            ui = host.ui
            ui.tabWidget_simConfiguration.setCurrentWidget(ui.tab_sim_daq)
            host.show()
            self.app.processEvents()

            grid = ui.gridLayout_daq
            self.assertEqual(grid.columnCount(), 2)
            self.assertEqual([grid.columnStretch(i) for i in range(2)], [1, 1])
            for cmb_name, lbl_name in (
                ("cmb_main_daq_slm_enable", "lbl_main_daq_slm_enable"),
                ("cmb_main_daq_laser_405", "lbl_main_daq_laser_405"),
                ("cmb_main_daq_slm_trigger", "lbl_main_daq_slm_trigger"),
                ("cmb_main_daq_laser_488", "lbl_main_daq_laser_488"),
                ("cmb_main_daq_slm_finish", "lbl_main_daq_slm_finish"),
                ("cmb_main_daq_laser_561", "lbl_main_daq_laser_561"),
                ("cmb_main_daq_camera_trigger", "lbl_main_daq_camera_trigger"),
                ("cmb_main_daq_laser_red", "lbl_main_daq_laser_red"),
            ):
                combo = getattr(ui, cmb_name)
                row, col, _, _ = grid.getItemPosition(grid.indexOf(combo))
                item_above = grid.itemAtPosition(row - 1, col)
                self.assertIsNotNone(item_above, cmb_name)
                self.assertIs(item_above.widget(), getattr(ui, lbl_name), cmb_name)
                self.assertTrue(combo.isVisible(), cmb_name)
                self.assertGreaterEqual(
                    _combo_text_width(combo),
                    combo.fontMetrics().horizontalAdvance(combo.currentText()),
                    cmb_name,
                )
            # 第一行 "Device" 标签已删除（Device 下拉 + Refresh 仍在跨 2 列的 HBox 内）
            self.assertFalse(hasattr(ui, "lbl_main_daq_device"))
            # Device 行是跨 2 列的嵌套 HBox（设备下拉+Refresh+红光标签/下拉+spacer），防回退为平铺
            self.assertIs(grid.itemAtPosition(0, 0).layout(), ui.hbox_daq_device)
            # 红光机器切换控件（638/647）已并入 row 0 的 hbox_daq_device；test/status 回到 row 9/10。
            self.assertGreaterEqual(ui.hbox_daq_device.indexOf(ui.cmb_main_red_laser), 0)
            self.assertGreaterEqual(ui.hbox_daq_device.indexOf(ui.lbl_main_red_laser), 0)
            self.assertIs(grid.itemAtPosition(9, 0).layout(), ui.hbox_daq_test)
            self.assertIs(grid.itemAtPosition(10, 0).widget(), ui.lbl_main_daq_status)
            self.assertEqual(grid.rowStretch(10), 1)
            self.assertTrue(ui.lbl_main_daq_status.alignment() & QtCore.Qt.AlignTop)
            self.assertFalse(hasattr(ui, "lbl_main_daq_test"))
            self.assertEqual(ui.cmb_main_daq_test_target.sizePolicy().horizontalPolicy(), QtWidgets.QSizePolicy.Expanding)
            self.assertEqual(ui.btn_main_daq_refresh.text(), "Refresh")
            self.assertEqual(ui.lbl_main_red_laser.text(), "Laser Red:")
            self.assertAlmostEqual(
                ui.cmb_main_daq_slm_enable.width(), ui.cmb_main_daq_laser_405.width(), delta=1,
            )
            self.assertLess(ui.cmb_main_daq_test_target.geometry().right(), ui.btn_main_daq_test.x())
        finally:
            host.close()

    def test_daq_module_is_in_the_fourth_tab(self):
        host = _DaqHost()
        try:
            host.setup_sim_daq_module()
            ui = host.ui
            self.assertIs(ui.tab_sim_daq.widget(), ui.grp_daq)
            self.assertIs(ui.tabWidget_simConfiguration.widget(3), ui.tab_sim_daq)
        finally:
            host.close()

    def test_long_daq_status_is_fully_readable_by_scrolling_the_tab(self):
        host = _DaqHost()
        try:
            host.setup_sim_daq_module()
            ui = host.ui
            scroll_area = ui.tab_sim_daq
            ui.tabWidget_simConfiguration.setCurrentWidget(scroll_area)
            host.show()
            self.app.processEvents()
            status = ui.lbl_main_daq_status
            status.setText(
                "DAQ test failed: The requested operation could not be completed.\n"
                "Possible reason(s): The specified resource is reserved by another task.\n"
                "Device: Dev1\n"
                "Task Name: SIM9 Waveform Output\n"
                "Requested physical channels:\n"
                + "".join(
                    f"Dev1/port0/line{line}: The line is reserved by another digital output task.\n"
                    "  Device: Dev1, physical port: port0\n"
                    "  Task Name: SIM9 Waveform Output\n"
                    "  Status Code: -50103\n"
                    for line in (0, 1, 2, 8, 9, 10, 11, 12)
                )
                + "Physical port: Dev1/port0\n"
                "Action: check the task associated with these channels.\n"
                "Status Code: -50103"
            )
            vertical = scroll_area.verticalScrollBar()
            horizontal = scroll_area.horizontalScrollBar()
            self.assertTrue(
                _wait_for_qt_condition(lambda: status.height() >= status.heightForWidth(status.width())),
                "The DAQ status label did not grow to fit its text",
            )
            self.assertGreater(vertical.maximum(), 0)
            vertical.setValue(vertical.maximum())
            horizontal.setValue(horizontal.maximum())
            self.app.processEvents()
            viewport = scroll_area.viewport()
            self.assertTrue(viewport.rect().contains(status.mapTo(viewport, status.rect().bottomRight())))
        finally:
            host.close()

    def test_module_idempotent(self):
        host = _DaqHost()
        try:
            host.setup_sim_daq_module()
            first = host.ui.grp_daq
            host.setup_sim_daq_module()
            self.assertIs(host.ui.grp_daq, first)
        finally:
            host.close()

    # ---- 配置回写 ----
    def test_setting_change_writes_back_to_config_and_syncs(self):
        host = _DaqHost()
        host.sim_acquisition_controller = _fake_controller()
        try:
            host.setup_sim_daq_module()
            # 给某线位下拉新增并切换到一个新值，触发 currentTextChanged → on_main_daq_setting_changed
            combo = host.ui.cmb_main_daq_slm_enable
            combo.addItem("Dev1/port0/line7")
            with patch_window_global("save_app_config") as save_cfg:
                combo.setCurrentText("Dev1/port0/line7")
            self.assertEqual(host.sim_app_config.daq.slm_enable_line, "Dev1/port0/line7")
            save_cfg.assert_called()
            host.sim_acquisition_controller.apply_daq_config.assert_called_with(host.sim_app_config.daq)
            host.refresh_sim_settings_summary.assert_called()
        finally:
            host.close()

    # ---- DAQ 测试按钮：B1 安全互锁 ----
    def test_test_click_interlock_stops_immediate_and_preview_then_resumes(self):
        host = _DaqHost()
        host.sim_acquisition_controller = _fake_controller()
        host.sim_camera_connected = True
        host.sim_preview_active = True
        try:
            host.setup_sim_daq_module()
            with patch_window_global("_PulseTestWorker", _FakePulseWorker), \
                 patch_window_global("QThread", _FakeThread):
                host.on_main_daq_test_clicked()
            # B1：关找样品激光（不重置下拉）+ 暂停 preview，记 resume 标志，按钮转 Cancel。
            host.stop_immediate_live_mode.assert_called_with(reset_dropdown=False)
            host.stop_sim_preview.assert_called_with(wait=True)
            self.assertTrue(host._daq_test_resume_preview)
            self.assertEqual(host.ui.btn_main_daq_test.text(), "Cancel")
            self.assertIsNotNone(host._daq_test_thread)
            # 结束：恢复 preview + 按钮文本 + 清线程引用。
            host._on_main_daq_test_finished()
            host.start_sim_preview.assert_called()
            self.assertIsNone(host._daq_test_thread)
            self.assertEqual(host.ui.btn_main_daq_test.text(), "Test")
        finally:
            host.close()

    def test_test_click_rejected_during_acquisition(self):
        host = _DaqHost()
        host.sim_acquisition_in_progress = True
        try:
            host.setup_sim_daq_module()
            with mock.patch.object(QtWidgets, "QMessageBox") as msgbox, \
                 patch_window_global("_PulseTestWorker", _FakePulseWorker), \
                 patch_window_global("QThread", _FakeThread):
                host.on_main_daq_test_clicked()
            msgbox.information.assert_called()
            self.assertIsNone(getattr(host, "_daq_test_thread", None))
            host.stop_immediate_live_mode.assert_not_called()
        finally:
            host.close()

    # ---- B3：Load Config 回填 DAQ/Recon（controller 同步和硬件交接见 test_main_window_daq_sync.py） ----
    def test_load_payload_refills_daq_controls_and_syncs_recon_worker(self):
        from sim_control.models import AppConfig as _AC, DaqLineConfig as _DLC

        host = _DaqHost()
        host.sim_acquisition_controller = _fake_controller()
        host.sync_sim_camera_controls_from_config = mock.Mock(name="sync_cam_controls")
        host.ensure_sim_reconstruction_worker = mock.Mock(name="ensure_recon_worker")
        host.refresh_sim_settings_summary = mock.Mock(name="refresh_summary")
        # _load_apply_sim_config 还会回填 recon/zscan 控件——绑定其委托（不需提前 setup）。
        host._init_recon_module_from_config = lambda: SimMainWindow._init_recon_module_from_config(host)
        host._init_zscan_module_from_config = lambda: SimMainWindow._init_zscan_module_from_config(host)
        try:
            host.setup_sim_daq_module()
            # 构造一份 DAQ 线位不同（slm_enable line0→line3）的待加载配置。
            loaded = _AC()
            loaded.daq = _DLC(
                device_name="Dev1",
                slm_enable_line="Dev1/port0/line3",
                slm_trigger_line="Dev1/port0/line1",
                slm_finish_line="Dev1/port0/line2",
                camera_trigger_line="Dev1/port0/line8",
                laser_405_line="Dev1/port0/line9",
                laser_488_line="Dev1/port0/line10",
                laser_561_line="Dev1/port0/line11",
                laser_red_line="Dev1/port0/line12",
            )
            payload = {"sim_control": app_config_to_dict(loaded)}
            with patch_window_global("save_app_config"):
                apply_sim_payload_to_host(host, payload)
            # DAQ 控件回填到加载值，配置里的 DAQ 段也换成了加载值；Load 回填 SIM 部分时不直接碰 controller
            # （硬件命令由 Load 的硬件交接发，见 test_main_window_daq_sync.py）。
            self.assertEqual(host.ui.cmb_main_daq_slm_enable.currentText(), "Dev1/port0/line3")
            self.assertEqual(host.sim_app_config.daq.slm_enable_line, "Dev1/port0/line3")
            host.sim_acquisition_controller.apply_daq_config.assert_not_called()
            # 常驻 recon worker 同步（B6 经 ensure_worker）。
            host.ensure_sim_reconstruction_worker.assert_called()
        finally:
            host.close()

    def test_second_click_cancels_running_test(self):
        host = _DaqHost()
        host.sim_acquisition_controller = _fake_controller()
        host.sim_camera_connected = True
        try:
            host.setup_sim_daq_module()
            with patch_window_global("_PulseTestWorker", _FakePulseWorker), \
                 patch_window_global("QThread", _FakeThread):
                host.on_main_daq_test_clicked()
                worker = host._daq_test_worker
                self.assertIsNotNone(worker)
                host.on_main_daq_test_clicked()  # 第二次点击 = 取消
            self.assertTrue(worker.cancel_called)
        finally:
            host.close()


if __name__ == "__main__":
    unittest.main()
