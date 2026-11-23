"""Single-frame and Z-stack capture using the verified R11 white test pattern."""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
import math
import time
from typing import Any

from .acquisition_core import (
    AcquisitionCancelled,
    StatusCallback,
    ZStackAcquisitionCancelled,
    ZStackAcquisitionFailed,
    ZStackAcquisitionResult,
    _noop_status,
    _raise_if_cancelled,
    _validate_acquisition_result,
)
from .adapters import HardwareError, SlmTestPatternUnsupported
from .models import DaqLineConfig, SimTaskConfig, ZScanConfig, new_task_id
from .protocols import CameraAdapter, DaqAdapter, SlmAdapter
from .waveform import NIDaqWaveformBuilder
from .z_acquisition_monitor import ZAcquisitionMonitor
from .z_scan_core import (
    ZReturnOutcome,
    ZScanCancelled,
    ZScanPlan,
    finish_position_record,
    perform_z_return,
    preflight_z_scan_plan,
    z_return_requested,
)


class WidefieldCleanup:
    """Keep each unverified cleanup step retryable after the acquisition ends."""

    def __init__(self, daq: DaqAdapter, camera: CameraAdapter, slm: SlmAdapter, device_name: str):
        self._daq = daq
        self._camera = camera
        self._slm = slm
        self._device_name = device_name
        self._daq_low_needed = False
        self._camera_disarm_needed = False
        self._white_disable_needed = False

    @property
    def pending(self) -> bool:
        return self._daq_low_needed or self._camera_disarm_needed or self._white_disable_needed

    def prepare_camera(self) -> None:
        """Verify that native capture and buffers were released after preview teardown."""
        if callable(getattr(self._camera, "disarm_strict", None)):
            self._camera_disarm_needed = True
            self._stop_capture()

    def _reset_daq(self) -> None:
        self._daq_low_needed = True
        self._daq.set_all_low(self._device_name)
        self._daq_low_needed = False

    def _enable_white(self) -> None:
        self._white_disable_needed = True
        try:
            self._slm.set_white_test_pattern(True)
        except SlmTestPatternUnsupported:
            # No write is attempted when the adapter does not support native test patterns.
            self._white_disable_needed = False
            raise

    def _stop_capture(self) -> None:
        if self._daq_low_needed:
            try:
                self._reset_daq()
            except Exception as exc:
                raise HardwareError(f"DAQ could not confirm all outputs low: {exc}") from exc
        if self._camera_disarm_needed:
            disarm = getattr(self._camera, "disarm_strict", self._camera.disarm)
            try:
                disarm()
            except Exception as exc:
                raise HardwareError(f"Camera could not disarm: {exc}") from exc
            self._camera_disarm_needed = False

    def retry(self) -> None:
        """Complete pending safety actions after waveform playback has stopped."""
        self._stop_capture()
        if self._white_disable_needed:
            try:
                self._slm.set_white_test_pattern(False)
            except Exception as exc:
                raise HardwareError(f"SLM white test pattern could not disable: {exc}") from exc
            self._white_disable_needed = False


def _combine_errors(original: Exception | None, cleanup_message: str) -> HardwareError:
    message = f"{original} | {cleanup_message}" if original is not None else cleanup_message
    return HardwareError(message)


def run_widefield_acquisition(
    *,
    task: SimTaskConfig,
    daq_config: DaqLineConfig,
    camera: CameraAdapter,
    slm: SlmAdapter,
    daq: DaqAdapter,
    cleanup: WidefieldCleanup,
    layer_sink: Any,
    waveform_builder: NIDaqWaveformBuilder | None = None,
    task_id: str | None = None,
    stop_event: Any | None = None,
    stage_adapter: Any | None = None,
    z_scan_config: ZScanConfig | None = None,
    z_scan_plan: ZScanPlan | None = None,
    position_record_sink: Any | None = None,
    on_status: StatusCallback = _noop_status,
) -> ZStackAcquisitionResult:
    """Capture one frame per requested plane using an already configured camera."""
    if cleanup.pending:
        raise HardwareError("Complete the previous widefield hardware cleanup before acquisition.")
    _raise_if_cancelled(stop_event)
    if not camera.is_connected() or not slm.is_connected():
        raise HardwareError("Connect the SIM camera and SLM before widefield acquisition.")
    if task.camera.trigger_mode != "external_level":
        raise HardwareError("Widefield acquisition requires external level camera triggering.")
    daq_plan = (waveform_builder or NIDaqWaveformBuilder()).build_widefield(
        daq_config, task.timing, int(task.camera.exposure_us), int(task.laser_wavelength_nm),
        include_role_matrix=False,
    )
    identifier = task_id or new_task_id()
    coordinates = (None,)
    stage_plan = None
    monitor = None
    if z_scan_config is not None and z_scan_config.enabled:
        z_scan_config = replace(z_scan_config, start_um=None)
        stage_plan = z_scan_plan or preflight_z_scan_plan(stage_adapter, z_scan_config)
        coordinates = stage_plan.positions
        monitor = ZAcquisitionMonitor(
            stage_adapter, z_scan_config.acquisition_position_check, task_id=identifier,
            targets_um=[*stage_plan.positions, stage_plan.anchor_z_um], stop_event=stop_event,
            record_sink=position_record_sink, on_status=on_status,
        )

    actual_positions: list[float] = []
    layer_shape: tuple[int, int, int] | None = None
    completed_layers = 0
    motion_started = False
    return_outcome = ZReturnOutcome()
    operation_error = None
    total_layers = len(coordinates)
    notice = {"task_id": identifier, "parent_task_id": identifier, "total_layers": total_layers}
    on_status("widefield_starting", {**notice, "requested_z_um": list(coordinates) if monitor else []})

    try:
        with monitor if monitor is not None else nullcontext():
            try:
                _raise_if_cancelled(stop_event)
                cleanup._reset_daq()
                _raise_if_cancelled(stop_event)
                cleanup._enable_white()
                for index, target in enumerate(coordinates):
                    _raise_if_cancelled(stop_event)
                    check_writer = getattr(layer_sink, "check_health", None)
                    if callable(check_writer):
                        check_writer()
                    diagnostics = {}
                    measured_z_um = None
                    capture_stop = stop_event
                    if monitor is not None:
                        motion_started = True
                        diagnostics = monitor.move_and_check(
                            float(target), capture_kind="widefield", plane_index=index,
                        )
                        measured_z_um = float(diagnostics["measured_z_um"])
                        monitor.start_capture()
                        capture_stop = monitor.combined_stop_event

                    frames, timestamps, hardware_timestamps, capture_error, started, finished = _capture_frame(
                        task, camera, daq, cleanup, daq_config.device_name, daq_plan, capture_stop,
                        stop_event, monitor,
                    )
                    if frames is None:
                        assert capture_error is not None
                        raise capture_error
                    if monitor is not None:
                        if capture_error is None:
                            try:
                                monitor.complete_capture(1)
                            except Exception as exc:
                                capture_error = exc
                        try:
                            diagnostics.update(finish_position_record(monitor, capture_error))
                        except Exception as exc:
                            # Position-record I/O failure must not discard a validated image.
                            capture_error = _combine_errors(capture_error, f"Z position report: {exc}")
                        diagnostics.update({"anchor_z_um": stage_plan.anchor_z_um,
                                            "direction": z_scan_config.direction,
                                            "step_um": z_scan_config.step_um})
                    diagnostics.update({
                        "frame_software_timestamps_s": [float(stamp) for stamp in timestamps],
                        "frame_hardware_timestamps_s": hardware_timestamps,
                        "waveform": daq_plan.metadata,
                        "waveform_duration_s": daq_plan.duration_s,
                        "daq_call_started_monotonic_s": started,
                        "daq_call_finished_monotonic_s": finished,
                        "daq_call_time_basis": "time.perf_counter",
                    })
                    batch_id = f"{identifier}:z{index:04d}"
                    layer_sink.submit_z_layer(
                        plane_index=index, frames=frames, requested_z_um=target, measured_z_um=measured_z_um,
                        batch_id=batch_id, stop_event=None, diagnostics=diagnostics,
                    )
                    completed_layers += 1
                    layer_shape = tuple(frames.shape)
                    if measured_z_um is not None:
                        actual_positions.append(measured_z_um)
                    if capture_error is not None:
                        raise capture_error
                    _raise_if_cancelled(stop_event)
                    on_status("widefield_layer_accepted", {
                        **notice, "batch_id": batch_id, "plane_index": index, "completed_layers": completed_layers,
                        "requested_z_um": target, "measured_z_um": measured_z_um,
                    })
            except Exception as exc:
                operation_error = exc
            finally:
                try:
                    cleanup.retry()
                except HardwareError as exc:
                    operation_error = _combine_errors(operation_error, f"Widefield hardware cleanup incomplete: {exc}")
                if monitor is not None:
                    try:
                        finish_position_record(monitor, operation_error)
                    except Exception as exc:
                        operation_error = _combine_errors(operation_error, f"Z position report: {exc}")
                    requested = z_return_requested(z_scan_config)
                    if cleanup.pending:
                        return_outcome = ZReturnOutcome(
                            requested=requested, target_z_um=stage_plan.anchor_z_um,
                            final_z_um=monitor.latest_position_um,
                            error="Hardware cleanup is incomplete; no Return move was issued." if requested else "",
                        )
                    else:
                        return_outcome = perform_z_return(
                            stage_adapter=monitor.session, target_z_um=stage_plan.anchor_z_um,
                            requested=requested, motion_started=motion_started, on_status=on_status,
                            task_id=identifier, z_scan_config=z_scan_config, position_monitor=monitor,
                        )
    except Exception as exc:
        operation_error = _combine_errors(operation_error, str(exc)) if operation_error else exc
    finally:
        if monitor is not None:
            try:
                monitor.handoff_report_state()
            except Exception as exc:
                operation_error = _combine_errors(operation_error, f"Z position report: {exc}")

    cancelled = isinstance(operation_error, (AcquisitionCancelled, ZScanCancelled))
    result = ZStackAcquisitionResult(
        task_id=identifier, requested_z_um=stage_plan.positions if stage_plan else (),
        measured_z_um=tuple(actual_positions), completed_layers=completed_layers,
        total_layers=total_layers, layer_shape=layer_shape,
        status="cancelled" if cancelled else "failed" if operation_error else "complete",
        message=str(operation_error) if operation_error else "", return_outcome=return_outcome,
    )
    if cancelled:
        raise ZStackAcquisitionCancelled(result.message, result) from operation_error
    if operation_error is not None:
        raise ZStackAcquisitionFailed(result.message, result) from operation_error
    on_status("widefield_complete", {**notice, "completed_layers": completed_layers})
    return result


def _capture_frame(task, camera, daq, cleanup, device_name, plan, capture_stop, stop_event, monitor):
    frames = None
    timestamps = []
    hardware_timestamps = None
    error = None
    started = None
    finished = None
    cancellable_io = False
    try:
        _raise_if_cancelled(stop_event)
        cleanup._camera_disarm_needed = True
        camera.arm(frame_count=1)
        if monitor is not None:
            monitor.check_health()
        _raise_if_cancelled(stop_event)
        cleanup._daq_low_needed = True
        started = time.perf_counter()
        if monitor is not None:
            monitor.mark_event("daq_call_started", started)
        cancellable_io = True
        daq.play_waveform(device_name, plan, stop_event=capture_stop)
        cancellable_io = False
        finished = time.perf_counter()
        cleanup._reset_daq()
        if monitor is not None:
            monitor.mark_event("daq_call_finished", finished)
            monitor.check_health()
        _raise_if_cancelled(stop_event)
        cancellable_io = True
        stack, timestamps = camera.read_frame_sequence(
            frame_count=1, pattern_files=[], laser_wavelength_nm=int(task.laser_wavelength_nm),
            stop_event=capture_stop,
        )
        cancellable_io = False
        if monitor is not None:
            monitor.mark_event("frames_returned")
        frames = _validate_acquisition_result(stack, timestamps, expected_frames=1)
        read_hardware_timestamps = getattr(camera, "get_last_hardware_timestamps", None)
        if callable(read_hardware_timestamps):
            hardware_timestamps = _read_hardware_timestamps(read_hardware_timestamps)
    except Exception as exc:
        error = exc
    finally:
        try:
            cleanup._stop_capture()
        except HardwareError as exc:
            error = _combine_errors(error, str(exc))
            cancellable_io = False
    if error is not None and cancellable_io:
        if monitor is not None:
            monitor.pause()
            try:
                monitor.check_health()
            except Exception as monitor_error:
                error = monitor_error
        elif stop_event is not None and stop_event.is_set():
            error = AcquisitionCancelled("Widefield acquisition cancelled.")
    return frames, timestamps, hardware_timestamps, error, started, finished


def _read_hardware_timestamps(read):
    try:
        values = read()
        if values is not None and len(values) == 1 and math.isfinite(float(values[0])):
            return [float(values[0])]
    except Exception:
        # Hardware timestamps are supplementary and absent in simulation.
        pass
    return None
