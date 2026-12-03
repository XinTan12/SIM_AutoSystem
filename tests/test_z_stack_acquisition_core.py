"""Qt-free Z-stack acquisition orchestration tests."""

from __future__ import annotations

import json
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

import numpy as np
import tifffile

from sim_control.errors import HardwareError
from sim_control.models import (
    AcquisitionBatch,
    DaqLineConfig,
    PatternPreparationResult,
    SimTaskConfig,
    ZScanConfig,
)


def _returning(config: ZScanConfig) -> ZScanConfig:
    config.return_to_initial_z = True
    return config


class _Stage:
    def __init__(
        self,
        *,
        start_um: float = 10.0,
        min_um: float = 0.0,
        max_um: float = 100.0,
        readback_offset_um: float = 0.0,
    ) -> None:
        self.is_connected = True
        self.position_um = float(start_um)
        self.min_um = float(min_um)
        self.max_um = float(max_um)
        self.readback_offset_um = float(readback_offset_um)
        self.moves: list[float] = []

    def connect(self) -> None:
        self.is_connected = True

    def get_position_um(self) -> float:
        return self.position_um

    def get_z_ranges_um(self) -> tuple[float, float]:
        return self.min_um, self.max_um

    def move_z_um(self, position_um: float) -> None:
        requested = float(position_um)
        self.moves.append(requested)
        self.position_um = requested + self.readback_offset_um


class _Camera:
    def __init__(self) -> None:
        self.disarm_count = 0

    def disarm(self) -> None:
        self.disarm_count += 1


class _Daq:
    def __init__(self) -> None:
        self.set_low_count = 0

    def set_all_low(self, _device_name: str) -> None:
        self.set_low_count += 1


class _CompleteLayerCamera(_Camera):
    def __init__(self, stage: _Stage) -> None:
        super().__init__()
        self.stage = stage
        self.read_positions: list[float] = []

    def apply_config(self, _config):
        return {}

    def arm(self, frame_count: int) -> None:
        if frame_count != 9:
            raise AssertionError("raw Z-stack must arm a complete SIM9 layer")

    def read_frame_sequence(self, frame_count: int, **_kwargs):
        z_um = self.stage.get_position_um()
        self.read_positions.append(z_um)
        frames = np.stack([
            np.full((4, 5), int(z_um * 100) + index, dtype=np.uint16)
            for index in range(frame_count)
        ])
        return frames, [float(index) for index in range(frame_count)]


class _LayerSink:
    def __init__(self, *, fail_at: int | None = None, error: Exception | None = None) -> None:
        self.fail_at = fail_at
        self.error = error or RuntimeError("sink rejected layer")
        self.submissions: list[dict[str, object]] = []

    def submit_z_layer(self, **kwargs: object) -> None:
        if self.fail_at is not None and int(kwargs["plane_index"]) == self.fail_at:
            raise self.error
        self.submissions.append(kwargs)


def _plan() -> SimpleNamespace:
    return SimpleNamespace(sample_count=1, duration_s=0.001, warnings=[], metadata={})


def _batch(task_id: str, value: int = 1, *, shape: tuple[int, ...] = (9, 4, 5), dtype=np.uint16):
    stack = np.full(shape, value, dtype=dtype)
    return AcquisitionBatch(
        task_id=task_id,
        stack=stack,
        timestamps=[float(index) for index in range(9)],
        laser_wavelength_nm=488,
        exposure_us=30_000,
        pattern_files=["formal"] * 9,
    )


class ZStackAcquisitionCoreTests(unittest.TestCase):
    def _kwargs(self, stage: _Stage, camera: _Camera, daq: _Daq, sink: _LayerSink):
        return dict(
            task=SimTaskConfig(),
            daq_config=DaqLineConfig(),
            pattern_result=PatternPreparationResult(pattern_files=["formal"] * 9),
            camera=camera,
            slm=mock.Mock(),
            daq=daq,
            stage_adapter=stage,
            z_scan_config=ZScanConfig(
                start_um=999.0,
                direction="positive_z",
                step_um=1.0,
                num_steps=2,
                return_to_initial_z=False,
            ),
            layer_sink=sink,
            waveform_builder=mock.Mock(build=mock.Mock(return_value=_plan())),
            task_id="parent-task",
        )

    def _real_layer_kwargs(self, stage, sink, *, return_enabled, num_steps=2):
        camera = _CompleteLayerCamera(stage)
        daq = _Daq()
        daq.play_waveform = lambda *_args, **_kwargs: None
        kwargs = self._kwargs(stage, camera, daq, sink)
        kwargs["slm"] = SimpleNamespace(activate_prepared_patterns=lambda: None)
        kwargs["z_scan_config"] = ZScanConfig(
            start_um=999.0, direction="center_down", step_um=1.0,
            num_steps=num_steps, return_to_initial_z=return_enabled,
        )
        return kwargs

    def test_center_down_raw_keeps_layer_and_frame_order_with_optional_or_failed_return(self) -> None:
        from sim_control.acquisition_core import run_z_stack_acquisition

        for return_enabled, return_fails in ((False, False), (True, False), (True, True)):
            with self.subTest(return_enabled=return_enabled, return_fails=return_fails):
                class ReturnFailStage(_Stage):
                    def move_z_um(self, position_um):
                        if return_fails and len(self.moves) == 3:
                            self.moves.append(float(position_um))
                            raise RuntimeError("return motor fault")
                        super().move_z_um(position_um)

                stage = ReturnFailStage()
                sink = _LayerSink()
                kwargs = self._real_layer_kwargs(stage, sink, return_enabled=return_enabled)
                result = run_z_stack_acquisition(**kwargs)

                self.assertEqual(stage.moves, [11.0, 10.0, 9.0] + ([10.0] if return_enabled else []))
                self.assertEqual(kwargs["camera"].read_positions, [11.0, 10.0, 9.0])
                self.assertEqual(result.requested_z_um, (11.0, 10.0, 9.0))
                self.assertEqual(result.measured_z_um, (11.0, 10.0, 9.0))
                self.assertEqual(result.status, "complete")
                self.assertEqual(result.completed_layers, 3)
                self.assertEqual(result.layer_shape, (9, 4, 5))
                self.assertEqual([item["requested_z_um"] for item in sink.submissions], [11.0, 10.0, 9.0])
                for plane_index, item in enumerate(sink.submissions):
                    self.assertEqual(item["plane_index"], plane_index)
                    self.assertEqual(item["batch_id"], f"parent-task:z{plane_index:04d}")
                    np.testing.assert_array_equal(item["frames"][:, 0, 0],
                                                  np.arange((11 - plane_index) * 100, (11 - plane_index) * 100 + 9))
                self.assertIs(result.return_outcome.attempted, return_enabled)
                self.assertIs(result.return_outcome.succeeded, return_enabled and not return_fails)
                self.assertGreaterEqual(kwargs["camera"].disarm_count, 4)
                self.assertGreaterEqual(kwargs["daq"].set_low_count, 4)
                if return_fails:
                    self.assertIn("return motor fault", result.return_outcome.error)

    def test_center_down_raw_cancel_or_sink_failure_keeps_only_the_accepted_prefix(self) -> None:
        from sim_control.acquisition_core import (
            ZStackAcquisitionCancelled, ZStackAcquisitionFailed, run_z_stack_acquisition,
        )

        for return_enabled in (False, True):
            for cancelled in (False, True):
                with self.subTest(return_enabled=return_enabled, cancelled=cancelled):
                    stop_event = threading.Event()
                    original = RuntimeError("writer rejected second layer")

                    class TerminalSink(_LayerSink):
                        def submit_z_layer(self, **kwargs):
                            super().submit_z_layer(**kwargs)
                            if cancelled and len(self.submissions) == 2:
                                stop_event.set()

                    stage = _Stage()
                    sink = TerminalSink(fail_at=None if cancelled else 1, error=original)
                    kwargs = self._real_layer_kwargs(stage, sink, return_enabled=return_enabled, num_steps=4)
                    expected_error = ZStackAcquisitionCancelled if cancelled else ZStackAcquisitionFailed

                    with self.assertRaises(expected_error) as caught:
                        run_z_stack_acquisition(**kwargs, stop_event=stop_event)

                    partial = caught.exception.partial_result
                    accepted = [12.0, 11.0] if cancelled else [12.0]
                    self.assertEqual(partial.requested_z_um, (12.0, 11.0, 10.0, 9.0, 8.0))
                    self.assertEqual(partial.measured_z_um, tuple(accepted))
                    self.assertEqual(partial.completed_layers, len(accepted))
                    self.assertEqual(partial.status, "cancelled" if cancelled else "failed")
                    self.assertEqual([item["requested_z_um"] for item in sink.submissions], accepted)
                    self.assertEqual(stage.moves, [12.0, 11.0] + ([10.0] if return_enabled else []))
                    self.assertIs(partial.return_outcome.succeeded, return_enabled)
                    self.assertIs(caught.exception.z_return_outcome, partial.return_outcome)
                    if not cancelled:
                        self.assertIs(caught.exception.__cause__, original)

    def test_center_down_real_writer_keeps_27_ordered_pages_after_return_failure_or_cancelled_prefix(self) -> None:
        from sim_control.acquisition_core import ZStackAcquisitionCancelled, run_z_stack_acquisition
        from sim_control.z_stack_io import SeriesWriteJob, ZStackAsyncWriter

        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled), TemporaryDirectory() as tmp:
                class ReturningStage(_Stage):
                    def move_z_um(self, position_um):
                        if not cancelled and len(self.moves) == 3:
                            self.moves.append(float(position_um))
                            raise RuntimeError("return motor fault")
                        super().move_z_um(position_um)

                stage = ReturningStage()
                stop_event = threading.Event()
                output_path = Path(tmp) / "center-down.tif"
                writer = ZStackAsyncWriter()

                def cancel_after_second_layer(event, payload):
                    if cancelled and event == "z_stack_layer_accepted" and payload["plane_index"] == 1:
                        stop_event.set()

                try:
                    writer.begin_job(SeriesWriteJob(
                        "parent-task", "zstack", output_path, 3, (4, 5), 488, 30_000, "formal",
                    ))
                    kwargs = self._real_layer_kwargs(stage, writer, return_enabled=True)
                    if cancelled:
                        with self.assertRaises(ZStackAcquisitionCancelled) as caught:
                            run_z_stack_acquisition(**kwargs, stop_event=stop_event,
                                                    on_status=cancel_after_second_layer)
                        result = caught.exception.partial_result
                    else:
                        result = run_z_stack_acquisition(**kwargs)
                    terminal = writer.finalize(result.status)
                finally:
                    writer.shutdown()

                completed = 2 if cancelled else 3
                self.assertEqual(result.completed_layers, completed)
                self.assertEqual(terminal.completed_layers, completed)
                self.assertEqual(terminal.outcome, "cancelled" if cancelled else "complete")
                self.assertIs(result.return_outcome.succeeded, cancelled)
                expected_path = Path(tmp) / ("center-down.partial-z2of3.tif" if cancelled else "center-down.tif")
                self.assertEqual(terminal.output_paths, (expected_path,))
                with tifffile.TiffFile(expected_path) as tif:
                    self.assertEqual(len(tif.pages), completed * 9)
                    for page_index, page in enumerate(tif.pages):
                        plane_index, frame_index = divmod(page_index, 9)
                        metadata = json.loads(page.description)
                        expected_z = (11.0, 10.0, 9.0)[plane_index]
                        self.assertEqual(metadata["plane_index"], plane_index)
                        self.assertEqual(metadata["frame_index"], frame_index)
                        self.assertEqual(metadata["requested_z_um"], expected_z)
                        self.assertEqual(metadata["measured_z_um"], expected_z)
                        self.assertEqual(int(page.asarray()[0, 0]), int(expected_z * 100) + frame_index)

    def test_captures_exactly_one_valid_sim9_batch_per_requested_layer(self) -> None:
        from sim_control.acquisition_core import run_z_stack_acquisition

        stage = _Stage(readback_offset_um=0.005)
        camera = _Camera()
        daq = _Daq()
        sink = _LayerSink()
        calls: list[dict[str, object]] = []
        statuses: list[tuple[str, dict[str, object]]] = []

        def fake_single(**kwargs):
            calls.append(kwargs)
            return _batch(str(kwargs["task_id"]), value=len(calls))

        with mock.patch("sim_control.acquisition_core.run_single_acquisition", side_effect=fake_single):
            result = run_z_stack_acquisition(
                **self._kwargs(stage, camera, daq, sink),
                on_status=lambda event, payload: statuses.append((event, payload)),
            )

        self.assertEqual(len(calls), 3)
        self.assertEqual(stage.moves, [10.0, 11.0, 12.0])
        self.assertEqual(result.requested_z_um, (10.0, 11.0, 12.0))
        self.assertEqual(result.measured_z_um, (10.005, 11.005, 12.005))
        self.assertEqual(result.completed_layers, 3)
        self.assertEqual(result.total_layers, 3)
        self.assertEqual(result.layer_shape, (9, 4, 5))
        self.assertEqual(result.status, "complete")
        self.assertEqual(result.output_paths, ())
        self.assertFalse(hasattr(result, "stack"))
        self.assertEqual(
            [str(call["task_id"]) for call in calls],
            ["parent-task:z0000", "parent-task:z0001", "parent-task:z0002"],
        )
        self.assertTrue(all(call["z_scan_config"] is None for call in calls))
        self.assertEqual(len(sink.submissions), 3)
        for plane_index, submission in enumerate(sink.submissions):
            frames = submission["frames"]
            self.assertIsInstance(frames, np.ndarray)
            self.assertEqual(frames.shape, (9, 4, 5))
            self.assertEqual(frames.dtype, np.uint16)
            self.assertEqual(submission["plane_index"], plane_index)
            self.assertEqual(submission["batch_id"], f"parent-task:z{plane_index:04d}")
        accepted = [payload for event, payload in statuses if event == "z_stack_layer_accepted"]
        self.assertEqual(len(accepted), 3)
        self.assertEqual(accepted[1]["parent_task_id"], "parent-task")
        self.assertEqual(accepted[1]["plane_index"], 1)
        self.assertEqual(accepted[1]["requested_z_um"], 11.0)
        self.assertEqual(accepted[1]["measured_z_um"], 11.005)
        self.assertEqual(accepted[1]["layer_shape"], [9, 4, 5])

    def test_waits_for_sink_acceptance_before_starting_the_next_layer(self) -> None:
        from sim_control.acquisition_core import run_z_stack_acquisition

        order: list[str] = []
        stage = _Stage()
        camera = _Camera()
        daq = _Daq()

        class OrderedSink(_LayerSink):
            def submit_z_layer(self, **kwargs: object) -> None:
                order.append(f"sink-{kwargs['plane_index']}")
                super().submit_z_layer(**kwargs)

        sink = OrderedSink()

        def fake_single(**kwargs):
            order.append(f"capture-{len(order) // 2}")
            return _batch(str(kwargs["task_id"]))

        with mock.patch("sim_control.acquisition_core.run_single_acquisition", side_effect=fake_single):
            run_z_stack_acquisition(**self._kwargs(stage, camera, daq, sink))

        self.assertEqual(order, ["capture-0", "sink-0", "capture-1", "sink-1", "capture-2", "sink-2"])

    def test_sink_failure_preserves_original_error_and_reports_only_accepted_layers(self) -> None:
        from sim_control.acquisition_core import ZStackAcquisitionFailed, run_z_stack_acquisition

        original = RuntimeError("bounded queue rejected layer")
        stage = _Stage(readback_offset_um=0.005)
        camera = _Camera()
        daq = _Daq()
        sink = _LayerSink(fail_at=1, error=original)

        with mock.patch(
            "sim_control.acquisition_core.run_single_acquisition",
            side_effect=lambda **kwargs: _batch(str(kwargs["task_id"])),
        ):
            with self.assertRaises(ZStackAcquisitionFailed) as caught:
                run_z_stack_acquisition(**self._kwargs(stage, camera, daq, sink))

        self.assertIs(caught.exception.__cause__, original)
        partial = caught.exception.partial_result
        self.assertEqual(partial.status, "failed")
        self.assertEqual(partial.completed_layers, 1)
        self.assertEqual(partial.measured_z_um, (10.005,))
        self.assertEqual(stage.moves, [10.0, 11.0])
        self.assertGreaterEqual(camera.disarm_count, 1)
        self.assertGreaterEqual(daq.set_low_count, 1)

    def test_completed_background_writer_failure_is_checked_before_next_stage_move(self) -> None:
        from sim_control.acquisition_core import ZStackAcquisitionFailed, run_z_stack_acquisition

        original = RuntimeError("background writer failed after accepting plane 0")
        stage = _Stage()
        camera = _Camera()
        daq = _Daq()

        class HealthCheckedSink(_LayerSink):
            def __init__(self) -> None:
                super().__init__()
                self.health_checks = 0

            def check_health(self) -> None:
                self.health_checks += 1
                if self.health_checks == 2:
                    raise original

        sink = HealthCheckedSink()
        with mock.patch(
            "sim_control.acquisition_core.run_single_acquisition",
            side_effect=lambda **kwargs: _batch(str(kwargs["task_id"])),
        ):
            with self.assertRaises(ZStackAcquisitionFailed) as caught:
                run_z_stack_acquisition(**self._kwargs(stage, camera, daq, sink))

        self.assertIs(caught.exception.__cause__, original)
        self.assertEqual(caught.exception.partial_result.completed_layers, 1)
        self.assertEqual(stage.moves, [10.0])
        self.assertEqual(len(sink.submissions), 1)

    def test_stop_after_an_accepted_layer_reports_partial_cancel_and_leaves_current_z(self) -> None:
        from sim_control.acquisition_core import (
            AcquisitionCancelled,
            ZStackAcquisitionCancelled,
            run_z_stack_acquisition,
        )

        stop_event = threading.Event()
        stage = _Stage()
        camera = _Camera()
        daq = _Daq()

        class CancellingSink(_LayerSink):
            def submit_z_layer(self, **kwargs: object) -> None:
                super().submit_z_layer(**kwargs)
                stop_event.set()

        sink = CancellingSink()
        with mock.patch(
            "sim_control.acquisition_core.run_single_acquisition",
            side_effect=lambda **kwargs: _batch(str(kwargs["task_id"])),
        ):
            with self.assertRaises(ZStackAcquisitionCancelled) as caught:
                run_z_stack_acquisition(
                    **self._kwargs(stage, camera, daq, sink),
                    stop_event=stop_event,
                )

        self.assertIsInstance(caught.exception, AcquisitionCancelled)
        partial = caught.exception.partial_result
        self.assertEqual(partial.status, "cancelled")
        self.assertEqual(partial.completed_layers, 1)
        self.assertEqual(partial.measured_z_um, (10.0,))
        self.assertEqual(stage.moves, [10.0])
        self.assertEqual(stage.get_position_um(), 10.0)
        self.assertGreaterEqual(camera.disarm_count, 1)
        self.assertGreaterEqual(daq.set_low_count, 1)

    def test_sink_failure_during_cancel_is_failed_and_complete_layer_submission_ignores_stop(self) -> None:
        from sim_control.acquisition_core import ZStackAcquisitionFailed, run_z_stack_acquisition

        stop_event = threading.Event()
        sink_error = RuntimeError("writer cancelled while waiting for queue space")
        stage = _Stage()
        camera = _Camera()
        daq = _Daq()

        class StopAwareSink(_LayerSink):
            def submit_z_layer(self, **kwargs: object) -> None:
                self.submissions.append(kwargs)
                if int(kwargs["plane_index"]) == 1:
                    stop_event.set()
                    raise sink_error

        sink = StopAwareSink()
        with mock.patch(
            "sim_control.acquisition_core.run_single_acquisition",
            side_effect=lambda **kwargs: _batch(str(kwargs["task_id"])),
        ):
            with self.assertRaises(ZStackAcquisitionFailed) as caught:
                run_z_stack_acquisition(
                    **self._kwargs(stage, camera, daq, sink),
                    stop_event=stop_event,
                )

        self.assertIs(caught.exception.__cause__, sink_error)
        self.assertEqual(caught.exception.partial_result.status, "failed")
        self.assertEqual(caught.exception.partial_result.completed_layers, 1)
        self.assertIsNone(sink.submissions[0]["stop_event"])

    def test_invalid_layer_shape_or_dtype_is_rejected_before_sink_acceptance(self) -> None:
        from sim_control.acquisition_core import ZStackAcquisitionFailed, run_z_stack_acquisition

        invalid_arrays = [
            ((8, 4, 5), np.uint16),
            ((9, 4, 5), np.float32),
        ]
        for shape, dtype in invalid_arrays:
            with self.subTest(shape=shape, dtype=dtype):
                stage = _Stage()
                camera = _Camera()
                daq = _Daq()
                sink = _LayerSink()
                with mock.patch(
                    "sim_control.acquisition_core.run_single_acquisition",
                    side_effect=lambda **kwargs: _batch(str(kwargs["task_id"]), shape=shape, dtype=dtype),
                ):
                    with self.assertRaises(ZStackAcquisitionFailed) as caught:
                        run_z_stack_acquisition(**self._kwargs(stage, camera, daq, sink))

                self.assertIsInstance(caught.exception.__cause__, HardwareError)
                self.assertEqual(caught.exception.partial_result.completed_layers, 0)
                self.assertEqual(sink.submissions, [])

    def test_out_of_range_preflight_fails_before_motion_or_hardware_use(self) -> None:
        from sim_control.acquisition_core import run_z_stack_acquisition

        stage = _Stage(start_um=0.0, min_um=0.0, max_um=1.0)
        camera = _Camera()
        daq = _Daq()
        sink = _LayerSink()
        kwargs = self._kwargs(stage, camera, daq, sink)
        kwargs["z_scan_config"] = ZScanConfig(
            start_um=None,
            step_um=2.0,
            num_steps=1,
            return_to_initial_z=False,
        )

        with mock.patch("sim_control.acquisition_core.run_single_acquisition") as single:
            with self.assertRaises(HardwareError):
                run_z_stack_acquisition(**kwargs)

        single.assert_not_called()
        self.assertEqual(stage.moves, [])
        self.assertEqual(camera.disarm_count, 0)
        self.assertEqual(daq.set_low_count, 0)
        self.assertEqual(sink.submissions, [])

    def test_return_enabled_restores_initial_z_after_cleanup_and_keeps_full_result(self) -> None:
        from sim_control.acquisition_core import run_z_stack_acquisition

        order: list[str] = []

        class OrderedStage(_Stage):
            def move_z_um(self, position_um: float) -> None:
                order.append(f"stage-{float(position_um):.1f}")
                super().move_z_um(position_um)

        class OrderedCamera(_Camera):
            def disarm(self) -> None:
                order.append("camera-disarm")
                super().disarm()

        class OrderedDaq(_Daq):
            def set_all_low(self, device_name: str) -> None:
                order.append("daq-low")
                super().set_all_low(device_name)

        stage = OrderedStage()
        camera = OrderedCamera()
        daq = OrderedDaq()
        sink = _LayerSink()
        kwargs = self._kwargs(stage, camera, daq, sink)
        kwargs["z_scan_config"] = _returning(kwargs["z_scan_config"])

        with mock.patch(
            "sim_control.acquisition_core.run_single_acquisition",
            side_effect=lambda **call: _batch(str(call["task_id"])),
        ):
            result = run_z_stack_acquisition(**kwargs)

        self.assertEqual(stage.moves, [10.0, 11.0, 12.0, 10.0])
        return_index = len(order) - 1
        self.assertEqual(order[return_index], "stage-10.0")
        self.assertLess(order.index("camera-disarm"), return_index)
        self.assertLess(order.index("daq-low"), return_index)
        self.assertEqual(result.completed_layers, 3)
        self.assertEqual(len(sink.submissions), 3)
        self.assertTrue(result.return_outcome.succeeded)
        self.assertEqual(result.return_outcome.target_z_um, 10.0)
        self.assertEqual(result.return_outcome.final_z_um, 10.0)

    def test_return_enabled_ignores_stop_and_is_in_cancelled_partial_result(self) -> None:
        from sim_control.acquisition_core import (
            ZStackAcquisitionCancelled,
            run_z_stack_acquisition,
        )

        stop_event = threading.Event()
        stage = _Stage()
        camera = _Camera()
        daq = _Daq()

        class CancellingSink(_LayerSink):
            def submit_z_layer(self, **kwargs: object) -> None:
                super().submit_z_layer(**kwargs)
                stop_event.set()

        sink = CancellingSink()
        kwargs = self._kwargs(stage, camera, daq, sink)
        kwargs["z_scan_config"] = _returning(kwargs["z_scan_config"])

        with mock.patch(
            "sim_control.acquisition_core.run_single_acquisition",
            side_effect=lambda **call: _batch(str(call["task_id"])),
        ):
            with self.assertRaises(ZStackAcquisitionCancelled) as caught:
                run_z_stack_acquisition(**kwargs, stop_event=stop_event)

        self.assertEqual(stage.moves, [10.0, 10.0])
        partial = caught.exception.partial_result
        self.assertEqual(partial.completed_layers, 1)
        self.assertTrue(partial.return_outcome.requested)
        self.assertTrue(partial.return_outcome.attempted)
        self.assertTrue(partial.return_outcome.succeeded)
        self.assertIs(caught.exception.z_return_outcome, partial.return_outcome)

    def test_return_enabled_is_in_failed_partial_result_without_masking_cause(self) -> None:
        from sim_control.acquisition_core import (
            ZStackAcquisitionFailed,
            run_z_stack_acquisition,
        )

        original = RuntimeError("writer failed")
        stage = _Stage()
        camera = _Camera()
        daq = _Daq()
        sink = _LayerSink(fail_at=1, error=original)
        kwargs = self._kwargs(stage, camera, daq, sink)
        kwargs["z_scan_config"] = _returning(kwargs["z_scan_config"])

        with mock.patch(
            "sim_control.acquisition_core.run_single_acquisition",
            side_effect=lambda **call: _batch(str(call["task_id"])),
        ):
            with self.assertRaises(ZStackAcquisitionFailed) as caught:
                run_z_stack_acquisition(**kwargs)

        self.assertIs(caught.exception.__cause__, original)
        self.assertEqual(stage.moves, [10.0, 11.0, 10.0])
        partial = caught.exception.partial_result
        self.assertEqual(partial.status, "failed")
        self.assertEqual(partial.completed_layers, 1)
        self.assertTrue(partial.return_outcome.succeeded)
        self.assertIs(caught.exception.z_return_outcome, partial.return_outcome)

    def test_return_failure_does_not_discard_completed_layers(self) -> None:
        from sim_control.acquisition_core import run_z_stack_acquisition

        class ReturnFailStage(_Stage):
            def move_z_um(self, position_um: float) -> None:
                requested = float(position_um)
                if len(self.moves) >= 3 and requested == 10.0:
                    self.moves.append(requested)
                    raise RuntimeError("return motor fault")
                super().move_z_um(requested)

        stage = ReturnFailStage()
        camera = _Camera()
        daq = _Daq()
        sink = _LayerSink()
        kwargs = self._kwargs(stage, camera, daq, sink)
        kwargs["z_scan_config"] = _returning(kwargs["z_scan_config"])

        with mock.patch(
            "sim_control.acquisition_core.run_single_acquisition",
            side_effect=lambda **call: _batch(str(call["task_id"])),
        ):
            result = run_z_stack_acquisition(**kwargs)

        self.assertEqual(result.status, "complete")
        self.assertEqual(result.completed_layers, 3)
        self.assertEqual(len(sink.submissions), 3)
        self.assertTrue(result.return_outcome.attempted)
        self.assertFalse(result.return_outcome.succeeded)
        self.assertIn("return motor fault", result.return_outcome.error)


class RunSingleAutofocusPreflightTests(unittest.TestCase):
    def test_out_of_range_autofocus_fails_before_run_z_scan_or_hardware_actions(self) -> None:
        from sim_control.acquisition_core import run_single_acquisition

        stage = _Stage(start_um=0.0, min_um=0.0, max_um=1.0)
        camera = mock.Mock()
        slm = mock.Mock()
        daq = mock.Mock()
        builder = mock.Mock()
        builder.build.return_value = _plan()

        with mock.patch("sim_control.acquisition_core.run_z_scan") as run_z_scan:
            with self.assertRaises(HardwareError):
                run_single_acquisition(
                    task=SimTaskConfig(),
                    daq_config=DaqLineConfig(),
                    pattern_result=PatternPreparationResult(
                        handles=[-1],
                        metadata={"mode": "running_order", "running_order_index": 3},
                    ),
                    camera=camera,
                    slm=slm,
                    daq=daq,
                    waveform_builder=builder,
                    stage_adapter=stage,
                    z_scan_config=ZScanConfig(
                        enabled=True,
                        start_um=None,
                        step_um=2.0,
                        num_steps=1,
                        return_to_initial_z=False,
                    ),
                    z_scan_pattern_result=PatternPreparationResult(handles=[-1]),
                )

        run_z_scan.assert_not_called()
        self.assertEqual(stage.moves, [])
        camera.apply_config.assert_not_called()
        camera.arm.assert_not_called()
        daq.play_waveform.assert_not_called()


if __name__ == "__main__":
    unittest.main()
