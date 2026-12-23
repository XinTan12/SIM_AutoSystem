"""Regression coverage for project-owned FINER primary TIFF readers (offline)."""

import importlib
import json
import sys
from pathlib import Path
from unittest import mock

import numpy as np
import pytest
import tifffile

from sim_control.finer_tiff import write_finer_compatible_stage
from tools.audit_z_stack_metadata import audit_tiff


def _write_primary(path, depth=3, *, mutate=None, foreign=False):
    height, width = 4, 5
    frames = np.arange(depth * 9 * height * width, dtype=np.uint16).reshape(-1, height, width)
    mapping = [9*z + phase for phase in range(9) for z in range(depth)]
    payload = {
        "schema": "sim9_finer_primary_v1",
        "physical_axis_order": "phase_then_z",
        "source_page_order": "z_then_acquisition_frame" if depth != 1 else "group_then_acquisition_frame",
        "output_page_to_acquisition_page_0based": mapping.copy(),
        "source_page_metadata": [
            {"parent_task_id": "job", "batch_id": f"job:z{z}",
             "plane_index": z, "frame_index": phase, "requested_z_um": 1.2 + z*0.3,
             "measured_z_um": 1.2 + z*0.3, "timestamp": f"2026-12-20T05:35:0{z}.123456+00:00",
             "exposure_us": 20000, "wavelength_nm": 561, "total_layers": depth}
            for z in range(depth) for phase in range(9)
        ],
    }
    if mutate:
        mutate(payload)
    info = ("foreign ImageJ text" if foreign else
            "Acquisition\nSIM9_ACQUISITION_JSON_V1\n" + json.dumps(payload))
    with path.open("xb") as stream:
        write_finer_compatible_stage(
            stream, (frames[i] for i in mapping), z_count=depth, frame_shape=(height, width),
            excitation_nm=561, emission_nm=609, magnification=60, numerical_aperture=1.2,
            pixel_size_xy_um=0.108333, z_step_um=0.3 if depth > 1 else None,
            acquisition_info=info,
        )
    return frames


@pytest.fixture
def backend(monkeypatch):
    pytest.importorskip("torch")
    pytest.importorskip("scipy")
    folder = Path(__file__).resolve().parents[1] / "reconstruction"
    monkeypatch.syspath_prepend(str(folder))
    return importlib.import_module("sim_wiener_gpu_emdapp_batchInGroup_batchBetGroup")


def test_full_and_cross_boundary_reads_restore_acquisition_order(tmp_path, backend):
    path = tmp_path / "primary.tif"
    raw = _write_primary(path)
    assert backend._read_stack_info(path) == {"num_frames": 27, "height": 4, "width": 5}
    np.testing.assert_array_equal(backend._read_stack(path), raw)
    np.testing.assert_array_equal(backend._read_partial_stack(path, 8, 6), raw[7:13])
    np.testing.assert_array_equal(backend._read_partial_stack(path, 10, 1), raw[9:10])
    with pytest.raises(ValueError, match="outside SIM9"):
        backend._read_partial_stack(path, 26, 4)


def test_single_primary_and_foreign_keep_legacy_behavior(tmp_path, backend):
    single = tmp_path / "single.tif"
    raw = _write_primary(single, 1)
    np.testing.assert_array_equal(backend._read_stack(single), raw)
    plain = tmp_path / "plain.tif"
    tifffile.imwrite(plain, raw, photometric="minisblack", metadata=None)
    np.testing.assert_array_equal(backend._read_stack(plain), raw)
    np.testing.assert_array_equal(backend._read_partial_stack(plain, 3, 2), raw[2:4])
    flat = tmp_path / "otf.tif"
    tifffile.imwrite(flat, raw[0])
    np.testing.assert_array_equal(backend._read_stack(flat), raw[:1])

    # Unmarked foreign FINER-like pages must not be silently reinterpreted.
    foreign = tmp_path / "foreign.tif"
    raw = _write_primary(foreign, foreign=True)
    with pytest.raises(ValueError, match="Expected 2D or 3D TIFF"):
        backend._read_stack(foreign)
    np.testing.assert_array_equal(backend._read_partial_stack(foreign, 1, 2), raw[[0, 9]])


def test_bad_mapping_fails_closed(tmp_path, backend):
    path = tmp_path / "bad.tif"
    _write_primary(path, mutate=lambda p: p["output_page_to_acquisition_page_0based"].__setitem__(1, 0))
    for read in (backend._read_stack, backend._read_stack_info, lambda f: backend._read_partial_stack(f, 1, 9)):
        with pytest.raises(ValueError, match="invalid acquisition page mapping"):
            read(path)
    assert audit_tiff(path)["status"] == "read_error"


def test_primary_z_audit_is_readonly_and_restores_layers(tmp_path):
    path = tmp_path / "primary.tif"
    _write_primary(path)
    with mock.patch.object(tifffile.TiffFile, "asarray", side_effect=AssertionError("pixels")), mock.patch.object(tifffile.TiffPage, "asarray", side_effect=AssertionError("pixels")):
        report = audit_tiff(path)
    assert report["status"] == "ok"
    assert report["complete_sim9_layers"] == 3
    assert report["valid_metadata_pages"] == 27
    assert report["requested"]["step_um"] == pytest.approx(.3)
    assert report["layers"][0]["submission_timestamps"] == ["2026-12-20T05:35:00.123456+00:00"]



def test_group_derivative_uses_global_index_as_local_mapping(tmp_path, backend):
    def group(payload, index):
        payload["selected_group_index_0based"] = index
        payload["output_page_to_acquisition_page_0based"] = list(range(9, 18))
    selected = tmp_path / "group2.tif"
    raw = _write_primary(selected, depth=1, mutate=lambda p: group(p, 1))
    np.testing.assert_array_equal(backend._read_stack(selected), raw)
    np.testing.assert_array_equal(backend._read_partial_stack(selected, 8, 2), raw[7:9])
    bad = tmp_path / "wronggroup.tif"
    _write_primary(bad, depth=1, mutate=lambda p: group(p, 2))
    with pytest.raises(ValueError, match="invalid acquisition page mapping"):
        backend._read_stack(bad)
