"""SIM9 batch waits for preview shutdown and restores it once after publication."""

from pathlib import Path

from PyQt5.QtWidgets import QMessageBox
import tifffile

from sim_control.main_window import SimMainWindow
from tests.microfluidics.test_aotf_sim9_pattern_handoff import mf_live
from tests.test_aotf_standalone_gui import _observe


def test_mf_batch_waits_for_preview_and_restores_it_once(mf_live, monkeypatch):
    window, _, controller, daq = mf_live
    controller.connect_camera()
    controller.connect_slm()
    window.sim_camera_connected = window.sim_slm_connected = True
    window.sim_app_config.selected_running_order = "488_1.75_2d_10ms"
    window.sim_preview_active = window.sim_preview_requested = True
    stops, resumes, saved, warnings, exposures = [], [], [], [], []
    _observe(lambda: SimMainWindow._sim_save_folder_gate(window, manual=False, what="test"))
    window.ensure_sim_raw_stack_save_worker()
    window.sim_raw_stack_save_worker.signal_stack_saved.connect(lambda _, path: saved.append(path))

    def stop(*, wait, stop_immediate_live):
        stops.append((wait, stop_immediate_live))
        window.sim_preview_stop_in_progress = True
        return False

    def resume():
        resumes.append(len(list(Path(window.sim_app_config.save.folder).glob("*.tif"))))

    play = daq.play_aotf_waveform

    def observe_exposure(*args, **kwargs):
        assert not window.sim_preview_stop_in_progress
        assert not window.sim_preview_active
        assert not saved
        exposures.append(True)
        return play(*args, **kwargs)

    monkeypatch.setattr(window, "stop_sim_preview", stop)
    monkeypatch.setattr(window, "start_sim_preview", resume)
    monkeypatch.setattr(daq, "play_aotf_waveform", observe_exposure)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: warnings.append(args[2]))
    monkeypatch.setattr(QMessageBox, "information", lambda *_: None)
    assert SimMainWindow._sim9_batch_begin(window, 2)
    assert window._sim9_batch.phase == "preview"
    assert stops == [(False, False)]
    assert not exposures and not saved and not resumes
    window.sim_preview_stop_in_progress = window.sim_preview_active = False
    _observe(lambda: window._sim9_batch is None or warnings)
    assert not warnings
    assert exposures == [True]
    assert len(saved) == 1
    with tifffile.TiffFile(saved[0]) as output:
        assert len(output.pages) == 18
    assert stops == [(False, False)]
    assert resumes == [1]
