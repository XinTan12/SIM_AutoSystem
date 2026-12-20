"""Exercise SIM9's Live-to-Record handoff through the microfluidics entry."""

import json
from pathlib import Path
from threading import Event

import pytest
import tifffile
from PyQt5.QtWidgets import QMessageBox

from sim_control import pipeline
from sim_control.aotf import AotfConfig
from sim_control.config_store import save_app_config
from sim_control.errors import HardwareError
from sim_control.main_window import SimMainWindow, window as window_module
from sim_control.models import AppConfig, BackendConfig, SaveSettings
from sim_control.runtime_diagnostics import RuntimeDiagnostics
from sim_control.sim_adapters import SimulatedDaqAdapter
from systems import MICROFLUIDICS
from systems.launcher import LaunchContext
from systems.microfluidics.app import configure_import_paths, create_main_window
from tests.main_window_close_support import force_close, qt_app, wait_idle
from tests.test_aotf_standalone_gui import _arm, _lit, _observe, _ready_to_arm


@pytest.fixture
def mf_live(tmp_path, monkeypatch):
    app = qt_app()
    config = AppConfig(
        backend=BackendConfig(simulation_mode=True),
        aotf=AotfConfig(live_percent={488: 31}, record_percent={488: 31}),
        config_version=26,
        selected_laser_nm=488,
        save=SaveSettings(folder=str(tmp_path / 'raw')),
    )
    config.camera.roi_width = config.camera.roi_height = 576
    config.z_scan.enabled = False
    path = tmp_path / "mf-test.json"
    config.config_path = str(path)
    save_app_config(config, path)
    monkeypatch.setattr(SimMainWindow, "prefer_real_sim_hardware", lambda *a, **kw: ([], [], []))
    monkeypatch.setattr(window_module, "RuntimeDiagnostics",
                        lambda name: RuntimeDiagnostics(name, log_dir=tmp_path / "runtime"))
    configure_import_paths()
    from control_wangbo.main import MainWindow

    # The legacy MCU/Fast Camera panel otherwise performs a separate SDK/USB scan.
    monkeypatch.setattr(MainWindow, "btn_refresh_camera_function", lambda _owner: None)
    window = create_main_window(LaunchContext(MICROFLUIDICS, path, config, None))
    try:
        wait_idle(window)
        controller = window.sim_acquisition_controller
        daq = controller.daq_adapter._daq
        assert isinstance(daq, SimulatedDaqAdapter)
        window.show()
        live = window.sim_preview_window
        window.ui.btn_sCMOS_live.click()
        app.processEvents()
        assert live.isVisible()
        yield window, live, controller, daq
    finally:
        force_close(window)


@pytest.mark.parametrize(
    "outcome", ["success", "activation_error", "empty_ack", "cancel", "wrong_wave", "wrong_folder", "stop_error"],
)
def test_mf_sim9_click_during_pattern_waits_for_the_exact_dark_ack(mf_live, monkeypatch, outcome):
    window, live, controller, daq = mf_live
    _ready_to_arm(live, daq)
    _arm(live, controller, daq)
    cfg = window.sim_app_config
    pattern_started, pattern_release, stop_started, stop_release, dark, ack = (
        Event() for _ in range(6)
    )
    submitted, errors, requests = [], [], []
    save_location = ["initial-folder"]
    original_trigger = SimMainWindow.trigger_sim_formal_acquisition
    original_stop = controller.stop_immediate_live
    original_ui_stop = SimMainWindow.stop_immediate_live_mode

    monkeypatch.setattr(SimMainWindow, "_sim_save_folder_gate", lambda *a, **kw: True)
    monkeypatch.setattr(QMessageBox, "warning", lambda *_args: None)
    monkeypatch.setattr(SimMainWindow, "_sim_save_location_token", lambda _owner: save_location[0])
    monkeypatch.setattr(SimMainWindow, "_sim_runtime_ready",
                        lambda *args: submitted.append(not _lit(daq)) or False)

    def track_request(owner, *args, **kwargs):
        if kwargs.get("_illumination_confirmed"):
            requests.append(kwargs.get("_record_percent"))
        return original_trigger(owner, *args, **kwargs)

    monkeypatch.setattr(SimMainWindow, "trigger_sim_formal_acquisition", track_request)

    def delayed_stop():
        stop_started.set()
        assert stop_release.wait(5)
        if outcome == "stop_error":
            raise HardwareError("simulated dark confirmation failure")
        result = original_stop()
        dark.set()
        assert ack.wait(5)
        return result

    def start_real_command_lane(owner, *args, **kwargs):
        # The GUI selects its asynchronous dispatch while adapters stay injected simulations.
        with monkeypatch.context() as patch:
            patch.setattr(owner.sim_app_config.backend, "simulation_mode", False)
            return original_ui_stop(owner, *args, **kwargs)

    def blocked_pattern():
        pattern_started.set()
        assert pattern_release.wait(5)
        if outcome == "activation_error":
            raise HardwareError("simulated pattern failure")
        return None if outcome == "empty_ack" else {"running_order_index": 0}

    monkeypatch.setattr(SimMainWindow, "stop_immediate_live_mode", start_real_command_lane)
    monkeypatch.setattr(controller, "stop_immediate_live", delayed_stop)
    try:
        cancel = Event()
        window._sim_preview_activation_cancel = cancel
        assert window._start_sim_hardware_command(
            blocked_pattern, lambda _result: None, errors.append, "immediate-live activation",
        )
        _observe(pattern_started.is_set)
        assert _lit(daq)
        window.ui.btn_sim9_acquire.click()
        cfg.aotf.record_percent[488] = 89
        window.ui.btn_sim9_acquire.click()
        assert not submitted and not stop_started.is_set() and _lit(daq)

        if outcome == "cancel":
            cancel.set()
            window._sim_preview_request_generation += 1
        elif outcome == "wrong_wave":
            cfg.selected_laser_nm = 561
        elif outcome == "wrong_folder":
            save_location[0] = "new-folder"
        pattern_release.set()

        if outcome in {"success", "stop_error"}:
            _observe(stop_started.is_set)
            assert not submitted and _lit(daq)
        stop_release.set()
        if outcome == "success":
            _observe(dark.is_set)
            assert not submitted and not _lit(daq)
        ack.set()
        _observe(lambda: window._sim_hardware_command_thread is None)
        assert submitted == ([True] if outcome == "success" else [])
        assert requests == ([31] if outcome == "success" else [])
        if outcome == "activation_error":
            assert errors == ["simulated pattern failure"]
        if outcome == "stop_error":
            assert window._sim_preview_pattern_stop_failed
    finally:
        pattern_release.set()
        stop_release.set()
        ack.set()
        try:
            _observe(lambda: window._sim_hardware_command_thread is None)
        finally:
            monkeypatch.setattr(controller, "stop_immediate_live", original_stop)
            monkeypatch.setattr(SimMainWindow, "stop_immediate_live_mode", original_ui_stop)


@pytest.mark.parametrize("closing", [False, True])
def test_sim9_warning_retains_daq_code_and_aotf_lock_without_blocking_close(mf_live, monkeypatch, closing):
    window, _, _, _ = mf_live
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[1:]))
    with monkeypatch.context() as patch:
        patch.setattr(window, "_sim_stage_position_closing", closing, raising=False)
        window.slot_handle_sim_acquisition_failed(
            "failed-test",
            "采集错误：DAQ waveform delivery failed\n\nStatus Code: -201003\nAOTF 故障仍锁定，须重试关光。",
        )
    assert warnings == ([] if closing else [(
        "SIM Acquisition Error",
        "采集错误：DAQ waveform delivery failed\nStatus Code: -201003\nAOTF 故障仍锁定，须重试关光。",
    )])


def test_mf_sim9_publication_failure_reuses_number_and_complete_tiff_commits(mf_live, monkeypatch):
    window, _, controller, daq = mf_live
    config_path = Path(window.sim_app_config.config_path)
    folder = Path(window.sim_app_config.save.folder)
    attempted, saved, failed = [], [], []
    entered, release = Event(), Event()
    publish = pipeline._publish_raw_stack_exclusively

    def next_on_disk():
        return json.loads(config_path.read_text(encoding="utf-8"))["save"]["next_number"]

    def delayed_publish(*args, **kwargs):
        attempted.append(Path(args[1]))
        if len(attempted) == 1:
            entered.set()
            assert release.wait(5)
            raise OSError("simulated TIFF publication failure")
        return publish(*args, **kwargs)

    monkeypatch.setattr(QMessageBox, "warning", lambda *_: None)
    monkeypatch.setattr(window, "_show_sim_raw_stack_saved_dialog", lambda *_: None)
    monkeypatch.setattr(pipeline, "_publish_raw_stack_exclusively", delayed_publish)
    controller.connect_camera()
    controller.connect_slm()
    window.sim_camera_connected = window.sim_slm_connected = True
    window.sim_app_config.selected_running_order = "488_1.75_2d_10ms"
    window.ensure_sim_raw_stack_save_worker()
    window.sim_raw_stack_save_worker.signal_stack_saved.connect(lambda task, path: saved.append(path))
    window.sim_raw_stack_save_worker.signal_stack_save_failed.connect(lambda task, msg: failed.append(msg))
    _observe(lambda: SimMainWindow._sim_save_folder_gate(window, manual=False, what="test"))
    try:
        window.trigger_sim_raw_9frame_acquisition("sim9_button")
        _observe(entered.is_set)
        assert not _lit(daq)
        assert window.sim_save_next_number == next_on_disk() == 1
        assert not list(folder.glob("*.tif"))
        release.set()
        _observe(lambda: failed and not window.sim_acquisition_in_progress)
        assert window.sim_save_next_number == next_on_disk() == 1
        assert not list(folder.glob("*.tif"))
        window.trigger_sim_raw_9frame_acquisition("sim9_button")
        _observe(lambda: saved and next_on_disk() == 2)
        assert window.sim_save_next_number == 2
        assert attempted[0] == attempted[1]
        assert Path(saved[0]).name.startswith("1_")
        assert tifffile.imread(saved[0]).shape == (9, 576, 576)
        assert not _lit(daq)
    finally:
        release.set()
