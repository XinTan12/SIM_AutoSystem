"""AOTF sidebar and Live authority; all output operations use a fake."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PyQt5 import QtCore, QtTest, QtWidgets

from sim_control.controller import WHITE_TEST_PATTERN
from sim_control.live_view import SimLiveViewWindow
from sim_control.main_window import SimMainWindow


@pytest.fixture
def live():
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    window = SimLiveViewWindow()
    yield app, window
    window.hide()
    window.deleteLater()
    app.processEvents()


def test_aotf_sidebar_layout_and_presets_do_not_emit_on_recall(live):
    app, window = live
    ui = window.ui
    edits = QtTest.QSignalSpy(window.live_power_changed)
    record_edits = QtTest.QSignalSpy(window.record_power_changed)
    window.set_aotf_controls(visible=True, live=16, record=72, editable=True)
    window.show()
    window.resize(620, 335)
    app.processEvents()

    assert ui.group_camera_settings.geometry().bottom() < ui.group_aotf_power.geometry().top()
    assert ui.group_aotf_power.geometry().bottom() < ui.group_histogram.geometry().top()
    assert ui.sidebar_scroll.verticalScrollBar().maximum() > 0
    assert ui.histogram_view.height() >= ui.histogram_view.minimumHeight()
    assert ui.slider_live_power.orientation() == QtCore.Qt.Horizontal
    assert (ui.spin_live_power.minimum(), ui.spin_live_power.maximum()) == (0, 100)
    assert (ui.spin_record_power.minimum(), ui.spin_record_power.maximum()) == (0, 100)
    assert ui.slider_live_power.value() == ui.spin_live_power.value() == 16
    assert ui.slider_record_power.value() == ui.spin_record_power.value() == 72
    assert not edits and not record_edits

    ui.slider_live_power.setValue(55)
    ui.spin_record_power.setValue(48)
    assert ui.spin_live_power.value() == 55 and list(edits) == [[55]]
    assert ui.slider_record_power.value() == 48 and list(record_edits) == [[48]]


@pytest.fixture
def owner(live, monkeypatch):
    _app, window = live
    window.show()
    history = []
    controller = SimpleNamespace(
        aotf_pattern_wavelength_nm=488,
        aotf_shutdown_pending=False,
        live_laser_enabled=False,
        is_immediate_live_engaged=True,
        set_aotf_preview_ready=lambda ready: history.append(("ready", ready)),
    )

    def power(wavelength, armed, percent, **_opts):
        history.append(("power", wavelength, armed, percent))
        controller.live_laser_enabled = armed

    def stop(**_opts):
        history.append(("dark",))
        controller.live_laser_enabled = False
        controller.aotf_pattern_wavelength_nm = None
        controller.aotf_shutdown_pending = False
        controller.is_immediate_live_engaged = False
        window_owner._sim_live_stop_pending = False

    controller.set_live_laser = power
    controller.activate_white_test_pattern = lambda nm, **_opts: history.append(("white", nm))
    controller.activate_immediate_running_order = (
        lambda ro, nm, **_opts: history.append(("pattern", ro, nm))
    )
    settings = SimpleNamespace(
        live_percent={488: 11, 561: 3},
        record_percent={488: 22, 561: 4},
        available=lambda wavelength, **_kwargs: wavelength in (488, 561),
    )
    window_owner = SimpleNamespace(
        sim_camera_connected=True, sim_slm_connected=True,
        sim_preview_requested=True, sim_preview_active=True,
        sim_preview_stop_in_progress=False, sim_preview_started_confirmed=False,
        sim_preview_restart_requested=False, sim_acquisition_in_progress=False,
        sim_preview_window=window, sim_preview_controller=SimpleNamespace(active=True),
        sim_acquisition_controller=controller,
        sim_app_config=SimpleNamespace(
            aotf=settings, selected_laser_nm=488,
            backend=SimpleNamespace(simulation_mode=True),
        ),
        stop_immediate_live_mode=stop, _immediate_live_active_or_pending=lambda: controller.is_immediate_live_engaged,
        update_sim_camera_action_buttons=lambda: SimMainWindow._sync_aotf_live_controls(window_owner),
        sim_preview_restart_timer=SimpleNamespace(stop=lambda: None),
    )
    window_owner.stop_sim_preview = lambda **opts: SimMainWindow.stop_sim_preview(window_owner, **opts)
    window_owner.start_sim_preview = lambda: history.append(("preview",))
    window_owner.sim_preview_controller.stop = lambda **_opts: history.append(("camera-stop",))
    monkeypatch.setattr(SimMainWindow, "_sim_runtime_busy", lambda *args, **opts: False)
    monkeypatch.setattr(SimMainWindow, "_async_sim_hardware_available", lambda *_args: False)
    monkeypatch.setattr(SimMainWindow, "_reject_when_daq_unsynced", lambda *args, **opts: False)
    monkeypatch.setattr(
        SimMainWindow, "update_sim_slm_controls",
        lambda w: SimMainWindow._sync_aotf_live_controls(w),
    )
    monkeypatch.setattr(SimMainWindow, "_submit_sim_config_snapshot", lambda _w: None)
    monkeypatch.setattr(SimMainWindow, "_update_single_capture_button", lambda _w: None)
    monkeypatch.setattr(SimMainWindow, "_single_capture_camera_unavailable", lambda _w: False)
    return window_owner, controller, history


def test_manual_live_laser_requires_visible_panel_but_not_frame_or_pattern(owner):
    window_owner, controller, history = owner
    window_owner.sim_preview_window.hide()
    ui = window_owner.sim_preview_window.ui
    SimMainWindow._sync_aotf_live_controls(window_owner)
    assert not ui.button_live_laser.isEnabled()
    SimMainWindow._on_aotf_laser_requested(window_owner, True)
    assert history == []

    window_owner.sim_preview_window.show()
    controller.aotf_pattern_wavelength_nm = None
    SimMainWindow._sync_aotf_live_controls(window_owner)
    assert ui.button_live_laser.isEnabled() and not ui.button_live_laser.isChecked()

    SimMainWindow._on_aotf_power_preset(window_owner, "live", 64)
    SimMainWindow._on_aotf_power_preset(window_owner, "record", 30)
    assert not history
    SimMainWindow._on_aotf_laser_requested(window_owner, True)
    assert history[-1] == ("power", 488, True, 64)
    SimMainWindow._on_aotf_power_preset(window_owner, "live", 0)
    assert history[-1] == ("power", 488, True, 0)
    assert ui.button_live_laser.isChecked()
    SimMainWindow._on_aotf_laser_requested(window_owner, False)
    assert history[-1] == ("power", 488, False, 0)
    assert not ui.button_live_laser.isChecked()
    assert controller.aotf_pattern_wavelength_nm is None
    controller.aotf_pattern_wavelength_nm = 488

    window_owner.sim_app_config.selected_laser_nm = 561
    SimMainWindow._sync_aotf_live_controls(window_owner)
    assert not ui.button_live_laser.isEnabled()
    assert ui.spin_live_power.value() == 3
    assert ui.spin_record_power.value() == 4
    window_owner.sim_app_config.selected_laser_nm = 488
    SimMainWindow._sync_aotf_live_controls(window_owner)
    assert ui.spin_record_power.value() == 30


@pytest.mark.parametrize("armed", [False, True])
def test_gui_pattern_switch_does_not_issue_power_command(owner, armed):
    window_owner, controller, history = owner
    controller.live_laser_enabled = armed
    assert SimMainWindow._activate_immediate_now(window_owner, 1, 488)
    assert SimMainWindow._activate_immediate_now(window_owner, WHITE_TEST_PATTERN, 488)
    assert history == [("pattern", 1, 488), ("white", 488)]
    assert controller.live_laser_enabled is armed


def test_preview_restart_disarms_without_automatic_rearm(owner):
    window_owner, controller, history = owner
    window_owner.sim_preview_started_confirmed = True
    controller.live_laser_enabled = True
    SimMainWindow.restart_sim_preview_with_current_settings(window_owner)
    assert history == [("ready", False), ("dark",), ("camera-stop",)]
    assert not controller.live_laser_enabled
    SimMainWindow.slot_handle_sim_preview_status(window_owner, "preview_stopped", {})
    assert history[-2:] == [("ready", False), ("preview",)]
    assert not window_owner.sim_preview_started_confirmed
    assert window_owner.sim_preview_window.ui.button_live_laser.isEnabled()
    assert not window_owner.sim_preview_window.ui.button_live_laser.isChecked()

def test_fault_retries_off_instead_of_arming(owner, monkeypatch):
    window_owner, controller, history = owner
    controller.aotf_shutdown_pending = True
    window_owner.sim_preview_started_confirmed = True
    monkeypatch.setattr(SimMainWindow, "_refresh_or_retry_slm", lambda _w: history.append(("retry",)))
    SimMainWindow._sync_aotf_live_controls(window_owner)
    button = window_owner.sim_preview_window.ui.button_live_laser
    assert button.text() == "Retry Laser Off"
    assert button.isEnabled() and not button.isChecked()
    SimMainWindow._on_aotf_laser_requested(window_owner, True)
    assert history == [("retry",)]


def test_camera_disconnect_waits_for_preview_stop_and_off(owner, monkeypatch):
    window_owner, controller, history = owner
    controller.live_laser_enabled = True
    window_owner._sim_aotf_camera_disconnect_pending = True
    window_owner.sim_preview_stop_in_progress = True
    continuations = []
    monkeypatch.setattr(
        QtCore.QTimer, "singleShot", lambda _ms, continuation: continuations.append(continuation)
    )
    monkeypatch.setattr(
        SimMainWindow, "btn_sCMOS_connection_function", lambda _w: history.append(("disconnect",))
    )
    SimMainWindow._continue_aotf_camera_disconnect_after_dark(window_owner)
    assert history == [] and len(continuations) == 1
    window_owner.sim_preview_stop_in_progress = False
    continuations.pop()()
    assert not window_owner._sim_aotf_camera_disconnect_pending
    assert history == [("dark",), ("disconnect",)]

@pytest.fixture
def dispatch(owner, monkeypatch):
    window_owner, controller, history = owner
    window_owner.sim_app_config.backend.simulation_mode = False
    window_owner.sim_preview_started_confirmed = True
    pending = []

    def submit(window, operation, success, _failure, title):
        window._sim_hardware_command_dispatch = SimpleNamespace(title=title)
        pending.append((operation, success))
        SimMainWindow._sync_aotf_live_controls(window)
        return True

    def run_worker():
        pending[0][0]()

    def ack():
        _operation, success = pending.pop(0)
        success(None)
        window_owner._sim_hardware_command_dispatch = None
        window_owner._sim_preview_activation_cancel = None
        SimMainWindow._sync_aotf_live_controls(window_owner)

    monkeypatch.setattr(SimMainWindow, "_async_sim_hardware_available", lambda *_: True)
    monkeypatch.setattr(
        SimMainWindow, "_sim_runtime_busy",
        lambda window, **_opts: getattr(window, "_sim_hardware_command_dispatch", None) is not None,
    )
    monkeypatch.setattr(SimMainWindow, "_start_sim_hardware_command", submit)
    return run_worker, ack, pending


def test_pending_first_arm_blocks_100_to_0_and_manual_off_locks_edits(owner, dispatch):
    window_owner, controller, history = owner
    run_worker, ack, _pending = dispatch
    panel = window_owner.sim_preview_window.ui
    presets = window_owner.sim_app_config.aotf
    SimMainWindow._on_aotf_power_preset(window_owner, "live", 100)

    SimMainWindow._on_aotf_laser_requested(window_owner, True)
    assert not panel.slider_live_power.isEnabled() and not panel.spin_record_power.isEnabled()
    SimMainWindow._on_aotf_power_preset(window_owner, "live", 0)
    assert not history and presets.live_percent[488] == panel.spin_live_power.value() == 100

    # The worker has set its state, but Qt has not consumed the completion.
    run_worker()
    assert controller.live_laser_enabled
    SimMainWindow._sync_aotf_live_controls(window_owner)
    assert not panel.spin_live_power.isEnabled()
    SimMainWindow._on_aotf_power_preset(window_owner, "live", 0)
    assert history == [("power", 488, True, 100)]
    assert presets.live_percent[488] == 100
    ack()
    assert panel.spin_live_power.isEnabled()

    SimMainWindow._on_aotf_laser_requested(window_owner, False)
    assert not panel.slider_live_power.isEnabled() and not panel.spin_record_power.isEnabled()
    SimMainWindow._on_aotf_power_preset(window_owner, "record", 99)
    assert presets.record_percent[488] == 22
    run_worker()
    ack()
    assert not controller.live_laser_enabled
    assert controller.aotf_pattern_wavelength_nm == 488
    assert panel.spin_record_power.isEnabled()


def test_queued_armed_power_reaches_hardware_before_same_wave_switch(owner, dispatch, monkeypatch):
    window_owner, controller, history = owner
    run_worker, ack, _pending = dispatch
    controller.live_laser_enabled = True
    timers = []
    monkeypatch.setattr(QtCore.QTimer, "singleShot", lambda _delay, fn: timers.append(fn))
    SimMainWindow._on_aotf_power_preset(window_owner, "live", 85)
    SimMainWindow._on_aotf_power_preset(window_owner, "live", 40)
    SimMainWindow._on_aotf_power_preset(window_owner, "live", 0)
    run_worker()
    ack()
    assert history == [("power", 488, True, 85)]

    # A same-wave pattern cannot overtake the scheduled zero-power update.
    assert SimMainWindow._activate_immediate_now(window_owner, WHITE_TEST_PATTERN, 488) is False
    for timer in timers:
        timer()
    run_worker()
    ack()
    assert history == [("power", 488, True, 85), ("power", 488, True, 0)]
    assert controller.live_laser_enabled

    SimMainWindow._activate_immediate_now(window_owner, WHITE_TEST_PATTERN, 488)
    run_worker()
    ack()
    assert history[-1] == ("white", 488)
    assert len(history) == 3
