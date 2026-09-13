"""No-hardware checks for the readback gate after a synchronous Z move."""

from __future__ import annotations

import json
import threading
import unittest
from dataclasses import replace


class _Clock:
    def __init__(self) -> None:
        self.elapsed_ns = 0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return 1000.0 + self.elapsed_ns / 1_000_000_000

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.advance(seconds)

    def advance(self, seconds: float) -> None:
        self.elapsed_ns += round(seconds * 1_000_000_000)


class _Readback:
    def __init__(self, values: list[float | Exception]) -> None:
        self.values = values
        self.calls = 0

    def get_position_um(self) -> float:
        value = self.values[min(self.calls, len(self.values) - 1)]
        self.calls += 1
        if isinstance(value, Exception):
            raise value
        return value


class ZStabilityTests(unittest.TestCase):
    def _wait(self, stage, *, clock=None, **kwargs):
        from sim_control.z_stability import wait_for_z_stable

        timer = clock or _Clock()
        return wait_for_z_stable(stage, 10.0, clock=timer, sleep=timer.sleep, **kwargs)

    def test_waits_for_a_full_window_and_keeps_sample_timestamps(self):
        stage = _Readback([10.0])
        timer = _Clock()
        result = self._wait(stage, clock=timer)

        self.assertEqual(result.status, "stable")
        self.assertEqual(result.target_z_um, 10.0)
        self.assertEqual(result.final_z_um, 10.0)
        self.assertAlmostEqual(result.elapsed_ms, 10.0, places=5)
        self.assertAlmostEqual(result.stable_for_ms, 10.0, places=5)
        self.assertEqual(len(result.samples), 11)
        self.assertEqual(stage.calls, 11)
        self.assertEqual(result.started_monotonic_s, 1000.0)
        self.assertEqual(result.finished_monotonic_s, timer())
        self.assertEqual(result.samples[0].elapsed_ms, 0.0)
        self.assertAlmostEqual(result.samples[-1].elapsed_ms, 10.0, places=5)
        self.assertTrue(all(a.monotonic_s < b.monotonic_s for a, b in zip(result.samples, result.samples[1:])))
        payload = result.as_dict()
        self.assertEqual(payload["settings"]["stable_duration_ms"], 10.0)
        self.assertEqual(payload["required_samples"], 11)
        self.assertIsNone(payload["samples"][0]["actual_interval_ms"])
        self.assertAlmostEqual(payload["samples"][1]["actual_interval_ms"], 1.0)
        self.assertIsInstance(payload["samples"], list)
        json.dumps(payload, allow_nan=False)

    def test_out_of_target_reading_restarts_the_full_stable_window(self):
        stage = _Readback([10.0] * 8 + [10.2, 10.0])
        result = self._wait(stage)

        self.assertGreaterEqual(result.elapsed_ms, 18.999999)
        self.assertGreaterEqual(result.stable_for_ms, 9.999999)
        self.assertIn(10.2, [sample.position_um for sample in result.samples])

    def test_in_target_jitter_wider_than_stability_band_cannot_pass(self):
        from sim_control.z_stability import ZStabilityError

        stage = _Readback([10.015, 9.985] * 200)
        with self.assertRaises(ZStabilityError) as caught:
            self._wait(stage, timeout_ms=200.0, position_tolerance_um=0.05)

        self.assertEqual(caught.exception.result.status, "timeout")
        self.assertEqual(caught.exception.result.stable_for_ms, 0.0)

    def test_drift_is_checked_over_the_whole_window_not_adjacent_steps(self):
        from sim_control.z_stability import ZStabilityError

        stage = _Readback([10.0, 10.009, 10.018, 10.027, 10.036, 10.045] * 50)
        with self.assertRaises(ZStabilityError) as caught:
            self._wait(stage, timeout_ms=200.0, position_tolerance_um=0.05)

        self.assertEqual(caught.exception.result.status, "timeout")

    def test_stable_but_wrong_position_times_out(self):
        from sim_control.z_stability import ZStabilityError

        stage = _Readback([10.1])
        with self.assertRaises(ZStabilityError) as caught:
            self._wait(stage, timeout_ms=100.0)

        result = caught.exception.result
        self.assertEqual(result.status, "timeout")
        self.assertEqual(result.final_z_um, 10.1)
        self.assertEqual(result.stable_for_ms, 0.0)
        self.assertAlmostEqual(result.elapsed_ms, 100.0, places=5)

    def test_zero_window_is_single_readback_validation(self):
        stage = _Readback([10.0])
        timer = _Clock()
        result = self._wait(stage, clock=timer, stable_duration_ms=0.0)

        self.assertEqual(result.status, "stable")
        self.assertEqual(result.elapsed_ms, 0.0)
        self.assertEqual(stage.calls, 1)
        self.assertEqual(timer.sleeps, [])

    def test_zero_window_still_waits_for_target_error_to_pass(self):
        stage = _Readback([10.1, 10.1, 10.0])
        result = self._wait(stage, stable_duration_ms=0.0)

        self.assertEqual(result.status, "stable")
        self.assertEqual(stage.calls, 3)
        self.assertAlmostEqual(result.elapsed_ms, 2.0, places=5)

    def test_target_tolerance_boundary_is_inclusive(self):
        for position in (9.99, 10.01):
            with self.subTest(position=position):
                result = self._wait(_Readback([position]), stable_duration_ms=0.0)
                self.assertEqual(result.status, "stable")

    def test_large_absolute_z_does_not_increase_position_tolerance(self):
        from sim_control.z_stability import ZStabilityError, wait_for_z_stable

        for target in (1000.0, 10000.0):
            for offset in (-0.01, 0.01):
                with self.subTest(target=target, offset=offset):
                    timer = _Clock()
                    result = wait_for_z_stable(
                        _Readback([target + offset]), target, stable_duration_ms=0.0,
                        clock=timer, sleep=timer.sleep,
                    )
                    self.assertEqual(result.status, "stable")
            for offset in (-0.010001, 0.010001):
                with self.subTest(target=target, offset=offset):
                    timer = _Clock()
                    with self.assertRaises(ZStabilityError) as caught:
                        wait_for_z_stable(
                            _Readback([target + offset]), target, stable_duration_ms=0.0,
                            timeout_ms=10.0, clock=timer, sleep=timer.sleep,
                        )
                    self.assertEqual(caught.exception.result.status, "timeout")

    def test_large_absolute_z_band_boundary_is_inclusive(self):
        from sim_control.z_stability import wait_for_z_stable

        timer = _Clock()
        result = wait_for_z_stable(
            _Readback([10000.0, 10000.02] * 10), 10000.0,
            position_tolerance_um=0.05, clock=timer, sleep=timer.sleep,
        )
        self.assertEqual(result.status, "stable")

    def test_readback_failure_aborts_without_further_polling(self):
        from sim_control.z_stability import ZStabilityError

        original = RuntimeError("SDK read failed")
        stage = _Readback([10.0, original, 10.0])
        with self.assertRaises(ZStabilityError) as caught:
            self._wait(stage)

        self.assertIs(caught.exception.__cause__, original)
        self.assertEqual(caught.exception.result.status, "readback_failed")
        self.assertEqual(stage.calls, 2)
        self.assertIsNone(caught.exception.result.final_z_um)
        self.assertIn("SDK read failed", caught.exception.result.samples[-1].error)
        json.dumps(caught.exception.result.as_dict(), allow_nan=False)

    def test_invalid_readback_aborts_including_in_zero_window_mode(self):
        from sim_control.z_stability import ZStabilityError

        for value in (float("nan"), float("inf"), -float("inf"), True, None, "invalid"):
            for duration in (0.0, 100.0):
                with self.subTest(value=value, duration=duration):
                    stage = _Readback([value])
                    with self.assertRaises(ZStabilityError) as caught:
                        self._wait(stage, stable_duration_ms=duration)
                    self.assertEqual(caught.exception.result.status, "invalid_readback")
                    self.assertEqual(stage.calls, 1)
                    self.assertIsNone(caught.exception.result.final_z_um)
                    json.dumps(caught.exception.result.as_dict(), allow_nan=False)

    def test_cancel_before_first_readback_does_not_touch_stage(self):
        from sim_control.z_stability import ZStabilityCancelled

        event = threading.Event()
        event.set()
        stage = _Readback([10.0])
        with self.assertRaises(ZStabilityCancelled) as caught:
            self._wait(stage, stop_event=event)

        self.assertEqual(stage.calls, 0)
        self.assertEqual(caught.exception.result.status, "cancelled")
        self.assertEqual(caught.exception.result.samples, ())

    def test_cancel_during_readback_is_checked_before_success(self):
        from sim_control.z_stability import ZStabilityCancelled

        event = threading.Event()

        class CancellingStage:
            def get_position_um(self):
                event.set()
                return 10.0

        with self.assertRaises(ZStabilityCancelled) as caught:
            self._wait(CancellingStage(), stop_event=event, stable_duration_ms=0.0)

        self.assertEqual(caught.exception.result.status, "cancelled")
        self.assertEqual(len(caught.exception.result.samples), 1)

    def test_cancel_while_sleeping_is_seen_before_the_next_readback(self):
        from sim_control.z_stability import ZStabilityCancelled, wait_for_z_stable

        event = threading.Event()
        timer = _Clock()
        stage = _Readback([10.0])

        def cancel_in_sleep(seconds):
            timer.sleep(seconds)
            event.set()

        with self.assertRaises(ZStabilityCancelled):
            wait_for_z_stable(stage, 10.0, stop_event=event, clock=timer, sleep=cancel_in_sleep)

        self.assertEqual(stage.calls, 1)

    def test_slow_readback_past_deadline_cannot_report_stable(self):
        from sim_control.z_stability import ZStabilityError

        timer = _Clock()

        class SlowStage:
            def get_position_um(self):
                timer.advance(0.2)
                return 10.0

        with self.assertRaises(ZStabilityError) as caught:
            self._wait(SlowStage(), clock=timer, stable_duration_ms=0.0, timeout_ms=100.0)

        self.assertEqual(caught.exception.result.status, "timeout")
        self.assertAlmostEqual(caught.exception.result.elapsed_ms, 200.0, places=5)

    def test_query_duration_is_deducted_from_target_poll_period(self):
        timer = _Clock()

        class SlowStage:
            def get_position_um(self):
                timer.advance(0.0004)
                return 10.0

        result = self._wait(SlowStage(), clock=timer)

        self.assertEqual(len(result.samples), 11)
        self.assertTrue(all(abs(sample.read_duration_ms - 0.4) < 1e-6 for sample in result.samples))
        self.assertTrue(all(abs(sample.actual_interval_ms - 1.0) < 1e-6 for sample in result.samples[1:]))
        self.assertTrue(all(abs(delay - 0.0006) < 1e-9 for delay in timer.sleeps))
        self.assertAlmostEqual(result.elapsed_ms, 10.4, places=5)

    def test_slow_queries_need_eleven_readbacks_and_skip_missed_slots(self):
        timer = _Clock()

        class SlowStage:
            def get_position_um(self):
                timer.advance(0.0064)
                return 10.0

        result = self._wait(SlowStage(), clock=timer)

        self.assertEqual(len(result.samples), 11)
        self.assertGreaterEqual(result.stable_for_ms, 69.9999)
        self.assertTrue(all(abs(sample.actual_interval_ms - 7.0) < 1e-6 for sample in result.samples[1:]))
        self.assertTrue(all(delay > 0.0 for delay in timer.sleeps))

    def test_sample_callback_and_health_failure_keep_partial_trace(self):
        from sim_control.z_stability import ZStabilityError

        for cause in ("sample", "health"):
            with self.subTest(cause=cause):
                stage = _Readback([10.0])

                def on_sample(sample):
                    if cause == "sample" and stage.calls == 3:
                        raise RuntimeError("range check failed")

                def check_health():
                    if cause == "health" and stage.calls == 3:
                        raise RuntimeError("writer failed")

                with self.assertRaises(ZStabilityError) as caught:
                    self._wait(stage, on_sample=on_sample, check_health=check_health)
                self.assertEqual(caught.exception.result.status, "check_failed")
                self.assertEqual(len(caught.exception.result.samples), 3)
                json.dumps(caught.exception.result.as_dict(), allow_nan=False)

    def test_settings_validation_rejects_unsafe_values_before_stage_read(self):
        from sim_control.z_stability import ZStabilitySettings, validate_z_stability_settings

        defaults = ZStabilitySettings()
        field_names = (
            "position_tolerance_um", "stability_band_um", "stable_duration_ms", "poll_interval_ms", "timeout_ms"
        )
        for field in field_names:
            for value in (True, False, float("nan"), float("inf"), -1.0, "10", None):
                with self.subTest(field=field, value=value):
                    with self.assertRaisesRegex(ValueError, field):
                        validate_z_stability_settings(replace(defaults, **{field: value}))
                    stage = _Readback([10.0])
                    with self.assertRaises(ValueError):
                        self._wait(stage, **{field: value})
                    self.assertEqual(stage.calls, 0)

        for values in (
            {"poll_interval_ms": 0.0},
            {"timeout_ms": 0.0},
            {"timeout_ms": 9.0},
            {"poll_interval_ms": 2001.0},
        ):
            with self.subTest(values=values):
                with self.assertRaises(ValueError):
                    validate_z_stability_settings(replace(defaults, **values))

    def test_zero_tolerance_and_band_are_valid_strict_checks(self):
        from sim_control.z_stability import ZStabilitySettings, validate_z_stability_settings

        validate_z_stability_settings(ZStabilitySettings(position_tolerance_um=0.0, stability_band_um=0.0))
        result = self._wait(_Readback([10.0]), position_tolerance_um=0.0, stability_band_um=0.0)
        self.assertEqual(result.status, "stable")

    def test_non_settings_objects_report_validation_error(self):
        from sim_control.z_stability import validate_z_stability_settings

        for settings in (None, {}, True, "defaults"):
            with self.subTest(settings=settings):
                with self.assertRaisesRegex(ValueError, "stability"):
                    validate_z_stability_settings(settings)

    def test_invalid_target_is_rejected_before_readback(self):
        from sim_control.z_stability import wait_for_z_stable

        for target in (True, float("nan"), float("inf"), "10", None):
            with self.subTest(target=target):
                stage = _Readback([10.0])
                with self.assertRaisesRegex(ValueError, "target_z_um"):
                    wait_for_z_stable(stage, target)
                self.assertEqual(stage.calls, 0)


if __name__ == "__main__":
    unittest.main()
