"""KA 协议回归；仅注入假串口，不连接真实电源。"""

from __future__ import annotations

import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from sim_control.adapter_factory import create_led_power_adapter_for_backend
from sim_control.adapters import KoradLedPowerAdapter
from sim_control.errors import HardwareError
from sim_control.models import BackendConfig, LedPowerConfig
from sim_control.protocols import LedPowerAdapter
from sim_control.sim_adapters import SimulatedLedPowerAdapter


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def port_info(name="COM4", vid=0x0416, pid=0x5011):
    return SimpleNamespace(
        portName=lambda: name,
        hasVendorIdentifier=lambda: vid is not None,
        hasProductIdentifier=lambda: pid is not None,
        vendorIdentifier=lambda: vid,
        productIdentifier=lambda: pid,
    )


class FakeSerial:
    Data8, NoParity, OneStop, NoFlowControl, ReadWrite = 8, 0, 1, 0, 3
    NoError, TimeoutError, ResourceError = 0, 12, 9

    def __init__(self, clock):
        self.clock = clock
        self.commands = []
        self.command_times = []
        self.settings = {}
        self.opened = False
        self.closed = False
        self.buffer = b""
        self.events = []
        self.error_code = self.NoError
        self.output = False
        self.status = None
        self.identity = b"KORAD KA6003P V7.0 SN:12345678"
        self.identity_chunks = None
        self.short_write = None
        self.fail_open = False
        self.fail_setting = False
        self.pending_write = 0
        self.write_waits = []

    def setPortName(self, name):
        self.settings["port"] = name

    def _set(self, key, value):
        self.settings[key] = value
        return not self.fail_setting

    def setBaudRate(self, value):
        return self._set("baud", value)

    def setDataBits(self, value):
        return self._set("bits", value)

    def setParity(self, value):
        return self._set("parity", value)

    def setStopBits(self, value):
        return self._set("stop", value)

    def setFlowControl(self, value):
        return self._set("flow", value)

    def open(self, mode):
        self.settings["mode"] = mode
        self.opened = not self.fail_open
        return self.opened

    def isOpen(self):
        return self.opened

    def clear(self):
        self.buffer = b""
        return True

    def close(self):
        self.closed = True
        self.opened = False

    def error(self):
        return self.error_code

    def errorString(self):
        return "fake serial error"

    def bytesAvailable(self):
        return len(self.buffer)

    def readAll(self):
        result, self.buffer = self.buffer, b""
        return result

    def write(self, command):
        self.commands.append(command)
        self.command_times.append(self.clock.now)
        if self.short_write is not None:
            return self.short_write
        if command == b"*IDN?":
            if self.identity_chunks is None:
                self.buffer += self.identity
            else:
                self.events.extend((self.clock.now + delay, chunk) for delay, chunk in self.identity_chunks)
        elif command in (b"OUT0", b"OUT1"):
            self.output = command == b"OUT1"
        elif command == b"STATUS?":
            self.buffer += bytes([0x40 if self.output else 0x00]) if self.status is None else self.status
        else:
            raise AssertionError(f"Forbidden command: {command!r}")
        return len(command)

    def bytesToWrite(self):
        return self.pending_write

    def waitForBytesWritten(self, timeout_ms):
        self.write_waits.append(timeout_ms)
        self.clock.sleep(timeout_ms / 1000)
        return False

    def waitForReadyRead(self, timeout_ms):
        if self.events and self.events[0][0] <= self.clock.now + timeout_ms / 1000:
            at, chunk = self.events.pop(0)
            self.clock.now = max(at, self.clock.now)
            self.buffer += chunk
            return True
        self.clock.sleep(timeout_ms / 1000)
        return False


class LedPowerAdapterTests(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock()
        self.serial = FakeSerial(self.clock)
        self.factory = mock.Mock(return_value=self.serial)
        self.adapter = KoradLedPowerAdapter(
            serial_factory=self.factory,
            port_provider=lambda: [port_info()],
            monotonic=self.clock.monotonic,
            sleep=self.clock.sleep,
        )
        self.config = LedPowerConfig()

    def test_connect_only_identifies_then_verified_output_toggle_and_close(self):
        self.serial.output = True
        self.adapter.connect(self.config)
        self.assertIsInstance(self.adapter, LedPowerAdapter)
        self.assertTrue(self.adapter.is_connected)
        self.assertTrue(self.serial.output, "connect must not silently change output")
        self.assertEqual(self.serial.commands, [b"*IDN?"])
        self.assertFalse(self.adapter.set_output(False))  # Startup policy.
        self.assertTrue(self.adapter.set_output(True))
        self.assertFalse(self.adapter.set_output(False))  # Shutdown policy.
        self.adapter.disconnect()
        self.assertEqual(self.serial.commands, [b"*IDN?", b"OUT0", b"STATUS?", b"OUT1", b"STATUS?", b"OUT0", b"STATUS?"])
        self.assertTrue(self.serial.closed)
        self.assertFalse(self.adapter.is_connected)
        for before, after in zip(self.serial.command_times, self.serial.command_times[1:]):
            self.assertGreaterEqual(after - before, 0.099)
        self.assertEqual(self.serial.settings, dict(port="COM4", baud=9600, bits=8, parity=0, stop=1, flow=0, mode=3))

    def test_all_raw_status_bytes_use_bit_six_without_stripping(self):
        self.adapter.connect(self.config)
        for value in range(256):
            with self.subTest(value=value):
                self.serial.status = bytes([value])
                self.assertEqual(self.adapter.read_output(), bool(value & 0x40))

    def test_single_candidate_ignores_unrelated_usb_and_missing_ids(self):
        self.adapter._port_provider = lambda: [port_info("COM1", 0x1234), port_info("COM2", None), port_info("COM8")]
        self.adapter.connect(self.config)
        self.assertEqual(self.serial.settings["port"], "COM8")

    def test_auto_selection_does_not_probe_zero_or_multiple_candidates(self):
        for candidates in ([], [port_info("COM4"), port_info("COM5")]):
            with self.subTest(candidates=candidates):
                self.adapter._port_provider = lambda: candidates
                with self.assertRaises(HardwareError):
                    self.adapter.connect(self.config)
                self.factory.assert_not_called()
                self.assertEqual(self.serial.commands, [])

    def test_explicit_port_is_trimmed_and_still_requires_identity(self):
        self.adapter._port_provider = mock.Mock(side_effect=AssertionError("must not enumerate"))
        self.serial.identity = b"OTHER POWER SUPPLY"
        with self.assertRaisesRegex(HardwareError, "身份不匹配"):
            self.adapter.connect(replace(self.config, port="  COM9  "))
        self.assertEqual(self.serial.settings["port"], "COM9")
        self.assertEqual(self.serial.commands, [b"*IDN?"])
        self.assertTrue(self.serial.closed)

    def test_identity_accepts_documented_and_compact_single_channel_formats(self):
        for identity in (b"KORAD KA3003D V5.2 SN:12345678", b"KORADKA3005PV2.0", b"KORAD KA6003P V7.0\r\n"):
            with self.subTest(identity=identity):
                self.serial.identity = identity
                self.adapter.connect(self.config)
                self.assertTrue(self.adapter.is_connected)

    def test_identity_rejects_multichannel_non_ascii_and_trailing_junk(self):
        for identity in (b"KORAD KA3305P V2.0", b"KORAD KA6003P V7.0 garbage", b"KORAD KA6003P V7.0\x80", b"KORAD KA6003P"):
            with self.subTest(identity=identity):
                self.serial.identity = identity
                with self.assertRaises(HardwareError):
                    self.adapter.connect(self.config)
                self.assertFalse(self.adapter.is_connected)
                self.assertTrue(self.serial.closed)

    def test_fragmented_identity_is_collected_before_output_command(self):
        self.serial.identity_chunks = [(0.01, b"KORAD KA60"), (0.07, b"03P V7.0"), (0.13, b" SN:1234")]
        self.adapter.connect(self.config)
        self.assertFalse(self.adapter.set_output(False))

    def test_residual_identity_is_rejected_before_output(self):
        self.adapter.connect(self.config)
        self.serial.events.append((self.clock.now, b"stale identity"))
        with self.assertRaisesRegex(HardwareError, "残留"):
            self.adapter.set_output(True)
        self.assertNotIn(b"OUT1", self.serial.commands)
        self.assertFalse(self.adapter.is_connected)

    def test_multi_byte_status_is_rejected(self):
        self.adapter.connect(self.config)
        self.serial.status = b"64"
        with self.assertRaisesRegex(HardwareError, "长度异常"):
            self.adapter.read_output()

    def test_delayed_extra_status_byte_is_rejected(self):
        self.adapter.connect(self.config)
        self.serial.events.append((self.clock.now + 0.05, b"x"))
        with self.assertRaisesRegex(HardwareError, "长度异常"):
            self.adapter.read_output()

    def test_short_write_and_write_timeout_invalidate_connection(self):
        self.adapter.connect(self.config)
        self.serial.short_write = 2
        with self.assertRaisesRegex(HardwareError, "写入不完整"):
            self.adapter.set_output(True)
        self.assertFalse(self.adapter.is_connected)
        self.serial.short_write = None
        self.adapter.connect(self.config)
        self.serial.pending_write = 4
        start = self.clock.now
        with self.assertRaisesRegex(HardwareError, "发送超时"):
            self.adapter.set_output(False)
        self.assertLessEqual(self.clock.now - start, 1.002)
        self.assertFalse(self.adapter.is_connected)

    def test_empty_response_and_continuous_fragments_have_total_timeout(self):
        self.serial.identity = b""
        with self.assertRaisesRegex(HardwareError, "超时"):
            self.adapter.connect(self.config)
        self.serial.identity_chunks = [(i / 100, b"x") for i in range(1, 120)]
        start = self.clock.now
        with self.assertRaisesRegex(HardwareError, "超时"):
            self.adapter.connect(self.config)
        self.assertLessEqual(self.clock.now - start, 1.002)

    def test_readback_mismatch_disconnects_without_reporting_success(self):
        self.adapter.connect(self.config)
        self.serial.status = b"\x00"
        with self.assertRaisesRegex(HardwareError, "回读不一致"):
            self.adapter.set_output(True)
        self.assertFalse(self.adapter.is_connected)
        self.assertTrue(self.serial.closed)

    def test_empty_status_after_output_obeys_shared_timeout(self):
        self.adapter.connect(self.config)
        self.serial.status = b""
        start = self.clock.now
        with self.assertRaisesRegex(HardwareError, "超时"):
            self.adapter.set_output(True)
        self.assertLessEqual(self.clock.now - start, 1.002)
        self.assertTrue(self.serial.output, "failed confirmation does not prove the physical output is OFF")
        self.assertFalse(self.adapter.is_connected)

    def test_serial_resource_error_is_hardware_error(self):
        self.adapter.connect(self.config)
        self.serial.error_code = self.serial.ResourceError
        with self.assertRaisesRegex(HardwareError, "串口错误"):
            self.adapter.set_output(False)
        self.assertFalse(self.adapter.is_connected)

    def test_open_setting_and_config_errors_do_not_send_output(self):
        for kind in ("fail_open", "fail_setting"):
            with self.subTest(kind=kind):
                setattr(self.serial, kind, True)
                with self.assertRaises(HardwareError):
                    self.adapter.connect(self.config)
                setattr(self.serial, kind, False)
        with self.assertRaises(HardwareError):
            self.adapter.connect(replace(self.config, timeout_ms=0))
        self.assertEqual(self.serial.commands, [])

    def test_unconnected_calls_and_non_bool_output_fail(self):
        for operation in (self.adapter.read_output, lambda: self.adapter.set_output(False)):
            with self.assertRaisesRegex(HardwareError, "未连接"):
                operation()
        self.adapter.connect(self.config)
        with self.assertRaises(HardwareError):
            self.adapter.set_output(1)

    def test_disconnect_only_releases_port(self):
        self.adapter.connect(self.config)
        self.adapter.set_output(True)
        before = list(self.serial.commands)
        self.adapter.disconnect()
        self.assertEqual(self.serial.commands, before)
        self.assertTrue(self.serial.output)

    def test_factory_and_simulation_never_construct_serial(self):
        with mock.patch("PyQt5.QtSerialPort.QSerialPort", side_effect=AssertionError("real serial forbidden")):
            adapter = create_led_power_adapter_for_backend(BackendConfig(simulation_mode=True))
            self.assertIsInstance(adapter, SimulatedLedPowerAdapter)
            self.assertIsInstance(adapter, LedPowerAdapter)
            adapter.connect(self.config)
            self.assertFalse(adapter.read_output())
            self.assertTrue(adapter.set_output(True))
            adapter.disconnect()
            with self.assertRaises(HardwareError):
                adapter.read_output()
            adapter.connect(self.config)
            self.assertTrue(adapter.read_output(), "disconnect/reconnect must not silently alter output")
            self.assertFalse(adapter.set_output(False))
            real = create_led_power_adapter_for_backend(BackendConfig(simulation_mode=False))
            self.assertIsInstance(real, KoradLedPowerAdapter)
            self.assertFalse(real.is_connected)

    def test_simulation_works_when_qt_serial_module_is_unavailable(self):
        with mock.patch.dict("sys.modules", {"PyQt5.QtSerialPort": None}):
            adapter = create_led_power_adapter_for_backend(BackendConfig(simulation_mode=True))
            adapter.connect(self.config)
            self.assertTrue(adapter.set_output(True))
            self.assertFalse(adapter.set_output(False))
            with self.assertRaises(HardwareError):
                adapter.connect(replace(self.config, baud_rate=0))
            self.assertFalse(adapter.is_connected)


if __name__ == "__main__":
    unittest.main()
