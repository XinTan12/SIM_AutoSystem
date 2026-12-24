"""AOTF Live buttons must not own the displayed SLM pattern."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from PyQt5.QtCore import QTimer
from PyQt5.QtWidgets import QMessageBox

from sim_control.controller import WHITE_TEST_PATTERN
from tests.microfluidics.test_aotf_sim9_pattern_handoff import mf_live  # noqa: F401
from tests.test_aotf_standalone_async import delayed_command  # noqa: F401
from tests.test_aotf_standalone_gui import _arm, _lit, _observe


@pytest.mark.parametrize("white", [False, True])
@pytest.mark.parametrize("action", ["close_after_off", "close_while_on", "hide_while_on", "minimize_while_on"])
def test_mf_panel_light_changes_keep_slm_pattern(mf_live, monkeypatch, white, action):
    window, live, controller, daq = mf_live
    monkeypatch.setattr(QMessageBox, "warning", lambda *_: None)
    window.ui.btn_sCMOS_connection.click()
    _observe(lambda: window.sim_camera_connected and window._cam_connect_thread is None)
    window.refresh_sim_slm_devices()
    _observe(lambda: bool(window.sim_available_slms) and window.ui.btn_SLM_connection.isEnabled())
    window.ui.btn_SLM_connection.click()
    _observe(lambda: window.sim_slm_connected and window._slm_connect_thread is None)
    slm = controller.slm_adapter
    orders = [order["index"] for order in controller.list_immediate_running_orders(488) if order["selectable"]]
    chosen = WHITE_TEST_PATTERN if white else orders[0]
    combo = window.ui.cmb_SLM_immediateRO
    idx = combo.findData(chosen)
    assert idx >= 0 and combo.isEnabled()
    combo.setCurrentIndex(idx)
    combo.activated[int].emit(idx)
    _observe(lambda: window.sim_immediate_active_ro_index == chosen)

    def check_pattern():
        assert combo.currentData() == chosen
        assert window.sim_immediate_active_ro_index == chosen
        assert controller.aotf_pattern_wavelength_nm == 488
        assert slm.white_test_pattern_enabled == white

    check_pattern()
    # Inject a camera-only delayed stop callback without a frame-generation worker.
    def stop_camera(**_kwargs):
        preview.active = False
        QTimer.singleShot(1, lambda: window.slot_handle_sim_preview_status("preview_stopped", {}))

    preview = SimpleNamespace(active=True, stopping=False, stop=stop_camera)
    with monkeypatch.context() as fake:
        fake.setattr(window, "sim_preview_controller", preview)
        window.sim_preview_active = window.sim_preview_requested = True
        with (
            patch.object(slm, "activate_prepared_patterns", wraps=slm.activate_prepared_patterns) as activate,
            patch.object(slm, "select_running_order", wraps=slm.select_running_order) as select,
            patch.object(slm, "set_white_test_pattern", wraps=slm.set_white_test_pattern) as white_override,
        ):
            _arm(live, controller, daq)
            check_pattern()
            live.ui.button_live_laser.click()
            _observe(lambda: not controller.live_laser_enabled and not _lit(daq))
            check_pattern()
            if action != "close_after_off":
                _arm(live, controller, daq)
            if action.startswith("close"):
                live.close()
                _observe(lambda: not window.sim_preview_active and not window.sim_preview_stop_in_progress)
            elif action.startswith("hide"):
                live.hide()
            else:
                live.showMinimized()
            _observe(lambda: not controller.live_laser_enabled and not _lit(daq))
            check_pattern()
            activate.assert_not_called()
            select.assert_not_called()
            white_override.assert_not_called()
            dev = controller.daq_config.device_name
            assert daq.aotf_calls[-3:] == [("gate", dev, 0), ("ao0", dev, 0), ("close",)]
        if not action.startswith("close"):
            # The explicit main-panel Abort still owns full teardown.
            window.ui.btn_sCMOS_live.click()
            _observe(lambda: not window.sim_preview_active and not window.sim_preview_stop_in_progress)
            assert not controller.is_immediate_live_engaged and combo.currentData() is None
            assert not slm.white_test_pattern_enabled


@pytest.fixture
def settings_live(mf_live):
    return mf_live


@pytest.mark.parametrize("pending_off", [False, True])
@pytest.mark.parametrize("before_ack", [False, True])
def test_hide_during_pending_laser_command_keeps_pattern(settings_live, delayed_command, pending_off, before_ack):
    window, live, controller, daq = settings_live
    before, run, after, acknowledge = delayed_command
    window.refresh_sim_slm_devices()
    _observe(lambda: bool(window.sim_available_slms) and window.ui.btn_SLM_connection.isEnabled())
    window.ui.btn_SLM_connection.click()
    _observe(lambda: window.sim_slm_connected and window._slm_connect_thread is None)
    combo = window.ui.cmb_SLM_immediateRO
    idx = combo.findData(WHITE_TEST_PATTERN)
    assert idx >= 0 and combo.isEnabled()
    combo.setCurrentIndex(idx)
    combo.activated[int].emit(idx)
    _observe(lambda: controller.slm_adapter.white_test_pattern_enabled)
    if pending_off:
        controller.set_manual_live_laser(488, True, 31)
        window.update_sim_slm_controls()
    live.ui.button_live_laser.click()
    _observe(before.is_set)
    if before_ack:
        run.set()
        _observe(after.is_set)
        assert _lit(daq) is not pending_off
    start = len(daq.aotf_calls)
    live.hide()
    run.set()
    acknowledge.set()
    _observe(lambda: window._sim_hardware_command_thread is None and not _lit(daq))
    assert not controller.live_laser_enabled
    assert not controller.aotf_shutdown_pending
    assert controller.slm_adapter.white_test_pattern_enabled
    assert combo.currentData() == WHITE_TEST_PATTERN
    assert not any(call[0] == "gate" and call[-1] for call in daq.aotf_calls[start:])
