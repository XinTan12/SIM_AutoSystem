from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import tifffile

from sim_control.z_stack_io import SeriesWriteJob, ZStackAsyncWriter


class TestWidefieldWriter(unittest.TestCase):
    def test_widefield_single_frame_without_z_coordinates(self) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "sample-widefield.tif"
            writer = ZStackAsyncWriter()
            try:
                writer.begin_job(SeriesWriteJob(
                    "widefield", "widefield", output, 1, (4, 5), 488, 12_345, "Test Pattern",
                ))
                with self.assertRaises(ValueError):
                    writer.submit_z_layer(0, np.zeros((9, 4, 5), dtype=np.uint16), None, None, "bad")
                frame = np.full((1, 4, 5), 17, dtype=np.uint16)
                writer.submit_z_layer(0, frame, None, None, "plane-0")
                result = writer.finalize("complete")
            finally:
                writer.shutdown()

            self.assertEqual(result.output_paths, (output,))
            with tifffile.TiffFile(output) as tif:
                self.assertEqual(len(tif.pages), 1)
                page = tif.pages[0]
                np.testing.assert_array_equal(page.asarray(), frame[0])
                metadata = json.loads(page.description)
                self.assertEqual(metadata["capture_mode"], "widefield")
                self.assertEqual(metadata["running_order"], "Test Pattern")
                self.assertEqual(metadata["exposure_us"], 12_345)
                self.assertIsNone(metadata["requested_z_um"])
                self.assertIsNone(metadata["measured_z_um"])

    def test_widefield_cancelled_stack_preserves_one_page_per_layer_in_scan_order(self) -> None:
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "sample-widefield-zstack.tif"
            writer = ZStackAsyncWriter()
            try:
                writer.begin_job(SeriesWriteJob(
                    "sweep", "widefield", output, 3, (4, 5), 561, 8_000, "Test Pattern",
                ))
                frame = np.zeros((1, 4, 5), dtype=np.uint16)
                with self.assertRaises(ValueError):
                    writer.submit_z_layer(0, frame, None, None, "bad")
                writer.submit_z_layer(0, frame, 1.2, 1.21, "plane-0")
                writer.submit_z_layer(1, frame + 1, 1.0, 1.01, "plane-1")
                result = writer.finalize("cancelled")
            finally:
                writer.shutdown()

            expected = output.with_name("sample-widefield-zstack.partial-z2of3.tif")
            self.assertEqual(result.output_paths, (expected,))
            self.assertEqual(result.completed_layers, 2)
            self.assertTrue(result.partial)
            with tifffile.TiffFile(expected) as tif:
                self.assertEqual(len(tif.pages), 2)
                for index, page in enumerate(tif.pages):
                    metadata = json.loads(page.description)
                    self.assertEqual(metadata["plane_index"], index)
                    self.assertEqual(metadata["frame_index"], 0)
                    self.assertEqual(metadata["requested_z_um"], (1.2, 1.0)[index])
                    self.assertEqual(metadata["measured_z_um"], (1.21, 1.01)[index])
                    self.assertEqual(int(page.asarray()[0, 0]), index)
