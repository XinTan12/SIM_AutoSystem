from __future__ import annotations

import hashlib
import io
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import numpy as np
import tifffile

from tools.audit_z_stack_metadata import audit_stacks, audit_tiff, main, write_reports


def _metadata(positions, *, offset_um=0.0, **extra):
    return [
        {
            "parent_task_id": "task", "batch_id": f"task:z{plane_index:04d}",
            "plane_index": plane_index, "frame_index": frame_index,
            "requested_z_um": position, "measured_z_um": position + offset_um,
            "wavelength_nm": 488, "exposure_us": 50_000,
            "timestamp": f"2026-09-08T10:00:{plane_index:02d}.123456+00:00",
            "running_order": "488_1.75_2d_50ms", **extra,
        }
        for plane_index, position in enumerate(positions)
        for frame_index in range(9)
    ]


def _write_tiff(path: Path, descriptions):
    with tifffile.TiffWriter(path) as writer:
        for description in descriptions:
            writer.write(
                np.zeros((2, 3), dtype=np.uint16),
                description=json.dumps(description) if isinstance(description, (dict, list)) else description,
                metadata=None, photometric="minisblack",
            )


class ZStackMetadataAuditTests(unittest.TestCase):
    def test_reverse_scans_align_by_coordinates_without_decoding_or_mutating_pixels(self):
        with TemporaryDirectory() as temporary:
            up = Path(temporary) / "up-z61.tif"
            down = Path(temporary) / "down-z61.tif"
            _write_tiff(up, _metadata([9.9, 10.0, 10.1], offset_um=0.002))
            _write_tiff(down, _metadata([10.1, 10.0, 9.9], offset_um=-0.003))
            before = {path: hashlib.sha256(path.read_bytes()).digest() for path in (up, down)}
            with mock.patch.object(tifffile.TiffPage, "asarray", side_effect=AssertionError("pixel read")), mock.patch.object(tifffile.TiffFile, "asarray", side_effect=AssertionError("pixel read")):
                report = audit_stacks([up, down])
            self.assertFalse(report["pixel_data_read"])
            self.assertFalse(report["filename_coordinates_used"])
            left, right = report["stacks"]
            self.assertEqual((left["status"], right["status"]), ("ok", "ok"))
            self.assertEqual(left["complete_sim9_layers"], 3)
            self.assertEqual(left["acquisition_completion"], "unknown")
            self.assertIsNone(left["declared_total_layers"])
            self.assertIsNone(left["initial_anchor_z_um"])
            self.assertAlmostEqual(left["requested"]["step_um"], 0.1)
            self.assertAlmostEqual(right["requested"]["step_um"], -0.1)
            pair = report["comparisons"][0]
            self.assertTrue(pair["same_requested_grid"])
            self.assertTrue(pair["opposite_directions"])
            self.assertEqual(pair["matched_requested_layers"], 3)
            self.assertEqual(pair["aligned_readback_differences"][0]["right_plane_index"], 2)
            for aligned in pair["aligned_readback_differences"]:
                self.assertAlmostEqual(aligned["right_minus_left_measured_um"], -0.005)
            for path in (up, down):
                self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), before[path])

    def test_missing_and_metadata_free_sources_stay_unknown_despite_filename(self):
        with TemporaryDirectory() as temporary:
            plain = Path(temporary) / "beads-488-50ms-zstepCD100nm-z61.tif"
            _write_tiff(plain, [{"shape": [2, 3]}] * 9)
            report = audit_stacks([plain, Path(temporary) / "missing.tif"])
            self.assertEqual([stack["status"] for stack in report["stacks"]], ["unknown", "missing"])
            self.assertEqual(report["stacks"][0]["complete_sim9_layers"], 0)
            self.assertNotIn("requested", report["stacks"][0])
            self.assertEqual(report["comparisons"][0]["status"], "unknown")

    def test_partial_or_corrupt_frame_groups_are_not_reported_as_complete(self):
        cases = {
            "last_plane_short": (_metadata([0.0, 0.1])[:-1], "incomplete", 1),
            "duplicate_frame": (_metadata([0.0]), "invalid", 0),
            "mixed_missing": (_metadata([0.0]), "invalid", 0),
            "nonfinite_z": (_metadata([0.0]), "invalid", 0),
            "bool_index": (_metadata([0.0]), "invalid", 0),
            "conflicting_z": (_metadata([0.0]), "invalid", 0),
            "reordered_frames": (_metadata([0.0]), "invalid", 0),
            "infinite_diagnostics": (_metadata([0.0]), "invalid", 0),
        }
        cases["duplicate_frame"][0][8]["frame_index"] = 7
        cases["mixed_missing"][0][4] = "not JSON"
        cases["nonfinite_z"][0][4]["measured_z_um"] = float("nan")
        cases["bool_index"][0][4]["frame_index"] = True
        cases["conflicting_z"][0][4]["measured_z_um"] = 0.5
        cases["reordered_frames"][0][1]["frame_index"] = 2
        cases["reordered_frames"][0][2]["frame_index"] = 1
        cases["infinite_diagnostics"][0][4]["diagnostics"] = {"value": float("inf")}
        with TemporaryDirectory() as temporary:
            for name, (descriptions, status, complete) in cases.items():
                with self.subTest(name=name):
                    source = Path(temporary) / f"{name}.tif"
                    _write_tiff(source, descriptions)
                    result = audit_tiff(source)
                    self.assertEqual(result["status"], status)
                    self.assertEqual(result["complete_sim9_layers"], complete)

    def test_plane_gaps_and_mixed_tasks_are_invalid(self):
        with TemporaryDirectory() as temporary:
            for mutation in ("gap", "task"):
                with self.subTest(mutation=mutation):
                    metadata = _metadata([0.0, 0.1])
                    for page in metadata[9:]:
                        page["plane_index" if mutation == "gap" else "parent_task_id"] = 2 if mutation == "gap" else "other-task"
                    source = Path(temporary) / f"{mutation}.tif"
                    _write_tiff(source, metadata)
                    self.assertEqual(audit_tiff(source)["status"], "invalid")

    def test_shifted_and_nonuniform_scans_report_actual_grid_differences(self):
        with TemporaryDirectory() as temporary:
            paths = [Path(temporary) / f"scan-{index}.tif" for index in range(3)]
            for path, positions in zip(paths, ([9.9, 10.0, 10.1], [10.2, 10.1, 10.0], [9.9, 10.0, 10.2])):
                _write_tiff(path, _metadata(positions))
            report = audit_stacks(paths)
            pair = report["comparisons"][0]
            self.assertFalse(pair["same_requested_grid"])
            self.assertEqual(pair["matched_requested_layers"], 2)
            self.assertAlmostEqual(pair["coverage_midpoint_shift_um"], 0.1)
            self.assertFalse(report["stacks"][2]["requested"]["uniform_step"])
            self.assertIsNone(report["stacks"][2]["requested"]["step_um"])

    def test_submission_timestamps_and_optional_diagnostics_are_kept_without_timing_inference(self):
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / "diagnostics.tif"
            diagnostic = {"settle_ms": 50, "position_samples": [1.0, 1.0]}
            _write_tiff(source, _metadata([0.9, 1.0, 1.1], diagnostics=diagnostic))
            result = audit_tiff(source)
            for layer in result["layers"]:
                self.assertEqual(len(layer["submission_timestamps"]), 1)
                self.assertNotIn("exposure_timestamp", layer)
                self.assertNotIn("motion_duration_ms", layer)
                self.assertEqual(layer["optional_metadata_by_page"][0]["metadata"]["diagnostics"], diagnostic)
            self.assertIn("layer submission timestamp", result["timestamp_interpretation"])

    def test_explicit_anchor_and_declared_layer_count_are_checked(self):
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / "declared.tif"
            _write_tiff(source, _metadata([0.9, 1.0, 1.1], anchor_z_um=1.0, total_layers=3))
            result = audit_tiff(source)
            self.assertEqual(result["initial_anchor_source"], "explicit_page_metadata")
            self.assertEqual(result["initial_anchor_z_um"], 1.0)
            self.assertEqual(result["acquisition_completion"], "complete_by_metadata")
            _write_tiff(source, _metadata([0.9, 1.0], total_layers=3))
            result = audit_tiff(source)
            self.assertEqual(result["status"], "incomplete")
            self.assertEqual(result["acquisition_completion"], "incomplete_or_invalid")

    def test_cli_defaults_to_stdout_and_explicit_reports_do_not_overwrite(self):
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            source = directory / "source.tif"
            _write_tiff(source, _metadata([0.0, 0.1]))
            with mock.patch("sys.stdout", new_callable=io.StringIO) as stdout:
                exit_code = main([str(source)])
            self.assertEqual(exit_code, 0)
            self.assertIn("complete_SIM9_layers=2", stdout.getvalue())
            self.assertEqual(list(directory.iterdir()), [source])
            output_dir = directory / "reports"
            report = audit_stacks([source])
            paths = write_reports(report, output_dir)
            self.assertEqual(len(paths), 3)
            saved = json.loads(paths[0].read_text(encoding="utf-8"))
            self.assertEqual(saved["stacks"][0]["complete_sim9_layers"], 2)
            self.assertIn("readback_error_um", paths[1].read_text(encoding="utf-8-sig"))
            before = {path: path.read_bytes() for path in paths}
            with self.assertRaises(FileExistsError):
                write_reports(report, output_dir)
            self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_nested_task_anchor_is_read_and_conflicts_are_rejected(self):
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / "nested.tif"
            metadata = _metadata([9.9, 10.0, 10.1])
            for page in metadata:
                page["z_diagnostics"] = {"anchor_z_um": 10.0}
            _write_tiff(source, metadata)
            result = audit_tiff(source)
            self.assertEqual(result["initial_anchor_z_um"], 10.0)
            self.assertEqual(result["status"], "ok")
            metadata[0]["anchor_z_um"] = 10.2
            _write_tiff(source, metadata)
            result = audit_tiff(source)
            self.assertIsNone(result["initial_anchor_z_um"])
            self.assertEqual(result["status"], "invalid")
            metadata[0].pop("anchor_z_um")
            metadata[0]["z_diagnostics"] = {}
            _write_tiff(source, metadata)
            result = audit_tiff(source)
            self.assertIsNone(result["initial_anchor_z_um"])
            self.assertEqual(result["status"], "invalid")

    def test_unreadable_file_and_unknown_cli_return_distinct_results(self):
        with TemporaryDirectory() as temporary:
            source = Path(temporary) / "bad.tif"
            source.write_text("not a TIFF", encoding="utf-8")
            self.assertEqual(audit_tiff(source)["status"], "read_error")
            _write_tiff(source, [None])
            with mock.patch("sys.stdout", new_callable=io.StringIO):
                self.assertEqual(main([str(source)]), 2)
                self.assertEqual(main([str(source.with_name("missing.tif"))]), 1)


if __name__ == "__main__":
    unittest.main()
