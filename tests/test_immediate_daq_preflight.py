"""找样品的预检失败与已尝试出光的清理失败应分开处理。"""

from __future__ import annotations

import unittest
from threading import Event
from unittest.mock import patch

from sim_control.controller import SimAcquisitionController
from sim_control.errors import HardwareError
from sim_control.models import BackendConfig


class ImmediateDaqPreflightTests(unittest.TestCase):
    def setUp(self):
        self.controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
        self.addCleanup(self.controller.shutdown)
        self.controller.connect_slm()
        self.controller.refresh_immediate_running_orders()
        self.slm = self.controller.slm_adapter
        self.daq = self.controller.daq_adapter
        self.index = next(
            item["index"] for item in self.controller.list_immediate_running_orders(488) if item["selectable"]
        )

    def test_unavailable_device_rejects_ro_before_selection_and_allows_disconnect(self):
        with (
            patch.object(self.daq, "set_all_low", side_effect=RuntimeError("device offline")) as low,
            patch.object(self.slm, "select_running_order") as select,
            patch.object(self.slm, "activate_prepared_patterns") as activate,
        ):
            with self.assertRaisesRegex(HardwareError, "Dev1/port0") as error:
                self.controller.activate_immediate_running_order(self.index, 488)
            self.assertIn("device offline", str(error.exception))
            self.assertFalse(self.controller.is_immediate_live_engaged)
            self.controller.disconnect_slm()
            self.assertFalse(self.slm.is_connected())
            low.assert_called_once_with("Dev1")
            select.assert_not_called()
            activate.assert_not_called()
            self.assertEqual(self.daq.set_line_calls, [])

    def test_recovery_requires_new_selection_and_preserves_running_order_cache(self):
        with patch.object(self.daq, "set_all_low", side_effect=HardwareError("DAQ busy")):
            with self.assertRaisesRegex(HardwareError, "DAQ busy"):
                self.controller.activate_white_test_pattern(488)
            with self.assertRaisesRegex(HardwareError, "DAQ busy"):
                self.controller.activate_immediate_running_order(self.index, 488)
        self.assertEqual(self.daq.set_line_calls, [])
        self.controller.activate_immediate_running_order(self.index, 488)
        self.assertEqual(self.daq.set_line_calls, [("Dev1", 10, True)])
        self.controller.stop_immediate_live()

    def test_cancellation_during_preflight_skips_both_pattern_types(self):
        for white in (False, True):
            cancel = Event()
            with (
                self.subTest(white=white),
                patch.object(self.daq, "set_all_low", side_effect=lambda device: cancel.set()) as low,
                patch.object(self.slm, "set_white_test_pattern") as set_white,
                patch.object(self.slm, "select_running_order") as select,
            ):
                if white:
                    result = self.controller.activate_white_test_pattern(488, cancel_event=cancel)
                else:
                    result = self.controller.activate_immediate_running_order(self.index, 488, cancel_event=cancel)
                self.assertEqual(result, {})
                low.assert_called_once_with("Dev1")
                select.assert_not_called()
                set_white.assert_not_called()
                self.assertFalse(self.controller.is_immediate_live_engaged)
                self.assertEqual(self.daq.set_line_calls, [])

    def test_failed_high_and_failed_cleanup_keep_white_override_until_retry(self):
        with (
            patch.object(
                self.daq, "set_all_low", side_effect=[None, HardwareError("low failed"), HardwareError("low failed")]
            ),
            patch.object(self.daq, "set_line", side_effect=HardwareError("high failed")),
        ):
            with self.assertRaisesRegex(HardwareError, "high failed"):
                self.controller.activate_white_test_pattern(488)
            with self.assertRaisesRegex(HardwareError, "low failed"):
                self.controller.disconnect_slm()
            self.assertTrue(self.slm.is_connected())
            self.assertTrue(self.slm.white_test_pattern_enabled)
            self.assertTrue(self.controller.is_immediate_live_engaged)
        self.controller.disconnect_slm()
        self.assertFalse(self.controller.is_immediate_live_engaged)
        self.assertFalse(self.slm.white_test_pattern_enabled)
        self.assertFalse(self.slm.is_connected())
