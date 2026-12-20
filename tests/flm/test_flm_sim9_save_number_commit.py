"""SIM9 advances its next prefix only after the async TIFF publisher succeeds."""

import pytest

from sim_control.config_store import save_app_config
from sim_control.models import AppConfig, BackendConfig, SaveSettings
from systems import FLM
from tests.flm.test_flm_sim9_tiff_timing import _SETUP
from tests.flm.test_flm_window_boundary import run_flm_main


_CHECK = r"""
        from threading import Event

        window = captured["window"]
        controller = window.sim_acquisition_controller
        config_path = captured["context"].config_path
        folder = temp_root / "raw"
        original_write = pipeline._publish_raw_stack_exclusively
        entered, release = Event(), Event()
        attempted, saved, failed = [], [], []
        QtWidgets.QMessageBox.warning = lambda *_: None
        window._show_sim_raw_stack_saved_dialog = lambda *_: None

        def next_on_disk():
            # Windows can briefly deny an open while the writer atomically
            # replaces the test config. A transient open is not a bad number.
            for attempt in range(50):
                try:
                    return json.loads(config_path.read_text(encoding="utf-8"))["save"]["next_number"]
                except (PermissionError, FileNotFoundError):
                    if attempt == 49:
                        raise
                    QtTest.QTest.qWait(5)

        def write(*args, **kwargs):
            attempted.append(Path(args[1]))
            entered.set()
            if not release.wait(8):
                raise RuntimeError("test did not release TIFF publisher")
            if scenario == "retry" and len(attempted) == 1:
                raise OSError("injected TIFF publication failure")
            return original_write(*args, **kwargs)

        pipeline._publish_raw_stack_exclusively = write
        wait_for(lambda: not SimMainWindow._sim_runtime_busy(window), "startup workers not idle")
        wait_for(lambda: SimMainWindow._sim_save_folder_gate(window, manual=False, what="test"),
                 "temporary save folder not ready")
        controller.connect_camera()
        controller.connect_slm()
        window.sim_camera_connected = window.sim_slm_connected = True
        window.sim_app_config.selected_running_order = "488_1.75_2d_10ms"
        window.ensure_sim_raw_stack_save_worker()
        window.sim_raw_stack_save_worker.signal_stack_saved.connect(lambda task, path: saved.append(path))
        window.sim_raw_stack_save_worker.signal_stack_save_failed.connect(lambda task, msg: failed.append(msg))
        try:
            window.trigger_sim_raw_9frame_acquisition("sim9_button")
            if scenario == "before_routing":
                spec = window._sim_raw_pending_save_specs[window.sim_current_task_id]
                assert not spec.get("_writing")
                worker = window.sim_raw_stack_save_worker
                # Close calls shutdown before the queued batch can be routed.
                window.shutdown_sim_raw_stack_save_worker()
                assert window.sim_raw_stack_save_worker is worker
            wait_for(entered.is_set, "TIFF writer was not invoked")
            assert window.sim_save_next_number == next_on_disk() == 1
            assert not list(folder.glob("*.tif"))
            if scenario == "close":
                window.close()
                assert window._sim_stage_position_closing
                assert window.sim_raw_stack_save_thread is not None
                assert window.sim_save_next_number == 1
            release.set()

            if scenario == "retry":
                wait_for(lambda: failed and not window.sim_acquisition_in_progress, "writer failure not handled")
                assert window.sim_save_next_number == next_on_disk() == 1
                assert not list(folder.glob("*.tif"))
                window.trigger_sim_raw_9frame_acquisition("sim9_button")

            wait_for(lambda: saved and next_on_disk() == 2, "published TIFF did not commit next_number")
            assert window.sim_save_next_number == 2
            assert len(saved) == 1
            assert Path(saved[0]).name.startswith("1_")
            assert tifffile.imread(saved[0]).shape == (9, 576, 576)
            if scenario == "retry":
                assert attempted[0] == attempted[1]
        finally:
            release.set()
"""


@pytest.mark.parametrize("scenario", ["retry", "close", "before_routing"])
def test_flm_sim9_number_changes_only_after_tiff_publication(tmp_path, scenario):
    config = AppConfig(
        system="flm", red_laser_nm=647, backend=BackendConfig(simulation_mode=True),
        save=SaveSettings(folder=str(tmp_path / "raw")),
    )
    config.camera.roi_width = config.camera.roi_height = 576
    config.z_scan.enabled = False
    save_app_config(config, FLM.config_path_in(tmp_path))
    result = run_flm_main(tmp_path, extra_setup=f"scenario = {scenario!r}\n" + _SETUP, exec_checks=_CHECK)
    assert result["forbidden"] == []
    assert result["closed"]
