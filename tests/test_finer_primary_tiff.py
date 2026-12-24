"""Opt-in single-file lossless TIFF integration; no hardware/vendor UI needed."""
import json
import numpy as np
import pytest
import tifffile

from sim_control import finer_export_queue as compatibility
from sim_control import finer_tiff
from sim_control.pipeline import _publish_raw_stack_exclusively
from sim_control.sim9_group_tiff import GroupedSim9Tiff
from sim_control.z_stack_io import SeriesWriteJob, ZStackAsyncWriter


def optics(**options):
    return dict(finer_export_enabled=True, mode="2D-SIM-3", excitation_nm=561,
                emission_nm=609, magnification=60, numerical_aperture=1.2,
                lateral_pixel_size_um=0.108333,
                lateral_pixel_size_source="operator_confirmed_specimen_pitch") | options


@pytest.fixture
def validated(monkeypatch):
    monkeypatch.setattr(compatibility, "PRIMARY_FINER_VALIDATED", True)


def test_single_primary_preserves_stack_and_prevents_duplicate(tmp_path, validated):
    stack = np.arange(9*4*5, dtype=np.uint16).reshape(9, 4, 5)
    path = _publish_raw_stack_exclusively(stack, tmp_path/"single.tif", optics=optics())
    with tifffile.TiffFile(path) as saved:
        assert len(saved.pages) == 9 and saved.is_bigtiff
        assert saved.pages[0].tags[65091].value.rstrip(b"\0") == b"1-1-9-1-1-1"
        np.testing.assert_array_equal(saved.asarray().reshape(stack.shape), stack)
        meta = compatibility.read_sim9_acquisition_metadata(saved)
        assert meta["sim9_optics"]["emission_nm"] == 609
        assert meta["output_page_to_acquisition_page_0based"] == list(range(9))
        assert meta["schema"] == "sim9_finer_primary_v1"
    assert compatibility.export_finer_derivatives(path) == ()
    assert not (tmp_path/"FINER_IMPORT").exists()


def test_primary_failure_preserves_legacy_and_group_not_z(tmp_path, validated, monkeypatch):
    pixels = np.arange(9*4*5, dtype=np.uint16).reshape(9,4,5)
    def broken(stage, *args, **kwargs):
        stage.write(b"failed")
        raise OSError("test failure")
    monkeypatch.setattr(finer_tiff, "write_finer_compatible_stage", broken)
    fallback = _publish_raw_stack_exclusively(pixels, tmp_path/"fallback.tif", optics=optics())
    with tifffile.TiffFile(fallback) as saved:
        assert json.loads(saved.pages[0].description)["sim9_optics"]["z_layers"] == 1
        np.testing.assert_array_equal(saved.asarray(), pixels)
    group = GroupedSim9Tiff("g", (pixels,pixels), (), {}, 561,20_000)
    group_path = _publish_raw_stack_exclusively(group, tmp_path/"group.tif", optics=optics())
    with tifffile.TiffFile(group_path) as saved:
        assert json.loads(saved.pages[0].description)["sim9_optics"]["group_count"] == 2
        np.testing.assert_array_equal(saved.asarray().reshape(18,4,5), np.concatenate([pixels,pixels]))
    assert len(list(tmp_path.glob("*.tmp"))) == 0


def test_optical_ineligible_and_optout_stay_legacy(tmp_path, validated):
    pixels = np.zeros((9,3,4), dtype=np.uint16)
    for i, settings in enumerate((optics(finer_export_enabled=False), optics(emission_nm=None),
                                  optics(mode="TIRF-SIM-3"))):
        path = _publish_raw_stack_exclusively(pixels,tmp_path/f"r{i}.tif",optics=settings)
        with tifffile.TiffFile(path) as saved:
            assert saved.pages[0].description.startswith("{")
            np.testing.assert_array_equal(saved.asarray(),pixels)


@pytest.mark.parametrize("mode", ("2D-SIM-1", "2D-SIM-3", "TIRF-SIM-2"))
def test_every_save_route_writes_the_recorded_imaging_mode(tmp_path, validated, mode):
    pixels = np.arange(2*9*3*4, dtype=np.uint16).reshape(2, 9, 3, 4)
    settings = optics(mode=mode, illumination_na=0.99, finer_mode_tested=True)
    single = _publish_raw_stack_exclusively(pixels[0], tmp_path/"single.tif", optics=settings)
    group = GroupedSim9Tiff("g", tuple(pixels), (), {}, 561, 20_000)
    copies = compatibility.export_finer_derivatives(
        _publish_raw_stack_exclusively(group, tmp_path/"group.tif", optics=settings))
    writer = ZStackAsyncWriter()
    try:
        writer.begin_job(SeriesWriteJob("job", "zstack", tmp_path/"z.tif", 2, (3, 4), 561, 20_000, "formal",
                                        sim9_optics=settings, z_step_um=0.3))
        for z in range(2):
            writer.submit_z_layer(z, pixels[z], z*.3, z*.3, f"layer{z}")
        z_stack, = writer.finalize("complete").output_paths
    finally:
        writer.shutdown()
    assert len(copies) == 2
    for path in (single, z_stack, *copies):
        with tifffile.TiffFile(path) as saved:
            assert saved.pages[0].tags[65000].value.rstrip(b"\0") == mode.encode()
            recorded = compatibility.read_sim9_acquisition_metadata(saved)["sim9_optics"]
        assert (recorded["mode"], recorded["illumination_na"], recorded["finer_mode_tested"]) == (mode, 0.99, True)


@pytest.mark.parametrize("outcome",("complete","cancelled"))
def test_z_primary_and_partial(tmp_path, validated, outcome):
    pixels = np.arange(2*9*3*4,dtype=np.uint16).reshape(2,9,3,4)
    path=tmp_path/"z.tif"
    writer=ZStackAsyncWriter()
    try:
        writer.begin_job(SeriesWriteJob("job","zstack",path,2,(3,4),561,20_000,"formal",
                                       sim9_optics=optics(),z_step_um=0.3))
        n=2 if outcome=="complete" else 1
        for z in range(n):
            writer.submit_z_layer(z,pixels[z],z*.3,z*.3+0.01,f"layer{z}")
        result=writer.finalize(outcome)
    finally:
        writer.shutdown()
    with tifffile.TiffFile(result.output_paths[0]) as saved:
        if outcome=="complete":
            assert result.bigtiff and saved.is_bigtiff
            meta=compatibility.read_sim9_acquisition_metadata(saved)
            mapping=[9*z+p for p in range(9) for z in range(2)]
            assert meta["output_page_to_acquisition_page_0based"]==mapping
            for i, page in enumerate(saved.pages):
                j=mapping[i]
                source=meta["source_page_metadata"][j]
                assert source["plane_index"]==j//9 and source["frame_index"]==j%9
                assert source["measured_z_um"]==pytest.approx((j//9)*.3+.01)
                np.testing.assert_array_equal(page.asarray(),pixels[j//9,j%9])
            np.testing.assert_array_equal(saved.asarray().reshape(9,2,3,4),pixels.transpose(1,0,2,3))
        else:
            assert result.partial and json.loads(saved.pages[0].description)["plane_index"]==0
            np.testing.assert_array_equal(np.stack([p.asarray() for p in saved.pages]),pixels[0])


def test_qualified_group_copies_have_timing_and_legacy_others(tmp_path, validated):
    pixels = np.arange(18*3*4, dtype=np.uint16).reshape(18,3,4)
    group = GroupedSim9Tiff("g", tuple(np.split(pixels,2)), (), {},561,20_000)
    for ix, settings in enumerate((optics(), optics(emission_nm=610))):
        raw=_publish_raw_stack_exclusively(group,tmp_path/f"g{ix}.tif",optics=settings)
        original=raw.read_bytes()
        for j, result in enumerate(compatibility.export_finer_derivatives(raw)):
            record=json.loads(result.with_suffix(".source.json").read_text(encoding="utf8"))
            assert record["wiener_import_objective_confirmation_required"] is (None if ix else False)
            assert record["finer_qualified_encoding"] is True
            assert record["local_wiener_profile_verified"] is (ix == 0)
            with tifffile.TiffFile(result) as saved:
                np.testing.assert_array_equal(saved.asarray().reshape(9,3,4),pixels[j*9:(j+1)*9])
                meta=compatibility.read_sim9_acquisition_metadata(saved)
                assert meta["output_page_to_acquisition_page_0based"] == list(range(j*9,(j+1)*9))
                assert meta["selected_group_index_0based"] == j
                assert meta["local_wiener_profile_verified"] is (ix == 0)
                assert saved.pages[0].tags[65008].value.rstrip(b"\0") == b"0"
                assert saved.pages[0].tags[65052].value.rstrip(b"\0") == (b"610/-1" if ix else b"609/-1")
            note=compatibility.derivative_status_note([record])
            assert ("OTF" in note) is bool(ix)
        assert raw.read_bytes()==original


def test_profile_gate_rejects_unqualified_with_complete_metadata(validated):
    assert compatibility.primary_finer_parameters(optics(lateral_pixel_size_um=.112))
    for overrides in ({"excitation_nm":488},{"emission_nm":610},{"magnification":100},
                      {"numerical_aperture":1.45},{"lateral_pixel_size_source":"guessed"}):
        assert compatibility.primary_finer_parameters(optics(**overrides)) is None
