"""Qt-free z-scan autofocus routine used before formal SIM9 acquisition."""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import logging
import time
from typing import Any, Callable

import numpy as np

from .errors import HardwareError
from .slm_repertoire import verify_running_order_selection
from .focus_metrics import sum_modified_laplacian
from .models import (
    CameraConfig,
    DEFAULT_MASK_RADIUS_MM,
    DaqLineConfig,
    TimingConfig,
    Z_SCAN_CENTER_DIRECTIONS,
    ZScanConfig,
    new_task_id,
)
from .waveform import NIDaqWaveformBuilder
from .z_stability import (
    ZStabilityCancelled,
    ZStabilityError,
    validate_z_stability_settings,
    wait_for_z_stable,
)


class ZScanCancelled(RuntimeError):
    """Raised when the z-scan stop event is set."""


@dataclass(frozen=True)
class ZFocusPoint:
    z_um: float
    focus_score: float


@dataclass(frozen=True)
class ZReturnOutcome:
    """Best-effort record of restoring the stage to the task's initial Z."""

    requested: bool = False
    attempted: bool = False
    succeeded: bool = False
    target_z_um: float | None = None
    final_z_um: float | None = None
    error: str = ""
    stability: dict[str, Any] | None = None
    position_check: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        result = {
            "requested": bool(self.requested),
            "attempted": bool(self.attempted),
            "succeeded": bool(self.succeeded),
            "target_z_um": self.target_z_um,
            "final_z_um": self.final_z_um,
            "error": self.error,
        }
        if self.stability is not None:
            result["stability"] = self.stability
        if self.position_check is not None:
            result["position_check"] = self.position_check
        return result


@dataclass(frozen=True)
class ZScanPlan:
    """One preflighted scan built from a single task-initial Z snapshot."""

    anchor_z_um: float
    positions: tuple[float, ...]


@dataclass(frozen=True)
class FocusFrameRecord:
    """One autofocus diagnostic frame with commanded and measured Z metadata."""

    task_id: str
    plane_index: int
    total_layers: int
    requested_z_um: float
    measured_z_um: float
    wavelength_nm: int
    exposure_actual_us: int
    timestamp: float
    score: float
    frame: np.ndarray
    position_diagnostics: dict[str, Any] | None = None


@dataclass(frozen=True)
class ZScanResult:
    best_z_um: float
    focus_curve: list[ZFocusPoint]
    exposure_actual_us: int
    captured_stack: np.ndarray | None = None
    return_outcome: ZReturnOutcome = ZReturnOutcome()


StatusCallback = Callable[[str, dict[str, Any]], None]
FocusFrameCallback = Callable[[FocusFrameRecord], None]

logger = logging.getLogger(__name__)


def _noop_status(event: str, payload: dict[str, Any]) -> None:
    return None


def _report_restore_warning(
    callback: StatusCallback,
    event: str,
    payload: dict[str, Any],
) -> None:
    try:
        callback(event, payload)
    except Exception:
        logger.warning(
            "Failed to report Z-scan restore warning %s without masking the scan error.",
            event,
            exc_info=True,
        )


def _raise_if_cancelled(stop_event: Any | None) -> None:
    if stop_event is not None and stop_event.is_set():
        raise ZScanCancelled("Z-scan cancelled.")


def z_return_requested(config: ZScanConfig) -> bool:
    """Read the persisted Return option while remaining compatible with old configs."""

    return bool(getattr(config, "return_to_initial_z", False))


def _read_stage_position_best_effort(stage_adapter: Any) -> float | None:
    try:
        position = float(stage_adapter.get_position_um())
        return position if np.isfinite(position) else None
    except Exception:
        logger.warning("Failed to read Z stage position while recording Return outcome.", exc_info=True)
        return None


def pending_z_return_outcome(
    *,
    config: ZScanConfig,
    target_z_um: float,
    stage_adapter: Any,
) -> ZReturnOutcome:
    """Describe a configured Return that is intentionally owned by an outer workflow."""

    return ZReturnOutcome(
        requested=z_return_requested(config),
        attempted=False,
        succeeded=False,
        target_z_um=float(target_z_um),
        final_z_um=_read_stage_position_best_effort(stage_adapter),
    )


def attach_z_return_outcome(error: Exception, outcome: ZReturnOutcome) -> None:
    """Attach Return diagnostics without replacing the primary domain exception."""

    try:
        setattr(error, "z_return_outcome", outcome)
    except Exception:
        logger.warning("Failed to attach Z Return outcome to the primary exception.", exc_info=True)


def move_z_and_wait(
    stage_adapter: Any,
    target_z_um: float,
    *,
    z_scan_config: ZScanConfig,
    stop_event: Any | None = None,
    on_status: StatusCallback | None = None,
    task_id: str | None = None,
    plane_index: int | None = None,
) -> dict[str, Any]:
    """Finish a synchronous move, then require stable, in-tolerance readbacks.

    The timeout and cancellation apply after the SDK returns; this helper cannot
    interrupt a blocked vendor move. Readback stability is not optical metrology.
    """
    validate_z_stability_settings(z_scan_config.stability)
    if not np.isfinite(float(target_z_um)):
        raise ValueError("Z target must be finite before moving the stage.")
    _raise_if_cancelled(stop_event)
    started_s = time.perf_counter()
    stage_adapter.move_z_um(float(target_z_um))
    moved_s = time.perf_counter()
    diagnostics: dict[str, Any] = {
        "task_id": str(task_id or ""),
        "plane_index": plane_index,
        "requested_z_um": float(target_z_um),
        "move_start_monotonic_s": started_s,
        "move_complete_monotonic_s": moved_s,
        "move_ms": (moved_s - started_s) * 1000.0,
        "time_basis": "time.perf_counter",
    }
    callback = on_status or _noop_status
    try:
        result = wait_for_z_stable(
            stage_adapter, float(target_z_um),
            stop_event=stop_event, **asdict(z_scan_config.stability),
        )
    except (ZStabilityCancelled, ZStabilityError) as exc:
        diagnostics["stability"] = exc.result.as_dict()
        setattr(exc, "z_stability_diagnostics", diagnostics)
        _report_restore_warning(callback, "z_scan_stability_failed", diagnostics)
        if isinstance(exc, ZStabilityCancelled):
            cancelled = ZScanCancelled(str(exc))
            setattr(cancelled, "z_stability_diagnostics", diagnostics)
            raise cancelled from exc
        raise
    diagnostics["stability"] = result.as_dict()
    diagnostics["measured_z_um"] = float(result.final_z_um)
    callback("z_scan_stable", diagnostics)
    return diagnostics


def finish_position_record(monitor: Any, error: Exception | None = None) -> dict[str, Any]:
    """Pause SDK reads and submit a record without hiding the primary error."""
    monitor.pause()
    summary = monitor.record_summary()
    if not monitor.active_record:
        return summary
    try:
        from .acquisition_core import AcquisitionCancelled
        return monitor.finish_record(
            status="cancelled" if isinstance(error, (ZScanCancelled, AcquisitionCancelled)) else ("failed" if error else "complete"),
            error=error,
        )
    except Exception as save_error:
        if error is None:
            raise
        summary = monitor.record_summary()
        summary["record_save_error"] = str(save_error)
        logger.warning("Could not submit Z position record while preserving capture failure: %s", save_error)
        return summary


def perform_z_return(
    *,
    stage_adapter: Any,
    target_z_um: float,
    requested: bool,
    motion_started: bool,
    on_status: StatusCallback | None = None,
    task_id: str | None = None,
    z_scan_config: ZScanConfig | None = None,
    position_monitor: Any | None = None,
) -> ZReturnOutcome:
    """Best-effort Return move which deliberately ignores any set stop event.

    Callers own hardware cleanup ordering and invoke this only after camera/DAQ
    safety cleanup and any required formal Running Order/exposure restoration.
    A failed Return is diagnostic state, never a replacement for scan data or
    the primary cancellation/failure exception.
    """

    callback = on_status or _noop_status
    target = float(target_z_um)
    if position_monitor is not None:
        position_monitor.pause()
    final_before = (position_monitor.latest_position_um if position_monitor is not None
                    else _read_stage_position_best_effort(stage_adapter))
    if not requested:
        return ZReturnOutcome(
            requested=False,
            attempted=False,
            succeeded=False,
            target_z_um=target,
            final_z_um=final_before,
        )
    if not motion_started:
        return ZReturnOutcome(
            requested=True,
            attempted=False,
            succeeded=final_before == target,
            target_z_um=target,
            final_z_um=final_before,
        )

    payload: dict[str, Any] = {
        "task_id": str(task_id or ""),
        "target_z_um": target,
    }
    _report_restore_warning(callback, "z_scan_return_starting", payload)
    try:
        if position_monitor is None:
            diagnostics = move_z_and_wait(
                stage_adapter, target,
                z_scan_config=z_scan_config or ZScanConfig(),
                on_status=callback, task_id=task_id,
            )
        else:
            diagnostics = position_monitor.move_and_check(
                target, capture_kind="return", ignore_cancel=True, ignore_sink_failure=True,
            )
            diagnostics = position_monitor.finish_record()
        final_z_um = float(diagnostics["measured_z_um"])
    except Exception as exc:
        if position_monitor is not None:
            position_monitor.pause()
            diagnostics = finish_position_record(position_monitor, exc)
            final_z_um = position_monitor.latest_position_um
        else:
            diagnostics = None
            final_z_um = _read_stage_position_best_effort(stage_adapter)
        outcome = ZReturnOutcome(
            requested=True,
            attempted=True,
            succeeded=False,
            target_z_um=target,
            final_z_um=final_z_um,
            error=str(exc),
            stability=getattr(exc, "z_stability_diagnostics", None),
            position_check=diagnostics,
        )
        warning_payload = outcome.as_dict()
        warning_payload["task_id"] = str(task_id or "")
        _report_restore_warning(callback, "z_scan_return_failed", warning_payload)
        return outcome

    outcome = ZReturnOutcome(
        requested=True,
        attempted=True,
        succeeded=True,
        target_z_um=target,
        final_z_um=final_z_um,
        stability=diagnostics if position_monitor is None else None,
        position_check=diagnostics if position_monitor is not None else None,
    )
    complete_payload = outcome.as_dict()
    complete_payload["task_id"] = str(task_id or "")
    _report_restore_warning(callback, "z_scan_returned", complete_payload)
    return outcome


def scan_positions(config: ZScanConfig, stage_position_um: float) -> list[float]:
    """Plan acquisition order at its source; downstream frames retain this order."""
    start_um = stage_position_um if config.start_um is None else float(config.start_um)
    move_count = int(config.num_steps)
    if move_count < 0:
        raise ValueError("z_scan_config.num_steps must be >= 0.")
    step_um = float(config.step_um)
    if config.direction == "positive_z":
        first_um = start_um
        direction_sign = 1.0
    elif config.direction == "negative_z":
        first_um = start_um
        direction_sign = -1.0
    elif config.direction in Z_SCAN_CENTER_DIRECTIONS:
        if move_count % 2 != 0:
            raise ValueError("Center Z-scan requires an even num_steps value (2N).")
        direction_sign = 1.0 if config.direction == "center" else -1.0
        first_um = start_um - direction_sign * (move_count // 2) * step_um
    else:
        raise ValueError(f"Unsupported z-scan direction: {config.direction!r}.")
    return [first_um + (direction_sign * step_um * index) for index in range(move_count + 1)]


_scan_positions = scan_positions


def run_z_scan(
    *,
    stage_adapter: Any,
    camera_adapter: Any,
    slm_adapter: Any,
    daq_adapter: Any,
    daq_config: DaqLineConfig,
    camera_config: CameraConfig,
    timing: TimingConfig,
    z_scan_config: ZScanConfig,
    laser_wavelength_nm: int = 488,
    task_id: str | None = None,
    waveform_builder: NIDaqWaveformBuilder | None = None,
    stop_event: Any | None = None,
    on_status: StatusCallback | None = None,
    on_focus_frame: FocusFrameCallback | None = None,
    keep_captured_stack: bool = False,
    z_scan_plan: ZScanPlan | None = None,
    position_monitor: Any | None = None,
    defer_best_position: bool = False,
) -> ZScanResult:
    """Capture focus frames; a formal caller can defer the final best-plane move."""
    if z_scan_config.focus_metric != "sml":
        raise ValueError(f"Unsupported z-scan focus metric: {z_scan_config.focus_metric}")

    callback = on_status or _noop_status
    builder = waveform_builder or NIDaqWaveformBuilder()
    plan = z_scan_plan or preflight_z_scan_plan(stage_adapter, z_scan_config)
    positions = list(plan.positions)
    original_z_um = float(plan.anchor_z_um)
    if len(positions) < 2:
        raise ValueError("z_scan_config.num_steps must be >= 1.")

    actual_exposure_us = int(z_scan_config.actual_exposure_us)
    laser_wavelength_nm = int(laser_wavelength_nm)
    task_id = str(task_id or new_task_id())
    z_camera_config = replace(camera_config, exposure_us=actual_exposure_us)
    focus_curve: list[ZFocusPoint] = []
    captured_frames: list[np.ndarray] | None = [] if keep_captured_stack else None
    # Build the complete Z-scan waveform before applying camera state or moving
    # the stage.  A bad DAQ mapping/timing combination must fail closed while
    # the specimen is still at the starting position.
    waveform_plan = builder.build_z_scan(
        daq_config=daq_config,
        timing=timing,
        exposure_us=actual_exposure_us,
        laser_wavelength_nm=laser_wavelength_nm,
        include_role_matrix=False,
    )
    waveform_warnings = list(getattr(waveform_plan, "warnings", []))

    try:
        camera_adapter.apply_config(z_camera_config)
        for plane_index, requested_z_um in enumerate(positions):
            index = plane_index + 1
            _raise_if_cancelled(stop_event)
            cycle_started_s = time.perf_counter()
            from_z_um = (
                original_z_um
                if plane_index == 0
                else (float(position_monitor.latest_position_um) if position_monitor is not None
                      else float(stage_adapter.get_position_um()))
            )
            try:
                if position_monitor is None:
                    diagnostics = move_z_and_wait(
                        stage_adapter, requested_z_um, z_scan_config=z_scan_config,
                        stop_event=stop_event, on_status=callback,
                        task_id=task_id, plane_index=plane_index,
                    )
                else:
                    diagnostics = position_monitor.move_and_check(
                        requested_z_um, capture_kind="focus_prescan", plane_index=plane_index,
                    )
            except Exception as exc:
                if position_monitor is not None:
                    finish_position_record(position_monitor, exc)
                raise
            measured_z_um = float(diagnostics["measured_z_um"])
            move_ms = float(diagnostics["move_ms"])
            callback(
                "z_scan_stage_positioned",
                {
                    "task_id": task_id,
                    "plane_index": plane_index,
                    "step_index": index,
                    "total_steps": len(positions),
                    "from_z_um": from_z_um,
                    "z_um": measured_z_um,
                    "requested_z_um": float(requested_z_um),
                    "measured_z_um": measured_z_um,
                    "distance_um": abs(measured_z_um - from_z_um),
                    "move_ms": float(move_ms),
                    "z_diagnostics": diagnostics,
                },
            )
            _raise_if_cancelled(stop_event)

            armed = False
            capture_error: Exception | None = None
            capture_stop_event = (position_monitor.combined_stop_event
                                  if position_monitor is not None else stop_event)
            try:
                if position_monitor is not None:
                    position_monitor.start_capture()
                camera_adapter.arm(1)
                armed = True
                slm_adapter.activate_prepared_patterns()
                if waveform_warnings:
                    callback("z_scan_waveform_warning", {"warnings": list(waveform_warnings)})
                if position_monitor is not None:
                    position_monitor.mark_event("daq_call_started")
                daq_adapter.play_waveform(daq_config.device_name, waveform_plan, stop_event=capture_stop_event)
                if position_monitor is not None:
                    position_monitor.mark_event("daq_call_finished")
                stack, timestamps = camera_adapter.read_frame_sequence(
                    1,
                    pattern_files=["zscan3p"],
                    laser_wavelength_nm=laser_wavelength_nm,
                    stop_event=capture_stop_event,
                )
                if position_monitor is not None:
                    position_monitor.mark_event("frames_returned")
            except Exception as exc:
                capture_error = exc
            finally:
                # Attempt both independent safety actions before waiting for Z reads.
                if armed:
                    try:
                        camera_adapter.disarm()
                    except Exception:
                        logger.warning("Failed to disarm focus camera during cleanup.", exc_info=True)
                try:
                    daq_adapter.set_all_low(daq_config.device_name)
                except Exception:
                    logger.warning("Failed to lower DAQ outputs during focus cleanup.", exc_info=True)
            if capture_error is not None:
                if position_monitor is not None:
                    position_monitor.pause()
                    try:
                        position_monitor.check_health()
                    except ZScanCancelled:
                        pass
                    except Exception as monitor_error:
                        capture_error = monitor_error
                    finish_position_record(position_monitor, capture_error)
                raise capture_error

            if position_monitor is None:
                _raise_if_cancelled(stop_event)
            array = np.asarray(stack)
            if array.ndim != 3 or array.shape[0] != 1 or array.shape[1] < 1 or array.shape[2] < 1:
                raise HardwareError(f"Z-scan camera returned invalid stack shape: {array.shape!r}")
            if array.dtype != np.uint16:
                raise HardwareError(
                    f"Z-scan camera returned frame dtype {array.dtype}; expected uint16."
                )
            try:
                timestamp_count = len(timestamps)
            except TypeError as exc:
                raise HardwareError("Z-scan camera returned invalid timestamps; expected exactly 1.") from exc
            if timestamp_count != 1:
                raise HardwareError(
                    f"Z-scan camera returned {timestamp_count} timestamps; expected exactly 1."
                )
            try:
                timestamp = float(timestamps[0])
            except (TypeError, ValueError, IndexError) as exc:
                raise HardwareError("Z-scan camera returned a non-numeric timestamp.") from exc
            if not np.isfinite(timestamp):
                raise HardwareError("Z-scan camera returned a non-finite timestamp.")
            post_error: Exception | None = None
            position_diagnostics = None
            if position_monitor is not None:
                try:
                    position_monitor.complete_capture(1)
                except Exception as exc:
                    post_error = exc
                try:
                    position_diagnostics = finish_position_record(position_monitor, post_error)
                except Exception as exc:
                    post_error = exc
                    position_diagnostics = position_monitor.record_summary()
            frame = np.array(array[0], copy=True)
            frame.setflags(write=False)
            score = sum_modified_laplacian(frame)
            record = FocusFrameRecord(
                task_id=task_id,
                plane_index=plane_index,
                total_layers=len(positions),
                requested_z_um=float(requested_z_um),
                measured_z_um=measured_z_um,
                wavelength_nm=laser_wavelength_nm,
                exposure_actual_us=actual_exposure_us,
                timestamp=timestamp,
                score=float(score),
                frame=frame,
                position_diagnostics=position_diagnostics,
            )
            if on_focus_frame is not None:
                on_focus_frame(record)
            if post_error is not None:
                raise post_error
            point = ZFocusPoint(z_um=measured_z_um, focus_score=float(score))
            focus_curve.append(point)
            if captured_frames is not None:
                captured_frames.append(frame)
            callback(
                "z_scan_progress",
                {
                    "task_id": task_id,
                    "plane_index": plane_index,
                    "step_index": index,
                    "total_steps": len(positions),
                    "z_um": measured_z_um,
                    "requested_z_um": float(requested_z_um),
                    "measured_z_um": measured_z_um,
                    "timestamp": timestamp,
                    "layer_shape": list(frame.shape),
                    "focus_score": float(score),
                    "move_ms": float(move_ms),
                    "cycle_ms": float((time.perf_counter() - cycle_started_s) * 1000.0),
                },
            )

        best_point = max(focus_curve, key=lambda point: point.focus_score)
        if not defer_best_position:
            best_from_z_um = float(stage_adapter.get_position_um())
            if position_monitor is None:
                best_diagnostics = move_z_and_wait(
                    stage_adapter, best_point.z_um, z_scan_config=z_scan_config,
                    stop_event=stop_event, on_status=callback, task_id=task_id,
                )
            else:
                best_diagnostics = position_monitor.move_and_check(
                    best_point.z_um, capture_kind="best_focus_position",
                )
                finish_position_record(position_monitor)
            callback(
                "z_scan_best_focus_positioned",
                {"task_id": task_id, "from_z_um": best_from_z_um,
                 "z_um": float(best_point.z_um),
                 "distance_um": abs(float(best_point.z_um) - best_from_z_um),
                 "move_ms": float(best_diagnostics["move_ms"])},
            )
        captured_stack = (
            np.stack(captured_frames, axis=0).astype(np.uint16, copy=False)
            if captured_frames is not None
            else None
        )
        result = ZScanResult(
            best_z_um=best_point.z_um,
            focus_curve=focus_curve,
            exposure_actual_us=actual_exposure_us,
            captured_stack=captured_stack,
            return_outcome=pending_z_return_outcome(
                config=z_scan_config,
                target_z_um=original_z_um,
                stage_adapter=stage_adapter,
            ),
        )
        callback(
            "z_scan_complete",
            {
                "task_id": task_id,
                "best_z_um": result.best_z_um,
                "focus_curve": [(point.z_um, point.focus_score) for point in result.focus_curve],
                "exposure_actual_us": result.exposure_actual_us,
            },
        )
        return result
    except Exception as exc:
        if position_monitor is not None:
            finish_position_record(position_monitor, exc)
        raise
    finally:
        try:
            daq_adapter.set_all_low(daq_config.device_name)
        except Exception:
            logger.warning("Failed to set DAQ outputs low during z-scan cleanup.", exc_info=True)


@dataclass(frozen=True)
class ZScanStageMoveResult:
    """Result of a stage-only z-scan (no camera capture / focus scoring)."""

    positions_visited: list[float]
    move_latencies_ms: list[float]
    started_from_um: float
    return_outcome: ZReturnOutcome = ZReturnOutcome()


def preflight_z_scan_plan(
    stage_adapter: Any,
    z_scan_config: ZScanConfig,
    *,
    stage_position_um: float | None = None,
) -> ZScanPlan:
    """Snapshot the task anchor once and range-check all targets before motion.

    Qt-free port of ``SimControlWindow._zscan_positions_checked``: ensures the
    stage adapter is connected, derives the scan positions from the *current*
    stage position and raises before moving if any target is out of range.
    """
    validate_z_stability_settings(z_scan_config.stability)
    if stage_adapter is None:
        raise HardwareError("No Z stage adapter is available.")
    if not getattr(stage_adapter, "is_connected", False):
        stage_adapter.connect()
    anchor_z_um = (
        float(stage_adapter.get_position_um())
        if stage_position_um is None
        else float(stage_position_um)
    )
    positions = scan_positions(z_scan_config, stage_position_um=anchor_z_um)
    if len(positions) < 2:
        raise ValueError("z_scan_config.num_steps must be >= 1.")
    min_um, max_um = stage_adapter.get_z_ranges_um()
    out_of_range = [z for z in positions if not (float(min_um) <= float(z) <= float(max_um))]
    if out_of_range:
        preview = ", ".join(f"{z:.3f}" for z in out_of_range[:5])
        suffix = f" ... (共 {len(out_of_range)} 个越界)" if len(out_of_range) > 5 else ""
        raise HardwareError(
            f"Z-Scan 目标位置超出位移台量程 [{float(min_um):.3f}, {float(max_um):.3f}] um："
            f"{preview}{suffix}"
        )
    return ZScanPlan(
        anchor_z_um=anchor_z_um,
        positions=tuple(float(z) for z in positions),
    )


def preflight_z_scan_positions(stage_adapter: Any, z_scan_config: ZScanConfig) -> list[float]:
    """Compatibility projection of :func:`preflight_z_scan_plan`."""

    return list(preflight_z_scan_plan(stage_adapter, z_scan_config).positions)


def run_z_scan_stage_only(
    *,
    stage_adapter: Any,
    z_scan_config: ZScanConfig,
    stop_event: Any | None = None,
    on_status: StatusCallback | None = None,
    task_id: str | None = None,
) -> ZScanStageMoveResult:
    """Move the Z stage through the scan positions without any camera capture.

    Used to time / validate stage motion in isolation. Performs a full
    out-of-range preflight before any motion, is cancellable between moves and
    optionally returns to the task's initial position after all moves.
    """
    callback = on_status or _noop_status
    effective_task_id = str(task_id or new_task_id())
    plan = preflight_z_scan_plan(stage_adapter, z_scan_config)
    positions = list(plan.positions)
    initial_z_um = float(plan.anchor_z_um)
    latencies: list[float] = []
    prev_z = positions[0]
    total_steps = len(positions) - 1
    motion_started = False
    try:
        for index, z_um in enumerate(positions):
            _raise_if_cancelled(stop_event)
            from_z_um = initial_z_um if index == 0 else prev_z
            motion_started = True
            diagnostics = move_z_and_wait(
                stage_adapter, z_um, z_scan_config=z_scan_config,
                stop_event=stop_event, on_status=callback,
                task_id=effective_task_id, plane_index=index,
            )
            move_ms = float(diagnostics["move_ms"])
            latencies.append(float(move_ms))
            callback(
                "z_scan_stage_positioned",
                {
                    "step_index": index,
                    "total_steps": total_steps,
                    "from_z_um": float(from_z_um),
                    "z_um": float(z_um),
                    "distance_um": abs(float(z_um) - float(from_z_um)),
                    "move_ms": float(move_ms),
                    "z_diagnostics": diagnostics,
                },
            )
            prev_z = z_um
    except Exception as exc:
        outcome = perform_z_return(
            stage_adapter=stage_adapter,
            target_z_um=initial_z_um,
            requested=z_return_requested(z_scan_config),
            motion_started=motion_started,
            on_status=callback,
            task_id=effective_task_id,
            z_scan_config=z_scan_config,
        )
        attach_z_return_outcome(exc, outcome)
        raise
    outcome = perform_z_return(
        stage_adapter=stage_adapter,
        target_z_um=initial_z_um,
        requested=z_return_requested(z_scan_config),
        motion_started=motion_started,
        on_status=callback,
        task_id=effective_task_id,
        z_scan_config=z_scan_config,
    )
    return ZScanStageMoveResult(
        positions_visited=positions,
        move_latencies_ms=latencies,
        started_from_um=initial_z_um,
        return_outcome=outcome,
    )


def run_z_scan_autofocus(
    *,
    stage_adapter: Any,
    camera_adapter: Any,
    slm_adapter: Any,
    daq_adapter: Any,
    daq_config: DaqLineConfig,
    camera_config: CameraConfig,
    timing: TimingConfig,
    z_scan_config: ZScanConfig,
    laser_wavelength_nm: int = 488,
    task_id: str | None = None,
    waveform_builder: NIDaqWaveformBuilder | None = None,
    stop_event: Any | None = None,
    on_status: StatusCallback | None = None,
    on_focus_frame: FocusFrameCallback | None = None,
    keep_captured_stack: bool = False,
    z_scan_plan: ZScanPlan | None = None,
    mask_radius_mm: float = DEFAULT_MASK_RADIUS_MM,
) -> ZScanResult:
    """Range-check, connect-check, select the z-scan RO, then run ``run_z_scan``.

    Wraps :func:`run_z_scan` with the preconditions the GUI normally enforces:
    a full out-of-range preflight (raises before any motion), camera/SLM
    connection checks and automatic selection of the current wavelength's
    three-phase z-scan Running Order matching the configured exposure preset.
    """
    # Running Order helpers 局部 import：``adapters`` 体量大且含 ctypes /
    # SDK import 副作用，而本模块刻意保持 Qt-free 轻量；局部 import 同时避免
    # ``z_scan_core`` 经 ``adapters`` 形成潜在 import 环。
    from sim_control.adapters import find_best_running_order, find_z_scan_running_order

    plan = z_scan_plan or preflight_z_scan_plan(stage_adapter, z_scan_config)
    initial_z_um = float(plan.anchor_z_um)
    if not camera_adapter.is_connected():
        raise HardwareError("Z-Scan 拍图需要相机已连接。")
    if not slm_adapter.is_connected():
        raise HardwareError("Z-Scan 拍图需要 SLM 已连接。")
    running_orders = slm_adapter.list_running_orders()
    formal_idx, formal_name, formal_warnings = find_best_running_order(
        running_orders,
        wavelength_nm=int(laser_wavelength_nm),
        exposure_us=int(camera_config.exposure_us),
        mask_radius_mm=mask_radius_mm,
    )
    if formal_idx is None:
        raise HardwareError(
            "; ".join(formal_warnings) or "No matching formal SIM running order found."
        )
    z_scan_idx, z_scan_name, z_scan_warnings = find_z_scan_running_order(
        running_orders,
        wavelength_nm=int(laser_wavelength_nm),
        exposure_preset_ms=int(z_scan_config.exposure_preset_ms),
        mask_radius_mm=mask_radius_mm,
    )
    if z_scan_idx is None:
        raise HardwareError(
            "; ".join(z_scan_warnings) or "No matching z-scan running order found."
        )

    callback = on_status or _noop_status
    effective_task_id = str(task_id or new_task_id())
    for warning in formal_warnings:
        callback("formal_running_order_warning", {"message": warning})
    for warning in z_scan_warnings:
        callback("z_scan_running_order_warning", {"message": warning})

    result: ZScanResult | None = None
    operation_error: Exception | None = None
    scan_invoked = False
    try:
        selected = slm_adapter.select_running_order(z_scan_idx)
        verify_running_order_selection(selected, z_scan_idx, z_scan_name)
        callback(
            "z_scan_running_order_selected",
            {
                "running_order_index": int(z_scan_idx),
                "running_order_name": z_scan_name,
            },
        )
        scan_invoked = True
        result = run_z_scan(
            stage_adapter=stage_adapter,
            camera_adapter=camera_adapter,
            slm_adapter=slm_adapter,
            daq_adapter=daq_adapter,
            daq_config=daq_config,
            camera_config=camera_config,
            timing=timing,
            z_scan_config=z_scan_config,
            laser_wavelength_nm=int(laser_wavelength_nm),
            task_id=effective_task_id,
            waveform_builder=waveform_builder,
            stop_event=stop_event,
            on_status=on_status,
            on_focus_frame=on_focus_frame,
            keep_captured_stack=keep_captured_stack,
            z_scan_plan=plan,
        )
    except Exception as exc:
        operation_error = exc

    disarm = getattr(camera_adapter, "disarm", None)
    if callable(disarm):
        try:
            disarm()
        except Exception:
            logger.warning("Failed to disarm camera before Test Z-scan Return.", exc_info=True)
    try:
        daq_adapter.set_all_low(daq_config.device_name)
    except Exception:
        logger.warning("Failed to set DAQ outputs low before Test Z-scan Return.", exc_info=True)

    restore_errors: list[tuple[str, Exception]] = []
    try:
        selected = slm_adapter.select_running_order(formal_idx)
        verify_running_order_selection(selected, formal_idx, formal_name)
        callback(
            "running_order_restored",
            {
                "running_order_index": int(formal_idx),
                "running_order_name": formal_name,
            },
        )
    except Exception as restore_exc:
        restore_message = (
            "Failed to restore formal SIM running order "
            f"{formal_name!r} (index {int(formal_idx)}): {restore_exc}"
        )
        _report_restore_warning(
            callback,
            "running_order_restore_warning",
            {"message": restore_message},
        )
        restore_errors.append((restore_message, restore_exc))
    try:
        camera_adapter.apply_config(camera_config)
    except Exception as restore_exc:
        restore_message = (
            "Failed to restore formal camera configuration after Z-scan: "
            f"{restore_exc}"
        )
        _report_restore_warning(
            callback,
            "camera_config_restore_warning",
            {"message": restore_message},
        )
        restore_errors.append((restore_message, restore_exc))

    return_outcome = perform_z_return(
        stage_adapter=stage_adapter,
        target_z_um=initial_z_um,
        requested=z_return_requested(z_scan_config),
        motion_started=scan_invoked,
        on_status=callback,
        task_id=effective_task_id,
        z_scan_config=z_scan_config,
    )
    if operation_error is not None:
        attach_z_return_outcome(operation_error, return_outcome)
        if restore_errors:
            restore_message = "\n".join(message for message, _error in restore_errors)
            combined = HardwareError(f"{operation_error}\n{restore_message}")
            attach_z_return_outcome(combined, return_outcome)
            raise combined from operation_error
        raise operation_error
    if restore_errors:
        restore_message = "\n".join(message for message, _error in restore_errors)
        combined = HardwareError(restore_message)
        attach_z_return_outcome(combined, return_outcome)
        raise combined from restore_errors[0][1]
    if result is None:  # pragma: no cover - defensive type narrowing
        raise HardwareError("Z-scan completed without a result.")
    if return_outcome.requested:
        result = replace(result, return_outcome=return_outcome)
    return result


__all__ = [
    "FocusFrameCallback",
    "FocusFrameRecord",
    "ZReturnOutcome",
    "ZScanPlan",
    "ZFocusPoint",
    "ZScanResult",
    "ZScanStageMoveResult",
    "ZScanCancelled",
    "scan_positions",
    "run_z_scan",
    "preflight_z_scan_positions",
    "preflight_z_scan_plan",
    "run_z_scan_stage_only",
    "run_z_scan_autofocus",
    "attach_z_return_outcome",
    "pending_z_return_outcome",
    "perform_z_return",
    "z_return_requested",
]
