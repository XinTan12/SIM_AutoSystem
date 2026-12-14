"""Save and reopen an actual raw SIM9 stack from the simulated FLM entry."""

import pytest

from sim_control.config_store import save_app_config
from sim_control.models import AppConfig, BackendConfig, SaveSettings
from systems import FLM
from tests.flm.test_flm_window_boundary import run_flm_main


_SETUP = r"""
from dataclasses import replace
from datetime import datetime, timezone

import numpy as np
import tifffile
from PyQt5 import QtTest, QtWidgets
from sim_control import pipeline
from sim_control.main_window import SimMainWindow

def wait_for(predicate, detail):
    deadline = time.monotonic() + 12
    while not predicate() and time.monotonic() < deadline:
        QtTest.QTest.qWait(10)
    assert predicate(), detail
"""

_CHECK = r"""
        window = captured["window"]
        controller = window.sim_acquisition_controller
        dialogs, soft_times, waveform_times, save_times, saved = [], [], [], [], []
        QtWidgets.QMessageBox.warning = lambda _owner, title, text: dialogs.append((title, text))
        QtWidgets.QMessageBox.information = lambda _owner, title, text: dialogs.append((title, text))
        window._show_sim_raw_stack_saved_dialog = lambda *_: None
        camera = controller.camera_adapter
        initial_read = camera.read_frame_sequence
        actual_apply = camera.apply_config
        camera_applies = []
        capture_applies = []
        timing_keys = {
            "TIMING_READOUTTIME": "timing_readout_time_s",
            "TIMING_CYCLICTRIGGERPERIOD": "timing_cyclic_trigger_period_s",
            "TIMING_MINTRIGGERBLANKING": "timing_min_trigger_blanking_s",
            "TIMING_MINTRIGGERINTERVAL": "timing_min_trigger_interval_s",
        }
        property_values = {
            "TIMING_READOUTTIME": 0.012345678901234567,
            "TIMING_CYCLICTRIGGERPERIOD": 0.020123456789012345,
            "TIMING_MINTRIGGERBLANKING": 0.0,
            "TIMING_MINTRIGGERINTERVAL": 0.025987654321098766,
        }
        expected_dcam_values = (
            {**property_values, "TIMING_READOUTTIME": None, "TIMING_MINTRIGGERINTERVAL": None}
            if hardware_report == "invalid" else property_values
        )
        if hardware_report == "absent":
            expected_dcam_values = dict.fromkeys(timing_keys)
        stale_preview_value = 0.9876543210987654

        def apply_camera(config):
            result = dict(actual_apply(config))
            camera_applies.append((config.roi_width, config.roi_height, config.exposure_us))
            if config.exposure_us == 5000:
                result.update({key: stale_preview_value for key in timing_keys.values()})
                result["dcam_raw_timing_source"] = "dcam_property_readback"
            else:
                assert config.exposure_us == expected_formal_exposure_us
                if hardware_report != "absent":
                    result["dcam_raw_timing_source"] = "dcam_property_readback"
                    result["camera_model"] = "Synthetic DCAM"
                    result["camera_id"] = "SYNTHETIC-01"
                for prop, key in timing_keys.items():
                    if hardware_report == "absent":
                        continue  # simulated modeled fields without a real readback marker
                    result.pop(key, None)
                    if not (
                        hardware_report == "invalid" and prop == "TIMING_MINTRIGGERINTERVAL"
                    ):
                        result[key] = expected_dcam_values[prop]
            return result

        camera.apply_config = apply_camera
        actual_write = pipeline._publish_raw_stack_exclusively
        actual_play = controller.daq_adapter.play_waveform

        def read_frames(*args, **kwargs):
            pixels, times = initial_read(*args, **kwargs)
            soft_times.extend(times)
            return pixels, times

        def play_waveform(*args, **kwargs):
            waveform_times.append(datetime.now(timezone.utc))
            capture_applies.append(camera_applies[-1])
            return actual_play(*args, **kwargs)

        def delayed_write(*args, **kwargs):
            time.sleep(0.25)
            save_times.append(datetime.now(timezone.utc))
            return actual_write(*args, **kwargs)

        camera.read_frame_sequence = read_frames
        hardware_times = [50.0 + i * 0.02 for i in range(9)] if hardware_report != "absent" else None
        if hardware_report == "invalid":
            hardware_times[3] = hardware_times[2]
        camera.get_last_hardware_timestamps = lambda: hardware_times
        controller.daq_adapter.play_waveform = play_waveform
        pipeline._publish_raw_stack_exclusively = delayed_write

        wait_for(lambda: not SimMainWindow._sim_runtime_busy(window), "startup workers did not become idle")
        wait_for(
            lambda: SimMainWindow._sim_save_folder_gate(window, manual=False, what="test"),
            "temporary save folder was not ready",
        )
        controller.connect_camera()
        controller.connect_slm()
        window.sim_camera_connected = True
        window.sim_slm_connected = True
        preview_config = replace(window.sim_app_config.camera, roi_width=256, roi_height=256, exposure_us=5000)
        resident = controller.apply_camera_config(preview_config)
        assert resident["timing_readout_time_s"] == stale_preview_value
        window.sim_app_config.selected_running_order = (
            "488_1.75_2d_50ms" if expected_formal_exposure_us == 50_000 else "488_1.75_2d_10ms"
        )
        window.ensure_sim_raw_stack_save_worker()
        window.sim_raw_stack_save_worker.signal_stack_saved.connect(lambda task_id, path: saved.append(path))
        before_trigger = datetime.now(timezone.utc)
        window.trigger_sim_raw_9frame_acquisition("sim9_button")
        wait_for(lambda: saved or dialogs, "no raw SIM9 TIFF resulted from acquisition")
        assert saved, dialogs
        assert len(saved) == len(save_times) == len(waveform_times) == 1
        assert len(soft_times) == 9
        assert capture_applies == [(expected_formal_roi, expected_formal_roi, expected_formal_exposure_us)], camera_applies
        assert (256, 256, 5000) in camera_applies
        path = Path(saved[0])
        assert path.is_relative_to(temp_root)
        with tifffile.TiffFile(path) as tif:
            assert len(tif.pages) == 9
            pixels = tif.asarray()
            assert pixels.dtype == np.uint16
            assert pixels.ndim == 3 and pixels.shape[0] == 9
            page = tif.pages[0]
            metadata = json.loads(page.description)
            timing = metadata["sim9_timing"]
            dcam = timing["dcam_timing_raw"]
            assert dcam["unit"] == "s"
            if hardware_report != "absent":
                assert dcam["source"] == "formal_dcam_property_readback"
                context = dcam["camera_context"]
                assert context["camera_model"] == "Synthetic DCAM"
                assert context["camera_id"] == "SYNTHETIC-01"
                assert (context["roi_width_px"], context["roi_height_px"]) == (expected_formal_roi,) * 2
                assert context["requested_exposure_us"] == expected_formal_exposure_us
                assert context["readback_stage"] == "formal_camera_config_before_arm"
                assert context["trigger_mode"] == "external_level"
            else:
                assert dcam["source"] == "unavailable"
            assert dcam["values_s"] == expected_dcam_values
            assert stale_preview_value not in dcam["values_s"].values()
            assert pixels.shape[1:] == (expected_formal_roi, expected_formal_roi)
            capture_start = datetime.fromisoformat(timing["acquisition_started_utc"])
            assert capture_start.utcoffset() == timezone.utc.utcoffset(capture_start)
            assert before_trigger <= capture_start <= waveform_times[0] < save_times[0]
            assert (save_times[0] - capture_start).total_seconds() >= 0.20
            assert timing["acquisition_time_source"] == "host_utc_before_daq_waveform"
            assert page.tags["DateTime"].value == capture_start.strftime("%Y:%m:%d %H:%M:%S")
            assert isinstance(timing["planned_daq_trigger"], dict)
            assert 50838 in page.tags and 50839 in page.tags
            imagej = page.tags[50839].value
            if not isinstance(imagej, dict):
                imagej = tifffile.tifffile.imagej_metadata(imagej, page.tags[50838].value, tif.byteorder)
            info = imagej["Info"]
            assert timing["acquisition_started_utc"] in info
            assert "not TIFF save time" in info
            for prop, value in expected_dcam_values.items():
                displayed = "unavailable" if value is None else f"{value!r} s"
                assert f"{prop}: {displayed}" in info
            assert "Planned camera trigger intervals (ms; not measured" in info
            if hardware_report == "valid":
                assert timing["frame_time_source"] == "camera_hardware"
                assert "Camera timestamps (s, device clock)" in info
                assert "20.000" in info
                np.testing.assert_allclose(timing["frame_camera_timestamps_s"], hardware_times, rtol=0, atol=1e-9)
                np.testing.assert_allclose(timing["frame_camera_adjacent_intervals_s"], [0.02] * 8,
                                           rtol=0, atol=1e-9)
            else:
                assert timing["frame_time_source"] == "host_buffer_observation"
                assert "Host buffer observations (UTC, not exposures)" in info
                assert "frame_camera_timestamps_s" not in timing
                observed = [datetime.fromisoformat(value) for value in timing["frame_host_observed_utc"]]
                assert all(value.utcoffset() == timezone.utc.utcoffset(value) for value in observed)
                np.testing.assert_allclose([stamp.timestamp() for stamp in observed], soft_times, rtol=0, atol=1e-6)
                np.testing.assert_allclose(timing["frame_host_adjacent_intervals_s"], np.diff(soft_times),
                                           rtol=0, atol=1e-6)
"""


@pytest.mark.parametrize("hardware_report", ["absent", "valid", "invalid"])
def test_flm_sim9_tiff_embeds_capture_timing(tmp_path, hardware_report):
    config = AppConfig(
        system="flm", red_laser_nm=647, backend=BackendConfig(simulation_mode=True),
        save=SaveSettings(folder=str(tmp_path / "raw")),
    )
    config.z_scan.enabled = False
    formal_roi, formal_exposure_us = (1152, 50_000) if hardware_report == "invalid" else (576, 10_000)
    config.camera.roi_width = config.camera.roi_height = formal_roi
    config.camera.exposure_us = formal_exposure_us
    save_app_config(config, FLM.config_path_in(tmp_path))
    setup = (f"hardware_report = {hardware_report!r}\n"
             f"expected_formal_roi = {formal_roi}\n"
             f"expected_formal_exposure_us = {formal_exposure_us}\n" + _SETUP)
    result = run_flm_main(tmp_path, extra_setup=setup, exec_checks=_CHECK)
    assert result["forbidden"] == []
    assert result["closed"]
