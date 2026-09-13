"""One owned SDK reader for pre-exposure, exposure and post-exposure Z records.

All file operations belong to the supplied asynchronous record sink. The owner
performs synchronous moves only while the reader is paused. A successful gate
means one SDK readback was within tolerance, never continuous optical stability.
"""

from __future__ import annotations

import copy
import math
import threading
import time
from dataclasses import asdict
from typing import Any, Callable

from .errors import HardwareError
from .stage_adapter import Ti2ZStageAdapter
from .z_stability import (
    ZAcquisitionPositionSettings, next_z_sample_time, read_z_sample,
    validate_z_acquisition_position_settings, z_clock_metadata,
)


MAX_SAMPLES_PER_RECORD = 100_000


class _CombinedStopEvent:
    def __init__(self, monitor: ZAcquisitionMonitor) -> None:
        self.monitor = monitor

    def is_set(self) -> bool:
        m = self.monitor
        return m._fatal is not None or m._cancelled()

    def wait(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.perf_counter() + timeout
        while not self.is_set():
            remaining = None if deadline is None else deadline - time.perf_counter()
            if remaining is not None and remaining <= 0:
                return False
            with self.monitor._condition:
                self.monitor._condition.wait(.01 if remaining is None else min(.01, remaining))
        return True


class _PythonStageSession:
    """Serial fallback for simulation/test adapters without a raw SDK session."""

    def __init__(self, adapter: Any) -> None:
        if isinstance(adapter, Ti2ZStageAdapter):
            raise HardwareError("Real Ti2 acquisition requires its raw SDK session.")
        self.adapter = adapter
        self.last_move_timing: dict[str, Any] = {}
        self.metadata = {"backend": "python_adapter", "conversion": {"um_per_device_unit": None},
                         "measurement": "SDK Z position readback"}

    def __enter__(self) -> _PythonStageSession:
        return self

    def __exit__(self, *args: Any) -> None:
        pass

    @property
    def is_connected(self) -> bool:
        return bool(getattr(self.adapter, "is_connected", True))

    def get_z_ranges_um(self) -> tuple[float, float]:
        return self.adapter.get_z_ranges_um()

    def get_position_um(self) -> float:
        return self.adapter.get_position_um()

    def prepare_targets_um(self, targets: list[float]) -> None:
        lower, upper = self.get_z_ranges_um()
        for target in targets:
            if not math.isfinite(target) or not lower <= target <= upper:
                raise ValueError(f"Z target {target!r} is outside range {lower!r}..{upper!r}.")

    def read_position_sample(self) -> dict[str, Any]:
        return {"position_um": self.adapter.get_position_um(), "position_dev": None}

    def move_z_um(self, target: float) -> None:
        self.adapter.move_z_um(target)


class ZAcquisitionMonitor:
    def __init__(
        self, stage_adapter: Any, settings: ZAcquisitionPositionSettings, *,
        task_id: str, targets_um: list[float], stop_event: Any | None = None,
        record_sink: Any | None = None, on_status: Callable[[str, dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.perf_counter,
        max_samples_per_record: int = MAX_SAMPLES_PER_RECORD,
    ) -> None:
        validate_z_acquisition_position_settings(settings)
        if isinstance(max_samples_per_record, bool) or max_samples_per_record < 1:
            raise ValueError("max_samples_per_record must be positive.")
        self.stage_adapter, self.settings = stage_adapter, settings
        self.task_id, self.targets_um = task_id, list(targets_um)
        self.stop_event, self.record_sink, self.on_status = stop_event, record_sink, on_status
        self.clock, self.max_samples_per_record = clock, max_samples_per_record
        self.session: Any = None
        self._condition = threading.Condition()
        self._phase = "paused"
        self._generation = 0
        self._reader_ready_generation = -1
        self._reading = False
        self._shutdown = False
        self._thread: threading.Thread | None = None
        self._fatal: HardwareError | None = None
        self._ignore_cancel = False
        self._ignore_sink_failure = False
        self._record: dict[str, Any] | None = None
        self._record_number = 0
        self._previous_read_started_s: float | None = None
        self._latest_position_um: float | None = None
        self._ranges: tuple[float, float] = (float("nan"), float("nan"))
        self._prepared: set[float] = set()
        self.summaries: list[dict[str, Any]] = []
        self.unsaved_records: list[dict[str, Any]] = []
        self.combined_stop_event = _CombinedStopEvent(self)

    def __enter__(self) -> ZAcquisitionMonitor:
        factory = getattr(self.stage_adapter, "z_acquisition_session", None)
        session = factory() if callable(factory) else _PythonStageSession(self.stage_adapter)
        self.session = session.__enter__()
        try:
            if not self.session.is_connected:
                raise HardwareError("Z stage is not connected.")
            self._ranges = tuple(map(float, self.session.get_z_ranges_um()))
            if not all(map(math.isfinite, self._ranges)) or self._ranges[0] > self._ranges[1]:
                raise HardwareError("Invalid Z travel range.")
            self.session.prepare_targets_um(self.targets_um)
            self._prepared.update(self.targets_um)
            self._thread = threading.Thread(target=self._reader_loop, name="z-acquisition-reader", daemon=False)
            self._thread.start()
            return self
        except BaseException:
            self.session.__exit__(None, None, None)
            self.session = None
            raise

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        try:
            self.pause()
            if self._record is not None:
                try:
                    self.finish_record("cancelled" if self._cancelled() and self._fatal is None else "failed",
                                       str(exc or self._fatal or "Record was not completed."))
                except Exception:
                    if exc is None:
                        raise
        finally:
            with self._condition:
                self._shutdown = True
                self._condition.notify_all()
            if self._thread is not None:
                self._thread.join()
            if self.session is not None:
                self.session.__exit__(exc_type, exc, tb)

    @property
    def active_record(self) -> bool:
        return self._record is not None

    @property
    def latest_position_um(self) -> float | None:
        return self._latest_position_um

    @property
    def metadata(self) -> dict[str, Any]:
        return {"measurement": "SDK Z position readback", "clock": z_clock_metadata(self.clock),
                "effective_position_check": asdict(self.settings),
                "sdk_session_metadata": copy.deepcopy(self.session.metadata) if self.session else {},
                "max_samples_per_record": self.max_samples_per_record}

    def handoff_report_state(self) -> dict[str, Any]:
        """Publish final session facts and rejected records through memory only.

        Call after the context exits so automatically retained failure records
        are included. The sink deduplicates rejected records by record ID.
        """
        self.pause()
        metadata = self.metadata
        if self.record_sink is not None:
            update = getattr(self.record_sink, "update_run_metadata", None)
            if callable(update):
                update(metadata)
            note = getattr(self.record_sink, "note_unaccepted_records", None)
            if callable(note):
                note(self.unsaved_records)
        return {**metadata, "unaccepted_record_count": len(self.unsaved_records)}

    def _cancelled(self) -> bool:
        return not self._ignore_cancel and self.stop_event is not None and self.stop_event.is_set()

    def _set_fatal(self, error: Exception | str) -> None:
        with self._condition:
            if self._fatal is None:
                self._fatal = error if isinstance(error, HardwareError) else HardwareError(str(error))
            self._condition.notify_all()

    def check_health(self) -> None:
        if self._fatal is not None:
            raise self._fatal
        if self.record_sink is not None and not self._ignore_sink_failure:
            try:
                self.record_sink.check_health()
            except Exception as exc:
                self._set_fatal(exc)
                raise self._fatal from exc
        if self._cancelled():
            # z_scan_core imports this monitor; defer the cancellation import.
            from .z_scan_core import ZScanCancelled
            raise ZScanCancelled("Z acquisition cancelled.")

    def pause(self) -> None:
        with self._condition:
            self._phase = "paused"
            self._generation += 1
            self._condition.notify_all()
            while self._reading:
                self._condition.wait()

    def _status(self, phase: str, sample: dict[str, Any] | None = None) -> None:
        if self.on_status is None or self._record is None:
            return
        detail = {key: self._record.get(key) for key in
                  ("task_id", "record_id", "plane_index", "capture_kind", "target_z_um")}
        detail.update(position_um=(sample or {}).get("position_um", self._latest_position_um),
                      error_nm=(sample or {}).get("error_nm"))
        self.on_status(phase, detail)

    def move_and_check(
        self, target_um: float, *, capture_kind: str, plane_index: int | None = None,
        image_path: str | None = None, ignore_cancel: bool = False, ignore_sink_failure: bool = False,
    ) -> dict[str, Any]:
        self.pause()
        if self._record is not None:
            raise RuntimeError("Finish the active Z record before the next move.")
        self._ignore_cancel, self._ignore_sink_failure = ignore_cancel, ignore_sink_failure
        if capture_kind == "return" and (ignore_cancel or ignore_sink_failure):
            self._fatal = None
        self.check_health()
        target = float(target_um)
        if target not in self._prepared:
            self.session.prepare_targets_um([target])
            self._prepared.add(target)
        self._record_number += 1
        self._previous_read_started_s = None
        self._record = {
            "record_id": f"{self.task_id}_z_{self._record_number:04d}", "task_id": self.task_id,
            "capture_kind": capture_kind, "plane_index": plane_index, "target_z_um": target,
            "image_path": str(image_path) if image_path is not None else None,
            "settings": asdict(self.settings), "sdk_session_metadata": self.session.metadata,
            "move": {}, "events": {}, "pre_check": None, "post_check": None,
            "capture_stats": {}, "samples": [], "frame_count": 0, "images_complete": False,
            "status": "running", "error": None, "stability": {"status": "not_measured", "passed": None},
        }
        started = self.clock()
        self._record["move"]["started_monotonic_s"] = started
        try:
            self.session.move_z_um(target)
        except Exception as exc:
            self._set_fatal(exc)
            raise self._fatal from exc
        finally:
            finished = self.clock()
            timing = self.session.last_move_timing
            sdk_start = timing.get("started_monotonic_s", started)
            sdk_end = timing.get("finished_monotonic_s", finished)
            self._record["move"].update(started_monotonic_s=sdk_start, finished_monotonic_s=sdk_end,
                                       duration_ms=(sdk_end - sdk_start) * 1000.0)
            self._record["events"]["sdk_returned_monotonic_s"] = sdk_end
        self.check_health()
        self._run_gate("pre_check", sdk_end)
        return self.record_summary()

    def _run_gate(self, phase: str, boundary: float) -> None:
        assert self._record is not None
        with self._condition:
            self._record[phase] = {
                "status": "running", "started_monotonic_s": boundary,
                "finished_monotonic_s": None, "elapsed_ms": None, "query_count": 0,
                "first_query_started_monotonic_s": None, "first_query_finished_monotonic_s": None,
                "first_query_delay_ms": None, "passed_query_index": None, "passed_error_nm": None,
                "final_z_um": None,
            }
            self._phase = phase
            self._generation += 1
            self._condition.notify_all()
        self._status(phase)
        try:
            while True:
                self.check_health()
                with self._condition:
                    result = self._record[phase]
                    if result["status"] == "passed":
                        return
                    if result["status"] == "timeout":
                        raise HardwareError(f"Z {phase} timed out after {self.settings.timeout_ms:g} ms.")
                    self._condition.wait(.005)
        except BaseException as exc:
            with self._condition:
                result = self._record[phase]
                if result["status"] == "running":
                    result["status"] = "cancelled" if self._cancelled() and self._fatal is None else "failed"
                    result["finished_monotonic_s"] = self.clock()
                    result["elapsed_ms"] = (result["finished_monotonic_s"] - boundary) * 1000.0
                result["error"] = str(exc)
            self.pause()
            # Cancellation may arrive while a synchronous read is blocked.
            # Once it returns, its SDK failure is the stronger outcome.
            if self._fatal is not None:
                result["status"] = "failed"
                result["error"] = str(self._fatal)
                raise self._fatal from exc
            raise

    def start_capture(self) -> None:
        self.check_health()
        if self._record is None or (self._record.get("pre_check") or {}).get("status") != "passed":
            raise HardwareError("Image acquisition requires a passed pre-exposure Z check.")
        with self._condition:
            self._record["events"]["capture_started_monotonic_s"] = self.clock()
            self._phase = "capture"
            self._generation += 1
            generation = self._generation
            self._condition.notify_all()
            while self._reader_ready_generation < generation and self._fatal is None and not self._cancelled():
                self._condition.wait(.005)
        self.check_health()
        self._status("capture")

    def mark_event(self, name: str, timestamp: float | None = None) -> None:
        if self._record is None:
            raise RuntimeError("No active Z acquisition record.")
        with self._condition:
            self._record["events"][name if name.endswith("_monotonic_s") else f"{name}_monotonic_s"] = (
                self.clock() if timestamp is None else timestamp)

    def complete_capture(self, frame_count: int) -> None:
        if self._record is None:
            raise RuntimeError("No active Z acquisition record.")
        boundary = self.clock()
        with self._condition:
            self._record["frame_count"] = int(frame_count)
            self._record["images_complete"] = True
            self._record["events"]["images_validated_monotonic_s"] = boundary
        # A query already in flight retains phase=capture and cannot pass this
        # gate. The generation change schedules an immediate new query next.
        self._run_gate("post_check", boundary)

    def record_summary(self) -> dict[str, Any]:
        if self._record is None:
            return copy.deepcopy(self.summaries[-1]) if self.summaries else {}
        with self._condition:
            summary = {key: copy.deepcopy(value) for key, value in self._record.items() if key != "samples"}
            samples = self._record["samples"]
            capture = [item for item in samples if item["phase"] == "capture"
                       and item["position_um"] is not None and item.get("error") is None]
            positions = [item["position_um"] for item in capture]
            errors = [item["position_error_um"] for item in capture]
            summary["sample_count"] = len(samples)
            # Existing plane metadata uses the pre-exposure measured position
            # when selecting the best focus; post-exposure drift must not
            # change that coordinate or the established timing field meaning.
            move = summary["move"]
            summary.update(
                measured_z_um=(summary.get("pre_check") or {}).get("final_z_um"),
                move_ms=move.get("duration_ms"),
                move_start_monotonic_s=move.get("started_monotonic_s"),
                move_complete_monotonic_s=move.get("finished_monotonic_s"),
                time_basis="time.perf_counter",
            )
            summary["capture_stats"] = {
                "sample_count": sum(item["phase"] == "capture" for item in samples),
                "valid_sample_count": len(capture),
                "out_of_tolerance_count": sum(item["within_tolerance"] is False for item in capture),
                "max_abs_error_um": max(map(abs, errors)) if errors else None,
                "peak_to_peak_um": max(positions) - min(positions) if positions else None,
            }
        return summary

    def finish_record(self, status: str = "complete", error: str | None = None) -> dict[str, Any]:
        self.pause()
        if self._record is None:
            return {}
        self._record.update(status=status, error=str(error) if error is not None else None)
        self._record["events"]["record_finished_monotonic_s"] = self.clock()
        summary = self.record_summary()
        self._record["capture_stats"] = summary["capture_stats"]
        record, self._record = self._record, None
        try:
            if self.record_sink is None:
                self.unsaved_records.append(record)
            else:
                self.record_sink.submit_record(record)
        except Exception as exc:
            self.unsaved_records.append(record)
            summary["record_save_error"] = str(exc)
            self.summaries.append(summary)
            if not self._ignore_sink_failure:
                self._set_fatal(exc)
                raise self._fatal from exc
            return summary
        self.summaries.append(summary)
        return summary

    def _reader_loop(self) -> None:
        next_read = 0.0
        scheduled_generation = -1
        while True:
            with self._condition:
                while self._phase == "paused" and not self._shutdown:
                    self._condition.wait()
                if self._shutdown:
                    return
                phase, generation = self._phase, self._generation
                if generation != scheduled_generation:
                    next_read, scheduled_generation = self.clock(), generation
                self._reader_ready_generation = generation
                self._condition.notify_all()
            try:
                self.check_health()
            except Exception as exc:
                if not self._cancelled():
                    self._set_fatal(exc)
                with self._condition:
                    self._phase = "paused"
                    self._condition.notify_all()
                continue
            with self._condition:
                if generation != self._generation or self._phase == "paused":
                    continue
                delay = next_read - self.clock()
                if delay > 0:
                    self._condition.wait(min(delay, .01))
                    continue
                record = self._record
                assert record is not None
                gate = record[phase] if phase in {"pre_check", "post_check"} else None
                now = self.clock()
                if gate is not None and now > gate["started_monotonic_s"] + self.settings.timeout_ms / 1000:
                    self._finish_gate(gate, "timeout", now)
                    continue
                if len(record["samples"]) >= self.max_samples_per_record:
                    self._set_fatal(HardwareError(f"Z record sample capacity {self.max_samples_per_record} reached; no further samples collected."))
                    self._phase = "paused"
                    continue
                self._reading = True
            try:
                sample, failure, error = read_z_sample(
                    self.session, record["target_z_um"], started_s=record["move"]["started_monotonic_s"],
                    previous_read_started_s=self._previous_read_started_s,
                    position_tolerance_um=self.settings.position_tolerance_um,
                    clock=self.clock, read_position=self.session.read_position_sample,
                )
                item = asdict(sample)
                item.update(phase=phase, query_started_monotonic_s=sample.read_started_monotonic_s,
                            query_finished_monotonic_s=sample.read_finished_monotonic_s,
                            query_duration_ms=sample.read_duration_ms, z_um=sample.position_um,
                            raw_position=sample.position_dev,
                            error_nm=sample.position_error_um * 1000 if sample.position_error_um is not None else None,
                            position_check_attempted=gate is not None, eligible_for_position_check=False)
                if failure is None and not self._ranges[0] <= sample.position_um <= self._ranges[1]:
                    failure, error = "invalid_readback", HardwareError("SDK Z readback is outside travel range.")
                    item["error"] = str(error)
                with self._condition:
                    record["samples"].append(item)
                    self._previous_read_started_s = sample.read_started_monotonic_s
                    if failure is None:
                        self._latest_position_um = sample.position_um
                        try:
                            self.stage_adapter.latest_position_um = sample.position_um
                        except (AttributeError, TypeError):
                            pass
                    if gate is not None:
                        gate["query_count"] += 1
                        gate["final_z_um"] = sample.position_um
                        if gate["first_query_started_monotonic_s"] is None:
                            gate["first_query_started_monotonic_s"] = sample.read_started_monotonic_s
                            gate["first_query_finished_monotonic_s"] = sample.read_finished_monotonic_s
                            gate["first_query_delay_ms"] = (sample.read_started_monotonic_s - gate["started_monotonic_s"]) * 1000
                        eligible = failure is None and sample.read_started_monotonic_s >= gate["started_monotonic_s"]
                        item["eligible_for_position_check"] = eligible
                        deadline = gate["started_monotonic_s"] + self.settings.timeout_ms / 1000
                        if sample.monotonic_s > deadline:
                            self._finish_gate(gate, "timeout", sample.monotonic_s)
                        elif eligible and sample.within_tolerance and generation == self._generation:
                            gate.update(passed_query_index=gate["query_count"], passed_error_nm=item["error_nm"])
                            record["events"][f"{phase}_passed_monotonic_s"] = sample.monotonic_s
                            self._finish_gate(gate, "passed", sample.monotonic_s)
                    next_read = next_z_sample_time(sample.read_started_monotonic_s, self.clock(), self.settings.poll_interval_ms / 1000)
                if failure is not None:
                    self._set_fatal(HardwareError(f"Z readback failed: {error}"))
                if gate is not None and gate["status"] == "passed":
                    self._status("position_passed", item)
            except Exception as exc:
                self._set_fatal(exc)
            finally:
                with self._condition:
                    self._reading = False
                    self._condition.notify_all()

    def _finish_gate(self, gate: dict[str, Any], status: str, finished: float) -> None:
        gate.update(status=status, finished_monotonic_s=finished,
                    elapsed_ms=(finished - gate["started_monotonic_s"]) * 1000)
        self._phase = "paused"
        self._condition.notify_all()
