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
        self.on_entered = Event()
        self.on_gate = Event()
        self.on_gate.set()

    def _record(self, *call):
        self.calls.append(call)
        self.thread_ids.append(get_ident())

    def connect(self, config):
        self._record("connect", config.port)
        self.is_connected = True

    def disconnect(self):
        self._record("disconnect")
        self.is_connected = False

    def set_output(self, enabled):
        self._record("set", enabled)
        if enabled:
            self.on_entered.set()
            if not self.on_gate.wait(2):
                raise RuntimeError("fake timeout")
        # A write can reach the device before its acknowledgment fails.
        self.output = enabled
        if self.fail_next or (self.fail_off and not enabled):
            self.fail_next = False
            raise RuntimeError("status timeout")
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
    adapter.on_gate.set()
    controller.shutdown()
    until(app, lambda: controller.is_shutdown)
    assert not controller._thread.isRunning()


def ready(app, controller):
    assert controller.initialize()
    until(app, lambda: not controller.busy)
    assert controller.output_on is False


def test_startup_toggle_and_shutdown_all_use_one_background_thread(app, control):
    controller, adapter, created_on = control
    ready(app, controller)
    assert adapter.output is False
    for expected in (True, False, True):
        assert controller.toggle()
        until(app, lambda: not controller.busy)
        assert controller.output_on is expected
    controller.shutdown()
    until(app, lambda: controller.is_shutdown)
    assert adapter.output is False
    assert adapter.calls[-2:] == [("set", False), ("disconnect",)]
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
        assert controller.output_on is False
        adapter.on_gate.set()
        until(app, lambda: not controller.busy)
        assert adapter.calls.count(("set", True)) == 1
    finally:
        timer.stop()


def test_failed_readback_becomes_unknown_and_retry_first_confirms_off(app, control):
    controller, adapter, _ = control
    errors = []
    controller.error.connect(errors.append)
    ready(app, controller)
    adapter.fail_next = True
    controller.toggle()
    until(app, lambda: not controller.busy)
    assert controller.output_on is None
    assert adapter.output is True
    assert "status timeout" in errors[-1]
    controller.toggle()
    until(app, lambda: not controller.busy)
    assert controller.output_on is False
    assert adapter.calls[-3:] == [("disconnect",), ("connect", ""), ("set", False)]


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
    assert not controller.toggle()
    assert not controller.is_shutdown
    adapter.on_gate.set()
    until(app, lambda: controller.is_shutdown)
    assert states == [False]
    assert adapter.calls[-3:] == [("set", True), ("set", False), ("disconnect",)]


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


def test_close_before_initialization_still_confirms_off(app, control):
    controller, adapter, _ = control
    controller.shutdown()
    assert not controller.initialize()
    until(app, lambda: controller.is_shutdown)
    assert adapter.calls == [("connect", ""), ("set", False), ("disconnect",)]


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
        controller.toggle()
        until(app, lambda: not controller.busy)
        assert controller.output_on is True
    finally:
        controller.shutdown()
        until(app, lambda: controller.is_shutdown)
