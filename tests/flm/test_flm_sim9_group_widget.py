"""FLM keeps the original SIM9 panel, without the microfluidics-only group counter."""

from __future__ import annotations

from sim_control.main_window import SimMainWindow
from sim_control.models import AppConfig, BackendConfig
from systems import FLM
from systems.flm.app import create_main_window as create_flm_window
from systems.launcher import LaunchContext
from tests.main_window_close_support import force_close, qt_app, wait_idle


def test_flm_sim9_panel_keeps_original_layout(tmp_path, monkeypatch):
    app = qt_app()
    config = AppConfig(backend=BackendConfig(simulation_mode=True), red_laser_nm=647)
    path = tmp_path / "flm-only.json"
    config.config_path = str(path)
    monkeypatch.setattr(SimMainWindow, "prefer_real_sim_hardware", lambda *a, **kw: ([], [], []))
    window = create_flm_window(LaunchContext(FLM, path, config, None))
    try:
        wait_idle(window)
        app.processEvents()
        assert not hasattr(window.ui, "spin_sim9_group_count")
        assert window.ui.layout_sim_acquisition_actions.itemAtPosition(1, 0).widget() is window.ui.btn_sim9_acquire
    finally:
        force_close(window)
