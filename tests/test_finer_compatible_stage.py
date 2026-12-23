import json

import numpy as np
import pytest
import tifffile

from sim_control.finer_tiff import write_finer_compatible_stage, write_finer_import, write_finer_import_pages


OPTICS = dict(
    excitation_nm=488, emission_nm=525, magnification=100,
    numerical_aperture=1.49, pixel_size_xy_um=0.065,
)


def test_stage_preserves_standard_imagej_full_array_and_camera_metadata(tmp_path):
    raw = np.arange(3 * 9 * 7 * 5, dtype=np.uint16).reshape(3, 9, 7, 5)
    mapping = [(z, phase) for phase in range(9) for z in range(3)]
    info = json.dumps({
        "camera_time_utc": [f"2026-12-22T05:00:{i:02d}.123456Z" for i in range(27)],
        "roi": [7, 5], "labels": "sample",
        "page_to_acquisition": [9 * z + phase for z, phase in mapping],
    })
    path = tmp_path / "stage.tif"
    dates = [f"2026:12:22 05:00:{9*z+phase:02d}" for z, phase in mapping]
    with path.open("xb") as stage:
        write_finer_compatible_stage(
            stage, (raw[z, phase] for z, phase in mapping),
            z_count=3, frame_shape=(7, 5), z_step_um=0.2,
            acquisition_info=info, page_datetimes=dates, **OPTICS,
        )
    with tifffile.TiffFile(path) as f:
        assert f.is_bigtiff
        assert f.series[0].axes == "TZYX"
        assert len(f.pages) == 27
        np.testing.assert_array_equal(f.asarray(), raw.transpose(1, 0, 2, 3))
        assert f.imagej_metadata["Info"] == info
        assert f.imagej_metadata["spacing"] == 0.2
        first = f.pages[0]
        assert "info=0" in first.description
        num, denom = first.tags[282].value
        assert 10000 * denom / num == pytest.approx(0.065)
        assert first.tags[296].value == 3
        actual = {
            tag.code: (tag.count, tag.value.rstrip(b"\0"))
            for tag in first.tags.values() if tag.code >= 65000
        }
        assert actual == {
            65000: (40, b"2D-SIM-3"), 65005: (40, b"488"),
            65008: (40, b"0"), 65009: (40, b"v1.3.9a"),
            65036: (40, b"0"), 65037: (40, b"100"), 65038: (40, b"0.2-3"),
            65052: (40, b"525/-1"), 65064: (40, b"v1.3.9a"),
            65088: (40, b"488"), 65091: (40, b"1-1-9-3-1-1"),
            65097: (40, b""), 65098: (40, b"-1"), 65106: (40, b"0"),
            65108: (40, b"1.49"), 65109: (40, b"0"),
            65142: (280, b"488"), 65145: (280, b"525/-1"),
        }
        for i, ((z, phase), page) in enumerate(zip(mapping, f.pages)):
            np.testing.assert_array_equal(page.asarray(), raw[z, phase])
            assert page.tags[306].value == dates[i]
            if i:
                assert not any(t.code >= 65000 for t in page.tags.values())


def test_stage_single_pattern_without_inventing_zstep(tmp_path):
    stage = tmp_path / "empty.tif"
    stage.touch()
    a = np.arange(9 * 7 * 5, dtype=np.uint16).reshape(9, 7, 5)
    write_finer_compatible_stage(
        stage, iter(a), z_count=1, frame_shape=(7, 5),
        page_datetimes=[None] * 9, **OPTICS,
    )
    with tifffile.TiffFile(stage) as f:
        np.testing.assert_array_equal(f.asarray(), a)
        assert f.series[0].axes == "TYX"
        assert f.pages[0].tags[65038].value.rstrip(b"\0") == b"-1-1"
        assert "spacing=" not in f.pages[0].description
        assert 306 not in f.pages[0].tags
    before = stage.read_bytes()
    with pytest.raises(ValueError, match="empty private"):
        write_finer_compatible_stage(stage, a, z_count=1, frame_shape=(7,5), **OPTICS)
    assert stage.read_bytes() == before


@pytest.mark.parametrize("n,dates", [
    (8, None), (10, None), (9, [None] * 8), (9, [None] * 10),
])
def test_stage_strict_length_fail_closed_at_caller(tmp_path, n, dates):
    # Caller's private stage is never automatically published, even if pages
    # have already streamed before the length error (caller owns cleanup).
    path = tmp_path / "private.tif"
    with path.open("xb") as stage:
        with pytest.raises(ValueError, match="SIM.*(sequence|pages|values)"):
            write_finer_compatible_stage(
                stage, np.zeros((n, 2, 3), dtype=np.uint16),
                z_count=1, frame_shape=(2, 3), page_datetimes=dates,
                **OPTICS,
            )


def test_qualified_copy_exclusive_publication_and_failure_cleanup(tmp_path):
    p = tmp_path / "finer.tif"
    a = np.arange(9 * 3 * 2, dtype=np.uint16).reshape(9, 3, 2)
    write_finer_import(
        p, a, qualified_compat=True, acquisition_info='{"raw": true}', **OPTICS,
    )
    with tifffile.TiffFile(p) as f:
        np.testing.assert_array_equal(f.asarray(), a)
        assert f.pages[0].tags[65008].value.rstrip(b"\0") == b"0"
        assert f.imagej_metadata["Info"] == '{"raw": true}'
    previous = p.read_bytes()
    with pytest.raises(FileExistsError):
        write_finer_import(p, a + 1, qualified_compat=True, **OPTICS)
    assert p.read_bytes() == previous
    with pytest.raises(ValueError, match="Incomplete SIM"):
        write_finer_import_pages(
            tmp_path / "failed.tif", iter(a[:8]), z_count=1,
            frame_shape=(3, 2), qualified_compat=True, **OPTICS,
        )
    assert list(tmp_path.iterdir()) == [p]
