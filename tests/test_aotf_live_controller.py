"""AOTF Live: controller → simulated SLM + actual fake DAQ log, no physical devices."""

from __future__ import annotations

from threading import Event
from types import SimpleNamespace

import pytest
from PyQt5 import QtWidgets

from sim_control import aotf_live
from sim_control.aotf import AotfConfig
from sim_control.controller import SimAcquisitionController
from sim_control.errors import HardwareError
from sim_control.main_window import SimMainWindow
from sim_control.main_window.runtime import _SimHardwareDispatch
from sim_control.models import AppConfig, BackendConfig


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def rig(app):
    cfg = AppConfig(config_version=26, aotf=AotfConfig(), backend=BackendConfig(simulation_mode=True))
    owner = SimAcquisitionController(app_config=cfg)
    try:
        owner.connect_slm()
        owner.refresh_immediate_running_orders()
        orders = [i["index"] for i in owner.list_immediate_running_orders(488) if i["selectable"]]
        assert len(orders) >= 2
        calls = owner.daq_adapter._daq.aotf_calls
        calls.clear()
        yield owner, orders, calls
    finally:
        assert owner.shutdown(wait=True, timeout_ms=4000)


def off_confirmed(calls):
    assert [(i[0], i[-1]) for i in calls[-3:]] == [("gate", 0), ("ao0", 0), ("close", "close")]


def arm(owner, orders):
    owner.set_aotf_preview_ready(True)
    owner.activate_immediate_running_order(orders[0], 488)
    assert owner.set_live_laser(488, True, 40)


def test_regular_white_and_back_never_touch_ao_or_do(rig):
    owner, orders, calls = rig
    owner.activate_immediate_running_order(orders[0], 488)
    owner.activate_white_test_pattern(488)
    owner.activate_immediate_running_order(orders[1], 488)
    assert not owner.live_laser_enabled and not calls
    with pytest.raises(HardwareError, match="首帧"):
        owner.set_live_laser(488, True, 40)
    assert not calls
    owner.set_aotf_preview_ready(True)
    assert owner.set_live_laser(488, True, 40)
    assert [(i[0], i[-1]) for i in calls] == [("gate", 0), ("ao0", 2.0), ("gate", 1 << 10)]
    calls.clear()
    owner.activate_immediate_running_order(orders[0], 488)
    owner.activate_white_test_pattern(488)
    assert owner.slm_adapter.white_test_pattern_enabled
    owner.activate_immediate_running_order(orders[1], 488)
    assert not owner.slm_adapter.white_test_pattern_enabled
    assert owner.live_laser_enabled and not calls
    assert owner.set_live_laser(488, True, 60)
    assert [(i[0], i[-1]) for i in calls] == [("ao0", 3.0)]
    assert owner.set_live_laser(488, True, 0)
    assert [(i[0], i[-1]) for i in calls[-2:]] == [("gate", 0), ("ao0", 0.0)]
    calls.clear()
    owner.activate_white_test_pattern(488)
    assert owner.live_laser_enabled and not calls
    assert owner.set_live_laser(488, True, 10)
    assert calls[-1][-1] == 1 << 10
    assert not owner.set_live_laser(488, False, 0)
    off_confirmed(calls)
    assert owner.aotf_pattern_wavelength_nm == 488 and owner.slm_adapter.white_test_pattern_enabled
    calls.clear()
    owner.activate_immediate_running_order(orders[0], 488)
    assert not owner.live_laser_enabled and not calls


@pytest.mark.parametrize("reason", ["wave", "no-pattern", "cancel", "error", "disconnect", "invalid-frame"])
def test_switch_failure_or_loss_of_authority_closes_both_outputs(rig, reason):
    owner, orders, calls = rig
    arm(owner, orders)
    calls.clear()
    if reason == "wave":
        owner.activate_white_test_pattern(561)
        assert owner.aotf_pattern_wavelength_nm == 561
    elif reason == "no-pattern":
        owner.stop_immediate_live()
    elif reason == "cancel":
        event = Event()
        event.set()
        assert not owner.activate_immediate_running_order(orders[1], 488, cancel_event=event)
    elif reason == "error":
        with pytest.raises(HardwareError):
            owner.activate_immediate_running_order(-123, 488)
    elif reason == "disconnect":
        owner.disconnect_slm()
    else:
        owner.set_aotf_preview_ready(False)
        with pytest.raises(HardwareError, match="首帧"):
            owner.set_live_laser(488, True, 90)
    off_confirmed(calls)
    assert not owner.live_laser_enabled


def test_watchdog_closes_outputs_before_blocked_native_call_can_return(rig, monkeypatch):
    owner, orders, calls = rig
    arm(owner, orders)
    calls.clear()
    released = Event()
    backend = owner.daq_adapter._daq
    close, switch = backend.close_aotf_static, owner.slm_adapter.set_white_test_pattern

    def track_close():
        close()
        released.set()

    def delayed(enabled):
        if enabled:
            assert released.wait(2), "Native call was still blocking the only shutdown path"
            off_confirmed(calls)
        return switch(enabled)

    monkeypatch.setattr(backend, "close_aotf_static", track_close)
    monkeypatch.setattr(owner.slm_adapter, "set_white_test_pattern", delayed)
    monkeypatch.setattr(aotf_live, "PATTERN_TIMEOUT_S", 0.08)
    with pytest.raises(HardwareError, match="超时"):
        owner.activate_white_test_pattern(488)
    assert not owner.live_laser_enabled
    assert owner.aotf_pattern_wavelength_nm is None
    assert not owner.slm_adapter.white_test_pattern_enabled
    off_confirmed(calls)


def test_failure_during_off_blocks_new_pattern_and_power_until_retry(rig, monkeypatch):
    owner, orders, calls = rig
    arm(owner, orders)
    calls.clear()

    def lost(*args, **kwargs):
        raise HardwareError("No DAQ ACK")

    with monkeypatch.context() as patch:
        patch.setattr(owner.daq_adapter._daq, "write_aotf_static", lost)
        with pytest.raises(HardwareError, match="No DAQ ACK"):
            owner.stop_immediate_live()
    assert owner.aotf_shutdown_pending
    with pytest.raises(HardwareError):
        owner.set_live_laser(488, True, 1)
    with pytest.raises(HardwareError):
        owner.activate_white_test_pattern(488)
    assert owner.aotf_shutdown_pending
    assert not any(row[0] in ("gate", "ao0") for row in calls)
    owner.stop_immediate_live()
    assert not owner.is_immediate_live_engaged
    off_confirmed(calls)


def test_process_loss_heartbeat_surfaces_latch_without_auto_retry(rig, monkeypatch):
    owner, orders, calls = rig
    arm(owner, orders)
    calls.clear()
    status = []

    def lost():
        raise HardwareError("lost NI child")

    monkeypatch.setattr(owner.daq_adapter, "check_live_health", lost)
    window = SimpleNamespace(
        sim_acquisition_controller=owner, sim_app_config=SimpleNamespace(aotf=AotfConfig()),
        sim_preview_window=SimpleNamespace(set_status=status.append), _aotf_queued_power_seq=4,
        update_sim_slm_controls=lambda: None, update_sim_camera_action_buttons=lambda: None,
    )
    SimMainWindow._check_aotf_live_health(window)
    assert window._sim_preview_pattern_stop_failed and window._aotf_queued_power_seq is None
    assert "lost NI child" in status[-1] and not calls


@pytest.mark.parametrize("stale", ["", "camera", "wavelength", "generation", "controller", "fault", "active"])
def test_handoff_continuation_is_bound_to_current_dark_session(stale):
    command = _SimHardwareDispatch(None, title="immediate-live stop")
    window = SimpleNamespace(
        _sim_hardware_command_dispatch=command, sim_acquisition_controller=object(),
        sim_app_config=SimpleNamespace(aotf=AotfConfig(), selected_laser_nm=488),
        _immediate_live_active_or_pending=lambda: stale == "active",
    )
    handoffs = []
    assert SimMainWindow._defer_aotf_record(window, lambda: handoffs.append("record"))
    assert not SimMainWindow._defer_aotf_record(window, lambda: handoffs.append("overwritten"))
    if stale == "camera":
        window._sim_aotf_camera_disconnect_pending = True
    elif stale == "generation":
        window._sim_preview_request_generation = 1
    elif stale == "wavelength":
        window.sim_app_config.selected_laser_nm = 561
    elif stale == "controller":
        window.sim_acquisition_controller = object()
    elif stale == "fault":
        window._sim_preview_pattern_stop_failed = True
    command.after_dark()
    assert handoffs == ([] if stale else ["record"])


@pytest.mark.parametrize("command", ["power adjustment", "laser switch", "activation", "stop"])
def test_unstarted_light_commands_cannot_leave_previous_power_on(rig, monkeypatch, command):
    from sim_control.main_window import runtime

    owner, orders, calls = rig
    arm(owner, orders)
    calls.clear()
    closed = Event()
    backend = owner.daq_adapter._daq
    close = backend.close_aotf_static

    def acknowledge():
        close()
        closed.set()

    monkeypatch.setattr(backend, "close_aotf_static", acknowledge)
    callbacks = []
    monkeypatch.setattr(runtime, "QTimer", SimpleNamespace(singleShot=lambda _, cb: callbacks.append(cb)))
    window = SimpleNamespace(sim_acquisition_controller=owner, _aotf_queued_power_seq=2,
                             sim_app_config=SimpleNamespace(aotf=AotfConfig()))
    record = _SimHardwareDispatch(None, title="immediate-live " + command)
    assert SimMainWindow._fail_sim_hardware_command_launch(window, record, "simulated start failure")
    assert not record.begin()  # a late QThread cannot re-arm
    assert window._sim_preview_pattern_stop_failed and window._aotf_queued_power_seq is None
    assert closed.wait(2) and owner.aotf_shutdown_pending
    off_confirmed(calls)
    assert callbacks  # no GUI callback had to run for emergency off
    owner.stop_immediate_live()
    assert not owner.is_immediate_live_engaged


@pytest.mark.parametrize("result", ["ready", "timeout", "new-wave", "runtime-new-wave"])
def test_mcu_trigger_waits_for_dark_and_never_replays_stale_request(result, monkeypatch):
    from PyQt5.QtWidgets import QMessageBox

    monkeypatch.setattr(QMessageBox, "warning", lambda *_: None)
    cfg = AppConfig(config_version=26, aotf=AotfConfig(), backend=BackendConfig(simulation_mode=True))
    cfg.selected_laser_nm = 488
    cfg.aotf.record_percent[488] = 31
    tasks = []
    owner = SimpleNamespace(
        require_slm_repertoire=lambda: SimpleNamespace(mask_radius_mm=1.75),
        start_single_acquisition=lambda task, **kw: (tasks.append(task) or "fake-id"),
    )
    waiting = _SimHardwareDispatch(None, title="immediate-live stop")

    def stop(**kwargs):
        if window.bright:
            window._sim_hardware_command_dispatch = waiting

    window = SimpleNamespace(
        sim_acquisition_controller=owner, sim_app_config=cfg, sim_camera_connected=True,
        sim_slm_connected=True, sim_preview_active=True, sim_preview_requested=True,
        sim_preview_stop_in_progress=False, sim_preview_restart_requested=False,
        sim_acquisition_in_progress=False, sim_preview_restart_timer=SimpleNamespace(stop=lambda: None),
        bright=True, stop_immediate_live_mode=stop, _immediate_live_active_or_pending=lambda: window.bright,
        sync_sim_camera_config_from_ui=lambda **kw: None, ensure_sim_runtime=lambda: result != "runtime-new-wave",
        stop_sim_preview=lambda wait=True: result != "timeout", update_sim_camera_action_buttons=lambda: None,
        set_sim_camera_controls_enabled=lambda enabled: None,
    )
    assert SimMainWindow.trigger_sim_formal_acquisition(window, trigger_source="mcu_function_trigger")
    assert not tasks
    window.bright = False
    window._sim_hardware_command_dispatch = None
    cfg.aotf.record_percent[488] = 89
    if result == "new-wave":
        cfg.selected_laser_nm = 561
    waiting.after_dark()
    if result == "runtime-new-wave":
        cfg.selected_laser_nm = 561
        for action in window._sim_runtime_pending_actions:
            action()
    if result == "ready":
        assert [(t.laser_wavelength_nm, t.record_percent) for t in tasks] == [(488, 31)]
    else:
        assert not tasks


@pytest.mark.parametrize("failure", ["thread", "worker"])
def test_allocation_failure_uses_same_emergency_shutdown(rig, monkeypatch, failure):
    from sim_control.main_window import runtime

    owner, orders, calls = rig
    arm(owner, orders)
    calls.clear()
    messages, callbacks = [], []
    window = SimpleNamespace(
        sim_acquisition_controller=owner, sim_app_config=SimpleNamespace(aotf=AotfConfig()),
        update_sim_camera_action_buttons=lambda: None, update_sim_slm_controls=lambda: None,
    )

    def boom(*args):
        raise RuntimeError("allocation failed")

    monkeypatch.setattr(runtime, "QTimer", SimpleNamespace(singleShot=lambda _, cb: callbacks.append(cb)))
    monkeypatch.setattr(runtime, "_create_sim_hardware_command_thread",
                        boom if failure == "thread" else lambda _: runtime.QThread())
    if failure == "worker":
        monkeypatch.setattr(runtime, "_ConnectWorker", boom)
    assert SimMainWindow._start_sim_hardware_command(
        window, lambda: pytest.fail("late activation"), None, messages.append, "immediate-live activation"
    )
    assert owner.aotf_shutdown_pending
    while callbacks:
        callbacks.pop(0)()
    assert len(messages) == 1 and "allocation failed" in messages[0]
    assert window._sim_hardware_command_thread is None and window._sim_preview_pattern_stop_failed
    owner.stop_immediate_live()
    off_confirmed(calls)


def test_standalone_without_camera_or_slm(app, monkeypatch):
    cfg = AppConfig(config_version=26, aotf=AotfConfig(), backend=BackendConfig(simulation_mode=True))
    owner = SimAcquisitionController(app_config=cfg)
    try:
        calls = owner.daq_adapter._daq.aotf_calls

        def unexpected(*args, **kwargs):
            pytest.fail("Standalone must not query or drive the SLM")

        with monkeypatch.context() as patch:
            patch.setattr(owner.slm_adapter, "is_connected", unexpected)
            patch.setattr(owner.slm_adapter, "set_white_test_pattern", unexpected)
            assert owner.set_standalone_laser(488, True, 40)
            assert [(row[0], row[-1]) for row in calls] == [
                ("gate", 0), ("ao0", 2.0), ("gate", 1 << 10),
            ]
            assert owner.set_standalone_laser(488, True, 0)
            assert [(row[0], row[-1]) for row in calls[-2:]] == [("gate", 0), ("ao0", 0.0)]
            assert owner.aotf_standalone_wavelength_nm == 488
            assert owner.aotf_pattern_wavelength_nm is None
            assert owner.live_laser_enabled and owner.is_immediate_live_engaged
            owner.stop_immediate_live()
            off_confirmed(calls)
            assert owner.aotf_standalone_wavelength_nm is None
            assert not owner.live_laser_enabled and not owner.is_immediate_live_engaged
    finally:
        assert owner.shutdown(wait=True, timeout_ms=4000)


def test_standalone_preview_and_pattern_handoffs_require_stop(rig):
    owner, orders, calls = rig
    owner.set_aotf_preview_ready(True)
    with pytest.raises(HardwareError):
        owner.set_standalone_laser(488, True, 40)
    owner.set_aotf_preview_ready(False)
    owner.activate_immediate_running_order(orders[0], 488)
    with pytest.raises(HardwareError):
        owner.set_standalone_laser(488, True, 40)
    assert not calls
    owner.stop_immediate_live()
    assert owner.set_standalone_laser(488, True, 40)
    calls.clear()
    with pytest.raises(HardwareError):
        owner.activate_white_test_pattern(488)
    with pytest.raises(HardwareError):
        owner.set_live_laser(488, True, 40)
    assert not calls
    owner.set_aotf_preview_ready(True)
    off_confirmed(calls)
    assert not owner.is_immediate_live_engaged
    owner.set_aotf_preview_ready(False)
    assert not owner.is_immediate_live_engaged


def test_standalone_different_wavelength_never_carries_arm(rig):
    owner, _, calls = rig
    assert owner.set_standalone_laser(488, True, 45)
    calls.clear()
    with pytest.raises(HardwareError, match="波长"):
        owner.set_standalone_laser(561, True, 45)
    off_confirmed(calls)
    assert not owner.is_immediate_live_engaged
    assert not any(call[0] == "gate" and call[-1] for call in calls)


def test_standalone_interrupted_first_write_latches_and_clears(rig, monkeypatch):
    owner, _, calls = rig
    simulated = owner.daq_adapter._daq
    write = simulated.write_aotf_static

    def interrupted(*args, **kwargs):
        applied = write(*args, **kwargs)
        if kwargs["mask"] != kwargs["off_mask"]:
            raise SystemExit("simulated interruption after gate write")
        return applied

    monkeypatch.setattr(simulated, "write_aotf_static", interrupted)
    with pytest.raises(HardwareError, match="中断"):
        owner.set_standalone_laser(488, True, 45)
    off_confirmed(calls)
    assert owner.aotf_shutdown_pending
    assert not owner.live_laser_enabled
    owner.stop_immediate_live()
    assert not owner.is_immediate_live_engaged


def test_standalone_cancel_and_explicit_retry(rig, monkeypatch):
    owner, _, calls = rig
    assert owner.set_standalone_laser(488, True, 40)
    cancel = Event()
    cancel.set()
    assert not owner.set_standalone_laser(488, True, 30, cancel_event=cancel)
    off_confirmed(calls)
    assert not owner.is_immediate_live_engaged
    assert owner.set_standalone_laser(488, True, 40)

    def lost(*args, **kwargs):
        raise HardwareError("No DAQ ACK")

    with monkeypatch.context() as patch:
        patch.setattr(owner.daq_adapter._daq, "write_aotf_static", lost)
        with pytest.raises(HardwareError, match="No DAQ ACK"):
            owner.set_standalone_laser(488, False, 0)
    assert owner.aotf_standalone_wavelength_nm is None
    assert not owner.live_laser_enabled and owner.is_immediate_live_engaged
    with pytest.raises(HardwareError):
        owner.set_standalone_laser(488, True, 40)
    assert not owner.set_standalone_laser(488, False, 0)
    off_confirmed(calls)
    assert not owner.is_immediate_live_engaged
