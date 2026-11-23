from __future__ import annotations

import importlib
import sys
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from PyQt5 import QtTest, QtWidgets

ROOT = Path(__file__).resolve().parents[1]
for root in (ROOT, ROOT / "control_wangbo"):
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
for name in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
    sys.modules.setdefault(name, types.ModuleType(name))


class MaskRadiusGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        cls.main = importlib.import_module("control_wangbo.main")

    def make_host(self, radius=None):
        from control_wangbo.CellSorting_ui import Ui_Single_Cell_Sorting
        from sim_control.models import AppConfig

        host = QtWidgets.QWidget()
        host.ui = Ui_Single_Cell_Sorting()
        host.ui.setupUi(host)
        host.sim_app_config = AppConfig()
        host.sim_app_config.backend.simulation_mode = True
        host.sim_acquisition_in_progress = False
        host.sim_camera_connected = False
        host.sim_slm_connected = True
        host.sim_immediate_ro_items = []
        host._loading_configure_settings = False
        host._recon_module_wired = True
        host.sim_available_slms = [{"display": "Test SLM"}]
        for name in (
            "_reset_immediate_ro_dropdown", "_update_immediate_ro_dropdown_tooltip",
            "_init_recon_module_from_config", "_persist_main_recon_config_from_ui",
            "update_sim_slm_controls", "_sanitize_sim_save_suffix", "_sim_save_filename_for_number",
            "_normal_sim_save_folder", "_on_sim_hardware_command_thread_finished",
            "_on_sim_device_refresh_thread_finished",
        ):
            setattr(host, name, types.MethodType(getattr(self.main.MainWindow, name), host))
        for name in (
            "on_sim_camera_setting_changed", "_on_main_red_laser_changed", "on_immediate_ro_changed",
            "trigger_sim_raw_9frame_acquisition", "stop_immediate_live_mode",
            "refresh_immediate_ro_dropdown", "refresh_sim_settings_summary", "_refresh_sim_save_path_preview",
            "select_current_sim_running_order", "_store_main_recon_otf_path", "sync_sim_camera_config_from_ui",
            "ensure_sim_runtime", "_select_immediate_ro_none_without_clearing", "_reserve_next_sim_save_spec",
            "refresh_sim_slm_devices",
            "update_sim_camera_action_buttons",
        ):
            setattr(host, name, mock.Mock())
        host._immediate_live_active_or_pending = lambda: False
        host._coerce_sim_save_next_number = types.MethodType(self.main.MainWindow._coerce_sim_save_next_number, host)
        host.sim_acquisition_controller = mock.Mock()
        host.sim_acquisition_controller.repertoire_profile = (
            types.SimpleNamespace(mask_radius_mm=radius) if radius is not None else None
        )
        host.sim_acquisition_controller.list_immediate_dropdown_running_orders.return_value = []
        self.main.MainWindow._build_sim_immediate_and_acquire_controls(host)
        self.addCleanup(host.close)
        return host

    def wait_for_worker(self, host, name):
        deadline = time.monotonic() + 3.0
        while getattr(host, name, None) is not None and time.monotonic() < deadline:
            self.app.processEvents()
            QtTest.QTest.qWait(5)
        self.assertIsNone(getattr(host, name, None))

    def test_startup_discovers_slm_even_when_camera_is_absent_or_probe_fails(self):
        window = self.main.MainWindow
        for error in (None, RuntimeError("Camera SDK unavailable")):
            with self.subTest(error=error):
                host = self.make_host()
                host.sim_slm_connected = False
                host.sim_available_slms = []
                host.sim_app_config.backend.simulation_mode = False
                for name in ("refresh_sim_camera_devices", "refresh_sim_slm_devices"):
                    setattr(host, name, types.MethodType(getattr(window, name), host))
                controller = host.sim_acquisition_controller
                controller.refresh_available_camera_devices.side_effect = error
                controller.refresh_available_camera_devices.return_value = []
                controller.refresh_available_slm_devices.return_value = [{"display": "SLM only", "path": "r11"}]
                with mock.patch.object(window, "_async_sim_hardware_available", return_value=True), \
                     mock.patch.object(window, "_apply_sim_camera_device_list"):
                    window._refresh_initial_sim_devices(host)
                    self.assertEqual(host._sim_device_refresh_kind, "camera")
                    controller.refresh_available_slm_devices.assert_not_called()
                    self.wait_for_worker(host, "_sim_device_refresh_thread")
                controller.refresh_available_slm_devices.assert_called_once()
                self.assertFalse(host.sim_camera_connected)
                self.assertEqual(host.ui.cmb_SLM_device.currentText(), "SLM only")
                self.assertTrue(host.ui.btn_SLM_connection.isEnabled())

    def test_connect_and_refresh_keep_immediate_ro_when_formal_ro_has_no_match(self):
        from sim_control.controller import SimAcquisitionController
        from sim_control.models import BackendConfig

        host = self.make_host()
        host.sim_slm_connected = False
        host.ui.cmb_SLM_device.addItem("Test SLM")
        host.sim_app_config.selected_laser_nm = 488
        host.sim_app_config.selected_running_order = "488_1.75_2d_10ms"
        controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
        self.addCleanup(controller.shutdown)
        host.sim_acquisition_controller = controller
        controller.slm_adapter._running_orders = ["488_1.75_2d_imm_f1"]

        with mock.patch.object(self.main, "save_app_config"), \
             mock.patch.object(self.main.qw.QMessageBox, "warning") as warning:
            self.main.MainWindow.toggle_sim_slm_connection(host)
            self.wait_for_worker(host, "_slm_connect_thread")
            self.assertTrue(host.sim_slm_connected)
            self.assertEqual(host.sim_app_config.selected_running_order, "")
            self.assertEqual([item["name"] for item in host.sim_immediate_ro_items], ["488_1.75_2d_imm_f1"])
            self.assertEqual(controller.mask_radius_mm, 1.75)
            self.assertTrue(self.main.MainWindow.refresh_sim_slm_devices(host))
            self.wait_for_worker(host, "_sim_hardware_command_thread")
        self.assertFalse(host.sim_camera_connected)
        self.assertEqual(host.sim_app_config.selected_running_order, "")
        self.assertEqual([item["name"] for item in host.sim_immediate_ro_items], ["488_1.75_2d_imm_f1"])
        self.assertEqual(controller.mask_radius_mm, 1.75)
        self.assertEqual(warning.call_count, 2)

    def test_static_slm_layout_restores_two_rows_and_original_heights(self):
        host = self.make_host()
        self.assertFalse(hasattr(host.ui, "lbl_main_mask_radius"))
        self.assertFalse(hasattr(host.ui, "cmb_main_mask_radius"))
        grid = host.ui.gridLayout_SLMConnection
        expected = (
            (0, 0, host.ui.cmb_SLM_device), (0, 1, host.ui.btn_SLM_connection),
            (1, 0, host.ui.btn_SLM_refresh), (1, 1, host.ui.cmb_SLM_immediateRO),
        )
        for row, column, widget in expected:
            self.assertIs(grid.itemAtPosition(row, column).widget(), widget)
        self.assertIsNone(grid.itemAtPosition(2, 0))
        self.assertEqual(host.ui.grp_hardvareConnection_SLM.maximumHeight(), 100)
        self.assertEqual(host.ui.layoutWidget_simConfiguration.height(), 930)
        self.assertEqual(host.ui.grp_simConfiguration.height(), 950)
        self.assertEqual(host.height(), 1020)
        host.show()
        self.app.processEvents()
        widgets = [widget for _, _, widget in expected]
        for index, widget in enumerate(widgets):
            self.assertTrue(widget.parentWidget().rect().contains(widget.geometry()))
            for other in widgets[index + 1:]:
                self.assertFalse(widget.geometry().intersects(other.geometry()))

    def test_connected_refresh_reads_profile_and_refreshes_ro_and_recon(self):
        host = self.make_host(1.75)
        controller = host.sim_acquisition_controller

        def refresh():
            controller.repertoire_profile = types.SimpleNamespace(mask_radius_mm=1.2)

        controller.refresh_slm_repertoire.side_effect = refresh
        controller.select_running_order_for_task.return_value = {"running_order_name": "488_1.2_2d_10ms"}
        controller.list_immediate_dropdown_running_orders.return_value = [{"index": 4, "name": "488_1.2_2d_imm_3dir"}]
        with mock.patch.object(self.main.MainWindow, "_async_sim_hardware_available", return_value=False):
            self.assertTrue(self.main.MainWindow.refresh_sim_slm_devices(host))
        controller.refresh_slm_repertoire.assert_called_once()
        controller.refresh_immediate_running_orders.assert_called_once()
        self.assertEqual(host.sim_app_config.selected_running_order, "488_1.2_2d_10ms")
        self.assertEqual(host.sim_immediate_ro_items, controller.list_immediate_dropdown_running_orders())
        self.assertEqual(host.ui.spb_main_recon_na.value(), 0.90)
        self.assertTrue(host.ui.btn_SLM_refresh.isEnabled())

    def test_refresh_failure_clears_old_gui_state_and_allows_retry(self):
        host = self.make_host(1.75)
        host.sim_app_config.selected_running_order = "488_1.75_2d_10ms"
        host.sim_immediate_ro_items = [{"index": 2}]

        def fail():
            host.sim_acquisition_controller.repertoire_profile = None
            raise RuntimeError("Conflicting patterns. Please Refresh.")

        host.sim_acquisition_controller.refresh_slm_repertoire.side_effect = fail
        with mock.patch.object(self.main.MainWindow, "_async_sim_hardware_available", return_value=False), \
             mock.patch.object(self.main.qw.QMessageBox, "warning") as warning:
            self.assertFalse(self.main.MainWindow.refresh_sim_slm_devices(host))
        warning.assert_called_once()
        self.assertEqual(host.sim_app_config.selected_running_order, "")
        self.assertEqual(host.sim_immediate_ro_items, [])
        self.assertTrue(host.sim_slm_connected)
        self.assertTrue(host.ui.btn_SLM_refresh.isEnabled())
        combo = host.ui.cmb_SLM_immediateRO
        self.assertTrue(combo.isEnabled())
        self.assertEqual([combo.itemText(index) for index in range(combo.count())], ["无图案", "Test Pattern"])
        self.assertIsNone(combo.currentData())

    def test_connect_failure_uses_actual_adapter_connection_state(self):
        for connected in (False, True):
            with self.subTest(connected=connected):
                host = self.make_host()
                host.sim_slm_connected = False
                host.ui.cmb_SLM_device.addItem("Test SLM")
                controller = host.sim_acquisition_controller
                controller.is_busy = False
                controller.connect_slm.side_effect = RuntimeError("Patterns cannot be read.")
                controller.slm_adapter.is_connected.return_value = connected
                with mock.patch.object(self.main, "save_app_config"), \
                     mock.patch.object(self.main.qw.QMessageBox, "warning"):
                    self.main.MainWindow.toggle_sim_slm_connection(host)
                    deadline = time.monotonic() + 3.0
                    while getattr(host, "_slm_connect_thread", None) is not None and time.monotonic() < deadline:
                        self.app.processEvents()
                        QtTest.QTest.qWait(5)
                self.assertIsNone(host._slm_connect_thread)
                controller.slm_adapter.is_connected.assert_called_once()
                self.assertEqual(host.sim_slm_connected, connected)
                self.assertTrue(host.ui.btn_SLM_refresh.isEnabled())
                self.assertEqual(host.refresh_sim_slm_devices.call_count, 0 if connected else 1)

    def test_refresh_worker_blocks_manual_mcu_and_immediate_entry_points(self):
        host = self.make_host(1.2)
        host._sim_hardware_command_thread = object()
        host.ui.cmb_SLM_immediateRO.addItem("488_1.2_2d_imm_3dir", 4)
        host.ui.cmb_SLM_immediateRO.setCurrentIndex(host.ui.cmb_SLM_immediateRO.findData(4))
        for trigger_source in ("manual", "mcu"):
            self.assertFalse(self.main.MainWindow.trigger_sim_formal_acquisition(host, trigger_source))
        self.assertFalse(self.main.MainWindow.on_immediate_ro_changed(host))
        self.assertFalse(self.main.MainWindow._activate_immediate_now(host, 4, 488))
        host.sim_acquisition_controller.activate_immediate_running_order.assert_not_called()
        host.stop_immediate_live_mode.assert_not_called()
        host._reserve_next_sim_save_spec.assert_not_called()
        self.main.MainWindow.update_sim_slm_controls(host)
        self.assertFalse(host.ui.btn_SLM_refresh.isEnabled())
        self.assertFalse(host.ui.cmb_SLM_immediateRO.isEnabled())

    def test_background_refresh_uses_reloaded_simulated_board(self):
        from sim_control.controller import SimAcquisitionController
        from sim_control.models import BackendConfig

        host = self.make_host()
        controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
        self.addCleanup(controller.shutdown)
        host.sim_acquisition_controller = controller
        controller.connect_slm()
        controller.slm_adapter.load_repertoire(1.2)
        self.assertTrue(self.main.MainWindow.refresh_sim_slm_devices(host))
        self.assertIsNotNone(host._sim_hardware_command_thread)
        for trigger_source in ("manual", "mcu"):
            self.assertFalse(self.main.MainWindow.trigger_sim_formal_acquisition(host, trigger_source))
        deadline = time.monotonic() + 3.0
        while host._sim_hardware_command_thread is not None and time.monotonic() < deadline:
            self.app.processEvents()
            QtTest.QTest.qWait(5)
        self.assertIsNone(host._sim_hardware_command_thread)
        self.assertEqual(controller.mask_radius_mm, 1.2)
        self.assertIn("_1.2_", host.sim_app_config.selected_running_order)
        self.assertEqual(host.ui.spb_main_recon_na.value(), 0.90)

    def test_unidentified_profile_blocks_acquisition_before_path_reservation(self):
        host = self.make_host()
        host.sim_acquisition_controller.require_slm_repertoire.side_effect = RuntimeError("Refresh SLM patterns.")
        with mock.patch.object(self.main.qw.QMessageBox, "warning"):
            self.assertFalse(self.main.MainWindow.trigger_sim_formal_acquisition(host, "mcu"))
        host._reserve_next_sim_save_spec.assert_not_called()
        host.sim_acquisition_controller.start_single_acquisition.assert_not_called()

    def test_f180_radius_na_display_does_not_overwrite_saved_calibration(self):
        host = self.make_host(1.6)
        base = host.sim_app_config.reconstruction
        base.excitation_na = 1.49
        base.use_saved_params = True
        base.estimated_params_488_path = "calibration-1.75.mat"
        host._init_recon_module_from_config()
        self.assertEqual(host.ui.spb_main_recon_na.value(), 1.2)
        self.assertFalse(host.ui.spb_main_recon_na.isEnabled())
        self.assertIn("实时参数估计", host.ui.spb_main_recon_na.toolTip())
        host._persist_main_recon_config_from_ui()
        self.assertEqual(base.excitation_na, 1.49)
        self.assertTrue(base.use_saved_params)
        self.assertEqual(base.estimated_params_488_path, "calibration-1.75.mat")
        host.sim_acquisition_controller.repertoire_profile = types.SimpleNamespace(mask_radius_mm=1.5)
        host._init_recon_module_from_config()
        self.assertEqual(host.ui.spb_main_recon_na.value(), 1.12)
        name = host._sim_save_filename_for_number(1)
        self.assertIn("_2D-SIM_1.12_", name)
        self.assertTrue(name.endswith("_100X-NA1.49-Oil.tif"))
        host.sim_acquisition_controller.repertoire_profile = types.SimpleNamespace(mask_radius_mm=1.75)
        host._init_recon_module_from_config()
        self.assertEqual(host.ui.spb_main_recon_na.value(), 1.31)
        self.assertFalse(host.ui.spb_main_recon_na.isEnabled())
        self.assertIn("实时参数估计", host.ui.spb_main_recon_na.toolTip())
        host._persist_main_recon_config_from_ui()
        self.assertEqual(base.excitation_na, 1.49)
        self.assertTrue(base.use_saved_params)
        host.sim_acquisition_controller.repertoire_profile = None
        host._init_recon_module_from_config()
        self.assertFalse(host.ui.spb_main_recon_na.isEnabled())

    def test_old_experiment_radius_and_ro_do_not_override_detected_profile(self):
        from sim_control.models import AppConfig

        base = AppConfig()
        merged = self.main.merge_legacy_sim_control_payload(
            base, {"mask_radius_mm": 1.3, "selected_running_order": "488_1.3_2d_10ms"},
        )
        self.assertFalse(hasattr(merged, "mask_radius_mm"))
        self.assertEqual(merged.selected_running_order, "")

    def test_loading_old_radius_keeps_detected_board_in_both_backend_paths(self):
        from sim_control.config_store import app_config_to_dict
        from sim_control.controller import SimAcquisitionController
        from sim_control.models import AppConfig, BackendConfig

        for real_backend in (False, True):
            with self.subTest(real_backend=real_backend):
                host = self.make_host()
                controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
                self.addCleanup(controller.shutdown)
                controller.slm_adapter.load_repertoire(1.2)
                controller.connect_slm()
                controller.refresh_immediate_running_orders()
                host.sim_acquisition_controller = controller
                host._apply_sim_red_laser_options = mock.Mock()
                host.sync_sim_camera_controls_from_config = mock.Mock()
                host.select_current_sim_running_order = types.MethodType(
                    self.main.MainWindow.select_current_sim_running_order, host,
                )
                loaded = AppConfig()
                loaded.backend.simulation_mode = not real_backend
                payload = app_config_to_dict(loaded)
                payload.update(config_version=21, mask_radius_mm=1.75, selected_running_order="488_1.75_2d_10ms")

                def run_command(_owner, operation, success, _error, _title):
                    success(operation())
                    return True

                with mock.patch.object(self.main, "save_app_config"), \
                     mock.patch.object(self.main.MainWindow, "_async_sim_hardware_available", return_value=True), \
                     mock.patch.object(self.main.MainWindow, "_start_sim_hardware_command", side_effect=run_command):
                    self.main.MainWindow.apply_loaded_sim_settings_payload(host, {"sim_control": payload})
                self.assertEqual(controller.mask_radius_mm, 1.2)
                self.assertFalse(hasattr(host.sim_app_config, "mask_radius_mm"))
                self.assertIn("_1.2_", host.sim_app_config.selected_running_order)
                self.assertEqual(host.ui.spb_main_recon_na.value(), 0.90)

    def test_zstack_path_uses_reserved_task_radius_after_runtime_changes(self):
        host = self.make_host(1.6)
        host.sim_app_config.selected_running_order = "488_1.75_2d_10ms"
        save_spec = {"number": 3, "folder": ".local", "suffix": "", "mask_radius_mm": 1.2}
        path, _ = self.main.MainWindow._sim_z_scan_series_output_paths(host, save_spec, kind="zstack")
        self.assertIn("_2D-SIM_0.90_zstack(300nm)_", path.name)
        self.assertTrue(path.name.endswith("_100X-NA1.49-Oil.tif"))
        host.sim_acquisition_controller.repertoire_profile = None
        self.assertIn("_NA_", host._sim_save_filename_for_number(4))


if __name__ == "__main__":
    unittest.main()
