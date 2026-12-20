"""AOTF live session. The SLM lane owns patterns; the watchdog only owns light."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from .aotf import AOTF_WAVELENGTHS
from .errors import HardwareError


logger = logging.getLogger(__name__)
PATTERN_TIMEOUT_S = 5.0


def _record_shutdown_error(detail: str, operation_error: Exception | None) -> HardwareError:
    error = HardwareError(detail)
    if operation_error is not None:
        # A failed job can still carry a previously validated image or Z-return outcome.
        for name in ("completed_batch", "z_return_outcome"):
            if hasattr(operation_error, name):
                setattr(error, name, getattr(operation_error, name))
    return error


@contextmanager
def record_scope(payload: dict[str, Any]) -> Iterator[None]:
    """Hold one immutable Record snapshot across all layers and autofocus shots."""
    percent = payload.get("record_percent")
    if percent is None:
        yield
        return
    daq = payload["daq_adapter"]
    daq.begin_record(payload["task"].laser_wavelength_nm, percent)
    operation_error: Exception | None = None
    try:
        yield
    except Exception as exc:
        operation_error = exc
        raise
    finally:
        # Acquisition may classify a simultaneous user stop as cancellation;
        # preserve the chained NI error if AOTF has to report a shutdown fault.
        operation_detail = str(operation_error) if operation_error is not None else ""
        cause = getattr(operation_error, "__cause__", None)
        if isinstance(cause, HardwareError) and str(cause) not in operation_detail:
            operation_detail += f"\n{cause}"
        # Successful best-effort cleanup does not clear an earlier fault.
        try:
            daq.end_record()
        except Exception as shutdown_error:
            detail = f"AOTF 关光未确认，须重试关光。清理错误：{shutdown_error}"
            if operation_error is not None:
                detail = f"采集错误：{operation_detail}\n{detail}"
            raise _record_shutdown_error(detail, operation_error) from shutdown_error
        if daq.shutdown_pending:
            detail = "AOTF 故障仍锁定，须重试关光。"
            if operation_error is not None:
                raise _record_shutdown_error(f"采集错误：{operation_detail}\n{detail}", operation_error) from operation_error
            raise HardwareError(detail)


class AotfLiveSession:
    """Only the serialized command lane may initiate output or modify the SLM."""

    def __init__(self, daq: Any):
        self.daq = daq
        self.pattern_nm: int | None = None
        self.standalone_nm: int | None = None
        self.panel_manual = False
        self.enabled = False  # manual intent, also true at 0%
        self.preview_ready = threading.Event()
        self._output_lock = threading.RLock()
        self._switching = threading.Event()

    def off(self) -> None:
        with self._output_lock:
            standalone = self.standalone_nm is not None
            try:
                if standalone or self.enabled or self.daq.shutdown_pending:
                    self.daq.off()
            finally:
                if standalone:
                    # Hold ownership until off returns, but clear intent even
                    # when NI cannot confirm shutdown (its fault stays latched).
                    self.standalone_nm = None
                    self.panel_manual = False
                    self.enabled = False
            self.enabled = False

    def set_standalone_power(
        self, nm: int, percent: float, cancel: threading.Event | None, *, panel_manual: bool = False,
    ) -> bool:
        with self._output_lock:
            if self.daq.shutdown_pending:
                raise HardwareError("AOTF 未确认关光，请先重试关光。")
            if self._switching.is_set() or (not panel_manual and (self.pattern_nm is not None or self.preview_ready.is_set())):
                raise HardwareError("先停止相机预览并退出 SLM 图案，再启用独立激光。")
            if self.standalone_nm not in (None, nm):
                self.off()
                raise HardwareError("独立调光切换波长后须手动重新开启。")
            self.standalone_nm = nm
            self.panel_manual = panel_manual
            try:
                self.enabled = bool(self.daq.set_live(nm, percent, cancel_event=cancel))
            except Exception:
                if self.enabled and not self.daq.shutdown_pending:
                    self.off()
                else:
                    self.enabled = False
                    self.standalone_nm = None
                    self.panel_manual = False
                raise
            if not self.enabled:
                # DAQ has already confirmed safe output on cancellation.
                self.standalone_nm = None
                self.panel_manual = False
            elif (not panel_manual and self.preview_ready.is_set()) or (cancel is not None and cancel.is_set()):
                self.off()
            return self.enabled

    def set_power(self, nm: int, percent: float, cancel: threading.Event | None) -> bool:
        with self._output_lock:
            if self.daq.shutdown_pending:
                raise HardwareError("AOTF 未确认关光，请先重试关光。")
            if (nm != self.pattern_nm or self._switching.is_set() or not self.preview_ready.is_set()):
                self.off()
                raise HardwareError("必须先取得当前预览首帧并成功加载同波长 SLM 图案。")
            try:
                applied = self.daq.set_live(nm, percent, cancel_event=cancel)
            except Exception:
                # A latched hardware fault must remain visible for explicit
                # retry. A validation failure must not keep old light on.
                if self.enabled and not self.daq.shutdown_pending:
                    self.off()
                raise
            self.enabled = bool(applied)
            if not self.preview_ready.is_set() or (cancel is not None and cancel.is_set()):
                self.off()
            return self.enabled

    def switch(
        self, nm: int, cancel: threading.Event | None, select: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        """Same-wave success touches the SLM only. Never re-enable after a late reply."""
        if self.daq.shutdown_pending:
            raise HardwareError("AOTF 未确认关光，请先重试关光。")
        live_nm = self.standalone_nm if self.panel_manual else self.pattern_nm
        if nm != live_nm:
            self.off()
        requires_preview = not self.panel_manual
        self.pattern_nm = None
        if nm not in AOTF_WAVELENGTHS:
            raise HardwareError(f"Unsupported AOTF wavelength: {nm} nm.")
        deadline = time.monotonic() + PATTERN_TIMEOUT_S
        done = threading.Event()
        timed_out = threading.Event()
        interrupted = threading.Event()

        def cancelled() -> bool:
            return cancel is not None and cancel.is_set()

        def watch() -> None:
            # A vendor USB call can block the command lane indefinitely. Do not
            # wait for it before closing the laser, or release its SLM handle.
            while not done.wait(max(0.0, min(0.02, deadline - time.monotonic()))):
                if time.monotonic() >= deadline:
                    timed_out.set()
                if timed_out.is_set() or cancelled() or (requires_preview and not self.preview_ready.is_set()):
                    interrupted.set()
                    try:
                        self.off()
                    except Exception:
                        logger.exception("AOTF watchdog could not confirm shutdown")
                    return

        self._switching.set()
        watcher = None
        try:
            if cancelled():
                self.off()
                return {}
            if self.enabled:
                watcher = threading.Thread(target=watch, name="aotf-slm-watchdog", daemon=True)
                watcher.start()
            try:
                result = select()
            finally:
                done.set()
                if watcher is not None:
                    watcher.join()
            if timed_out.is_set() or time.monotonic() >= deadline:
                raise HardwareError("SLM 换图超时，图案无效。")
            if self.daq.shutdown_pending:
                raise HardwareError("AOTF 未确认关光，请先重试关光。")
            if not result or cancelled() or interrupted.is_set() or (self.enabled and requires_preview and not self.preview_ready.is_set()):
                self.off()
                return {}
            self.pattern_nm = nm
            return result
        except Exception:
            if not self.daq.shutdown_pending:
                self.off()
            raise
        finally:
            self._switching.clear()
