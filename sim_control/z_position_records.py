"""Bounded, asynchronous position records for formal Z acquisitions.

Only the writer thread accesses output files. The acquisition worker hands off
records between sampling periods; GUI metadata contains summaries and paths.
"""

from __future__ import annotations

import csv
import json
import os
import queue
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import tifffile


class ZPositionSaveError(RuntimeError):
    """Position persistence failed; no further acquisition may start."""


_SAMPLE_FIELDS = (
    "record_id", "task_id", "plane_index", "capture_kind", "target_z_um",
    "sample_index", "phase", "read_started_monotonic_s", "read_finished_monotonic_s",
    "read_duration_ms", "actual_interval_ms", "position_um", "position_dev",
    "position_error_um", "error_nm", "within_tolerance", "readback_error",
    "error", "position_check_attempted", "eligible_for_position_check",
)
_CAPTURE_FIELDS = (
    "record_id", "task_id", "plane_index", "capture_kind", "target_z_um",
    "status", "error", "images_complete", "frame_count", "image_path", "image_path_status",
    "sample_count", "move_ms", "pre_check_status", "pre_check_elapsed_ms",
    "post_check_status", "post_check_elapsed_ms", "capture_sample_count",
    "capture_out_of_tolerance_count", "capture_max_abs_error_nm", "capture_peak_to_peak_nm",
    "move_started_monotonic_s", "move_finished_monotonic_s", "pre_check_query_count",
    "post_check_query_count", "pre_check_passed_error_nm", "post_check_passed_error_nm",
)


def position_summary(value: Any) -> Any:
    """Remove high-frequency arrays before metadata crosses Qt/TIFF boundaries."""
    if isinstance(value, Mapping):
        return {
            str(key): position_summary(item)
            for key, item in value.items()
            if key not in {"samples", "trajectory_samples"}
        }
    if isinstance(value, (list, tuple)):
        return [position_summary(item) for item in value]
    return value


def _snapshot(value: Any) -> Any:
    return json.loads(json.dumps(value, allow_nan=False, ensure_ascii=False))


class ZPositionAsyncWriter:
    """One task's position report and save-only recovery of completed SIM9."""

    def __init__(
        self, output_directory: str | Path, run_metadata: Mapping[str, Any], *,
        max_queue_size: int = 4, enqueue_timeout_s: float = 5.0,
        start_timeout_s: float = 10.0, finish_timeout_s: float = 30.0,
    ) -> None:
        if max_queue_size < 1 or min(enqueue_timeout_s, start_timeout_s, finish_timeout_s) <= 0:
            raise ValueError("writer queue size and timeouts must be positive")
        self.output_directory = Path(output_directory).absolute()
        self._metadata = _snapshot(dict(run_metadata))
        self._queue: queue.Queue[tuple[str, Any]] = queue.Queue(maxsize=max_queue_size)
        self._enqueue_timeout_s = enqueue_timeout_s
        self._start_timeout_s = start_timeout_s
        self._finish_timeout_s = finish_timeout_s
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._finished = threading.Event()
        self._closing = False
        self._started = False
        self._errors: list[str] = []
        self._submitted = 0
        self._written = 0
        self._sample_rows = 0
        self._saved_images: list[str] = []
        self._image_submitted = 0
        self._files: list[str] = []
        self._owns_directory = False
        self._recovery_thread: threading.Thread | None = None
        self._unaccepted_records: dict[str, dict[str, Any]] = {}
        self._unaccepted_retained = 0
        self._terminal_result: dict[str, Any] = {}
        self._finish_requested = threading.Event()
        self._thread = threading.Thread(target=self._run, name="z-position-record-writer", daemon=True)

    @property
    def writer_thread_ident(self) -> int | None:
        return self._thread.ident

    def _error(self, error: BaseException | str) -> None:
        with self._lock:
            self._errors.append(str(error))

    def check_health(self) -> dict[str, Any]:
        """Read only in-memory state, including while the sampler is active."""
        with self._lock:
            if self._errors:
                raise ZPositionSaveError("; ".join(self._errors))
            if not self._started or not self._ready.is_set():
                raise ZPositionSaveError("position writer is not ready")
            if self._closing or self._finished.is_set():
                raise ZPositionSaveError("position writer has finished")
            return {"records_submitted": self._submitted, "records_written": self._written}

    def start(self) -> None:
        if self._started:
            raise ZPositionSaveError("position writer already started")
        self._started = True
        self._thread.start()
        if not self._ready.wait(self._start_timeout_s):
            self._error("position report initialization timed out")
        self.check_health()

    def _put(self, kind: str, payload: Any) -> None:
        if self._finished.is_set():
            raise ZPositionSaveError("position writer has exited")
        try:
            self._queue.put((kind, payload), timeout=self._enqueue_timeout_s)
        except queue.Full as exc:
            self._error(f"position writer queue timed out while submitting {kind}")
            raise ZPositionSaveError("position writer queue is full") from exc

    def submit_record(self, record: Mapping[str, Any]) -> None:
        self.check_health()
        payload = _snapshot(dict(record))
        self._attach_image_reference(payload)
        if not isinstance(payload.get("samples", []), list):
            raise ValueError("position record samples must be a list")
        self._put("record", payload)
        with self._lock:
            self._submitted += 1

    def _attach_image_reference(self, record: dict[str, Any]) -> None:
        kind = record.get("capture_kind")
        if kind in {"return", "best_focus_position"}:
            record["image_path"] = None
            record["image_path_status"] = "not_applicable"
            return
        with self._lock:
            metadata = dict(self._metadata)
        path_key = {
            "z_stack_sim9": "z_stack_output_path",
            "widefield": "z_stack_output_path",
            "best_focus_sim9": "raw_output_path",
            "focus_prescan": "focus_output_path",
        }.get(kind)
        if not record.get("image_path") and path_key:
            enabled = kind != "focus_prescan" or metadata.get("focus_diagnostics_enabled", False)
            record["image_path"] = (metadata.get(path_key) or None) if enabled else None
        if record.get("image_path"):
            # TIFF publication is asynchronous and may produce a partial filename.
            # The terminal run metadata lists actual outputs, independently.
            record.setdefault("image_path_status", "requested")

    def update_run_metadata(self, metadata: Mapping[str, Any]) -> None:
        """Merge the monitor's clock/settings/SDK snapshot without filesystem I/O."""
        snapshot = _snapshot(dict(metadata))
        with self._lock:
            self._metadata.update(snapshot)

    def note_unaccepted_records(self, records: list[Mapping[str, Any]]) -> None:
        """Retain records rejected before queue acceptance, once per record id."""
        snapshots = [_snapshot(dict(record)) for record in records]
        for record in snapshots:
            self._attach_image_reference(record)
        with self._lock:
            for record in snapshots:
                identity = str(record.get("record_id") or json.dumps(record, sort_keys=True))
                self._unaccepted_records.setdefault(identity, record)
            warning = "Position records were not accepted by the report queue; see unsaved_records."
            if self._unaccepted_records and warning not in self._errors:
                self._errors.append(warning)

    def save_completed_batch(self, batch: Any, output_path: str | Path | None = None) -> None:
        """Preserve valid images even after a position/save error; never publish a batch."""
        if self._closing and not self._finished.is_set():
            # A queued finish command is a barrier: an image enqueued behind it
            # would never be consumed. Wait for its owner, then use recovery.
            while not self.wait_for_terminal(timeout_s=0.25):
                pass
        stack = np.asarray(batch.stack)
        if stack.dtype != np.uint16 or stack.ndim != 3 or stack.shape[0] != 9:
            raise ValueError("completed SIM9 must have shape (9,H,W), dtype uint16")
        payload = {
            "stack": np.array(stack, copy=True, order="C"),
            "path": str(output_path) if output_path is not None else None,
            "task_id": str(batch.task_id),
            "metadata": _snapshot(position_summary(batch.metadata)),
        }
        if self._finished.is_set():
            # Final publication can fail after the normal consumer has exited.
            # Recover valid images on a dedicated writer thread, never on Qt/capture.
            with self._lock:
                self._image_submitted += 1
            def recover() -> None:
                try:
                    self._save_image(payload)
                except Exception as exc:
                    self._error(f"completed SIM9 recovery failed: {exc}")
                try:
                    self._write_run({**self._terminal_result, "status": "failed"})
                except Exception as exc:
                    self._error(f"recovery report save failed: {exc}")
            thread = threading.Thread(target=recover, name="z-position-image-recovery", daemon=True)
            self._recovery_thread = thread
            thread.start()
            thread.join(self._finish_timeout_s)
            if thread.is_alive():
                self._error("completed SIM9 recovery timed out")
            return
        self._put("image", payload)
        with self._lock:
            self._image_submitted += 1

    def report(self) -> dict[str, Any]:
        with self._lock:
            return {
                "output_directory": str(self.output_directory),
                "save_status": "failed" if self._errors else ("saved" if self._finished.is_set() else "pending"),
                "records_submitted": self._submitted, "records_written": self._written,
                "unsaved_records": max(0, self._submitted - self._written) + len(self._unaccepted_records),
                "unaccepted_records": len(self._unaccepted_records),
                "unaccepted_records_retained": self._unaccepted_retained,
                "sample_rows": self._sample_rows, "saved_image_paths": list(self._saved_images),
                "unsaved_images": max(0, self._image_submitted - len(self._saved_images)),
                "output_paths": list(self._files), "errors": list(self._errors),
                "writer_finished": self._finished.is_set() and not (
                    self._recovery_thread is not None and self._recovery_thread.is_alive()
                ),
            }

    def wait_for_terminal(self, timeout_s: float = 0.25) -> bool:
        """Wait a bounded slice for every owned writer thread to actually exit."""
        deadline = time.perf_counter() + max(0.0, timeout_s)
        for thread in (self._thread, self._recovery_thread):
            if thread is not None and thread.ident is not None:
                thread.join(max(0.0, deadline - time.perf_counter()))
        return not self._thread.is_alive() and not (
            self._recovery_thread is not None and self._recovery_thread.is_alive()
        )

    def finalize(self, result: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if not self._started:
            raise ZPositionSaveError("position writer was never started")
        if not self._closing and not self._finished.is_set():
            self._closing = True
            self._terminal_result = _snapshot(dict(result or {}))
            self._finish_requested.set()
            try:
                self._put("finish", self._terminal_result)
            except ZPositionSaveError:
                # The consumer also observes the event after draining its queue.
                pass
        if not self._finished.wait(self._finish_timeout_s):
            self._error("position writer finalization timed out; report may be incomplete")
        else:
            self._thread.join()
        return self.report()

    def _save_image(self, payload: dict[str, Any]) -> None:
        requested = payload["path"]
        target = Path(requested) if requested else self.output_directory / "completed_sim9.tif"
        if not requested and not self._owns_directory:
            raise ZPositionSaveError("cannot preserve images in an unowned report directory")
        target.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive creation prevents even a failure-recovery path overwriting data.
        if target.exists():
            raise FileExistsError(f"completed image output already exists: {target}")
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.saving.tif")
        with temporary.open("xb") as stream:
            tifffile.imwrite(
                stream, payload["stack"], photometric="minisblack",
                description=json.dumps({"task_id": payload["task_id"], "z_position": payload["metadata"]}, ensure_ascii=False),
            )
        os.link(temporary, target)
        with self._lock:
            self._saved_images.append(str(target))
        temporary.unlink()

    def _write_record(self, record: dict[str, Any], streams: dict[str, Any]) -> None:
        streams["records.jsonl"].write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        samples = record.get("samples", [])
        row = {key: record.get(key) for key in _CAPTURE_FIELDS}
        row.update(sample_count=len(samples), move_ms=record.get("move", {}).get("duration_ms"))
        for name in ("started", "finished"):
            row[f"move_{name}_monotonic_s"] = (record.get("move") or {}).get(f"{name}_monotonic_s")
        for phase in ("pre_check", "post_check"):
            check = record.get(phase) or {}
            row[f"{phase}_status"] = check.get("status")
            row[f"{phase}_elapsed_ms"] = check.get("elapsed_ms")
            row[f"{phase}_query_count"] = check.get("query_count")
            row[f"{phase}_passed_error_nm"] = check.get("passed_error_nm")
        stats = record.get("capture_stats") or {}
        for field in ("sample_count", "out_of_tolerance_count", "max_abs_error_nm", "peak_to_peak_nm"):
            row[f"capture_{field}"] = stats.get(field)
        for field in ("max_abs_error", "peak_to_peak"):
            if row[f"capture_{field}_nm"] is None and stats.get(f"{field}_um") is not None:
                row[f"capture_{field}_nm"] = stats[f"{field}_um"] * 1000.0
        streams["captures_writer"].writerow(row)
        for index, sample in enumerate(samples):
            sample_row = {key: record.get(key) for key in _SAMPLE_FIELDS}
            sample_row.update({key: sample.get(key) for key in _SAMPLE_FIELDS if key in sample})
            sample_row["sample_index"] = index
            streams["samples_writer"].writerow(sample_row)
        for key in ("records.jsonl", "captures.csv", "samples.csv"):
            streams[key].flush()
        with self._lock:
            self._written += 1
            self._sample_rows += len(samples)

    def _write_run(self, result: dict[str, Any]) -> None:
        if not self._owns_directory:
            raise ZPositionSaveError("cannot publish run.json in an unowned directory")
        report = self.report()
        report["writer_finished"] = True
        report["save_status"] = "failed" if report["errors"] else "saved"
        with self._lock:
            metadata = dict(self._metadata)
        payload = {
            "format_version": 1, "measurement": "SDK Z 位置回读",
            "clock": {"source": "time.perf_counter", "resolution_s": time.get_clock_info("perf_counter").resolution},
            "created_utc": datetime.now(timezone.utc).isoformat(),
            **metadata, "result": result, "save": report,
        }
        temporary = self.output_directory / ".run.json.tmp"
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        temporary.replace(self.output_directory / "run.json")

    def _retain_unaccepted_records(self) -> None:
        with self._lock:
            records = list(self._unaccepted_records.values())
        if not records:
            return
        path = self.output_directory / "unaccepted_records.jsonl"
        with path.open("x", encoding="utf-8", newline="\n") as stream:
            for record in records:
                stream.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        with self._lock:
            self._unaccepted_retained = len(records)
            self._files.append(str(path))

    def _run(self) -> None:
        streams: dict[str, Any] = {}
        owned = False
        result: dict[str, Any] = {"status": "failed", "error": "writer did not receive terminal result"}
        try:
            self.output_directory.mkdir(parents=True, exist_ok=False)
            owned = True
            self._owns_directory = True
            for name in ("records.jsonl", "captures.csv", "samples.csv"):
                streams[name] = (self.output_directory / name).open("x", encoding="utf-8-sig" if name.endswith("csv") else "utf-8", newline="")
            streams["captures_writer"] = csv.DictWriter(streams["captures.csv"], fieldnames=_CAPTURE_FIELDS)
            streams["samples_writer"] = csv.DictWriter(streams["samples.csv"], fieldnames=_SAMPLE_FIELDS)
            streams["captures_writer"].writeheader()
            streams["samples_writer"].writeheader()
            self._files = [str(self.output_directory / name) for name in ("run.json", "records.jsonl", "captures.csv", "samples.csv")]
            self._ready.set()
            while True:
                try:
                    kind, payload = self._queue.get(timeout=0.05)
                except queue.Empty:
                    if self._finish_requested.is_set():
                        result = self._terminal_result
                        break
                    continue
                try:
                    if kind == "finish":
                        result = payload
                        break
                    if kind == "record":
                        self._write_record(payload, streams)
                    elif kind == "image":
                        self._save_image(payload)
                except Exception as exc:
                    self._error(f"{kind} save failed: {type(exc).__name__}: {exc}")
                finally:
                    self._queue.task_done()
        except Exception as exc:
            self._error(f"position report initialization failed: {type(exc).__name__}: {exc}")
        finally:
            for name, stream in streams.items():
                if name.endswith((".jsonl", ".csv")):
                    try:
                        stream.close()
                    except Exception as exc:
                        self._error(f"closing {name}: {exc}")
            if owned:
                try:
                    self._retain_unaccepted_records()
                except Exception as exc:
                    self._error(f"unaccepted record preservation failed: {exc}")
                try:
                    self._write_run(result)
                except Exception as exc:
                    self._error(f"run.json save failed: {exc}")
            self._ready.set()
            self._finished.set()
