"""Deterministic stage-only stability tests; no vendor, light or image calls."""

from __future__ import annotations

import json
import threading
import time
import unittest
from contextlib import contextmanager
from dataclasses import replace
from unittest.mock import patch

from sim_control.models import ZScanConfig
from sim_control.z_scan_stability_test import run_z_scan_stability_test
from sim_control.z_stability import ZStabilitySettings


class _Clock:
    def __init__(self):
        self.ns = 0

    def __call__(self):
        return 1000.0 + self.ns / 1_000_000_000

    def sleep(self, seconds):
        self.ns += round(seconds * 1_000_000_000)


class _Stage:
    def __init__(self, clock, *, initial=10.0, read_hook=None, move_hook=None):
        self.clock = clock
        self.is_connected = True
        self.initial = initial
        self.target = initial
        self.moves = []
        self.reads = []
        self.reads_in_move = 0
        self.read_hook = read_hook
        self.move_hook = move_hook
        self.ranges = (-100.0, 100.0)
        self.metadata = {"backend": "test", "conversion": {"um_per_device_unit": 0.01}}

    @contextmanager
    def z_stability_test_session(self):
        yield self

    def prepare_targets_um(self, targets):
        self.prepared_targets = list(targets)

    def read_position_sample(self):
        position = self.get_position_um()
        return {"position_um": position, "position_dev": None}

    def connect(self):
        self.is_connected = True

    def get_z_ranges_um(self):
        return self.ranges

    def get_position_um(self):
        self.reads.append(self.clock())
        if not self.moves:
            return self.initial
        self.reads_in_move += 1
        if self.read_hook is not None:
            return self.read_hook(self)
        return self.target

    def move_z_um(self, target):
        self.moves.append(target)
        self.target = target
        self.reads_in_move = 0
        self.clock.sleep(0.002)
        if self.move_hook is not None:
            self.move_hook(self)

    def arm(self, *args, **kwargs):
        raise AssertionError("Position test must never arm a camera.")

    def run_sequence(self, *args, **kwargs):
        raise AssertionError("Position test must never run DAQ output.")

    def activate(self, *args, **kwargs):
        raise AssertionError("Position test must never activate SLM.")


def _config(**kwargs):
    values = {"num_steps": 2, "step_um": 0.1, "test_observation_ms": 5.0}
    values.update(kwargs)
    return replace(ZScanConfig(), **values)


class _ConcurrentStage:
    """A synchronous mover that can only finish if another thread reads it."""

    is_connected = True

    def __init__(self, *, automatic_release=True, post_return_excursion=False, read_error=False):
        self.target = 10.0
        self.moves = []
        self.moving = False
        self.pending_reads = 0
        self.post_reads = 0
        self.automatic_release = automatic_release
        self.post_return_excursion = post_return_excursion
        self.read_error = read_error
        self.release = threading.Event()
        self.started = threading.Event()
        self.read_failed = threading.Event()
        self.actions = []
        self.read_threads = set()
        self.owner_thread = None
        self.session_closed = False
        self.metadata = {"backend": "concurrent-test"}

    @contextmanager
    def z_stability_test_session(self):
        self.owner_thread = threading.get_ident()
        try:
            yield self
        finally:
            assert not self.moving
            self.actions.append("session_exit")
            self.session_closed = True

    def prepare_targets_um(self, targets):
        self.prepared = list(targets)

    def get_position_um(self):
        return self.target

    def get_z_ranges_um(self):
        return 0.0, 100.0

    def read_position_sample(self):
        self.read_threads.add(threading.get_ident())
        if self.moving:
            self.pending_reads += 1
            if self.read_error and len(self.moves) == 1 and self.pending_reads == 3:
                self.read_failed.set()
                raise RuntimeError("in-flight SDK read failed")
            if self.automatic_release and self.pending_reads >= 18:
                self.release.set()
            position = self.target + (0.02 if self.pending_reads <= 3 else 0.0)
        else:
            self.post_reads += 1
            position = self.target + (0.02 if self.post_return_excursion and self.moves and self.post_reads == 1 else 0.0)
        return {"position_um": position, "position_dev": round(position * 1000.0)}

    def move_z_um(self, target):
        assert threading.get_ident() == self.owner_thread
        assert not self.moving
        self.moves.append(target)
        self.actions.append(f"move_{len(self.moves)}_start")
        self.target = target
        self.pending_reads = self.post_reads = 0
        self.moving = True
        self.started.set()
        if self.automatic_release:
            self.release.clear()
        if not self.release.wait(3.0):
            self.moving = False
            raise RuntimeError("test mover timed out waiting for concurrent readback")
        self.moving = False
        self.actions.append(f"move_{len(self.moves)}_return")


class ZScanStabilityTestTests(unittest.TestCase):
    def _run(self, *, stage=None, timer=None, config=None, **kwargs):
        timer = timer or _Clock()
        stage = stage or _Stage(timer)
        records = []
        kwargs.setdefault("on_record", records.append)
        result = run_z_scan_stability_test(
            stage, config or _config(), clock=timer, sleep=timer.sleep, **kwargs
        )
        json.dumps(result.as_dict(), allow_nan=False)
        json.dumps(records, allow_nan=False)
        return result, stage, records

    def test_first_read_after_return_has_no_intentional_delay_and_advances(self):
        result, stage, records = self._run()
        self.assertEqual(result.status, "complete", result.error)
        self.assertEqual(result.completed_steps, 3)
        self.assertEqual(result.failed_steps, 0)
        self.assertTrue(result.return_outcome["succeeded"])
        self.assertEqual(stage.moves, [10.0, 10.1, 10.2, 10.0])
        for record in records:
            check = record["position_check"]
            self.assertEqual(check["status"], "passed")
            self.assertEqual(check["query_count"], 1)
            self.assertEqual(check["passed_query_index"], 1)
            self.assertAlmostEqual(check["first_query_delay_ms"], 0.0, places=5)
            self.assertEqual(check["first_query_started_monotonic_s"], record["move_complete_monotonic_s"])
            self.assertTrue(record["position_passed"])
            self.assertEqual(record["stability"], {"status": "not_measured", "passed": None, "samples": []})
            self.assertEqual(record["observation"], {"status": "not_measured", "passed": None, "samples": []})
            self.assertIsNone(record["timing_metrics"]["confirmation_window_ms"])
            self.assertAlmostEqual(record["move_ms"], 2.0, places=5)
            self.assertAlmostEqual(record["timing_metrics"]["ready_ms"], 2.0, places=5)
        self.assertEqual(records[-1]["record_kind"], "return")
        self.assertNotIn('"samples":', json.dumps(result.as_dict()))

    def test_four_directions_use_absolute_grid_and_single_anchor(self):
        expected = {
            "positive_z": [10.0, 10.1, 10.2],
            "negative_z": [10.0, 9.9, 9.8],
            "center": [9.9, 10.0, 10.1],
            "center_down": [10.1, 10.0, 9.9],
        }
        for direction, positions in expected.items():
            with self.subTest(direction=direction):
                result, stage, records = self._run(config=_config(direction=direction, return_to_initial_z=False))
                self.assertEqual(result.status, "complete")
                self.assertEqual(result.anchor_z_um, 10.0)
                for actual, planned in zip(stage.moves, positions):
                    self.assertAlmostEqual(actual, planned)
                self.assertEqual([record["step_index"] for record in records], [1, 2, 3])
                self.assertFalse(result.return_outcome["attempted"])

    def test_boundary_plus_minus_ten_nm_is_inclusive(self):
        for offset in (-0.01, 0.01):
            with self.subTest(offset=offset):
                timer = _Clock()
                stage = _Stage(timer, read_hook=lambda stage: stage.target + offset)
                result, _, records = self._run(stage=stage, timer=timer)
                self.assertEqual(result.failed_steps, 0)
                self.assertTrue(all(record["position_passed"] for record in records))
                self.assertTrue(all(record["position_check"]["query_count"] == 1 for record in records))

    def test_out_of_tolerance_retries_at_one_ms_then_immediately_passes(self):
        timer = _Clock()
        stage = _Stage(timer, read_hook=lambda stage: stage.target + (0.011 if stage.reads_in_move <= 3 else 0.0))
        result, _, records = self._run(stage=stage, timer=timer)
        self.assertEqual(result.status, "complete", result.error)
        for record in records:
            check = record["position_check"]
            self.assertEqual(check["query_count"], 4)
            self.assertEqual(check["passed_query_index"], 4)
            self.assertEqual([sample["within_tolerance"] for sample in check["samples"]], [False, False, False, True])
            self.assertAlmostEqual(check["elapsed_ms"], 3.0, places=5)
            self.assertAlmostEqual(check["first_query_delay_ms"], 0.0, places=5)
            self.assertTrue(all(abs(sample["actual_interval_ms"] - 1.0) < 1e-6 for sample in check["samples"][1:]))

    def test_no_query_or_delay_after_first_passing_read(self):
        timer = _Clock()
        def read(stage):
            # One check plus the NEXT move's pre-move baseline is allowed.
            if stage.reads_in_move > 2:
                raise AssertionError("Unexpected observation read after first pass")
            return stage.target
        result, stage, records = self._run(stage=_Stage(timer, read_hook=read), timer=timer,
                                          config=_config(num_steps=1, return_to_initial_z=False))
        self.assertEqual(result.status, "complete", result.error)
        self.assertEqual(records[0]["position_check"]["query_count"], 1)
        self.assertTrue(records[0]["position_passed"])
        self.assertEqual(records[0]["trajectory"]["samples"][-1]["phase"], "post_return")
        self.assertAlmostEqual(records[0]["finished_monotonic_s"], records[0]["events"]["gate_confirmed_monotonic_s"])

    def test_early_sleep_wakeup_cannot_shorten_one_ms_retry_interval(self):
        class EarlyClock(_Clock):
            def sleep(self, seconds):
                self.ns += max(1, round(seconds * 1_000_000_000 / 2))
        timer = EarlyClock()
        stage = _Stage(timer, read_hook=lambda stage: stage.target + (0.02 if stage.reads_in_move == 1 else 0.0))
        result, _, records = self._run(timer=timer, stage=stage)
        self.assertEqual(result.status, "complete", result.error)
        for record in records:
            query = record["position_check"]["samples"][0]
            self.assertEqual(query["read_started_monotonic_s"], record["move_complete_monotonic_s"])
            self.assertEqual(record["position_check"]["query_count"], 2)
            retry = record["position_check"]["samples"][1]
            self.assertGreaterEqual(retry["actual_interval_ms"], 0.999999)

    def test_matching_read_returning_after_deadline_cannot_pass(self):
        timer = _Clock()
        def read(stage):
            timer.sleep(2.001)
            return stage.target
        result, stage, records = self._run(timer=timer, stage=_Stage(timer, read_hook=read),
                                          config=_config(return_to_initial_z=False))
        self.assertEqual(result.status, "failed")
        self.assertEqual(len(stage.moves), 1)
        check = records[0]["position_check"]
        self.assertEqual(check["status"], "timeout")
        self.assertEqual(check["query_count"], 1)
        self.assertTrue(check["samples"][0]["within_tolerance"])
        self.assertIsNone(check["passed_query_index"])
        self.assertIsNone(records[0]["events"]["gate_confirmed_monotonic_s"])

    def test_return_race_background_read_requires_an_immediate_new_check(self):
        from sim_control import z_scan_stability_test as core
        timer = _Clock()
        let_move_return = threading.Event()
        stage = _Stage(timer, move_hook=lambda stage: let_move_return.wait(1.0) if len(stage.moves) == 1 else None)
        original_event = threading.Event
        original_read = core.read_z_sample
        events, read_calls = [], []
        def make_event():
            event = original_event()
            events.append(event)
            return event
        def raced_read(*args, **kwargs):
            read_calls.append(1)
            if len(read_calls) == 2:
                # The sampler chose a command-pending read. Force SDK return
                # just before that query starts. It remains background data;
                # the subsequent check must not inherit its 1 ms cadence.
                let_move_return.set()
                self.assertTrue(events[2].wait(1.0))
                timer.sleep(0.00025)
            return original_read(*args, **kwargs)
        with patch.object(core.threading, "Event", side_effect=make_event), patch.object(core, "read_z_sample", side_effect=raced_read):
            result, _, records = self._run(timer=timer, stage=stage, config=_config(return_to_initial_z=False))
        self.assertEqual(result.status, "complete", result.error)
        record = records[0]
        background = [sample for sample in record["trajectory"]["samples"]
                      if sample["phase"] == "post_return" and not sample["position_check_attempted"]]
        self.assertEqual(len(background), 1)
        self.assertTrue(background[0]["within_tolerance"])
        self.assertFalse(background[0]["eligible_for_position_check"])
        self.assertEqual(record["position_check"]["query_count"], 1)
        self.assertAlmostEqual(record["position_check"]["first_query_delay_ms"], 0.25, places=5)
        self.assertEqual(record["position_check"]["first_query_started_monotonic_s"], background[0]["read_finished_monotonic_s"])

    def test_query_crossing_sdk_return_requires_another_query(self):
        class CrossingStage(_ConcurrentStage):
            def __init__(self):
                super().__init__()
                self.query_release = threading.Event()
            def move_z_um(self, target):
                self.query_release.clear()
                self.release.clear()
                self.moves.append(target)
                self.target = target
                self.moving = True
                self.assert_read = self.release.wait(1.0)
                self.moving = False
                threading.Timer(0.01, self.query_release.set).start()
            def read_position_sample(self):
                if self.moving:
                    self.release.set()
                    if not self.query_release.wait(1.0):
                        raise RuntimeError("crossing query never released")
                return {"position_um": self.target, "position_dev": round(self.target * 1000)}
        stage, records = CrossingStage(), []
        result = run_z_scan_stability_test(stage, _config(num_steps=1, return_to_initial_z=False), on_record=records.append)
        self.assertEqual(result.status, "complete", result.error)
        for record in records:
            crossing = [sample for sample in record["trajectory"]["samples"]
                        if sample["read_started_monotonic_s"] < record["move_complete_monotonic_s"] < sample["monotonic_s"]]
            self.assertEqual(len(crossing), 1)
            self.assertTrue(crossing[0]["within_tolerance"])
            self.assertFalse(crossing[0]["eligible_for_position_check"])
            self.assertEqual(record["position_check"]["query_count"], 1)
            self.assertGreater(record["position_check"]["first_query_started_monotonic_s"], crossing[0]["monotonic_s"])

    def test_timeout_stops_scan_and_return_uses_same_timeout_rule(self):
        timer = _Clock()
        stage = _Stage(timer, read_hook=lambda stage: stage.target + 0.02)
        result, stage, records = self._run(stage=stage, timer=timer)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.completed_steps, 0)
        self.assertEqual(result.failed_steps, 1)
        self.assertEqual(len(stage.moves), 2)
        self.assertFalse(result.return_outcome["succeeded"])
        for record in records:
            self.assertEqual(record["position_check"]["status"], "timeout")
            self.assertAlmostEqual(record["position_check"]["elapsed_ms"], 2000.0, places=5)
            self.assertEqual(record["observation"]["status"], "not_measured")
            self.assertIsNone(record["timing_metrics"]["ready_ms"])

    def test_slow_queries_skip_missed_slots_without_bursts(self):
        timer = _Clock()
        def read(stage):
            timer.sleep(0.0054)
            return stage.target + (0.02 if stage.reads_in_move < 3 else 0.0)
        stage = _Stage(timer, read_hook=read)
        result, _, records = self._run(stage=stage, timer=timer)
        self.assertEqual(result.failed_steps, 0)
        check = records[0]["position_check"]
        self.assertEqual(check["query_count"], 3)
        self.assertTrue(all(abs(item["read_duration_ms"] - 5.4) < 1e-6 for item in check["samples"]))
        self.assertTrue(all(abs(item["actual_interval_ms"] - 6.0) < 1e-6 for item in check["samples"][1:]))

    def test_cancel_before_motion_avoids_all_stage_calls(self):
        event = threading.Event()
        event.set()
        result, stage, records = self._run(stop_event=event)

        self.assertEqual(result.status, "cancelled")
        self.assertEqual(stage.reads, [])
        self.assertEqual(stage.moves, [])
        self.assertEqual(records, [])
        self.assertFalse(result.return_outcome["attempted"])

    def test_cancel_during_position_check_retains_partial_and_still_returns(self):
        timer, event = _Clock(), threading.Event()
        def read(stage):
            if len(stage.moves) == 1:
                if stage.reads_in_move == 4:
                    event.set()
                return stage.target + 0.02
            return stage.target
        result, stage, records = self._run(stage=_Stage(timer, read_hook=read), timer=timer, stop_event=event)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.completed_steps, 0)
        self.assertEqual(len(stage.moves), 2)
        self.assertEqual(records[0]["position_check"]["status"], "cancelled")
        self.assertEqual(records[0]["position_check"]["query_count"], 4)
        self.assertTrue(result.return_outcome["succeeded"])

    def test_cancel_on_passing_read_prevents_gate_confirmation(self):
        timer, event = _Clock(), threading.Event()
        def read(stage):
            if len(stage.moves) == 1:
                event.set()
            return stage.target
        result, _, records = self._run(stage=_Stage(timer, read_hook=read), timer=timer, stop_event=event)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(records[0]["position_check"]["status"], "cancelled")
        self.assertFalse(records[0]["position_passed"])
        self.assertTrue(result.return_outcome["succeeded"])

    def test_sdk_errors_and_invalid_readback_stop_scan_keep_samples_and_return(self):
        for at_read in (1, 3):
            for value in (RuntimeError("SDK unavailable"), float("nan"), float("inf"), True):
                with self.subTest(at_read=at_read, value=value):
                    timer = _Clock()
                    def read(stage):
                        if len(stage.moves) == 1:
                            if stage.reads_in_move == at_read:
                                if isinstance(value, Exception):
                                    raise value
                                return value
                            return stage.target + 0.02
                        return stage.target
                    result, stage, records = self._run(stage=_Stage(timer, read_hook=read), timer=timer)
                    self.assertEqual(result.status, "failed")
                    self.assertEqual(len(stage.moves), 2)
                    check = records[0]["position_check"]
                    self.assertEqual(check["query_count"], at_read)
                    self.assertIsNone(check["samples"][-1]["position_um"])
                    self.assertIsNotNone(check["samples"][-1]["error"])
                    self.assertFalse(check["samples"][-1]["eligible_for_position_check"])
                    self.assertTrue(result.return_outcome["succeeded"])

    def test_measured_position_outside_range_aborts_and_keeps_offending_position(self):
        timer = _Clock()
        stage = _Stage(timer, read_hook=lambda stage: 101.0 if len(stage.moves) == 1 else stage.target)
        result, stage, records = self._run(stage=stage, timer=timer)

        self.assertEqual(result.status, "failed")
        self.assertIn("outside stage range", result.error)
        self.assertEqual(records[0]["position_check"]["samples"][-1]["position_um"], 101.0)
        self.assertEqual(len(stage.moves), 1)
        self.assertFalse(result.return_outcome["succeeded"])
        self.assertEqual(records[-1]["trajectory"]["samples"][-1]["phase"], "pre_move")

    def test_move_error_keeps_attempt_record_and_attempts_return(self):
        timer = _Clock()

        def move(stage):
            if len(stage.moves) == 1:
                raise RuntimeError("move rejected")

        result, stage, records = self._run(stage=_Stage(timer, move_hook=move), timer=timer)

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error, "move rejected")
        self.assertIsNone(records[0]["move_complete_monotonic_s"])
        self.assertAlmostEqual(records[0]["move_ms"], 2.0, places=5)
        self.assertTrue(result.return_outcome["succeeded"])
        self.assertEqual(len(stage.moves), 2)

    def test_return_error_does_not_replace_complete_scan_or_data(self):
        timer = _Clock()

        def move(stage):
            if len(stage.moves) == 4:
                raise RuntimeError("return rejected")

        result, _, records = self._run(stage=_Stage(timer, move_hook=move), timer=timer)

        self.assertEqual(result.status, "complete")
        self.assertEqual(result.completed_steps, 3)
        self.assertFalse(result.return_outcome["succeeded"])
        self.assertEqual(result.return_outcome["error"], "return rejected")
        self.assertEqual(len(records), 4)
        self.assertEqual(records[-1]["status"], "failed")

    def test_failed_submission_stops_scan_but_not_return_and_retains_unsubmitted_trace(self):
        calls = []

        def submit(record):
            calls.append(record)
            raise RuntimeError("writer failed")

        result, stage, _ = self._run(on_record=submit)

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error, "writer failed")
        self.assertEqual(len(stage.moves), 2)
        self.assertTrue(result.return_outcome["succeeded"])
        self.assertEqual([record["record_kind"] for record in calls], ["step", "return"])
        self.assertEqual(len(result.unsaved_records), 2)
        self.assertEqual(result.as_dict()["unsaved_record_count"], 2)
        self.assertNotIn('"samples":', json.dumps(result.as_dict()))

    def test_health_failure_during_check_stops_and_return_bypasses_health(self):
        timer = _Clock()
        stage = _Stage(timer, read_hook=lambda stage: stage.target + (0.02 if len(stage.moves) == 1 else 0.0))
        def health():
            if len(stage.moves) == 1 and stage.reads_in_move >= 2:
                raise RuntimeError("disk stopped")
        result, _, records = self._run(stage=stage, timer=timer, check_health=health)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.error, "disk stopped")
        self.assertEqual(records[0]["position_check"]["status"], "failed")
        self.assertEqual(records[0]["position_check"]["query_count"], 2)
        self.assertTrue(result.return_outcome["succeeded"])

    def test_invalid_config_and_out_of_range_grid_prevent_motion(self):
        for config in (
            _config(step_um=1000.0),
            _config(stability=replace(ZStabilitySettings(), position_tolerance_um=-0.01)),
        ):
            with self.subTest(config=config):
                result, stage, records = self._run(config=config)
                self.assertEqual(result.status, "failed")
                self.assertEqual(stage.moves, [])
                self.assertEqual(records, [])
                self.assertFalse(result.return_outcome["attempted"])

    def test_invalid_initial_readback_is_rejected_even_with_explicit_start(self):
        for initial in (True, float("nan"), float("inf"), "10"):
            with self.subTest(initial=initial):
                timer = _Clock()
                result, stage, records = self._run(
                    timer=timer, stage=_Stage(timer, initial=initial), config=_config(start_um=10.0)
                )
                self.assertEqual(result.status, "failed")
                self.assertIsNone(result.anchor_z_um)
                self.assertEqual(stage.moves, [])
                self.assertEqual(records, [])

    def test_missing_position_after_sdk_failure_is_not_reused_as_return_start(self):
        timer = _Clock()
        stage = _Stage(timer, read_hook=lambda stage: float("nan") if len(stage.moves) == 2 else stage.target)
        result, _, records = self._run(stage=stage, timer=timer)

        self.assertEqual(result.status, "failed")
        self.assertIsNone(records[-1]["from_z_um"])
        self.assertIsNone(records[-1]["readback_step_um"])
        self.assertFalse(result.return_outcome["succeeded"])

    def test_test_ignores_select_focus_and_enable_and_only_uses_stage_interface(self):
        for enabled in (True, False):
            for focus in (True, False):
                with self.subTest(enabled=enabled, focus=focus):
                    result, _, _ = self._run(config=_config(enabled=enabled, select_focus_plane=focus))
                    self.assertEqual(result.status, "complete")
                    self.assertEqual(result.completed_steps, 3)

    def test_progress_within_one_phase_is_throttled_to_ten_hz(self):
        timer = _Clock()
        events = []
        config = _config(test_observation_ms=250.0)
        result, _, _ = self._run(timer=timer, config=config, on_status=lambda name, payload: events.append((timer(), name, payload)))

        progress = [item for item in events if item[1] == "z_stability_test_progress"]
        self.assertGreater(len(progress), 4)
        by_phase = {}
        for when, _, payload in progress:
            key = (payload["phase"], payload["record_kind"], payload["step_index"])
            by_phase.setdefault(key, []).append(when)
        for (phase, _, _), times in by_phase.items():
            for previous, current in zip(times, times[1:]):
                self.assertGreaterEqual(current - previous, 0.0999999)
            if phase == "observation":
                self.assertEqual(len(times), 3)
            else:
                self.assertEqual(len(times), 1)
        self.assertEqual(events[0][1], "z_stability_test_started")
        self.assertEqual(events[-1][1], "z_stability_test_finished")
        self.assertEqual(events[-1][2]["status"], result.status)

    def test_short_settling_and_each_step_and_return_phase_are_visible(self):
        timer = _Clock()
        events = []
        result, _, _ = self._run(timer=timer, on_status=lambda name, payload: events.append((timer(), name, payload)))

        progress = [item for item in events if item[1] == "z_stability_test_progress"]
        expected = [
            (phase, kind, index)
            for kind, index in (("step", 1), ("step", 2), ("step", 3), ("return", None))
            for phase in ("pre_move", "command_pending", "position_check", "position_passed")
        ]
        actual = [(item[2]["phase"], item[2]["record_kind"], item[2]["step_index"]) for item in progress]
        self.assertEqual(actual, expected)
        self.assertTrue(all(current[0] - previous[0] < 0.1 for previous, current in zip(progress, progress[1:])))
        self.assertEqual(result.status, "complete")

    def test_no_record_callback_retains_traces_without_disk_work(self):
        result, _, _ = self._run(on_record=None)

        self.assertEqual(result.status, "complete")
        self.assertEqual(len(result.unsaved_records), 4)
        self.assertTrue(result.unsaved_records[0]["position_check"]["samples"])

    def test_legacy_thresholds_and_observation_do_not_override_fixed_test_policy(self):
        legacy = ZStabilitySettings(0.05, 0.04, 100.0, 10.0, 500.0)
        config = _config(stability=legacy, test_observation_ms=12345.0)
        result, _, records = self._run(config=config)
        self.assertEqual(config.stability, legacy)
        self.assertEqual(result.requested_stability["position_tolerance_um"], 0.05)
        self.assertEqual(result.effective_stability, {})
        self.assertEqual(result.effective_position_check, {
            "mode": "single_read_after_return", "position_tolerance_um": 0.01,
            "first_query_delay_ms": 0.0, "poll_interval_ms": 1.0, "timeout_ms": 2000.0,
            "timeout_action": "stop", "observation_enabled": False,
        })
        self.assertEqual(result.clock_metadata["name"], "injected")
        self.assertIsNone(result.clock_metadata["resolution_ms"])
        self.assertEqual(records[0]["position_check"]["settings"], result.effective_position_check)

    def test_full_trajectory_keeps_concurrent_reads_but_requires_post_return_check(self):
        stage, records = _ConcurrentStage(), []
        result = run_z_scan_stability_test(stage, _config(num_steps=1, return_to_initial_z=False), on_record=records.append)
        self.assertEqual(result.status, "complete", result.error)
        self.assertTrue(stage.session_closed)
        self.assertNotIn(stage.owner_thread, stage.read_threads)
        self.assertEqual(result.clock_metadata["name"], "perf_counter")
        for record in records:
            trace, check = record["trajectory"]["samples"], record["position_check"]
            self.assertEqual(trace[0]["phase"], "pre_move")
            self.assertLess(trace[0]["since_move_start_ms"], 0.0)
            self.assertGreaterEqual(sum(item["phase"] == "command_pending" for item in trace), 18)
            self.assertEqual(check["query_count"], 1)
            self.assertGreaterEqual(check["first_query_started_monotonic_s"], record["move_complete_monotonic_s"])
            self.assertIsNone(record["events"]["stable_criteria_met_monotonic_s"])
            self.assertIsNone(record["timing_metrics"]["confirmation_window_ms"])
            self.assertLess(record["events"]["first_in_tolerance_monotonic_s"], record["move_complete_monotonic_s"])
            self.assertAlmostEqual(record["timing_metrics"]["ready_ms"], record["move_ms"] + record["timing_metrics"]["post_return_wait_ms"], places=6)
            self.assertTrue(all(not item["eligible_for_position_check"] for item in trace if item["phase"] != "post_return"))
        self.assertTrue(records[0]["zero_requested_displacement"])
        self.assertFalse(records[1]["zero_requested_displacement"])
        self.assertNotIn('"samples":', json.dumps(result.as_dict()))

    def test_first_post_return_excursion_requires_next_new_query(self):
        stage, records = _ConcurrentStage(post_return_excursion=True), []
        result = run_z_scan_stability_test(stage, _config(num_steps=1, return_to_initial_z=False), on_record=records.append)
        self.assertEqual(result.status, "complete", result.error)
        for record in records:
            check = record["position_check"]
            self.assertFalse(check["samples"][0]["within_tolerance"])
            self.assertEqual(check["query_count"], 2)
            self.assertEqual(check["passed_query_index"], 2)
            self.assertTrue(check["samples"][-1]["within_tolerance"])
            self.assertGreaterEqual(check["samples"][1]["actual_interval_ms"], 0.999999)

    def test_cancel_during_synchronous_move_waits_before_return_and_session_exit(self):
        stage = _ConcurrentStage(automatic_release=False)
        stop = threading.Event()
        records, outcomes, events = [], [], []
        worker = threading.Thread(target=lambda: outcomes.append(run_z_scan_stability_test(
            stage, _config(num_steps=1), stop_event=stop, on_record=records.append,
            on_status=lambda name, payload: events.append((name, payload)),
        )))
        worker.start()
        try:
            self.assertTrue(stage.started.wait(1.0))
            stop.set()
            time.sleep(0.02)
            self.assertTrue(worker.is_alive())
            self.assertFalse(stage.session_closed)
            self.assertEqual(len(stage.moves), 1)
        finally:
            stage.release.set()
            worker.join(3.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcomes[0].status, "cancelled")
        self.assertTrue(outcomes[0].return_outcome["succeeded"])
        self.assertEqual(stage.actions, ["move_1_start", "move_1_return", "move_2_start", "move_2_return", "session_exit"])
        self.assertTrue(any(payload.get("phase") == "waiting_for_sdk" for _, payload in events))

    def test_in_flight_read_failure_waits_for_move_before_return(self):
        stage = _ConcurrentStage(automatic_release=False, read_error=True)
        records, outcomes = [], []
        worker = threading.Thread(target=lambda: outcomes.append(run_z_scan_stability_test(
            stage, _config(num_steps=1), on_record=records.append,
        )))
        worker.start()
        try:
            self.assertTrue(stage.read_failed.wait(1.0))
            self.assertTrue(worker.is_alive())
            self.assertFalse(stage.session_closed)
        finally:
            stage.release.set()
            worker.join(3.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcomes[0].status, "failed")
        self.assertIn("in-flight SDK read failed", outcomes[0].error)
        self.assertIsNone(records[0]["trajectory"]["samples"][-1]["position_um"])
        self.assertTrue(outcomes[0].return_outcome["succeeded"])
        self.assertEqual(stage.actions[-3:], ["move_2_start", "move_2_return", "session_exit"])

    def test_baseline_read_failure_prevents_first_move(self):
        class BadBaseline(_Stage):
            def read_position_sample(self):
                raise RuntimeError("baseline unavailable")

        timer = _Clock()
        result, stage, records = self._run(stage=BadBaseline(timer), timer=timer)
        self.assertEqual(result.status, "failed")
        self.assertEqual(stage.moves, [])
        self.assertEqual(records[0]["trajectory"]["samples"][0]["phase"], "pre_move")
        self.assertIsNone(records[0]["move_start_monotonic_s"])
        self.assertFalse(result.return_outcome["attempted"])

    def test_instant_readback_arrival_is_marked_as_unobserved(self):
        result, _, records = self._run()
        self.assertEqual(result.status, "complete")
        self.assertTrue(records[1]["arrival_observation_limited"])
        self.assertIn("actual arrival instant was not captured", records[1]["arrival_observation_note"])
        self.assertGreaterEqual(records[1]["timing_metrics"]["first_in_tolerance_ms"], 0.0)

    def test_unsupported_adapter_is_rejected_before_motion(self):
        timer = _Clock()
        stage = _Stage(timer)
        stage.z_stability_test_session = None
        result, stage, records = self._run(stage=stage, timer=timer)
        self.assertEqual(result.status, "failed")
        self.assertIn("concurrent-readback", result.error)
        self.assertEqual(stage.moves, [])
        self.assertEqual(records, [])

    def test_memory_limit_stops_sampling_without_silent_data_loss(self):
        with patch("sim_control.z_scan_stability_test._MAX_SAMPLES_PER_MOVE", 5):
            timer = _Clock()
            stage = _Stage(timer, read_hook=lambda stage: stage.target + 0.02)
            result, stage, records = self._run(timer=timer, stage=stage, config=_config(return_to_initial_z=False))
        self.assertEqual(result.status, "failed")
        self.assertIn("sample memory limit", result.error)
        self.assertEqual(len(records[0]["trajectory"]["samples"]), 5)
        self.assertEqual(len(stage.moves), 1)

    def test_raw_sdk_boundaries_exclude_qualified_wrapper_prelude(self):
        class RawBoundaryStage(_ConcurrentStage):
            last_move_timing = {}

            def move_z_um(self, target):
                assert threading.get_ident() == self.owner_thread
                self.moves.append(target)
                self.target = target
                self.pending_reads = self.post_reads = 0
                self.moving = True
                self.release.clear()
                # Deliberately allow a whole stable window before the actual
                # DataSet boundary, as could happen during wrapper preparation.
                if not self.release.wait(3.0):
                    raise RuntimeError("missing sampler handshake")
                raw_start = time.perf_counter()
                time.sleep(0.003)
                raw_finish = time.perf_counter()
                self.last_move_timing = {
                    "clock": "perf_counter", "started_monotonic_s": raw_start,
                    "finished_monotonic_s": raw_finish,
                }
                self.moving = False

        records = []
        result = run_z_scan_stability_test(
            RawBoundaryStage(), _config(num_steps=1, return_to_initial_z=False), on_record=records.append,
        )
        self.assertEqual(result.status, "complete", result.error)
        for record in records:
            origin = record["move_start_monotonic_s"]
            self.assertGreaterEqual(sum(item["phase"] == "pre_move" for item in record["trajectory"]["samples"]), 18)
            self.assertGreaterEqual(record["events"]["first_in_tolerance_monotonic_s"], origin)
            self.assertGreaterEqual(record["position_check"]["first_query_started_monotonic_s"], record["move_complete_monotonic_s"])
            self.assertIsNone(record["events"]["stable_criteria_met_monotonic_s"])
            self.assertEqual(record["position_check"]["query_count"], 1)
            self.assertAlmostEqual(record["move_ms"], (record["events"]["sdk_returned_monotonic_s"] - origin) * 1000.0)

    def test_wrapper_postlude_background_reads_never_become_gate_attempts(self):
        class PostludeStage(_ConcurrentStage):
            last_move_timing = {}
            def move_z_um(self, target):
                self.moves.append(target)
                self.target = target
                raw_start = time.perf_counter()
                time.sleep(0.003)
                raw_finish = time.perf_counter()
                self.last_move_timing = {
                    "clock": "perf_counter", "started_monotonic_s": raw_start,
                    "finished_monotonic_s": raw_finish,
                }
                # DataSet is complete, but success is not yet published by the
                # wrapper owner. These reads cannot count as arrival checks.
                time.sleep(0.020)
        records = []
        result = run_z_scan_stability_test(PostludeStage(), _config(num_steps=1, return_to_initial_z=False), on_record=records.append)
        self.assertEqual(result.status, "complete", result.error)
        for record in records:
            postlude = [item for item in record["trajectory"]["samples"]
                        if item["phase"] == "post_return" and not item["position_check_attempted"]]
            self.assertTrue(postlude)
            self.assertTrue(all(item["within_tolerance"] and not item["eligible_for_position_check"] for item in postlude))
            check = record["position_check"]
            self.assertEqual(check["query_count"], 1)
            self.assertEqual(check["passed_query_index"], 1)
            self.assertGreaterEqual(check["first_query_delay_ms"], 20.0)
            self.assertTrue(check["samples"][0]["position_check_attempted"])

    def test_two_second_deadline_starts_after_synchronous_move_return(self):
        timer = _Clock()
        stage = _Stage(timer, move_hook=lambda stage: timer.sleep(3.0))
        result, _, records = self._run(timer=timer, stage=stage, config=_config(return_to_initial_z=False))
        self.assertEqual(result.status, "complete", result.error)
        self.assertEqual(result.failed_steps, 0)
        for record in records:
            self.assertAlmostEqual(record["move_ms"], 3002.0, places=5)
            self.assertAlmostEqual(record["position_check"]["elapsed_ms"], 0.0, places=5)

    def test_cancel_before_raw_start_does_not_report_negative_arrival(self):
        stop = threading.Event()

        class CancelledPreludeStage(_ConcurrentStage):
            last_move_timing = {}

            def read_position_sample(self):
                item = super().read_position_sample()
                if self.moving and self.pending_reads == 12:
                    stop.set()
                    self.release.set()
                return item

            def move_z_um(self, target):
                self.moves.append(target)
                self.target = target
                self.moving = True
                if not self.release.wait(3.0):
                    raise RuntimeError("missing prelude cancellation")
                raw_start = time.perf_counter()
                time.sleep(0.003)
                raw_finish = time.perf_counter()
                self.last_move_timing = {
                    "clock": "perf_counter", "started_monotonic_s": raw_start,
                    "finished_monotonic_s": raw_finish,
                }
                self.moving = False

        records = []
        result = run_z_scan_stability_test(
            CancelledPreludeStage(), _config(num_steps=1, return_to_initial_z=False),
            stop_event=stop, on_record=records.append,
        )
        self.assertEqual(result.status, "cancelled")
        self.assertIsNone(records[0]["timing_metrics"]["first_in_tolerance_ms"])
        self.assertIsNone(records[0]["events"]["first_in_tolerance_monotonic_s"])
        self.assertTrue(all(item["phase"] == "pre_move" for item in records[0]["trajectory"]["samples"]))


if __name__ == "__main__":
    unittest.main()
