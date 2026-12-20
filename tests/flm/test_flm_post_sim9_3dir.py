"""Exercise the dark default through the isolated FLM application entry point."""

from tempfile import TemporaryDirectory

import pytest

from sim_control.config_store import save_app_config
from sim_control.models import AppConfig, BackendConfig, SaveSettings
from systems import FLM
from tests.flm.test_flm_sim9_tiff_timing import _SETUP
from tests.flm.test_flm_window_boundary import run_flm_main


_CHECK = r"""
        window = captured["window"]
        controller = window.sim_acquisition_controller
        slm, daq = controller.slm_adapter, controller.daq_adapter
        expected_ro = "647_1.6_2d_imm_3dir"
        z_stack = scenario in {"z_stack", "z_partial", "z_cleanup_failed"}
        slm.load_repertoire(1.6)
        slm._running_orders.append("638_1.6_2d_imm_3dir")
        if scenario == "missing":
            slm._running_orders = [
                name for name in slm._running_orders
                if name not in (expected_ro, "638_1.6_2d_imm_3dir")
            ]
        if scenario == "ambiguous":
            slm._running_orders.append(expected_ro)

        dialogs, saved, failed, previews, waves, published = [], [], [], [], [], []
        QtWidgets.QMessageBox.warning = lambda _owner, title, text: dialogs.append((title, text))
        QtWidgets.QMessageBox.information = lambda _owner, title, text: dialogs.append((title, text))
        window._show_sim_raw_stack_saved_dialog = lambda *_: None
        play, write = daq.play_waveform, pipeline._publish_raw_stack_exclusively
        low = daq.set_all_low
        low_failures, z_writer_committed = [], []
        if scenario == "z_cleanup_failed":
            from sim_control import controller as controller_module
            finalize_series = controller_module._finalize_series_writer

            def finalize_z_stack(*args, **kwargs):
                result = finalize_series(*args, **kwargs)
                if result.outcome == "complete":
                    z_writer_committed.append(True)
                return result

            controller_module._finalize_series_writer = finalize_z_stack

        def set_all_low(*args, **kwargs):
            if ((scenario == "daq_low_failed" and waves)
                    or (scenario == "z_cleanup_failed" and z_writer_committed)):
                low_failures.append(True)
                raise RuntimeError("injected cleanup output-low failure")
            return low(*args, **kwargs)

        daq.set_all_low = set_all_low

        def io_state():
            return len(waves), tuple(daq.set_line_calls), daq.set_all_low_calls, tuple(daq.aotf_calls)

        def play_waveform(*args, **kwargs):
            waves.append(args[1])
            if scenario == "z_partial" and len(waves) == 2:
                raise RuntimeError("injected second Z-layer waveform failure")
            return play(*args, **kwargs)

        def publish(*args, **kwargs):
            if scenario == "save_failed":
                raise OSError("injected TIFF publication failure")
            path = write(*args, **kwargs)
            published.append((str(path), io_state()))
            return path

        activate = slm.activate_prepared_patterns

        def record_activation():
            selected = slm._prepared.metadata["running_order_name"]
            if selected.endswith("_3dir"):
                previews.append((selected, io_state(), bool(published)))
            return activate()

        daq.play_waveform, pipeline._publish_raw_stack_exclusively = play_waveform, publish
        slm.activate_prepared_patterns = record_activation
        wait_for(lambda: not SimMainWindow._sim_runtime_busy(window), "startup workers not idle")
        wait_for(lambda: SimMainWindow._sim_save_folder_gate(window, manual=False, what="test"),
                 "temporary save folder not ready")
        controller.connect_camera()
        controller.connect_slm()
        if z_stack:
            stage = controller.stage_adapter
            if not stage.is_connected:
                controller.connect_stage()
        window.sim_camera_connected = window.sim_slm_connected = True
        window._apply_sim_slm_repertoire_result(window._read_sim_slm_running_orders(controller, 647, 10000))
        assert window.sim_app_config.selected_laser_nm == 647
        assert controller.mask_radius_mm == 1.6
        window.update_sim_camera_action_buttons()
        window.ensure_sim_raw_stack_save_worker()
        window.sim_raw_stack_save_worker.signal_stack_saved.connect(lambda task, path: saved.append(path))
        window.sim_raw_stack_save_worker.signal_stack_save_failed.connect(lambda task, error: failed.append(error))
        button = window.ui.btn_sim9_acquire
        assert button.isEnabled()
        if z_stack:
            def collect_stack(result):
                if result.status == "complete":
                    paths = [p for p in result.output_paths if Path(p).suffix.lower() in (".tiff", ".tif")]
                    assert len(paths) == 1
                    saved.append(paths[0])
                    published.append((paths[0], io_state()))

            controller.signal_z_stack_result_ready.connect(collect_stack)
        button.click()
        if z_stack:
            wait_for(lambda: window.sim_last_z_stack_result is not None, "Z-stack did not terminate")
            result = window.sim_last_z_stack_result
            if scenario == "z_partial":
                assert result.status == "failed"
                assert result.completed_layers == 1 and result.total_layers == 2
                assert not saved
            else:
                assert result.status == "complete", result.message
                assert result.completed_layers == result.total_layers == 2
                assert saved
        else:
            wait_for(lambda: saved or failed or dialogs, "SIM9 did not terminate")
        assert len(waves) == (2 if z_stack else 1)
        combo = window.ui.cmb_SLM_immediateRO
        if scenario in {"missing", "save_failed", "ambiguous", "z_partial", "daq_low_failed", "z_cleanup_failed"}:
            QtTest.QTest.qWait(150)
            assert not previews
            assert combo.currentData() is None
        else:
            wait_for(lambda: combo.currentText() == expected_ro, "matching dark FLM 3dir not shown")
            assert len(previews) == len(published) == 1
            assert previews == [(expected_ro, published[0][1], True)]
            assert not controller.is_immediate_live_engaged
            assert not window.sim_immediate_live_active
        if scenario == "save_failed":
            assert not saved and not published
            assert len(failed) == 1 and "injected TIFF publication failure" in failed[0]
        elif scenario != "z_partial":
            assert len(saved) == len(published) == 1
            with tifffile.TiffFile(saved[0]) as tif:
                assert len(tif.pages) == (18 if z_stack else 9)
        assert not any(high for _, _, high in daq.set_line_calls)
        if published:
            assert io_state() == published[0][1]
        if scenario in {"daq_low_failed", "z_cleanup_failed"}:
            assert low_failures, "acquisition cleanup did not try to confirm low"
            # Restore the fake for clean test-app shutdown.
            daq.set_all_low = low
        if scenario == "manual":
            # Explicit reselect can turn on the legacy laser with a preview
            # confirmed; the automatic dark pattern itself never did.
            window.start_sim_preview()
            wait_for(lambda: window.sim_preview_started_confirmed, "fake preview did not start")
            combo.activated.emit(combo.currentIndex())
            wait_for(lambda: any(high for _, _, high in daq.set_line_calls),
                     "manual selection did not turn on the legacy preview light")
            assert daq.set_line_calls[-1] == (
                window.sim_app_config.daq.device_name,
                int(window.sim_app_config.daq.laser_red_line.rsplit("line", 1)[1]), True,
            )
            combo.setCurrentIndex(0)
            combo.activated.emit(0)
            wait_for(lambda: not controller.is_immediate_live_engaged,
                     "none did not release the explicit illuminated pattern")
            assert daq.set_all_low_calls > published[0][1][2]
"""


@pytest.mark.parametrize("scenario", [
    "exact", "missing", "ambiguous", "save_failed", "manual", "z_stack", "z_partial",
    "daq_low_failed", "z_cleanup_failed",
])
def test_flm_sim9_dark_3dir_after_publication(tmp_path, scenario):
    config = AppConfig(
        system="flm", red_laser_nm=647, selected_laser_nm=647,
        backend=BackendConfig(simulation_mode=True),
        save=SaveSettings(),
    )
    config.z_scan.enabled = scenario in {"z_stack", "z_partial", "z_cleanup_failed"}
    config.z_scan.select_focus_plane = False
    config.z_scan.num_steps = 1
    config.camera.roi_width = config.camera.roi_height = 576
    config.camera.exposure_us = 10_000
    # The Z writer's spool names are long; avoid nesting its output
    # under pytest's long per-test Windows path.
    with TemporaryDirectory(prefix="fsim-") as short_output:
        config.save.folder = short_output
        save_app_config(config, FLM.config_path_in(tmp_path))
        result = run_flm_main(
            tmp_path, extra_setup=f"scenario = {scenario!r}\n" + _SETUP, exec_checks=_CHECK,
        )
    assert result["forbidden"] == []
    assert result["closed"]
