"""Full simulated microfluidics SIM9 workflow with a shipped R11 repertoire."""

import json
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import tifffile
from PyQt5.QtWidgets import QMessageBox

from sim_control.main_window import SimMainWindow
from sim_control.slm_lit_pair_source import _read_orders
from tests.microfluidics.test_aotf_sim9_pattern_handoff import mf_live
from tests.test_aotf_standalone_gui import _lit, _observe


def test_mf_entry_lit_pair_period_reaches_ni_and_saved_tiff(mf_live, monkeypatch):
    window, _, controller, daq = mf_live
    name = "561_1.7_2d_50ms"
    archive = Path(__file__).resolve().parents[2] / "patterns/patterns_mf_f180/2d_1.7.repz11"
    with ZipFile(archive) as repertoire:
        _, orders, _ = _read_orders(repertoire.read("2d_1.7.rep").decode("utf-8-sig").replace("\r\n", "\n"))
    assert name in [label for _, label in orders]
    slm = controller.slm_adapter
    slm.load_repertoire(1.7)
    monkeypatch.setattr(slm, "_running_orders", [label for _, label in orders])

    cfg = window.sim_app_config
    cfg.selected_laser_nm = 561
    cfg.selected_running_order = name
    cfg.camera.exposure_us = 1_000_000
    cfg.aotf.record_percent[561] = 31
    window.sync_sim_camera_controls_from_config()

    camera = controller.camera_adapter
    original_apply = camera.apply_config

    def apply(camera_cfg):
        return dict(original_apply(camera_cfg), recommended_inter_frame_gap_us=11629,
                    timing_fallback_used=False)

    monkeypatch.setattr(camera, "apply_config", apply)
    played = []
    original_play = daq.play_aotf_waveform

    def capture(device, plan, **kwargs):
        played.append(plan)
        return original_play(device, plan, **kwargs)

    monkeypatch.setattr(daq, "play_aotf_waveform", capture)
    warnings, saved = [], []
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[-1]))
    monkeypatch.setattr(window, "_show_sim_raw_stack_saved_dialog", lambda *_: None)
    controller.connect_camera()
    controller.connect_slm()
    window.sim_camera_connected = window.sim_slm_connected = True
    window.ensure_sim_raw_stack_save_worker()
    window.sim_raw_stack_save_worker.signal_stack_saved.connect(lambda _, path: saved.append(path))
    _observe(lambda: SimMainWindow._sim_save_folder_gate(window, manual=False, what="test"))
    window.trigger_sim_raw_9frame_acquisition("sim9_button")
    _observe(lambda: saved or warnings)
    assert not warnings
    assert len(played) == 1
    plan = played[0]
    assert plan.sample_rate_hz == 1_000_000
    camera_bit = 1 << int(cfg.daq.camera_trigger_line.split("line")[-1])
    camera_high = (plan.packed_port_values & camera_bit) != 0
    starts = np.flatnonzero(np.diff(camera_high.astype(np.int8), prepend=0) == 1)
    ends = np.flatnonzero(np.diff(camera_high.astype(np.int8), prepend=0) == -1)
    np.testing.assert_array_equal(ends - starts, [1_000_000] * 9)
    np.testing.assert_array_equal(np.diff(starts), [1_012_499] * 8)
    assert not _lit(daq)

    with tifffile.TiffFile(saved[0]) as output:
        assert len(output.pages) == 9
        metadata = json.loads(output.pages[0].description)["sim9_timing"]
    assert metadata["planned_daq_trigger"]["adjacent_trigger_intervals_s"] == [1.012499] * 8
    assert metadata["planned_daq_trigger"]["camera_gate_width_samples"] == 1_000_000
    model = metadata["slm_lit_pair_timing"]
    assert model["source"] == "matched_local_repertoire_program"
    assert model["running_order_name"] == name
