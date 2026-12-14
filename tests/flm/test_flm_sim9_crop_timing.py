"""Exercise stale-vs-final camera timing on the real FLM SIM9 route with virtual hardware."""

import pytest

from sim_control.config_store import save_app_config
from sim_control.models import AppConfig, BackendConfig, SaveSettings
from systems import FLM

from tests.flm.test_flm_sim9_tiff_timing import _SETUP
from tests.flm.test_flm_window_boundary import run_flm_main


_CHECK = r"""
        from threading import Event
        from sim_control.camera_timing import calculate_camera_trigger_gap
        from sim_control.errors import HardwareError

        window = captured["window"]
        controller = window.sim_acquisition_controller
        camera, daq = controller.camera_adapter, controller.daq_adapter
        real_apply, real_read, real_play = camera.apply_config, camera.read_frame_sequence, daq.play_waveform
        wave_submitted = Event()
        formal_applies, played_plans, saved, dialogs = [], [], [], []
        final_period_us = {2304: 6_000, 1152: 17_000, 576: 19_000}[roi]
        full_frame_cyclic_s = 0.03166 if roi == 2304 else 0.0
        QtWidgets.QMessageBox.warning = lambda _owner, title, text: dialogs.append((title, text))
        QtWidgets.QMessageBox.information = lambda _owner, title, text: dialogs.append((title, text))
        window._show_sim_raw_stack_saved_dialog = lambda *_: None

        def apply_camera(config):
            payload = dict(real_apply(config))
            assert (config.roi_width, config.roi_height, config.exposure_us) == (roi, roi, 10_000)
            formal_applies.append((config.roi_width, config.roi_height))
            # Fake only: a first apply reports different timing from the final pre-arm readback.
            # This tests stale-plan safety; it does not claim real DCAM hardware behaves this way.
            period_us = (
                1_000 if roi != 2304 and scenario == "late_readback" and len(formal_applies) == 1
                else final_period_us
            )
            period_s = period_us / 1_000_000
            payload.update(
                dcam_raw_timing_source="dcam_property_readback",
                timing_readout_time_s=0.001,
                timing_cyclic_trigger_period_s=full_frame_cyclic_s,
                timing_min_trigger_blanking_s=0.0,
                timing_min_trigger_interval_s=period_s,
            )
            payload.update(calculate_camera_trigger_gap(
                exposure_us=config.exposure_us, readout_s=0.001, cyclic_s=full_frame_cyclic_s,
                min_tb_s=0.0, min_trigger_interval_s=period_s, trigger_active="level",
            ))
            return payload

        def play_waveform(device, plan, *args, **kwargs):
            played_plans.append(plan)
            wave_submitted.set()
            return real_play(device, plan, *args, **kwargs)

        def read_frames(*args, **kwargs):
            assert wave_submitted.wait(5), "No waveform submitted to the simulated DAQ"
            plan = played_plans[0]
            starts = [sample * 1_000_000 / plan.sample_rate_hz for sample in plan.metadata["frame_start_samples"]]
            ends = [sample * 1_000_000 / plan.sample_rate_hz for sample in plan.metadata["frame_end_samples"]]
            accepted = []
            for start, end in zip(starts, ends):
                if scenario != "late_readback":
                    boundary = accepted[-1][1] if accepted else None
                    required_us = 25_000 if scenario == "diagnostic_failure" else (21_660 if roi == 2304 else final_period_us)
                else:
                    boundary = accepted[-1][0] if accepted else None
                    required_us = final_period_us
                if boundary is None or start - boundary >= required_us:
                    accepted.append((start, end))
            if len(accepted) != 9:
                raise HardwareError(f"DCAM wait failed: captured {len(accepted)}/9 frames (TIMEOUT)")
            return real_read(*args, **kwargs)

        wait_for(lambda: not SimMainWindow._sim_runtime_busy(window), "startup workers did not become idle")
        wait_for(lambda: SimMainWindow._sim_save_folder_gate(window, manual=False, what="test"),
                 "temporary save folder was not ready")
        controller.connect_camera()
        controller.connect_slm()
        window.sim_camera_connected = True
        window.sim_slm_connected = True
        window.sim_app_config.selected_running_order = "488_1.75_2d_10ms"
        camera.apply_config = apply_camera
        camera.read_frame_sequence = read_frames
        daq.play_waveform = play_waveform
        window.ensure_sim_raw_stack_save_worker()
        window.sim_raw_stack_save_worker.signal_stack_saved.connect(lambda task_id, path: saved.append(path))

        window.trigger_sim_raw_9frame_acquisition("sim9_button")
        wait_for(lambda: saved or dialogs, "no raw SIM9 TIFF or error resulted")
        if scenario == "diagnostic_failure":
            assert not saved, saved
            assert len(dialogs) == 1, dialogs
            message = dialogs[0][1]
            for expected in ("captured 5/9", "SIM9:", "ROI=1152x1152", "camera LOW interval="):
                assert expected in message, message
        else:
            assert saved, dialogs
        assert len(formal_applies) >= 2
        assert len(played_plans) == 1
        plan = played_plans[0]
        assert len(plan.metadata["frame_start_samples"]) == 9
        if scenario == "level_low_window":
            starts, ends = plan.metadata["frame_start_samples"], plan.metadata["frame_end_samples"]
            min_low_us = min(start - end for start, end in zip(starts[1:], ends)) * 1_000_000 / plan.sample_rate_hz
            assert min_low_us >= (21_660 if roi == 2304 else final_period_us)
        else:
            assert min(np.diff(plan.metadata["frame_start_samples"])) * 1_000_000 / plan.sample_rate_hz >= final_period_us
        if roi == 2304:
            periods_us = np.diff(plan.metadata["frame_start_samples"]) * 1_000_000 / plan.sample_rate_hz
            np.testing.assert_allclose(periods_us, [32_461] * 8, rtol=0, atol=1e-9)
        if scenario != "diagnostic_failure":
            assert len(saved) == 1
            with tifffile.TiffFile(saved[0]) as tif:
                assert tif.asarray().shape == (9, roi, roi)
                timing = json.loads(tif.pages[0].description)["sim9_timing"]
                dcam = timing["dcam_timing_raw"]
                assert dcam["values_s"]["TIMING_MINTRIGGERINTERVAL"] == final_period_us / 1_000_000
                assert dcam["camera_context"]["roi_width_px"] == roi
                assert dcam["camera_context"]["requested_exposure_us"] == 10_000
"""


@pytest.mark.parametrize("roi,scenario", [
    *[(roi, scenario) for roi in (2304, 1152, 576) for scenario in ("late_readback", "level_low_window")],
    (1152, "diagnostic_failure"),
])
def test_flm_sim9_uses_final_readback_for_crop_trigger_spacing(tmp_path, roi, scenario):
    config = AppConfig(
        system="flm", red_laser_nm=647, backend=BackendConfig(simulation_mode=True),
        save=SaveSettings(folder=str(tmp_path / "raw")),
    )
    config.z_scan.enabled = False
    config.camera.roi_width = config.camera.roi_height = roi
    save_app_config(config, FLM.config_path_in(tmp_path))
    result = run_flm_main(tmp_path, extra_setup=f"roi = {roi}\nscenario = {scenario!r}\n" + _SETUP, exec_checks=_CHECK)
    assert result["forbidden"] == []
    assert result["closed"]
