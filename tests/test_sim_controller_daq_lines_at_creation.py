"""SIM controller 建好就用配置里的 DAQ 线位（第二步第 6 项）。

``ensure_sim_runtime`` 在给新 controller 赋 ``z_scan_config``、``reconstruction_config`` 的同一处，
也交给它一份配置 DAQ 段的深拷贝；重建 controller 走同一处。已有 controller、签名没变的分支不重新赋 DAQ
（否则会绕过 Load 的“已确认线位”逻辑）。
"""

from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path
from types import FunctionType, SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from PyQt5 import QtWidgets

from sim_control.main_window import SimMainWindow
from sim_control.models import (
    DAQ_ROLE_ORDER,
    AppConfig,
    BackendConfig,
    DaqLineConfig,
    default_daq_line_name,
)
from tests.sim_main_window_support import patch_window_global


def _daq_config(device: str) -> DaqLineConfig:
    return DaqLineConfig(
        device_name=device,
        **{role: default_daq_line_name(device, role) for role in DAQ_ROLE_ORDER},
    )


class _Host(QtWidgets.QWidget):
    """只带 ``ensure_sim_runtime`` 用到的最少属性；其余 SimMainWindow 方法按名字回落。"""

    def __init__(self, config: AppConfig):
        super().__init__()
        self.sim_app_config = config
        self.sim_acquisition_controller = None
        self.sim_preview_controller = None
        self.sim_runtime_backend_signature = None
        self.ui = SimpleNamespace()
        self.stop_immediate_live_mode = mock.Mock()
        self._reset_immediate_ro_dropdown = mock.Mock()
        self.connect_sim_reconstruction_worker_to_controller = mock.Mock()
        for name in (
            "slot_handle_sim_acquisition_status", "slot_handle_sim_z_scan_progress",
            "slot_handle_sim_z_scan_complete", "slot_handle_sim_z_stack_progress",
            "slot_handle_sim_z_stack_result", "slot_handle_widefield_result",
            "slot_handle_sim_acquisition_ready", "slot_handle_sim_acquisition_failed",
            "slot_handle_sim_acquisition_cancelled", "slot_handle_sim_preview_error",
            "slot_handle_sim_preview_status", "_on_single_capture_finished",
            "_on_sim_preview_shutdown_finished", "_on_sim_controller_shutdown_finished",
        ):
            # 信号槽用普通函数：把 Mock 直接接到 controller 的信号上，迟到的排队信号会让 PyQt 在槽里报
            # ``AttributeError: __call__``（未处理的槽异常会让整个测试进程硬退）。
            setattr(self, name, lambda *args, **kwargs: None)

    def __getattr__(self, name):
        method = getattr(SimMainWindow, name, None)
        if isinstance(method, FunctionType):
            return method.__get__(self)
        raise AttributeError(name)

    def ensure_sim_runtime(self):
        return SimMainWindow.ensure_sim_runtime(self)


def _fake_preview_controller(*_args, **_kwargs):
    return SimpleNamespace(
        signal_error=mock.Mock(),
        signal_status_changed=mock.Mock(),
        signal_single_capture_finished=mock.Mock(),
        signal_shutdown_finished=mock.Mock(),
        shutdown=mock.Mock(),
    )


class ControllerDaqLinesAtCreationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])

    def _host(self, device="Dev2"):
        config = AppConfig(backend=BackendConfig(simulation_mode=True))
        config.daq = _daq_config(device)
        host = _Host(config)
        self.addCleanup(host.deleteLater)
        return host

    def _ensure(self, host):
        with patch_window_global("SimPreviewController", side_effect=_fake_preview_controller):
            result = host.ensure_sim_runtime()
        return result

    def _cleanup_controller(self, host):
        controller = host.sim_acquisition_controller
        if controller is not None:
            self.addCleanup(controller.shutdown)

    def test_new_controller_uses_configured_daq_lines(self):
        host = self._host("Dev2")
        self._ensure(host)
        self._cleanup_controller(host)
        controller = host.sim_acquisition_controller
        self.assertIsNotNone(controller)
        self.assertEqual(controller.daq_config.device_name, "Dev2")
        self.assertEqual(controller.daq_config, host.sim_app_config.daq)
        self.assertEqual(controller.daq_config.camera_trigger_line, "Dev2/port0/line8")

    def test_controller_gets_a_deep_copy_not_the_config_object(self):
        host = self._host("Dev2")
        self._ensure(host)
        self._cleanup_controller(host)
        controller = host.sim_acquisition_controller
        self.assertIsNot(controller.daq_config, host.sim_app_config.daq)
        host.sim_app_config.daq.device_name = "Dev9"
        self.assertEqual(controller.daq_config.device_name, "Dev2")

    def test_rebuilt_controller_uses_configured_daq_lines(self):
        host = self._host("Dev3")
        # 旧 controller 用替身（同步关闭，不起线程）；后端签名对不上，触发重建
        old_controller = SimpleNamespace(
            shutdown=mock.Mock(), daq_config=_daq_config("Dev2"), is_busy=False, stage_adapter=None
        )
        host.sim_acquisition_controller = old_controller
        host.sim_runtime_backend_signature = ("old sdk", "old sdk", True)
        self._ensure(host)
        self._cleanup_controller(host)
        old_controller.shutdown.assert_called_once()
        self.assertIsNot(host.sim_acquisition_controller, old_controller)
        self.assertEqual(host.sim_acquisition_controller.daq_config.device_name, "Dev3")
        self.assertEqual(host.sim_acquisition_controller.daq_config, host.sim_app_config.daq)
        self.assertIsNot(host.sim_acquisition_controller.daq_config, host.sim_app_config.daq)

    def test_existing_controller_with_same_signature_keeps_its_daq_lines(self):
        host = self._host("Dev2")
        self._ensure(host)
        self._cleanup_controller(host)
        controller = host.sim_acquisition_controller
        confirmed = _daq_config("Dev5")
        controller.daq_config = confirmed
        self._ensure(host)
        self.assertIs(host.sim_acquisition_controller, controller)
        self.assertIs(controller.daq_config, confirmed)

    def test_invalid_daq_config_keeps_default_lines_and_prints_a_line(self):
        host = self._host("Dev2")
        host.sim_app_config.daq.laser_488_line = host.sim_app_config.daq.laser_405_line
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self._ensure(host)
        self._cleanup_controller(host)
        controller = host.sim_acquisition_controller
        self.assertEqual(controller.daq_config, DaqLineConfig())
        self.assertIn("DAQ", output.getvalue())
        self.assertEqual(len(output.getvalue().strip().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
