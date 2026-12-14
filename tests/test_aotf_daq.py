from __future__ import annotations

import io
import sys
from contextlib import nullcontext
from dataclasses import replace
from threading import Event
from types import ModuleType, SimpleNamespace

import numpy as np
import pytest

from sim_control import adapters, ni_static_port
from sim_control.aotf_daq import AotfDaq, wrap_aotf_daq
from sim_control.errors import HardwareError
from sim_control.models import AppConfig
from sim_control.sim_adapters import SimulatedDaqAdapter
from sim_control.waveform import NIDaqWaveformBuilder


class FakeCalibration:
    ao_channel = "ao0"

    def __init__(self, commissioned=True):
        self.commissioned = commissioned

    def off_voltage(self, *, simulation):
        if not (simulation or self.commissioned):
            raise ValueError("verify BLK first")
        return 0.0 if simulation else 4.7

    def active_high(self, wavelength_nm, *, simulation):
        return simulation or wavelength_nm != 488

    def voltage_for(self, wavelength_nm, percent, *, simulation):
        if percent == 0:
            return self.off_voltage(simulation=simulation)
        return float(percent) * 0.04


def build_pair(*, simulation=True, commissioned=True, native=None):
    cfg = AppConfig()
    cfg.aotf = FakeCalibration(commissioned)
    cfg.backend.simulation_mode = simulation
    fake = SimulatedDaqAdapter() if native is None else native
    return AotfDaq(fake, cfg), fake, cfg


def test_v25_passthrough_and_uncommissioned_hardware_never_writes():
    fake = SimulatedDaqAdapter()
    assert wrap_aotf_daq(fake, AppConfig()) is fake
    daq, fake, cfg = build_pair(simulation=False, commissioned=False)
    assert daq.off()
    daq.set_all_low(cfg.daq.device_name)
    with pytest.raises((ValueError, HardwareError)):
        daq.set_live(405, 1)
    with pytest.raises((ValueError, HardwareError)):
        daq.begin_record(405, 50)
    with pytest.raises((ValueError, HardwareError)):
        daq.set_line(cfg.daq.device_name, 0, high=True)
    assert not daq.shutdown_pending
    assert fake.aotf_calls == []


def test_live_power_changes_and_dark_zero_percent():
    daq, fake, cfg = build_pair()
    dev = cfg.daq.device_name
    assert daq.set_live(488, 50)
    assert not daq.shutdown_pending
    assert fake.aotf_calls == [("gate", dev, 0), ("ao0", dev, 2.0), ("gate", dev, 1 << 10)]
    fake.aotf_calls.clear()
    assert daq.set_live(488, 50)
    assert fake.aotf_calls == []
    assert daq.set_live(488, 25)
    assert fake.aotf_calls == [("ao0", dev, 1.0)]
    fake.aotf_calls.clear()
    assert daq.set_live(488, 0)
    assert fake.aotf_calls == [("gate", dev, 0), ("ao0", dev, 0.0)]
    fake.aotf_calls.clear()
    assert daq.off()
    assert fake.aotf_calls == [("gate", dev, 0), ("ao0", dev, 0.0), ("close",)]


def test_live_cancel_during_write_clears_immediately():
    class CancelDuringWrite(SimulatedDaqAdapter):
        def write_aotf_static(self, *args, **kw):
            result = super().write_aotf_static(*args, **kw)
            if kw["mask"] != kw["off_mask"]:
                kw["cancel_event"].set()
            return result

    daq, fake, cfg = build_pair(native=CancelDuringWrite())
    dev = cfg.daq.device_name
    assert not daq.set_live(488, 50, cancel_event=Event())
    assert fake.aotf_calls[-3:] == [("gate", dev, 0), ("ao0", dev, 0.0), ("close",)]
    assert not daq.shutdown_pending


def test_failed_shutdown_latches_until_explicit_retry():
    class FlakyClose(SimulatedDaqAdapter):
        fail = True

        def close_aotf_static(self):
            if self.fail:
                raise HardwareError("close not acknowledged")
            super().close_aotf_static()

    daq, fake, cfg = build_pair(native=FlakyClose())
    daq.set_live(488, 10)
    with pytest.raises(HardwareError, match="not confirmed"):
        daq.off()
    assert daq.shutdown_pending
    with pytest.raises(HardwareError, match="Retry"):
        daq.set_live(488, 20)
    fake.fail = False
    daq.set_all_low(cfg.daq.device_name)
    assert daq.shutdown_pending
    with pytest.raises(HardwareError, match="Retry"):
        daq.begin_record(488, 40)
    assert daq.off()
    assert not daq.shutdown_pending


@pytest.mark.parametrize("percent", [0, 50])
def test_record_mixed_polarity_preserves_non_gate_timing_and_snapshot(percent):
    daq, fake, cfg = build_pair(simulation=False)
    dev = cfg.daq.device_name
    off_mask = 1 << 10
    plan = NIDaqWaveformBuilder().build_widefield(cfg.daq, cfg.timing, 2000, 488)
    raw = plan.packed_port_values.copy()
    daq.set_live(405, 25)
    daq.begin_record(488, percent)
    assert fake.aotf_calls[-3:] == [("gate", dev, off_mask), ("ao0", dev, 4.7), ("close",)]
    with pytest.raises(HardwareError, match="using"):
        daq.set_live(488, 30)
    fake.aotf_calls.clear()
    for _ in range(2):
        daq.set_all_low(dev)
        daq.play_waveform(dev, plan)
        gate_before, ao_before, playback, gate_after, ao_after = fake.aotf_calls[-5:]
        assert gate_before == gate_after == ("gate", dev, off_mask)
        assert ao_before == ("ao0", dev, 2.0 if percent else 4.7)
        assert ao_after == ("ao0", dev, 4.7)
        np.testing.assert_array_equal(playback[2].packed_port_values, raw ^ np.uint32(off_mask) if percent
                                      else raw | np.uint32(off_mask))
        np.testing.assert_array_equal(plan.packed_port_values, raw)
    daq.end_record()
    with pytest.raises(HardwareError, match="snapshot"):
        daq.play_waveform(dev, plan)


def test_record_rejects_extra_gate_and_outside_exposure():
    daq, fake, cfg = build_pair()
    daq.begin_record(488, 50)
    waveform = NIDaqWaveformBuilder().build_widefield(cfg.daq, cfg.timing, 2000, 488)
    for invalid, why in ((1 << 9, "second"), (1 << 10, "outside")):
        packed = waveform.packed_port_values.copy()
        packed[0] |= np.uint32(invalid)
        with pytest.raises(HardwareError, match=why):
            daq.play_waveform(cfg.daq.device_name, replace(waveform, packed_port_values=packed))
    assert not any(c[0] == "waveform" for c in fake.aotf_calls)


def test_laser_pulses_never_bypass_interlock():
    daq, fake, cfg = build_pair(simulation=False)
    dev = cfg.daq.device_name
    with pytest.raises(HardwareError, match="disabled"):
        daq.pulse_line(dev, 10, 0.001)
    assert fake.aotf_calls == []
    daq.set_line(dev, 0, high=True)
    assert fake.aotf_calls[-1] == ("gate", dev, (1 << 10) | 1)
    daq.set_line(dev, 0, high=False)
    assert fake.aotf_calls[-3:] == [("gate", dev, 1 << 10), ("ao0", dev, 4.7), ("close",)]


def _fake_task_type(calls, *, fail_off=False):
    class Task:
        def __init__(self):
            self.kind = None
            self.do_channels = SimpleNamespace(add_do_chan=self.setup_do)
            self.ao_channels = SimpleNamespace(add_ao_voltage_chan=self.setup_ao)

        def setup_do(self, name, *, line_grouping):
            self.kind = "gate"
            calls.append((self.kind, name))

        def setup_ao(self, name, *, min_val, max_val):
            self.kind = "ao0"
            calls.append((self.kind, name, min_val, max_val))

        def write(self, value, *, auto_start, timeout):
            calls.append((self.kind, value))
            if fail_off and self.kind == "gate" and len([c for c in calls if c == ("gate", value)]) > 1:
                raise RuntimeError("gate clear failed")
            return 1

        def close(self):
            calls.append(("close", self.kind))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    return Task


def test_static_child_owns_both_outputs_and_same_gate_update_only_touches_ao(monkeypatch):
    calls = []
    driver = ModuleType("nidaqmx")
    driver.Task = _fake_task_type(calls)
    monkeypatch.setitem(sys.modules, "nidaqmx", driver)
    monkeypatch.setitem(sys.modules, "nidaqmx.constants", SimpleNamespace(
        LineGrouping=SimpleNamespace(CHAN_FOR_ALL_LINES=1)))
    monkeypatch.setattr(ni_static_port, "_acquire_driver_mutex", lambda: lambda: None)
    commands = [
        dict(operation="create"), dict(operation="configure", device_name="Fake1"),
        dict(operation="aotf", mask=0, voltage=2.0),
        dict(operation="aotf", mask=0, voltage=3.0),
        dict(operation="aotf", mask=1 << 10, voltage=4.7), dict(operation="close"),
    ]
    stencil = dict(off_mask=1 << 10, off_voltage=4.7)
    stdin = io.BytesIO(b"".join(ni_static_port._encode_frame(dict(id=i, **stencil, **command))
                                for i, command in enumerate(commands)))
    stdout = io.BytesIO()
    ni_static_port._serve(stdin, stdout)
    assert all(ni_static_port._decode_frame(line)["ok"]
               for line in stdout.getvalue().splitlines(keepends=True))
    assert calls == [
        ("gate", "Fake1/port0"), ("gate", 1 << 10),
        ("ao0", "Fake1/ao0", 0.0, 5.0), ("ao0", 2.0), ("gate", 0),
        ("ao0", 3.0), ("gate", 1 << 10), ("ao0", 4.7), ("close", "ao0"), ("close", "gate"),
    ]


@pytest.mark.parametrize("fail_off", [False, True])
def test_real_adapter_formal_order_with_fake_driver(monkeypatch, fail_off):
    calls = []
    monkeypatch.setattr(adapters, "nidaqmx", SimpleNamespace(Task=_fake_task_type(calls, fail_off=fail_off)))
    monkeypatch.setattr(adapters, "ni_driver_access", nullcontext)
    monkeypatch.setattr(adapters, "LineGrouping", SimpleNamespace(CHAN_FOR_ALL_LINES=1))
    ni = adapters.NIDaqAdapter()
    monkeypatch.setattr(ni, "play_waveform", lambda *a, **k: calls.append(("waveform",)))
    cfg = AppConfig()
    plan = NIDaqWaveformBuilder().build_widefield(cfg.daq, cfg.timing, 2000, 488)

    def run():
        ni.play_aotf_waveform("Fake1", plan, off_mask=1 << 10, off_voltage=4.7, voltage=2.0)

    if fail_off:
        with pytest.raises(HardwareError, match="gate clear failed"):
            run()
    else:
        run()
    assert calls == [
        ("gate", "Fake1/port0"), ("gate", 1 << 10), ("close", "gate"),
        ("ao0", "Fake1/ao0", 0.0, 5.0), ("ao0", 2.0), ("waveform",),
        ("gate", "Fake1/port0"), ("gate", 1 << 10), ("close", "gate"),
        ("ao0", 4.7), ("close", "ao0"),
    ]



@pytest.mark.parametrize("kind", ["sim9", "widefield", "z-scan"])
def test_formal_waveform_gates_match_existing_camera_exposure_for_each_builder(kind):
    daq, fake, cfg = build_pair(simulation=False)
    builder = NIDaqWaveformBuilder()
    if kind == "sim9":
        plan = builder.build(cfg.daq, cfg.timing, 488, 1800)
    elif kind == "widefield":
        plan = builder.build_widefield(cfg.daq, cfg.timing, 1800, 488)
    else:
        plan = builder.build_z_scan(cfg.daq, cfg.timing, 1800, 488)
    daq.begin_record(488, 40)
    daq.play_waveform(cfg.daq.device_name, plan)
    playback = [c[2] for c in fake.aotf_calls if c[0] == "waveform"][-1]
    samples = playback.packed_port_values
    on = (samples & np.uint32(1 << 10)) == 0
    expected = np.zeros(samples.shape, dtype=bool)
    for start, end in zip(plan.metadata["frame_start_samples"], plan.metadata["frame_end_samples"], strict=True):
        expected[start:end] = True
    np.testing.assert_array_equal(on, expected)
    np.testing.assert_array_equal(samples & np.uint32(0xFFFFFFFF ^ (1 << 10)),
                                  plan.packed_port_values & np.uint32(0xFFFFFFFF ^ (1 << 10)))
    daq.end_record()


def test_rejected_record_handoff_does_not_leave_live_on():
    daq, fake, cfg = build_pair()
    dev = cfg.daq.device_name
    daq.set_live(488, 50)
    with pytest.raises(HardwareError, match="outside"):
        daq.begin_record(488, 101)
    assert fake.aotf_calls[-3:] == [("gate", dev, 0), ("ao0", dev, 0.0), ("close",)]


def test_static_child_attempts_ao_off_even_when_gate_write_fails(monkeypatch):
    calls = []
    driver = ModuleType("nidaqmx")
    driver.Task = _fake_task_type(calls, fail_off=True)
    monkeypatch.setitem(sys.modules, "nidaqmx", driver)
    monkeypatch.setitem(sys.modules, "nidaqmx.constants", SimpleNamespace(
        LineGrouping=SimpleNamespace(CHAN_FOR_ALL_LINES=1)))
    monkeypatch.setattr(ni_static_port, "_acquire_driver_mutex", lambda: lambda: None)
    commands = [
        dict(operation="create"), dict(operation="configure", device_name="Fake1"),
        dict(operation="aotf", mask=0, voltage=2.0), dict(operation="aotf", mask=1 << 10, voltage=4.7),
    ]
    stencil = dict(off_mask=1 << 10, off_voltage=4.7)
    stdin = io.BytesIO(b"".join(ni_static_port._encode_frame(dict(id=i, **stencil, **command))
                                for i, command in enumerate(commands)))
    stdout = io.BytesIO()
    with pytest.raises(RuntimeError, match="gate clear failed"):
        ni_static_port._serve(stdin, stdout)
    assert not ni_static_port._decode_frame(stdout.getvalue().splitlines(keepends=True)[-1])["ok"]
    assert calls[4:8] == [("gate", 0), ("gate", 1 << 10), ("ao0", 4.7), ("gate", 1 << 10)]



def test_lost_live_child_attempts_both_clears_without_releasing_latch():
    closed = Event()

    class LostChild(SimulatedDaqAdapter):
        alive = True

        def aotf_static_alive(self, device):
            return self.alive

        def close_aotf_static(self):
            super().close_aotf_static()
            closed.set()

    daq, fake, cfg = build_pair(simulation=False, native=LostChild())
    dev = cfg.daq.device_name
    daq.set_live(488, 50)
    daq.check_live_health()
    fake.alive = False
    with pytest.raises(HardwareError, match="静态输出子进程"):
        daq.check_live_health()
    assert closed.wait(2)
    assert fake.aotf_calls[-3:] == [("gate", dev, 1 << 10), ("ao0", dev, 4.7), ("close",)]
    assert daq.shutdown_pending
    daq.check_live_health()  # do not spam alerts for the already-latched fault
    with pytest.raises(HardwareError, match="Retry"):
        daq.set_live(488, 50)
    assert daq.off()
    assert not daq.shutdown_pending


def test_live_health_tick_skips_busy_wrapper_and_dark_output():
    from threading import Thread

    dark, _, _ = build_pair(simulation=False)
    dark.set_live(488, 0)
    dark.check_live_health()  # fake has no process: not required while dark
    assert not dark.shutdown_pending

    entered = Event()
    resume = Event()
    done = Event()

    class SlowWrite(SimulatedDaqAdapter):
        def write_aotf_static(self, *args, **kwargs):
            entered.set()
            resume.wait(2)
            return super().write_aotf_static(*args, **kwargs)

    daq, _, _ = build_pair(simulation=False, native=SlowWrite())
    write = Thread(target=lambda: daq.set_live(488, 50))
    write.start()
    assert entered.wait(1)
    tick = Thread(target=lambda: (daq.check_live_health(), done.set()))
    tick.start()
    try:
        assert done.wait(0.5)
    finally:
        resume.set()
        write.join(3)
        tick.join(3)


def test_static_child_tries_both_shutdown_writes_on_eof(monkeypatch):
    calls = []
    driver = ModuleType("nidaqmx")
    driver.Task = _fake_task_type(calls)
    monkeypatch.setitem(sys.modules, "nidaqmx", driver)
    monkeypatch.setitem(sys.modules, "nidaqmx.constants", SimpleNamespace(
        LineGrouping=SimpleNamespace(CHAN_FOR_ALL_LINES=1)))
    monkeypatch.setattr(ni_static_port, "_acquire_driver_mutex", lambda: lambda: None)
    commands = [
        dict(operation="create"), dict(operation="configure", device_name="Fake1"),
        dict(operation="aotf", mask=0, voltage=2.0),
    ]
    stencil = dict(off_mask=1 << 10, off_voltage=4.7)
    stdin = io.BytesIO(b"".join(ni_static_port._encode_frame(dict(id=i, **stencil, **command))
                                for i, command in enumerate(commands)))
    ni_static_port._serve(stdin, io.BytesIO())  # no close command: parent disappeared
    assert calls[-4:] == [("gate", 1 << 10), ("ao0", 4.7), ("close", "gate"), ("close", "ao0")]


def test_adjustment_between_child_exit_and_heartbeat_never_reopens_with_light(monkeypatch):
    port = ni_static_port.NIStaticPort()
    port._session = SimpleNamespace(process=SimpleNamespace(poll=lambda: 1))
    port._device_name = "Dev1"
    monkeypatch.setattr(port, "open", lambda *_a, **_kw: pytest.fail("reopened a failed Live task"))
    with pytest.raises(HardwareError, match="失联"):
        port.write_aotf("Dev1", off_mask=0, mask=1 << 10, off_voltage=0.0, voltage=1.5)
