from __future__ import annotations

import ctypes
import importlib.util
import math
import sys
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from sim_control.stage_adapter import SimulatedZStageAdapter, Ti2ZStageAdapter


class FakeTi2Stage:
    """SDK double that detects conversions inside a concurrent move."""

    def __init__(self) -> None:
        self.position_dev = 1000
        self.coefficient = 0.01
        self.unit = "um"
        self.calls: list[str] = []
        self.moving = False
        self.move_started = threading.Event()
        self.move_release = threading.Event()
        self.move_release.set()
        self.read_started = threading.Event()
        self.read_release = threading.Event()
        self.read_release.set()
        self.retcode = 0
        self.on_move = None

    def _conversion(self, name: str) -> None:
        if self.moving:
            raise AssertionError("Conversion called while DataSet is active")
        self.calls.append(name)

    def get_z_conversion_params(self):
        self._conversion("GetParams")
        return self.coefficient, self.unit

    def get_z_ranges_um(self):
        self._conversion("Ranges")
        return {"physical": SimpleNamespace(lower_um=0.0, upper_um=100.0)}

    def dev_to_um(self, value):
        self._conversion("Dev2Phys")
        return value * self.coefficient

    def um_to_dev(self, value):
        self._conversion("Phys2Dev")
        return round(value / self.coefficient)

    def read_z_position_dev(self):
        self.calls.append("DataGet")
        self.read_started.set()
        if not self.read_release.wait(2.0):
            raise TimeoutError("test reader was not released")
        return self.position_dev

    def read_z_position_um(self):
        return self.dev_to_um(self.read_z_position_dev())

    def move_z_dev(self, target):
        self.calls.append("DataSet:start")
        self.last_z_move_timing = {"clock": "perf_counter", "started_monotonic_s": time.perf_counter()}
        self.moving = True
        self.move_started.set()
        try:
            if self.on_move is not None:
                self.on_move()
            if not self.move_release.wait(2.0):
                raise TimeoutError("test move was not released")
            self.position_dev = target
            return SimpleNamespace(retcode=self.retcode, final_dev=target)
        finally:
            self.moving = False
            self.calls.append("DataSet:end")
            self.last_z_move_timing["finished_monotonic_s"] = time.perf_counter()

    def close(self):
        if self.moving or not self.read_release.is_set():
            raise AssertionError("device closed with a call in progress")
        self.calls.append("Close")


def connected_ti2(stage=None):
    adapter = Ti2ZStageAdapter()
    adapter._stage = stage if stage is not None else FakeTi2Stage()
    adapter.is_connected = True
    return adapter


class ZMotionSessionTests(unittest.TestCase):
    def test_acquisition_prepares_additional_focus_targets_only_when_idle(self):
        adapter = connected_ti2()
        with adapter.z_acquisition_session() as session:
            session.prepare_targets_um([10.1])
            session.move_z_um(10.1)
            session.prepare_targets_um([10.11])
            session.move_z_um(10.11)
            self.assertEqual(session.read_position_sample()["position_dev"], 1011)
            self.assertEqual(session.metadata["prepared_target_count"], 2)
            self.assertEqual(adapter.latest_position_um, 10.11)
            self.assertTrue(adapter.position_session_active)
        self.assertFalse(adapter.position_session_active)

    def test_acquisition_rejects_movement_and_conversion_during_read(self):
        adapter = connected_ti2()
        sdk = adapter._stage
        with adapter.z_acquisition_session() as session:
            session.prepare_targets_um([10.1])
            sdk.read_started.clear()
            sdk.read_release.clear()
            reader = threading.Thread(target=session.read_position_sample)
            reader.start()
            try:
                self.assertTrue(sdk.read_started.wait(1))
                with self.assertRaisesRegex(RuntimeError, "Overlapping"):
                    session.move_z_um(10.1)
                with self.assertRaisesRegex(RuntimeError, "before sampling"):
                    session.prepare_targets_um([10.2])
            finally:
                sdk.read_release.set()
                reader.join(1)
            self.assertNotIn("DataSet:start", sdk.calls)

    def test_acquisition_rejects_read_during_move_but_test_retains_concurrency(self):
        adapter = connected_ti2()
        errors = []
        with adapter.z_acquisition_session() as session:
            session.prepare_targets_um([10.1])
            def during_move():
                try:
                    session.read_position_sample()
                except RuntimeError as exc:
                    errors.append(str(exc))
            adapter._stage.on_move = during_move
            session.move_z_um(10.1)
            self.assertEqual(len(errors), 1)
            self.assertIn("Overlapping", errors[0])

    def test_simulation_preserves_ordinary_api_and_rejects_stale_session(self):
        adapter = SimulatedZStageAdapter(start_um=1.0, min_um=0.0, max_um=2.0)
        adapter.connect()
        with adapter.z_stability_test_session() as session:
            self.assertEqual(session.get_position_um(), 1.0)
            self.assertEqual(session.get_z_ranges_um(), (0.0, 2.0))
            session.prepare_targets_um([1.1, 1.0])
            with self.assertRaisesRegex(RuntimeError, "owned"):
                adapter.disconnect()
            with self.assertRaisesRegex(RuntimeError, "owned"):
                adapter.move_z_um(1.2)
            with self.assertRaisesRegex(RuntimeError, "not prepared"):
                session.move_z_um(1.2)
            session.move_z_um(1.1)
            self.assertEqual(session.read_position_sample(), {"position_um": 1.1, "position_dev": None})
            session.move_z_um(1.0)
        self.assertEqual(adapter.get_position_um(), 1.0)
        with self.assertRaisesRegex(RuntimeError, "inactive"):
            session.read_position_sample()
        with self.assertRaisesRegex(RuntimeError, "reused"):
            session.__enter__()

    def test_session_requires_connection_and_releases_lock_after_failure(self):
        adapter = SimulatedZStageAdapter()
        with self.assertRaisesRegex(RuntimeError, "not connected"):
            with adapter.z_stability_test_session():
                self.fail("unconnected session entered")
        adapter.connect()
        with adapter.z_stability_test_session() as session:
            self.assertEqual(session.get_position_um(), 0.0)

    def test_sdk_reads_overlap_move_but_not_conversions(self):
        adapter = connected_ti2()
        sdk = adapter._stage
        sdk.move_release.clear()
        samples = []
        errors = []
        with adapter.z_stability_test_session() as session:
            # Preflight and sampling are intentionally on different threads.
            self.assertEqual(session.get_position_um(), 10.0)
            session.prepare_targets_um([10.1, 10.0])
            sdk.calls.clear()

            def read_during_move():
                try:
                    self.assertTrue(sdk.move_started.wait(1.0))
                    samples.append(session.read_position_sample())
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    sdk.move_release.set()

            reader = threading.Thread(target=read_during_move)
            reader.start()
            session.move_z_um(10.1)
            reader.join(1.0)
            self.assertFalse(reader.is_alive())
            self.assertFalse(errors)
            self.assertEqual(samples, [{"position_um": 10.0, "position_dev": 1000}])
            self.assertEqual(sdk.calls, ["DataSet:start", "DataGet", "DataSet:end"])
            self.assertEqual(session.get_position_um(), 10.1)
            self.assertEqual(session.last_move_timing["clock"], "perf_counter")
            self.assertLessEqual(session.last_move_timing["started_monotonic_s"], session.last_move_timing["finished_monotonic_s"])
            self.assertEqual(session.metadata["conversion"]["um_per_device_unit"], 0.01)

    def test_invalid_conversion_fails_before_motion_and_releases_lifecycle(self):
        cases = [(0.0, "um"), (float("nan"), "um"), (-0.01, "um"), (0.01, "mm")]
        for coefficient, unit in cases:
            with self.subTest(coefficient=coefficient, unit=unit):
                adapter = connected_ti2()
                adapter._stage.coefficient, adapter._stage.unit = coefficient, unit
                with self.assertRaisesRegex(RuntimeError, "conversion"):
                    with adapter.z_stability_test_session():
                        self.fail("invalid conversion entered")
                self.assertNotIn("DataSet:start", adapter._stage.calls)
                adapter.disconnect()
                self.assertFalse(adapter.is_connected)

    def test_nonzero_offset_and_missing_raw_capability_are_rejected(self):
        sdk = FakeTi2Stage()
        sdk.dev_to_um = lambda value: value * 0.01 + 0.001
        adapter = connected_ti2(sdk)
        with self.assertRaisesRegex(RuntimeError, "validated linear"):
            with adapter.z_stability_test_session():
                self.fail("offset conversion entered")
        adapter = connected_ti2(SimpleNamespace())
        with self.assertRaisesRegex(RuntimeError, "does not support"):
            with adapter.z_stability_test_session():
                self.fail("unsupported wrapper entered")

    def test_all_targets_are_validated_before_any_motion(self):
        adapter = connected_ti2()
        with adapter.z_stability_test_session() as session:
            for bad in [float("nan"), float("inf"), -0.1, 101.0]:
                with self.subTest(target=bad):
                    with self.assertRaisesRegex(ValueError, "outside"):
                        session.prepare_targets_um([10.1, bad])
            self.assertNotIn("DataSet:start", adapter._stage.calls)
            session.prepare_targets_um([10.1])
            session.move_z_um(10.1)
            with self.assertRaisesRegex(RuntimeError, "before sampling"):
                session.prepare_targets_um([10.0])

    def test_prepare_checks_mapping_at_targets(self):
        adapter = connected_ti2()
        with adapter.z_stability_test_session() as session:
            adapter._stage.dev_to_um = lambda value: value * 0.01 + (0.001 if value == 1010 else 0.0)
            with self.assertRaisesRegex(RuntimeError, "validated linear"):
                session.prepare_targets_um([10.1])
            self.assertNotIn("DataSet:start", adapter._stage.calls)

    def test_overlapping_read_and_prepare_are_rejected(self):
        adapter = connected_ti2()
        sdk = adapter._stage
        with adapter.z_stability_test_session() as session:
            session.prepare_targets_um([10.1])
            sdk.read_started.clear()
            sdk.read_release.clear()
            reader = threading.Thread(target=session.read_position_sample)
            reader.start()
            try:
                self.assertTrue(sdk.read_started.wait(1.0))
                with self.assertRaisesRegex(RuntimeError, "Overlapping"):
                    session.read_position_sample()
                with self.assertRaisesRegex(RuntimeError, "before sampling"):
                    session.prepare_targets_um([10.0])
            finally:
                sdk.read_release.set()
                reader.join(1.0)
            self.assertFalse(reader.is_alive())

    def test_overlapping_move_and_non_owner_move_are_rejected(self):
        adapter = connected_ti2()
        errors = []
        with adapter.z_stability_test_session() as session:
            session.prepare_targets_um([10.1, 10.0])

            def nested_move():
                with self.assertRaisesRegex(RuntimeError, "Overlapping"):
                    session.move_z_um(10.0)

            adapter._stage.on_move = nested_move
            session.move_z_um(10.1)

            def other_move():
                try:
                    session.move_z_um(10.0)
                except RuntimeError as exc:
                    errors.append(str(exc))

            worker = threading.Thread(target=other_move)
            worker.start()
            worker.join(1.0)
            self.assertEqual(len(errors), 1)
            self.assertIn("owner", errors[0])

    def test_normal_operations_wait_until_session_exits(self):
        adapter = connected_ti2()
        attempted, completed = threading.Event(), threading.Event()

        def ordinary_read():
            attempted.set()
            adapter.get_position_um()
            completed.set()

        with adapter.z_stability_test_session():
            reader = threading.Thread(target=ordinary_read)
            reader.start()
            self.assertTrue(attempted.wait(1.0))
            self.assertFalse(completed.wait(0.02))
        reader.join(1.0)
        self.assertTrue(completed.is_set())

    def test_exit_waits_for_inflight_read_before_device_close(self):
        adapter = connected_ti2()
        sdk = adapter._stage
        exit_requested, read_released = threading.Event(), threading.Event()
        helper_errors = []
        with adapter.z_stability_test_session() as session:
            sdk.read_started.clear()
            sdk.read_release.clear()
            reader = threading.Thread(target=session.read_position_sample)
            reader.start()
            self.assertTrue(sdk.read_started.wait(1.0))

            def release_blocked_read():
                try:
                    self.assertTrue(exit_requested.wait(1.0))
                    self.assertFalse(read_released.wait(0.02))
                    self.assertNotIn("Close", sdk.calls)
                except BaseException as exc:
                    helper_errors.append(exc)
                finally:
                    sdk.read_release.set()
                    read_released.set()

            helper = threading.Thread(target=release_blocked_read)
            helper.start()
            exit_requested.set()
        self.assertTrue(read_released.is_set())
        adapter.disconnect()
        reader.join(1.0)
        helper.join(1.0)
        self.assertFalse(helper_errors)
        self.assertEqual(sdk.calls[-1], "Close")

    def test_move_failure_keeps_completion_timing_and_allows_prepared_return(self):
        adapter = connected_ti2()
        with adapter.z_stability_test_session() as session:
            session.prepare_targets_um([10.1, 10.0])
            adapter._stage.retcode = -7
            with self.assertRaisesRegex(RuntimeError, "retcode -7"):
                session.move_z_um(10.1)
            self.assertIn("finished_monotonic_s", session.last_move_timing)
            adapter._stage.retcode = 0
            session.move_z_um(10.0)
            self.assertEqual(session.get_position_um(), 10.0)

    def test_invalid_device_read_releases_reader_slot(self):
        adapter = connected_ti2()
        with adapter.z_stability_test_session() as session:
            adapter._stage.position_dev = float("nan")
            with self.assertRaisesRegex(RuntimeError, "invalid int32"):
                session.read_position_sample()
            adapter._stage.position_dev = 1000
            self.assertEqual(session.get_position_um(), 10.0)


def load_sdk_wrapper():
    path = Path(__file__).resolve().parents[1] / "z-scan" / "ti2_sdk.py"
    name = "test_ti2_raw_motion_sdk"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class RawSdkBoundaryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sdk = load_sdk_wrapper()

    def test_raw_calls_use_only_dataset_dataget_and_preserve_speed(self):
        sdk = self.sdk
        stage = object.__new__(sdk.Ti2Stage)
        calls = []

        def data_get(pointer):
            calls.append("DataGet")
            ctypes.cast(pointer, ctypes.POINTER(sdk.MIC_Data)).contents.iZPOSITION = 321
            return 0

        def data_set(input_pointer, output_pointer, callback_required):
            calls.append("DataSet")
            data = ctypes.cast(input_pointer, ctypes.POINTER(sdk.MIC_Data)).contents
            self.assertEqual((data.iZPOSITION, data.iZPOSITIONSpeed, data.iZPOSITIONTolerance), (322, 1, 0))
            self.assertEqual(data.uiDataUsageMask, sdk.MIC_DATA_MASK_ZPOSITION)
            self.assertTrue(callback_required)
            ctypes.cast(output_pointer, ctypes.POINTER(sdk.MIC_Data)).contents.iZPOSITION = 322
            return 0

        stage._dll = SimpleNamespace(MIC_DataGet=data_get, MIC_DataSet=data_set)
        self.assertEqual(stage.read_z_position_dev(), 321)
        self.assertEqual(stage.move_z_dev(322).final_dev, 322)
        self.assertEqual(calls, ["DataGet", "DataSet"])
        self.assertLessEqual(stage.last_z_move_timing["started_monotonic_s"], stage.last_z_move_timing["finished_monotonic_s"])

    def test_conversion_params_binding_and_unsupported_error(self):
        sdk = self.sdk
        stage = object.__new__(sdk.Ti2Stage)

        def params(mask, coefficient, size, unit):
            self.assertEqual(mask, sdk.MIC_DATA_MASK_ZPOSITION)
            self.assertGreaterEqual(size, 3)
            ctypes.cast(coefficient, ctypes.POINTER(ctypes.c_double)).contents.value = 0.01
            unit.value = "um"
            return 0

        stage._dll = SimpleNamespace(MIC_Convert_GetParams=params)
        self.assertEqual(stage.get_z_conversion_params(), (0.01, "um"))
        stage._dll = SimpleNamespace()
        with self.assertRaisesRegex(sdk.Ti2SdkError, "does not support"):
            stage.get_z_conversion_params()

    def test_failed_ordinary_move_keeps_nan_and_raw_timing(self):
        sdk = self.sdk
        stage = object.__new__(sdk.Ti2Stage)
        stage.um_to_dev = lambda value: 10
        stage._dll = SimpleNamespace(MIC_DataSet=lambda *_: -9)
        result = stage.move_z_um(0.1)
        self.assertEqual(result.retcode, -9)
        self.assertTrue(math.isnan(result.final_um))
        self.assertIn("finished_monotonic_s", stage.last_z_move_timing)

    def test_raw_sdk_exception_still_records_call_completion(self):
        sdk = self.sdk
        stage = object.__new__(sdk.Ti2Stage)

        def sdk_failure(*_):
            raise OSError("device disconnected")

        stage._dll = SimpleNamespace(MIC_DataSet=sdk_failure)
        with self.assertRaisesRegex(OSError, "disconnected"):
            stage.move_z_dev(10)
        self.assertIn("finished_monotonic_s", stage.last_z_move_timing)


if __name__ == "__main__":
    unittest.main()
