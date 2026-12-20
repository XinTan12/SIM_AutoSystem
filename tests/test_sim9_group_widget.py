"""The group counter is a compact microfluidics-only control."""

from types import SimpleNamespace

from sim_control.main_window import SimMainWindow
from sim_control.models import AppConfig, BackendConfig
from systems import FLM
from systems.flm.app import create_main_window as create_flm_window
from systems.launcher import LaunchContext
from tests.main_window_close_support import force_close, qt_app, wait_idle
from tests.test_aotf_sim9_pattern_handoff import mf_live  # noqa: F401 - shared fixture


def test_mf_group_control_beside_real_sim9_button_and_preserves_edit(mf_live):
    window, _, _, _ = mf_live
    count = window.ui.spin_sim9_group_count
    label = window.ui.lbl_sim9_group_count
    button = window.ui.btn_sim9_acquire
    initial_text = button.text()
    assert (count.minimum(), count.value(), count.maximum()) == (1, 1, 10)
    assert label.text() == "Groups" and label.buddy() is count
    assert "one TIFF" in count.toolTip() and "45 pages" in count.toolTip()
    layout = window.ui.layout_sim_acquisition_actions.itemAtPosition(1, 0).layout()
    assert [layout.itemAt(i).widget() for i in range(layout.count())] == [button, label, count]

    count.setValue(4)
    window._sim9_batch = SimpleNamespace(total=4, captured_count=1, phase="capturing", cancelled=False)
    try:
        window._sync_sim9_group_count_enabled()
        assert not count.isEnabled()
        assert button.isEnabled() and button.text() == "停止连拍（36 帧）"
        window._sim9_batch.captured_count = 4
        window._sim9_batch.phase = "writing"
        window.update_sim_camera_action_buttons()
        assert not button.isEnabled() and button.text() == "\u6b63\u5728\u4fdd\u5b58\u2026"
        window._sim9_batch.phase = "capturing"
        window._sim9_batch.cancelled = True
        window.update_sim_camera_action_buttons()
        assert not button.isEnabled()
    finally:
        window._sim9_batch = None
        window._sync_sim9_group_count_enabled()
    assert button.isEnabled() and button.text() == initial_text
    assert count.isEnabled() and count.value() == 4
    window.sim_app_config.z_scan.enabled = True
    window._sync_sim9_group_count_enabled()
    assert not count.isEnabled() and count.value() == 4
    assert "one SIM9 group" in count.toolTip()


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
