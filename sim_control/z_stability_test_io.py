"""Bounded asynchronous reports for SDK Z-position readback tests.

Only the writer thread touches the filesystem or Matplotlib. The capture-side
API snapshots JSON-compatible records in memory, and may wait for queue space
between moves. The raw JSONL and CSV streams are flushed after every record;
the GUI never needs to retain the full sample history.
"""

from __future__ import annotations

import csv
import json
import math
import os
import queue
import statistics
import threading
import time
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO


class ZStabilityTestSaveError(RuntimeError):
    """The position test must stop submitting new moves after a save failure."""


_SAMPLE_FIELDS = (
    "record_kind", "step_index", "phase", "sample_index", "requested_z_um",
    "position_um", "position_error_um", "error_nm", "within_tolerance",
    "monotonic_s", "elapsed_ms", "read_started_monotonic_s",
    "read_finished_monotonic_s", "read_duration_ms", "actual_interval_ms",
    "readback_error", "position_dev", "since_move_start_ms",
    "read_started_since_move_start_ms", "read_finished_since_move_start_ms",
    "position_check_attempted", "eligible_for_position_check",
)

_TIMING_FIELDS = (
    "first_in_tolerance_ms", "settling_after_first_arrival_ms",
    "confirmation_window_ms", "post_return_wait_ms", "ready_ms",
)

_EVENT_FIELDS = (
    "first_in_tolerance_monotonic_s", "stable_window_started_monotonic_s",
    "stable_criteria_met_monotonic_s", "gate_confirmed_monotonic_s",
    "sdk_returned_monotonic_s",
    "check_not_before_monotonic_s",
)

_POSITION_CHECK_FIELDS = (
    "status", "started_monotonic_s", "finished_monotonic_s", "elapsed_ms",
    "first_query_started_monotonic_s", "first_query_finished_monotonic_s",
    "first_query_delay_ms", "query_count", "passed_query_index", "passed_error_nm",
)

_STEP_FIELDS = (
    "record_kind", "step_index", "status", "position_passed", "error",
    "from_z_um", "requested_z_um", "measured_z_um", "requested_step_um",
    "readback_step_um", "position_error_nm", "move_start_monotonic_s",
    "move_complete_monotonic_s", "move_ms", "settle_status", "settle_elapsed_ms",
    "settle_stable_for_ms", "settle_sample_count", "observation_status",
    "observation_duration_ms", "observation_sample_count", "observation_passed",
    "observation_error_min_nm", "observation_error_max_nm",
    "observation_max_abs_error_nm", "observation_peak_to_peak_nm",
    "observation_drift_nm", "actual_interval_ms_min", "actual_interval_ms_mean",
    "actual_interval_ms_max", "read_duration_ms_mean", "read_duration_ms_max",
    *_TIMING_FIELDS, *_EVENT_FIELDS,
    "trajectory_sample_count", "zero_requested_displacement",
    "arrival_observation_limited", "arrival_observation_note",
    "stability_not_maintained",
    *(f"position_check_{name}" for name in _POSITION_CHECK_FIELDS),
)

_MEASUREMENT_NOTE = {
    "label": "SDK Z 位置回读",
    "position_unit": "um",
    "error_unit": "nm",
    "time_basis": "See clock metadata; legacy *_monotonic_s field names are retained.",
    "sample_time": "Read-start and read-return timestamps bound the synchronous SDK query.",
    "scope": "Full trajectories include pre-move, command-pending and post-return queries. Single-read mode has no stability observation; a nonzero configured first-query delay adds a guard, while zero requests no intentional delay. Legacy records may contain stability and observation queries.",
    "limitation": "SDK readback is not an independent measurement of objective or optical-focus accuracy.",
    "sampling": "Requested cadence and actual query-start intervals are reported separately; a query does not establish a fresh sensor update.",
    "time_zero": "The synchronous SDK move invocation starts at 0 ms; pre-move queries can have negative relative times.",
    "elapsed_ms": "The legacy elapsed_ms column is relative to SDK return for stability/post_return_guard/post_return and to observation start for observation; use since_move_start_ms for the full trajectory.",
    "move_duration": "move_ms measures the synchronous SDK call, not pure mechanical motion time.",
    "arrival": "First in-tolerance means the first qualifying SDK readback; an already-arrived first query limits observation of arrival time.",
    "zero_settling": "Zero settling_after_first_arrival_ms means no subsequent out-of-tolerance sample was observed, not zero mechanical settling time.",
    "position_check": "Single-read mode passes on one in-tolerance query begun at least first_query_delay_ms after successful SDK return and completed before the timeout; it does not measure sustained stability.",
    "position_check_sample_flags": "position_check_attempted records an actual gate-query attempt, including a failed or invalid read; eligible_for_position_check also requires a valid read. Phase is classified by raw SDK timing and post_return background samples can have both flags false; phase alone does not identify an attempt.",
    "not_measured": "In single-read mode, stable-window and observation metrics are null/not_measured, not zero or a stability pass.",
    "plot": "All moves appear in the summary; single-read detail shows command and position check. Legacy stability records retain observation panels. Min/max reduction may be used; CSV retains every sample.",
}

_TIMING_DEFINITIONS = {
    "move_ms": "SDK move return minus SDK move invocation.",
    "first_in_tolerance_ms": "First post-invocation in-tolerance query return minus SDK move invocation.",
    "settling_after_first_arrival_ms": "Final accepted stable-window start minus first in-tolerance query return.",
    "confirmation_window_ms": "Stable-criteria completion minus final accepted stable-window start.",
    "post_return_wait_ms": "Gate confirmation minus successful SDK move return.",
    "ready_ms": "Gate confirmation minus SDK move invocation.",
    "position_check_first_query_delay_ms": "First position-check attempt start minus successful SDK move return; this is measured, not the requested delay, and includes an invalid or failed first attempt.",
    "position_check_query_count": "Number of actual query attempts begun after the first-check time boundary, including invalid or failed attempts; background and guard queries are excluded.",
    "position_check_passed_query_index": "One-based index among position-check attempts; null if no query passed.",
    "position_check_passed_error_nm": "SDK readback minus target for the passing position-check query, in nm; null if no query passed.",
}

_TRAJECTORY_PHASES = frozenset(("pre_move", "command_pending", "post_return_guard", "post_return", "observation"))

# Windows 上，文件刚写完、刚改名后常被后台程序（杀毒软件、资源管理器、索引或同步软件等）
# 短暂打开，哪怕只是读属性的句柄，这时用 os.replace 覆盖 run.json 也会报 PermissionError：
# 目标被打开是 WinError 5，源被打开是 WinError 32。2026-12 在开发机上实测（Defender 实时
# 防护开着，没能抓到是哪个程序）：占用 0.35–18 ms，约 0.1%–0.4% 的替换会碰上，都是 5。
# 只对这两种错误做有限次退避重试（最多试 11 次、合计约 1 s，只在写线程里等）；仍失败或其他
# 错误照旧抛出，由写线程记为保存失败。代价是 Windows 上文件只读或没有写权限（也是 WinError 5）
# 要多等约 1 s 才报失败。非 Windows 平台的异常没有 winerror，不重试。
_TRANSIENT_REPLACE_WINERRORS = frozenset((5, 32))
_REPLACE_RETRY_DELAYS_S = (0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.3)


def _replace_with_retry(source: Path, target: Path) -> None:
    """os.replace，容忍 Windows 上短暂的文件占用；只在写线程调用。"""
    for delay_s in (*_REPLACE_RETRY_DELAYS_S, None):
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in _TRANSIENT_REPLACE_WINERRORS:
                raise
            if delay_s is None:
                # 重试用完仍失败：报错里注明重试过，真机排查时能和一次就失败区分开。WinError 32 是被占用；
                # WinError 5 可能仍被占用，也可能是文件只读或没有写权限，不能一概说成被占用。
                if exc.winerror == 32:
                    reason = "仍被别的程序占用"
                else:
                    reason = "仍被拒绝访问：可能仍被别的程序占用，也可能是文件只读或没有写权限"
                raise PermissionError(
                    exc.errno,
                    f"{exc.strerror}（已重试 {len(_REPLACE_RETRY_DELAYS_S)} 次、"
                    f"等了约 {sum(_REPLACE_RETRY_DELAYS_S):.1f} s，{reason}）",
                    exc.filename,
                    exc.winerror,
                    exc.filename2,
                ) from exc
        time.sleep(delay_s)


def _snapshot(payload: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise ValueError("report payload must be a mapping")
    return json.loads(json.dumps(dict(payload), ensure_ascii=False, allow_nan=False))


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        value = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def _difference(left: Any, right: Any, scale: float = 1.0) -> float | None:
    a, b = _number(left), _number(right)
    return None if a is None or b is None else (a - b) * scale


def _phase(record: dict[str, Any], name: str) -> dict[str, Any]:
    payload = record.get(name)
    return payload if isinstance(payload, dict) else {}


def _samples(record: dict[str, Any], name: str) -> list[dict[str, Any]]:
    samples = _phase(record, name).get("samples", [])
    if not isinstance(samples, list) or any(not isinstance(sample, dict) for sample in samples):
        raise ValueError(f"{name}.samples must be a list of sample objects")
    return samples


def _record_samples(record: dict[str, Any]) -> Iterator[tuple[str, int, dict[str, Any]]]:
    """Prefer the single full stream over its duplicated legacy phase views."""
    if "trajectory" in record:
        if not isinstance(record["trajectory"], dict):
            raise ValueError("trajectory must be a sample object")
        for index, sample in enumerate(_samples(record, "trajectory"), 1):
            phase = sample.get("phase")
            if phase not in _TRAJECTORY_PHASES:
                raise ValueError(f"invalid trajectory sample phase: {phase!r}")
            yield phase, index, sample
    else:
        for phase in (("position_check",) if "position_check" in record else ("stability", "observation")):
            for index, sample in enumerate(_samples(record, phase), 1):
                yield phase, index, sample


def _sample_row(record: dict[str, Any], phase: str, index: int, sample: dict[str, Any]) -> dict[str, Any]:
    error_um = _number(sample.get("position_error_um"))
    if error_um is None:
        error_um = _difference(sample.get("position_um"), record.get("requested_z_um"))
    since_move_start = _number(sample.get("since_move_start_ms"))
    read_finished = sample.get("read_finished_monotonic_s", sample.get("monotonic_s"))
    if since_move_start is None:
        since_move_start = _difference(read_finished, record.get("move_start_monotonic_s"), 1000.0)
    elapsed_ms = sample.get("elapsed_ms")
    if "trajectory" in record and phase in ("post_return_guard", "post_return", "observation"):
        phase_started = (
            record.get("move_complete_monotonic_s")
            if phase != "observation" else _phase(record, "observation").get("started_monotonic_s")
        )
        elapsed_ms = _difference(read_finished, phase_started, 1000.0)
    return {
        "record_kind": record.get("record_kind"),
        "step_index": record.get("step_index"),
        "phase": phase,
        "sample_index": index,
        "requested_z_um": record.get("requested_z_um"),
        "position_um": sample.get("position_um"),
        "position_error_um": error_um,
        "error_nm": None if error_um is None else error_um * 1000.0,
        "within_tolerance": sample.get("within_tolerance"),
        "monotonic_s": sample.get("monotonic_s"),
        "elapsed_ms": elapsed_ms,
        "read_started_monotonic_s": sample.get("read_started_monotonic_s"),
        "read_finished_monotonic_s": sample.get("read_finished_monotonic_s"),
        "read_duration_ms": sample.get("read_duration_ms"),
        "actual_interval_ms": sample.get("actual_interval_ms"),
        "readback_error": sample.get("error"),
        "position_dev": sample.get("position_dev"),
        "position_check_attempted": sample.get("position_check_attempted"),
        "eligible_for_position_check": sample.get("eligible_for_position_check"),
        "since_move_start_ms": since_move_start,
        "read_started_since_move_start_ms": _difference(
            sample.get("read_started_monotonic_s"), record.get("move_start_monotonic_s"), 1000.0,
        ),
        "read_finished_since_move_start_ms": _difference(
            read_finished, record.get("move_start_monotonic_s"), 1000.0,
        ),
    }


def _step_row(record: dict[str, Any], previous_requested_z_um: float | None) -> dict[str, Any]:
    settle = _phase(record, "stability")
    observation = _phase(record, "observation")
    position_check = _phase(record, "position_check")
    settle_samples = _samples(record, "stability")
    observed_samples = _samples(record, "observation")
    all_samples = [sample for _, _, sample in _record_samples(record)]
    timing = _phase(record, "timing_metrics")
    events = _phase(record, "events")
    observation_errors = [
        row["error_nm"]
        for index, sample in enumerate(observed_samples, 1)
        if (row := _sample_row(record, "observation", index, sample))["error_nm"] is not None
    ]
    intervals = [v for sample in all_samples if (v := _number(sample.get("actual_interval_ms"))) is not None]
    latencies = [v for sample in all_samples if (v := _number(sample.get("read_duration_ms"))) is not None]
    requested = record.get("requested_z_um")
    measured = record.get("measured_z_um")
    from_z = record.get("from_z_um")
    requested_from = previous_requested_z_um if previous_requested_z_um is not None else from_z
    observation_flags = [sample.get("within_tolerance") for sample in observed_samples]
    observation_passed = observation.get("passed")
    if not isinstance(observation_passed, bool):
        observation_passed = None
        if observation_flags and all(isinstance(flag, bool) for flag in observation_flags):
            observation_passed = observation.get("status") == "complete" and all(observation_flags)
    return {
        **{name: record.get(name) for name in (
            "record_kind", "step_index", "status", "position_passed", "error", "from_z_um",
            "requested_z_um", "measured_z_um", "move_start_monotonic_s", "move_complete_monotonic_s", "move_ms",
        )},
        "requested_step_um": _difference(requested, requested_from),
        "readback_step_um": _difference(measured, from_z),
        "position_error_nm": _difference(measured, requested, 1000.0),
        "settle_status": settle.get("status"),
        "settle_elapsed_ms": settle.get("elapsed_ms"),
        "settle_stable_for_ms": settle.get("stable_for_ms"),
        "settle_sample_count": None if settle.get("status") == "not_measured" else len(settle_samples),
        "observation_status": observation.get("status"),
        "observation_duration_ms": observation.get("duration_ms"),
        "observation_sample_count": None if observation.get("status") == "not_measured" else len(observed_samples),
        "observation_passed": observation_passed,
        "observation_error_min_nm": min(observation_errors) if observation_errors else None,
        "observation_error_max_nm": max(observation_errors) if observation_errors else None,
        "observation_max_abs_error_nm": max(map(abs, observation_errors)) if observation_errors else None,
        "observation_peak_to_peak_nm": max(observation_errors) - min(observation_errors) if observation_errors else None,
        "observation_drift_nm": observation_errors[-1] - observation_errors[0] if observation_errors else None,
        "actual_interval_ms_min": min(intervals) if intervals else None,
        "actual_interval_ms_mean": sum(intervals) / len(intervals) if intervals else None,
        "actual_interval_ms_max": max(intervals) if intervals else None,
        "read_duration_ms_mean": sum(latencies) / len(latencies) if latencies else None,
        "read_duration_ms_max": max(latencies) if latencies else None,
        **{name: timing.get(name) for name in _TIMING_FIELDS},
        **{name: events.get(name) for name in _EVENT_FIELDS},
        "trajectory_sample_count": len(all_samples) if "trajectory" in record else None,
        "zero_requested_displacement": record.get("zero_requested_displacement"),
        "arrival_observation_limited": record.get("arrival_observation_limited"),
        "arrival_observation_note": record.get("arrival_observation_note"),
        "stability_not_maintained": (
            None if observation.get("status") == "not_measured" else settle.get("status") == "stable"
            and observation.get("status") == "complete"
            and observation_passed is False
        ),
        **{f"position_check_{name}": position_check.get(name) for name in _POSITION_CHECK_FIELDS},
    }


def _clock_info() -> dict[str, Any]:
    """Describe the host clock without claiming it timed an injected run."""
    info = time.get_clock_info("perf_counter")
    return {
        "name": "perf_counter", "implementation": info.implementation,
        "monotonic": info.monotonic, "adjustable": info.adjustable,
        "resolution_s": info.resolution, "resolution_ms": info.resolution * 1000.0,
    }


def _timing_summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    eligible = [row for row in rows if row.get("zero_requested_displacement") is False]
    summary: dict[str, Any] = {
        "scope": "Records explicitly marked as nonzero requested displacement, including Return; this is not proof of physical motion.",
        "eligible_records": len(eligible),
        "excluded_zero_displacement_records": sum(row.get("zero_requested_displacement") is True for row in rows),
        "unclassified_records": sum(not isinstance(row.get("zero_requested_displacement"), bool) for row in rows),
        "units": "ms", "metrics": {},
    }
    for name in ("move_ms", *_TIMING_FIELDS, "position_check_first_query_delay_ms"):
        values = sorted(value for row in eligible if (value := _number(row.get(name))) is not None)
        if not values:
            summary["metrics"][name] = {"count": 0}
            continue
        rank = (len(values) - 1) * 0.95
        lower, upper = math.floor(rank), math.ceil(rank)
        p95 = values[lower] + (values[upper] - values[lower]) * (rank - lower)
        summary["metrics"][name] = {
            "count": len(values), "min": values[0], "median": statistics.median(values),
            "mean": statistics.fmean(values), "p95": p95, "max": values[-1],
        }
    return summary


def _detail_indices(rows: list[dict[str, Any]]) -> list[int]:
    """Bound plot detail to first, slowest, failed and Return moves."""
    if len(rows) <= 4:
        return list(range(len(rows)))
    selected = {0}
    measured = [index for index, row in enumerate(rows) if _number(row.get("ready_ms")) is not None]
    if measured:
        selected.add(max(measured, key=lambda index: rows[index]["ready_ms"]))
    failed = next((index for index, row in enumerate(rows) if row.get("position_passed") is False), None)
    if failed is not None:
        selected.add(failed)
    returned = [index for index, row in enumerate(rows) if row.get("record_kind") == "return"]
    if returned:
        selected.add(returned[-1])
    if len(selected) < 4:
        selected.add(len(rows) - 1)
    return sorted(selected)


def _reduce_points(points: list[tuple[float, float]], budget: int) -> list[tuple[float, float]]:
    if len(points) <= budget:
        return points
    stride = max(1, math.ceil(len(points) / max(1, (budget - 2) // 2)))
    selected = {0, len(points) - 1}
    for start in range(0, len(points), stride):
        indices = range(start, min(len(points), start + stride))
        selected.add(min(indices, key=lambda index: points[index][1]))
        selected.add(max(indices, key=lambda index: points[index][1]))
    return [points[index] for index in sorted(selected)]


class ZStabilityTestWriter:
    """Write one uniquely named report directory from a single sample producer.

    ``start`` must succeed before movement. ``submit_record`` and ``check_health``
    raise :class:`ZStabilityTestSaveError` on sticky background failures. Queue
    waits are finite and belong between moves, never inside sample polling.
    ``finish`` closes submissions and returns a lightweight manifest even after
    failure. ``save_status == 'saved'`` means the reports were saved, not that Z
    positions passed or that the scan was complete. A timed-out SDK/filesystem
    call cannot be forcibly interrupted; ``writer_finished`` then stays false.
    """

    def __init__(
        self,
        output_dir: str | os.PathLike[str],
        run_metadata: Mapping[str, Any],
        max_queue_size: int = 4,
        *,
        enqueue_timeout_s: float = 5.0,
        start_timeout_s: float = 10.0,
        finish_timeout_s: float = 30.0,
        enqueue_poll_s: float = 0.02,
        plot_max_points: int = 20_000,
    ) -> None:
        if isinstance(max_queue_size, bool) or not isinstance(max_queue_size, int) or max_queue_size < 1:
            raise ValueError("max_queue_size must be a positive integer")
        if isinstance(plot_max_points, bool) or not isinstance(plot_max_points, int) or plot_max_points < 4:
            raise ValueError("plot_max_points must be an integer >= 4")
        for name, value in (
            ("enqueue_timeout_s", enqueue_timeout_s), ("start_timeout_s", start_timeout_s),
            ("finish_timeout_s", finish_timeout_s), ("enqueue_poll_s", enqueue_poll_s),
        ):
            if _number(value) is None or float(value) <= 0.0:
                raise ValueError(f"{name} must be finite and positive")
        self.output_dir = Path(output_dir).absolute()
        self._metadata = _snapshot(run_metadata)
        self._host_perf_counter = _clock_info()
        self._queue: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=max_queue_size)
        self._enqueue_timeout_s = float(enqueue_timeout_s)
        self._start_timeout_s = float(start_timeout_s)
        self._finish_timeout_s = float(finish_timeout_s)
        self._enqueue_poll_s = float(enqueue_poll_s)
        self._plot_max_points = plot_max_points
        self._state_lock = threading.Lock()
        self._ready = threading.Event()
        self._finished = threading.Event()
        self._finish_requested = threading.Event()
        self._started = False
        self._closing = False
        self._active_submissions = 0
        self._errors: list[str] = []
        self._files: list[str] = []
        self._records_submitted = 0
        self._records_written = 0
        self._raw_records_written = 0
        self._sample_rows_written = 0
        self._result: dict[str, Any] | None = None
        self._created_utc = datetime.now(timezone.utc).isoformat()
        self._previous_requested_z_um: float | None = None
        self._step_summaries: list[dict[str, Any]] = []
        self._step_raw_indices: list[int] = []
        self._streams: dict[str, TextIO] = {}
        self._csv_writers: dict[str, Any] = {}
        self._owns_directory = False
        self._thread = threading.Thread(target=self._writer_loop, name="z-stability-test-writer", daemon=True)

    @property
    def writer_thread_ident(self) -> int | None:
        return self._thread.ident

    @property
    def queue_maxsize(self) -> int:
        return self._queue.maxsize

    def start(self) -> None:
        """Create exclusive output files on the writer thread before any move."""
        with self._state_lock:
            if self._started or self._closing:
                raise ZStabilityTestSaveError("position-test writer cannot be started twice")
            self._started = True
        self._thread.start()
        if not self._ready.wait(self._start_timeout_s):
            self._set_error("position-test report initialization timed out; movement must not start")
            with self._state_lock:
                self._closing = True
                self._result = {"status": "failed", "error": "report initialization timed out"}
            self._finish_requested.set()
        self.check_health()

    def check_health(self) -> dict[str, Any]:
        """Read in-memory state without waiting for records or touching disk."""
        with self._state_lock:
            if self._errors:
                raise ZStabilityTestSaveError("; ".join(self._errors))
            if not self._started or not self._ready.is_set():
                raise ZStabilityTestSaveError("position-test writer has not initialized")
            return {
                "records_submitted": self._records_submitted,
                "records_written": self._records_written,
                "pending_records": max(0, self._records_submitted - self._records_written),
                "writer_finished": self._finished.is_set(),
            }

    def submit_record(self, record: Mapping[str, Any]) -> None:
        """Copy a completed or interrupted move record, with a bounded queue wait."""
        self.check_health()
        with self._state_lock:
            if self._closing:
                raise ZStabilityTestSaveError("position-test report is already finishing")
            self._active_submissions += 1
        try:
            try:
                payload = _snapshot(record)
                if payload.get("record_kind") not in ("step", "return"):
                    raise ValueError("record_kind must be step or return")
                if _number(payload.get("requested_z_um")) is None:
                    raise ValueError("requested_z_um must be finite")
                _samples(payload, "stability")
                _samples(payload, "observation")
                _samples(payload, "position_check")
                for _ in _record_samples(payload):
                    pass
            except (TypeError, ValueError, OverflowError) as exc:
                self._set_error(f"invalid position-test record: {exc}")
                raise ZStabilityTestSaveError(f"invalid position-test record: {exc}") from exc
            deadline = time.monotonic() + self._enqueue_timeout_s
            while True:
                self.check_health()
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    self._set_error("position-test save queue remained full until its deadline")
                    raise ZStabilityTestSaveError("position-test save queue remained full until its deadline")
                try:
                    self._queue.put(payload, timeout=min(self._enqueue_poll_s, remaining))
                    with self._state_lock:
                        self._records_submitted += 1
                    self.check_health()
                    return
                except queue.Full:
                    continue
        finally:
            with self._state_lock:
                self._active_submissions -= 1

    def finish(self, result: Mapping[str, Any]) -> dict[str, Any]:
        """Drain accepted records and finalize, returning honest partial/failure state."""
        try:
            payload = _snapshot(result)
        except (TypeError, ValueError, OverflowError) as exc:
            self._set_error(f"invalid position-test result: {exc}")
            payload = {"status": "failed", "error": f"result serialization failed: {exc}"}
        with self._state_lock:
            if not self._closing:
                self._result = payload
                self._closing = True
            started = self._started
        if not started:
            self._set_error("position-test writer was never started")
            self._finished.set()
            return self._manifest()
        self._finish_requested.set()
        if not self._finished.wait(self._finish_timeout_s):
            self._set_error("position-test report finalization timed out; files may be partial")
        return self._manifest()

    def _set_error(self, message: str) -> None:
        with self._state_lock:
            if message not in self._errors and len(self._errors) < 20:
                self._errors.append(message)

    def _add_file(self, name: str) -> None:
        with self._state_lock:
            path = str(self.output_dir / name)
            if path not in self._files:
                self._files.append(path)

    def _manifest(self, *, terminal: bool = False) -> dict[str, Any]:
        with self._state_lock:
            finished = terminal or self._finished.is_set()
            return {
                "output_dir": str(self.output_dir),
                "files": list(self._files),
                "save_status": "failed" if self._errors else ("saved" if finished else "writing"),
                "error": "; ".join(self._errors) if self._errors else None,
                "writer_finished": finished,
                "records_submitted": self._records_submitted,
                "records_written": self._records_written,
                "raw_records_written": self._raw_records_written,
                "sample_rows_written": self._sample_rows_written,
                "pending_records": max(0, self._records_submitted - self._records_written),
            }

    def _write_run(self, *, terminal: bool = False) -> None:
        manifest = self._manifest(terminal=terminal)
        with self._state_lock:
            result = self._result
        measurement = dict(_MEASUREMENT_NOTE)
        reported_clock = (result or {}).get("clock_metadata", self._metadata.get("clock_metadata"))
        measurement["clock"] = reported_clock if isinstance(reported_clock, dict) else {
            "name": "unknown", "resolution_s": None, "resolution_ms": None,
            "note": "No run clock was supplied; host perf_counter metadata is a capability reference only.",
        }
        measurement["host_perf_counter"] = self._host_perf_counter
        payload = {
            "format_version": 3,
            "created_utc": self._created_utc,
            "measurement": measurement,
            "run_metadata": self._metadata,
            "result": result,
            "effective_stability": (result or {}).get("effective_stability", self._metadata.get("effective_stability")),
            "effective_position_check": (result or {}).get("effective_position_check", self._metadata.get("effective_position_check")),
            "sdk_session_metadata": (result or {}).get("sdk_session_metadata", self._metadata.get("sdk_session_metadata")),
            "timing_definitions": _TIMING_DEFINITIONS,
            "timing_summary": _timing_summary(self._step_summaries),
            "raw_records_file": "records.jsonl",
            **manifest,
        }
        final_path = self.output_dir / "run.json"
        temporary_path = self.output_dir / ".run.json.tmp"
        with temporary_path.open("w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, allow_nan=False, indent=2)
            stream.write("\n")
            stream.flush()
        _replace_with_retry(temporary_path, final_path)
        self._add_file("run.json")

    def _initialize(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=False)
        self._owns_directory = True
        for name, fields in (("steps.csv", _STEP_FIELDS), ("samples.csv", _SAMPLE_FIELDS)):
            stream = (self.output_dir / name).open("x", encoding="utf-8-sig", newline="")
            self._streams[name] = stream
            self._add_file(name)
            writer = csv.DictWriter(stream, fieldnames=fields)
            self._csv_writers[name] = writer
            writer.writeheader()
            stream.flush()
        self._streams["records.jsonl"] = (self.output_dir / "records.jsonl").open("x", encoding="utf-8", newline="\n")
        self._add_file("records.jsonl")
        self._streams["records.jsonl"].flush()
        self._write_run()

    def _write_record(self, record: dict[str, Any]) -> None:
        raw = self._streams["records.jsonl"]
        raw.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        raw.flush()
        with self._state_lock:
            self._raw_records_written += 1
        step = _step_row(record, self._previous_requested_z_um)
        sample_count = 0
        for phase, index, sample in _record_samples(record):
            self._csv_writers["samples.csv"].writerow(_sample_row(record, phase, index, sample))
            sample_count += 1
        self._streams["samples.csv"].flush()
        self._csv_writers["steps.csv"].writerow(step)
        self._streams["steps.csv"].flush()
        self._previous_requested_z_um = _number(record.get("requested_z_um"))
        self._step_summaries.append(step)
        self._step_raw_indices.append(self._raw_records_written - 1)
        with self._state_lock:
            self._records_written += 1
            self._sample_rows_written += sample_count
        self._write_run()

    def _close_streams(self) -> None:
        for name, stream in self._streams.items():
            if stream.closed:
                continue
            try:
                try:
                    stream.flush()
                finally:
                    stream.close()
            except Exception as exc:
                self._set_error(f"closing {name} failed: {exc}")

    def _render_error_plot(self) -> None:
        # Direct Agg canvas construction does not select or change the GUI backend.
        from matplotlib.backends.backend_agg import FigureCanvasAgg
        from matplotlib.figure import Figure
        from matplotlib.lines import Line2D
        from matplotlib.patches import Patch

        selected = _detail_indices(self._step_summaries)
        single_read = self._uses_position_check()
        figure = Figure(figsize=(13, 3.6 + 3.0 * len(selected)), dpi=140)
        canvas = FigureCanvasAgg(figure)
        grid = figure.add_gridspec(len(selected) + 1, 2)
        time_axes = figure.add_subplot(grid[0, 0])
        error_axes = figure.add_subplot(grid[0, 1])
        self._plot_step_summary(time_axes, error_axes)
        panel_by_index = {self._step_raw_indices[index]: panel for panel, index in enumerate(selected, 1)}
        point_budget = max(4, self._plot_max_points // max(1, len(selected) * 8))
        with (self.output_dir / "records.jsonl").open("r", encoding="utf-8") as stream:
            for index, line in enumerate(stream):
                if index not in panel_by_index:
                    continue
                record = json.loads(line)
                panel = panel_by_index[index]
                if "position_check" in record:
                    self._plot_move_detail(figure.add_subplot(grid[panel, :]), None, record, point_budget)
                else:
                    self._plot_move_detail(
                        figure.add_subplot(grid[panel, 0]), figure.add_subplot(grid[panel, 1]),
                        record, point_budget,
                    )
        title = (
            "SDK Z position readback: movement and single-read position check"
            if single_read else "SDK Z position readback: movement, gate and stability observation"
        )
        figure.suptitle(title, fontsize=13, y=0.994)
        if selected:
            handles = [
                Line2D([], [], color="#2673b8", marker=".", linewidth=1, label="SDK readback"),
                Line2D([], [], color="#222222", linestyle="--", label="SDK returned"),
                Line2D([], [], color="#117733", linestyle=":", label="First in tolerance"),
                Line2D([], [], color="#aa3377", linestyle="-.", label="Position check passed" if single_read else "Gate confirmed"),
                Line2D([], [], color="#a92727", linestyle=":", label="Target tolerance"),
            ]
            handles.extend([
                Line2D([], [], color="#dd8800", linestyle=":", label="SDK return + delay"),
                Line2D([], [], color="#4477aa", linestyle="--", label="First position-check attempt"),
            ] if single_read else [
                Patch(facecolor="#44aa99", alpha=0.2, label="Accepted stable window"),
                Patch(facecolor="#eeaa33", alpha=0.12, label="Observation period"),
            ])
            figure.legend(handles=handles, loc="upper center", bbox_to_anchor=(0.5, 0.978), ncol=7, fontsize=7.5, frameon=False)
        figure.text(
            0.5, 0.013,
            "Detail selection: first, slowest ready time, first failure and Return (up to 4 moves). All raw samples remain in CSV.\n"
            "SDK call time is not pure mechanical motion time; readback is not independent metrology. Negative times are pre-move queries.",
            ha="center", fontsize=8,
        )
        figure.tight_layout(rect=(0, 0.05, 1, 0.945 if selected else 0.955))
        with (self.output_dir / "error_curve.png").open("xb") as stream:
            self._add_file("error_curve.png")
            canvas.print_png(stream)
            stream.flush()
        figure.clear()

    def _uses_position_check(self) -> bool:
        settings = (self._result or {}).get("effective_position_check", self._metadata.get("effective_position_check"))
        return (
            isinstance(settings, dict) and settings.get("mode") == "single_read_after_return"
        ) or any(row.get("position_check_status") is not None for row in self._step_summaries)

    def _plot_step_summary(self, time_axes: Any, error_axes: Any) -> None:
        rows = self._step_summaries
        single_read = self._uses_position_check()
        for field, label, color, marker in (
            ("move_ms", "SDK call duration", "#222222", "s"),
            ("first_in_tolerance_ms", "First in tolerance", "#117733", "."),
            ("ready_ms", "Position check passed" if single_read else "Gate ready", "#aa3377", "o"),
        ):
            points = [(index + 1, value) for index, row in enumerate(rows) if (value := _number(row.get(field))) is not None]
            if points:
                time_axes.plot(*zip(*points), color=color, marker=marker, markersize=3, linewidth=0.8, label=label)
        error_series = (("position_check_passed_error_nm", "Error at passing query", "#2673b8", "o"),) if single_read else (
            ("observation_max_abs_error_nm", "Max absolute error", "#cc3311", "o"),
            ("observation_peak_to_peak_nm", "Peak to peak", "#2673b8", "."),
        )
        for field, label, color, marker in error_series:
            points = [(index + 1, value) for index, row in enumerate(rows) if (value := _number(row.get(field))) is not None]
            if points:
                error_axes.plot(*zip(*points), color=color, marker=marker, markersize=3, linewidth=0.8, label=label)
        if single_read:
            error_axes.axhline(0, color="#777777", linewidth=0.5)
            error_axes.ticklabel_format(axis="y", style="plain", useOffset=False)
            settings = (self._result or {}).get("effective_position_check", self._metadata.get("effective_position_check", {}))
            tolerance = _number(settings.get("position_tolerance_um")) if isinstance(settings, dict) else None
            if tolerance is not None:
                error_axes.axhline(tolerance * 1000.0, color="#a92727", linestyle=":", linewidth=0.8)
                error_axes.axhline(-tolerance * 1000.0, color="#a92727", linestyle=":", linewidth=0.8)
                error_axes.set_ylim(-tolerance * 1150.0, tolerance * 1150.0)
        for axes in (time_axes, error_axes):
            axes.grid(alpha=0.2)
            axes.set_xlabel("Move order (R = Return)")
            if rows:
                stride = max(1, math.ceil(len(rows) / 12))
                ticks = sorted(set(range(0, len(rows), stride)) | {len(rows) - 1})
                if len(ticks) > 2 and ticks[-1] - ticks[-2] < stride / 2:
                    ticks.pop(-2)
                axes.set_xticks([index + 1 for index in ticks], [
                    "R" if rows[index].get("record_kind") == "return" else str(rows[index].get("step_index", index + 1))
                    for index in ticks
                ])
            else:
                axes.text(0.5, 0.5, "No completed move records", ha="center", va="center", transform=axes.transAxes)
            handles, labels = axes.get_legend_handles_labels()
            if handles:
                axes.legend(handles, labels, fontsize=8, loc="best")
        time_axes.set(title="SDK timing per move", ylabel="Time (ms)")
        error_axes.set(title="Error at single-read position check" if single_read else "Error during observation", ylabel="SDK readback error (nm)")
        zero_count = sum(row.get("zero_requested_displacement") is True for row in rows)
        if zero_count:
            time_axes.text(0.01, 0.02, f"{zero_count} zero-displacement command(s): shown, excluded from timing statistics",
                           transform=time_axes.transAxes, fontsize=7)

    def _plot_move_detail(self, early_axes: Any, observation_axes: Any, record: dict[str, Any], point_budget: int) -> None:
        single_read = "position_check" in record
        points: list[tuple[float, float]] = []
        for phase, index, sample in _record_samples(record):
            row = _sample_row(record, phase, index, sample)
            x, error = _number(row["since_move_start_ms"]), _number(row["error_nm"])
            if x is not None and error is not None:
                points.append((x, error))
        points = _reduce_points(points, point_budget)
        command_started = record.get("move_start_monotonic_s")
        events = _phase(record, "events")
        observation = _phase(record, "observation")
        settings = _phase(record, "position_check" if single_read else "stability").get("settings", {})
        if not isinstance(settings, dict) or "position_tolerance_um" not in settings:
            settings_key = "effective_position_check" if single_read else "effective_stability"
            settings = (self._result or {}).get(settings_key, self._metadata.get(settings_key, {}))
        tolerance = _number(settings.get("position_tolerance_um")) if isinstance(settings, dict) else None
        tolerance_nm = tolerance * 1000.0 if tolerance is not None else None
        observed_start = _difference(observation.get("started_monotonic_s"), command_started, 1000.0)
        observed_finish = _difference(observation.get("finished_monotonic_s"), command_started, 1000.0)
        stable_start = _difference(events.get("stable_window_started_monotonic_s"), command_started, 1000.0)
        stable_finish = _difference(events.get("stable_criteria_met_monotonic_s"), command_started, 1000.0)
        gate = _difference(events.get("gate_confirmed_monotonic_s"), command_started, 1000.0)
        move_returned = _number(events.get("sdk_returned_monotonic_s"))
        if move_returned is None:
            move_returned = record.get("move_complete_monotonic_s")
        axes_list = (early_axes,) if single_read else (early_axes, observation_axes)
        for axes in axes_list:
            if points:
                axes.plot(*zip(*points), color="#2673b8", linewidth=0.8, marker=".", markersize=2.5)
            else:
                message = "Move was not started" if command_started is None else "No valid Z readback samples"
                axes.text(0.5, 0.5, message, ha="center", va="center", transform=axes.transAxes)
            if tolerance_nm is not None:
                axes.axhline(tolerance_nm, color="#a92727", linestyle=":", linewidth=0.8)
                axes.axhline(-tolerance_nm, color="#a92727", linestyle=":", linewidth=0.8)
            axes.axhline(0, color="#777777", linewidth=0.5)
            event_lines = [
                (move_returned, "#222222", "--"),
                (events.get("first_in_tolerance_monotonic_s"), "#117733", ":"),
                (events.get("gate_confirmed_monotonic_s"), "#aa3377", "-."),
            ]
            if single_read:
                event_lines.extend([
                    (events.get("check_not_before_monotonic_s"), "#dd8800", ":"),
                    (_phase(record, "position_check").get("first_query_started_monotonic_s"), "#4477aa", "--"),
                ])
            for stamp, color, style in event_lines:
                when = _difference(stamp, command_started, 1000.0)
                if when is not None:
                    axes.axvline(when, color=color, linestyle=style, linewidth=0.9)
            if not single_read and stable_start is not None and stable_finish is not None:
                axes.axvspan(stable_start, stable_finish, color="#44aa99", alpha=0.2)
            if not single_read and observed_start is not None and observed_finish is not None:
                axes.axvspan(observed_start, observed_finish, color="#eeaa33", alpha=0.12)
            axes.grid(alpha=0.2)
            axes.set(xlabel="Time from SDK move invocation (ms)", ylabel="Readback minus target (nm)")
        title = "Return" if record.get("record_kind") == "return" else f"Step {record.get('step_index')}"
        check_label = "command and single-read check" if single_read else "command and gate"
        early_axes.set_title(f"{title}: {check_label} ({record.get('status', 'unknown')})", fontsize=10)
        if not single_read:
            observation_axes.set_title(f"{title}: observation", fontsize=10)
        end_early = gate if gate is not None else observed_start
        if points:
            if end_early is None:
                end_early = points[-1][0]
            early_axes.set_xlim(min(-1.0, points[0][0] - 0.5), max(1.0, end_early + max(1.0, end_early * 0.04)))
            early_errors = [abs(error) for x, error in points if x <= end_early + 1.0]
            if early_errors and max(early_errors) > max(200.0, (tolerance_nm or 10.0) * 20):
                early_axes.set_yscale("symlog", linthresh=max(1.0, tolerance_nm or 10.0))
            if not single_read and observed_start is not None:
                end = observed_finish if observed_finish is not None else points[-1][0]
                observation_axes.set_xlim(observed_start - 0.5, max(observed_start + 1.0, end))
                observed_errors = [error for x, error in points if x >= observed_start]
                span = max([1.0, tolerance_nm or 0.0, *[abs(error) for error in observed_errors]]) * 1.15
                observation_axes.set_ylim(-span, span)
            elif not single_read:
                observation_axes.text(0.5, 0.85, "Observation was not started", ha="center", transform=observation_axes.transAxes, fontsize=8)
        notes = []
        if single_read:
            notes.append("Single SDK readback check; sustained stability and drift were not measured")
        if record.get("arrival_observation_limited") is True:
            notes.append("Arrival time not resolved: first post-command query was already in tolerance")
        if record.get("zero_requested_displacement") is True:
            notes.append("Zero requested displacement")
        if "trajectory" not in record:
            notes.append("Legacy record: post-return samples only")
        if notes:
            early_axes.text(0.01, 0.02, "\n".join(notes), transform=early_axes.transAxes, fontsize=7,
                            bbox={"facecolor": "white", "alpha": 0.8, "edgecolor": "none"})

    def _writer_loop(self) -> None:
        initialized = False
        try:
            try:
                self._initialize()
                initialized = True
            except Exception as exc:
                self._set_error(f"position-test report initialization failed: {exc}")
            finally:
                self._ready.set()
            if initialized:
                while True:
                    with self._state_lock:
                        finished_submitting = (
                            self._finish_requested.is_set()
                            and self._active_submissions == 0
                            and self._queue.empty()
                        )
                    if finished_submitting:
                        break
                    try:
                        record = self._queue.get(timeout=self._enqueue_poll_s)
                    except queue.Empty:
                        continue
                    try:
                        self._write_record(record)
                    except Exception as exc:
                        self._set_error(f"saving position-test record failed: {exc}")
                    finally:
                        self._queue.task_done()
            self._close_streams()
            if initialized:
                try:
                    self._render_error_plot()
                except Exception as exc:
                    self._set_error(f"saving position-test error curve failed: {exc}")
            if self._owns_directory:
                try:
                    self._write_run(terminal=True)
                except Exception as exc:
                    self._set_error(f"saving final position-test summary failed: {exc}")
        except Exception as exc:
            self._set_error(f"position-test writer failed: {exc}")
        finally:
            self._close_streams()
            self._ready.set()
            self._finished.set()
