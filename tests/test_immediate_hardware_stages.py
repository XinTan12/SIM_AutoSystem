"""Use the real NI adapter and a fake subprocess transport to check ownership."""

from __future__ import annotations

from threading import Event
import unittest
from unittest.mock import Mock, call, patch

from sim_control.adapters import KopinSlmAdapter, NIDaqAdapter, _R11CommLib
from sim_control.controller import SimAcquisitionController
from sim_control.errors import HardwareError
from sim_control.models import BackendConfig
from sim_control.ni_static_port import NIStaticPort


class ImmediateHardwareStageTests(unittest.TestCase):
    def setUp(self):
        self.port = Mock(spec=NIStaticPort)
        self.port.device_name = None
        self.port.open.side_effect = self._open
        self.port.write.side_effect = self._write
        self.port.close.side_effect = self._close
        self.opens = []
        self.writes = []
        driver_patch = patch("sim_control.adapters.nidaqmx", Mock())
        driver_patch.start()
        self.addCleanup(driver_patch.stop)
        self.controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
        self.addCleanup(self.controller.shutdown)
        self.controller.connect_slm()
        self.controller.refresh_immediate_running_orders()
        self.index = next(
            row["index"] for row in self.controller.list_immediate_running_orders(488) if row["selectable"]
        )
        self.controller.daq_adapter = NIDaqAdapter()
        self.controller.daq_adapter._immediate_port = self.port
        self.cancel = Event()

    def _open(self, device, *, cancel_event):
        if cancel_event is not None and cancel_event.is_set():
            return False
        if self.port.device_name is None:
            self.opens.append(device)
            self.port.device_name = device
        self.assertEqual(self.port.device_name, device)
        return True

    def _write(self, mask, *, cancel_event, before_write=None):
        if cancel_event is not None and cancel_event.is_set():
            return False
        self.assertIsNotNone(self.port.device_name)
        if before_write is not None and not before_write():
            return False
        self.writes.append(mask)
        return True

    def _close(self):
        if self.port.device_name is not None:
            self.assertEqual(self.writes[-1:], [0])
            self.port.device_name = None

    def activate(self):
        return self.controller.activate_immediate_running_order(self.index, 488, cancel_event=self.cancel)

    def test_fifty_pattern_changes_reuse_one_task_and_turn_off_before_each_slm_change(self):
        slm = self.controller.slm_adapter
        set_white = slm.set_white_test_pattern
        select = slm.select_running_order

        def while_low(change):
            def apply(*args):
                self.assertEqual(self.writes[-1:], [0])
                return change(*args)
            return apply

        with (
            patch.object(slm, "set_white_test_pattern", side_effect=while_low(set_white)),
            patch.object(slm, "select_running_order", side_effect=while_low(select)),
        ):
            for turn in range(50):
                if turn % 2 == 0:
                    self.activate()
                else:
                    self.controller.activate_white_test_pattern(488, cancel_event=self.cancel)
            self.controller.stop_immediate_live()

        self.assertEqual(self.opens, ["Dev1"])
        self.assertEqual(self.writes, [0, 1 << 10] * 50 + [0])
        self.port.close.assert_called_once_with()
        self.assertFalse(slm.white_test_pattern_enabled)
        self.assertFalse(self.controller.is_immediate_live_engaged)

    def test_cancellation_during_task_configuration_skips_the_slm_and_releases_the_session(self):
        def cancel_during_open(*args, **kwargs):
            self.cancel.set()
            return False

        self.port.open.side_effect = cancel_during_open
        with patch.object(self.controller.slm_adapter, "select_running_order") as select:
            self.assertEqual(self.activate(), {})
        select.assert_not_called()
        self.port.write.assert_not_called()
        self.port.close.assert_called_once_with()
        self.assertFalse(self.controller.is_immediate_live_engaged)

    def test_configuration_error_skips_the_slm_and_preserves_disconnect(self):
        self.port.open.side_effect = HardwareError("port unavailable")
        with (
            patch.object(self.controller.slm_adapter, "select_running_order") as select,
            self.assertRaisesRegex(HardwareError, "port unavailable"),
        ):
            self.activate()
        select.assert_not_called()
        self.port.write.assert_not_called()
        self.assertFalse(self.controller.is_immediate_live_engaged)
        self.controller.disconnect_slm()
        self.assertFalse(self.controller.slm_adapter.is_connected())

    def test_cancel_during_high_write_confirms_low_before_releasing_task(self):
        def cancel_during_write(mask, **kwargs):
            result = self._write(mask, **kwargs)
            if mask:
                self.cancel.set()
            return result

        self.port.write.side_effect = cancel_during_write
        self.assertEqual(self.activate(), {})
        self.assertEqual(self.writes, [0, 1 << 10, 0])
        self.assertIsNone(self.port.device_name)
        self.assertFalse(self.controller.is_immediate_live_engaged)

    def test_failed_high_and_unconfirmed_low_retain_ownership_until_retry(self):
        def fail_after_high(mask, **kwargs):
            if mask:
                self._write(mask, **kwargs)
                raise HardwareError("high reply lost")
            if 1 << 10 in self.writes:
                raise HardwareError("low reply lost")
            return self._write(mask, **kwargs)

        self.port.write.side_effect = fail_after_high
        with self.assertRaisesRegex(HardwareError, "high reply lost") as error:
            self.controller.activate_white_test_pattern(488)
        self.assertIn("low reply lost", str(error.exception))
        self.assertTrue(self.controller.is_immediate_live_engaged)
        self.port.close.assert_not_called()
        with self.assertRaisesRegex(HardwareError, "low reply lost"):
            self.controller.disconnect_slm()
        self.assertTrue(self.controller.slm_adapter.white_test_pattern_enabled)
        self.assertTrue(self.controller.slm_adapter.is_connected())

        self.port.write.side_effect = self._write
        self.controller.disconnect_slm()
        self.assertEqual(self.writes, [0, 1 << 10, 0])
        self.port.close.assert_called_once_with()
        self.assertFalse(self.controller.is_immediate_live_engaged)
        self.assertFalse(self.controller.slm_adapter.is_connected())

    def test_cold_reset_confirms_low_and_releases_task(self):
        self.controller.reset_all_daq_low()
        self.assertEqual(self.opens, ["Dev1"])
        self.assertEqual(self.writes, [0])
        self.port.close.assert_called_once_with()
        self.assertIsNone(self.port.device_name)
        self.assertFalse(self.controller.is_immediate_live_engaged)

    def test_r11_connection_timeout_and_selected_index_guard(self):
        sdk = _R11CommLib.__new__(_R11CommLib)
        sdk.dll = Mock()
        sdk.dll.FDD_DevOpenWinUSB.return_value = 0
        sdk.open_winusb("mock-device")
        with self.assertRaises(HardwareError):
            sdk.open_winusb("mock-device", 65536)
        self.assertEqual(sdk.dll.FDD_DevOpenWinUSB.call_args_list, [call(b"mock-device", 1000)])

        board = KopinSlmAdapter()
        board._initialized = board._device_open = True
        board._sdk = Mock()
        board._sdk.get_selected_running_order.return_value = self.index + 1
        with (
            patch.object(self.controller, "slm_adapter", board),
            patch.object(self.controller, "validate_slm_repertoire"),
            self.assertRaisesRegex(HardwareError, "SLM selected RO"),
        ):
            self.activate()
        board._sdk.activate_running_order.assert_not_called()
        self.assertEqual(self.opens, ["Dev1"])
        self.assertEqual(self.writes, [0])
        self.port.close.assert_called_once_with()
