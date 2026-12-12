from __future__ import annotations

import copy
import csv
import errno
import json
import os
import threading
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from sim_control.z_stability_test_io import ZStabilityTestSaveError, ZStabilityTestWriter


def _sample(target: float, offset_nm: float, elapsed_ms: float, interval_ms: float | None) -> dict:
    start = 2.0 + elapsed_ms / 1000.0
    return {
        "monotonic_s": start + 0.0002,
        "elapsed_ms": elapsed_ms + 0.2,
        "position_um": target + offset_nm / 1000.0,
        "position_error_um": offset_nm / 1000.0,
        "within_tolerance": abs(offset_nm) <= 10.0,
        "read_started_monotonic_s": start,
        "read_finished_monotonic_s": start + 0.0002,
        "read_duration_ms": 0.2,
        "actual_interval_ms": interval_ms,
        "error": None,
    }


def _record(index: int = 1, *, target: float = 10.1, from_z: float = 10.0) -> dict:
    settle = [_sample(target, offset, float(i), None if i == 0 else 1.0) for i, offset in enumerate((10.0, 0.0, -5.0))]
    observe = [_sample(target, offset, 10.0 + i, None if i == 0 else 1.0) for i, offset in enumerate((-10.0, 0.0, 5.0))]
    return {
        "record_kind": "step",
        "step_index": index,
        "requested_z_um": target,
        "from_z_um": from_z,
        "move_start_monotonic_s": 1.98,
        "move_complete_monotonic_s": 2.0,
        "move_ms": 20.0,
        "measured_z_um": observe[-1]["position_um"],
        "position_passed": True,
        "status": "complete",
        "error": None,
        "stability": {
            "status": "stable", "started_monotonic_s": 2.0, "finished_monotonic_s": 2.0102,
            "elapsed_ms": 10.2, "stable_for_ms": 10.0, "samples": settle,
            "settings": {"position_tolerance_um": 0.01, "stable_duration_ms": 10.0, "poll_interval_ms": 1.0},
        },
        "observation": {
            "status": "complete", "passed": True, "started_monotonic_s": 2.01,
            "finished_monotonic_s": 3.01, "duration_ms": 1000.0, "samples": observe,
        },
    }


def _trajectory_record(index: int = 1) -> dict:
    record = _record(index)
    move_start = record["move_start_monotonic_s"]
    gate_time = move_start + 0.0203
    profile = [(-1.0, -100.0, "pre_move"), (1.0, -80.0, "command_pending")]
    profile.extend((float(ms), 0.0, "command_pending") for ms in range(5, 16))
    profile.append((20.1, 0.0, "post_return"))
    profile.extend((ms, offset, "observation") for ms, offset in ((20.4, -10.0), (520.4, 0.0), (1020.4, 5.0)))
    samples = []
    previous_started = None
    for ms, offset, phase in profile:
        started = move_start + ms / 1000.0
        finished = started + 0.0002
        phase_started = {
            "pre_move": move_start - 0.001, "command_pending": move_start,
            "post_return": record["move_complete_monotonic_s"], "observation": gate_time,
        }[phase]
        sample = _sample(record["requested_z_um"], offset, 0.0, None)
        sample.update(
            phase=phase, position_dev=round(sample["position_um"] * 1000),
            monotonic_s=finished, read_started_monotonic_s=started, read_finished_monotonic_s=finished,
            elapsed_ms=(finished - phase_started) * 1000,
            since_move_start_ms=(finished - move_start) * 1000,
            actual_interval_ms=None if previous_started is None else (started - previous_started) * 1000,
        )
        samples.append(sample)
        previous_started = started
    record.update(
        trajectory={"samples": samples}, zero_requested_displacement=False,
        arrival_observation_limited=False, arrival_observation_note=None,
        timing_metrics={
            "first_in_tolerance_ms": 5.2, "settling_after_first_arrival_ms": 0.0,
            "confirmation_window_ms": 10.0, "post_return_wait_ms": 0.3, "ready_ms": 20.3,
        },
        events={
            "first_in_tolerance_monotonic_s": move_start + 0.0052,
            "stable_window_started_monotonic_s": move_start + 0.0052,
            "stable_criteria_met_monotonic_s": move_start + 0.0152,
            "gate_confirmed_monotonic_s": gate_time,
            "sdk_returned_monotonic_s": record["move_complete_monotonic_s"],
        },
    )
    record["stability"].update(
        samples=[copy.deepcopy(sample) for sample in samples if sample["phase"] == "post_return"],
        finished_monotonic_s=gate_time, elapsed_ms=0.3, stable_for_ms=15.1,
    )
    record["observation"].update(
        samples=[copy.deepcopy(sample) for sample in samples if sample["phase"] == "observation"],
        started_monotonic_s=gate_time, finished_monotonic_s=samples[-1]["monotonic_s"], duration_ms=1000.3,
    )
    return record


def _position_check_settings() -> dict:
    # Historical v3 policy remains readable after new runs remove this delay.
    return {
        "mode": "single_read_after_return", "position_tolerance_um": 0.01,
        "first_query_delay_ms": 0.5, "poll_interval_ms": 1.0,
        "timeout_ms": 2000.0, "timeout_action": "stop", "observation_enabled": False,
    }


def _position_check_record(index: int = 1) -> dict:
    record = _trajectory_record(index)
    move_start = record["move_start_monotonic_s"]
    profile = (
        (-1.0, -100.0, "pre_move", False),
        (5.0, 0.0, "command_pending", False),
        (20.2, 0.0, "post_return_guard", False),
        (20.6, 100.0, "post_return", True),
        (21.6, 0.0, "post_return", True),
    )
    samples = []
    previous_started = None
    for ms, offset, phase, eligible in profile:
        sample = _sample(record["requested_z_um"], offset, 0.0, None)
        started = move_start + ms / 1000.0
        finished = started + 0.0002
        sample.update(
            phase=phase, position_check_attempted=eligible, eligible_for_position_check=eligible,
            position_dev=round(sample["position_um"] * 1000),
            monotonic_s=finished, read_started_monotonic_s=started,
            read_finished_monotonic_s=finished,
            since_move_start_ms=(finished - move_start) * 1000,
            actual_interval_ms=None if previous_started is None else (started - previous_started) * 1000,
        )
        samples.append(sample)
        previous_started = started
    passed_at = samples[-1]["read_finished_monotonic_s"]
    record.update(
        measured_z_um=record["requested_z_um"], trajectory={"samples": samples},
        stability={"status": "not_measured", "passed": None, "samples": []},
        observation={"status": "not_measured", "passed": None, "samples": []},
        position_check={
            "status": "passed", "target_z_um": record["requested_z_um"],
            "final_z_um": record["requested_z_um"],
            "started_monotonic_s": record["move_complete_monotonic_s"],
            "finished_monotonic_s": passed_at, "elapsed_ms": 1.8,
            "settings": _position_check_settings(),
            "first_query_started_monotonic_s": samples[-2]["read_started_monotonic_s"],
            "first_query_finished_monotonic_s": samples[-2]["read_finished_monotonic_s"],
            "first_query_delay_ms": 0.6, "query_count": 2,
            "passed_query_index": 2, "passed_error_nm": 0.0,
            "samples": copy.deepcopy(samples[-2:]),
        },
        timing_metrics={
            "first_in_tolerance_ms": 5.2, "settling_after_first_arrival_ms": None,
            "confirmation_window_ms": None, "post_return_wait_ms": 1.8, "ready_ms": 21.8,
        },
        events={
            "first_in_tolerance_monotonic_s": move_start + 0.0052,
            "stable_window_started_monotonic_s": None, "stable_criteria_met_monotonic_s": None,
            "gate_confirmed_monotonic_s": passed_at,
            "sdk_returned_monotonic_s": record["move_complete_monotonic_s"],
            "check_not_before_monotonic_s": record["move_complete_monotonic_s"] + 0.0005,
        },
    )
    return record


def _read_csv(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def _wait_for(predicate, timeout_s: float = 2.0) -> None:
    deadline = time.monotonic() + timeout_s
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError("test condition did not become true")
        time.sleep(0.002)


def _replace_lock_error(source, target, winerror: int) -> PermissionError:
    """构造 Windows 上 os.replace 遇到文件被短暂占用时那种异常：带 winerror 和两个文件名（提示文字不影响测试）。"""
    error = PermissionError(errno.EACCES, "拒绝访问。", os.fspath(source), winerror, os.fspath(target))
    # 非 Windows 平台的构造函数不设 winerror，补上后各平台的测试含义一致
    error.winerror = winerror
    return error


class ZStabilityTestWriterTests(unittest.TestCase):
    def test_v3_single_read_report_has_check_metrics_and_no_measured_stability(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "v3"
            settings = _position_check_settings()
            metadata = {"task_id": "single-read", "effective_position_check": settings}
            writer = ZStabilityTestWriter(output, metadata)
            record = _position_check_record()
            writer.start()
            writer.submit_record(record)
            manifest = writer.finish({
                "status": "complete", "effective_position_check": settings,
                "effective_stability": {}, "requested_stability": {"position_tolerance_um": 0.05},
            })
            self.assertEqual(manifest["save_status"], "saved", manifest["error"])
            saved = json.loads((output / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["format_version"], 3)
            self.assertEqual(saved["effective_position_check"], settings)
            self.assertEqual(saved["effective_stability"], {})
            self.assertEqual(saved["result"]["requested_stability"]["position_tolerance_um"], 0.05)
            self.assertEqual(saved["timing_summary"]["metrics"]["confirmation_window_ms"], {"count": 0})
            self.assertEqual(saved["timing_summary"]["metrics"]["position_check_first_query_delay_ms"]["median"], 0.6)
            row = _read_csv(output / "steps.csv")[0]
            self.assertEqual(row["position_check_status"], "passed")
            self.assertEqual(row["position_check_query_count"], "2")
            self.assertEqual(row["position_check_passed_query_index"], "2")
            self.assertEqual(row["position_check_passed_error_nm"], "0.0")
            self.assertEqual(row["position_check_first_query_delay_ms"], "0.6")
            self.assertAlmostEqual(float(row["position_check_first_query_started_monotonic_s"]), 2.0006)
            self.assertAlmostEqual(float(row["position_check_first_query_finished_monotonic_s"]), 2.0008)
            self.assertAlmostEqual(float(row["check_not_before_monotonic_s"]), 2.0005)
            self.assertEqual(row["settle_status"], "not_measured")
            self.assertEqual(row["observation_status"], "not_measured")
            for name in (
                "settle_elapsed_ms", "settle_stable_for_ms", "settle_sample_count",
                "observation_sample_count", "observation_duration_ms", "observation_passed",
                "observation_peak_to_peak_nm", "observation_drift_nm", "observation_max_abs_error_nm",
                "settling_after_first_arrival_ms", "confirmation_window_ms", "stability_not_maintained",
                "stable_window_started_monotonic_s", "stable_criteria_met_monotonic_s",
            ):
                self.assertEqual(row[name], "", name)
            samples = _read_csv(output / "samples.csv")
            self.assertEqual(len(samples), 5)
            self.assertEqual([row["eligible_for_position_check"] for row in samples], ["False"] * 3 + ["True"] * 2)
            self.assertEqual([row["position_check_attempted"] for row in samples], ["False"] * 3 + ["True"] * 2)
            self.assertEqual(samples[2]["phase"], "post_return_guard")
            self.assertAlmostEqual(float(samples[2]["elapsed_ms"]), 0.4)
            self.assertEqual(json.loads((output / "records.jsonl").read_text(encoding="utf-8")), record)
            self.assertGreater((output / "error_curve.png").stat().st_size, 1000)

    def test_v3_post_return_background_is_preserved_without_becoming_a_check_attempt(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "post-return-background"
            writer = ZStabilityTestWriter(output, {"effective_position_check": _position_check_settings()})
            record = _position_check_record()
            background = copy.deepcopy(record["trajectory"]["samples"][2])
            background.update(
                phase="post_return", position_check_attempted=False, eligible_for_position_check=False,
                read_started_monotonic_s=2.00051, read_finished_monotonic_s=2.00056,
                monotonic_s=2.00056, read_duration_ms=0.05, since_move_start_ms=20.56,
                actual_interval_ms=0.31,
            )
            record["trajectory"]["samples"].insert(3, background)
            with mock.patch.object(writer, "_render_error_plot"):
                writer.start()
                writer.submit_record(record)
                manifest = writer.finish({"status": "complete"})
            self.assertEqual(manifest["save_status"], "saved", manifest["error"])
            samples = _read_csv(output / "samples.csv")
            self.assertEqual(len(samples), 6)
            post_return = [sample for sample in samples if sample["phase"] == "post_return"]
            self.assertEqual(len(post_return), 3)
            self.assertEqual([sample["position_check_attempted"] for sample in post_return], ["False", "True", "True"])
            self.assertEqual([sample["eligible_for_position_check"] for sample in post_return], ["False", "True", "True"])
            self.assertEqual(post_return[0]["within_tolerance"], "True")
            self.assertAlmostEqual(float(post_return[0]["elapsed_ms"]), 0.56)
            step = _read_csv(output / "steps.csv")[0]
            self.assertEqual(step["position_check_query_count"], "2")
            self.assertEqual(step["position_check_passed_query_index"], "2")
            self.assertAlmostEqual(float(step["position_check_first_query_started_monotonic_s"]), 2.0006)
            self.assertEqual(step["position_check_first_query_delay_ms"], "0.6")
            self.assertEqual(json.loads((output / "records.jsonl").read_text(encoding="utf-8")), record)

    def test_v3_failed_or_return_check_keeps_null_pass_metrics_and_full_samples(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "failed-return"
            writer = ZStabilityTestWriter(output, {})
            record = _position_check_record()
            record.update(record_kind="return", step_index=None, status="failed", position_passed=False)
            record["position_check"].update(status="timeout", passed_query_index=None, passed_error_nm=None)
            record["timing_metrics"].update(ready_ms=None, post_return_wait_ms=None)
            record["events"]["gate_confirmed_monotonic_s"] = None
            with mock.patch.object(writer, "_render_error_plot"):
                writer.start()
                writer.submit_record(record)
                writer.finish({"status": "failed", "return_outcome": {"succeeded": False}})
            row = _read_csv(output / "steps.csv")[0]
            self.assertEqual(row["record_kind"], "return")
            self.assertEqual(row["position_check_status"], "timeout")
            self.assertEqual(row["position_check_query_count"], "2")
            for name in ("position_check_passed_query_index", "position_check_passed_error_nm", "ready_ms", "post_return_wait_ms"):
                self.assertEqual(row[name], "", name)
            self.assertEqual(len(_read_csv(output / "samples.csv")), 5)

    def test_v3_detail_plot_has_guard_first_check_and_pass_without_observation(self) -> None:
        from matplotlib.figure import Figure
        from sim_control.z_stability_test_io import _step_row

        figure = Figure()
        axes = figure.subplots()
        record = _position_check_record()
        writer = ZStabilityTestWriter(Path("unused-test-output"), {"effective_position_check": _position_check_settings()})
        writer._plot_move_detail(axes, None, record, 100)
        vertical_times = [float(line.get_xdata()[0]) for line in axes.lines if len(line.get_xdata()) == 2 and line.get_xdata()[0] == line.get_xdata()[1]]
        for expected in (20.0, 5.2, 21.8, 20.5, 20.6):
            self.assertTrue(any(abs(stamp - expected) < 1e-8 for stamp in vertical_times), expected)
        self.assertEqual(len(axes.patches), 0)
        self.assertIn("single-read check", axes.get_title())
        self.assertTrue(any("not measured" in text.get_text() for text in axes.texts))
        figure.clear()
        time_axes, error_axes = figure.subplots(1, 2)
        writer._step_summaries = [_step_row(record, None)]
        writer._plot_step_summary(time_axes, error_axes)
        self.assertIn("single-read", error_axes.get_title())
        self.assertEqual(error_axes.get_legend_handles_labels()[1], ["Error at passing query"])
        self.assertEqual(error_axes.get_ylim(), (-11.5, 11.5))
        figure.clear()

    def test_v2_trajectory_is_written_once_with_raw_units_events_and_clock_provenance(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "v2"
            writer = ZStabilityTestWriter(output, {"task_id": "full-trajectory"})
            record = _trajectory_record()
            effective = {
                "position_tolerance_um": 0.01, "stability_band_um": 0.02,
                "stable_duration_ms": 10.0, "poll_interval_ms": 1.0, "timeout_ms": 2000.0,
            }
            injected_clock = {"name": "injected", "implementation": "deterministic fake", "resolution_s": None, "resolution_ms": None}
            sdk_metadata = {"device_unit": "counts", "position_unit": "um", "dev_to_um_coefficient": 0.001}
            writer.start()
            writer.submit_record(record)
            manifest = writer.finish({
                "status": "complete", "clock_metadata": injected_clock,
                "effective_stability": effective, "sdk_session_metadata": sdk_metadata,
            })
            self.assertEqual(manifest["save_status"], "saved", manifest["error"])
            samples = _read_csv(output / "samples.csv")
            self.assertEqual(len(samples), len(record["trajectory"]["samples"]))
            self.assertEqual(manifest["sample_rows_written"], len(samples))
            self.assertEqual({sample["phase"] for sample in samples}, {"pre_move", "command_pending", "post_return", "observation"})
            self.assertEqual([int(sample["sample_index"]) for sample in samples], list(range(1, len(samples) + 1)))
            self.assertEqual(samples[0]["position_dev"], "10000")
            self.assertAlmostEqual(float(samples[0]["since_move_start_ms"]), -0.8)
            self.assertAlmostEqual(float(samples[0]["read_started_since_move_start_ms"]), -1.0)
            self.assertAlmostEqual(float(samples[0]["read_finished_since_move_start_ms"]), -0.8)
            post_return = next(sample for sample in samples if sample["phase"] == "post_return")
            self.assertAlmostEqual(float(post_return["elapsed_ms"]), 0.3)
            self.assertAlmostEqual(float(post_return["since_move_start_ms"]), 20.3)
            row = _read_csv(output / "steps.csv")[0]
            for name, expected in record["timing_metrics"].items():
                self.assertAlmostEqual(float(row[name]), expected, msg=name)
            for name, expected in record["events"].items():
                self.assertAlmostEqual(float(row[name]), expected, msg=name)
            self.assertEqual(row["settle_sample_count"], "1")
            self.assertEqual(row["trajectory_sample_count"], str(len(samples)))
            self.assertEqual(row["zero_requested_displacement"], "False")
            self.assertEqual(row["stability_not_maintained"], "False")
            self.assertAlmostEqual(float(row["actual_interval_ms_max"]), 500.0)
            saved = json.loads((output / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["format_version"], 3)
            self.assertEqual(saved["measurement"]["clock"], injected_clock)
            self.assertIsNone(saved["measurement"]["clock"]["resolution_ms"])
            host = saved["measurement"]["host_perf_counter"]
            self.assertEqual(host["implementation"], time.get_clock_info("perf_counter").implementation)
            self.assertEqual(host["resolution_ms"], time.get_clock_info("perf_counter").resolution * 1000)
            self.assertEqual(saved["effective_stability"], effective)
            self.assertEqual(saved["sdk_session_metadata"], sdk_metadata)
            self.assertEqual(saved["timing_summary"]["metrics"]["ready_ms"]["median"], 20.3)
            self.assertEqual(json.loads((output / "records.jsonl").read_text(encoding="utf-8")), record)
            self.assertTrue((output / "error_curve.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

    def test_zero_displacement_is_preserved_but_excluded_from_timing_statistics(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "summary"
            writer = ZStabilityTestWriter(output, {})
            zero = _trajectory_record(2)
            zero.update(zero_requested_displacement=True, arrival_observation_limited=True,
                        arrival_observation_note="First query was already in tolerance", move_ms=999.0)
            zero["timing_metrics"]["ready_ms"] = 999.0
            zero["from_z_um"] = zero["requested_z_um"]
            returned = _trajectory_record(3)
            returned.update(record_kind="return", step_index=None, move_ms=40.0)
            with mock.patch.object(writer, "_render_error_plot"):
                writer.start()
                for record in (_trajectory_record(), zero, returned, _record(4)):
                    writer.submit_record(record)
                writer.finish({"status": "complete"})
            saved = json.loads((output / "run.json").read_text(encoding="utf-8"))
            summary = saved["timing_summary"]
            self.assertEqual(summary["eligible_records"], 2)
            self.assertEqual(summary["excluded_zero_displacement_records"], 1)
            self.assertEqual(summary["unclassified_records"], 1)
            self.assertEqual(summary["metrics"]["move_ms"]["median"], 30.0)
            self.assertEqual(summary["metrics"]["move_ms"]["max"], 40.0)
            self.assertEqual(summary["metrics"]["move_ms"]["p95"], 39.0)
            self.assertEqual(saved["measurement"]["clock"]["name"], "unknown")
            self.assertIsNone(saved["measurement"]["clock"]["resolution_ms"])
            rows = _read_csv(output / "steps.csv")
            self.assertEqual(len(rows), 4)
            self.assertEqual(rows[1]["zero_requested_displacement"], "True")
            self.assertEqual(rows[1]["arrival_observation_limited"], "True")
            self.assertEqual(rows[1]["arrival_observation_note"], "First query was already in tolerance")

    def test_malformed_trajectory_is_rejected_and_empty_stream_does_not_reuse_legacy_samples(self) -> None:
        for trajectory in (None, {"samples": [None]}, {"samples": [{"phase": "unknown"}]}):
            with self.subTest(trajectory=trajectory), TemporaryDirectory() as temporary:
                writer = ZStabilityTestWriter(Path(temporary) / "invalid", {})
                with mock.patch.object(writer, "_render_error_plot"):
                    writer.start()
                    record = _record()
                    record["trajectory"] = trajectory
                    with self.assertRaisesRegex(ZStabilityTestSaveError, "invalid position-test record"):
                        writer.submit_record(record)
                    self.assertEqual(writer.finish({"status": "failed"})["save_status"], "failed")
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "empty-stream"
            writer = ZStabilityTestWriter(output, {})
            record = _record()
            record["trajectory"] = {"samples": []}
            with mock.patch.object(writer, "_render_error_plot"):
                writer.start()
                writer.submit_record(record)
                manifest = writer.finish({"status": "cancelled"})
            self.assertEqual(manifest["sample_rows_written"], 0)
            self.assertEqual(_read_csv(output / "samples.csv"), [])

    def test_detail_plot_preserves_negative_times_and_marks_in_motion_arrival_and_gate(self) -> None:
        from matplotlib.figure import Figure

        figure = Figure()
        early_axes, observation_axes = figure.subplots(1, 2)
        writer = ZStabilityTestWriter(Path("unused-test-output"), {})
        record = _trajectory_record()
        writer._plot_move_detail(early_axes, observation_axes, record, 1000)
        self.assertLess(early_axes.get_xlim()[0], 0)
        self.assertLess(min(early_axes.lines[0].get_xdata()), 0)
        event_times = {
            round(float(line.get_xdata()[0]), 3)
            for line in early_axes.lines
            if len(line.get_xdata()) == 2 and line.get_xdata()[0] == line.get_xdata()[1]
        }
        self.assertTrue({5.2, 20.0, 20.3}.issubset(event_times))
        self.assertEqual(len(early_axes.patches), 2)
        self.assertAlmostEqual(observation_axes.get_xlim()[0], 19.8)
        figure.clear()

    def test_large_scan_detail_selection_covers_first_slowest_failure_and_return(self) -> None:
        from sim_control.z_stability_test_io import _detail_indices

        rows = [{"record_kind": "step", "ready_ms": 20.0, "position_passed": True} for _ in range(61)]
        rows[17]["ready_ms"] = 100.0
        rows[29]["position_passed"] = False
        rows.append({"record_kind": "return", "ready_ms": 30.0, "position_passed": True})
        self.assertEqual(_detail_indices(rows), [0, 17, 29, 61])

    def test_real_core_contract_writes_center_down_grid_and_return_without_images(self) -> None:
        from dataclasses import asdict

        from sim_control.z_scan_stability_test import run_z_scan_stability_test
        from tests import test_z_scan_stability_test as core_fakes

        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "integrated"
            class TickingClock(core_fakes._Clock):
                def __call__(self):
                    # Model nonzero software overhead independently of the
                    # configured delay; reports must preserve actual timing.
                    self.ns += 100
                    return super().__call__()
            timer = TickingClock()
            stage = core_fakes._Stage(timer)
            config = core_fakes._config(direction="center_down", return_to_initial_z=True)
            writer = ZStabilityTestWriter(output, {"task_id": "integrated", "z_scan": asdict(config)})
            with mock.patch.object(writer, "_render_error_plot"):
                writer.start()
                result = run_z_scan_stability_test(
                    stage, config, task_id="integrated", clock=timer, sleep=timer.sleep,
                    on_record=writer.submit_record, check_health=writer.check_health,
                )
                manifest = writer.finish(result.as_dict())
            self.assertEqual(result.status, "complete", result.error)
            self.assertEqual(result.completed_steps, 3)
            self.assertEqual(manifest["save_status"], "saved", manifest["error"])
            self.assertEqual(manifest["records_written"], 4)
            saved = json.loads((output / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["format_version"], 3)
            self.assertEqual(saved["result"]["anchor_z_um"], 10.0)
            self.assertEqual(saved["result"]["target_positions_um"], [10.1, 10.0, 9.9])
            self.assertTrue(saved["result"]["return_outcome"]["succeeded"])
            steps = _read_csv(output / "steps.csv")
            self.assertEqual([row["record_kind"] for row in steps], ["step", "step", "step", "return"])
            self.assertTrue(all(row["position_passed"] == "True" for row in steps))
            self.assertTrue(all(row["settle_status"] == "not_measured" for row in steps))
            self.assertTrue(all(row["settle_sample_count"] == "" for row in steps))
            self.assertTrue(all(int(row["position_check_query_count"]) == 1 for row in steps))
            samples = _read_csv(output / "samples.csv")
            self.assertTrue(all(row["within_tolerance"] == "True" for row in samples if row["phase"] in ("post_return", "observation")))
            self.assertEqual(sum(row["phase"] == "pre_move" for row in samples), 4)
            self.assertEqual(saved["measurement"]["clock"]["name"], "injected")
            self.assertIsNone(saved["measurement"]["clock"]["resolution_ms"])
            self.assertEqual(saved["effective_stability"], {})
            self.assertEqual(saved["effective_position_check"], _position_check_settings() | {"first_query_delay_ms": 0.0})
            for row in steps:
                actual_delay = float(row["position_check_first_query_delay_ms"])
                self.assertGreater(actual_delay, 0.0)
                self.assertAlmostEqual(actual_delay, (
                    float(row["position_check_first_query_started_monotonic_s"])
                    - float(row["move_complete_monotonic_s"])
                ) * 1000.0)
                self.assertEqual(row["check_not_before_monotonic_s"], row["move_complete_monotonic_s"])
            records = [json.loads(line) for line in (output / "records.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertTrue(all(record["position_check"]["settings"]["first_query_delay_ms"] == 0.0 for record in records))
            self.assertTrue(all(record["position_check"]["first_query_delay_ms"] > 0.0 for record in records))
            self.assertEqual(stage.moves, [10.1, 10.0, 9.9, 10.0])

    def test_report_preserves_samples_metrics_order_return_and_failed_run(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "report"
            metadata = {"task_id": "report-task", "z_scan": {"stability": {"position_tolerance_um": 0.01}}}
            writer = ZStabilityTestWriter(output, metadata)
            writer.start()
            first = _record()
            second = _record(2, target=10.0, from_z=first["measured_z_um"])
            second["position_passed"] = False
            second["status"] = "position_failed"
            second["observation"]["passed"] = False
            second["observation"]["samples"][1] = _sample(10.0, 20.0, 11.0, 1.0)
            returned = _record(3, target=10.0, from_z=second["measured_z_um"])
            returned.update(record_kind="return", step_index=None, status="failed", position_passed=False, error="SDK read failed")
            returned["stability"].update(status="readback_failed", samples=[{
                "monotonic_s": 3.0, "elapsed_ms": 1.0, "position_um": None,
                "read_started_monotonic_s": 2.999, "read_finished_monotonic_s": 3.0,
                "read_duration_ms": 1.0, "actual_interval_ms": None, "error": "SDK read failed",
            }])
            returned["observation"] = {"status": "failed", "passed": False, "samples": []}
            for record in (first, second, returned):
                writer.submit_record(record)
            manifest = writer.finish({"status": "complete", "anchor_z_um": 10.0, "failed_steps": 1, "return_outcome": {"status": "failed"}})

            self.assertEqual(manifest["save_status"], "saved", manifest["error"])
            self.assertTrue(manifest["writer_finished"])
            self.assertEqual(manifest["records_written"], 3)
            self.assertEqual(manifest["sample_rows_written"], 13)
            self.assertEqual({Path(path).name for path in manifest["files"]}, {"run.json", "records.jsonl", "steps.csv", "samples.csv", "error_curve.png"})
            self.assertTrue((output / "error_curve.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
            saved = json.loads((output / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["run_metadata"], metadata)
            self.assertEqual(saved["measurement"]["label"], "SDK Z 位置回读")
            self.assertEqual(saved["result"]["return_outcome"]["status"], "failed")
            self.assertEqual(saved["save_status"], "saved")
            raw = [json.loads(line) for line in (output / "records.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(raw, [first, second, returned])
            steps = _read_csv(output / "steps.csv")
            self.assertEqual([row["record_kind"] for row in steps], ["step", "step", "return"])
            self.assertEqual([row["step_index"] for row in steps], ["1", "2", ""])
            self.assertAlmostEqual(float(steps[0]["requested_step_um"]), 0.1)
            self.assertAlmostEqual(float(steps[1]["requested_step_um"]), -0.1)
            self.assertAlmostEqual(float(steps[0]["readback_step_um"]), 0.105)
            self.assertAlmostEqual(float(steps[0]["observation_peak_to_peak_nm"]), 15.0)
            self.assertAlmostEqual(float(steps[0]["observation_drift_nm"]), 15.0)
            self.assertEqual(steps[1]["observation_passed"], "False")
            self.assertEqual(steps[2]["settle_status"], "readback_failed")
            samples = _read_csv(output / "samples.csv")
            self.assertEqual(samples[0]["actual_interval_ms"], "")
            self.assertEqual(samples[1]["actual_interval_ms"], "1.0")
            self.assertEqual(samples[0]["error_nm"], "10.0")
            self.assertEqual(samples[-1]["position_um"], "")
            self.assertEqual(samples[-1]["readback_error"], "SDK read failed")

    def test_start_exclusively_rejects_existing_directory_without_changing_files(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "existing"
            output.mkdir()
            sentinel = output / "run.json"
            sentinel.write_bytes(b"existing user report")
            writer = ZStabilityTestWriter(output, {})
            with self.assertRaisesRegex(ZStabilityTestSaveError, "initialization failed"):
                writer.start()
            manifest = writer.finish({"status": "failed"})
            self.assertEqual(manifest["save_status"], "failed")
            self.assertEqual(manifest["files"], [])
            self.assertEqual(sentinel.read_bytes(), b"existing user report")
            self.assertEqual(sorted(path.name for path in output.iterdir()), ["run.json"])

    def test_initialization_waits_for_disk_setup_and_all_io_stays_on_writer_thread(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "report"
            io_threads: list[int] = []
            path_open, path_mkdir = Path.open, Path.mkdir

            def checked_open(path, *args, **kwargs):
                io_threads.append(threading.get_ident())
                return path_open(path, *args, **kwargs)

            def checked_mkdir(path, *args, **kwargs):
                io_threads.append(threading.get_ident())
                return path_mkdir(path, *args, **kwargs)

            # 覆盖 run.json 碰上占用时会 sleep 重试，也必须只发生在写线程里
            replace_threads: list[int] = []
            real_replace = os.replace

            def checked_replace(source, target):
                replace_threads.append(threading.get_ident())
                return real_replace(source, target)

            writer = ZStabilityTestWriter(output, {})
            with (
                mock.patch.object(Path, "open", checked_open),
                mock.patch.object(Path, "mkdir", checked_mkdir),
                mock.patch.object(os, "replace", checked_replace),
                mock.patch.object(writer, "_render_error_plot") as render,
            ):
                writer.start()
                writer.submit_record(_record())
                manifest = writer.finish({"status": "cancelled"})
            render.assert_called_once()
            self.assertEqual(manifest["save_status"], "saved", manifest["error"])
            self.assertTrue(io_threads)
            self.assertTrue(replace_threads)
            self.assertEqual(set(io_threads + replace_threads), {writer.writer_thread_ident})
            self.assertNotEqual(writer.writer_thread_ident, threading.get_ident())
            self.assertEqual(json.loads((output / "run.json").read_text(encoding="utf-8"))["result"]["status"], "cancelled")

    def test_record_is_deep_copied_before_async_write_and_flushed_before_finish(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "report"
            writer = ZStabilityTestWriter(output, {})
            entered, release = threading.Event(), threading.Event()
            write_record = writer._write_record

            def delayed(record):
                entered.set()
                self.assertTrue(release.wait(2.0))
                write_record(record)

            with mock.patch.object(writer, "_write_record", delayed), mock.patch.object(writer, "_render_error_plot"):
                writer.start()
                record = _record()
                writer.submit_record(record)
                self.assertTrue(entered.wait(1.0))
                record["requested_z_um"] = 500.0
                record["stability"]["samples"][0]["position_um"] = 500.0
                release.set()
                _wait_for(lambda: writer.check_health()["records_written"] == 1)
                raw = json.loads((output / "records.jsonl").read_text(encoding="utf-8"))
                self.assertEqual(raw["requested_z_um"], 10.1)
                self.assertAlmostEqual(raw["stability"]["samples"][0]["position_um"], 10.11)
                self.assertEqual(len(_read_csv(output / "samples.csv")), 6)
                self.assertEqual(writer.finish({"status": "complete"})["save_status"], "saved")

    def test_full_queue_has_finite_wait_and_retains_accepted_records(self) -> None:
        with TemporaryDirectory() as temporary:
            writer = ZStabilityTestWriter(Path(temporary) / "report", {}, max_queue_size=1, enqueue_timeout_s=0.04, enqueue_poll_s=0.005)
            entered, release = threading.Event(), threading.Event()
            original = writer._write_record

            def delayed(record):
                entered.set()
                self.assertTrue(release.wait(2.0))
                original(record)

            with mock.patch.object(writer, "_write_record", delayed), mock.patch.object(writer, "_render_error_plot"):
                writer.start()
                writer.submit_record(_record())
                self.assertTrue(entered.wait(1.0))
                writer.submit_record(_record(2))
                started = time.monotonic()
                with self.assertRaisesRegex(ZStabilityTestSaveError, "queue remained full"):
                    writer.submit_record(_record(3))
                self.assertLess(time.monotonic() - started, 0.5)
                release.set()
                manifest = writer.finish({"status": "failed", "error": "save queue timed out"})
            self.assertEqual(writer.queue_maxsize, 1)
            self.assertEqual(manifest["save_status"], "failed")
            self.assertEqual(manifest["records_submitted"], 2)
            self.assertEqual(manifest["records_written"], 2)

    def test_background_write_failure_is_immediately_visible_and_not_saved_success(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "report"
            writer = ZStabilityTestWriter(output, {})
            with mock.patch.object(writer, "_render_error_plot"):
                writer.start()
                with mock.patch.object(writer, "_write_record", side_effect=OSError("synthetic disk full")):
                    writer.submit_record(_record())
                    _wait_for(lambda: bool(writer._errors))
                    started = time.monotonic()
                    with self.assertRaisesRegex(ZStabilityTestSaveError, "synthetic disk full"):
                        writer.check_health()
                    self.assertLess(time.monotonic() - started, 0.1)
                    with self.assertRaises(ZStabilityTestSaveError):
                        writer.submit_record(_record(2))
                manifest = writer.finish({"status": "failed", "error": "saving failed"})
            self.assertEqual(manifest["save_status"], "failed")
            self.assertEqual(manifest["records_written"], 0)
            self.assertEqual(manifest["pending_records"], 1)
            saved = json.loads((output / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["save_status"], "failed")
            self.assertIn("synthetic disk full", saved["error"])

    def test_transient_windows_lock_on_run_json_is_retried_and_report_is_saved(self) -> None:
        # 2026-12 偶发失败：后台程序还开着上一版 run.json 时覆盖它，报 WinError 5；
        # 源文件被占用时是 WinError 32。短暂占用应重试成功，报告照常 saved。
        real_replace = os.replace
        for winerror in (5, 32):
            with self.subTest(winerror=winerror), TemporaryDirectory() as temporary:
                output = Path(temporary) / "report"
                writer = ZStabilityTestWriter(output, {})
                injected: list[str] = []
                pending = 2  # 每一版 run.json 先注入两次占用

                def flaky_replace(source, target):
                    nonlocal pending
                    if Path(target).parent != output:
                        return real_replace(source, target)
                    if pending:
                        pending -= 1
                        injected.append(Path(target).name)
                        raise _replace_lock_error(source, target, winerror)
                    # 真的碰上占用时照常抛出、由被测代码接着重试；替换成功后，下一版再注入两次。
                    # 只数注入的次数，真实占用多出来的尝试不影响断言。
                    real_replace(source, target)
                    pending = 2
                    return None

                with mock.patch.object(writer, "_render_error_plot"), mock.patch.object(os, "replace", flaky_replace):
                    writer.start()
                    writer.submit_record(_record())
                    manifest = writer.finish({"status": "complete"})
                self.assertEqual(manifest["save_status"], "saved", manifest["error"])
                # 初始化、写一条记录、收尾各替换一次 run.json，每次都先被占用两次
                self.assertEqual(injected, ["run.json"] * 6)
                saved = json.loads((output / "run.json").read_text(encoding="utf-8"))
                self.assertEqual(saved["save_status"], "saved")
                self.assertEqual(saved["records_written"], 1)
                self.assertFalse((output / ".run.json.tmp").exists())

    def test_persistent_or_non_transient_replace_error_still_fails_report(self) -> None:
        # 重试只吸收短暂占用：持续占用用完重试后仍报失败，并在报错里注明重试过；WinError 5 还可能是
        # 文件只读或没有写权限，报错不能一概说成被占用。没有 winerror 的权限错误（非 Windows 平台的情形）
        # 和磁盘满一次就报失败。
        real_replace = os.replace
        retry_delays = (0.0, 0.0, 0.0)
        retried = len(retry_delays) + 1
        # （子用例名，造异常，每次写 run.json 的尝试次数，报错里应有的说明；None 表示不该提“已重试”）
        cases = (
            (
                "persistent lock on target",
                lambda source, target: _replace_lock_error(source, target, 5),
                retried,
                "已重试 3 次、等了约 0.0 s，仍被拒绝访问：可能仍被别的程序占用，也可能是文件只读或没有写权限",
            ),
            (
                "persistent lock on source",
                lambda source, target: _replace_lock_error(source, target, 32),
                retried,
                "已重试 3 次、等了约 0.0 s，仍被别的程序占用",
            ),
            ("permission error without winerror", lambda source, target: PermissionError(errno.EACCES, "权限不足"), 1, None),
            ("disk full", lambda source, target: OSError(errno.ENOSPC, "磁盘已满"), 1, None),
        )
        for name, make_error, attempts_per_write, note in cases:
            with self.subTest(name), TemporaryDirectory() as temporary:
                output = Path(temporary) / "report"
                writer = ZStabilityTestWriter(output, {})
                initialized = False
                attempts: list[str] = []

                def failing_replace(source, target):
                    nonlocal initialized
                    if Path(target).parent != output:
                        return real_replace(source, target)
                    if not initialized:
                        # 初始化那次照常替换，让 start() 成功；真的碰上占用时由被测代码按正常间隔重试
                        real_replace(source, target)
                        initialized = True
                        return None
                    attempts.append(Path(target).name)
                    raise make_error(source, target)

                with mock.patch.object(writer, "_render_error_plot"), mock.patch.object(os, "replace", failing_replace):
                    writer.start()
                    # 初始化之后才把重试间隔换成 0，用例不必真等约 1 s
                    with mock.patch("sim_control.z_stability_test_io._REPLACE_RETRY_DELAYS_S", retry_delays):
                        writer.submit_record(_record())
                        manifest = writer.finish({"status": "complete"})
                self.assertEqual(manifest["save_status"], "failed")
                self.assertTrue(manifest["writer_finished"])
                self.assertIn("saving position-test record failed", manifest["error"])
                self.assertIn("saving final position-test summary failed", manifest["error"])
                if note is None:
                    self.assertNotIn("已重试", manifest["error"])
                else:
                    self.assertIn(note, manifest["error"])
                # 记录那次和收尾那次各自的尝试次数：持续占用用完重试，其他错误不重试
                self.assertEqual(attempts, ["run.json"] * (2 * attempts_per_write))
                self.assertEqual(manifest["records_written"], 1)
                self.assertEqual(len(_read_csv(output / "samples.csv")), 6)

    def test_plot_failure_preserves_completed_csv_but_marks_report_failed(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "report"
            writer = ZStabilityTestWriter(output, {})
            with mock.patch.object(writer, "_render_error_plot", side_effect=OSError("synthetic PNG failure")):
                writer.start()
                writer.submit_record(_record())
                manifest = writer.finish({"status": "complete"})
            self.assertEqual(manifest["save_status"], "failed")
            self.assertEqual(manifest["records_written"], 1)
            self.assertEqual(len(_read_csv(output / "samples.csv")), 6)
            self.assertIn("PNG failure", manifest["error"])
            self.assertEqual(json.loads((output / "run.json").read_text(encoding="utf-8"))["result"]["status"], "complete")

    def test_finish_timeout_remains_failed_after_writer_later_finishes(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "report"
            # finish 超时要长于写线程走到收尾画图的时间：2026-12 实测负载下这段可达 74 ms，
            # 原来的 30 ms 会让下面 entered 的断言偶发失败；0.5 s 仍远短于画图里等 release 的 2 s。
            writer = ZStabilityTestWriter(output, {}, finish_timeout_s=0.5, enqueue_poll_s=0.005)
            entered, release = threading.Event(), threading.Event()

            def delayed_plot():
                entered.set()
                self.assertTrue(release.wait(2.0))

            with mock.patch.object(writer, "_render_error_plot", delayed_plot):
                writer.start()
                writer.submit_record(_record())
                manifest = writer.finish({"status": "cancelled"})
                self.assertTrue(entered.is_set())
                self.assertEqual(manifest["save_status"], "failed")
                self.assertFalse(manifest["writer_finished"])
                self.assertIn("finalization timed out", manifest["error"])
                with self.assertRaises(ZStabilityTestSaveError):
                    writer.submit_record(_record(2))
                release.set()
                self.assertTrue(writer._finished.wait(2.0))
            final = writer.finish({"status": "complete"})
            self.assertEqual(final["save_status"], "failed")
            self.assertTrue(final["writer_finished"])
            self.assertEqual(json.loads((output / "run.json").read_text(encoding="utf-8"))["result"]["status"], "cancelled")

    def test_start_timeout_prevents_success_and_finishes_when_io_returns(self) -> None:
        with TemporaryDirectory() as temporary:
            writer = ZStabilityTestWriter(Path(temporary) / "report", {}, start_timeout_s=0.02, enqueue_poll_s=0.002)
            entered, release = threading.Event(), threading.Event()
            initialize = writer._initialize

            def delayed_initialize():
                entered.set()
                self.assertTrue(release.wait(2.0))
                initialize()

            with mock.patch.object(writer, "_initialize", delayed_initialize), mock.patch.object(writer, "_render_error_plot"):
                with self.assertRaisesRegex(ZStabilityTestSaveError, "initialization timed out"):
                    writer.start()
                self.assertTrue(entered.is_set())
                release.set()
                manifest = writer.finish({"status": "failed"})
            self.assertEqual(manifest["save_status"], "failed")
            self.assertTrue(manifest["writer_finished"])

    def test_nonfinite_record_is_rejected_without_overwriting_prior_record(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "report"
            writer = ZStabilityTestWriter(output, {})
            with mock.patch.object(writer, "_render_error_plot"):
                writer.start()
                writer.submit_record(_record())
                invalid = _record(2)
                invalid["observation"]["samples"][0]["position_um"] = float("nan")
                with self.assertRaisesRegex(ZStabilityTestSaveError, "invalid position-test record"):
                    writer.submit_record(invalid)
                manifest = writer.finish({"status": "failed"})
            self.assertEqual(manifest["save_status"], "failed")
            self.assertEqual(manifest["records_submitted"], 1)
            self.assertEqual(len((output / "records.jsonl").read_text(encoding="utf-8").splitlines()), 1)

    def test_empty_cancelled_report_has_headers_and_usable_plot(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "empty"
            writer = ZStabilityTestWriter(output, {"z_scan": {"stability": {"position_tolerance_um": 0.01}}})
            writer.start()
            manifest = writer.finish({"status": "cancelled", "completed_steps": 0})
            self.assertEqual(manifest["save_status"], "saved", manifest["error"])
            self.assertEqual(manifest["sample_rows_written"], 0)
            self.assertEqual(_read_csv(output / "steps.csv"), [])
            self.assertEqual(_read_csv(output / "samples.csv"), [])
            self.assertGreater((output / "error_curve.png").stat().st_size, 1000)

    def test_cancelled_partial_observation_is_not_reported_as_passed(self) -> None:
        with TemporaryDirectory() as temporary:
            output = Path(temporary) / "report"
            writer = ZStabilityTestWriter(output, {})
            record = _record()
            record.update(status="cancelled", position_passed=False)
            record["observation"].update(status="cancelled", passed=False, duration_ms=12.0)
            with mock.patch.object(writer, "_render_error_plot"):
                writer.start()
                writer.submit_record(record)
                writer.finish({"status": "cancelled"})
            step = _read_csv(output / "steps.csv")[0]
            self.assertEqual(step["observation_passed"], "False")
            self.assertEqual(step["observation_duration_ms"], "12.0")


if __name__ == "__main__":
    unittest.main()
