"""Standalone shared FLM-style entry: the offline manual controls do not need hardware."""
from __future__ import annotations

import contextlib
import os
import threading
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import tifffile
from PyQt5 import QtWidgets

from sim_control import config_store, offline_wiener
from sim_control.adapters import FusionBtCameraAdapter, KopinSlmAdapter, KoradLedPowerAdapter, NIDaqAdapter
from sim_control.main_window import SimMainWindow
from sim_control.models import AppConfig, BackendConfig
from sim_control.offline_wiener import OfflineWienerJob
from sim_control.stage_adapter import Ti2ZStageAdapter
from tests.sim_main_window_support import patch_window_global, wait_for_qt_condition


def test_shared_flm_style_window_recon_button_without_devices(tmp_path, monkeypatch):
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    cfg = AppConfig(backend=BackendConfig(simulation_mode=True),
                    config_path=str(tmp_path / "flm_config.json"), red_laser_nm=647)
    monkeypatch.setattr(config_store, "_default_config_path_override", Path(cfg.config_path))
    forbidden = []
    calls = []

    def reject_adapter(*args, **kwargs):
        forbidden.append(True)
        raise AssertionError("real hardware not allowed")

    for cls in (FusionBtCameraAdapter, KopinSlmAdapter, KoradLedPowerAdapter, NIDaqAdapter, Ti2ZStageAdapter):
        monkeypatch.setattr(cls, "__init__", reject_adapter)

    class FakeBackend:
        def __init__(self, device, dtype):
            pass

        def reconstruct(self, stack, **kwargs):
            calls.append((stack.shape, kwargs, threading.get_ident()))
            return {"reconstruction": np.ones((32, 32), np.float32), "metadata": {}}

    monkeypatch.setattr(offline_wiener, "WarmSIMReconstructor", FakeBackend)
    if hasattr(offline_wiener, "run_offline_wiener_subprocess"):
        monkeypatch.setattr(offline_wiener, "run_offline_wiener_subprocess",
                            lambda job, progress, stop: offline_wiener.run_offline_wiener(
                                job, progress, stop.is_set))
    raw = tmp_path / "2_647_2D-SIM_0.8_raw.tif"
    otf = tmp_path / "single_otf.tif"
    tifffile.imwrite(raw, np.ones((9, 16, 16), np.uint16), photometric="minisblack", metadata=None)
    tifffile.imwrite(otf, np.ones((16, 16), np.float32), photometric="minisblack", metadata=None)
    before = raw.read_bytes()

    with contextlib.ExitStack() as stack:
        save = stack.enter_context(patch_window_global("save_app_config"))
        for name in ("information", "warning", "critical", "question"):
            stack.enter_context(mock.patch.object(QtWidgets.QMessageBox, name))
        window = SimMainWindow(config=cfg, expected_red_laser_nm=647)
        try:
            window.show()
            assert not window.sim_camera_connected and not window.sim_slm_connected
            assert wait_for_qt_condition(lambda: all(getattr(window, name, None) is None for name in (
                "_sim_device_refresh_thread", "_main_daq_refresh_thread", "_sim_hardware_command_thread",
                "_sim_camera_apply_thread", "_cam_connect_thread", "_slm_connect_thread")), 8)
            assert window.ui.tabWidget_simConfiguration.indexOf(window.ui.tab_sim_recon) >= 0
            window.ui.tabWidget_simConfiguration.setCurrentWidget(window.ui.tab_sim_recon)
            selected_laser = window.sim_app_config.selected_laser_nm
            recon_config = window.sim_app_config.reconstruction.snapshot()
            recon_config.otf_647_path = str(otf)
            recon_config.pixel_size_nm = 108.333
            recon_config.excitation_na = .8
            recon_config.device = "cpu"
            recon_config.use_saved_params = False
            monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", lambda *a, **k: (str(raw), "TIFF"))
            monkeypatch.setattr(window, "_confirm_offline_wiener_job",
                                lambda layout: OfflineWienerJob(layout, recon_config, 647, tmp_path))
            window.ui.btn_main_recon_select_input.click()
            assert window.ui.btn_main_recon_wiener.isEnabled()
            window.ui.btn_main_recon_wiener.click()
            assert wait_for_qt_condition(lambda: bool(calls))
            assert wait_for_qt_condition(lambda: window.ui.btn_main_recon_wiener.isEnabled(), 10)
            assert calls[0][0] == (9, 16, 16)
            assert calls[0][1]["wavelength_nm"] == 647
            assert calls[0][2] != threading.get_ident()
            assert window.sim_app_config.selected_laser_nm == selected_laser
            assert not window.sim_app_config.reconstruction.otf_647_path
            image = tifffile.imread(tmp_path / (raw.stem + "_Wiener.tif"))
            assert image.shape == (32, 32)
            assert raw.read_bytes() == before
            assert not forbidden
        finally:
            window.close()
            assert wait_for_qt_condition(lambda: not window.isVisible(), 12)
        for call in save.call_args_list:
            assert Path(call.args[1]) == Path(cfg.config_path)

