"""Exercise emission metadata through the real MF window with fake devices."""

import numpy as np
import pytest
import tifffile

from sim_control.models import AcquisitionBatch, SimTaskConfig, ZScanConfig
from sim_control import finer_export_queue
from tests.sim_main_window_support import wait_for_qt_condition

from PyQt5.QtCore import QSettings

from .test_main_window_hooks_integration import app, harness, legacy_main  # noqa: F401


def test_emission_preferences_are_per_nm_and_capture_snapshot_is_immutable(harness, monkeypatch, tmp_path):
    ini_path = str(tmp_path / "emission.ini")
    monkeypatch.setattr(harness.main, "_finer_preferences", lambda: QSettings(ini_path, QSettings.IniFormat))
    window = harness.build_window()
    settings = window.sim_app_config
    spin = window._finer_emission_spin

    settings.selected_laser_nm = 561
    settings.reconstruction.objective_id = "wi_60x"
    settings.reconstruction.pixel_size_nm = 65.0
    window._refresh_sim_save_path_preview()
    assert spin.value() == 609
    spin.setValue(612)
    pitch_spin = window._finer_specimen_pitch_spin
    task = SimTaskConfig(laser_wavelength_nm=561, running_order_name="561_1.7_2d_20ms", mask_radius_mm=1.7)
    assert pitch_spin.value() == 0
    assert "108.333" in pitch_spin.toolTip()
    copy_box = window._finer_export_box
    assert copy_box.isChecked()
    assert "FINER nm/px" in copy_box.toolTip()
    assert "普通 TIFF" in window._finer_export_status_label.text()
    assert window._snapshot_sim9_optics(settings, task)["finer_export_enabled"] is True
    copy_box.setChecked(False)
    assert window._snapshot_sim9_optics(settings, task)["finer_export_enabled"] is False
    assert str(QSettings(ini_path, QSettings.IniFormat).value("finer/export_copy_enabled")).lower() == "false"
    copy_box.setChecked(True)
    assert window._snapshot_sim9_optics(settings, task)["lateral_pixel_size_um"] is None
    pitch_spin.setValue(108.333)
    assert "候选副本" in window._finer_export_status_label.text()
    spec = window._snapshot_sim9_optics(settings, task)
    assert spec["lateral_pixel_size_confirmed_utc"].endswith("+00:00")
    understood = dict(spec)
    understood.pop("lateral_pixel_size_confirmed_utc")
    assert understood == {
        "excitation_nm": 561,
        "emission_nm": 612,
        "finer_export_enabled": True,
        "objective_id": "wi_60x",
        "magnification": 60,
        "numerical_aperture": 1.2,
        "immersion": "WI",
        "lateral_pixel_size_um": 0.108333,
        "lateral_pixel_size_source": "operator_confirmed_specimen_pitch",
        "mode": "2D-SIM-3",
        "illumination_na": pytest.approx(0.765),
        "finer_mode_tested": False,
    }

    settings.selected_laser_nm = 488
    window._refresh_sim_save_path_preview()
    assert spin.value() == 0
    assert window._snapshot_sim9_optics(
        settings, SimTaskConfig(laser_wavelength_nm=488, running_order_name="unknown", mask_radius_mm=1.7)
    )["emission_nm"] is None
    spin.setValue(525)

    settings.selected_laser_nm = 561
    window._refresh_sim_save_path_preview()
    assert spin.value() == 612
    spin.setValue(0)
    assert spec["emission_nm"] == 612
    settings.reconstruction.objective_id = "sil_100x"
    window._refresh_sim_save_path_preview()
    assert pitch_spin.value() == 0
    assert window._snapshot_sim9_optics(settings, task)["lateral_pixel_size_um"] is None
    pitch_spin.setValue(64.5)
    settings.reconstruction.objective_id = "wi_60x"
    window._refresh_sim_save_path_preview()
    assert pitch_spin.value() == 108.333
    assert window._snapshot_sim9_optics(settings, task)["lateral_pixel_size_confirmed_utc"] == spec[
        "lateral_pixel_size_confirmed_utc"
    ]
    for order in ("561_1.7_2d_10ms_ang0", "561_1.7_2d_zscan3p_8ms"):
        task.running_order_name = order
        nonstandard = window._snapshot_sim9_optics(settings, task)
        assert nonstandard["mode"] is None and nonstandard["finer_mode_tested"] is False
    persisted = QSettings(ini_path, QSettings.IniFormat)
    assert int(persisted.value("finer/emission_nm/561")) == 0
    assert int(persisted.value("finer/emission_nm/488")) == 525
    assert str(persisted.value("finer/export_copy_enabled")).lower() == "true"
    copy_box.setChecked(False)
    assert window._snapshot_sim9_optics(settings, task)["finer_export_enabled"] is False
    assert spec["finer_export_enabled"] is True


def test_snapshot_label_follows_the_board_radius(harness, monkeypatch, tmp_path):
    ini_path = str(tmp_path / "label.ini")
    monkeypatch.setattr(harness.main, "_finer_preferences", lambda: QSettings(ini_path, QSettings.IniFormat))
    window = harness.build_window()
    settings = window.sim_app_config
    for objective, wavelength, radius, mode, na, tested in (
        ("wi_60x", 561, 1.3, "2D-SIM-1", 0.585, False),
        ("wi_60x", 561, 1.4, "2D-SIM-3", 0.63, True),
        ("wi_60x", 561, 1.75, "2D-SIM-3", 0.7875, True),
        ("wi_60x", 561, 1.8, "TIRF-SIM-2", 0.81, False),
        ("wi_60x", 561, 2.2, "TIRF-SIM-2", 0.99, True),
        ("wi_60x", 488, 2.2, "TIRF-SIM-2", 0.99, False),
        ("oil_100x", 561, 1.75, "2D-SIM-3", 1.3125, False),
        ("wi_60x", 561, 3.5, "2D-SIM-3", None, False),  # legacy diameter: NA cannot be computed
    ):
        settings.reconstruction.objective_id = objective
        # The order still selected in the GUI must not decide the label: the controller
        # picks the order for the board radius when the task starts.
        for order_radius in (radius, 1.5):
            snapshot = window._snapshot_sim9_optics(settings, SimTaskConfig(
                laser_wavelength_nm=wavelength, running_order_name=f"{wavelength}_{order_radius}_2d_20ms",
                mask_radius_mm=radius,
            ))
            assert (snapshot["mode"], snapshot["finer_mode_tested"]) == (mode, tested)
            assert snapshot["illumination_na"] == (None if na is None else pytest.approx(na))


@pytest.mark.parametrize(("enable_export", "validated", "emission_nm", "radius", "label"), (
    (False, True, 609, 1.7, None), (True, False, 609, 1.7, b"2D-SIM-3"), (True, True, 612, 1.7, b"2D-SIM-3"),
    (True, True, 609, 1.4, b"2D-SIM-3"), (True, True, 609, 1.75, b"2D-SIM-3"),
    (True, True, 609, 2.2, b"TIRF-SIM-2"), (True, True, 612, 2.2, b"TIRF-SIM-2"),
))
def test_mf_save_path_settings_route_through_real_save_workers(
    harness, monkeypatch, tmp_path, enable_export, validated, emission_nm, radius, label,
):
    monkeypatch.setattr(finer_export_queue, "PRIMARY_FINER_VALIDATED", validated)
    expect_primary = enable_export and validated and emission_nm == 609
    ini_path = str(tmp_path / "route.ini")
    monkeypatch.setattr(harness.main, "_finer_preferences", lambda: QSettings(ini_path, QSettings.IniFormat))
    window = harness.build_window()
    output = tmp_path / "sim9-output"
    output.mkdir()
    window._sim_save_state.folder = str(output)
    window.sim_app_config.selected_laser_nm = 561
    window.sim_app_config.reconstruction.objective_id = "wi_60x"
    window._refresh_sim_save_path_preview()
    window._finer_emission_spin.setValue(emission_nm)
    window._finer_specimen_pitch_spin.setValue(108.333)
    assert window._finer_export_box.isChecked()
    window._finer_export_box.setChecked(enable_export)

    pixels = np.arange(9 * 4 * 5, dtype=np.uint16).reshape(9, 4, 5)
    order = f"561_{radius}_2d_20ms"
    task = SimTaskConfig(laser_wavelength_nm=561, running_order_name=order, mask_radius_mm=radius)
    spec = window._reserve_next_sim_save_spec(z_scan_config=ZScanConfig(enabled=False), commit_on_publish=True)
    spec["sim9_optics"] = window._snapshot_sim9_optics(window.sim_app_config, task)
    task_id = "finer-save-route-test"
    window._assign_sim_raw_save_spec_to_task(task_id, spec)
    window.ensure_sim_raw_stack_save_worker()
    # Suppress only the completion modal, not the slot or either save worker.
    completion_messages = []
    monkeypatch.setattr(window, "_show_sim_raw_stack_saved_dialog", completion_messages.append)
    timing = {"acquisition_started_utc": "2026-12-14T01:42:00+00:00", "frame_time_source": "unavailable"}
    batch = AcquisitionBatch(task_id, pixels, [], 561, 20000, [], {
        "running_order_name": order, "sim9_timing": timing,
    })
    window._queue_sim_raw_stack_save(batch)
    assert wait_for_qt_condition(lambda: bool(completion_messages), 5)
    assert task_id in window.sim_raw_stack_save_finished_task_ids
    raw, = output.glob("*.tif")
    with tifffile.TiffFile(raw) as source:
        np.testing.assert_equal(source.asarray(), pixels)
        description = finer_export_queue.read_sim9_acquisition_metadata(source)
        assert description["sim9_optics"]["emission_nm"] == emission_nm
        assert description["sim9_timing"]["acquisition_started_utc"] == timing["acquisition_started_utc"]

        if expect_primary:
            assert description["schema"] == "sim9_finer_primary_v1"
            assert description["output_page_to_acquisition_page_0based"] == list(range(9))
            assert source.pages[0].tags[65008].value.startswith(b"0")
            assert source.pages[0].tags[65000].value.rstrip(b"\0") == label
        else:
            assert 65000 not in source.pages[0].tags
    finer = output / "FINER_IMPORT"
    if expect_primary:
        assert not finer.exists()
        return
    if not enable_export:
        assert not finer.exists()
        assert getattr(window, "_sim_finer_export_queue", None) is None
        return
    assert wait_for_qt_condition(lambda: len(list(finer.glob("*.json"))) == 1, 5)
    derivative, = finer.glob("*.tif")
    with tifffile.TiffFile(derivative) as saved:
        assert len(saved.pages) == 9
        # First three angles' frame triplets retain their original order.
        np.testing.assert_equal(saved.asarray().reshape(pixels.shape), pixels)
        assert saved.pages[0].tags[65000].value.rstrip(b"\0") == label
        assert saved.pages[0].tags[65091].value.startswith(b"1-1-9-1-")
        assert saved.pages[0].tags[65005].value.startswith(b"561")
        assert saved.pages[0].tags[65052].value.startswith(str(emission_nm).encode("ascii"))
        assert saved.pages[0].tags[65037].value.startswith(b"60")
        assert saved.pages[0].tags[65108].value.startswith(b"1.2")
        assert saved.pages[0].tags[65145].value.startswith(str(emission_nm).encode("ascii"))
