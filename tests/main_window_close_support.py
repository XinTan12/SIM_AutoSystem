"""关窗流程测试用的公共替身和窗口构造（第二步 C4）。

- ``FakeSave``：``save_app_config`` 的替身，记下每次写盘的内容，可以让写盘卡住（闸）或失败；
- ``FakeLed``：LED 电源 controller 的替身，``is_shutdown`` 一直为假，关窗就停在“等 LED 关灯”这一阶段；
- ``FakeLock``：配置互斥量的替身，记下 ``release`` 被调用时写盘线程是否已经退出；
- ``built_window``：构造仿真配置的 ``SimMainWindow``，退出时尽量把窗口关掉。

本模块在 ``tests/`` 根目录，不导入系统专用代码。
"""

from __future__ import annotations

import contextlib
import os
import threading
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtWidgets  # noqa: E402

from sim_control.main_window import SimMainWindow  # noqa: E402
from sim_control.models import AppConfig, BackendConfig  # noqa: E402
from tests.sim_main_window_support import patch_window_global, wait_for_qt_condition  # noqa: E402

STARTUP_THREAD_ATTRS = (
    "_sim_device_refresh_thread", "_main_daq_refresh_thread",
    "_sim_hardware_command_thread", "_sim_camera_apply_thread",
)
# 闸的后备等待上限：只防测试失败时后台线程永远挂住。
GATE_FALLBACK_TIMEOUT_S = 20.0


def qt_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class FakeSave:
    """``save_app_config`` 的替身（后台写盘线程经它写）。

    ``calls`` 记每次开始写时快照里的 ``save.next_number`` 和 DAQ 的 ``slm_enable_line``，``done`` 只记写成的。
    ``gate`` 不为 None 时写入停在里面直到它被置位；``fail`` 不为 None 时写入抛这个异常。
    """

    def __init__(self):
        self.calls: list[tuple[int, str]] = []
        self.done: list[tuple[int, str]] = []
        self.gate: threading.Event | None = None
        self.fail: BaseException | None = None
        self.entered = threading.Event()
        self.threads: list[int] = []

    def __call__(self, config, path=None):
        marker = (int(config.save.next_number), str(config.daq.slm_enable_line))
        self.calls.append(marker)
        self.threads.append(threading.get_ident())
        self.entered.set()
        gate = self.gate
        if gate is not None:
            gate.wait(GATE_FALLBACK_TIMEOUT_S)
        if self.fail is not None:
            raise self.fail
        self.done.append(marker)

    def block(self) -> threading.Event:
        self.gate = threading.Event()
        self.entered.clear()
        return self.gate


class FakeLed:
    """LED 电源 controller 的替身：``shutdown()`` 只记调用，``is_shutdown`` 由测试置为真。"""

    def __init__(self, *, connected: bool = False, output_on: bool | None = False):
        self.is_closing = False
        self.is_shutdown = False
        self.is_connected = connected
        self.busy = False
        self.output_on = output_on
        self.last_error = ""
        self.initialize = mock.Mock(return_value=True)
        self.disconnect = mock.Mock(return_value=True)
        self.toggle = mock.Mock(return_value=True)
        self.shutdown = mock.Mock(side_effect=self._shutdown)

    def _shutdown(self):
        self.is_closing = True

    def finish(self):
        self.is_shutdown = True


class FakeLock:
    """配置互斥量替身：记下 ``release`` 被调用时写盘线程是否已退出，以及调用顺序。"""

    def __init__(self, window, order: list | None = None):
        self._window = window
        self.releases = 0
        self.writer_stopped_at_release: list[bool] = []
        self._order = order

    def release(self):
        self.releases += 1
        self.writer_stopped_at_release.append(self._window._config_writer.is_stopped)
        if self._order is not None:
            self._order.append("lock.release")


def wait_idle(window) -> None:
    """等启动时的设备刷新线程收尾、写盘线程空闲（之后不再有自发的提交）。"""
    writer = window._config_writer
    assert wait_for_qt_condition(
        lambda: all(getattr(window, name, None) is None for name in STARTUP_THREAD_ATTRS)
        and not writer.busy and not writer.has_pending
    )


def close_accepted(window) -> bool:
    return bool(getattr(window, "_close_accepted", False))


def force_close(window, fake_save: FakeSave | None = None) -> None:
    """测试收尾：放开卡住的写入，必要时替用户选“不保存”，再把窗口关到底。"""
    if fake_save is not None:
        gate = fake_save.gate
        if gate is not None:
            gate.set()
        fake_save.fail = None
    led = getattr(window, "led_power_controller", None)
    if isinstance(led, FakeLed):
        led.finish()
    if getattr(window, "_single_capture_job", None) is not None:
        window._single_capture_job = None
    for _attempt in range(3):
        if close_accepted(window):
            break
        state = getattr(window, "_close_final_save", None)
        if state is not None and state.dialog_open:
            window._on_final_config_write_choice("retry")
        window._close_retry_started_at = None
        window.close()
        if wait_for_qt_condition(lambda: close_accepted(window), 4.0):
            break
    writer = getattr(window, "_config_writer", None)
    if writer is not None:
        writer.stop(2.0)
    wait_for_qt_condition(lambda: not window.runtime_heartbeat_timer.isActive(), 2.0)


@contextlib.contextmanager
def built_window(fake_save: FakeSave | None = None, *, config_path: str = "", keep_dialogs: bool = False):
    """构造仿真配置的 ``SimMainWindow``：``save_app_config`` 换成 ``fake_save``，四种弹窗换成替身。

    yield ``(window, fake_save, dialogs)``。退出时用 ``force_close`` 收尾。
    """
    fake_save = fake_save or FakeSave()
    config = AppConfig(backend=BackendConfig(simulation_mode=True))
    if config_path:
        config.config_path = config_path
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch_window_global("save_app_config", side_effect=fake_save))
        dialogs = {
            name: stack.enter_context(mock.patch.object(QtWidgets.QMessageBox, name))
            for name in ("information", "warning", "critical", "question")
        }
        window = SimMainWindow(config=config)
        try:
            wait_idle(window)
            fake_save.calls.clear()
            fake_save.done.clear()
            yield window, fake_save, dialogs
        finally:
            force_close(window, fake_save)
