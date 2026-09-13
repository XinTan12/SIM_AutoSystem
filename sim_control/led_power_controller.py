"""Asynchronous LED output control; the serial device belongs to one worker thread."""

from __future__ import annotations

from copy import deepcopy
from typing import Callable

from PyQt5.QtCore import QObject, QThread, Qt, pyqtSignal, pyqtSlot

from .adapter_factory import create_led_power_adapter_for_backend
from .models import BackendConfig, LedPowerConfig
from .protocols import LedPowerAdapter


class _LedPowerWorker(QObject):
    completed = pyqtSignal(str, object, str)

    def __init__(self, config: LedPowerConfig, factory: Callable[[], LedPowerAdapter]):
        super().__init__()
        self._config = deepcopy(config)
        self._factory = factory
        self._adapter: LedPowerAdapter | None = None

    def _connect(self, *, reconnect: bool = False) -> LedPowerAdapter:
        if self._adapter is None:
            self._adapter = self._factory()
        if reconnect:
            self._adapter.disconnect()
        if not self._adapter.is_connected:
            self._adapter.connect(self._config)
        return self._adapter

    @pyqtSlot(str, object)
    def execute(self, operation: str, target: object) -> None:
        output = None
        error = ""
        try:
            if operation == "initialize":
                adapter = self._connect(reconnect=True)
                output = adapter.set_output(False)
            elif operation == "set_output":
                if self._adapter is None or not self._adapter.is_connected:
                    raise RuntimeError("LED 电源连接已断开，请重试以恢复关闭状态。")
                output = self._adapter.set_output(bool(target))
            elif operation == "shutdown":
                output = self._connect().set_output(False)
            else:
                raise ValueError(f"Unknown LED operation: {operation}")
        except Exception as exc:
            error = str(exc) or type(exc).__name__
        finally:
            if operation == "shutdown" and self._adapter is not None:
                try:
                    self._adapter.disconnect()
                except Exception as exc:
                    error = "; ".join(filter(None, (error, f"释放 LED 串口失败：{exc}")))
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
        self.busy = False
        self.is_closing = False
        self.is_shutdown = False
        self.last_error = ""
        self._started = False
        self._thread = QThread(self)
        self._worker = _LedPowerWorker(config, factory)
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
        if self.busy or self.is_closing or self.is_shutdown:
            return False
        self._dispatch("initialize")
        return True

    def toggle(self) -> bool:
        if self.busy or self.is_closing or self.is_shutdown:
            return False
        if self.output_on is None:
            return self.initialize()
        self._dispatch("set_output", not self.output_on)
        return True

    def shutdown(self) -> None:
        if self.is_closing or self.is_shutdown:
            return
        self.is_closing = True
        if not self.busy:
            self._dispatch("shutdown")

    @pyqtSlot(str, object, str)
    def _on_completed(self, operation: str, output: object, error: str) -> None:
        # An in-flight ON may complete after close was requested. Always follow it
        # with OFF, and do not publish that obsolete result as an interactive state.
        if self.is_closing and operation != "shutdown":
            self._dispatch("shutdown")
            return
        self.output_on = None if error else bool(output)
        self.last_error = error
        self.state_changed.emit(self.output_on)
        if operation != "shutdown":
            self._set_busy(False)
        if error:
            prefix = "退出时未能确认 LED 已关闭，请手动确认电源输出。\n" if operation == "shutdown" else "LED 电源控制失败：\n"
            self.error.emit(prefix + error)
        # A GUI error handler may run a modal dialog. Keep shutdown_finished from
        # closing its parent through that nested event loop before it is acknowledged.
        if operation == "shutdown":
            self._thread.quit()

    @pyqtSlot()
    def _on_thread_finished(self) -> None:
        self.is_shutdown = True
        self._set_busy(False)
        self.shutdown_finished.emit()
