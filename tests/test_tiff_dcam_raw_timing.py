import json
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import tifffile

from sim_control.tiff_timing import (
    SIM9_TIMING_KEY,
    build_sim9_timing,
    dcam_raw_timing_snapshot,
    tiff_timing_options,
)


def test_snapshot_uses_raw_property_values_and_safely_copies_context():
    snap = dcam_raw_timing_snapshot(
        {
            "dcam_raw_timing_source": "dcam_property_readback",
            "timing_readout_time_s": 0.012345678901234567,
            "TIMING_CYCLICTRIGGERPERIOD": 0.0,
            "timing_min_trigger_blanking_s": -0.1,
            "timing_min_trigger_interval_s": float("nan"),
            "recommended_inter_frame_gap_us": 42,
        },
        camera_context={"exposure_us": 10000, "camera_model": "Fusion BT",
                        "invalid": float("inf"), "nested": {"discard": 123}},
    )

    assert snap == {
        "source": "formal_dcam_property_readback",
        "unit": "s",
        "values_s": {
            "TIMING_READOUTTIME": 0.012345678901234567,
            "TIMING_CYCLICTRIGGERPERIOD": 0.0,
            "TIMING_MINTRIGGERBLANKING": None,
            "TIMING_MINTRIGGERINTERVAL": None,
        },
        "camera_context": {"exposure_us": 10000, "camera_model": "Fusion BT"},
    }
    json.dumps(snap, allow_nan=False)


def test_raw_readback_survives_tiff_write_and_is_visible_in_fiji_info(tmp_path):
    snap = dcam_raw_timing_snapshot(
        {"dcam_raw_timing_source": "dcam_property_readback",
         "timing_min_trigger_interval_s": 0.012345678901234567}, camera_context={},
    )
    timing = build_sim9_timing(
        datetime(2026, 12, 14, tzinfo=timezone.utc), None, None,
        SimpleNamespace(metadata={}), "", dcam_timing_raw=snap,
    )
    path = tmp_path / "sim9.tif"
    stack = np.arange(144, dtype=np.uint16).reshape((9, 4, 4))
    tifffile.imwrite(path, stack, photometric="minisblack", **tiff_timing_options(timing))

    with tifffile.TiffFile(path) as result:
        assert len(result.pages) == 9
        assert result.series[0].shape == stack.shape
        assert result.pages[0].tags["DateTime"].value == "2026:12:14 00:00:00"
        assert json.loads(result.pages[0].description)[SIM9_TIMING_KEY]["dcam_timing_raw"] == snap
        info_tag = result.pages[0].tags[50839]
        info = info_tag.value["Info"]
        assert "TIMING_MINTRIGGERINTERVAL: 0.012345678901234567 s" in info
        assert "TIMING_READOUTTIME: unavailable" in info



def test_simulated_values_without_provenance_are_unavailable():
    snap = dcam_raw_timing_snapshot(
        {"timing_readout_time_s": 0.034, "TIMING_MINTRIGGERINTERVAL": 0.055},
        camera_context={"camera_model": "simulated"},
    )
    assert snap["source"] == "unavailable"
    assert list(snap["values_s"].values()) == [None] * 4
