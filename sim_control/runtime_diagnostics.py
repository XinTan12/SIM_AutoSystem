"""GUI 心跳与独立硬件命令诊断。仅监测线程写日志、抓取 Python 线程栈。"""

from __future__ import annotations

from contextlib import contextmanager
import faulthandler
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)
_local = threading.local()


class HardwareCommandTrace:
    """只存标量和事件，不持有窗口或 Qt 线程。每条命令只有一个执行者。"""

    def __init__(self, title, pattern, wavelength):
        self.started = time.monotonic()
        self._lock = threading.Lock()
        self._state = dict(command=title, pattern=pattern, wavelength_nm=wavelength,
                           stage="等待硬件线程启动", worker="starting",
                           command_id=time.monotonic_ns())
        self._events = []
        self._reported = False
        self._finished = False
        self.update("submitted")

    def _append(self, event, **details):
        self._events.append(dict(self._state, event=event, timestamp=time.time(),
                                 elapsed_s=round(time.monotonic() - self.started, 4), **details))

    def update(self, event, **fields):
        with self._lock:
            if fields and all(self._state.get(k) == v for k, v in fields.items()):
                return
            self._state.update(fields)
            self._append(event)

    def status(self):
        with self._lock:
            return self._state["stage"], time.monotonic() - self.started

    @contextmanager
    def stage(self, name):
        start = time.monotonic()
        with self._lock:
            previous = self._state["stage"]
            self._state["stage"] = name
            self._append("stage_start")
        error = None
        try:
            yield
        except BaseException as exc:
            error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            with self._lock:
                self._append("stage_end", duration_s=round(time.monotonic() - start, 4), error=error)
                self._state["stage"] = previous

    def finish(self, **details):
        with self._lock:
            self._append("released", **details)
            self._finished = True

    def drain(self):
        with self._lock:
            if not self._finished and not self._reported and time.monotonic() - self.started >= 5:
                self._reported = True
                self._append("command_stall")
            events, self._events = self._events, []
            return events, self._finished


@contextmanager
def command_trace_scope(trace):
    previous = getattr(_local, "trace", None)
    _local.trace = trace
    try:
        if trace is not None:
            trace.update("started", worker="running", thread=hex(threading.get_ident()), stage="执行硬件命令")
        yield
    finally:
        _local.trace = previous
        if trace is not None:
            trace.update("returned", worker="returned", stage="等待界面处理结果")


@contextmanager
def command_stage(name):
    trace = getattr(_local, "trace", None)
    if trace is None:
        yield
    else:
        with trace.stage(name):
            yield


class RuntimeDiagnostics:
    """监视 GUI 心跳、当前操作和队列长度，卡顿时输出线程栈。"""

    def __init__(
        self,
        name: str,
        *,
        stall_threshold_s: float = 2.0,
        check_interval_s: float = 0.25,
        log_dir: str | Path | None = None,
    ) -> None:
        self.name = str(name)
        self.stall_threshold_s = max(0.5, float(stall_threshold_s))
        self.check_interval_s = max(0.05, float(check_interval_s))
        self.log_dir = Path(log_dir) if log_dir is not None else Path("logs") / "runtime"
        self._heartbeat_at = time.monotonic()
        self._operation = "idle"
        self._queue_metrics: dict[str, Any] = {}
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._stall_reported_at = 0.0
        self._commands = set()

    def track_command(self, trace):
        with self._lock:
            self._commands.add(trace)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._monitor,
                name=f"{self.name}-diagnostics",
                daemon=True,
            )
            self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def beat(self, *, operation: str | None = None, queues: dict[str, Any] | None = None) -> None:
        """由 GUI 定时器调用；只更新内存状态。"""
        with self._lock:
            self._heartbeat_at = time.monotonic()
            if operation is not None:
                self._operation = str(operation)
            if queues is not None:
                self._queue_metrics = dict(queues)
            self._stall_reported_at = 0.0

    def set_operation(self, operation: str, *, queues: dict[str, Any] | None = None) -> None:
        with self._lock:
            self._operation = str(operation)
            if queues is not None:
                self._queue_metrics = dict(queues)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "name": self.name,
                "operation": self._operation,
                "queues": dict(self._queue_metrics),
                "heartbeat_age_s": max(0.0, time.monotonic() - self._heartbeat_at),
            }

    def _monitor(self) -> None:
        while not self._stop_event.wait(self.check_interval_s):
            self._flush_commands()
            now = time.monotonic()
            with self._lock:
                age = now - self._heartbeat_at
                operation = self._operation
                queues = dict(self._queue_metrics)
                already_reported = self._stall_reported_at
            if age < self.stall_threshold_s:
                continue
            # 同一次卡顿只写一次；收到下一次 beat 后才允许再次报告。
            if already_reported and now - already_reported < self.stall_threshold_s:
                continue
            with self._lock:
                self._stall_reported_at = now
            try:
                self._write_stall_report(age, operation, queues)
            except Exception:
                logger.warning("Unable to write runtime stall diagnostics", exc_info=True)
        self._flush_commands()

    def _flush_commands(self):
        with self._lock:
            commands = tuple(self._commands)
        events = []
        for command in commands:
            batch, finished = command.drain()
            events.extend(batch)
            if finished:
                with self._lock:
                    self._commands.discard(command)
        if not events:
            return
        try:
            path = self._log_path("commands")
            with path.open("a", encoding="utf-8") as stream:
                for entry in sorted(events, key=lambda item: item["timestamp"]):
                    stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
                    if entry["event"] == "command_stall":
                        stream.flush()
                        faulthandler.dump_traceback(file=stream, all_threads=True)
        except Exception:
            logger.warning("Unable to write hardware diagnostics", exc_info=True)

    def _log_path(self, kind: str) -> Path:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        path = self.log_dir / f"{self.name}_{kind}.log"
        rotated = path.with_suffix(".log.1")
        try:
            if path.exists() and path.stat().st_size > 2 * 1024 * 1024:
                if rotated.exists():
                    rotated.unlink()
                path.replace(rotated)
        except OSError:
            pass
        return path

    def _write_stall_report(self, age: float, operation: str, queues: dict[str, Any]) -> None:
        path = self._log_path("stall")
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "heartbeat_age_s": round(age, 3),
                "operation": operation,
                "queues": queues,
            }, ensure_ascii=False) + "\n")
            stream.flush()
            faulthandler.dump_traceback(file=stream, all_threads=True)

