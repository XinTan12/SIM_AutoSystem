"""KA 协议回归；仅注入假串口，不连接真实电源。"""

from __future__ import annotations

import unittest
from dataclasses import replace
from threading import Event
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
        self.voltage = b"9.00"
        self.current = b"1.000"
        self.ovp = False
        self.ocp = False
        self.other_status_bits = 0x10
        self.responses = {}
        self.before_write = None
        self.after_write = None
        self.ignore_commands = set()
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
        if self.before_write is not None:
            self.before_write(command)
        if self.short_write is not None:
            return self.short_write
        if command == b"*IDN?":
            if self.identity_chunks is None:
                self.buffer += self.identity
            else:
                self.events.extend((self.clock.now + delay, chunk) for delay, chunk in self.identity_chunks)
        elif command in (b"OUT0", b"OUT1"):
            if command not in self.ignore_commands:
                self.output = command == b"OUT1"
        elif command.startswith(b"VSET1:"):
            if command not in self.ignore_commands:
                self.voltage = command.removeprefix(b"VSET1:")
        elif command.startswith(b"ISET1:"):
            if command not in self.ignore_commands:
                self.current = command.removeprefix(b"ISET1:")
        elif command in (b"OVP0", b"OVP1"):
            if command not in self.ignore_commands:
                self.ovp = command == b"OVP1"
        elif command in (b"OCP0", b"OCP1"):
            if command not in self.ignore_commands:
                self.ocp = command == b"OCP1"
        elif command == b"VSET1?":
            self.buffer += self.responses.get(command, self.voltage)
        elif command == b"ISET1?":
            self.buffer += self.responses.get(command, self.current)
        elif command == b"STATUS?":
            status = self.other_status_bits | (0x40 if self.output else 0) | (0x80 if self.ovp else 0) | (0x20 if self.ocp else 0)
            self.buffer += bytes([status]) if self.status is None else self.status
        else:
            raise AssertionError(f"Forbidden command: {command!r}")
        if self.after_write is not None:
            self.after_write(command)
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
    PREPARE_COMMANDS = [
        b"OUT0", b"STATUS?", b"VSET1:2.70", b"ISET1:0.300", b"OVP1", b"OCP1",
        b"VSET1?", b"ISET1?", b"STATUS?",
    ]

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
        self.assertEqual(self.serial.commands, [b"*IDN?", b"OUT0", b"STATUS?"] + self.PREPARE_COMMANDS + [b"OUT1", b"STATUS?", b"OUT0", b"STATUS?"])
        self.assertTrue(self.serial.closed)
        self.assertFalse(self.adapter.is_connected)
        for before, after in zip(self.serial.command_times, self.serial.command_times[1:]):
            self.assertGreaterEqual(after - before, 0.099)
        self.assertEqual(self.serial.settings, dict(port="COM4", baud=9600, bits=8, parity=0, stop=1, flow=0, mode=3))

    def test_unambiguous_raw_status_bytes_use_bit_six_without_stripping(self):
        self.adapter.connect(self.config)
        for value in range(256):
            if value == 0x3F:
                continue
            with self.subTest(value=value):
                self.serial.status = bytes([value])
                self.assertEqual(self.adapter.read_output(), bool(value & 0x40))

    def test_prepare_verifies_off_then_settings_and_protection_without_on(self):
        self.serial.output = True
        self.adapter.connect(self.config)
        self.assertFalse(self.adapter.prepare_output())
        self.assertEqual(self.serial.commands, [b"*IDN?"] + self.PREPARE_COMMANDS)
        self.assertFalse(self.serial.output)
        self.assertEqual((self.serial.voltage, self.serial.current), (b"2.70", b"0.300"))
        self.assertTrue(self.serial.ovp and self.serial.ocp)
        self.assertTrue(self.adapter.is_connected)

    def test_each_on_reapplies_configuration_after_panel_changes(self):
        self.adapter.connect(self.config)
        self.adapter.set_output(True)
        self.serial.voltage, self.serial.current = b"20.00", b"2.000"
        self.serial.ovp = self.serial.ocp = False
        start = len(self.serial.commands)
        self.assertTrue(self.adapter.set_output(True))
        self.assertEqual(self.serial.commands[start:], self.PREPARE_COMMANDS + [b"OUT1", b"STATUS?"])
        self.assertEqual((self.serial.voltage, self.serial.current), (b"2.70", b"0.300"))
        self.assertTrue(self.serial.ovp and self.serial.ocp)

    def test_connected_configuration_is_a_snapshot(self):
        self.adapter.connect(self.config)
        self.config.voltage_v = 19.0
        self.config.current_a = 1.2
        self.config.ovp_enabled = self.config.ocp_enabled = False
        self.adapter.prepare_output()
        self.assertEqual(self.serial.commands, [b"*IDN?"] + self.PREPARE_COMMANDS)

    def test_explicit_disabled_protection_is_written_and_verified(self):
        self.serial.ovp = self.serial.ocp = True
        self.adapter.connect(replace(self.config, voltage_v=3.21, current_a=0.123, ovp_enabled=False, ocp_enabled=False))
        self.assertTrue(self.adapter.set_output(True))
        self.assertIn(b"VSET1:3.21", self.serial.commands)
        self.assertIn(b"ISET1:0.123", self.serial.commands)
        self.assertIn(b"OVP0", self.serial.commands)
        self.assertIn(b"OCP0", self.serial.commands)
        self.assertFalse(self.serial.ovp or self.serial.ocp)

    def test_invalid_working_parameters_do_not_block_connect_or_shutdown_off(self):
        for changes in (
            dict(voltage_v=float("nan")), dict(current_a=0.3001), dict(ovp_enabled=1),
        ):
            with self.subTest(changes=changes):
                self.setUp()
                config = replace(self.config, **changes)
                self.serial.output = True
                self.adapter.connect(config)
                with self.assertRaisesRegex(HardwareError, "校验工作参数"):
                    self.adapter.prepare_output()
                self.assertEqual(self.serial.commands, [b"*IDN?", b"OUT0", b"STATUS?"])
                self.assertFalse(self.serial.output)
                self.adapter.connect(config)
                cancelled = Event()
                cancelled.set()
                self.assertFalse(self.adapter.set_output(False, cancelled))
                self.assertEqual(self.serial.commands[-3:], [b"*IDN?", b"OUT0", b"STATUS?"])

    def test_each_prepare_and_on_command_failure_attempts_off_and_disconnects(self):
        for fail_index in range(1, 12):
            with self.subTest(fail_index=fail_index):
                self.setUp()
                self.serial.output = True
                self.adapter.connect(self.config)
                count = 0
                def fail_one_command(command):
                    nonlocal count
                    count += 1
                    if count == fail_index:
                        raise OSError(f"injected stage {fail_index}")
                self.serial.before_write = fail_one_command
                with self.assertRaisesRegex(HardwareError, f"injected stage {fail_index}"):
                    self.adapter.set_output(True)
                if fail_index <= len(self.PREPARE_COMMANDS):
                    self.assertNotIn(b"OUT1", self.serial.commands)
                self.assertEqual(self.serial.commands[-2:], [b"OUT0", b"STATUS?"])
                self.assertFalse(self.serial.output)
                self.assertFalse(self.adapter.is_connected)

    def test_off_must_be_confirmed_before_any_setpoint_or_protection_write(self):
        self.serial.output = True
        self.serial.ignore_commands.add(b"OUT0")
        self.adapter.connect(self.config)
        with self.assertRaisesRegex(HardwareError, "回读不一致.*手动确认"):
            self.adapter.set_output(True)
        self.assertTrue(self.serial.output)
        self.assertTrue(all(command in (b"*IDN?", b"OUT0", b"STATUS?") for command in self.serial.commands))
        self.assertFalse(self.adapter.is_connected)

    def test_ignored_setting_or_protection_command_prevents_on(self):
        for command in (b"VSET1:2.70", b"ISET1:0.300", b"OVP1", b"OCP1"):
            with self.subTest(command=command):
                self.setUp()
                self.serial.ignore_commands.add(command)
                self.adapter.connect(self.config)
                with self.assertRaisesRegex(HardwareError, "回读不一致"):
                    self.adapter.set_output(True)
                self.assertNotIn(b"OUT1", self.serial.commands)
                self.assertFalse(self.serial.output)

    def test_setpoint_readback_accepts_decimal_equivalence_and_unrelated_status_bits(self):
        self.adapter.connect(self.config)
        self.serial.responses = {b"VSET1?": b" 002.7000\r\n", b"ISET1?": b"\t0.30000\n"}
        self.serial.other_status_bits = 0x15
        self.assertTrue(self.adapter.set_output(True))

    def test_bad_or_inexact_setpoint_readback_prevents_on(self):
        cases = (
            (b"VSET1?", b"nan"), (b"VSET1?", b"+2.70"), (b"VSET1?", b"-2.70"),
            (b"VSET1?", b"2.7e0"), (b"VSET1?", b"2.70\x00"), (b"VSET1?", b"2.70\xff"),
            (b"VSET1?", b"2.70001"), (b"ISET1?", b"0.300001"), (b"ISET1?", b"????\r\n"),
            (b"VSET1?", b""),
        )
        for command, response in cases:
            with self.subTest(command=command, response=response):
                self.setUp()
                self.adapter.connect(self.config)
                self.serial.responses[command] = response
                with self.assertRaises(HardwareError):
                    self.adapter.set_output(True)
                self.assertNotIn(b"OUT1", self.serial.commands)
                self.assertFalse(self.serial.output)
                self.assertFalse(self.adapter.is_connected)

    def test_cancellation_during_each_prepare_stage_never_sends_on(self):
        for cancel_index in range(1, 10):
            with self.subTest(cancel_index=cancel_index):
                self.setUp()
                self.adapter.connect(self.config)
                cancelled = Event()
                count = 0
                def cancel_after_command(command):
                    nonlocal count
                    count += 1
                    if count == cancel_index:
                        cancelled.set()
                self.serial.after_write = cancel_after_command
                with self.assertRaisesRegex(HardwareError, "已取消"):
                    self.adapter.set_output(True, cancelled)
                self.assertNotIn(b"OUT1", self.serial.commands)
                self.assertFalse(self.serial.output)
                self.assertFalse(self.adapter.is_connected)

    def test_already_cancelled_prepare_still_confirms_off_without_setting_parameters(self):
        self.serial.output = True
        self.adapter.connect(self.config)
        cancelled = Event()
        cancelled.set()
        with self.assertRaisesRegex(HardwareError, "已取消"):
            self.adapter.prepare_output(cancelled)
        self.assertEqual(self.serial.commands, [b"*IDN?", b"OUT0", b"STATUS?"])
        self.assertFalse(self.serial.output)

    def test_cancel_during_final_on_pacing_prevents_actual_write(self):
        self.adapter.connect(self.config)
        cancelled = Event()
        original_prepare = self.adapter._prepare_output
        def prepare_then_delay(event):
            original_prepare(event)
            self.adapter._next_command_at = self.clock.now + 0.5
            self.adapter._sleep = cancel_during_sleep
        def cancel_during_sleep(seconds):
            self.clock.sleep(seconds)
            cancelled.set()
        with mock.patch.object(self.adapter, "_prepare_output", side_effect=prepare_then_delay):
            with self.assertRaisesRegex(HardwareError, "已取消"):
                self.adapter.set_output(True, cancelled)
        self.assertNotIn(b"OUT1", self.serial.commands)
        self.assertFalse(self.serial.output)

    def test_on_confirmation_checks_both_protections_and_cleans_up(self):
        for protection in ("ovp", "ocp"):
            with self.subTest(protection=protection):
                self.setUp()
                self.adapter.connect(self.config)
                def drop_protection(command):
                    if command == b"OUT1":
                        setattr(self.serial, protection, False)
                self.serial.after_write = drop_protection
                with self.assertRaisesRegex(HardwareError, protection.upper() + " 回读不一致"):
                    self.adapter.set_output(True)
                self.assertEqual(self.serial.commands[-4:], [b"OUT1", b"STATUS?", b"OUT0", b"STATUS?"])
                self.assertFalse(self.serial.output)

    def test_on_output_mismatch_is_not_success(self):
        self.adapter.connect(self.config)
        self.serial.ignore_commands.add(b"OUT1")
        with self.assertRaisesRegex(HardwareError, "请求 ON.*实际 OFF"):
            self.adapter.set_output(True)
        self.assertFalse(self.adapter.is_connected)

    def test_on_failure_and_cleanup_failure_preserve_both_errors(self):
        self.adapter.connect(self.config)
        def fail_after_on(command):
            if command == b"OUT1":
                self.serial.ignore_commands.add(b"OUT0")
                self.serial.status = b""
        self.serial.after_write = fail_after_on
        with self.assertRaisesRegex(HardwareError, "超时.*关闭确认失败.*手动确认"):
            self.adapter.set_output(True)
        self.assertTrue(self.serial.output, "unknown output must not be reported as confirmed OFF")
        self.assertEqual(self.serial.commands[-3:], [b"*IDN?", b"OUT0", b"STATUS?"])
        self.assertFalse(self.adapter.is_connected)

    def test_prepare_has_a_separate_bounded_budget_for_multiple_transactions(self):
        self.adapter.connect(self.config)
        self.serial.responses = {b"VSET1?": b"", b"ISET1?": b""}
        def delayed_setpoints(command):
            if command in self.serial.responses:
                value = self.serial.voltage if command == b"VSET1?" else self.serial.current
                self.serial.events.append((self.clock.now + 0.08, value))
        self.serial.after_write = delayed_setpoints
        start = self.clock.now
        self.adapter.prepare_output()
        self.assertGreater(self.clock.now - start, self.config.timeout_ms / 1000)
        self.assertLess(self.clock.now - start, 10 * self.config.timeout_ms / 1000)

    def test_prepare_numeric_query_has_its_own_timeout(self):
        self.adapter.connect(self.config)
        self.serial.responses[b"VSET1?"] = b""
        def endless_fragments(command):
            if command == b"VSET1?":
                self.serial.events.extend((self.clock.now + i / 20, b"1") for i in range(1, 30))
        self.serial.after_write = endless_fragments
        with self.assertRaisesRegex(HardwareError, "核对电压设定值.*超时"):
            self.adapter.prepare_output()
        query_started = self.serial.command_times[-1]
        self.assertLessEqual(self.clock.now - query_started, 1.002)
        self.assertNotIn(b"OUT1", self.serial.commands)

    def test_prepare_total_budget_is_not_extended_by_new_transactions(self):
        self.adapter.connect(self.config)
        start = self.clock.now
        def slow_validation(config):
            self.clock.sleep(9.8)
        with mock.patch("sim_control.config_store.validate_led_power_output_config", side_effect=slow_validation):
            with self.assertRaisesRegex(HardwareError, "超时"):
                self.adapter.prepare_output()
        self.assertLessEqual(self.clock.now - start, 10.002)
        self.assertNotIn(b"OUT1", self.serial.commands)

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
        for identity in (b"KORAD KA3003D V5.2 SN:12345678", b"KORADKA3005PV2.0", b"KORAD KA6003P V7.0\r\n", b"KORAD KA3005PS V1.4 SN:02899547"):
            with self.subTest(identity=identity):
                self.serial.identity = identity
                self.adapter.connect(self.config)
                self.assertTrue(self.adapter.is_connected)

    def test_identity_rejects_multichannel_non_ascii_and_trailing_junk(self):
        for identity in (b"KORAD KA3305P V2.0", b"KORAD KA6003P V7.0 garbage", b"KORAD KA6003P V7.0\x80", b"KORAD KA6003P", b"KORAD KA6003PS V7.0", b"KORAD KA3005DS V1.4", b"KORAD KA3005PS V1.4 garbage"):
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

    def test_delayed_question_mark_error_never_becomes_confirmed_off(self):
        self.adapter.connect(self.config)
        self.serial.status = b"?"
        self.serial.events.append((self.clock.now + 0.25, b"???\r\n"))
        with self.assertRaisesRegex(HardwareError, "0x3F.*未知"):
            self.adapter.read_output()
        self.assertFalse(self.adapter.is_connected)

    def test_complete_question_mark_error_is_rejected(self):
        self.adapter.connect(self.config)
        self.serial.status = b"????\r\n"
        with self.assertRaisesRegex(HardwareError, "长度异常"):
            self.adapter.prepare_output()
        self.assertNotIn(b"OUT1", self.serial.commands)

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

    def test_empty_status_after_on_attempts_verified_off_and_stays_unknown(self):
        self.adapter.connect(self.config)
        def status_after_output(command):
            if command == b"OUT1":
                self.serial.status = b""
            elif command == b"OUT0":
                self.serial.status = None
        self.serial.after_write = status_after_output
        with self.assertRaisesRegex(HardwareError, "超时.*回读确认 OFF"):
            self.adapter.set_output(True)
        self.assertEqual(self.serial.commands[-4:], [b"OUT1", b"STATUS?", b"OUT0", b"STATUS?"])
        self.assertFalse(self.serial.output)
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
