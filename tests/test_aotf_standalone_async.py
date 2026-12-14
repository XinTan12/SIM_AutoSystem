"""Standalone races exercise the real Qt command lane with simulated outputs."""

from threading import Event

import pytest

from sim_control.errors import HardwareError
from sim_control.main_window import SimMainWindow
from tests.test_aotf_standalone_gui import (
    _arm,
    _ready_to_arm,
    _lit,
    _observe,
    settings_live,  # noqa: F401 - shared pytest fixture
)


@pytest.fixture
def delayed_command(settings_live, monkeypatch):
    window, live, controller, daq = settings_live
    dispatch = SimMainWindow._dispatch_aotf_laser
    submit = SimMainWindow._start_sim_hardware_command
    before, run, after, acknowledge = (Event() for _ in range(4))

    def delay(owner, operation, success, error, title):
        def gated_operation():
            before.set()
            if not run.wait(10):
                raise RuntimeError("Test did not release simulated command")
            result = operation()
            after.set()
            if not acknowledge.wait(10):
                raise RuntimeError("Test did not release simulated acknowledgment")
            return result

        return submit(owner, gated_operation, success, error, title)

    def dispatch_async(owner, *args, **kwargs):
        # Select the Qt worker branch only while submitting. The fixture has
        # already injected its simulated runtime, and the worker cannot execute
        # the operation until this temporary override has been restored.
        with monkeypatch.context() as patch:
            patch.setattr(owner.sim_app_config.backend, "simulation_mode", False)
            patch.setattr(SimMainWindow, "_start_sim_hardware_command", delay)
            return dispatch(owner, *args, **kwargs)

    monkeypatch.setattr(SimMainWindow, "_dispatch_aotf_laser", dispatch_async)
    try:
        yield before, run, after, acknowledge
    finally:
        run.set()
        acknowledge.set()
        _observe(lambda: window._sim_hardware_command_thread is None)


@pytest.mark.parametrize("operation", ["arm", "adjust"])
@pytest.mark.parametrize("close_when", ["before-operation", "before-ack"])
def test_close_cancels_pending_standalone_without_rearming(
    settings_live, delayed_command, operation, close_when,
):
    window, live, controller, daq = settings_live
    before, run, after, acknowledge = delayed_command
    _ready_to_arm(live, daq)
    if operation == "adjust":
        # Initial setup is synchronous; use the command lane for the edit.
        controller.set_manual_live_laser(488, True, 31)
        window.update_sim_slm_controls()
        live.ui.slider_live_power.setValue(54)
    else:
        live.ui.button_live_laser.click()

    _observe(before.is_set)
    cancel = window._sim_preview_activation_cancel
    assert cancel is not None and not cancel.is_set()
    if close_when == "before-ack":
        run.set()
        _observe(after.is_set)
        assert _lit(daq)
    if operation == "adjust":
        live.ui.slider_live_power.setValue(76)
        assert window._aotf_queued_power_seq is not None

    start = len(daq.aotf_calls)
    live.close()
    assert not live.isVisible()
    assert cancel.is_set()
    assert window._aotf_queued_power_seq is None
    run.set()
    acknowledge.set()
    _observe(lambda: window._sim_hardware_command_thread is None and not _lit(daq))
    assert not controller.live_laser_enabled
    assert not window._sim_live_stop_pending

    window.ui.btn_sCMOS_live.click()
    _observe(live.isVisible)
    assert not live.ui.button_live_laser.isChecked()
    assert live.ui.button_live_laser.isEnabled()
    assert not any(event[0] == "gate" and event[-1] for event in daq.aotf_calls[start:])


def test_missing_worker_result_never_leaves_standalone_power_on(
    settings_live, delayed_command, monkeypatch,
):
    from sim_control.main_window.runtime import _SimHardwareDispatch

    window, live, controller, daq = settings_live
    before, run, after, acknowledge = delayed_command
    _ready_to_arm(live, daq)
    publish = _SimHardwareDispatch.publish_result

    def drop_success(record, success, payload):
        if not success:
            publish(record, success, payload)

    monkeypatch.setattr(_SimHardwareDispatch, "publish_result", drop_success)
    live.ui.button_live_laser.click()
    _observe(before.is_set)
    run.set()
    _observe(after.is_set)
    assert _lit(daq)
    acknowledge.set()
    _observe(lambda: window._sim_hardware_command_thread is None and not _lit(daq))
    assert controller.aotf_shutdown_pending
    live.show()
    assert live.ui.button_live_laser.text() == "Retry Laser Off"
    live.ui.button_live_laser.click()
    _observe(lambda: not controller.is_immediate_live_engaged)
    assert not _lit(daq)


def test_lost_stop_before_execution_revokes_even_a_healthy_static_worker(settings_live, monkeypatch):
    from PyQt5.QtWidgets import QMessageBox
    from sim_control.main_window.runtime import _SimHardwareDispatch

    window, live, controller, daq = settings_live
    _ready_to_arm(live, daq)
    _arm(live, controller, daq)
    publish = _SimHardwareDispatch.publish_result

    def drop_stop_success(record, success, payload):
        if not success or record.title != "immediate-live stop":
            publish(record, success, payload)

    monkeypatch.setattr(_SimHardwareDispatch, "publish_result", drop_stop_success)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: None)
    with monkeypatch.context() as patch:
        # Choose only the Qt dispatch branch. The captured stop deliberately
        # does nothing; both the real controller and its DAQ stay simulated.
        patch.setattr(window.sim_app_config.backend, "simulation_mode", False)
        patch.setattr(controller, "stop_immediate_live", lambda: None)
        live.hide()
    _observe(lambda: window._sim_hardware_command_thread is None and not _lit(daq))
    assert controller.aotf_shutdown_pending
    live.show()
    assert live.ui.button_live_laser.text() == "Retry Laser Off"
    live.ui.button_live_laser.click()
    _observe(lambda: not controller.is_immediate_live_engaged)
    assert not _lit(daq)


def test_standalone_off_fault_requires_retry_and_fresh_arm(settings_live, monkeypatch):
    window, live, controller, daq = settings_live
    _ready_to_arm(live, daq)
    _arm(live, controller, daq)

    def lost_ack(*_args, **_kwargs):
        raise HardwareError("Lost simulated DAQ acknowledgment")

    button = live.ui.button_live_laser
    with monkeypatch.context() as patch:
        patch.setattr(daq, "write_aotf_static", lost_ack)
        button.click()
        _observe(lambda: button.text() == "Retry Laser Off")
        assert controller.aotf_shutdown_pending
        assert not live.ui.slider_live_power.isEnabled()

    start = len(daq.aotf_calls)
    button.click()
    _observe(lambda: not controller.aotf_shutdown_pending and not _lit(daq))
    assert not controller.live_laser_enabled
    assert not button.isChecked()
    assert button.isEnabled()
    assert not any(event[0] == "gate" and event[-1] for event in daq.aotf_calls[start:])
    _ready_to_arm(live, daq)
    _arm(live, controller, daq)


def test_worker_loss_shows_retry_without_auto_acknowledging_off(settings_live, monkeypatch):
    window, live, controller, daq = settings_live
    _ready_to_arm(live, daq)
    _arm(live, controller, daq)
    start = len(daq.aotf_calls)

    def lost_child():
        raise HardwareError("Lost simulated static worker")

    with monkeypatch.context() as patch:
        patch.setattr(controller.daq_adapter, "check_live_health", lost_child)
        window._check_aotf_live_health()
        assert live.ui.button_live_laser.text() == "Retry Laser Off"
        assert not live.ui.slider_live_power.isEnabled()
        assert "Lost simulated static worker" in window._sim_slm_stop_error
        assert len(daq.aotf_calls) == start

    live.ui.button_live_laser.click()
    _observe(lambda: not controller.live_laser_enabled and not _lit(daq))
    assert live.ui.button_live_laser.isEnabled()
    assert not any(event[0] == "gate" and event[-1] for event in daq.aotf_calls[start:])
