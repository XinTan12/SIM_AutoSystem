"""Exercise production FLM SIM9/SLM command ownership against simulated hardware."""

import pytest

from sim_control.config_store import save_app_config
from sim_control.models import AppConfig, BackendConfig, SaveSettings
from systems import FLM
from tests.flm.test_flm_window_boundary import run_flm_main


_SETUP = r"""
from dataclasses import replace
from threading import Event
from types import SimpleNamespace

from PyQt5 import QtTest, QtWidgets
from sim_control.main_window import SimMainWindow
from sim_control.errors import HardwareError

def wait_for(predicate, detail):
    deadline = time.monotonic() + 8
    while not predicate() and time.monotonic() < deadline:
        QtTest.QTest.qWait(10)
    assert predicate(), detail
"""

_CHECK = r"""
        window = captured["window"]
        controller = window.sim_acquisition_controller
        warnings = []
        tasks = []
        off_attempts = []
        close_resumes = []
        preview_stops = []
        entered_off, release_off = Event(), Event()
        original_backend = window.sim_app_config.backend
        original_stop_preview = window.stop_sim_preview
        original_low = controller._write_immediate_low
        original_runtime_ready = SimMainWindow._sim_runtime_ready
        original_close_resume = SimMainWindow._resume_close_after_hardware
        QtWidgets.QMessageBox.warning = lambda _owner, title, text: warnings.append((title, text))
        QtWidgets.QMessageBox.information = lambda _owner, title, text: warnings.append((title, text))
        SimMainWindow._sim_runtime_ready = lambda *_: True
        SimMainWindow._resume_close_after_hardware = lambda *_: close_resumes.append(True)
        window.sync_sim_camera_config_from_ui = lambda **_: None
        controller.require_slm_repertoire = lambda: SimpleNamespace(mask_radius_mm=1.75)

        def low(device):
            off_attempts.append(device)
            entered_off.set()
            if not release_off.wait(timeout=5):
                raise HardwareError("test failed to release pending shutdown")
            if outcome == "failure":
                raise HardwareError("injected DAQ low failure")
            return outcome != "missing_ack"

        def start(task, **kwargs):
            assert release_off.is_set()
            assert not controller.is_immediate_live_engaged
            assert not window._immediate_live_active_or_pending()
            tasks.append((task, kwargs))
            return "sim9-test"

        wait_for(lambda: not SimMainWindow._sim_runtime_busy(window), "startup workers did not become idle")
        wait_for(lambda: SimMainWindow._sim_save_folder_gate(window, manual=False, what="test"), "temporary save folder was not ready")
        # Seed the post-SLM-pattern illumination owner state without issuing any high output.
        controller._immediate_live_active = True
        controller._immediate_live_line = (window.sim_app_config.daq.device_name, 10)
        window.sim_immediate_live_active = True
        window.sim_immediate_active_wavelength = 488
        window.sim_slm_connected = True
        window.sim_camera_connected = True
        controller._write_immediate_low = low
        controller.start_single_acquisition = start
        if outcome == "internal_preview_stop":
            window.sim_preview_requested = False
            window.sim_preview_active = True

            def capture_preview_stop(**kwargs):
                preview_stops.append(kwargs)
                return original_stop_preview(**kwargs)

            window.stop_sim_preview = capture_preview_stop
        # Fake adapters are already installed by the actual simulated entry.
        # Only opt in to the production asynchronous command branch, never rebuild adapters.
        window.sim_app_config.backend = replace(original_backend, simulation_mode=False)
        try:
            window.trigger_sim_raw_9frame_acquisition("sim9_button")
            wait_for(entered_off.is_set, "SIM9 did not request asynchronous laser-off")
            assert not warnings, warnings
            assert not tasks
            assert controller.is_immediate_live_engaged
            if outcome == "double":
                window.trigger_sim_raw_9frame_acquisition("sim9_button")
                assert not warnings and not tasks
            elif outcome == "closing":
                window._sim_stage_position_closing = True
            elif outcome == "abort":
                window._abort_sim_live_view()

            release_off.set()
            wait_for(
                lambda: window._sim_hardware_command_thread is None,
                "laser-off completion did not return to the GUI",
            )
            assert len(off_attempts) == 1
            if outcome in {"success", "double", "internal_preview_stop"}:
                assert len(tasks) == 1, tasks
                assert not warnings, warnings
                if outcome == "internal_preview_stop":
                    assert preview_stops == [dict(wait=False, stop_immediate_live=False, invalidate_request=False)]
                    assert not window.sim_preview_active
            elif outcome in {"failure", "missing_ack"}:
                assert not tasks
                assert controller.is_immediate_live_engaged
                assert len(warnings) == 1, warnings
                reason = "injected DAQ low failure" if outcome == "failure" else "did not confirm the low output"
                assert reason in warnings[0][1], warnings
            else:
                assert not tasks
                assert not warnings, warnings
                if outcome == "closing":
                    assert close_resumes
        finally:
            release_off.set()
            wait_for(lambda: window._sim_hardware_command_thread is None, "test cleanup: command remains active")
            window.sim_app_config.backend = original_backend
            window.stop_sim_preview = original_stop_preview
            window._sim_stage_position_closing = False
            # start() above stands in for the entire worker. It must still emit
            # a terminal result to release its provisional save number on close.
            if tasks:
                controller.signal_acquisition_cancelled.emit("sim9-test", "test cleanup")
                wait_for(lambda: "sim9-test" not in window._sim_raw_pending_save_specs,
                         "test cleanup: pending raw number was not released")
            window.sim_acquisition_in_progress = False
            window.sim_immediate_live_active = False
            controller._immediate_live_active = False
            controller._immediate_live_line = None
            controller._write_immediate_low = original_low
            SimMainWindow._sim_runtime_ready = original_runtime_ready
            SimMainWindow._resume_close_after_hardware = original_close_resume
"""


@pytest.mark.parametrize("outcome", ["success", "double", "failure", "missing_ack", "closing", "abort", "internal_preview_stop"])
def test_flm_sim9_handoff_waits_for_acknowledged_low(tmp_path, outcome):
    config = AppConfig(
        system="flm", red_laser_nm=647, backend=BackendConfig(simulation_mode=True),
        save=SaveSettings(folder=str(tmp_path)),
    )
    config.z_scan.enabled = False
    save_app_config(config, FLM.config_path_in(tmp_path))
    result = run_flm_main(tmp_path, extra_setup=f"outcome = {outcome!r}\n" + _SETUP, exec_checks=_CHECK)
    assert result["forbidden"] == []
    assert result["closed"]
