"""Per-plane autofocus diagnostics for the Qt-free Z-scan core."""

from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

from sim_control.errors import HardwareError
from sim_control.models import (
    CameraConfig,
    DaqLineConfig,
    PatternPreparationResult,
    SimTaskConfig,
    TimingConfig,
    ZScanConfig,
)


def _returning(config: ZScanConfig) -> ZScanConfig:
    config.return_to_initial_z = True
    return config


class _MeasuredStage:
    def __init__(self, *, offset_um: float = 0.005) -> None:
        self.is_connected = True
        self.position_um = 0.0
        self.offset_um = float(offset_um)
        self.moves: list[float] = []

    def connect(self) -> None:
        self.is_connected = True

    def get_position_um(self) -> float:
        return self.position_um

    def get_z_ranges_um(self) -> tuple[float, float]:
        return -10.0, 10.0

    def move_z_um(self, position_um: float) -> None:
        requested = float(position_um)
        self.moves.append(requested)
        if requested in (0.0, 1.0, 2.0):
            self.position_um = requested + self.offset_um
        else:
            self.position_um = requested


class _FocusCamera:
    def __init__(self, stage: _MeasuredStage, timestamp_lists: list[list[float]] | None = None) -> None:
        self.stage = stage
        self.timestamp_lists = timestamp_lists or [[101.0], [102.0], [103.0]]
        self.read_count = 0
        self.disarm_count = 0

    def is_connected(self) -> bool:
        return True

    def apply_config(self, _config: CameraConfig) -> dict[str, float]:
        return {"timing_readout_time_s": 0.0}

    def arm(self, _frame_count: int) -> None:
        return None

    def disarm(self) -> None:
        self.disarm_count += 1

    def read_frame_sequence(self, *_args, **_kwargs):
        timestamps = self.timestamp_lists[self.read_count]
        self.read_count += 1
        value = int(round(self.stage.get_position_um() * 100)) + 100
        return np.full((1, 4, 5), value, dtype=np.uint16), timestamps


class _Slm:
    def __init__(self) -> None:
        self.selected: list[int] = []

    def is_connected(self) -> bool:
        return True

    def list_running_orders(self):
        return [(3, "488_1.75_2d_30ms"), (7, "488_1.75_2d_zscan3p_8ms")]

    def select_running_order(self, index: int):
        self.selected.append(int(index))
        return {"ro_index": int(index)}

    def activate_prepared_patterns(self) -> None:
        return None


class _Daq:
    def __init__(self) -> None:
        self.low_count = 0

    def play_waveform(self, *_args, **_kwargs) -> None:
        return None

    def set_all_low(self, _device_name: str) -> None:
        self.low_count += 1


def _zscan_kwargs(stage: _MeasuredStage, camera: _FocusCamera, daq: _Daq):
    return dict(
        stage_adapter=stage,
        camera_adapter=camera,
        slm_adapter=_Slm(),
        daq_adapter=daq,
        daq_config=DaqLineConfig(),
        camera_config=CameraConfig(exposure_us=30_000),
        timing=TimingConfig(),
        z_scan_config=ZScanConfig(
            start_um=None,
            step_um=1.0,
            num_steps=2,
            exposure_preset_ms=8,
            return_to_initial_z=False,
        ),
        task_id="focus-parent",
        laser_wavelength_nm=561,
    )


def _recorded_autofocus_hardware(
    *, fail_on_move: int | None = None,
    final_error: Exception | None = None, focus_error: Exception | None = None,
):
    """Hardware-only fakes; scan planning, SML, waveforms and orchestration stay real."""
    trace = []

    class Stage(_MeasuredStage):
        def __init__(self):
            super().__init__(offset_um=0.0)
            self.position_um = 5.0
            self.anchor_reads = 0

        def get_position_um(self):
            if not self.moves:
                self.anchor_reads += 1
            return super().get_position_um()

        def move_z_um(self, position_um):
            trace.append(("move", float(position_um)))
            if len(self.moves) + 1 == fail_on_move:
                self.moves.append(float(position_um))
                raise RuntimeError("return motor fault")
            super().move_z_um(position_um)

    class Camera(_FocusCamera):
        def __init__(self, stage):
            super().__init__(stage)
            self.read_positions = []

        def apply_config(self, config):
            trace.append(("camera-config", int(config.exposure_us)))
            return super().apply_config(config)

        def arm(self, frame_count):
            trace.append(("arm", int(frame_count)))

        def disarm(self):
            trace.append(("disarm",))
            super().disarm()

        def read_frame_sequence(self, frame_count, **kwargs):
            z_um = self.stage.get_position_um()
            trace.append(("read", int(frame_count), z_um))
            self.read_positions.append((int(frame_count), z_um))
            if frame_count == 1:
                if focus_error is not None and self.read_count == 1:
                    raise focus_error
                return super().read_frame_sequence(frame_count, **kwargs)
            if final_error is not None:
                raise final_error
            frames = np.stack([
                np.full((4, 5), int(z_um * 100) + index, dtype=np.uint16)
                for index in range(frame_count)
            ])
            return frames, [float(index) for index in range(frame_count)]

    class Slm(_Slm):
        def list_running_orders(self):
            return [(3, "488_1.75_2d_10ms"), (7, "488_1.75_2d_zscan3p_8ms")]

        def select_running_order(self, index):
            trace.append(("select-ro", int(index)))
            return super().select_running_order(index)

    class Daq(_Daq):
        def set_all_low(self, device_name):
            trace.append(("daq-low",))
            super().set_all_low(device_name)

    stage = Stage()
    return SimpleNamespace(stage=stage, camera=Camera(stage), slm=Slm(), daq=Daq(), trace=trace)


class CenterDirectionWorkflowTests(unittest.TestCase):
    def _invoke(self, rig, config, *, formal=False, stop_event=None, on_status=None, records=None):
        from sim_control.acquisition_core import run_single_acquisition
        from sim_control.z_scan_core import run_z_scan_autofocus

        common = dict(
            daq_config=DaqLineConfig(),
            stage_adapter=rig.stage,
            z_scan_config=config,
            task_id="center-focus",
            stop_event=stop_event,
            on_status=on_status or (lambda *_args: None),
            on_focus_frame=records.append if records is not None else None,
        )
        camera_config = CameraConfig(exposure_us=10_000)
        if formal:
            return run_single_acquisition(
                **common,
                task=SimTaskConfig(camera=camera_config),
                pattern_result=PatternPreparationResult(
                    pattern_files=["formal"] * 9,
                    handles=[-1],
                    metadata={"mode": "running_order", "running_order_index": 3},
                ),
                z_scan_pattern_result=PatternPreparationResult(
                    handles=[-1], metadata={"mode": "running_order", "running_order_index": 7},
                ),
                camera=rig.camera, slm=rig.slm, daq=rig.daq,
            )
        return run_z_scan_autofocus(
            **common,
            camera_adapter=rig.camera, slm_adapter=rig.slm, daq_adapter=rig.daq,
            camera_config=camera_config,
            timing=TimingConfig(),
            keep_captured_stack=True,
        )

    def _assert_safe_return(self, trace):
        return_index = len(trace) - 1
        self.assertEqual(trace[return_index], ("move", 5.0))
        for event in (("disarm",), ("daq-low",), ("select-ro", 3), ("camera-config", 10_000)):
            last_index = max(index for index, item in enumerate(trace) if item == event)
            self.assertLess(last_index, return_index)

    def test_test_autofocus_keeps_center_scan_order_and_first_tied_layer_with_optional_return(self):
        for direction, positions in (("center", [4.0, 5.0, 6.0]), ("center_down", [6.0, 5.0, 4.0])):
            for return_enabled, return_fails in ((False, False), (True, False), (True, True)):
                with self.subTest(direction=direction, return_enabled=return_enabled, return_fails=return_fails):
                    rig = _recorded_autofocus_hardware(fail_on_move=5 if return_fails else None)
                    records = []
                    config = ZScanConfig(direction=direction, step_um=1.0, num_steps=2,
                                         return_to_initial_z=return_enabled)

                    result = self._invoke(rig, config, records=records)

                    self.assertEqual(rig.stage.anchor_reads, 1)
                    self.assertEqual(rig.stage.moves, positions + [positions[0]] + ([5.0] if return_enabled else []))
                    self.assertEqual(rig.camera.read_positions, [(1, z_um) for z_um in positions])
                    self.assertEqual([record.plane_index for record in records], [0, 1, 2])
                    self.assertEqual([record.requested_z_um for record in records], positions)
                    self.assertEqual([record.measured_z_um for record in records], positions)
                    self.assertEqual([record.timestamp for record in records], [101.0, 102.0, 103.0])
                    self.assertEqual([point.z_um for point in result.focus_curve], positions)
                    self.assertEqual([point.focus_score for point in result.focus_curve], [0.0] * 3)
                    self.assertEqual(result.best_z_um, positions[0])
                    np.testing.assert_array_equal(
                        result.captured_stack[:, 0, 0],
                        [int(z_um * 100) + 100 for z_um in positions],
                    )
                    self.assertIs(result.return_outcome.succeeded, return_enabled and not return_fails)
                    if return_enabled:
                        self._assert_safe_return(rig.trace)
                    if return_fails:
                        self.assertIn("return motor fault", result.return_outcome.error)

    def test_formal_center_down_captures_at_best_layer_before_return_and_keeps_batch_on_return_failure(self):
        for return_enabled, return_fails in ((False, False), (True, False), (True, True)):
            with self.subTest(return_enabled=return_enabled, return_fails=return_fails):
                rig = _recorded_autofocus_hardware(fail_on_move=5 if return_fails else None)
                records = []
                statuses = []
                config = ZScanConfig(direction="center_down", step_um=1.0, num_steps=2,
                                     return_to_initial_z=return_enabled)

                batch = self._invoke(
                    rig, config, formal=True, records=records,
                    on_status=lambda event, payload: statuses.append((event, payload)),
                )

                self.assertEqual(rig.stage.anchor_reads, 1)
                self.assertEqual(rig.camera.read_positions, [(1, 6.0), (1, 5.0), (1, 4.0), (9, 6.0)])
                self.assertEqual(rig.stage.moves, [6.0, 5.0, 4.0, 6.0] + ([5.0] if return_enabled else []))
                self.assertEqual([record.requested_z_um for record in records], [6.0, 5.0, 4.0])
                self.assertEqual(batch.stack.shape, (9, 4, 5))
                self.assertEqual(batch.stack.dtype, np.uint16)
                np.testing.assert_array_equal(batch.stack[:, 0, 0], np.arange(600, 609))
                self.assertEqual(batch.metadata["z_scan"]["best_z_um"], 6.0)
                self.assertEqual(batch.metadata["z_scan"]["focus_curve"], [(6.0, 0.0), (5.0, 0.0), (4.0, 0.0)])
                outcome = batch.metadata["z_scan"]["return_outcome"]
                self.assertIs(outcome["attempted"], return_enabled)
                self.assertIs(outcome["succeeded"], return_enabled and not return_fails)
                self.assertEqual(outcome["final_z_um"], 5.0 if return_enabled and not return_fails else 6.0)
                if return_enabled:
                    self._assert_safe_return(rig.trace)
                    self.assertLess(rig.trace.index(("read", 9, 6.0)), len(rig.trace) - 1)
                self.assertEqual(sum(event == "z_scan_return_failed" for event, _ in statuses), int(return_fails))
                self.assertIn("acquisition_complete", [event for event, _ in statuses])

    def test_center_down_autofocus_cancel_preserves_prefix_and_cleans_up_before_optional_return(self):
        from sim_control.acquisition_core import AcquisitionCancelled
        from sim_control.z_scan_core import ZScanCancelled

        for formal in (False, True):
            for return_enabled in (False, True):
                with self.subTest(formal=formal, return_enabled=return_enabled):
                    rig = _recorded_autofocus_hardware()
                    stop_event = threading.Event()
                    records = []
                    config = ZScanConfig(direction="center_down", step_um=1.0, num_steps=2,
                                         return_to_initial_z=return_enabled)

                    def cancel_after_first_plane(event, _payload):
                        if event == "z_scan_progress":
                            stop_event.set()

                    with self.assertRaises(AcquisitionCancelled if formal else ZScanCancelled) as caught:
                        self._invoke(rig, config, formal=formal, stop_event=stop_event,
                                     on_status=cancel_after_first_plane, records=records)

                    self.assertTrue(stop_event.is_set())
                    self.assertEqual(rig.camera.read_positions, [(1, 6.0)])
                    self.assertEqual([record.requested_z_um for record in records], [6.0])
                    self.assertEqual(rig.stage.moves, [6.0] + ([5.0] if return_enabled else []))
                    self.assertIs(caught.exception.z_return_outcome.succeeded, return_enabled)
                    if return_enabled:
                        self._assert_safe_return(rig.trace)

    def test_center_down_final_capture_failure_preserves_primary_error_even_if_return_also_fails(self):
        for return_enabled, return_fails in ((False, False), (True, False), (True, True)):
            with self.subTest(return_enabled=return_enabled, return_fails=return_fails):
                original = RuntimeError("final SIM9 failed")
                rig = _recorded_autofocus_hardware(
                    final_error=original, fail_on_move=5 if return_fails else None,
                )
                records = []
                config = ZScanConfig(direction="center_down", step_um=1.0, num_steps=2,
                                     return_to_initial_z=return_enabled)

                with self.assertRaises(RuntimeError) as caught:
                    self._invoke(rig, config, formal=True, records=records)

                self.assertIs(caught.exception, original)
                self.assertEqual([record.requested_z_um for record in records], [6.0, 5.0, 4.0])
                self.assertEqual(rig.camera.read_positions[-1], (9, 6.0))
                self.assertEqual(rig.stage.moves, [6.0, 5.0, 4.0, 6.0] + ([5.0] if return_enabled else []))
                outcome = caught.exception.z_return_outcome
                self.assertIs(outcome.attempted, return_enabled)
                self.assertIs(outcome.succeeded, return_enabled and not return_fails)
                if return_enabled:
                    self._assert_safe_return(rig.trace)
                if return_fails:
                    self.assertIn("return motor fault", outcome.error)

    def test_center_down_focus_capture_failure_preserves_records_and_primary_error(self):
        for formal in (False, True):
            for return_enabled in (False, True):
                with self.subTest(formal=formal, return_enabled=return_enabled):
                    original = RuntimeError("second focus frame failed")
                    rig = _recorded_autofocus_hardware(focus_error=original)
                    records = []
                    config = ZScanConfig(
                        direction="center_down", step_um=1.0, num_steps=2,
                        return_to_initial_z=return_enabled,
                    )

                    with self.assertRaises(RuntimeError) as caught:
                        self._invoke(rig, config, formal=formal, records=records)

                    self.assertIs(caught.exception, original)
                    self.assertEqual([record.requested_z_um for record in records], [6.0])
                    self.assertEqual(rig.camera.read_positions, [(1, 6.0), (1, 5.0)])
                    self.assertEqual(rig.stage.moves, [6.0, 5.0] + ([5.0] if return_enabled else []))
                    self.assertIs(caught.exception.z_return_outcome.succeeded, return_enabled)
                    if return_enabled:
                        self._assert_safe_return(rig.trace)


class FocusFrameRecordTests(unittest.TestCase):
    def test_records_requested_and_measured_positions_and_uses_measured_tie_first(self) -> None:
        from sim_control.z_scan_core import run_z_scan

        stage = _MeasuredStage()
        camera = _FocusCamera(stage)
        daq = _Daq()
        records = []
        statuses = []

        with mock.patch("sim_control.z_scan_core.sum_modified_laplacian", side_effect=[5.0, 5.0, 1.0]):
            result = run_z_scan(
                **_zscan_kwargs(stage, camera, daq),
                on_focus_frame=records.append,
                on_status=lambda event, payload: statuses.append((event, payload)),
            )

        self.assertEqual(len(records), 3)
        self.assertEqual([record.task_id for record in records], ["focus-parent"] * 3)
        self.assertEqual([record.plane_index for record in records], [0, 1, 2])
        self.assertEqual([record.total_layers for record in records], [3, 3, 3])
        self.assertEqual([record.requested_z_um for record in records], [0.0, 1.0, 2.0])
        self.assertEqual([record.measured_z_um for record in records], [0.005, 1.005, 2.005])
        self.assertEqual([record.wavelength_nm for record in records], [561, 561, 561])
        self.assertEqual([record.exposure_actual_us for record in records], [7_884, 7_884, 7_884])
        self.assertEqual([record.timestamp for record in records], [101.0, 102.0, 103.0])
        self.assertEqual([record.score for record in records], [5.0, 5.0, 1.0])
        self.assertTrue(all(record.frame.dtype == np.uint16 for record in records))
        self.assertTrue(all(record.frame.shape == (4, 5) for record in records))
        self.assertTrue(all(not record.frame.flags.writeable for record in records))
        self.assertEqual([point.z_um for point in result.focus_curve], [0.005, 1.005, 2.005])
        self.assertEqual(result.best_z_um, 0.005)
        self.assertEqual(stage.moves, [0.0, 1.0, 2.0, 0.005])
        self.assertIsNone(result.captured_stack)
        progress = [payload for event, payload in statuses if event == "z_scan_progress"]
        self.assertEqual(progress[0]["task_id"], "focus-parent")
        self.assertEqual(progress[0]["plane_index"], 0)
        self.assertEqual(progress[0]["requested_z_um"], 0.0)
        self.assertEqual(progress[0]["measured_z_um"], 0.005)
        self.assertEqual(progress[0]["layer_shape"], [4, 5])

    def test_camera_must_return_exactly_one_timestamp_per_focus_plane(self) -> None:
        from sim_control.z_scan_core import run_z_scan

        for timestamps in ([], [1.0, 2.0]):
            with self.subTest(timestamps=timestamps):
                stage = _MeasuredStage()
                camera = _FocusCamera(stage, timestamp_lists=[timestamps])
                daq = _Daq()
                records = []
                with self.assertRaisesRegex(HardwareError, "timestamp"):
                    run_z_scan(
                        **_zscan_kwargs(stage, camera, daq),
                        on_focus_frame=records.append,
                    )
                self.assertEqual(records, [])
                self.assertGreaterEqual(camera.disarm_count, 1)
                self.assertGreaterEqual(daq.low_count, 1)

    def test_focus_camera_must_return_uint16_without_silent_cast(self) -> None:
        from sim_control.z_scan_core import run_z_scan

        stage = _MeasuredStage()
        camera = _FocusCamera(stage)
        camera.read_frame_sequence = mock.Mock(
            return_value=(np.zeros((1, 4, 5), dtype=np.float32), [101.0])
        )
        records = []

        with self.assertRaisesRegex(HardwareError, "uint16"):
            run_z_scan(
                **_zscan_kwargs(stage, camera, _Daq()),
                on_focus_frame=records.append,
            )

        self.assertEqual(records, [])

    def test_focus_callback_error_propagates_without_being_silenced(self) -> None:
        from sim_control.z_scan_core import run_z_scan

        stage = _MeasuredStage()
        camera = _FocusCamera(stage)
        daq = _Daq()
        diagnostic_error = RuntimeError("diagnostic sink failed")

        def fail_callback(_record) -> None:
            raise diagnostic_error

        with mock.patch("sim_control.z_scan_core.sum_modified_laplacian", return_value=1.0):
            with self.assertRaises(RuntimeError) as caught:
                run_z_scan(
                    **_zscan_kwargs(stage, camera, daq),
                    on_focus_frame=fail_callback,
                )

        self.assertIs(caught.exception, diagnostic_error)
        self.assertGreaterEqual(camera.disarm_count, 1)
        self.assertGreaterEqual(daq.low_count, 1)

    def test_run_z_scan_autofocus_forwards_task_and_focus_callback(self) -> None:
        from sim_control.z_scan_core import ZScanResult, run_z_scan_autofocus

        stage = _MeasuredStage(offset_um=0.0)
        camera = _FocusCamera(stage)
        slm = _Slm()
        callback = mock.Mock()
        sentinel = ZScanResult(best_z_um=0.0, focus_curve=[], exposure_actual_us=7_884)

        with (
            mock.patch("sim_control.adapters.find_best_running_order", return_value=(3, "formal", [])),
            mock.patch("sim_control.adapters.find_z_scan_running_order", return_value=(7, "focus", [])),
            mock.patch("sim_control.z_scan_core.run_z_scan", return_value=sentinel) as scan,
        ):
            result = run_z_scan_autofocus(
                stage_adapter=stage,
                camera_adapter=camera,
                slm_adapter=slm,
                daq_adapter=_Daq(),
                daq_config=DaqLineConfig(),
                camera_config=CameraConfig(),
                timing=TimingConfig(),
                z_scan_config=ZScanConfig(
                    start_um=None,
                    step_um=1.0,
                    num_steps=1,
                    return_to_initial_z=False,
                ),
                task_id="focus-wrapper",
                on_focus_frame=callback,
            )

        self.assertIs(result, sentinel)
        self.assertEqual(scan.call_args.kwargs["task_id"], "focus-wrapper")
        self.assertIs(scan.call_args.kwargs["on_focus_frame"], callback)

    def test_run_single_acquisition_forwards_parent_task_and_focus_callback(self) -> None:
        from sim_control.acquisition_core import run_single_acquisition
        from sim_control.z_scan_core import ZScanResult

        stage = _MeasuredStage(offset_um=0.0)
        camera = mock.Mock()
        camera.read_frame_sequence.return_value = (
            np.zeros((9, 4, 5), dtype=np.uint16),
            [float(index) for index in range(9)],
        )
        builder = mock.Mock()
        builder.build.return_value = SimpleNamespace(
            sample_count=1,
            duration_s=0.001,
            warnings=[],
            metadata={},
        )
        callback = mock.Mock()

        with mock.patch(
            "sim_control.acquisition_core.run_z_scan",
            return_value=ZScanResult(best_z_um=0.0, focus_curve=[], exposure_actual_us=7_884),
        ) as scan:
            run_single_acquisition(
                task=SimTaskConfig(),
                daq_config=DaqLineConfig(),
                pattern_result=PatternPreparationResult(
                    pattern_files=["formal"] * 9,
                    handles=[-1],
                    metadata={"mode": "running_order", "running_order_index": 3},
                ),
                camera=camera,
                slm=mock.Mock(),
                daq=mock.Mock(),
                waveform_builder=builder,
                task_id="formal-parent",
                stage_adapter=stage,
                z_scan_config=ZScanConfig(
                    enabled=True,
                    start_um=None,
                    step_um=1.0,
                    num_steps=1,
                    return_to_initial_z=False,
                ),
                z_scan_pattern_result=PatternPreparationResult(handles=[-1]),
                on_focus_frame=callback,
            )

        self.assertEqual(scan.call_args.kwargs["task_id"], "formal-parent")
        self.assertIs(scan.call_args.kwargs["on_focus_frame"], callback)

    def test_formal_autofocus_returns_only_after_final_sim9_cleanup(self) -> None:
        from sim_control.acquisition_core import run_single_acquisition
        from sim_control.z_scan_core import ZScanResult

        order: list[str] = []

        class OrderedStage(_MeasuredStage):
            def move_z_um(self, position_um: float) -> None:
                order.append(f"stage-{float(position_um):.1f}")
                super().move_z_um(position_um)

        class OrderedCamera:
            def apply_config(self, config: CameraConfig):
                order.append(f"camera-config-{int(config.exposure_us)}")
                return {"timing_readout_time_s": 0.0}

            def arm(self, frame_count: int) -> None:
                order.append(f"camera-arm-{int(frame_count)}")

            def disarm(self) -> None:
                order.append("camera-disarm")

            def read_frame_sequence(self, **_kwargs):
                order.append("final-sim9-read")
                self.assert_best_z()
                return np.zeros((9, 4, 5), dtype=np.uint16), [float(i) for i in range(9)]

            @staticmethod
            def assert_best_z() -> None:
                if stage.get_position_um() != 2.0:
                    raise AssertionError("formal SIM9 must be captured at best focus")

        class OrderedSlm:
            def select_running_order(self, index: int):
                order.append(f"ro-{int(index)}")
                return {"ro_index": int(index)}

            def activate_prepared_patterns(self) -> None:
                order.append("slm-activate")

        class OrderedDaq:
            def play_waveform(self, *_args, **_kwargs) -> None:
                order.append("daq-play")

            def set_all_low(self, _device_name: str) -> None:
                order.append("daq-low")

        stage = OrderedStage(offset_um=0.0)
        camera = OrderedCamera()
        daq = OrderedDaq()
        builder = mock.Mock()
        builder.build.return_value = SimpleNamespace(
            sample_count=1,
            duration_s=0.001,
            warnings=[],
            metadata={},
        )
        config = _returning(
            ZScanConfig(enabled=True, start_um=None, step_um=1.0, num_steps=2)
        )

        def fake_scan(**_kwargs):
            order.append("focus-scan")
            self.assertTrue(_kwargs["defer_best_position"])
            return ZScanResult(best_z_um=2.0, focus_curve=[], exposure_actual_us=7_884)

        with mock.patch("sim_control.acquisition_core.run_z_scan", side_effect=fake_scan):
            batch = run_single_acquisition(
                task=SimTaskConfig(),
                daq_config=DaqLineConfig(),
                pattern_result=PatternPreparationResult(
                    pattern_files=["formal"] * 9,
                    handles=[-1],
                    metadata={"mode": "running_order", "running_order_index": 3},
                ),
                camera=camera,
                slm=OrderedSlm(),
                daq=daq,
                waveform_builder=builder,
                task_id="formal-return",
                stage_adapter=stage,
                z_scan_config=config,
                z_scan_pattern_result=PatternPreparationResult(handles=[-1]),
            )

        self.assertEqual(stage.moves, [2.0, 0.0])
        return_index = order.index("stage-0.0")
        self.assertLess(order.index("final-sim9-read"), return_index)
        self.assertLess(max(i for i, item in enumerate(order) if item == "camera-disarm"), return_index)
        self.assertLess(max(i for i, item in enumerate(order) if item == "daq-low"), return_index)
        self.assertEqual(stage.get_position_um(), 0.0)
        self.assertEqual(batch.stack.shape, (9, 4, 5))
        outcome = batch.metadata["z_scan"]["return_outcome"]
        self.assertEqual(outcome["position_check"]["pre_check"]["status"], "passed")
        self.assertEqual(
            {key: value for key, value in outcome.items() if key not in {"stability", "position_check"}},
            {
                "requested": True,
                "attempted": True,
                "succeeded": True,
                "target_z_um": 0.0,
                "final_z_um": 0.0,
                "error": "",
            },
        )

    def test_formal_autofocus_return_after_capture_failure_preserves_primary_error(self) -> None:
        from sim_control.acquisition_core import run_single_acquisition
        from sim_control.z_scan_core import ZScanResult

        stage = _MeasuredStage(offset_um=0.0)
        camera = mock.Mock()
        camera.read_frame_sequence.side_effect = RuntimeError("final SIM9 failed")
        builder = mock.Mock()
        builder.build.return_value = SimpleNamespace(
            sample_count=1,
            duration_s=0.001,
            warnings=[],
            metadata={},
        )
        config = _returning(
            ZScanConfig(enabled=True, start_um=None, step_um=1.0, num_steps=2)
        )
        original = camera.read_frame_sequence.side_effect

        def fake_scan(**_kwargs):
            self.assertTrue(_kwargs["defer_best_position"])
            return ZScanResult(best_z_um=2.0, focus_curve=[], exposure_actual_us=7_884)

        with mock.patch("sim_control.acquisition_core.run_z_scan", side_effect=fake_scan):
            with self.assertRaises(RuntimeError) as caught:
                run_single_acquisition(
                    task=SimTaskConfig(),
                    daq_config=DaqLineConfig(),
                    pattern_result=PatternPreparationResult(
                        pattern_files=["formal"] * 9,
                        handles=[-1],
                        metadata={"mode": "running_order", "running_order_index": 3},
                    ),
                    camera=camera,
                    slm=mock.Mock(),
                    daq=mock.Mock(),
                    waveform_builder=builder,
                    stage_adapter=stage,
                    z_scan_config=config,
                    z_scan_pattern_result=PatternPreparationResult(handles=[-1]),
                )

        self.assertIs(caught.exception, original)
        self.assertEqual(stage.moves, [2.0, 0.0])
        self.assertTrue(caught.exception.z_return_outcome.succeeded)

    def test_formal_autofocus_return_failure_keeps_complete_sim9_batch(self) -> None:
        from sim_control.acquisition_core import run_single_acquisition
        from sim_control.z_scan_core import ZScanResult

        class ReturnFailStage(_MeasuredStage):
            def move_z_um(self, position_um: float) -> None:
                requested = float(position_um)
                if self.moves and requested == 0.0:
                    self.moves.append(requested)
                    raise RuntimeError("return motor fault")
                super().move_z_um(requested)

        stage = ReturnFailStage(offset_um=0.0)
        camera = mock.Mock()
        camera.read_frame_sequence.return_value = (
            np.zeros((9, 4, 5), dtype=np.uint16),
            [float(index) for index in range(9)],
        )
        builder = mock.Mock()
        builder.build.return_value = SimpleNamespace(
            sample_count=1,
            duration_s=0.001,
            warnings=[],
            metadata={},
        )
        config = _returning(
            ZScanConfig(enabled=True, start_um=None, step_um=1.0, num_steps=2)
        )

        def fake_scan(**_kwargs):
            self.assertTrue(_kwargs["defer_best_position"])
            return ZScanResult(best_z_um=2.0, focus_curve=[], exposure_actual_us=7_884)

        with mock.patch("sim_control.acquisition_core.run_z_scan", side_effect=fake_scan):
            batch = run_single_acquisition(
                task=SimTaskConfig(),
                daq_config=DaqLineConfig(),
                pattern_result=PatternPreparationResult(
                    pattern_files=["formal"] * 9,
                    handles=[-1],
                    metadata={"mode": "running_order", "running_order_index": 3},
                ),
                camera=camera,
                slm=mock.Mock(),
                daq=mock.Mock(),
                waveform_builder=builder,
                stage_adapter=stage,
                z_scan_config=config,
                z_scan_pattern_result=PatternPreparationResult(handles=[-1]),
            )

        self.assertEqual(batch.stack.shape, (9, 4, 5))
        self.assertEqual(stage.moves, [2.0, 0.0])
        outcome = batch.metadata["z_scan"]["return_outcome"]
        self.assertTrue(outcome["attempted"])
        self.assertFalse(outcome["succeeded"])
        self.assertIn("return motor fault", outcome["error"])


class CameraConfigRestoreTests(unittest.TestCase):
    def _run_single_case(
        self,
        *,
        scan_error: Exception | None = None,
        restore_error: Exception | None = None,
        applied_exposures: list[int] | None = None,
        running_order_restore_error: Exception | None = None,
        on_status=None,
    ):
        from sim_control.acquisition_core import run_single_acquisition
        from sim_control.z_scan_core import ZScanResult

        formal_camera_config = CameraConfig(exposure_us=30_000)
        camera = mock.Mock()
        camera.read_frame_sequence.return_value = (
            np.zeros((9, 4, 5), dtype=np.uint16),
            [float(index) for index in range(9)],
        )
        exposures = applied_exposures if applied_exposures is not None else []

        def apply_config(config: CameraConfig):
            exposures.append(int(config.exposure_us))
            if (
                restore_error is not None
                and len(exposures) >= 2
                and int(config.exposure_us) == formal_camera_config.exposure_us
            ):
                raise restore_error
            return {"timing_readout_time_s": 0.0}

        camera.apply_config.side_effect = apply_config
        builder = mock.Mock()
        builder.build.return_value = SimpleNamespace(
            sample_count=1,
            duration_s=0.001,
            warnings=[],
            metadata={},
        )
        stage = _MeasuredStage(offset_um=0.0)
        statuses = []
        slm = mock.Mock()
        if running_order_restore_error is not None:
            slm.select_running_order.side_effect = running_order_restore_error

        def fake_scan(**_kwargs):
            camera.apply_config(CameraConfig(exposure_us=7_884))
            if scan_error is not None:
                raise scan_error
            return ZScanResult(best_z_um=0.0, focus_curve=[], exposure_actual_us=7_884)

        with mock.patch("sim_control.acquisition_core.run_z_scan", side_effect=fake_scan):
            result = run_single_acquisition(
                task=SimTaskConfig(camera=formal_camera_config),
                daq_config=DaqLineConfig(),
                pattern_result=PatternPreparationResult(
                    pattern_files=["formal"] * 9,
                    handles=[-1],
                    metadata={"mode": "running_order", "running_order_index": 3},
                ),
                camera=camera,
                slm=slm,
                daq=mock.Mock(),
                waveform_builder=builder,
                task_id="formal-restore",
                stage_adapter=stage,
                z_scan_config=ZScanConfig(
                    enabled=True,
                    start_um=None,
                    step_um=1.0,
                    num_steps=1,
                    return_to_initial_z=False,
                ),
                z_scan_pattern_result=PatternPreparationResult(handles=[-1]),
                on_status=on_status or (lambda event, payload: statuses.append((event, payload))),
            )
        return result, exposures, statuses

    def test_run_single_success_restores_formal_camera_config_before_final_sim9(self) -> None:
        result, exposures, _statuses = self._run_single_case()

        self.assertEqual(result.stack.shape, (9, 4, 5))
        self.assertEqual(exposures, [7_884, 30_000])

    def test_run_single_failure_restores_formal_camera_config_and_preserves_error(self) -> None:
        original = RuntimeError("focus scan failed")
        exposures: list[int] = []

        with self.assertRaises(RuntimeError) as caught:
            self._run_single_case(scan_error=original, applied_exposures=exposures)

        self.assertIs(caught.exception, original)
        self.assertEqual(exposures, [7_884, 30_000])

    def test_run_single_cancel_restores_formal_camera_config(self) -> None:
        from sim_control.acquisition_core import AcquisitionCancelled
        from sim_control.z_scan_core import ZScanCancelled

        exposures: list[int] = []
        with self.assertRaises(AcquisitionCancelled):
            self._run_single_case(
                scan_error=ZScanCancelled("operator stop"),
                applied_exposures=exposures,
            )
        self.assertEqual(exposures, [7_884, 30_000])

    def test_run_single_restore_failure_reports_both_errors_with_original_as_cause(self) -> None:
        original = RuntimeError("focus scan failed")
        restore_error = RuntimeError("formal camera restore failed")

        with self.assertRaisesRegex(HardwareError, "formal camera restore failed") as caught:
            self._run_single_case(scan_error=original, restore_error=restore_error)

        self.assertIn("focus scan failed", str(caught.exception))
        self.assertIs(caught.exception.__cause__, original)

    def test_run_single_restore_warning_callback_cannot_mask_original_or_skip_camera_restore(self) -> None:
        original = RuntimeError("focus scan failed")
        exposures: list[int] = []

        def fail_warning_status(event, _payload) -> None:
            if event == "running_order_restore_warning":
                raise RuntimeError("status callback failed")

        with self.assertRaises(HardwareError) as caught:
            self._run_single_case(
                scan_error=original,
                running_order_restore_error=RuntimeError("formal RO restore failed"),
                applied_exposures=exposures,
                on_status=fail_warning_status,
            )

        self.assertIs(caught.exception.__cause__, original)
        self.assertIn("formal RO restore failed", str(caught.exception))
        self.assertEqual(exposures, [7_884, 30_000])

    def _run_autofocus_wrapper_case(
        self,
        *,
        scan_error: Exception | None = None,
        restore_error: Exception | None = None,
        applied_exposures: list[int] | None = None,
        slm_adapter=None,
        on_status=None,
    ):
        from sim_control.z_scan_core import ZScanResult, run_z_scan_autofocus

        formal_camera_config = CameraConfig(exposure_us=30_000)
        stage = _MeasuredStage(offset_um=0.0)
        camera = _FocusCamera(stage)
        exposures = applied_exposures if applied_exposures is not None else []

        def apply_config(config: CameraConfig):
            exposures.append(int(config.exposure_us))
            if (
                restore_error is not None
                and len(exposures) >= 2
                and int(config.exposure_us) == formal_camera_config.exposure_us
            ):
                raise restore_error
            return {"timing_readout_time_s": 0.0}

        camera.apply_config = apply_config

        def fake_scan(**_kwargs):
            camera.apply_config(CameraConfig(exposure_us=7_884))
            if scan_error is not None:
                raise scan_error
            return ZScanResult(best_z_um=0.0, focus_curve=[], exposure_actual_us=7_884)

        with (
            mock.patch("sim_control.adapters.find_best_running_order", return_value=(3, "formal", [])),
            mock.patch("sim_control.adapters.find_z_scan_running_order", return_value=(7, "focus", [])),
            mock.patch("sim_control.z_scan_core.run_z_scan", side_effect=fake_scan),
        ):
            result = run_z_scan_autofocus(
                stage_adapter=stage,
                camera_adapter=camera,
                slm_adapter=slm_adapter or _Slm(),
                daq_adapter=_Daq(),
                daq_config=DaqLineConfig(),
                camera_config=formal_camera_config,
                timing=TimingConfig(),
                z_scan_config=ZScanConfig(
                    start_um=None,
                    step_um=1.0,
                    num_steps=1,
                    return_to_initial_z=False,
                ),
                on_status=on_status,
            )
        return result, exposures

    def test_autofocus_wrapper_restores_camera_after_success_cancel_and_failure(self) -> None:
        from sim_control.z_scan_core import ZScanCancelled

        cases = [None, ZScanCancelled("operator stop"), RuntimeError("focus scan failed")]
        for scan_error in cases:
            with self.subTest(scan_error=type(scan_error).__name__ if scan_error else "success"):
                exposures: list[int] = []
                if scan_error is None:
                    self._run_autofocus_wrapper_case(applied_exposures=exposures)
                else:
                    with self.assertRaises(type(scan_error)) as caught:
                        self._run_autofocus_wrapper_case(
                            scan_error=scan_error,
                            applied_exposures=exposures,
                        )
                    self.assertIs(caught.exception, scan_error)
                self.assertEqual(exposures, [7_884, 30_000])

    def test_autofocus_wrapper_restore_failure_combines_original_error(self) -> None:
        original = RuntimeError("focus scan failed")
        restore_error = RuntimeError("formal camera restore failed")

        with self.assertRaisesRegex(HardwareError, "formal camera restore failed") as caught:
            self._run_autofocus_wrapper_case(
                scan_error=original,
                restore_error=restore_error,
            )

        self.assertIn("focus scan failed", str(caught.exception))
        self.assertIs(caught.exception.__cause__, original)

    def test_autofocus_restore_warning_callback_cannot_mask_original_or_skip_camera_restore(self) -> None:
        original = RuntimeError("focus scan failed")
        exposures: list[int] = []

        class RestoreFailSlm(_Slm):
            def select_running_order(self, index: int):
                if int(index) == 3:
                    raise RuntimeError("formal RO restore failed")
                return super().select_running_order(index)

        def fail_warning_status(event, _payload) -> None:
            if event == "running_order_restore_warning":
                raise RuntimeError("status callback failed")

        with self.assertRaises(HardwareError) as caught:
            self._run_autofocus_wrapper_case(
                scan_error=original,
                applied_exposures=exposures,
                slm_adapter=RestoreFailSlm(),
                on_status=fail_warning_status,
            )

        self.assertIs(caught.exception.__cause__, original)
        self.assertIn("formal RO restore failed", str(caught.exception))
        self.assertEqual(exposures, [7_884, 30_000])


if __name__ == "__main__":
    unittest.main()
