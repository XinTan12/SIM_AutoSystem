from __future__ import annotations

import unittest
from threading import Event
from unittest.mock import Mock, call, patch

from sim_control.adapters import SlmTestPatternUnsupported
from sim_control.controller import SimAcquisitionController
from sim_control.errors import HardwareError
from sim_control.models import BackendConfig


class WhiteTestPatternControllerTests(unittest.TestCase):
    def setUp(self):
        self.controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
        self.controller.connect_slm()
        self.addCleanup(self.controller.shutdown)
        self.slm = self.controller.slm_adapter
        self.daq = self.controller.daq_adapter

    def test_unknown_repertoire_can_display_white_and_drive_selected_laser(self):
        controller = self.controller
        controller.invalidate_slm_repertoire()
        operations = Mock()
        with (
            patch.object(self.daq, "set_all_low", operations.low),
            patch.object(self.daq, "set_line", operations.laser),
            patch.object(self.slm, "set_white_test_pattern", operations.white),
            patch.object(self.slm, "list_running_orders", side_effect=AssertionError("Unexpected RO read")),
        ):
            result = controller.activate_white_test_pattern(647)
            self.assertEqual(result["wavelength_nm"], 647)
            self.assertTrue(controller.is_immediate_live_active)
            with self.assertRaises(HardwareError):
                controller.refresh_slm_repertoire()
            controller.stop_immediate_live()
        self.assertEqual(operations.mock_calls, [
            call.low("Dev1"), call.white(True), call.laser("Dev1", 12, high=True),
            call.low("Dev1"), call.white(False),
        ])
        self.assertFalse(controller.is_immediate_live_engaged)
        with self.assertRaises(HardwareError):
            controller.require_slm_repertoire()

    def test_switches_between_white_and_running_order_with_laser_off(self):
        controller = self.controller
        controller.refresh_immediate_running_orders()
        ro = next(item for item in controller.list_immediate_running_orders(488) if item["selectable"])
        operations = Mock()
        operations.select.side_effect = self.slm.select_running_order
        with (
            patch.object(self.daq, "set_all_low", operations.low),
            patch.object(self.daq, "set_line", operations.laser),
            patch.object(self.slm, "set_white_test_pattern", operations.white),
            patch.object(self.slm, "select_running_order", operations.select),
        ):
            controller.activate_immediate_running_order(ro["index"], 488)
            operations.reset_mock()
            controller.activate_white_test_pattern(488)
            controller.activate_immediate_running_order(ro["index"], 488)
        self.assertEqual(operations.mock_calls, [
            call.low("Dev1"), call.white(True), call.laser("Dev1", 10, high=True),
            call.low("Dev1"), call.white(False), call.select(ro["index"]),
            call.laser("Dev1", 10, high=True),
        ])

    def test_cancellation_during_slm_write_disables_override_before_returning(self):
        cancelled = Event()
        with (
            patch.object(self.slm, "set_white_test_pattern", side_effect=lambda enabled: cancelled.set()) as white,
            patch.object(self.daq, "set_line") as laser,
        ):
            self.assertEqual(self.controller.activate_white_test_pattern(405, cancel_event=cancelled), {})
        self.assertEqual(white.call_args_list, [call(True), call(False)])
        laser.assert_not_called()
        self.assertFalse(self.controller.is_immediate_live_engaged)

    def test_failed_enable_keeps_interlock_until_override_can_be_cleared(self):
        with (
            patch.object(self.slm, "set_white_test_pattern", side_effect=HardwareError("readback failed")) as white,
            patch.object(self.daq, "set_line") as laser,
        ):
            with self.assertRaisesRegex(HardwareError, "readback failed"):
                self.controller.activate_white_test_pattern(488)
            self.assertEqual(white.call_args_list, [call(True), call(False)])
            laser.assert_not_called()
            self.assertTrue(self.controller.is_immediate_live_engaged)
            with self.assertRaises(HardwareError):
                self.controller.disconnect_slm()
            self.assertTrue(self.slm.is_connected())
        self.controller.disconnect_slm()
        self.assertFalse(self.slm.is_connected())
        self.assertFalse(self.controller.is_immediate_live_engaged)

    def test_low_failure_prevents_override_removal_and_disconnect_until_retry(self):
        self.controller.activate_white_test_pattern(488)
        operations = Mock()
        operations.low.side_effect = HardwareError("DAQ failed")
        with (
            patch.object(self.daq, "set_all_low", operations.low),
            patch.object(self.slm, "set_white_test_pattern", operations.white),
            patch.object(self.slm, "disconnect", operations.disconnect),
        ):
            with self.assertRaises(HardwareError):
                self.controller.disconnect_slm()
            self.assertEqual(operations.mock_calls, [call.low("Dev1")])
            self.assertTrue(self.controller.is_immediate_live_engaged)
            operations.low.side_effect = None
            self.controller.disconnect_slm()
        self.assertEqual(operations.mock_calls, [
            call.low("Dev1"), call.low("Dev1"), call.white(False), call.disconnect(),
        ])
        self.assertFalse(self.controller.is_immediate_live_engaged)

    def test_failed_high_write_pulls_low_before_disabling_override(self):
        operations = Mock()
        operations.laser.side_effect = HardwareError("DAQ high write failed")
        with (
            patch.object(self.daq, "set_all_low", operations.low),
            patch.object(self.daq, "set_line", operations.laser),
            patch.object(self.slm, "set_white_test_pattern", operations.white),
        ):
            with self.assertRaisesRegex(HardwareError, "DAQ high write failed"):
                self.controller.activate_white_test_pattern(561)
        self.assertEqual(operations.mock_calls, [
            call.low("Dev1"), call.white(True), call.laser("Dev1", 11, high=True),
            call.low("Dev1"), call.white(False),
        ])
        self.assertFalse(self.controller.is_immediate_live_engaged)

    def test_unsupported_sdk_never_lights_and_leaves_no_interlock(self):
        with (
            patch.object(self.slm, "set_white_test_pattern", side_effect=SlmTestPatternUnsupported("unsupported")),
            patch.object(self.daq, "set_line") as laser,
        ):
            with self.assertRaises(SlmTestPatternUnsupported):
                self.controller.activate_white_test_pattern(488)
        laser.assert_not_called()
        self.assertFalse(self.controller.is_immediate_live_engaged)

    def test_shutdown_retains_slm_when_test_pattern_cannot_be_disabled(self):
        self.controller.activate_white_test_pattern(488)
        with patch.object(self.slm, "set_white_test_pattern", side_effect=HardwareError("USB failed")):
            self.assertFalse(self.controller.shutdown(timeout_ms=100))
            self.controller._shutdown_reaper.join(timeout=1)
            self.assertFalse(self.controller._shutdown_reaper.is_alive())
            self.assertTrue(self.slm.is_connected())
            self.assertTrue(self.controller.is_immediate_live_engaged)
        self.assertTrue(self.controller.shutdown())
        self.assertFalse(self.slm.is_connected())

    def test_initial_low_failure_prevents_touching_slm_without_claiming_port(self):
        with (
            patch.object(self.daq, "set_all_low", side_effect=HardwareError("DAQ failed")),
            patch.object(self.slm, "set_white_test_pattern") as white,
            patch.object(self.daq, "set_line") as laser,
        ):
            with self.assertRaisesRegex(HardwareError, "DAQ failed"):
                self.controller.activate_white_test_pattern(488)
            white.assert_not_called()
            laser.assert_not_called()
            self.assertFalse(self.controller.is_immediate_live_engaged)
            self.controller.disconnect_slm()
            self.assertFalse(self.slm.is_connected())
