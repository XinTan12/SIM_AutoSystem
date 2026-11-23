from __future__ import annotations

import unittest
from unittest import mock

from sim_control.errors import HardwareError
from sim_control.models import AppConfig, BackendConfig, PatternPreparationResult, SimTaskConfig, SUPPORTED_MASK_RADII_MM
from sim_control.sim_adapters import SIMULATED_RUNNING_ORDERS, SimulatedSlmAdapter
from sim_control.slm_repertoire import identify_slm_repertoire, read_slm_repertoire, validate_slm_repertoire


class SlmRepertoireTests(unittest.TestCase):
    def test_all_supported_package_names_agree_with_project_running_orders(self):
        for radius in SUPPORTED_MASK_RADII_MM:
            with self.subTest(radius=radius):
                orders = [(4, f"488_{radius}_2d_10ms"), (8, f"647_{radius}_2d_zscan3p_8ms"),
                          (12, f"405_{radius}_2d_imm_f1")]
                for name in (f"2d_{radius}", f"2d_{radius}.repz11", f"2d_{radius}_old.repz11"):
                    profile = identify_slm_repertoire(name, orders)
                    self.assertEqual(profile.mask_radius_mm, radius)
                    self.assertEqual(profile.running_orders, tuple(orders))
                    self.assertEqual(profile.source, "repertoire_name")

    def test_generic_name_uses_unique_radius_and_ignores_unrelated_ro(self):
        orders = [(0, "alignment"), (3, "488_1.3_2d_10ms"), (7, "488_1.3_2d_imm_3dir")]
        profile = identify_slm_repertoire("V1.0 20261111", orders)
        self.assertEqual(profile.mask_radius_mm, 1.3)
        self.assertEqual(profile.source, "running_orders")

    def test_conflicts_mixed_unsupported_and_legacy_names_are_rejected(self):
        cases = [
            ("2d_1.2.repz11", [(0, "488_1.75_2d_10ms")]),
            ("generic", [(0, "488_1.2_2d_10ms"), (1, "488_1.75_2d_imm_f1")]),
            ("2d_3.5.repz11", [(0, "488_1.75_2d_10ms")]),
            ("generic", [(0, "488_3.5_2d_10ms")]),
            ("generic", [(0, "488_1.33_2d_zscan3p_8ms")]),
            ("2d_1.33.repz11", [(0, "488_1.3_2d_10ms")]),
            ("2d_1.75.repz11", [(0, "alignment")]),
            ("2d_1.75.repz11", []),
            ("generic", [(0, "488_1.75_2d_10ms"), (0, "488_1.75_2d_imm_f1")]),
        ]
        for name, orders in cases:
            with self.subTest(name=name, orders=orders):
                with self.assertRaises(HardwareError):
                    identify_slm_repertoire(name, orders)

    def test_simulated_board_contains_only_one_radius_and_keeps_indices(self):
        default = SimulatedSlmAdapter()
        self.assertEqual(default.list_running_orders(), list(enumerate(SIMULATED_RUNNING_ORDERS)))
        for radius in SUPPORTED_MASK_RADII_MM:
            board = SimulatedSlmAdapter(mask_radius_mm=radius)
            board.connect()
            profile = read_slm_repertoire(board)
            self.assertEqual(profile.mask_radius_mm, radius)
            expected = [(index, name.replace("_1.75_", f"_{radius}_"))
                        for index, name in enumerate(SIMULATED_RUNNING_ORDERS)]
            self.assertEqual(list(profile.running_orders), expected)

    def test_fresh_read_detects_name_or_ro_table_changes(self):
        board = SimulatedSlmAdapter()
        board.connect()
        profile = read_slm_repertoire(board)
        board._repertoire_name = "generic"
        with self.assertRaisesRegex(HardwareError, "Refresh"):
            validate_slm_repertoire(board, profile)
        board._repertoire_name = profile.repertoire_name
        board._running_orders[0], board._running_orders[1] = board._running_orders[1], board._running_orders[0]
        with self.assertRaisesRegex(HardwareError, "Refresh"):
            validate_slm_repertoire(board, profile)

    def test_real_adapter_reads_sdk_name_on_every_refresh(self):
        from sim_control.adapters import KopinSlmAdapter

        board = KopinSlmAdapter()
        board._device_open = True
        board._device_info = {"repertoire_name": "cached"}
        board._sdk = mock.Mock()
        board._sdk.get_repertoire_name.side_effect = ["2d_1.2", "2d_1.3"]
        self.assertEqual(board.read_repertoire_name(), "2d_1.2")
        self.assertEqual(board.read_repertoire_name(), "2d_1.3")
        self.assertEqual(board.connection_info()["repertoire_name"], "2d_1.3")
        self.assertEqual(board._sdk.get_repertoire_name.call_count, 2)

    def test_name_read_failure_keeps_open_device_available_for_refresh(self):
        from sim_control.adapters import KopinSlmAdapter

        board = KopinSlmAdapter()
        board._initialized = True
        board._sdk = mock.Mock()
        board._sdk.enumerate_winusb_devices.return_value = [{"path": "usb", "id": "slm", "serial": "001"}]
        board._sdk.get_repertoire_name.side_effect = HardwareError("name read failed")
        with self.assertRaises(HardwareError):
            board.connect()
        self.assertTrue(board.is_connected())
        board._sdk.get_repertoire_name.side_effect = None
        board._sdk.get_repertoire_name.return_value = "2d_1.3"
        self.assertEqual(board.read_repertoire_name(), "2d_1.3")
        board.disconnect()
        board._sdk.close.assert_called_once()


class SlmRepertoireRuntimeTests(unittest.TestCase):
    def setUp(self):
        from sim_control.controller import SimAcquisitionController

        self.controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
        self.addCleanup(self.controller.shutdown)

    def test_connect_refresh_disconnect_and_failed_read_clear_runtime_state(self):
        controller = self.controller
        self.assertIsNone(controller.mask_radius_mm)
        with self.assertRaises(HardwareError):
            controller.require_slm_repertoire()
        controller.connect_slm()
        controller.refresh_immediate_running_orders()
        controller.select_running_order_for_task(488, 10_000)
        self.assertEqual(controller.mask_radius_mm, 1.75)
        controller.slm_adapter.load_repertoire(1.2)
        with self.assertRaises(HardwareError):
            controller.validate_slm_repertoire()
        self.assertIsNone(controller.mask_radius_mm)
        self.assertFalse(controller.pattern_result.handles)
        self.assertFalse(controller.list_immediate_running_orders())
        controller.refresh_slm_repertoire()
        self.assertEqual(controller.mask_radius_mm, 1.2)
        with mock.patch.object(controller.slm_adapter, "read_repertoire_name", side_effect=HardwareError("USB read failed")):
            with self.assertRaises(HardwareError):
                controller.refresh_slm_repertoire()
        self.assertTrue(controller.slm_adapter.is_connected())
        self.assertIsNone(controller.mask_radius_mm)
        controller.refresh_slm_repertoire()
        controller.disconnect_slm()
        self.assertIsNone(controller.mask_radius_mm)

    def test_stale_immediate_activation_never_selects_or_lights(self):
        controller = self.controller
        controller.connect_slm()
        controller.refresh_immediate_running_orders()
        index = controller.list_immediate_running_orders(488)[0]["index"]
        controller.slm_adapter.load_repertoire(1.2)
        with mock.patch.object(controller.slm_adapter, "select_running_order") as select, \
                mock.patch.object(controller.daq_adapter, "set_line") as line:
            with self.assertRaises(HardwareError):
                controller.activate_immediate_running_order(index, 488)
        select.assert_not_called()
        line.assert_not_called()
        self.assertIsNone(controller.mask_radius_mm)

    def test_pattern_identity_failure_stops_existing_immediate_illumination(self):
        controller = self.controller
        controller.connect_slm()
        controller.refresh_immediate_running_orders()
        index = controller.list_immediate_running_orders(488)[0]["index"]
        controller.activate_immediate_running_order(index, 488)
        controller.slm_adapter.load_repertoire(1.2)
        with mock.patch.object(controller.daq_adapter, "set_all_low") as low:
            with self.assertRaises(HardwareError):
                controller.validate_slm_repertoire()
        low.assert_called_once()
        self.assertFalse(controller.is_immediate_live_engaged)
        self.assertIsNone(controller.mask_radius_mm)

    def test_selected_ro_read_failure_invalidates_formal_and_immediate_caches(self):
        controller = self.controller
        for immediate in (False, True):
            with self.subTest(immediate=immediate):
                controller.connect_slm()
                controller.refresh_immediate_running_orders()
                controller.select_running_order_for_task(488, 10_000)
                immediate_index = controller.list_immediate_running_orders(488)[0]["index"]
                with mock.patch.object(controller.slm_adapter, "select_running_order",
                                       side_effect=HardwareError("selected RO name read failed")), \
                        mock.patch.object(controller.daq_adapter, "set_line") as line:
                    with self.assertRaisesRegex(HardwareError, "name read failed"):
                        if immediate:
                            controller.activate_immediate_running_order(immediate_index, 488)
                        else:
                            controller.select_running_order_for_task(488, 10_000)
                line.assert_not_called()
                self.assertIsNone(controller.repertoire_profile)
                self.assertIsNone(controller.mask_radius_mm)
                self.assertFalse(controller.pattern_result.handles)
                self.assertFalse(controller.list_immediate_running_orders())

    def test_worker_ro_read_failure_invalidates_formal_and_zscan_profiles(self):
        from sim_control.controller import SimAcquisitionWorker
        from sim_control.models import ZScanConfig

        controller = self.controller
        for fail_zscan in (False, True):
            with self.subTest(fail_zscan=fail_zscan):
                controller.connect_slm()
                profile = controller.require_slm_repertoire()
                worker = SimAcquisitionWorker()
                errors = []
                worker.signal_acquisition_failed.connect(lambda task_id, message: errors.append(message))
                worker.signal_status_changed.connect(controller._handle_worker_status)
                select_original = controller.slm_adapter.select_running_order

                def select_with_read_failure(index):
                    name = dict(profile.running_orders)[index]
                    if not fail_zscan or "_zscan3p_" in name:
                        raise HardwareError("selected RO activation read failed")
                    return select_original(index)

                payload = {
                    "task_id": "read-failure", "task": SimTaskConfig(), "daq_config": controller.daq_config,
                    "pattern_result": PatternPreparationResult(), "waveform_builder": controller.waveform_builder,
                    "camera_adapter": controller.camera_adapter, "slm_adapter": controller.slm_adapter,
                    "daq_adapter": controller.daq_adapter, "stage_adapter": controller.stage_adapter,
                    "slm_repertoire_profile": profile, "prepare_running_order": True, "prepare_only": True,
                    "z_scan_enabled": fail_zscan, "z_scan_config": ZScanConfig(enabled=fail_zscan, num_steps=2),
                }
                with mock.patch.object(controller.slm_adapter, "select_running_order", side_effect=select_with_read_failure), \
                        mock.patch.object(controller.camera_adapter, "apply_config", return_value={}), \
                        mock.patch.object(controller.camera_adapter, "arm") as arm, \
                        mock.patch.object(controller.daq_adapter, "play_waveform") as play, \
                        mock.patch.object(controller.daq_adapter, "set_line") as line:
                    worker.slot_start(payload)
                self.assertTrue(errors)
                self.assertIn("activation read failed", errors[-1])
                self.assertIsNone(controller.mask_radius_mm)
                self.assertFalse(controller.pattern_result.handles)
                arm.assert_not_called()
                play.assert_not_called()
                line.assert_not_called()

    def test_stale_worker_preflight_runs_before_hardware_preparation(self):
        from sim_control.controller import SimAcquisitionWorker

        controller = self.controller
        controller.connect_slm()
        profile = controller.require_slm_repertoire()
        controller.slm_adapter.load_repertoire(1.2)
        worker = SimAcquisitionWorker()
        errors = []
        statuses = []
        worker.signal_acquisition_failed.connect(lambda task_id, message: errors.append(message))
        worker.signal_status_changed.connect(lambda status, data: statuses.append(status))
        payload = {
            "task_id": "stale", "task": SimTaskConfig(), "daq_config": controller.daq_config,
            "pattern_result": PatternPreparationResult(), "waveform_builder": controller.waveform_builder,
            "camera_adapter": controller.camera_adapter, "slm_adapter": controller.slm_adapter,
            "daq_adapter": controller.daq_adapter, "slm_repertoire_profile": profile,
            "initialize_hardware": True, "apply_daq_config": True, "apply_camera_config": True,
            "prepare_running_order": True,
        }
        with mock.patch.object(controller.camera_adapter, "initialize") as camera_init, \
                mock.patch.object(controller.camera_adapter, "apply_config") as camera_apply, \
                mock.patch.object(controller.slm_adapter, "initialize") as slm_init, \
                mock.patch.object(controller.slm_adapter, "select_running_order") as select, \
                mock.patch.object(controller.daq_adapter, "play_waveform") as play, \
                mock.patch.object(controller.daq_adapter, "set_line") as line:
            worker.slot_start(payload)
        self.assertTrue(errors)
        self.assertIn("slm_repertoire_invalid", statuses)
        self.assertNotIn("hardware_initializing", statuses)
        camera_init.assert_not_called()
        camera_apply.assert_not_called()
        select.assert_not_called()
        play.assert_not_called()
        line.assert_not_called()
        # The simulated name/RO read initializes its own lightweight catalogue.
        self.assertLessEqual(slm_init.call_count, 1)

    def test_task_radius_is_taken_from_identified_board(self):
        controller = self.controller
        controller.slm_adapter.load_repertoire(1.2)
        controller.connect_slm()
        controller.signal_start_worker.disconnect()
        payloads = []
        controller.signal_start_worker.connect(payloads.append)
        task = SimTaskConfig(mask_radius_mm=1.75)
        controller.reconstruction_config.enabled = False
        controller.start_prepare_experiment(task)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(payloads[0]["task"].mask_radius_mm, 1.2)
        self.assertEqual(payloads[0]["slm_repertoire_profile"].mask_radius_mm, 1.2)
        controller._active_stop_events.clear()

    def test_daq_sim_and_activation_diagnostics_require_fresh_profile(self):
        from sim_control.daq_testing import DaqTestRunner

        controller = self.controller
        controller.connect_slm()
        profile = controller.require_slm_repertoire()
        runner = DaqTestRunner(controller.camera_adapter, controller.slm_adapter, controller.daq_adapter,
                               AppConfig(), slm_repertoire_profile=profile,
                               on_slm_repertoire_invalid=controller.invalidate_slm_repertoire)
        controller.slm_adapter.load_repertoire(1.2)
        with mock.patch.object(controller.slm_adapter, "select_running_order") as select, \
                mock.patch.object(controller.daq_adapter, "play_waveform") as play, \
                mock.patch.object(controller.daq_adapter, "set_line") as line:
            for operation in (runner._run_sim_acquisition_test, runner._run_slm_activation_timing_test):
                with self.assertRaises(HardwareError):
                    operation(controller.daq_config)
        select.assert_not_called()
        play.assert_not_called()
        line.assert_not_called()
        self.assertIsNone(controller.mask_radius_mm)


if __name__ == "__main__":
    unittest.main()
