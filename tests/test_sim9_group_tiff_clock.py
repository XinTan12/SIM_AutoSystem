import numpy as np
import pytest

from sim_control.models import AcquisitionBatch
from sim_control.sim9_group_tiff import GroupedSim9Tiff
from sim_control.tiff_timing import SIM9_TIMING_KEY


@pytest.mark.parametrize("start,camera_id,comparable", [(20, "id", True), (1, "id", False), (20, "other", False)])
def test_group_tiff_aggregates_only_comparable_camera_clock(start, camera_id, comparable):
    def batch(name, offset, serial):
        points = list(range(offset, offset + 9))
        timing = dict(frame_time_source="camera_hardware", frame_camera_timestamps_s=points,
                      dcam_timing_raw={"camera_context": {"camera_model": "test", "camera_id": serial,
                                                          "camera_index": 0}})
        return AcquisitionBatch(name, np.ones((9, 2, 3), dtype=np.uint16), points, 561, 10000, [],
                                {SIM9_TIMING_KEY: timing})

    first, second = batch("a", 1, "id"), batch("b", start, camera_id)
    stack = GroupedSim9Tiff.from_batches("batch", (first, second), 2)
    assert stack.shape == (18, 2, 3)
    assert stack.stacks[0] is first.stack and stack.stacks[1] is second.stack
    assert len(list(stack.iter_pages())) == 18
    timing = stack.metadata[SIM9_TIMING_KEY]
    assert [group["first_page"] for group in timing["frame_groups"]] == [1, 10]
    assert [group["last_page"] for group in timing["frame_groups"]] == [9, 18]
    if comparable:
        assert timing["inter_group_gaps_s"] == [11.0]
        assert len(timing["frame_camera_timestamps_s"]) == 18
    else:
        assert "inter_group_gaps_s" not in timing
        assert "frame_camera_timestamps_s" not in timing


def test_group_tiff_does_not_promote_second_group_time_to_stack_datetime():
    import io
    import json

    import tifffile

    from sim_control.tiff_timing import tiff_timing_options

    stack = np.zeros((9, 2, 3), dtype=np.uint16)
    second_time = "2026-12-15T12:20:00.000000+00:00"
    first = AcquisitionBatch("a", stack, [], 561, 10000, [])
    second = AcquisitionBatch("b", stack, [], 561, 10000, [], {
        SIM9_TIMING_KEY: {"acquisition_started_utc": second_time}
    })
    grouped = GroupedSim9Tiff.from_batches("batch", (first, second), 2)
    timing = grouped.metadata[SIM9_TIMING_KEY]
    assert "acquisition_started_utc" not in timing
    assert timing["frame_groups"][0][SIM9_TIMING_KEY] is None
    assert timing["frame_groups"][1][SIM9_TIMING_KEY]["acquisition_started_utc"] == second_time
    options = tiff_timing_options(timing)
    assert "datetime" not in options
    output = io.BytesIO()
    tifffile.imwrite(output, grouped.iter_pages(), shape=grouped.shape, dtype=np.uint16,
                     photometric="minisblack", **options)
    output.seek(0)
    with tifffile.TiffFile(output) as tif:
        page = tif.pages[0]
        assert "DateTime" not in page.tags
        assert json.loads(page.description)[SIM9_TIMING_KEY] == timing
        assert second_time in page.tags[50839].value["Info"]
