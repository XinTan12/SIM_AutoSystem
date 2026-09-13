"""Qt-free, illumination-free Z position test with no image or disk operations.

The only hardware interface accepted here is the Z stage. The GUI owns turning
off preview/illumination before starting this core and excluding concurrent work.
The test-only stage session supports readback during a synchronous move. The
trajectory consists of SDK queries, not independent measurements of optical focus.
"""

from __future__ import annotations

import copy
import logging
import math
import statistics
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field
from numbers import Real
from typing import Any

from .errors import HardwareError
from .models import ZScanConfig, new_task_id
from .z_scan_core import ZScanCancelled, preflight_z_scan_plan, z_return_requested
from .z_stability import (
    ZPositionCheckResult,
    ZStabilityCancelled,
    ZStabilitySample,
    next_z_sample_time,
    read_z_sample,
    test_z_position_check_settings,
    validate_z_stability_settings,
    z_clock_metadata,
)


logger = logging.getLogger(__name__)
StatusCallback = Callable[[str, dict[str, Any]], None]
RecordCallback = Callable[[dict[str, Any]], None]
# A blocked synchronous SDK call is not interruptible. Stop collecting with an
# explicit failure before an indefinitely blocked call can exhaust memory.
_MAX_SAMPLES_PER_MOVE = 100_000


@dataclass
class ZScanStabilityTestResult:
    """Small run result; high-volume samples are delivered through on_record."""

    task_id: str
    status: str = "complete"
    anchor_z_um: float | None = None
    target_positions_um: list[float] = field(default_factory=list)
    completed_steps: int = 0
    failed_steps: int = 0
    step_summaries: list[dict[str, Any]] = field(default_factory=list)
    return_outcome: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    record_errors: list[str] = field(default_factory=list)
    started_monotonic_s: float | None = None
    finished_monotonic_s: float | None = None
    sdk_session_metadata: dict[str, Any] = field(default_factory=dict)
    requested_stability: dict[str, Any] = field(default_factory=dict)
    effective_stability: dict[str, Any] = field(default_factory=dict)
    effective_position_check: dict[str, Any] = field(default_factory=dict)
    clock_metadata: dict[str, Any] = field(default_factory=dict)
    unsaved_records: list[dict[str, Any]] = field(default_factory=list, repr=False)

    def as_dict(self) -> dict[str, Any]:
        # Do not deepcopy all samples merely to discard them: the GUI receives
        # this summary and the independently owned writer receives each trace.
        return {
            "task_id": self.task_id,
            "status": self.status,
            "anchor_z_um": self.anchor_z_um,
            "target_positions_um": list(self.target_positions_um),
            "completed_steps": self.completed_steps,
            "failed_steps": self.failed_steps,
            "step_summaries": copy.deepcopy(self.step_summaries),
            "return_outcome": copy.deepcopy(self.return_outcome),
            "error": self.error,
            "record_errors": list(self.record_errors),
            "unsaved_record_count": len(self.unsaved_records),
            "started_monotonic_s": self.started_monotonic_s,
            "finished_monotonic_s": self.finished_monotonic_s,
            "measurement": "SDK Z position readback",
            "sdk_session_metadata": copy.deepcopy(self.sdk_session_metadata),
            "requested_stability": dict(self.requested_stability),
            "effective_stability": dict(self.effective_stability),
            "effective_position_check": dict(self.effective_position_check),
            "clock_metadata": dict(self.clock_metadata),
            "max_samples_per_move": _MAX_SAMPLES_PER_MOVE,
        }


def _sample_statistics(samples: list[dict[str, Any]]) -> dict[str, Any]:
    positions = [item["position_um"] for item in samples if item.get("position_um") is not None]
    errors = [item["position_error_um"] for item in samples if item.get("position_error_um") is not None]
    intervals = [item["actual_interval_ms"] for item in samples if item.get("actual_interval_ms") is not None]
    durations = [item["read_duration_ms"] for item in samples if item.get("read_duration_ms") is not None]
    return {
        "sample_count": len(samples),
        "valid_sample_count": len(positions),
        "out_of_tolerance_count": sum(item.get("within_tolerance") is False for item in samples),
        "max_abs_error_um": max(map(abs, errors)) if errors else None,
        "mean_error_um": statistics.fmean(errors) if errors else None,
        "peak_to_peak_um": max(positions) - min(positions) if positions else None,
        "drift_um": positions[-1] - positions[0] if positions else None,
        "actual_interval_min_ms": min(intervals) if intervals else None,
        "actual_interval_mean_ms": statistics.fmean(intervals) if intervals else None,
        "actual_interval_max_ms": max(intervals) if intervals else None,
        "read_duration_mean_ms": statistics.fmean(durations) if durations else None,
        "read_duration_max_ms": max(durations) if durations else None,
    }


def _record_summary(record: dict[str, Any]) -> dict[str, Any]:
    summary = {key: value for key, value in record.items() if key not in {"stability", "observation", "trajectory", "position_check"}}
    for phase in ("stability", "observation", "trajectory", "position_check"):
        detail = record.get(phase)
        if detail is None:
            summary[phase] = None
            continue
        samples = detail.get("samples", [])
        summary[phase] = {key: value for key, value in detail.items() if key != "samples"}
        summary[phase].update(_sample_statistics(samples))
    return copy.deepcopy(summary)


def run_z_scan_stability_test(
    stage_adapter: Any,
    z_scan_config: ZScanConfig,
    *,
    stop_event: Any | None = None,
    on_status: StatusCallback | None = None,
    on_record: RecordCallback | None = None,
    check_health: Callable[[], None] | None = None,
    task_id: str | None = None,
    clock: Callable[[], float] = time.perf_counter,
    sleep: Callable[[float], None] = time.sleep,
) -> ZScanStabilityTestResult:
    """Measure the configured grid, preserving failures and optional Return.

    A single valid new reading after successful SDK return releases
    the next move. Timeout, SDK, invalid readback, range, cancellation and writer
    errors stop the scan. No stability window or observation is performed.
    Return is attempted after any attempted motion when configured, ignoring a
    set stop event and a failed writer. Return never replaces the scan outcome.

    ``on_record`` receives one JSON-safe trace after each step and Return,
    including interrupted records. It may enqueue data but must not perform disk
    I/O on this thread. If omitted or if submission raises, the trace stays in
    ``result.unsaved_records``; it is excluded from the lightweight ``as_dict``.
    """
    config = copy.deepcopy(z_scan_config)
    result = ZScanStabilityTestResult(
        task_id=str(task_id or new_task_id()), started_monotonic_s=clock(),
        clock_metadata=z_clock_metadata(clock),
    )
    requested_return = z_return_requested(config)
    result.return_outcome = {
        "requested": requested_return, "attempted": False, "succeeded": False,
        "target_z_um": None, "final_z_um": None, "error": "",
    }
    motion_started = False
    latest_z_um: float | None = None
    last_progress_s: float | None = None
    last_progress_key: tuple[str, str, int | None] | None = None
    ranges: tuple[float, float] = (0.0, 0.0)
    check_settings = test_z_position_check_settings()
    session_stack = ExitStack()
    session: Any = None

    def checkpoint(*, returning: bool) -> None:
        if returning:
            return
        if stop_event is not None and stop_event.is_set():
            raise ZScanCancelled("Z position test cancelled.")
        if check_health is not None:
            check_health()

    def progress(record: dict[str, Any], phase: str, sample: ZStabilitySample | None = None) -> None:
        nonlocal last_progress_s, last_progress_key
        now = clock()
        key = (phase, record["record_kind"], record["step_index"])
        if on_status is None or (
            key == last_progress_key and last_progress_s is not None and now < last_progress_s + 0.1
        ):
            return
        # Short settling phases must remain visible; only repeated updates in
        # the same layer and phase are throttled, not the transition itself.
        last_progress_key = key
        last_progress_s = now
        payload = {
            "task_id": result.task_id,
            "step_index": record["step_index"],
            "total_steps": len(result.target_positions_um),
            "record_kind": record["record_kind"],
            "phase": phase,
            "measured_z_um": sample.position_um if sample is not None else record.get("measured_z_um"),
            "error_nm": sample.position_error_um * 1000.0
            if sample is not None and sample.position_error_um is not None else None,
            "failed_steps": result.failed_steps,
        }
        try:
            on_status("z_stability_test_progress", payload)
        except Exception:
            logger.warning("Failed to report Z position test progress.", exc_info=True)

    def check_sample(sample: ZStabilitySample, record: dict[str, Any], phase: str) -> None:
        if sample.position_um is not None and not ranges[0] <= sample.position_um <= ranges[1]:
            raise HardwareError(
                f"Z readback {sample.position_um:.6f} um is outside stage range "
                f"[{ranges[0]:.6f}, {ranges[1]:.6f}] um."
            )
        progress(record, phase, sample)

    def measure(target: float, index: int | None, *, returning: bool) -> tuple[dict[str, Any], Exception | None]:
        nonlocal motion_started
        record: dict[str, Any] = {
            "task_id": result.task_id,
            "record_kind": "return" if returning else "step", "step_index": index,
            "requested_z_um": target, "from_z_um": latest_z_um,
            "move_start_monotonic_s": None, "move_complete_monotonic_s": None,
            "move_ms": None, "measured_z_um": None, "readback_step_um": None,
            "position_passed": False, "status": "running", "error": "",
            "stability": {"status": "not_measured", "passed": None, "samples": []},
            "observation": {"status": "not_measured", "passed": None, "samples": []},
            "position_check": None, "trajectory": {"samples": []},
            "zero_requested_displacement": False,
            "arrival_observation_limited": False, "arrival_observation_note": "",
            "events": {
                "sdk_returned_monotonic_s": None, "first_in_tolerance_monotonic_s": None,
                "stable_window_started_monotonic_s": None,
                "stable_criteria_met_monotonic_s": None, "gate_confirmed_monotonic_s": None,
                "check_not_before_monotonic_s": None,
            },
            "timing_metrics": {
                "first_in_tolerance_ms": None, "settling_after_first_arrival_ms": None,
                "confirmation_window_ms": None, "post_return_wait_ms": None, "ready_ms": None,
            },
        }
        baseline_ready = threading.Event()
        command_started = threading.Event()
        command_returned = threading.Event()
        abort_sampler = threading.Event()
        state_lock = threading.Lock()
        state: dict[str, Any] = {"error": None, "returned_s": None, "succeeded": False}
        previous_read_started_s: float | None = None
        first_check_started_s: float | None = None
        gate_status = "not_started"
        thread: threading.Thread | None = None

        def fail(exc: Exception) -> None:
            with state_lock:
                if state["error"] is None:
                    state["error"] = exc
            if command_started.is_set() and not command_returned.is_set():
                progress(record, "waiting_for_sdk")

        def read_one(phase: str, origin_s: float) -> ZStabilitySample:
            nonlocal previous_read_started_s
            if len(record["trajectory"]["samples"]) >= _MAX_SAMPLES_PER_MOVE:
                raise HardwareError(
                    f"Z trajectory reached its {_MAX_SAMPLES_PER_MOVE} sample memory limit; "
                    "sampling stopped, waiting for the synchronous SDK call to finish."
                )
            sample, failure, original_error = read_z_sample(
                session, target, started_s=origin_s,
                previous_read_started_s=previous_read_started_s,
                position_tolerance_um=check_settings.position_tolerance_um,
                clock=clock, read_position=session.read_position_sample,
            )
            previous_read_started_s = sample.read_started_monotonic_s
            item = asdict(sample)
            item.update(
                phase=phase, since_move_start_ms=None, eligible_for_position_check=False,
                position_check_attempted=phase == "post_return",
            )
            record["trajectory"]["samples"].append(item)
            record["measured_z_um"] = sample.position_um
            if failure is not None:
                item["failure_status"] = failure
                raise HardwareError(f"Z readback failed: {original_error}") from original_error
            check_sample(sample, record, "position_check" if phase == "post_return" else phase)
            return sample

        def wait_until(due_s: float, *, wake_on_return: bool) -> None:
            # Event.wait interrupts the in-motion cadence as soon as DataSet
            # returns. Recheck the clock after EVERY wake, including early ones.
            while True:
                checkpoint(returning=returning)
                if abort_sampler.is_set() or (wake_on_return and command_returned.is_set()):
                    return
                remaining = due_s - clock()
                if remaining <= 0.0:
                    return
                if wake_on_return and clock is time.perf_counter and sleep is time.sleep:
                    command_returned.wait(remaining)
                else:
                    sleep(remaining)

        def timeout() -> None:
            nonlocal gate_status
            gate_status = "timeout"
            raise HardwareError(
                f"Z did not reach target tolerance within {check_settings.timeout_ms:g} ms after SDK return."
            )

        def sample_loop() -> None:
            nonlocal first_check_started_s, gate_status
            try:
                checkpoint(returning=returning)
                baseline = read_one("pre_move", clock())
                record["from_z_um"] = baseline.position_um
                record["zero_requested_displacement"] = abs(target - float(baseline.position_um)) <= 1e-12
                baseline_ready.set()
                command_started.wait()
                if abort_sampler.is_set():
                    return
                while True:
                    checkpoint(returning=returning)
                    if abort_sampler.is_set():
                        return
                    with state_lock:
                        returned_s = state["returned_s"]
                        succeeded = state["succeeded"]
                        move_error = state["error"]
                        origin = float(record["move_start_monotonic_s"])
                    if move_error is not None:
                        return
                    if returned_s is None:
                        due = next_z_sample_time(
                            float(previous_read_started_s), clock(), check_settings.poll_interval_ms / 1000.0,
                        )
                        wait_until(due, wake_on_return=True)
                        # A return published while waiting starts an independent
                        # first-check schedule; never inherit the in-flight grid.
                        with state_lock:
                            if state["returned_s"] is not None:
                                continue
                        phase = "command_pending"
                    elif succeeded:
                        not_before = returned_s + check_settings.first_query_delay_ms / 1000.0
                        deadline = returned_s + check_settings.timeout_ms / 1000.0
                        if first_check_started_s is None:
                            if check_settings.first_query_delay_ms > 0.0:
                                progress(record, "delay_before_check")
                            due = not_before
                        else:
                            due = next_z_sample_time(
                                float(previous_read_started_s), clock(), check_settings.poll_interval_ms / 1000.0,
                            )
                        wait_until(min(due, deadline), wake_on_return=False)
                        if clock() >= deadline:
                            timeout()
                        gate_status = "running"
                        phase = "post_return"
                    else:
                        return
                    checkpoint(returning=returning)
                    if abort_sampler.is_set():
                        return
                    sample = read_one(phase, origin)
                    item = record["trajectory"]["samples"][-1]
                    with state_lock:
                        returned_s = state["returned_s"]
                        succeeded = state["succeeded"]
                        move_error = state["error"]
                    # Queries crossing return, or a race starting during the
                    # guard, remain trace-only even if they read the target.
                    eligible = bool(
                        item["position_check_attempted"] and succeeded and returned_s is not None
                        and sample.read_started_monotonic_s >= returned_s + check_settings.first_query_delay_ms / 1000.0
                    )
                    item["eligible_for_position_check"] = eligible
                    if eligible and first_check_started_s is None:
                        first_check_started_s = sample.read_started_monotonic_s
                    checkpoint(returning=returning)
                    if move_error is not None:
                        return
                    if eligible:
                        deadline = returned_s + check_settings.timeout_ms / 1000.0
                        if sample.monotonic_s > deadline:
                            timeout()
                        if sample.within_tolerance is True:
                            gate_status = "passed"
                            record["events"]["gate_confirmed_monotonic_s"] = clock()
                            progress(record, "position_passed", sample)
                            return
                        if clock() >= deadline:
                            timeout()
            except Exception as exc:
                fail(exc)
            finally:
                baseline_ready.set()

        try:
            checkpoint(returning=returning)
            progress(record, "pre_move")
            thread = threading.Thread(target=sample_loop, name="z-position-sampler", daemon=False)
            thread.start()
            baseline_ready.wait()
            with state_lock:
                baseline_error = state["error"]
            if baseline_error is not None:
                raise baseline_error
            checkpoint(returning=returning)
            progress(record, "command_pending")
            record["move_start_monotonic_s"] = clock()
            motion_started = True
            command_started.set()
            move_succeeded = False
            move_exception: Exception | None = None
            try:
                session.move_z_um(target)
            except Exception as exc:
                move_returned_s = clock()
                move_exception = exc
            else:
                move_returned_s = clock()
                move_succeeded = True
            finally:
                move_origin_s = record["move_start_monotonic_s"]
                raw_timing = getattr(session, "last_move_timing", {})
                if clock is time.perf_counter and raw_timing.get("clock") == "perf_counter":
                    raw_start = raw_timing.get("started_monotonic_s")
                    raw_finish = raw_timing.get("finished_monotonic_s")
                    if (
                        isinstance(raw_start, Real) and isinstance(raw_finish, Real)
                        and math.isfinite(raw_start) and math.isfinite(raw_finish)
                        and move_origin_s <= raw_start <= raw_finish <= move_returned_s
                    ):
                        move_origin_s, move_returned_s = raw_start, raw_finish
                # Publish success and exact boundaries together before waking
                # the sampler; wrapper preparation can never grant permission.
                with state_lock:
                    record["move_start_monotonic_s"] = move_origin_s
                    state["returned_s"] = move_returned_s
                    state["succeeded"] = move_succeeded
                    if move_exception is not None and state["error"] is None:
                        state["error"] = move_exception
                    if move_succeeded:
                        record["move_complete_monotonic_s"] = move_returned_s
                        record["events"]["check_not_before_monotonic_s"] = move_returned_s + check_settings.first_query_delay_ms / 1000.0
                record["events"]["sdk_returned_monotonic_s"] = move_returned_s
                record["move_ms"] = (move_returned_s - move_origin_s) * 1000.0
                command_returned.set()
            # Both synchronous calls must finish before Return or session exit.
            thread.join()
            with state_lock:
                fatal = state["error"]
            if fatal is not None:
                raise fatal
            record["position_passed"] = gate_status == "passed"
            record["status"] = "complete" if record["position_passed"] else "failed"
            return record, None
        except Exception as exc:
            fail(exc)
            record["status"] = "cancelled" if isinstance(exc, (ZScanCancelled, ZStabilityCancelled)) else "failed"
            record["error"] = str(exc)
            return record, exc
        finally:
            abort_sampler.set()
            command_started.set()
            if thread is not None and thread.ident is not None:
                thread.join()
            record["finished_monotonic_s"] = clock()
            origin = record["move_start_monotonic_s"]
            returned = record["move_complete_monotonic_s"]
            not_before = record["events"]["check_not_before_monotonic_s"]
            for item in record["trajectory"]["samples"]:
                item["since_move_start_ms"] = (item["monotonic_s"] - origin) * 1000.0 if origin is not None else None
                started = item["read_started_monotonic_s"]
                if origin is not None:
                    item["elapsed_ms"] = item["since_move_start_ms"]
                    if started < origin or item["phase"] == "pre_move":
                        item["phase"] = "pre_move"
                    elif returned is None or started < returned:
                        item["phase"] = "command_pending"
                    elif started < not_before:
                        item["phase"] = "post_return_guard"
                    else:
                        item["phase"] = "post_return"
                item["eligible_for_position_check"] = bool(
                    item["position_check_attempted"] and item["phase"] == "post_return" and item["position_um"] is not None
                    and item["error"] is None and ranges[0] <= item["position_um"] <= ranges[1]
                )
            # Copy after final classification so JSON and CSV agree, including
            # a late failed read preserved before the sampler raises.
            check_samples = [dict(item, elapsed_ms=(item["monotonic_s"] - returned) * 1000.0)
                             for item in record["trajectory"]["samples"] if item["position_check_attempted"]]
            confirmed = record["events"]["gate_confirmed_monotonic_s"]
            finished = confirmed if confirmed is not None else record["finished_monotonic_s"]
            final_gate_status = gate_status if gate_status in {"passed", "timeout"} else (
                "cancelled" if record["status"] == "cancelled" else "failed"
            )
            first_query = check_samples[0] if check_samples else None
            passed_query = check_samples[-1] if gate_status == "passed" and check_samples else None
            record["position_check"] = ZPositionCheckResult(
                status=final_gate_status, target_z_um=target, final_z_um=record["measured_z_um"],
                started_monotonic_s=returned, finished_monotonic_s=finished,
                elapsed_ms=(finished - returned) * 1000.0 if returned is not None else None,
                settings=check_settings,
                first_query_started_monotonic_s=first_query["read_started_monotonic_s"] if first_query else None,
                first_query_finished_monotonic_s=first_query["monotonic_s"] if first_query else None,
                first_query_delay_ms=(first_query["read_started_monotonic_s"] - returned) * 1000.0 if first_query else None,
                query_count=len(check_samples), passed_query_index=len(check_samples) if passed_query else None,
                passed_error_nm=passed_query["position_error_um"] * 1000.0 if passed_query else None,
                samples=tuple(check_samples),
            ).as_dict()
            if record["measured_z_um"] is not None and record["from_z_um"] is not None:
                record["readback_step_um"] = record["measured_z_um"] - record["from_z_um"]
            events, metrics = record["events"], record["timing_metrics"]
            # Exact raw boundaries may arrive after sampler cancellation/error.
            # Reconstruct arrival from the final trace, never wrapper prelude.
            motion_samples = [item for item in record["trajectory"]["samples"]
                              if origin is not None and item["phase"] != "pre_move"
                              and item["read_started_monotonic_s"] >= origin]
            first = events["first_in_tolerance_monotonic_s"] = next(
                (item["monotonic_s"] for item in motion_samples if item["within_tolerance"] is True), None,
            )
            record["arrival_observation_limited"] = bool(motion_samples and motion_samples[0]["within_tolerance"] is True)
            if first is not None and origin is not None:
                metrics["first_in_tolerance_ms"] = (first - origin) * 1000.0
            if confirmed is not None and returned is not None:
                metrics["post_return_wait_ms"] = (confirmed - returned) * 1000.0
            if confirmed is not None and origin is not None:
                metrics["ready_ms"] = (confirmed - origin) * 1000.0
            if record["zero_requested_displacement"]:
                record["arrival_observation_note"] = "Zero requested displacement; exclude from actual-move timing statistics."
            elif record["arrival_observation_limited"]:
                record["arrival_observation_note"] = "First post-command SDK query was already in tolerance; actual arrival instant was not captured."

    def submit(record: dict[str, Any]) -> Exception | None:
        if on_record is None:
            result.unsaved_records.append(record)
            return None
        try:
            on_record(record)
        except Exception as exc:
            result.unsaved_records.append(record)
            result.record_errors.append(str(exc))
            return exc
        return None

    try:
        validate_z_stability_settings(config.stability)
        result.requested_stability = asdict(config.stability)
        result.effective_position_check = asdict(check_settings)
        checkpoint(returning=False)
        if stage_adapter is None:
            raise HardwareError("No Z stage adapter is available.")
        connected = getattr(stage_adapter, "is_connected", False)
        if not (connected() if callable(connected) else connected):
            stage_adapter.connect()
        if not callable(getattr(stage_adapter, "z_stability_test_session", None)):
            raise HardwareError("Z stage does not support a concurrent-readback test session.")
        session = session_stack.enter_context(stage_adapter.z_stability_test_session())
        raw_anchor = session.get_position_um()
        if isinstance(raw_anchor, bool) or not isinstance(raw_anchor, Real) or not math.isfinite(float(raw_anchor)):
            raise HardwareError("Initial Z readback must be a finite number.")
        plan = preflight_z_scan_plan(session, config, stage_position_um=float(raw_anchor))
        anchor = float(plan.anchor_z_um)
        raw_min, raw_max = session.get_z_ranges_um()
        ranges = (float(raw_min), float(raw_max))
        if (
            not all(math.isfinite(value) for value in (*ranges, anchor, *plan.positions))
            or ranges[0] > ranges[1]
            or not ranges[0] <= anchor <= ranges[1]
            or any(not ranges[0] <= value <= ranges[1] for value in plan.positions)
        ):
            raise HardwareError("Z initial position, targets and stage range must be finite and in range.")
        result.anchor_z_um = anchor
        result.target_positions_um = list(plan.positions)
        latest_z_um = anchor
        session.prepare_targets_um([*plan.positions, *([anchor] if requested_return else [])])
        result.sdk_session_metadata = copy.deepcopy(session.metadata)
        result.return_outcome.update(target_z_um=result.anchor_z_um, final_z_um=result.anchor_z_um)
        if on_status is not None:
            on_status("z_stability_test_started", {
                "task_id": result.task_id, "anchor_z_um": result.anchor_z_um,
                "target_positions_um": list(plan.positions), "total_steps": len(plan.positions),
                "sdk_session_metadata": copy.deepcopy(result.sdk_session_metadata),
                "requested_stability": dict(result.requested_stability),
                "effective_stability": dict(result.effective_stability),
                "effective_position_check": dict(result.effective_position_check),
                "clock_metadata": dict(result.clock_metadata),
            })
        for index, target in enumerate(plan.positions, start=1):
            checkpoint(returning=False)
            record, fatal = measure(target, index, returning=False)
            latest_z_um = record["measured_z_um"]
            result.step_summaries.append(_record_summary(record))
            if record["status"] in {"complete", "position_failed"}:
                result.completed_steps += 1
            if record["status"] in {"position_failed", "failed"}:
                result.failed_steps += 1
            submission_error = submit(record)
            if fatal is not None:
                raise fatal
            if submission_error is not None:
                raise submission_error
            checkpoint(returning=False)
    except Exception as exc:
        result.status = "cancelled" if isinstance(exc, (ZScanCancelled, ZStabilityCancelled)) else "failed"
        result.error = str(exc)
    finally:
        if requested_return and motion_started and result.anchor_z_um is not None:
            # Cancellation/writer failures cannot prevent the already configured
            # Return. Only the stage and its range/readback checks are involved.
            record, fatal = measure(result.anchor_z_um, None, returning=True)
            result.return_outcome = {
                "requested": True, "attempted": True,
                "succeeded": bool(record["position_passed"]),
                "target_z_um": result.anchor_z_um,
                "final_z_um": record["measured_z_um"],
                "error": record["error"],
                "record": _record_summary(record),
            }
            submit(record)
        elif result.anchor_z_um is not None:
            result.return_outcome.update(final_z_um=latest_z_um)
        try:
            session_stack.close()
        except Exception as exc:
            if not result.error:
                result.status, result.error = "failed", str(exc)
            else:
                result.record_errors.append(f"Z test session cleanup failed: {exc}")
        result.finished_monotonic_s = clock()
        if on_status is not None:
            try:
                on_status("z_stability_test_finished", result.as_dict())
            except Exception:
                logger.warning("Failed to report the Z position test result.", exc_info=True)
    return result


__all__ = ["ZScanStabilityTestResult", "run_z_scan_stability_test"]
