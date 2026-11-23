"""Asynchronous LED output control; the serial device belongs to one worker thread."""

from __future__ import annotations

import logging
from copy import deepcopy
from threading import Event
from typing import Callable

from PyQt5.QtCore import QObject, QThread, Qt, pyqtSignal, pyqtSlot

from .adapter_factory import create_led_power_adapter_for_backend
from .models import BackendConfig, LedPowerConfig
from .protocols import LedPowerAdapter


logger = logging.getLogger(__name__)


class _LedPowerWorker(QObject):
    completed = pyqtSignal(str, object, str)

    def __init__(
        self, config: LedPowerConfig, factory: Callable[[], LedPowerAdapter], cancel_event: Event,
    ):
        super().__init__()
        self._config = deepcopy(config)
        self._factory = factory
        self._cancel_event = cancel_event
        self._adapter: LedPowerAdapter | None = None
        self._requires_shutdown_off = False

    def _connect(self, *, reconnect: bool = False) -> LedPowerAdapter:
        if self._adapter is None:
            self._adapter = self._factory()
        if reconnect:
            self._adapter.disconnect()
        if not self._adapter.is_connected:
            self._adapter.connect(self._config)
        # A verified connection makes us responsible for OFF, even if preparation fails.
        self._requires_shutdown_off = True
        return self._adapter

    @pyqtSlot(str, object)
    def execute(self, operation: str, target: object) -> None:
        output = None
        error = ""
        skip_shutdown_output = operation == "shutdown" and not self._requires_shutdown_off
        try:
            if operation == "initialize":
                adapter = self._connect(reconnect=True)
                output = adapter.prepare_output(self._cancel_event)
            elif operation == "set_output":
                if self._adapter is None or not self._adapter.is_connected:
                    raise RuntimeError("LED 电源连接已断开，请重试以恢复关闭状态。")
                output = self._adapter.set_output(
                    bool(target), self._cancel_event if target else None,
                )
            elif operation in {"disconnect", "shutdown"}:
                if not skip_shutdown_output:
                    output = self._connect().set_output(False)
            else:
                raise ValueError(f"Unknown LED operation: {operation}")
            expected = bool(target) if operation == "set_output" else False
            if not skip_shutdown_output and (type(output) is not bool or output is not expected):
                raise RuntimeError("LED 电源未回读确认请求的输出状态。")
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        finally:
            if (operation in {"disconnect", "shutdown"} or error) and self._adapter is not None:
                try:
                    self._adapter.disconnect()
                except Exception as exc:
                    error = "; ".join(filter(None, (error, f"释放 LED 串口失败：{exc}")))
        if operation in {"disconnect", "shutdown"} and not error:
            # Releasing after an error does not discharge the duty to confirm OFF.
            self._requires_shutdown_off = False
        if error:
            # Log in the worker even when a closing GUI suppresses the obsolete result.
            logger.error("LED 电源操作 %s 失败：%s", operation, error)
        self.completed.emit(operation, output, error)


class LedPowerController(QObject):
    """Serialize output requests, confirm state, and turn OFF before asynchronous shutdown."""

    state_changed = pyqtSignal(object)
    busy_changed = pyqtSignal(bool)
    error = pyqtSignal(str)
    shutdown_finished = pyqtSignal()
    _request = pyqtSignal(str, object)

    def __init__(
        self,
        config: LedPowerConfig,
        backend: BackendConfig,
        parent: QObject | None = None,
        *,
        adapter_factory: Callable[[], LedPowerAdapter] | None = None,
    ) -> None:
        super().__init__(parent)
        backend_snapshot = deepcopy(backend)
        factory = adapter_factory or (
            lambda: create_led_power_adapter_for_backend(backend_snapshot)
        )
        self.output_on: bool | None = None
        self.is_connected = False
        self.busy = False
        self.is_closing = False
        self.is_shutdown = False
        self.last_error = ""
        self._closing_operation_errors: list[str] = []
        self._started = False
        self._cancel_event = Event()
        self._thread = QThread(self)
        self._worker = _LedPowerWorker(config, factory, self._cancel_event)
        self._worker.moveToThread(self._thread)
        self._request.connect(self._worker.execute, Qt.QueuedConnection)
        self._worker.completed.connect(self._on_completed, Qt.QueuedConnection)
        self._thread.finished.connect(self._worker.deleteLater)
        self._thread.finished.connect(self._on_thread_finished)

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        self.busy_changed.emit(busy)

    def _dispatch(self, operation: str, target: bool | None = None) -> None:
        self._set_busy(True)
        if not self._started:
            self._started = True
            self._thread.start()
        self._request.emit(operation, target)

    def initialize(self) -> bool:
        if self.busy or self.is_closing or self.is_shutdown or self.is_connected:
            return False
        self._dispatch("initialize")
        return True

    def toggle(self) -> bool:
        if self.busy or self.is_closing or self.is_shutdown:
            return False
        if not self.is_connected or self.output_on is None:
            return False
        self._dispatch("set_output", not self.output_on)
        return True

    def disconnect(self) -> bool:
        """Confirm OFF and release the supply while keeping the worker reusable."""
        if self.busy or self.is_closing or self.is_shutdown or not self.is_connected:
            return False
        self._dispatch("disconnect")
        return True

    def shutdown(self) -> None:
        if self.is_closing or self.is_shutdown:
            return
        self.is_closing = True
        self._cancel_event.set()
        # Queue OFF immediately; the worker serializes it after the cancelled request.
        self._dispatch("shutdown")

    @pyqtSlot(str, object, str)
    def _on_completed(self, operation: str, output: object, error: str) -> None:
        # An in-flight ON may complete after close was requested. Always follow it
        # with OFF, and do not publish that obsolete result as an interactive state.
        if self.is_closing and operation != "shutdown":
            if error:
                self._closing_operation_errors.append(f"{operation}: {error}")
                self.last_error = "\n".join(self._closing_operation_errors)
            return
        audit_error = error
        if operation == "shutdown":
            audit_error = "\n".join(filter(None, (
                *self._closing_operation_errors,
                f"shutdown: {error}" if error else "",
            )))
        # Earlier failures remain auditable, but only this result decides the final state.
        # A skipped shutdown has no hardware readback and must not invent confirmed OFF.
        self.output_on = output if not error and type(output) is bool else None
        self.is_connected = not error and operation in {"initialize", "set_output"}
        self.last_error = audit_error
        self.state_changed.emit(self.output_on)
        if operation != "shutdown":
            self._set_busy(False)
        if error:
            prefix = "退出时未能确认 LED 已关闭，请手动确认电源输出。\n" if operation == "shutdown" else "LED 电源控制失败：\n"
            self.error.emit(prefix + audit_error)
        # A GUI error handler may run a modal dialog. Keep shutdown_finished from
        # closing its parent through that nested event loop before it is acknowledged.
        if operation == "shutdown":
            self._thread.quit()

    @pyqtSlot()
    def _on_thread_finished(self) -> None:
        self.is_shutdown = True
        self._set_busy(False)
        self.shutdown_finished.emit()
