"""Disconnected Settings/Live AOTF flow with real widgets and simulated outputs only."""

from __future__ import annotations

import pytest
from PyQt5 import QtCore, QtTest

from sim_control.aotf import AOTF_WAVELENGTHS, AotfConfig, AotfCurve
from sim_control.main_window import SimMainWindow
from sim_control.models import AppConfig, BackendConfig
from sim_control.sim_adapters import SimulatedDaqAdapter
from tests.main_window_close_support import force_close, qt_app, wait_idle
from tests.sim_main_window_support import wait_for_qt_condition


@pytest.fixture
def settings_live(tmp_path, monkeypatch):
    app = qt_app()
    config = AppConfig(
        backend=BackendConfig(simulation_mode=True),
        aotf=AotfConfig(live_percent={488: 31, 561: 23}),
        config_version=26,
        selected_laser_nm=488,
    )
    config.config_path = str(tmp_path / "standalone.json")
    # Startup may otherwise probe real devices to replace the simulated backend.
    monkeypatch.setattr(SimMainWindow, 'prefer_real_sim_hardware', lambda *args, **kwargs: ([], [], []))
    window = SimMainWindow(config=config)
    try:
        wait_idle(window)
        controller = window.sim_acquisition_controller
        daq = controller.daq_adapter._daq
        assert isinstance(daq, SimulatedDaqAdapter)
        assert not window.sim_camera_connected
        assert not window.sim_slm_connected
        assert not window.sim_preview_active
        assert not window.sim_preview_started_confirmed
        assert controller.aotf_pattern_wavelength_nm is None
        window.show()
        live = window.sim_preview_window
        window.ui.btn_sCMOS_live.click()
        app.processEvents()
        assert live.isVisible()
        yield window, live, controller, daq
    finally:
        force_close(window)


def _observe(predicate):
    assert wait_for_qt_condition(predicate)


def _lit(daq):
    return bool(daq._aotf_static_mask)


def _ready_to_arm(live, daq):
    ui = live.ui
    assert not hasattr(ui, "check_standalone_laser")
    _observe(ui.button_live_laser.isEnabled)
    assert not ui.button_live_laser.isChecked()
    assert not _lit(daq)


def _arm(live, controller, daq):
    live.ui.button_live_laser.click()
    _observe(lambda: controller.live_laser_enabled and live.ui.button_live_laser.isChecked() and _lit(daq))


def test_disconnected_settings_explicit_arm_and_preset_edits(settings_live):
    window, live, controller, daq = settings_live
    ui = live.ui
    _ready_to_arm(live, daq)
    assert not controller.live_laser_enabled
    _arm(live, controller, daq)

    voltage = lambda percent: window.sim_app_config.aotf.voltage_for(488, percent, simulation=True)
    assert daq._aotf_static_voltage == pytest.approx(voltage(31))
    ui.slider_live_power.setValue(65)
    _observe(lambda: daq._aotf_static_voltage == pytest.approx(voltage(65)))
    assert _lit(daq)

    ui.slider_live_power.setValue(0)
    _observe(lambda: not _lit(daq))
    assert controller.live_laser_enabled and ui.button_live_laser.isChecked()
    ui.slider_live_power.setValue(42)
    _observe(lambda: _lit(daq) and daq._aotf_static_voltage == pytest.approx(voltage(42)))

    ui.button_live_laser.click()
    _observe(lambda: not controller.live_laser_enabled and not _lit(daq))
    _observe(ui.slider_live_power.isEnabled)
    calls = list(daq.aotf_calls)
    ui.slider_live_power.setValue(27)
    assert window.sim_app_config.aotf.live_percent[488] == 27
    assert daq.aotf_calls == calls
    _arm(live, controller, daq)
    assert daq._aotf_static_voltage == pytest.approx(voltage(27))

    ui.button_live_laser.click()
    _observe(lambda: not controller.live_laser_enabled and not _lit(daq))
    assert not ui.button_live_laser.isChecked()
    assert ui.button_live_laser.isEnabled()


def test_only_qualified_561_uses_calibrated_cap_on_fake_daq(settings_live, monkeypatch):
    window, live, controller, daq = settings_live
    # Keep every adapter simulated. Exercise only the pure commissioning and
    # interpolation rules with a local, background-subtracted test profile.
    available, voltage_for = AotfConfig.available, AotfConfig.voltage_for
    for profile in (window.sim_app_config.aotf, controller.daq_adapter._aotf):
        profile.gate_polarities = dict.fromkeys(AOTF_WAVELENGTHS, True)
        profile.blk_off_voltage = 0.0
        profile.curves = {561: AotfCurve(((0, 0), (2, 35.507), (4.4, 96.107)))}
    monkeypatch.setattr(AotfConfig, "available",
                        lambda self, nm, **kw: available(self, nm, simulation=False))
    monkeypatch.setattr(AotfConfig, "voltage_for",
                        lambda self, nm, pct, **kw: voltage_for(self, nm, pct, simulation=False))
    window._sync_aotf_live_controls()
    ui = live.ui
    assert not ui.button_live_laser.isEnabled()
    before = list(daq.aotf_calls)
    window._on_aotf_laser_requested(True)
    assert daq.aotf_calls == before
    ui.cmb_sCMOS_laser.setCurrentIndex(ui.cmb_sCMOS_laser.findData(561))
    ui.spin_live_power.setValue(100)
    assert daq.aotf_calls == before
    _arm(live, controller, daq)
    assert daq._aotf_static_mask == 1 << 11
    assert daq._aotf_static_voltage == pytest.approx(4.4)
    ui.button_live_laser.click()
    assert not _lit(daq)


def test_record_handoff_disarms_standalone_before_runtime_check(settings_live, monkeypatch):
    window, live, controller, daq = settings_live
    _ready_to_arm(live, daq)
    _arm(live, controller, daq)
    seen = []

    def handoff(owner, *_args):
        seen.append((controller.is_immediate_live_engaged, _lit(daq)))
        return False  # Stop at the hardware boundary, without an acquisition.

    monkeypatch.setattr(SimMainWindow, "_sim_save_folder_gate", lambda *args, **kwargs: True)
    monkeypatch.setattr(SimMainWindow, "_sim_runtime_ready", handoff)
    window.trigger_sim_formal_acquisition(trigger_source="sim9_button", raw_only=True)
    assert seen == [(False, False)]


def test_wavelength_change_disarms_without_rearming(settings_live):
    window, live, controller, daq = settings_live
    ui = live.ui
    _ready_to_arm(live, daq)
    _arm(live, controller, daq)

    combo = ui.cmb_sCMOS_laser
    index = combo.findData(561)
    assert index >= 0 and combo.isEnabled()
    calls_before_switch = len(daq.aotf_calls)
    combo.setCurrentIndex(index)
    _observe(lambda: window.sim_app_config.selected_laser_nm == 561 and not controller.live_laser_enabled)
    assert not _lit(daq)
    assert not any(event[0] == "gate" and event[-1] for event in daq.aotf_calls[calls_before_switch:])
    assert not ui.button_live_laser.isChecked()
    assert ui.slider_live_power.value() == 23


@pytest.mark.parametrize("dismiss", ["close", "escape"])
def test_dismiss_disconnected_live_disarms_and_reopen_stays_dark(settings_live, dismiss):
    window, live, controller, daq = settings_live
    _ready_to_arm(live, daq)
    _arm(live, controller, daq)

    if dismiss == "escape":
        QtTest.QTest.keyClick(live, QtCore.Qt.Key_Escape)
    else:
        live.close()
    _observe(lambda: not live.isVisible() and not controller.live_laser_enabled and not _lit(daq))

    calls_before_reopen = len(daq.aotf_calls)
    window.ui.btn_sCMOS_live.click()
    _observe(live.isVisible)
    assert not live.ui.button_live_laser.isChecked()
    assert live.ui.button_live_laser.isEnabled()
    assert not any(event[0] == "gate" and event[-1] for event in daq.aotf_calls[calls_before_reopen:])


@pytest.mark.parametrize("dismiss", ["hide", "minimize"])
def test_hidden_panel_revokes_only_standalone(settings_live, dismiss):
    window, live, controller, daq = settings_live
    _ready_to_arm(live, daq)
    _arm(live, controller, daq)
    if dismiss == "hide":
        live.hide()
    else:
        live.showMinimized()
    _observe(lambda: not _lit(daq) and not controller.live_laser_enabled)
    window.ui.btn_sCMOS_live.click()
    _observe(lambda: live.isVisible() and not live.isMinimized())
    assert live.ui.button_live_laser.isEnabled()
    assert not _lit(daq)


def test_main_window_shutdown_disarms_disconnected_standalone(settings_live):
    window, live, controller, daq = settings_live
    _ready_to_arm(live, daq)
    _arm(live, controller, daq)

    window.close()
    _observe(lambda: getattr(window, "_close_accepted", False))
    assert not controller.live_laser_enabled
    assert not _lit(daq)



@pytest.mark.parametrize("armed", [False, True])
def test_connect_and_select_patterns_without_power_writes(settings_live, monkeypatch, armed):
    from PyQt5.QtWidgets import QMessageBox

    window, live, controller, daq = settings_live
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: None)
    window.refresh_sim_slm_devices()
    _observe(lambda: bool(window.sim_available_slms) and window.ui.btn_SLM_connection.isEnabled())
    if armed:
        _arm(live, controller, daq)
    start = list(daq.aotf_calls)
    window.ui.btn_SLM_connection.click()
    _observe(lambda: window.sim_slm_connected and window._slm_connect_thread is None)
    assert controller.live_laser_enabled is armed
    if armed:
        assert daq.aotf_calls == start

    combo = window.ui.cmb_SLM_immediateRO
    orders = [i["index"] for i in controller.list_immediate_running_orders(488) if i["selectable"]]
    assert len(orders) >= 2
    from sim_control.controller import WHITE_TEST_PATTERN
    start = list(daq.aotf_calls)
    for pattern in [orders[0], WHITE_TEST_PATTERN, orders[1], None]:
        idx = combo.findData(pattern)
        assert combo.isEnabled() and idx >= 0
        combo.setCurrentIndex(idx)
        combo.activated[int].emit(idx)
        assert controller.live_laser_enabled is armed
        assert daq.aotf_calls == start
        assert window.sim_immediate_active_ro_index == pattern
    if armed:
        assert _lit(daq)
        live.ui.slider_live_power.setValue(57)
        assert daq._aotf_static_voltage == pytest.approx(2.85)
        live.ui.button_live_laser.click()
    assert not _lit(daq)


def test_pattern_failure_closes_independent_live(settings_live, monkeypatch):
    from PyQt5.QtWidgets import QMessageBox
    from sim_control.controller import WHITE_TEST_PATTERN

    window, live, controller, daq = settings_live
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: None)
    window.refresh_sim_slm_devices()
    _observe(lambda: bool(window.sim_available_slms))
    window.ui.btn_SLM_connection.click()
    _observe(lambda: window.sim_slm_connected and window._slm_connect_thread is None)
    _arm(live, controller, daq)
    original = controller.slm_adapter.set_white_test_pattern
    def fail_on_enable(enabled):
        if enabled:
            raise RuntimeError("simulated SLM error")
        return original(enabled)
    monkeypatch.setattr(controller.slm_adapter, "set_white_test_pattern", fail_on_enable)
    combo = window.ui.cmb_SLM_immediateRO
    idx = combo.findData(WHITE_TEST_PATTERN)
    combo.setCurrentIndex(idx)
    combo.activated[int].emit(idx)
    _observe(lambda: not controller.live_laser_enabled and not _lit(daq))

def test_manual_on_after_pattern_and_off_does_not_clear_pattern(settings_live, monkeypatch):
    from PyQt5.QtWidgets import QMessageBox
    from sim_control.controller import WHITE_TEST_PATTERN
    window, live, controller, daq = settings_live
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: None)
    window.refresh_sim_slm_devices()
    _observe(lambda: bool(window.sim_available_slms))
    window.ui.btn_SLM_connection.click()
    _observe(lambda: window.sim_slm_connected and window._slm_connect_thread is None)
    combo = window.ui.cmb_SLM_immediateRO
    idx = combo.findData(WHITE_TEST_PATTERN)
    assert idx >= 0
    combo.setCurrentIndex(idx)
    combo.activated[int].emit(idx)
    assert controller.slm_adapter.white_test_pattern_enabled and not _lit(daq)
    _arm(live, controller, daq)
    live.ui.button_live_laser.click()
    assert not _lit(daq)
    assert controller.slm_adapter.white_test_pattern_enabled
    assert combo.currentData() == WHITE_TEST_PATTERN
