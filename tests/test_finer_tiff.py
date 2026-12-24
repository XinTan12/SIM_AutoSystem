import numpy as np
import pytest
import tifffile

from sim_control.finer_tiff import FINER_IMAGING_MODES, finer_imaging_mode, write_finer_import
from sim_control.illumination_na import illumination_na_from_radius
from sim_control.models import SUPPORTED_MASK_RADII_MM


OPTICS = dict(
    excitation_nm=561, emission_nm=609, magnification=60,
    numerical_aperture=1.2, pixel_size_xy_um=13 / 120,
)


def test_finer_import_preserves_planes_and_known_tags(tmp_path):
    a = np.arange(3 * 9 * 5 * 7, dtype=np.uint16).reshape(3, 9, 5, 7)
    path = tmp_path / "import.tif"
    write_finer_import(path, a, z_step_um=0.3, **OPTICS)
    with tifffile.TiffFile(path) as f:
        assert f.is_bigtiff
        assert len(f.pages) == 27
        for phase in range(9):
            for z in range(3):
                np.testing.assert_array_equal(f.pages[phase * 3 + z].asarray(), a[z, phase])
        f0 = f.pages[0]
        assert "spacing=0.3" in f0.description and "info=0" in f0.description
        assert f0.tags[282].value == (1200000, 13)
        assert f0.tags[296].value == 3
        found = {
            tag.code: (tag.count, tag.value.rstrip(b"\0"))
            for tag in f0.tags.values() if tag.code >= 65000
        }
        assert found == {
            65000: (40, b"2D-SIM-3"), 65005: (40, b"561"), 65037: (40, b"60"),
            65052: (40, b"609/-1"), 65091: (40, b"1-1-9-3-1-1"),
            65104: (40, b"561"), 65105: (40, b"609"), 65108: (40, b"1.2"),
            65142: (280, b"561"), 65145: (280, b"609/-1"),
        }
        assert not any(tag.code >= 65000 for tag in f.pages[1].tags.values())


def test_single_and_no_overwrite(tmp_path):
    a = np.arange(9 * 2 * 3, dtype=np.uint16).reshape(9, 2, 3)
    path = tmp_path / "import.tif"
    write_finer_import(path, a, **OPTICS)
    with tifffile.TiffFile(path) as f:
        assert f.pages[0].tags[65091].value.rstrip(b"\0") == b"1-1-9-1-1-1"
        assert "spacing=" not in f.pages[0].description
        for i, page in enumerate(f.pages):
            np.testing.assert_array_equal(page.asarray(), a[i])
    first = path.read_bytes()
    with pytest.raises(FileExistsError):
        write_finer_import(path, a + 1, **OPTICS)
    assert path.read_bytes() == first
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("shape,dtype", [((8, 2, 2), np.uint16), ((9, 2, 2), np.uint8), ((0, 9, 2, 2), np.uint16)])
def test_rejects_incomplete_or_nonraw_input(tmp_path, shape, dtype):
    with pytest.raises(ValueError):
        write_finer_import(tmp_path / "invalid.tif", np.zeros(shape, dtype), **OPTICS)
    assert list(tmp_path.iterdir()) == []


def test_rejects_missing_optics_and_invalid_spacing(tmp_path):
    a = np.zeros((9, 2, 2), dtype=np.uint16)
    path = tmp_path / "invalid.tif"
    with pytest.raises(ValueError):
        write_finer_import(path, a, **dict(OPTICS, emission_nm=0))
    with pytest.raises(ValueError):
        write_finer_import(path, a, **dict(OPTICS, pixel_size_xy_um=float("nan")))
    with pytest.raises(ValueError):
        write_finer_import(path, a, z_step_um=-0.3, **OPTICS)
    assert list(tmp_path.iterdir()) == []

@pytest.mark.parametrize("pixel_nm", [108.333, 65.0, 61.9067])
def test_fractional_pixel_sizes_fit_tiff_rational(tmp_path, pixel_nm):
    a = np.zeros((9, 2, 2), dtype=np.uint16)
    path = tmp_path / "fractional.tif"
    write_finer_import(path, a, **dict(OPTICS, pixel_size_xy_um=pixel_nm / 1000))
    with tifffile.TiffFile(path) as f:
        num, den = f.pages[0].tags[282].value
        assert 0 < num <= 2**32 - 1 and 0 < den <= 2**32 - 1
        assert 10_000_000 * den / num == pytest.approx(pixel_nm, rel=1e-8)


@pytest.mark.parametrize("radius", SUPPORTED_MASK_RADII_MM)
def test_imaging_mode_follows_illumination_na(radius):
    mode = "2D-SIM-1" if radius <= 1.3 else "2D-SIM-3" if radius <= 1.75 else "TIRF-SIM-2"
    water = illumination_na_from_radius(radius, "wi_60x")
    tested = radius in (1.4, 1.75, 2.2)  # NA 0.63, 0.79 and 0.99
    assert finer_imaging_mode(water, excitation_nm=561, magnification=60, numerical_aperture=1.2) == (mode, tested)
    # Same label for another wavelength or for the same mask at 100x, but FINER was not tested there.
    assert finer_imaging_mode(water, excitation_nm=488, magnification=60, numerical_aperture=1.2) == (mode, False)
    oil = illumination_na_from_radius(radius, "oil_100x")
    assert finer_imaging_mode(oil, excitation_nm=561, magnification=100, numerical_aperture=1.49) == (mode, False)


def test_unknown_illumination_na_keeps_the_former_label():
    assert finer_imaging_mode(None, excitation_nm=561, magnification=60, numerical_aperture=1.2) == ("2D-SIM-3", False)


@pytest.mark.parametrize("qualified", [False, True])
@pytest.mark.parametrize("mode", FINER_IMAGING_MODES)
def test_imaging_mode_changes_nothing_but_tag_65000(tmp_path, mode, qualified):
    a = np.arange(2 * 9 * 3 * 4, dtype=np.uint16).reshape(2, 9, 3, 4)
    default, labelled = tmp_path / "default.tif", tmp_path / "labelled.tif"
    write_finer_import(default, a, z_step_um=0.3, qualified_compat=qualified, **OPTICS)
    write_finer_import(labelled, a, z_step_um=0.3, qualified_compat=qualified, imaging_mode=mode, **OPTICS)
    with tifffile.TiffFile(default) as f:
        tag = f.pages[0].tags[65000]
        assert tag.value == b"2D-SIM-3".ljust(40, b"\0")
        start = tag.valueoffset
    before, after = default.read_bytes(), labelled.read_bytes()
    assert after[start:start + 40] == mode.encode().ljust(40, b"\0")
    assert after[:start] == before[:start] and after[start + 40:] == before[start + 40:]


@pytest.mark.parametrize("qualified", [False, True])
def test_unknown_imaging_mode_is_rejected_without_a_file(tmp_path, qualified):
    with pytest.raises(ValueError, match="imaging mode"):
        write_finer_import(
            tmp_path / "invalid.tif", np.zeros((9, 2, 2), np.uint16), qualified_compat=qualified,
            imaging_mode="TIRF-SIM-3", **OPTICS,
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("pixel_um", [1e-12, 1e20])
def test_rejects_unrepresentable_tiff_resolution(tmp_path, pixel_um):
    a = np.zeros((9, 2, 2), dtype=np.uint16)
    with pytest.raises(ValueError, match="TIFF resolution range"):
        write_finer_import(tmp_path / "invalid.tif", a, **dict(OPTICS, pixel_size_xy_um=pixel_um))
    assert list(tmp_path.iterdir()) == []
