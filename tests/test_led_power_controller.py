from __future__ import annotations

import time
from threading import Event, get_ident

import pytest
from PyQt5.QtCore import QEventLoop, QTimer
from PyQt5.QtWidgets import QApplication

from sim_control.led_power_controller import LedPowerController
from sim_control.models import BackendConfig, LedPowerConfig


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def until(app, predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        app.processEvents()
        if time.monotonic() >= deadline:
            raise AssertionError("Timed out waiting for LED worker")
        time.sleep(0.002)
    app.processEvents()


class FakePower:
    def __init__(self):
        self.is_connected = False
        self.output = True  # Startup must actually switch an initially ON supply off.
        self.calls = []
        self.thread_ids = []
        self.fail_next = False
        self.fail_off = False
        self.fail_next_message = "status timeout"
        self.fail_off_message = "status timeout"
        self.fail_prepare = False
        self.fail_connect = False
        self.fail_disconnect = False
        self.disconnect_entered = Event()
        self.disconnect_gate = Event()
        self.disconnect_gate.set()
        self.prepare_entered = Event()
        self.prepare_gate = Event()
        self.prepare_gate.set()
        self.on_entered = Event()
        self.on_gate = Event()
        self.on_gate.set()

    def _record(self, *call):
        self.calls.append(call)
        self.thread_ids.append(get_ident())

    def connect(self, config):
        self._record("connect", config.port)
        if self.fail_connect:
            raise RuntimeError("connection failed")
        self.is_connected = True

    def disconnect(self):
        self._record("disconnect")
        self.disconnect_entered.set()
        if not self.disconnect_gate.wait(2):
            raise RuntimeError("disconnect timed out")
        self.is_connected = False
        if self.fail_disconnect:
            raise RuntimeError("disconnect failed")

    def prepare_output(self, cancel_event=None):
        self._record("prepare")
        self.set_output(False)
        self.prepare_entered.set()
        deadline = time.monotonic() + 2
        while not self.prepare_gate.wait(0.005):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("preparation cancelled")
            if time.monotonic() >= deadline:
                raise RuntimeError("preparation timed out")
        if cancel_event is not None and cancel_event.is_set():
            raise RuntimeError("preparation cancelled")
        if self.fail_prepare:
            raise RuntimeError("voltage readback mismatch")
        return False

    def set_output(self, enabled, cancel_event=None):
        self._record("set", enabled)
        if enabled:
            self.prepare_output(cancel_event)
            self.output = True  # Model ON reaching the device before a slow readback.
            self.on_entered.set()
            if not self.on_gate.wait(2):
                raise RuntimeError("fake timeout")
        # A write can reach the device before its acknowledgment fails.
        self.output = enabled
        if (self.fail_next and enabled) or (self.fail_off and not enabled):
            self.fail_next = False
            raise RuntimeError(self.fail_next_message if enabled else self.fail_off_message)
        return self.output


@pytest.fixture
def control(app):
    adapter = FakePower()
    created_on = []

    def factory():
        created_on.append(get_ident())
        return adapter

    controller = LedPowerController(LedPowerConfig(), BackendConfig(), adapter_factory=factory)
    yield controller, adapter, created_on
    adapter.prepare_gate.set()
    adapter.on_gate.set()
    adapter.disconnect_gate.set()
    controller.shutdown()
    until(app, lambda: controller.is_shutdown)
    assert not controller._thread.isRunning()


def ready(app, controller):
    assert controller.initialize()
    until(app, lambda: not controller.busy)
    assert controller.output_on is False
    assert controller.is_connected


def test_manual_connection_toggle_and_shutdown_all_use_one_background_thread(app, control):
    controller, adapter, created_on = control
    ready(app, controller)
    assert not controller.initialize()
    assert adapter.output is False
    assert adapter.calls[-2:] == [("prepare",), ("set", False)]
    for expected in (True, False, True):
        assert controller.toggle()
        until(app, lambda: not controller.busy)
        assert controller.output_on is expected
    controller.shutdown()
    until(app, lambda: controller.is_shutdown)
    assert adapter.output is False
    assert not controller.is_connected
    assert adapter.calls[-2:] == [("set", False), ("disconnect",)]
    assert adapter.calls.count(("prepare",)) == 3  # Initialization and each ON, never OFF.
    assert set(adapter.thread_ids) == set(created_on)
    assert len(set(created_on)) == 1
    assert created_on[0] != get_ident()


def test_busy_rejects_repeat_clicks_and_leaves_gui_events_running(app, control):
    controller, adapter, _ = control
    ready(app, controller)
    adapter.on_gate.clear()
    ticks = []
    timer = QTimer()
    timer.setInterval(2)
    timer.timeout.connect(lambda: ticks.append(True))
    timer.start()
    try:
        assert controller.toggle()
        until(app, lambda: adapter.on_entered.is_set() and len(ticks) >= 3)
        assert not controller.toggle()
        assert not controller.initialize()
        assert not controller.disconnect()
        assert controller.output_on is False
        adapter.on_gate.set()
        until(app, lambda: not controller.busy)
        assert adapter.calls.count(("set", True)) == 1
    finally:
        timer.stop()


def test_failed_readback_requires_explicit_connection_before_another_toggle(app, control):
    controller, adapter, _ = control
    errors = []
    controller.error.connect(errors.append)
    ready(app, controller)
    adapter.fail_next = True
    controller.toggle()
    until(app, lambda: not controller.busy)
    assert controller.output_on is None
    assert not controller.is_connected
    assert adapter.output is True
    assert not adapter.is_connected
    assert "status timeout" in errors[-1]
    previous_calls = list(adapter.calls)
    assert not controller.toggle()
    assert not controller.disconnect()
    assert adapter.calls == previous_calls
    assert controller.initialize()
    until(app, lambda: not controller.busy)
    assert controller.output_on is False
    assert adapter.calls[-4:] == [
        ("disconnect",), ("connect", ""), ("prepare",), ("set", False),
    ]


def test_close_during_on_waits_then_turns_off_without_publishing_late_on(app, control):
    controller, adapter, _ = control
    ready(app, controller)
    states = []
    controller.state_changed.connect(states.append)
    adapter.on_gate.clear()
    controller.toggle()
    until(app, adapter.on_entered.is_set)
    controller.shutdown()
    controller.shutdown()
    assert controller._cancel_event.is_set()
    assert not controller.toggle()
    assert not controller.is_shutdown
    adapter.on_gate.set()
    until(app, lambda: controller.is_shutdown)
    assert states == [False]
    assert adapter.calls[-2:] == [("set", False), ("disconnect",)]


def test_close_failure_reports_unknown_but_releases_serial_and_thread(app, control):
    controller, adapter, _ = control
    ready(app, controller)
    errors = []
    controller.error.connect(errors.append)
    adapter.fail_off = True
    controller.shutdown()
    until(app, lambda: controller.is_shutdown)
    assert controller.output_on is None
    assert "未能确认 LED 已关闭" in errors[-1]
    assert adapter.calls[-1] == ("disconnect",)
    assert not adapter.is_connected


def test_close_before_connection_never_creates_adapter_or_claims_confirmed_off(app, control):
    controller, adapter, created_on = control
    states = []
    controller.state_changed.connect(states.append)
    app.processEvents()
    assert not controller.is_connected
    assert controller.output_on is None
    assert not controller.toggle()
    assert not controller.disconnect()
    assert not controller._thread.isRunning()
    controller.shutdown()
    assert not controller.initialize()
    until(app, lambda: controller.is_shutdown)
    assert created_on == []
    assert adapter.calls == []
    assert states == [None]
    assert controller.output_on is None
    assert not controller.is_connected


def test_connection_failure_does_not_make_shutdown_connect_again(app, control):
    controller, adapter, _ = control
    errors = []
    controller.error.connect(errors.append)
    adapter.fail_connect = True
    assert controller.initialize()
    until(app, lambda: not controller.busy)
    assert controller.output_on is None
    assert not controller.is_connected
    assert errors == ["LED 电源控制失败：\nconnection failed"]
    assert not controller.toggle()
    calls_before_shutdown = len(adapter.calls)
    controller.shutdown()
    until(app, lambda: controller.is_shutdown)
    assert adapter.calls[calls_before_shutdown:] == [("disconnect",)]
    assert not any(call[0] in {"prepare", "set"} for call in adapter.calls)
    assert controller.output_on is None


@pytest.mark.parametrize("initially_on", [False, True])
def test_manual_disconnect_confirms_off_and_allows_reconnection(app, control, initially_on):
    controller, adapter, created_on = control
    ready(app, controller)
    if initially_on:
        assert controller.toggle()
        until(app, lambda: not controller.busy)
    before_disconnect = len(adapter.calls)
    observations = []
    controller.state_changed.connect(
        lambda output: observations.append((output, controller.is_connected, get_ident()))
    )
    assert controller.disconnect()
    until(app, lambda: not controller.busy)
    assert adapter.calls[before_disconnect:] == [("set", False), ("disconnect",)]
    assert adapter.output is False
    assert observations == [(False, False, get_ident())]
    assert controller.output_on is False
    assert not controller.is_connected
    assert not controller.is_shutdown
    assert not controller._cancel_event.is_set()
    assert controller._thread.isRunning()
    assert not controller.toggle()
    assert not controller.disconnect()
    ready(app, controller)
    assert observations[-1] == (False, True, get_ident())
    assert controller.toggle()
    until(app, lambda: not controller.busy)
    assert controller.output_on is True
    assert len(created_on) == 1
    assert set(adapter.thread_ids) == set(created_on)


def test_successful_manual_disconnect_makes_shutdown_skip_connection_and_output(app, control):
    controller, adapter, _ = control
    ready(app, controller)
    assert controller.disconnect()
    until(app, lambda: not controller.busy)
    before_shutdown = len(adapter.calls)
    controller.shutdown()
    until(app, lambda: controller.is_shutdown)
    assert adapter.calls[before_shutdown:] == [("disconnect",)]
    assert not controller.is_connected


@pytest.mark.parametrize("failure", ["off", "release"])
@pytest.mark.parametrize("recovery", ["reconnect", "shutdown"])
def test_failed_manual_disconnect_stays_unknown_and_allows_recovery(app, control, failure, recovery):
    controller, adapter, _ = control
    ready(app, controller)
    errors = []
    controller.error.connect(errors.append)
    adapter.fail_off = failure == "off"
    adapter.fail_disconnect = failure == "release"
    assert controller.disconnect()
    until(app, lambda: not controller.busy)
    assert controller.output_on is None
    assert not controller.is_connected
    assert not adapter.is_connected
    assert len(errors) == 1
    assert ("status timeout" if failure == "off" else "disconnect failed") in errors[0]
    assert not controller.toggle()
    assert not controller._cancel_event.is_set()
    assert controller._thread.isRunning()
    adapter.fail_off = False
    adapter.fail_disconnect = False
    before_recovery = len(adapter.calls)
    if recovery == "reconnect":
        ready(app, controller)
        assert adapter.calls[before_recovery:] == [
            ("disconnect",), ("connect", ""), ("prepare",), ("set", False),
        ]
    else:
        controller.shutdown()
        until(app, lambda: controller.is_shutdown)
        assert adapter.calls[before_recovery:] == [("connect", ""), ("set", False), ("disconnect",)]
        assert controller.output_on is False


def test_failed_reconnection_keeps_shutdown_duty_from_earlier_output_failure(app, control):
    controller, adapter, _ = control
    ready(app, controller)
    adapter.fail_next = True
    assert controller.toggle()
    until(app, lambda: not controller.busy)
    assert adapter.output is True
    adapter.fail_connect = True
    assert controller.initialize()
    until(app, lambda: not controller.busy)
    assert not controller.is_connected
    adapter.fail_connect = False
    before_shutdown = len(adapter.calls)
    controller.shutdown()
    until(app, lambda: controller.is_shutdown)
    assert adapter.calls[before_shutdown:] == [("connect", ""), ("set", False), ("disconnect",)]
    assert adapter.output is False
    assert controller.output_on is False


def test_unconfirmed_manual_disconnect_cannot_clear_shutdown_duty(app, control, monkeypatch):
    controller, adapter, _ = control
    ready(app, controller)
    original_set_output = adapter.set_output
    monkeypatch.setattr(adapter, "set_output", lambda *_args, **_kwargs: None)
    assert controller.disconnect()
    until(app, lambda: not controller.busy)
    assert controller.output_on is None
    assert "未回读确认" in controller.last_error
    monkeypatch.setattr(adapter, "set_output", original_set_output)
    before_shutdown = len(adapter.calls)
    controller.shutdown()
    until(app, lambda: controller.is_shutdown)
    assert adapter.calls[before_shutdown:] == [("connect", ""), ("set", False), ("disconnect",)]


@pytest.mark.parametrize("off_fails", [False, True])
def test_close_during_manual_disconnect_respects_its_off_result(app, control, off_fails):
    controller, adapter, _ = control
    ready(app, controller)
    assert controller.toggle()
    until(app, lambda: not controller.busy)
    adapter.disconnect_entered.clear()
    adapter.disconnect_gate.clear()
    adapter.fail_off = off_fails
    states = []
    errors = []
    controller.state_changed.connect(states.append)
    controller.error.connect(errors.append)
    assert controller.disconnect()
    until(app, adapter.disconnect_entered.is_set)
    assert not controller.initialize()
    assert not controller.toggle()
    assert not controller.disconnect()
    controller.shutdown()
    adapter.fail_off = False
    before_release = len(adapter.calls)
    adapter.disconnect_gate.set()
    until(app, lambda: controller.is_shutdown)
    if off_fails:
        assert adapter.calls[before_release:] == [("connect", ""), ("set", False), ("disconnect",)]
        assert states == [False]
        assert "disconnect: status timeout" in controller.last_error
    else:
        assert adapter.calls[before_release:] == [("disconnect",)]
        assert states == [None]
    assert errors == []
    assert not controller.is_connected
    assert adapter.output is False


@pytest.mark.parametrize("connect_fails", [False, True])
def test_close_during_connect_waits_for_result_and_preserves_cleanup_duty(
    app, control, monkeypatch, connect_fails,
):
    controller, adapter, _ = control
    connect_entered = Event()
    connect_gate = Event()
    original_connect = adapter.connect

    def delayed_connect(config):
        connect_entered.set()
        if not connect_gate.wait(2):
            raise RuntimeError("connect gate timed out")
        original_connect(config)

    monkeypatch.setattr(adapter, "connect", delayed_connect)
    adapter.fail_connect = connect_fails
    states = []
    errors = []
    controller.state_changed.connect(states.append)
    controller.error.connect(errors.append)
    try:
        assert controller.initialize()
        until(app, connect_entered.is_set)
        assert not adapter.prepare_entered.is_set()
        controller.shutdown()
        assert controller._cancel_event.is_set()
        assert not controller.is_shutdown
        assert not controller.initialize()
        assert not controller.toggle()
    finally:
        connect_gate.set()
    until(app, lambda: controller.is_shutdown)
    assert not controller._thread.isRunning()
    assert not controller.is_connected
    assert not adapter.is_connected
    assert ("set", True) not in adapter.calls
    assert errors == []
    if connect_fails:
        assert adapter.calls.count(("connect", "")) == 1
        assert not any(call[0] in {"prepare", "set"} for call in adapter.calls)
        assert states == [None]
        assert "initialize: connection failed" in controller.last_error
    else:
        assert adapter.output is False
        assert states == [False]
        assert "initialize: preparation cancelled" in controller.last_error
        assert adapter.calls[-3:] == [("connect", ""), ("set", False), ("disconnect",)]


def test_shutdown_error_dialog_cannot_trigger_parent_close_before_acknowledgment(app, control):
    controller, adapter, _ = control
    ready(app, controller)
    observed = []

    def modal_error_handler(_message):
        loop = QEventLoop()
        QTimer.singleShot(20, loop.quit)
        loop.exec_()
        observed.append(controller.is_shutdown)

    controller.error.connect(modal_error_handler)
    adapter.fail_off = True
    controller.shutdown()
    until(app, lambda: controller.is_shutdown)
    assert observed == [False]


def test_simulation_factory_initializes_without_a_real_serial_port(app):
    controller = LedPowerController(LedPowerConfig(), BackendConfig(simulation_mode=True))
    try:
        ready(app, controller)
        adapter = controller._worker._adapter
        assert adapter._voltage_v == 2.7
        assert adapter._current_a == 0.3
        assert adapter._ovp_enabled is True
        assert adapter._ocp_enabled is True
        controller.toggle()
        until(app, lambda: not controller.busy)
        assert controller.output_on is True
    finally:
        controller.shutdown()
        until(app, lambda: controller.is_shutdown)


@pytest.mark.parametrize("during_initialization", [False, True])
def test_close_cancels_preparation_before_any_on_write(app, control, during_initialization):
    controller, adapter, _ = control
    if not during_initialization:
        ready(app, controller)
    adapter.prepare_entered.clear()
    adapter.prepare_gate.clear()
    states = []
    errors = []
    controller.state_changed.connect(states.append)
    controller.error.connect(errors.append)
    assert controller.initialize() if during_initialization else controller.toggle()
    until(app, adapter.prepare_entered.is_set)
    assert not controller.toggle()
    assert not controller.initialize()
    controller.shutdown()
    # The preparation gate stays closed: the Event must cancel the worker without GUI waits.
    until(app, lambda: controller.is_shutdown)
    assert not adapter.on_entered.is_set()
    assert adapter.output is False
    assert states == [False]
    assert errors == []
    assert "preparation cancelled" in controller.last_error
    assert adapter.calls[-2:] == [("set", False), ("disconnect",)]


def test_close_retains_late_on_failure_without_hiding_confirmed_off(app, control, caplog):
    controller, adapter, _ = control
    ready(app, controller)
    errors = []
    states = []
    controller.error.connect(errors.append)
    controller.state_changed.connect(states.append)
    adapter.fail_next = True
    adapter.on_gate.clear()
    assert controller.toggle()
    until(app, adapter.on_entered.is_set)
    controller.shutdown()
    adapter.on_gate.set()
    until(app, lambda: controller.is_shutdown)
    assert "status timeout" in caplog.text
    assert "set_output" in caplog.text
    assert controller._closing_operation_errors == ["set_output: status timeout"]
    assert "status timeout" in controller.last_error
    assert controller.output_on is False
    assert adapter.output is False
    assert states == [False]
    assert errors == []


def test_close_merges_original_recovery_release_and_shutdown_failures(app, control, caplog):
    controller, adapter, _ = control
    ready(app, controller)
    errors = []
    controller.error.connect(errors.append)
    adapter.fail_next = True
    adapter.fail_next_message = "ON readback failed; best-effort OFF failed"
    adapter.on_gate.clear()
    assert controller.toggle()
    until(app, adapter.on_entered.is_set)
    adapter.fail_off = True
    adapter.fail_off_message = "shutdown OFF readback failed"
    adapter.fail_disconnect = True
    controller.shutdown()
    adapter.on_gate.set()
    until(app, lambda: controller.is_shutdown)
    assert len(errors) == 1
    assert controller.output_on is None
    for message in (
        "ON readback failed", "best-effort OFF failed", "disconnect failed",
        "shutdown OFF readback failed",
    ):
        assert message in caplog.text
        assert message in controller.last_error
        assert message in errors[0]
    worker_logs = [record for record in caplog.records if record.name == "sim_control.led_power_controller"]
    assert len(worker_logs) == 2
    assert not adapter.is_connected


def test_failed_preparation_releases_serial_and_preserves_cleanup_error(app, control):
    controller, adapter, _ = control
    errors = []
    controller.error.connect(errors.append)
    adapter.fail_prepare = True
    # Allow the initial reconnect, then fail release after the preparation error.
    adapter.prepare_gate.clear()
    assert controller.initialize()
    until(app, adapter.prepare_entered.is_set)
    adapter.fail_disconnect = True
    adapter.prepare_gate.set()
    until(app, lambda: not controller.busy)
    assert controller.output_on is None
    assert not adapter.is_connected
    assert adapter.output is False
    assert "voltage readback mismatch" in errors[-1]
    assert "disconnect failed" in errors[-1]
    adapter.fail_disconnect = False
    adapter.fail_prepare = False
    assert not controller.toggle()
    assert controller.initialize()
    until(app, lambda: not controller.busy)
    assert controller.output_on is False
    assert not adapter.on_entered.is_set()


def test_shutdown_off_does_not_prepare_again_after_preparation_failure(app, control):
    controller, adapter, _ = control
    adapter.fail_prepare = True
    assert controller.initialize()
    until(app, lambda: not controller.busy)
    assert controller.output_on is None
    controller.shutdown()
    until(app, lambda: controller.is_shutdown)
    assert controller.output_on is False
    assert adapter.calls.count(("prepare",)) == 1
    assert adapter.calls[-3:] == [("connect", ""), ("set", False), ("disconnect",)]


def test_simulated_preparation_is_repeatable_and_cancellable_without_serial():
    from sim_control.errors import HardwareError
    from sim_control.sim_adapters import SimulatedLedPowerAdapter

    config = LedPowerConfig(voltage_v=2.7, current_a=0.3)
    adapter = SimulatedLedPowerAdapter()
    adapter.connect(config)
    config.voltage_v = 9.0  # The connected adapter owns its configuration snapshot.
    assert adapter.prepare_output() is False
    assert adapter._voltage_v == 2.7
    assert adapter.set_output(True) is True
    adapter._voltage_v = 8.0  # Simulate a front-panel change while output is enabled.
    adapter._ovp_enabled = False
    assert adapter.set_output(True) is True
    assert adapter._voltage_v == 2.7
    assert adapter._ovp_enabled is True
    cancelled = Event()
    cancelled.set()
    with pytest.raises(HardwareError, match="取消"):
        adapter.set_output(True, cancelled)
    assert adapter._output is False
    assert not adapter.is_connected


def test_simulated_off_ignores_cancel_and_bad_working_configuration():
    from sim_control.errors import HardwareError
    from sim_control.sim_adapters import SimulatedLedPowerAdapter

    config = LedPowerConfig(voltage_v=float("nan"))
    adapter = SimulatedLedPowerAdapter()
    adapter.connect(config)
    adapter._output = True
    cancelled = Event()
    cancelled.set()
    assert adapter.set_output(False, cancelled) is False
    adapter._output = True
    with pytest.raises(HardwareError):
        adapter.prepare_output()
    assert adapter._output is False
    assert not adapter.is_connected
    assert adapter._voltage_v is None
