"""Post-SIM9 coordination tests with no hardware or real Qt event loop."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from sim_control.controller import SimAcquisitionController
from sim_control.errors import HardwareError
from sim_control.models import DaqLineConfig
from sim_control.main_window import post_sim9_pattern as post
from sim_control.slm_repertoire import SlmRepertoireProfile


def _item(index, wavelength, *, slot="3dir", selectable=True):
    return {
        "index": index,
        "name": f"{wavelength}_1.75_2d_imm_{slot}",
        "parsed_wavelength_nm": wavelength,
        "preview_slot": slot,
        "selectable": selectable,
    }


@pytest.fixture
def rig(monkeypatch):
    scheduled = []
    monkeypatch.setattr(post.QTimer, "singleShot", lambda ms, fn: scheduled.append((ms, fn)))
    monkeypatch.setattr(post.sip, "isdeleted", lambda _: False)
    items = [_item(8, 638), _item(9, 647)]
    profile = SlmRepertoireProfile("2d_1.75", ((8, items[0]["name"]), (9, items[1]["name"])),
                                  1.75, "repertoire_name")
    controller = SimpleNamespace(
        repertoire_profile=profile, is_busy=False, is_immediate_live_engaged=False,
        list_immediate_running_orders=Mock(side_effect=lambda _: items),
    )
    combo = SimpleNamespace(
        currentData=Mock(return_value=None),
        findData=lambda index: next((i for i, item in enumerate(items) if item["index"] == index), -1),
        itemText=lambda row: items[row]["name"],
    )
    window = SimpleNamespace(
        sim_app_config=SimpleNamespace(system="microfluidics", aotf=object(), selected_laser_nm=638),
        sim_acquisition_controller=controller, sim_current_task_id="capture",
        sim_slm_connected=True, sim_camera_connected=True,
        ui=SimpleNamespace(cmb_SLM_immediateRO=combo),
        _aotf_output_ready=Mock(return_value=True), _sim_runtime_busy=lambda: False,
        _activate_immediate_now=Mock(), update_sim_slm_controls=Mock(),
    )
    return window, profile, items, scheduled


@pytest.mark.parametrize("outcomes", [
    (("capture", "ready"), ("publication", "saved")),
    (("publication", "saved"), ("capture", "ready")),
])
def test_join_waits_for_both_and_executes_once(rig, outcomes):
    window, profile, _, scheduled = rig
    post.arm(window, "capture", "publication", 638, profile)
    post.event(window, "old", "ready")
    post.event(window, "old", "saved")
    post.event(window, *outcomes[0])
    assert not scheduled
    post.event(window, *outcomes[1])
    post.event(window, *outcomes[1])
    assert len(scheduled) == 1
    _, callback = scheduled.pop()
    callback()
    callback()
    window._activate_immediate_now.assert_called_once_with(8, 638, dark_default=True)


@pytest.mark.parametrize(("options", "selected"), [
    ([_item(9, 647)], 9),
    ([_item(9, 647), _item(10, 647)], None),
    ([_item(8, 638), _item(10, 638), _item(9, 647)], None),
    ([_item(8, 638, slot="f1"), _item(9, 647, selectable=False)], None),
    ([], None),
])
def test_choose_only_unique_selectable_3dir(rig, options, selected):
    window, profile, items, scheduled = rig
    items[:] = options
    post.arm(window, "capture", "publication", 638, profile)
    post.event(window, "capture", "ready")
    post.event(window, "publication", "saved")
    scheduled.pop()[1]()
    if selected is None:
        window._activate_immediate_now.assert_not_called()
    else:
        window._activate_immediate_now.assert_called_once_with(selected, 638, dark_default=True)


@pytest.mark.parametrize("superseding", [
    "capture_failure", "save_failure", "closing", "user_choice", "new_capture",
    "new_wavelength", "disconnected_slm", "new_profile", "light_or_pattern_engaged",
])
def test_late_scheduled_callback_does_not_override_any_new_state(rig, superseding):
    window, profile, _, scheduled = rig
    post.arm(window, "capture", "publication", 638, profile)
    post.event(window, "capture", "ready")
    post.event(window, "publication", "saved")
    if superseding == "capture_failure":
        post.event(window, "capture", "failed")
    elif superseding == "save_failure":
        post.event(window, "publication", "failed")
    elif superseding == "closing":
        window._sim_stage_position_closing = True
    elif superseding == "user_choice":
        post.cancel(window)
    elif superseding == "new_capture":
        window.sim_current_task_id = "new"
        post.arm(window, "new", "new-publication", 638, profile)
    elif superseding == "new_wavelength":
        window.sim_app_config.selected_laser_nm = 561
    elif superseding == "disconnected_slm":
        window.sim_slm_connected = False
    elif superseding == "new_profile":
        window.sim_acquisition_controller.repertoire_profile = object()
    else:
        window.sim_acquisition_controller.is_immediate_live_engaged = True
    scheduled.pop()[1]()
    window._activate_immediate_now.assert_not_called()


@pytest.mark.parametrize(("status", "completed", "paths", "expected"), [
    ("complete", 3, ("final.tif",), True),
    ("cancelled", 2, ("final.tif",), False),
    ("complete", 2, ("final.tif",), False),
    ("complete", 3, ("frames.partial-z.tif",), False),
    ("complete", 3, ("positions.csv",), False),
    ("failed", 3, ("final.tif",), False),
])
def test_z_stack_requires_complete_successful_publication(rig, monkeypatch, status, completed, paths, expected):
    from PyQt5.QtWidgets import QMessageBox
    from sim_control.main_window.window import SimMainWindow

    window, profile, _, scheduled = rig
    post.arm(window, "capture", "capture", 638, profile)
    monkeypatch.setattr(QMessageBox, "information", Mock())
    monkeypatch.setattr(SimMainWindow, "_clear_sim_raw_pending_save_path", Mock())
    window.poll_sim_stage_position = Mock()
    window.update_sim_camera_action_buttons = Mock()
    window.set_sim_camera_controls_enabled = Mock()
    window.sim_resume_preview_after_acquisition = False
    result = SimpleNamespace(
        task_id="capture", status=status, completed_layers=completed, total_layers=3, output_paths=paths,
    )
    SimMainWindow.slot_handle_sim_z_stack_result(window, result)
    if expected:
        assert len(scheduled) == 1
        scheduled.pop()[1]()
        window._activate_immediate_now.assert_called_once_with(8, 638, dark_default=True)
    else:
        assert not scheduled
        window._activate_immediate_now.assert_not_called()


@pytest.mark.parametrize("excluded_mode", ["v25", "flm_with_aotf"])
def test_does_not_arm_outside_aotf_microfluidics(rig, excluded_mode):
    window, profile, _, scheduled = rig
    if excluded_mode == "v25":
        window.sim_app_config.aotf = None
    else:
        window.sim_app_config.system = "flm"
    post.arm(window, "capture", "publication", 638, profile)
    post.event(window, "capture", "ready")
    post.event(window, "publication", "saved")
    assert not scheduled
    window._activate_immediate_now.assert_not_called()


@pytest.mark.parametrize(("runtime_aotf", "engaged"), [(None, False), (object(), True)])
def test_dark_request_guard_rejects_legacy_or_engaged_runtime(runtime_aotf, engaged):
    controller = SimpleNamespace(
        is_busy=False, _shutdown_requested=False, _aotf_session=runtime_aotf,
        is_immediate_live_engaged=engaged, _require_widefield_released=lambda: None,
        _switch_aotf_pattern=Mock(), _switch_immediate_illumination=Mock(),
    )
    with pytest.raises(HardwareError, match="idle, dark AOTF"):
        SimAcquisitionController.activate_immediate_running_order(
            controller, 8, 638, require_dark_aotf=True
        )
    controller._switch_immediate_illumination.assert_not_called()
    controller._switch_aotf_pattern.assert_not_called()

def _use_flm(window):
    daq = DaqLineConfig()
    window.sim_app_config.system = "flm"
    window.sim_app_config.aotf = None
    window.sim_app_config.selected_laser_nm = 647
    window.sim_app_config.daq = daq
    window.sim_acquisition_controller.daq_config = daq
    return daq


@pytest.mark.parametrize("order", [
    ("ready", "saved", "low_ack"),
    ("low_ack", "saved", "ready"),
    ("saved", "low_ack", "ready"),
])
def test_flm_requires_all_three_matching_terminal_events(rig, order):
    window, profile, _, scheduled = rig
    daq = _use_flm(window)
    post.arm(window, "capture", "publication", 647, profile)
    post.observe_flm_daq_cleanup(window, "old", daq.device_name, True)
    actions = {
        "ready": lambda: post.event(window, "capture", "ready"),
        "saved": lambda: post.event(window, "publication", "saved"),
        "low_ack": lambda: post.observe_flm_daq_cleanup(window, "capture", daq.device_name, True),
    }
    for step in order[:2]:
        actions[step]()
        assert not scheduled
    actions[order[-1]]()
    actions[order[-1]]()
    assert len(scheduled) == 1
    scheduled.pop()[1]()
    window._activate_immediate_now.assert_called_once_with(
        9, 647, dark_default=True, dark_flm=(profile, daq),
    )


@pytest.mark.parametrize("outcome", ["wrong_device", "no_ack", "mapping_changed", "new_task", "partial_or_cancelled"])
def test_flm_refuses_stale_wrong_or_incomplete_shutdown(rig, outcome):
    window, profile, _, scheduled = rig
    daq = _use_flm(window)
    post.arm(window, "capture", "publication", 647, profile)
    post.event(window, "capture", "ready")
    post.event(window, "publication", "saved")
    if outcome == "wrong_device":
        post.observe_flm_daq_cleanup(window, "capture", "Dev99", True)
    elif outcome == "no_ack":
        post.observe_flm_daq_cleanup(window, "capture", daq.device_name, False)
    else:
        post.observe_flm_daq_cleanup(window, "capture", daq.device_name, True)
        assert len(scheduled) == 1
        if outcome == "mapping_changed":
            daq.camera_trigger_line = "Dev1/port0/line7"
        elif outcome == "new_task":
            window.sim_current_task_id = "new"
        else:
            post.event(window, "capture", "failed")
        scheduled.pop()[1]()
    assert not scheduled
    window._activate_immediate_now.assert_not_called()


def test_flm_dark_controller_selects_3dir_without_any_daq_or_illumination_calls():
    name = "647_1.75_2d_imm_3dir"
    profile = SlmRepertoireProfile("2d_1.75", ((8, name),), 1.75, "repertoire_name")
    daq = DaqLineConfig()
    slm = Mock()
    slm.select_running_order.return_value = {"running_order_name": name, "activation_type": 1}
    controller = SimpleNamespace(
        red_laser_nm=647, is_busy=False, _shutdown_requested=False, _aotf_session=None,
        is_immediate_live_engaged=False, _require_widefield_released=Mock(),
        repertoire_profile=profile, daq_config=daq, daq_adapter=Mock(), slm_adapter=slm,
        _immediate_live_ro_indices={8}, _immediate_ro_scan=[{"index": 8, "name": name}],
        mask_radius_mm=1.75, validate_slm_repertoire=Mock(return_value=profile),
        _illuminate_immediate_pattern=Mock(), _immediate_laser_line=Mock(),
        _preflight_immediate_daq=Mock(), _switch_immediate_illumination=Mock(),
    )
    controller._activate_verified_immediate_ro = lambda *args, **kw: (
        SimAcquisitionController._activate_verified_immediate_ro(controller, *args, **kw)
    )
    result = SimAcquisitionController.activate_dark_flm_preview_running_order(
        controller, 8, 647, expected_profile=profile, expected_daq=daq,
    )
    assert result == {"running_order_index": 8, "running_order_name": name, "wavelength_nm": 647}
    slm.select_running_order.assert_called_once_with(8)
    slm.activate_prepared_patterns.assert_called_once_with()
    for method in (controller._illuminate_immediate_pattern, controller._immediate_laser_line,
                   controller._preflight_immediate_daq, controller._switch_immediate_illumination):
        method.assert_not_called()
    assert not controller.daq_adapter.mock_calls
