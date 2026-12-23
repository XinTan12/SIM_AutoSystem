"""Offline SIM9 input validation; no GPU or hardware access."""
import json

import numpy as np
import pytest
import tifffile

from sim_control.finer_tiff import write_finer_compatible_stage
from sim_control.offline_sim_input import AmbiguousSimInputError, inspect_sim_input


def _pages(count):
    return np.broadcast_to(np.arange(count, dtype=np.uint16)[:, None, None],
                           (count, 8, 8)).copy()


def test_single_legacy_accepts_without_default_calibration(tmp_path):
    path = tmp_path / "488_1.75_10ms_8x8_20261223.tif"
    tifffile.imwrite(path, _pages(9), photometric="minisblack")
    item = inspect_sim_input(path)
    assert item.page_groups == (tuple(range(9)),)
    assert item.axes == "YX" and item.wavelength_nm == 488
    assert item.excitation_na is None  # filename field is mask radius in mm
    assert item.pixel_size_nm is None
    assert item.metadata["source_size"] == path.stat().st_size
    assert item.metadata["source_mtime_ns"] == path.stat().st_mtime_ns


def test_multi_group_explicit_or_validated_timing(tmp_path):
    path = tmp_path / "time.tif"
    timing = {"collection_mode": "continuous_ni_waveform", "group_count": 2,
              "frames_per_group": 9, "page_count": 18, "frame_groups": [
                  {"group_index": 1, "first_page": 1, "last_page": 9},
                  {"group_index": 2, "first_page": 10, "last_page": 18},
              ]}
    tifffile.imwrite(path, _pages(18), photometric="minisblack",
                     metadata={"sim9_timing": timing})
    item = inspect_sim_input(path)
    assert item.axes == "TYX"
    assert item.page_groups == (tuple(range(9)), tuple(range(9, 18)))
    with pytest.raises(ValueError, match="conflicts"):
        inspect_sim_input(path, "phase_then_z")
    ambiguous = tmp_path / "ambiguous.tif"
    tifffile.imwrite(ambiguous, _pages(18), photometric="minisblack")
    with pytest.raises(AmbiguousSimInputError, match="Ambiguous"):
        inspect_sim_input(ambiguous)
    item = inspect_sim_input(ambiguous, "z_then_acquisition_frame")
    assert item.axes == "ZYX"
    assert item.page_groups[1] == tuple(range(9, 18))
    item = inspect_sim_input(ambiguous, "phase_then_z")
    assert item.axes == "ZYX"
    assert item.page_groups == (tuple(range(0, 18, 2)), tuple(range(1, 18, 2)))
    timing["frame_groups"][1]["first_page"] = 11
    bad = tmp_path / "bad.tif"
    tifffile.imwrite(bad, _pages(18), photometric="minisblack",
                     metadata={"sim9_timing": timing})
    with pytest.raises(ValueError, match="time-group"):
        inspect_sim_input(bad, "group_then_acquisition_frame")


def _primary(path, depth=3, *, corrupt=False, cropped=False, selected=False, dtype=np.uint16):
    frames = _pages(9*depth).astype(dtype)
    mapping = [9*z + p for p in range(9) for z in range(depth)]
    payload = {
        "schema": "sim9_finer_primary_v1", "physical_axis_order": "phase_then_z",
        "source_page_order": "z_then_acquisition_frame" if depth > 1 else "group_then_acquisition_frame",
        "output_page_to_acquisition_page_0based": mapping.copy(),
        "sim9_optics": {"lateral_pixel_size_um": .108333, "lateral_pixel_size_source": "nominal",
                        "excitation_nm": 561, "numerical_aperture": 1.2, "magnification": 60},
    }
    if selected:
        payload["selected_group_index_0based"] = 2
        payload["output_page_to_acquisition_page_0based"] = list(range(18, 27))
    if not cropped:
        payload["source_page_metadata"] = [
            {"requested_z_um": 1 + z*.3, "wavelength_nm": 561, "plane_index": z, "frame_index": p}
            for z in range(depth) for p in range(9)
        ]
    if corrupt:
        payload["output_page_to_acquisition_page_0based"][1] = mapping[0]
    info = "Source\nSIM9_ACQUISITION_JSON_V1\n" + json.dumps(payload)
    with path.open("xb") as out:
        write_finer_compatible_stage(
            out, (frames[i] for i in mapping), z_count=depth, frame_shape=(8, 8),
            excitation_nm=561, emission_nm=609, magnification=60, numerical_aperture=1.2,
            pixel_size_xy_um=.108333, z_step_um=.3 if not cropped and depth > 1 else None,
            acquisition_info=info,
        )


@pytest.mark.parametrize("cropped", [False, True])
def test_finer_primary_reorders_z_not_time(tmp_path, cropped, monkeypatch):
    path = tmp_path / "1_561_2D-SIM_0.79_zstack(300nm)_20ms_8_60X-NA1.2-WI.tif"
    _primary(path, cropped=cropped)
    # Header inspection must not load multi-gigabyte stacks.
    with monkeypatch.context() as m:
        m.setattr(tifffile.TiffPage, "asarray", lambda *args: pytest.fail("read pixels"))
        m.setattr(tifffile.TiffFile, "asarray", lambda *args: pytest.fail("read stack"))
        item = inspect_sim_input(path)
    assert item.axes == "ZYX"
    assert item.page_groups[0] == tuple(range(0, 27, 3))
    assert item.page_groups[2] == tuple(range(2, 27, 3))
    assert item.wavelength_nm == 561
    assert item.pixel_size_nm == pytest.approx(108.333)
    assert item.excitation_na == pytest.approx(.79)
    assert item.metadata["pixel_size_source"] == "nominal"
    if cropped:
        assert item.z_step_um is None  # filename cannot establish regular retained spacing
    else:
        assert item.z_step_um == pytest.approx(.3)
    with tifffile.TiffFile(path) as t:
        for group, indices in enumerate(item.page_groups):
            assert [int(t.pages[i].asarray()[0,0]) for i in indices] == list(range(group*9, group*9+9))
    with pytest.raises(ValueError, match="conflicts"):
        inspect_sim_input(path, "group_then_acquisition_frame")


def test_finer_primary_rejects_invalid_mapping_even_manual(tmp_path):
    path = tmp_path / "invalid.tif"
    _primary(path, corrupt=True)
    with pytest.raises(ValueError, match="mapping"):
        inspect_sim_input(path, "phase_then_z")


def test_finer_selected_time_group(tmp_path):
    path = tmp_path / "selected_group.tif"
    _primary(path, depth=1, selected=True)
    item = inspect_sim_input(path)
    assert item.axes == "YX" and item.page_groups == (tuple(range(9)),)
    assert item.metadata["source_selected_group_index_0based"] == 2


@pytest.mark.parametrize("broken", [False, True])
def test_native_z_metadata(tmp_path, broken):
    path = tmp_path / "2_561_0.99_(250nm)_30ms_8_zstack_mito_PKMR_0.17_WI.tif"
    with tifffile.TiffWriter(path) as writer:
        for i, frame in enumerate(_pages(18)):
            z, p = divmod(i, 9)
            row = {"plane_index": z, "frame_index": (1 if broken and i == 0 else p),
                   "parent_task_id": "capture", "requested_z_um": 1 + z*.25,
                   "wavelength_nm": 561}
            writer.write(frame, description=json.dumps(row), metadata=None, photometric="minisblack")
    if broken:
        with pytest.raises(ValueError, match="indices"):
            inspect_sim_input(path)
    else:
        item = inspect_sim_input(path)
        assert item.axes == "ZYX" and item.z_step_um == .25
        assert item.page_groups[1] == tuple(range(9, 18))
        assert item.pixel_size_nm is None and item.excitation_na == .99


def test_foreign_imagej_explicit_phase_major(tmp_path):
    path = tmp_path / "foreign.tif"
    tifffile.imwrite(path, _pages(18).reshape(9, 2, 8, 8), imagej=True,
                     metadata={"axes": "TZYX", "unit": "micron", "spacing": .3},
                     resolution=(10, 10), photometric="minisblack")
    with pytest.raises(ValueError, match="Ambiguous"):
        inspect_sim_input(path)
    with pytest.raises(ValueError, match="conflicts"):
        inspect_sim_input(path, "group_then_acquisition_frame")
    item = inspect_sim_input(path, "phase_then_z")
    assert item.page_groups[1] == tuple(range(1, 18, 2))
    assert item.z_step_um == .3 and item.pixel_size_nm == 100.0


@pytest.mark.parametrize("count,dtype,filename,reason", [
    (8, np.uint16, "raw.tif", "multiple of nine"),
    (9, np.float32, "raw.tif", "uint16"),
    (9, np.uint16, "Wiener_raw.tif", "reconstructed"),
    (9, np.uint16, "Sparse_raw.tif", "reconstructed"),
])
def test_reject_incomplete_or_derived_or_wrong_dtype(tmp_path, count, dtype, filename, reason):
    path = tmp_path / filename
    tifffile.imwrite(path, _pages(count).astype(dtype), photometric="minisblack")
    with pytest.raises(ValueError, match=reason):
        inspect_sim_input(path)


def test_reject_native_reconstruction_tag_even_renamed(tmp_path):
    path = tmp_path / "renamed.tif"
    tifffile.imwrite(path, _pages(9), photometric="minisblack",
                     extratags=[(65008, 7, 40, b"4".ljust(40, b"\0"), True)])
    with pytest.raises(ValueError, match="not marked"):
        inspect_sim_input(path)


def test_reject_conflicting_pixel_scale(tmp_path):
    path = tmp_path / "conflict.tif"
    tifffile.imwrite(path, _pages(9), photometric="minisblack",
                     resolution=(100000, 100000), resolutionunit="CENTIMETER",
                     metadata={"sim9_optics": {"lateral_pixel_size_um": .065}})
    with pytest.raises(ValueError, match="Conflicting lateral"):
        inspect_sim_input(path)


def test_reject_mixed_shapes(tmp_path):
    path = tmp_path / "mixed.tif"
    with tifffile.TiffWriter(path) as writer:
        for i in range(9):
            writer.write(np.zeros((8, 8 if i < 8 else 7), "uint16"), photometric="minisblack")
    with pytest.raises(ValueError, match="identically sized"):
        inspect_sim_input(path)


def test_irregular_source_spacing_not_exported_as_uniform(tmp_path):
    path = tmp_path / "irregular_z.tif"
    depth = 3
    mapping = [9*z + p for p in range(9) for z in range(depth)]
    frames = _pages(9*depth)
    payload = {
        "schema": "sim9_finer_primary_v1",
        "physical_axis_order": "phase_then_z",
        "source_page_order": "z_then_acquisition_frame",
        "output_page_to_acquisition_page_0based": mapping,
        "sim9_optics": {"z_step_nominal_um": .3},
        "source_page_metadata": [{"requested_z_um": [1., 1.3, 1.9][z]}
                                 for z in range(depth) for _ in range(9)],
    }
    with path.open("xb") as out:
        write_finer_compatible_stage(
            out, (frames[i] for i in mapping), z_count=depth, frame_shape=(8, 8),
            excitation_nm=561, emission_nm=609, magnification=60, numerical_aperture=1.2,
            pixel_size_xy_um=.108333, z_step_um=.3,
            acquisition_info="Acquisition\nSIM9_ACQUISITION_JSON_V1\n" + json.dumps(payload),
        )
    assert inspect_sim_input(path).z_step_um is None


def test_incomplete_per_page_order_not_overridden(tmp_path):
    path = tmp_path / "missing_first_page_metadata.tif"
    with tifffile.TiffWriter(path) as writer:
        for i, frame in enumerate(_pages(18)):
            z, p = divmod(i, 9)
            row = {"plane_index": z, "frame_index": p}
            writer.write(frame, description=json.dumps(row if i else {}),
                         metadata=None, photometric="minisblack")
    with pytest.raises(ValueError, match="indices"):
        inspect_sim_input(path, "z_then_acquisition_frame")


def test_ome_channels_not_sim_raw(tmp_path):
    path = tmp_path / "channels.ome.tif"
    tifffile.imwrite(path, _pages(9), ome=True, metadata={"axes": "CYX"},
                     photometric="minisblack")
    with pytest.raises(ValueError, match="OME"):
        inspect_sim_input(path)


@pytest.mark.parametrize("filename", ["capture_Wiener.tif", "capture_Wiener_2.tif",
                                     "Wiener_capture_FINER_phase.tif", "Sparse_capture.tif",
                                     "Reconstructed_capture.tif"])
def test_derived_name_patterns(tmp_path, filename):
    path = tmp_path / filename
    tifffile.imwrite(path, _pages(9), photometric="minisblack")
    with pytest.raises(ValueError, match="reconstructed"):
        inspect_sim_input(path)


def test_raw_sample_may_contain_algorithm_word_in_middle(tmp_path):
    path = tmp_path / "1_561_2D-SIM_0.79_20ms_Wiener_sample.tif"
    tifffile.imwrite(path, _pages(9), photometric="minisblack")
    assert inspect_sim_input(path).page_groups == (tuple(range(9)),)


def test_renamed_offline_result_metadata_rejected_even_after_dtype_conversion(tmp_path):
    path = tmp_path / "converted.tif"
    tifffile.imwrite(path, _pages(9), photometric="minisblack",
                     metadata={"algorithm": "sim_wiener_gpu", "offline": True,
                               "source_page_groups_zero_based": [list(range(9))]})
    with pytest.raises(ValueError, match="reconstruction metadata"):
        inspect_sim_input(path)

