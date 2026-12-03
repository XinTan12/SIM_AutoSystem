from __future__ import annotations

import json

import numpy as np
import pytest
import tifffile

from sim_control.pipeline import RawStackSaveWorker


def _observed_writer():
    worker = RawStackSaveWorker()
    saved, failed = [], []
    worker.signal_single_frame_saved.connect(lambda *args: saved.append(args))
    worker.signal_single_frame_save_failed.connect(lambda *args: failed.append(args))
    return worker, saved, failed


def test_saves_one_uint16_tiff_page_with_original_pixels_and_metadata(tmp_path):
    worker, saved, failed = _observed_writer()
    output = tmp_path / "captures" / "pattern.tif"
    frame = np.array([[12, 4096], [65535, 0]], dtype=np.uint16)
    metadata = {"exposure_us": 12345, "running_order": "条纹图案"}

    worker.slot_save_single_frame("capture", frame, str(output), metadata)

    assert saved == [("capture", str(output))]
    assert failed == []
    assert list(output.parent.iterdir()) == [output]
    with tifffile.TiffFile(output) as tiff:
        assert len(tiff.pages) == 1
        page = tiff.pages[0]
        assert page.dtype == np.dtype("uint16")
        np.testing.assert_array_equal(page.asarray(), frame)
        assert json.loads(page.description) == metadata


@pytest.mark.parametrize(
    "frame",
    [
        np.zeros((1, 4, 5), dtype=np.uint16),
        np.empty((0, 5), dtype=np.uint16),
        np.zeros((4, 5), dtype=np.uint8),
    ],
)
def test_rejects_invalid_raw_frame(tmp_path, frame):
    worker, saved, failed = _observed_writer()
    output = tmp_path / "bad.tif"

    worker.slot_save_single_frame("capture", frame, str(output), {})

    assert saved == []
    assert len(failed) == 1 and failed[0][0] == "capture"
    assert list(tmp_path.iterdir()) == []


def test_keeps_destination_if_created_during_save(tmp_path, monkeypatch):
    worker, saved, failed = _observed_writer()
    output = tmp_path / "capture.tif"
    original_write = tifffile.imwrite

    def write_with_competing_destination(*args, **kwargs):
        original_write(*args, **kwargs)
        output.write_bytes(b"existing measurement")

    monkeypatch.setattr(tifffile, "imwrite", write_with_competing_destination)
    worker.slot_save_single_frame("capture", np.ones((4, 5), dtype=np.uint16), str(output), {})

    assert saved == []
    assert len(failed) == 1 and failed[0][0] == "capture"
    assert output.read_bytes() == b"existing measurement"
    assert list(tmp_path.iterdir()) == [output]


def test_removes_staging_file_when_tiff_write_fails(tmp_path, monkeypatch):
    worker, saved, failed = _observed_writer()
    output = tmp_path / "capture.tif"
    original_write = tifffile.imwrite
    visible_at_failure = []
    worker.signal_single_frame_save_failed.connect(lambda *_: visible_at_failure.extend(tmp_path.iterdir()))

    def write_then_fail(*args, **kwargs):
        original_write(*args, **kwargs)
        raise OSError("simulated write failure")

    monkeypatch.setattr(tifffile, "imwrite", write_then_fail)
    worker.slot_save_single_frame("capture", np.ones((4, 5), dtype=np.uint16), str(output), {})

    assert saved == []
    assert failed == [("capture", "simulated write failure")]
    assert visible_at_failure == []
    assert list(tmp_path.iterdir()) == []
