"""轻量 GUI 卡顿诊断。

诊断线程只读取心跳时间和少量状态；只有发现心跳超时才在后台写轮转日志并
抓取 Python 线程栈，因此不会把文件 I/O 放进相机/采集实时路径。
"""

from __future__ import annotations

import faulthandler
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)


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

    def _write_stall_report(self, age: float, operation: str, queues: dict[str, Any]) -> None:
        self.log_dir.mkdir(parents=True, exist_ok=True)
        path = self.log_dir / f"{self.name}_stall.log"
        rotated = self.log_dir / f"{self.name}_stall.log.1"
        try:
            if path.exists() and path.stat().st_size > 2 * 1024 * 1024:
                if rotated.exists():
                    rotated.unlink()
                path.replace(rotated)
        except OSError:
            pass
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "heartbeat_age_s": round(age, 3),
                "operation": operation,
                "queues": queues,
            }, ensure_ascii=False) + "\n")
            stream.flush()
            faulthandler.dump_traceback(file=stream, all_threads=True)

