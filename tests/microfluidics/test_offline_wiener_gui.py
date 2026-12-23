"""真实微流控主窗口（Qt offscreen）的手动 TIFF -> Wiener 接线验收。

沿用现有集成 Harness：仿真控制器、显式禁止构造真实硬件设备、临时配置、
独立的临时 QSettings。数值测试用真实 offline worker，仅替换算法实例；
标记环境变量后另有真实 CUDA 后端 smoke（使用独立诊断输入）。
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pytest
import tifffile
from PyQt5 import QtCore, QtWidgets

from sim_control.finer_tiff import write_finer_compatible_stage
from sim_control.models import ReconstructionConfig
from sim_control.offline_wiener import OfflineWienerJob
from sim_control import offline_wiener
from tests.sim_main_window_support import wait_for_qt_condition
# pytest fixtures: use the same real MF entry and hardware prohibition.
from .test_main_window_hooks_integration import app, legacy_main, harness  # noqa: F401


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _make_input(tmp_path, count=9, name="1_561_2D-SIM_0.79_raw.tif"):
    path = tmp_path / name
    frames = np.stack([np.full((16, 16), i + 100, np.uint16) for i in range(count)])
    tifffile.imwrite(path, frames, photometric="minisblack", metadata=None)
    return path, frames


def _make_primary(tmp_path):
    path = tmp_path / "2_561_2D-SIM_0.79_zstack(300nm)_20ms_16_60X-NA1.2-WI.tif"
    depth = 2
    frames = np.stack([np.full((16, 16), 100 + i, np.uint16) for i in range(depth * 9)])
    mapping = [9*z + phase for phase in range(9) for z in range(depth)]
    payload = {
        "schema": "sim9_finer_primary_v1",
        "physical_axis_order": "phase_then_z",
        "source_page_order": "z_then_acquisition_frame",
        "output_page_to_acquisition_page_0based": mapping,
        "source_page_metadata": [
            {"parent_task_id": "job", "batch_id": f"job:z{z}",
             "plane_index": z, "frame_index": phase, "requested_z_um": 1.2 + z*0.3,
             "measured_z_um": 1.2 + z*0.3, "wavelength_nm": 561,
             "total_layers": depth}
            for z in range(depth) for phase in range(9)
        ],
    }
    info = "Acquisition\nSIM9_ACQUISITION_JSON_V1\n" + json.dumps(payload)
    with path.open("xb") as stream:
        write_finer_compatible_stage(
            stream, (frames[i] for i in mapping), z_count=depth, frame_shape=(16, 16),
            excitation_nm=561, emission_nm=609, magnification=60, numerical_aperture=1.2,
            pixel_size_xy_um=0.108333, z_step_um=0.3, acquisition_info=info,
        )
    return path, frames


def _select(window, monkeypatch, path):
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName",
                        lambda *a, **k: (str(path), "TIFF"))
    window.ui.btn_main_recon_select_input.click()


def _make_otf(tmp_path):
    path = tmp_path / "test_single_page_otf.tif"
    tifffile.imwrite(path, np.ones((16, 16), dtype=np.float32), photometric="minisblack")
    return path


def _job(window, monkeypatch, otf_path, output_dir, *,
         wavelength=561, pixel_nm=108.333, illumination_na=0.79, device="cpu",
         background_path=""):
    config = window.sim_app_config.reconstruction.snapshot()
    config.device = device
    config.pixel_size_nm = pixel_nm
    config.excitation_na = illumination_na
    config.wiener = 2.0
    config.use_saved_params = False
    config.background_path = str(background_path)
    config.otf_561_path = str(otf_path)
    monkeypatch.setattr(window, "_confirm_offline_wiener_job",
                        lambda layout: OfflineWienerJob(layout, config, wavelength, output_dir))
    return config


class _BackendProbe:
    """Only replace the algorithm instance, not the Qt worker/service/file writer."""
    def __init__(self, monkeypatch, *, gated=False, fail=None):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.gated = gated
        self.fail = fail
        self.calls = []
        self.creations = []

        def factory(device, dtype):
            self.creations.append((device, dtype))
            return self

        monkeypatch.setattr(offline_wiener, "WarmSIMReconstructor", factory)
        # Use an in-process test runner, retaining actual Qt worker / TIFF service.
        # The real smoke exercises the default separate CUDA worker process.
        if hasattr(offline_wiener, "run_offline_wiener_subprocess"):
            monkeypatch.setattr(offline_wiener, "run_offline_wiener_subprocess",
                                lambda job, progress, stop: offline_wiener.run_offline_wiener(
                                    job, progress, stop.is_set))

    def reconstruct(self, stack, **kwargs):
        self.calls.append((stack.copy(), dict(kwargs), threading.get_ident()))
        self.entered.set()
        if self.gated and not self.release.wait(10):
            raise TimeoutError("test backend gate")
        if self.fail:
            raise RuntimeError(self.fail)
        array = np.repeat(np.repeat(stack[0].astype(np.float32), 2, 0), 2, 1)
        return {"reconstruction": array, "metadata": {"c6": [0.4]*6, "R2_angles": [0.9]*6}}


def _wait_idle(window, timeout=12):
    assert wait_for_qt_condition(lambda: window.ui.btn_main_recon_wiener.isEnabled(), timeout), (
        window.ui.lbl_main_recon_offline_status.text()
    )


def _prepare(harness):
    window = harness.build_window()
    window.ui.tabWidget_simConfiguration.setCurrentWidget(window.ui.tab_sim_recon)
    assert not window.sim_camera_connected
    assert not window.sim_slm_connected
    return window


def test_mf_click_select_and_wiener_async_collision_safe(harness, monkeypatch, tmp_path):
    window = _prepare(harness)
    source, pixels = _make_input(tmp_path)
    original = _sha(source)
    outdir = tmp_path / "out"
    outdir.mkdir()
    old_output = outdir / (source.stem + "_Wiener.tif")
    old_output.write_bytes(b"existing user TIFF must not be overwritten")
    otf = _make_otf(tmp_path)
    before = dataclasses.asdict(window.sim_app_config)
    save_calls_before = harness.save_app_config.call_count
    probe = _BackendProbe(monkeypatch, gated=True)
    config = _job(window, monkeypatch, otf, outdir)
    try:
        _select(window, monkeypatch, source)
        assert window.ui.edit_main_recon_input.text() == str(source)
        assert window.ui.btn_main_recon_wiener.isEnabled()
        window.ui.btn_main_recon_wiener.click()
        assert wait_for_qt_condition(probe.entered.is_set)
        assert not window.ui.btn_main_recon_wiener.isEnabled()
        assert not window.ui.btn_main_recon_select_input.isEnabled()
        assert window.ui.btn_main_recon_cancel.isEnabled()
        # App still processes an event when the real Qt worker is blocked.
        event = []
        QtCore.QTimer.singleShot(0, lambda: event.append(True))
        assert wait_for_qt_condition(lambda: event == [True])
        config.pixel_size_nm = 65.0  # mutating caller configuration after submission
        window.ui.btn_main_recon_wiener.click()
        assert len(probe.calls) == 1
    finally:
        probe.release.set()
    _wait_idle(window)
    assert len(probe.calls) == 1
    assert probe.calls[0][2] != threading.get_ident()
    np.testing.assert_array_equal(probe.calls[0][0], pixels)
    assert probe.calls[0][1]["pixel_size_nm"] == pytest.approx(108.333)
    assert probe.calls[0][1]["excitation_na"] == pytest.approx(.79)
    assert probe.calls[0][1]["wavelength_nm"] == 561
    assert _sha(source) == original
    assert old_output.read_bytes() == b"existing user TIFF must not be overwritten"
    new_paths = list(outdir.glob("*_Wiener_*.tif"))
    assert len(new_paths) == 1
    with tifffile.TiffFile(new_paths[0]) as f:
        assert f.asarray().shape == (32, 32)
        np.testing.assert_array_equal(f.asarray(), np.full((32, 32), 100, np.float32))
        payload = json.loads(f.pages[0].description)
        assert payload["source_pixel_size_nm"] == pytest.approx(108.333)
        assert payload["pixel_size_nm"] == pytest.approx(54.1665)
        assert payload["source_page_groups_zero_based"] == [list(range(9))]
    assert dataclasses.asdict(window.sim_app_config) == before
    assert harness.save_app_config.call_count == save_calls_before


def test_mf_finer_phase_major_reconstructs_every_z_in_logical_order(harness, monkeypatch, tmp_path):
    window = _prepare(harness)
    source, raw = _make_primary(tmp_path)
    original = _sha(source)
    outdir = tmp_path / "out"
    outdir.mkdir()
    probe = _BackendProbe(monkeypatch)
    _job(window, monkeypatch, _make_otf(tmp_path), outdir)
    _select(window, monkeypatch, source)
    window.ui.btn_main_recon_wiener.click()
    _wait_idle(window)
    assert len(probe.calls) == 2
    np.testing.assert_array_equal(probe.calls[0][0], raw[:9])
    np.testing.assert_array_equal(probe.calls[1][0], raw[9:])
    assert probe.creations == [("cpu", window.sim_app_config.reconstruction.dtype)]
    [target] = list(outdir.glob("*.tif"))
    with tifffile.TiffFile(target) as f:
        image = f.asarray()
        assert image.shape == (2, 32, 32)
        assert f.series[0].axes == "ZYX"
        assert image[:, 0, 0].tolist() == [100, 109]
        payload = json.loads(f.pages[0].description)
        assert payload["source_page_groups_zero_based"] == [
            [p * 2 for p in range(9)], [p * 2 + 1 for p in range(9)]]
        assert payload["z_step_um"] == pytest.approx(.3)
    assert _sha(source) == original


def test_mf_error_leaves_source_and_no_partial_output(harness, monkeypatch, tmp_path):
    window = _prepare(harness)
    source, _ = _make_input(tmp_path)
    original = _sha(source)
    outdir = tmp_path / "out"
    outdir.mkdir()
    probe = _BackendProbe(monkeypatch, fail="deliberate numerical failure")
    _job(window, monkeypatch, _make_otf(tmp_path), outdir)
    _select(window, monkeypatch, source)
    window.ui.btn_main_recon_wiener.click()
    _wait_idle(window)
    assert len(probe.calls) == 1
    assert _sha(source) == original
    assert list(outdir.iterdir()) == []
    statuses = window.ui.lbl_main_recon_offline_status.text()
    dialogs = str(harness.dialogs["critical"].call_args_list) + str(harness.dialogs["warning"].call_args_list)
    assert "deliberate numerical failure" in statuses + dialogs


def test_mf_cancel_during_backend_does_not_publish(harness, monkeypatch, tmp_path):
    window = _prepare(harness)
    source, _ = _make_input(tmp_path)
    original = _sha(source)
    outdir = tmp_path / "out"
    outdir.mkdir()
    probe = _BackendProbe(monkeypatch, gated=True)
    _job(window, monkeypatch, _make_otf(tmp_path), outdir)
    try:
        _select(window, monkeypatch, source)
        window.ui.btn_main_recon_wiener.click()
        assert wait_for_qt_condition(probe.entered.is_set)
        window.ui.btn_main_recon_cancel.click()
    finally:
        probe.release.set()
    _wait_idle(window)
    assert len(probe.calls) == 1
    assert list(outdir.iterdir()) == []
    assert _sha(source) == original


def test_mf_dialog_cancel_does_not_launch_worker(harness, monkeypatch, tmp_path):
    window = _prepare(harness)
    source, _ = _make_input(tmp_path)
    probe = _BackendProbe(monkeypatch)
    monkeypatch.setattr(window, "_confirm_offline_wiener_job", lambda layout: None)
    _select(window, monkeypatch, source)
    window.ui.btn_main_recon_wiener.click()
    app = QtWidgets.QApplication.instance()
    app.processEvents()
    assert not probe.calls
    assert window.ui.btn_main_recon_wiener.isEnabled()
    assert len(list(tmp_path.glob("*_Wiener*.tif"))) == 0


def test_mf_mismatched_calibration_fails_before_backend(harness, monkeypatch, tmp_path):
    window = _prepare(harness)
    source, _ = _make_input(tmp_path)
    outdir = tmp_path / "out"
    outdir.mkdir()
    wrong_otf = tmp_path / "multi_otf.tif"
    tifffile.imwrite(wrong_otf, np.ones((2, 16, 16), dtype=np.float32), photometric="minisblack")
    probe = _BackendProbe(monkeypatch)
    _job(window, monkeypatch, wrong_otf, outdir)
    _select(window, monkeypatch, source)
    window.ui.btn_main_recon_wiener.click()
    _wait_idle(window)
    assert not probe.calls
    assert list(outdir.iterdir()) == []


def test_mf_real_cuda_optional_smoke(harness, monkeypatch):
    """Opt-in only; requires a diagnostic raw copy and explicit matching test OTF."""
    source = os.environ.get("SIM_OFFLINE_GUI_SMOKE_SOURCE")
    otf = os.environ.get("SIM_OFFLINE_GUI_SMOKE_OTF")
    out = os.environ.get("SIM_OFFLINE_GUI_SMOKE_OUT")
    if not (source and otf and out):
        pytest.skip("Local opt-in CUDA diagnostic files not configured")
    assert "torch" not in sys.modules, "Run the opt-in smoke in a fresh GUI process without preimporting torch"
    source = Path(source)
    out = Path(out)
    assert out.is_dir() and out.name.startswith("offline_wiener_gui_acceptance_")
    if source.parent != out:
        assert os.environ.get("SIM_OFFLINE_GUI_SMOKE_ORIGINAL_READONLY") == "1"
    # Explicit opt-in allows original read-only while all output remains in the
    # separate acceptance directory.
    before_hash = _sha(source)
    window = _prepare(harness)
    from sim_control.main_window.offline_recon import OfflineWienerSettingsDialog
    assert window.sim_app_config.reconstruction.device == "cuda"
    errors = []
    def confirm_test_calibration():
        dialog = QtWidgets.QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, OfflineWienerSettingsDialog)
            dialog.wavelength.setCurrentIndex(dialog.wavelength.findData(561))
            dialog.pixel_nm.setValue(float(os.environ.get("SIM_OFFLINE_GUI_SMOKE_PIXEL_NM", "108.333333")))
            dialog.illumination_na.setValue(float(os.environ.get("SIM_OFFLINE_GUI_SMOKE_ILLNA", ".7875")))
            dialog.otf.setText(str(otf))
            dialog.output_dir.setText(str(out))
            dialog.background.setText(os.environ.get("SIM_OFFLINE_GUI_SMOKE_BACKGROUND", ""))
            dialog.confirm.setChecked(True)
            dialog.findChild(QtWidgets.QDialogButtonBox).button(QtWidgets.QDialogButtonBox.Ok).click()
            assert dialog.job is not None, dialog.error.text()
        except Exception as exc:
            errors.append(exc)
            if dialog is not None:
                dialog.reject()
    before = set(out.glob("*_Wiener*.tif"))
    _select(window, monkeypatch, source)
    QtCore.QTimer.singleShot(0, confirm_test_calibration)
    start = time.monotonic()
    window.ui.btn_main_recon_wiener.click()
    assert not errors, errors
    _wait_idle(window, 180)
    elapsed = time.monotonic() - start
    results = set(out.glob("*_Wiener*.tif")) - before
    assert len(results) == 1, window.ui.lbl_main_recon_offline_status.text()
    [result] = results
    image = tifffile.imread(result)
    depth = int(os.environ.get("SIM_OFFLINE_GUI_SMOKE_EXPECTED_PLANES", "1"))
    assert image.shape == ((1024, 1024) if depth == 1 else (depth, 1024, 1024))
    assert image.dtype == np.float32 and np.isfinite(image).all()
    assert float(np.ptp(image)) > 0
    assert _sha(source) == before_hash
    assert "torch" not in sys.modules, "GUI host must not import torch"
    with tifffile.TiffFile(result) as f:
        meta = json.loads(f.pages[0].description)
        assert meta["device"] == "cuda"
        if depth > 1:
            assert f.series[0].axes == "ZYX"
            assert meta["source_page_groups_zero_based"][0] == [depth*p for p in range(9)]
            assert meta["source_page_groups_zero_based"][-1] == [depth*p+depth-1 for p in range(9)]
            assert meta["z_step_um"] == pytest.approx(.3)
    print("REAL CUDA GUI SMOKE:", result, image.shape,
          f"{elapsed:.3f}s", "minmax", float(image.min()), float(image.max()), "raw SHA256", before_hash)


def test_mf_real_confirmation_requires_matching_otf_and_explicit_pixel(harness, monkeypatch, tmp_path):
    """Click through the actual modal settings validation, not a stub for it."""
    from sim_control.main_window.offline_recon import OfflineWienerSettingsDialog

    window = _prepare(harness)
    source, _ = _make_input(tmp_path)
    otf = _make_otf(tmp_path)
    outdir = tmp_path / "out"
    outdir.mkdir()
    probe = _BackendProbe(monkeypatch)
    before = dataclasses.asdict(window.sim_app_config)
    errors = []

    def fill_dialog():
        dialog = QtWidgets.QApplication.activeModalWidget()
        try:
            assert isinstance(dialog, OfflineWienerSettingsDialog)
            assert dialog.wavelength.currentData() == 561  # extracted filename hint
            assert dialog.pixel_nm.value() == 0  # never reuse the online default 65
            assert dialog.illumination_na.value() == pytest.approx(.79)
            okay = dialog.findChild(QtWidgets.QDialogButtonBox).button(QtWidgets.QDialogButtonBox.Ok)
            okay.click()
            assert dialog.job is None and dialog.error.text()
            dialog.pixel_nm.setValue(108.3333)
            dialog.otf.setText(str(otf))
            dialog.output_dir.setText(str(outdir))
            okay.click()
            assert dialog.job is None and dialog.error.text()  # not confirmed
            dialog.confirm.setChecked(True)
            dialog.pixel_nm.setValue(108.3334)
            assert not dialog.confirm.isChecked()
            dialog.confirm.setChecked(True)
            okay.click()
            assert dialog.job is not None
        except Exception as exc:
            errors.append(exc)
            if dialog is not None:
                dialog.reject()

    _select(window, monkeypatch, source)
    QtCore.QTimer.singleShot(0, fill_dialog)
    window.ui.btn_main_recon_wiener.click()
    assert not errors, errors
    _wait_idle(window)
    assert len(probe.calls) == 1
    assert probe.calls[0][1]["pixel_size_nm"] == pytest.approx(108.3334)
    assert len(list(outdir.glob("*.tif"))) == 1
    assert dataclasses.asdict(window.sim_app_config) == before


def test_mf_close_during_wiener_waits_for_worker_cancellation(harness, monkeypatch, tmp_path):
    window = _prepare(harness)
    source, _ = _make_input(tmp_path)
    before = _sha(source)
    outdir = tmp_path / "out"
    outdir.mkdir()
    probe = _BackendProbe(monkeypatch, gated=True)
    _job(window, monkeypatch, _make_otf(tmp_path), outdir)
    _select(window, monkeypatch, source)
    window.ui.btn_main_recon_wiener.click()
    try:
        assert wait_for_qt_condition(probe.entered.is_set)
        window.close()
        assert window.isVisible(), "Native window must not be destroyed while a worker is alive"
        assert window._offline_wiener_thread is not None
        assert not window.ui.btn_main_recon_wiener.isEnabled()
    finally:
        probe.release.set()
    assert wait_for_qt_condition(lambda: not window.isVisible(), 12)
    assert window._offline_wiener_thread is None
    assert list(outdir.iterdir()) == []
    assert _sha(source) == before


def test_mf_online_admission_prevents_offline_submit(harness, monkeypatch, tmp_path):
    window = _prepare(harness)
    source, _ = _make_input(tmp_path)
    probe = _BackendProbe(monkeypatch)
    confirmed = []
    monkeypatch.setattr(window, "_confirm_offline_wiener_job",
                        lambda layout: confirmed.append(layout))
    _select(window, monkeypatch, source)
    window.sim_acquisition_in_progress = True
    window.sim_current_acquisition_raw_only = False
    try:
        window.ui.btn_main_recon_wiener.click()
        assert not confirmed and not probe.calls
        assert window._offline_wiener_thread is None
    finally:
        window.sim_acquisition_in_progress = False


def test_mf_invalid_source_clears_input_disables_start(harness, monkeypatch, tmp_path):
    window = _prepare(harness)
    source, _ = _make_input(tmp_path, count=8)
    _select(window, monkeypatch, source)
    assert not window.ui.btn_main_recon_wiener.isEnabled()
    assert not window.ui.edit_main_recon_input.text()
    assert window._offline_wiener_thread is None


def test_mf_ambiguous_multi_requires_page_order_selection(harness, monkeypatch, tmp_path):
    window = _prepare(harness)
    source, raw = _make_input(tmp_path, count=18)
    # First selection: operator refuses to guess how TIFF pages are arranged.
    monkeypatch.setattr(QtWidgets.QInputDialog, "getItem", lambda *args: (args[3][0], False))
    _select(window, monkeypatch, source)
    assert not window.ui.btn_main_recon_wiener.isEnabled()
    assert window._offline_sim_input is None
    # Second selection: confirmed phase-major, so reconstructed groups are
    # interleaved in physical page order, not arbitrary adjacent blocks.
    monkeypatch.setattr(QtWidgets.QInputDialog, "getItem", lambda *args: (args[3][3], True))
    _select(window, monkeypatch, source)
    assert window.ui.btn_main_recon_wiener.isEnabled()
    outdir = tmp_path / "out"
    outdir.mkdir()
    probe = _BackendProbe(monkeypatch)
    _job(window, monkeypatch, _make_otf(tmp_path), outdir)
    window.ui.btn_main_recon_wiener.click()
    _wait_idle(window)
    assert len(probe.calls) == 2
    np.testing.assert_array_equal(probe.calls[0][0], raw[0::2])
    np.testing.assert_array_equal(probe.calls[1][0], raw[1::2])


def test_mf_screening_active_blocks_offline(harness, monkeypatch, tmp_path):
    window = _prepare(harness)
    source, _ = _make_input(tmp_path)
    confirmed = []
    probe = _BackendProbe(monkeypatch)
    monkeypatch.setattr(window, "_confirm_offline_wiener_job",
                        lambda layout: confirmed.append(layout))
    _select(window, monkeypatch, source)
    window.btn_runScreenCell_single_state = True
    try:
        window.ui.btn_main_recon_wiener.click()
        assert not confirmed and not probe.calls
    finally:
        window.btn_runScreenCell_single_state = False

