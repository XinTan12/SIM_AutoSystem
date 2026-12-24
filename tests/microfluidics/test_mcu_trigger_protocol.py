import unittest
from unittest import mock

from PyQt5.QtCore import QCoreApplication

from control_wangbo.MCUTriggerThread import (
    MCU_CMD_CAPTURE,
    MCU_CMD_FUNCTION,
    MCU_CMD_OFF,
    MCU_CMD_RELEASE,
    MCU_CMD_RELEASE_SORT,
    MCU_CMD_SORT,
    MCU_MAX_TIMED_MS,
    MCU_TIME_CONTINUOUS,
    MCUTriggerWorker,
)


class _FakeSerialPort:
    def __init__(self):
        self.writes = []
        self.clear_count = 0
        self.flush_count = 0

    def clear(self):
        self.clear_count += 1

    def write(self, frame):
        self.writes.append(bytes(frame))
        return len(frame)

    def flush(self):
        self.flush_count += 1


class MCUTriggerProtocolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._app = QCoreApplication.instance() or QCoreApplication([])

    def test_mcu_frame_matches_two_byte_firmware_protocol(self):
        self.assertEqual(MCUTriggerWorker._mcu_frame(MCU_CMD_CAPTURE, 5), bytes([0xFE, 5]))
        self.assertEqual(MCU_CMD_FUNCTION, 0xFD)
        self.assertEqual(MCUTriggerWorker._mcu_frame(MCU_CMD_RELEASE, 10), bytes([0xFB, 10]))
        self.assertEqual(MCUTriggerWorker._mcu_frame(MCU_CMD_SORT, 1), bytes([0xF7, 1]))
        self.assertEqual(MCUTriggerWorker._mcu_frame(MCU_CMD_RELEASE_SORT, 3), bytes([0xF3, 3]))
        self.assertEqual(MCUTriggerWorker._mcu_frame(MCU_CMD_OFF, MCU_TIME_CONTINUOUS), bytes([0xFF, 0xFF]))

    def test_mcu_frame_uses_continuous_time_byte_after_firmware_limit(self):
        self.assertEqual(
            MCUTriggerWorker._mcu_frame(MCU_CMD_RELEASE, MCU_MAX_TIMED_MS),
            bytes([0xFB, 254]),
        )
        self.assertEqual(
            MCUTriggerWorker._mcu_frame(MCU_CMD_RELEASE, MCU_MAX_TIMED_MS + 1),
            bytes([0xFB, 0xFF]),
        )

    def test_function_wait_does_not_send_function_command(self):
        worker = MCUTriggerWorker()
        worker.MCUSerialPort = _FakeSerialPort()
        worker.functionTime = 1

        with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot") as single_shot:
            worker.slot_btn_triggerFunction()

        self.assertEqual(worker.MCUSerialPort.writes, [])
        single_shot.assert_called_once()

    def test_manual_combined_release_sort_is_not_exposed(self):
        worker = MCUTriggerWorker()
        self.assertFalse(hasattr(worker, "slot_btn_triggerReleaseSort"))
        self.assertFalse(hasattr(worker, "signal_btn_triggerReleaseSort_finish"))
        self.assertTrue(hasattr(worker, "slot_btn_rinseChannelReleaseSort"))

    def test_manual_release_sends_only_configured_release_pulse(self):
        worker = MCUTriggerWorker()
        worker.MCUSerialPort = _FakeSerialPort()
        worker.releaseTime = 10
        worker.send_data_release = worker._mcu_frame(MCU_CMD_RELEASE, 10)
        callbacks = []

        def capture_timer(delay_ms, _timer_type, callback):
            callbacks.append((delay_ms, callback))

        with mock.patch("control_wangbo.MCUTriggerThread.QTimer.singleShot", side_effect=capture_timer):
            worker.slot_btn_triggerRelease()
            self.assertEqual(worker.MCUSerialPort.writes, [bytes([0xFB, 10])])
            self.assertEqual(len(callbacks), 1)
            delay, finish = callbacks.pop()
            self.assertEqual(delay, 10)
            finish()

        self.assertEqual(worker.MCUSerialPort.writes, [bytes([0xFB, 10])])
        self.assertEqual(callbacks, [])


if __name__ == "__main__":
    unittest.main()
