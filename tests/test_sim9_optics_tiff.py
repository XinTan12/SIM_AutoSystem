import json

import numpy as np
import pytest
import tifffile

from sim_control.sim9_optics import sanitized_sim9_optics
from sim_control.pipeline import _publish_raw_stack_exclusively
from sim_control.sim9_group_tiff import GroupedSim9Tiff
from sim_control.z_stack_io import SeriesWriteJob, ZStackAsyncWriter


@pytest.mark.parametrize("groups", [1, 2])
def test_optics_preserves_raw_sim9_timing_and_pages(tmp_path, groups):
    timing = {
        "acquisition_started_utc": "2026-12-14T09:42:00+00:00",
        "frame_time_source": "unavailable",
    }
    original = np.arange(groups * 9 * 4 * 5, dtype=np.uint16).reshape(groups * 9, 4, 5)
    stack = original
    if groups > 1:
        stack = GroupedSim9Tiff(
            "job", tuple(np.split(original, groups)), (), {"sim9_timing": timing}, 561, 20_000,
        )
    file = _publish_raw_stack_exclusively(
        stack, tmp_path / "sim.tif", timing=timing,
        optics={"excitation_nm": 561, "emission_nm": 609, "exposure_us": 20_000},
    )
    with tifffile.TiffFile(file) as saved:
        np.testing.assert_array_equal(saved.asarray(), original)
        metadata = json.loads(saved.pages[0].description)
        assert metadata["sim9_timing"] == timing
        assert metadata["sim9_optics"] == {
            "excitation_nm": 561, "emission_nm": 609, "exposure_us": 20_000,
            "roi_height": 4, "roi_width": 5, "z_layers": 1,
            "page_order": "group_then_acquisition_frame", "group_count": groups,
            "frames_per_group": 9,
        }


def test_optics_preserves_zstack_timing_and_reports_partial_layers(tmp_path):
    writer = ZStackAsyncWriter()
    output = tmp_path / "z.tif"
    pixels = np.arange(9 * 4 * 5, dtype=np.uint16).reshape(9, 4, 5)
    timing = {"acquisition_started_utc": "2026-12-14T09:42:00+00:00"}
    try:
        writer.begin_job(SeriesWriteJob(
            "job", "zstack", output, 3, (4, 5), 488, 20_000, "formal",
            sim9_optics={"emission_nm": None}, z_step_um=0.3,
        ))
        writer.submit_z_layer(0, pixels, 12.0, 12.0, "b0", diagnostics={"sim9_timing": timing})
        result = writer.finalize("cancelled")
    finally:
        writer.shutdown()
    assert result.partial
    with tifffile.TiffFile(result.output_paths[0]) as saved:
        assert len(saved.pages) == 9
        for index, page in enumerate(saved.pages):
            np.testing.assert_array_equal(page.asarray(), pixels[index])
            metadata = json.loads(page.description)
            assert metadata["sim9_timing"] == timing
            assert metadata["requested_z_um"] == metadata["measured_z_um"] == 12.0
            assert metadata["sim9_optics"] == {
                "emission_nm": None, "excitation_nm": 488, "exposure_us": 20_000,
                "roi_height": 4, "roi_width": 5, "page_order": "z_then_acquisition_frame",
                "z_layers": 1, "z_step_nominal_um": 0.3, "frames_per_layer": 9,
            }


def test_optics_sanitization_preserves_good_fields_and_rejects_invalid():
    assert sanitized_sim9_optics({
        "emission_nm": -4, "magnification": 0, "numerical_aperture": float("nan"),
        "lateral_pixel_size_um": float("inf"), "objective_id": 123, "mode": " 2D-SIM-3 ",
        "immersion": "Water", "unsupported": float("nan"),
    }) == {
        "emission_nm": None, "magnification": None, "numerical_aperture": None,
        "lateral_pixel_size_um": None, "objective_id": None, "mode": "2D-SIM-3",
        "immersion": "Water",
    }
    good = {"illumination_na": 0.99, "finer_mode_tested": True}
    assert sanitized_sim9_optics(good) == good
    assert sanitized_sim9_optics({"illumination_na": float("nan"), "finer_mode_tested": "yes"}) == {
        "illumination_na": None, "finer_mode_tested": False,
    }
