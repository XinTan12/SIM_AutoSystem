"""Confirmed output styling through the real microfluidics entry, fake devices only."""

from threading import Event

import pytest
from PyQt5.QtWidgets import QMessageBox

from sim_control.aotf import AotfConfig
from sim_control.errors import HardwareError
from sim_control.sim_adapters import SimulatedLedPowerAdapter
from tests.microfluidics.test_aotf_sim9_pattern_handoff import mf_live
from tests.test_aotf_standalone_gui import _lit, _observe, _ready_to_arm


GREEN = "background-color: #4EEE94"
NEUTRAL = "background-color: #E1E1E1"


def test_camera_and_slm_share_only_confirmed_connection_color(mf_live, monkeypatch):
    window, live, controller, _ = mf_live
    live.hide()
    camera, slm = window.ui.btn_sCMOS_connection, window.ui.btn_SLM_connection
    assert camera.styleSheet() == slm.styleSheet() == NEUTRAL

    _observe(camera.isEnabled)
    camera.click()
    _observe(lambda: window.sim_camera_connected and camera.styleSheet() == GREEN)
    window.refresh_sim_slm_devices()
    _observe(slm.isEnabled)
    entered, release = Event(), Event()
    original = controller.slm_adapter.connect

    def delayed_connect(**kwargs):
        entered.set()
        assert release.wait(5)
        return original(**kwargs)

    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    monkeypatch.setattr(controller.slm_adapter, "connect", delayed_connect)
    try:
        slm.click()
        _observe(entered.is_set)
        assert slm.styleSheet() == NEUTRAL
    finally:
        release.set()
    _observe(lambda: window.sim_slm_connected and slm.styleSheet() == camera.styleSheet() == GREEN)

    with monkeypatch.context() as patch:
        def failed_disconnect():
            raise HardwareError("simulated disconnect not confirmed")
        patch.setattr(controller.slm_adapter, "disconnect", failed_disconnect)
        slm.click()
        _observe(lambda: slm.styleSheet() == NEUTRAL)
        assert window.sim_slm_connected  # No change to existing operational state.
    slm.click()
    _observe(lambda: not window.sim_slm_connected and slm.styleSheet() == NEUTRAL)


def test_led_color_tracks_readback_and_not_connection(mf_live, monkeypatch):
    window, _, _, _ = mf_live
    power, connect = window.ui.btn_led_power, window.ui.btn_led_connect
    led = window.led_power_controller
    entered, release = Event(), Event()
    adapter = SimulatedLedPowerAdapter()
    original = adapter.set_output

    def delayed_output(target, cancel_event=None):
        if target:
            entered.set()
            assert release.wait(5)
        return original(target, cancel_event)

    monkeypatch.setattr(adapter, "set_output", delayed_output)
    monkeypatch.setattr(led._worker, "_factory", lambda: adapter)
    baseline = connect.styleSheet()
    assert power.styleSheet() == NEUTRAL
    connect.click()
    _observe(lambda: led.is_connected and not led.busy)
    assert led.output_on is False and power.styleSheet() == NEUTRAL
    assert connect.styleSheet() == baseline

    try:
        power.click()
        _observe(entered.is_set)
        assert led.busy and power.styleSheet() == NEUTRAL
    finally:
        release.set()
    _observe(lambda: led.output_on is True and power.styleSheet() == GREEN)
    assert connect.styleSheet() == baseline

    monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
    with monkeypatch.context() as patch:
        def failed_output(*args):
            raise HardwareError("simulated LED readback failure")
        patch.setattr(adapter, "set_output", failed_output)
        power.click()
        assert power.styleSheet() == NEUTRAL
        _observe(lambda: led.output_on is None and not led.is_connected)
    assert power.styleSheet() == NEUTRAL
    assert connect.styleSheet() == baseline


def test_live_laser_color_waits_for_ack_and_zero_is_only_armed(mf_live, monkeypatch):
    window, live, controller, daq = mf_live
    _ready_to_arm(live, daq)
    button = live.ui.button_live_laser
    assert button.styleSheet() == NEUTRAL
    entered, release = Event(), Event()
    original = controller.set_manual_live_laser

    def delayed_ack(wavelength, enabled, percent, **kwargs):
        result = original(wavelength, enabled, percent, **kwargs)
        entered.set()
        assert release.wait(5)
        return result

    try:
        with monkeypatch.context() as patch:
            cli_available = AotfConfig.available
            patch.setattr(AotfConfig, "available", lambda owner, nm, **_: cli_available(owner, nm, simulation=True))
            patch.setattr(controller, "set_manual_live_laser", delayed_ack)
            # Select the real asynchronous GUI path, without changing any already-built fake adapter.
            patch.setattr(window.sim_app_config.backend, "simulation_mode", False)
            button.click()
            _observe(entered.is_set)
            assert _lit(daq) and controller.confirmed_live_laser_wavelength_nm == 488
            assert button.styleSheet() == NEUTRAL  # Worker result not yet consumed by GUI.
    finally:
        release.set()
    _observe(lambda: button.styleSheet() == GREEN)
    assert button.isChecked()

    live.ui.spin_live_power.setValue(0)
    _observe(lambda: not _lit(daq) and button.styleSheet() == NEUTRAL)
    assert button.isChecked() and "0%" in button.text()

    live.ui.spin_live_power.setValue(25)
    _observe(lambda: _lit(daq) and button.styleSheet() == GREEN)
    button.click()
    _observe(lambda: not button.isChecked() and button.styleSheet() == NEUTRAL)

    button.click()
    _observe(lambda: _lit(daq) and button.styleSheet() == GREEN)
    with monkeypatch.context() as patch:
        def failed_off(*args, **kwargs):
            raise HardwareError("simulated DAQ off not confirmed")
        patch.setattr(controller, "set_manual_live_laser", failed_off)
        button.click()
    _observe(lambda: window._sim_preview_pattern_stop_failed and button.styleSheet() == NEUTRAL)
    assert "Retry" in button.text()
    button.click()
    _observe(lambda: not _lit(daq) and not window._sim_preview_pattern_stop_failed)
    assert button.styleSheet() == NEUTRAL
