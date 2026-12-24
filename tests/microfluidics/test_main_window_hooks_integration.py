"""微流控主窗口拆成系统钩子之后的组合行为：真实 ``MainWindow`` + Qt 事件循环。

``SimMainWindow`` 的构造、心跳和关窗流程调用系统钩子（``_init_system_state``、
``_load_startup_settings``、``_system_busy_threads``、``_close_system_workers``、
``_system_heartbeat_queues`` 等），微流控 ``MainWindow`` 覆盖这些钩子。这里构造真实的微流控
主窗口，走真实的信号、后台线程和 ``closeEvent``，检查两边合起来的效果：

1. 系统参数：微流控 51 项参数经 ``_collect_system_settings`` → ``_validate_system_settings`` →
   ``_apply_system_settings`` 往返，改值后应用恢复界面；窗口不再读写 ``lastConfiguration.json``
   （启动读本机配置、Save/Load 按钮在共用主界面里，不在这里测）。
2. 单片机 Function 触发：槽 ``slot_sCMOS_Updata_functionTrigger`` 和单片机 worker 线程发出的
   信号都在 GUI 线程请求一次 SIM 正式采集。
3. 设备刷新：高速相机/串口枚举在后台 ``_ConnectWorker`` 里跑，完成后填下拉框、清线程引用；
   枚举进行中 SIM 相机刷新照常可用，心跳带 SIM 和微流控两边的队列计数。
4. ROI 导出：CSV 写完后才从队列扣掉已写的记录、更新计数并提示。
5. 关窗（真实 ``closeEvent``、关窗重试和 ``QTimer.singleShot``，都不替换）：
   a. 单片机和高速相机 worker 都结束后才关；
   b. 枚举线程已停、GUI 完成回调还没处理时先推迟，回调清掉引用后才关；
   c. LED 关灯与采集取消同时进行，两者都完成后才关；
   d. Z 位置测试取消后先 Return、再写完报告，然后才关；
   e. 关窗重试超过 5 s 上限后，迟到的关光完成仍执行关光后续并关窗。

硬件：单片机线程、高速相机、``mvsdk`` 和串口枚举换成本文件里的替身；SIM 用仿真后端，
五个真实 adapter（相机、SLM、DAQ、LED、Z 台）一构造就报错，收尾时检查没有构造过。
文件：ROI CSV、Z 测试报告都在 ``tmp_path`` 下；收尾时确认窗口没有在 ``main.py`` 所在目录
（测试里指到临时目录）写出 ``lastConfiguration.json``。

构造方式说明：5c 用 controller 的 stop_event 登记表（``_active_stop_events``）模拟一次进行中的
采集，完成由采集 worker 的取消信号送出；5e 把窗口的后端换成非仿真，走生产代码里的后台硬件
命令路径（与 ``tests/test_immediate_live.py`` 的做法相同），controller 和各 adapter 仍是仿真的。
"""

from __future__ import annotations

import contextlib
import copy
import csv
import dataclasses
import importlib
import os
import sys
import threading
import time
import types
from pathlib import Path
from unittest import mock

# 主窗口在 offscreen 平台上构造，不在桌面上弹出；外部已指定平台时不覆盖。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PyQt5 import QtTest, QtWidgets  # noqa: E402
from PyQt5.QtCore import QEvent, QMetaObject, QObject, QThread, Qt, pyqtSignal, pyqtSlot  # noqa: E402

from sim_control import config_store  # noqa: E402
from sim_control.adapters import (  # noqa: E402
    FusionBtCameraAdapter,
    KopinSlmAdapter,
    KoradLedPowerAdapter,
    NIDaqAdapter,
)
from sim_control.main_window import SimMainWindow  # noqa: E402
from sim_control.main_window.helpers import _ConnectWorker  # noqa: E402
from sim_control.models import AppConfig, BackendConfig  # noqa: E402
from sim_control.sim_adapters import SimulatedLedPowerAdapter  # noqa: E402
from sim_control.stage_adapter import Ti2ZStageAdapter  # noqa: E402
from sim_control.z_stability_test_io import ZStabilityTestWriter  # noqa: E402
from tests.sim_main_window_support import wait_for_qt_condition  # noqa: E402

from .main_window_support import patch_main_window_global  # noqa: E402


# 构造时启动的一次性后台线程；引用都清空后才算启动完成。
STARTUP_THREAD_ATTRS = (
    "_legacy_camera_refresh_thread", "_sim_device_refresh_thread", "_main_daq_refresh_thread",
    "_sim_hardware_command_thread", "_sim_camera_apply_thread", "_cam_connect_thread",
    "_slm_connect_thread",
)
# 测试里绝不能构造的真实硬件 adapter。
REAL_ADAPTER_CLASSES = (
    FusionBtCameraAdapter, KopinSlmAdapter, KoradLedPowerAdapter, NIDaqAdapter, Ti2ZStageAdapter,
)
# 心跳日志的队列计数：前 4 个来自 SimMainWindow，后 4 个来自微流控钩子 _system_heartbeat_queues。
HEARTBEAT_QUEUE_KEYS = {
    "daq_test", "sim_device_refresh", "sim_hardware_command", "daq_refresh",
    "legacy_camera", "mcu", "legacy_camera_refresh", "recognition_dropped",
}
ALIGNMENT_RO = "488_1.75_2d_imm_f1"
ACQUISITION_CLOSE_TEXT = "Cancelling acquisition, Return and saving before closing..."
ZSCAN_CLOSE_TEXT = "Cancelling Z test and saving before closing..."
CLOSE_TIMEOUT_TEXT = "后台硬件操作仍在收尾，界面保持响应；原生调用返回后可再次关闭。"
# 闸的后备等待上限：只防测试失败时后台线程永远挂住；正常流程都由测试显式放行。
GATE_FALLBACK_TIMEOUT_S = 30.0
# 关过的窗口留到进程结束：不在测试中途销毁 Qt 对象（子对象里有刚结束的后台线程）。
_KEEP_ALIVE: list = []


def combo_texts(combo):
    return [combo.itemText(index) for index in range(combo.count())]


def _file_bytes(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


class Gate:
    """让后台线程停在某个硬件调用里，直到测试放行。

    没武装时直接放行。武装后经过的线程置位 ``entered`` 并等 ``release``（最多等
    ``GATE_FALLBACK_TIMEOUT_S``）。闸只该挡后台线程：GUI 线程经过时只计数、不阻塞，收尾时断言为 0。
    """

    def __init__(self, name):
        self.name = name
        self.entered = threading.Event()
        self._open = threading.Event()
        self._armed = False
        self.gui_thread_entries = 0

    def arm(self):
        self._open.clear()
        self.entered.clear()
        self._armed = True

    def release(self):
        self._armed = False
        self._open.set()

    def pass_through(self):
        if not self._armed:
            return
        if threading.current_thread() is threading.main_thread():
            self.gui_thread_entries += 1
            return
        self.entered.set()
        self._open.wait(GATE_FALLBACK_TIMEOUT_S)


class FakeSerialPort:
    def __init__(self, name):
        self._name = name

    def portName(self):
        return self._name


class FakeCameraInfo:
    """``mvsdk.CameraEnumerateDevice`` 返回的相机信息替身。"""

    def __init__(self, name):
        self._name = name

    def GetProductName(self):
        return self._name

    def __repr__(self):
        return f"FakeCameraInfo({self._name!r})"


class FakeDiagnostics:
    """``RuntimeDiagnostics`` 替身：记下每次心跳的操作名和队列计数。"""

    def __init__(self, name):
        self.name = name
        self.started = False
        self.stopped = False
        self.beats = []

    def start(self):
        self.started = True

    def stop(self):
        self.stopped = True

    def beat(self, *, operation=None, queues=None):
        self.beats.append((operation, dict(queues or {})))


class FakeMcuWorker(QObject):
    """单片机 worker 替身：信号与真实 ``MCUTriggerThread`` 的 worker 同名同签名。"""

    signal_btn_portConnect = pyqtSignal(object)
    signal_btn_portConnect_MCU_state = pyqtSignal(object)
    signal_sendTriggerforVideoSaving = pyqtSignal()
    signal_sendTriggerforVideoSaving_sCMOS = pyqtSignal()
    signal_close_btn_runScreenCell_single_function = pyqtSignal()
    signal_forDelaySort = pyqtSignal()
    signal_btn_triggerCapture_finish = pyqtSignal()
    signal_capture_pulse_started = pyqtSignal()
    signal_btn_triggerRelease_finish = pyqtSignal()
    signal_btn_triggerFunction_finish = pyqtSignal()
    signal_closeVideoSavingModel = pyqtSignal()
    signal_sCMOS_enterImageProcessor = pyqtSignal()
    signal_sCMOS_BgUpdata_captureTrigger = pyqtSignal()
    signal_shutdown_finished = pyqtSignal()
    signal_setImageProcessingWay_MCUThread = pyqtSignal(int)
    signal_set_auto_processing_way = pyqtSignal(int, int)
    signal_auto_capture_held = pyqtSignal(int, bool, bool)
    signal_auto_run_finished = pyqtSignal(int)
    signal_auto_sort_finished = pyqtSignal(int, bool, bool, str)
    signal_manual_pressure_failed = pyqtSignal(str)

    def __init__(self, harness):
        super().__init__()
        self._harness = harness
        # False 时 slot_shutdown 只记下请求，由测试调 finish_shutdown 模拟串口晚一些才关好。
        self.finish_shutdown_automatically = True
        self.shutdown_requested = threading.Event()
        # 关窗“接受新一轮”开关（真实 worker 的 close_admission）和收到的操作指令，供关窗钩子测试用。
        self.admission_closed = False
        self.close_admission_calls = 0
        self.commands = []
        self.finish_calls = []
        self.auto_sessions = []
        self.auto_admission_advances = []

    def advance_auto_admission(self, session_id):
        self.auto_admission_advances.append(session_id)

    def close_admission(self):
        self.close_admission_calls += 1
        self.admission_closed = True

    @pyqtSlot(object)
    def slot_btn_portConnect(self, parameter):
        self._harness.mcu_port_parameters.append((dict(parameter), threading.get_ident()))
        self.signal_btn_portConnect_MCU_state.emit(1)

    @pyqtSlot()
    def slot_btn_triggerCapture(self):
        self.commands.append("capture")
        self.signal_btn_triggerCapture_finish.emit()

    @pyqtSlot()
    def slot_btn_triggerRelease(self):
        self.commands.append("release")
        self.signal_btn_triggerRelease_finish.emit()

    @pyqtSlot(dict)
    def slot_MCU_updata_receive_parameter(self, parameter):
        self._harness.mcu_parameters.append(dict(parameter))

    @pyqtSlot()
    def slot_btn_rinseChannelCapture(self):
        self.commands.append("rinse_capture")

    @pyqtSlot()
    def slot_btn_rinseChannelSort(self):
        self.commands.append("rinse_sort")

    @pyqtSlot()
    def slot_btn_rinseChannelRelease(self):
        self.commands.append("rinse_release")

    @pyqtSlot()
    def slot_btn_rinseChannel_OFF(self):
        self.commands.append("rinse_off")

    @pyqtSlot(int, int)
    def slot_finish_ROI_processing(self, processing_way, state):
        # Detect accidental restoration of legacy untagged signal wiring.
        self.finish_calls.append((processing_way, state))

    @pyqtSlot(int, int, int)
    def slot_finish_auto_ROI_processing(self, session, processing_way, state):
        self.finish_calls.append((session, processing_way, state))

    @pyqtSlot(int, int)
    def slot_set_auto_session(self, session, mode):
        self.auto_sessions.append((session, mode))
        if mode > 0 and not self.admission_closed:
            self.signal_set_auto_processing_way.emit(session, 0)

    @pyqtSlot(int, int)
    def emit_mode_switch(self, session, mode):
        self.signal_set_auto_processing_way.emit(session, mode)

    @pyqtSlot()
    def slot_shutdown(self):
        self.shutdown_requested.set()
        if self.finish_shutdown_automatically:
            self.signal_shutdown_finished.emit()

    @pyqtSlot()
    def finish_shutdown(self):
        """在 worker 线程里报告串口已关好（真实 worker 关串口后发同一个信号）。"""
        self.signal_shutdown_finished.emit()

    @pyqtSlot()
    def emit_function_trigger(self):
        """在 worker 线程里发 Function 触发信号，和真实单片机收到 Function 帧时一样。"""
        self.signal_sCMOS_enterImageProcessor.emit()


class FakeMcuThread(QThread):
    """``MCUTriggerThread.MCUTriggerThread`` 替身：worker 搬进本线程，收尾完成信号直连 quit。"""

    def __init__(self, harness):
        super().__init__()
        self._harness = harness
        self.worker = FakeMcuWorker(harness)
        self.worker.moveToThread(self)
        self.worker.signal_shutdown_finished.connect(self.quit, Qt.DirectConnection)
        harness.mcu_threads.append(self)

    def stop(self):
        self._harness.mcu_stop_calls += 1
        QMetaObject.invokeMethod(self.worker, "slot_shutdown", Qt.QueuedConnection)


class FakeTriggerBuffer:
    """高速相机录像触发缓冲替身：只记“进入录像模式”开关和触发保存的次数。"""

    def __init__(self):
        self.btn_videoSavingModel_state = False
        self.trigger_event_calls = 0

    def trigger_event(self):
        self.trigger_event_calls += 1


class FakeCameraWorker(QObject):
    signal_sendFastCameraFrameSnapshot = pyqtSignal(object, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.max_gray = []
        # 录像、截图入口会读写这两个（真实高速相机 worker 里同名）。
        self.trigger_buffer = FakeTriggerBuffer()
        self.cameraSnap_state = False

    @pyqtSlot(int)
    def slot_updataFastCamera_maxGray(self, value):
        self.max_gray.append(value)


class FakeVideoSaver(QObject):
    signal_finished_triggerSaveVideo = pyqtSignal(int)

    @pyqtSlot(dict)
    def slot_receive_expeimentData_forVideoNamed(self, experiment_info):
        pass


class FakeImageProcessor(QObject):
    signal_processedROIImage_for_view = pyqtSignal(object)
    signal_finishROIProcessing = pyqtSignal(int, int)
    signal_finish_auto_ROI_processing = pyqtSignal(int, int, int)
    signal_closeMissEventVideoSave = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.dropped_frame_count = 3
        self.parameters = []
        self.ways = []
        self.auto_ways = []
        self._latest_auto_session = -1
        self._mode_lock = threading.Lock()
        self.singleRun = False

    @pyqtSlot(dict)
    def slot_image_processing_parameters(self, parameters):
        self.parameters.append(dict(parameters))

    @pyqtSlot(int)
    def slot_set_image_processing_way(self, processing_way):
        self.ways.append(processing_way)

    @pyqtSlot(int, int)
    def slot_set_auto_processing_way(self, session, processing_way):
        # Direct calls may race with MCU updates. Like the real processor,
        # reject older sessions even if the test clears its signal history.
        with self._mode_lock:
            if session < self._latest_auto_session:
                return
            self._latest_auto_session = session
            self.auto_ways.append((session, processing_way))
            self.ways.append(processing_way)

    @pyqtSlot()
    def slot_forDelaySort(self):
        pass

    @pyqtSlot(object)
    def slot_updateBackgroundFrame(self, frame):
        pass


class FakeFastCamera(QObject):
    """``FastCameraThread.FastCameraThread`` 门面替身：``stop`` 后由后台线程发 ``signal_finished``。"""

    signal_finished = pyqtSignal()

    def __init__(self, harness, camera_para):
        super().__init__()
        self._harness = harness
        self.camera_para = dict(camera_para)
        self.camera_worker = FakeCameraWorker(self)
        self.video_saver = FakeVideoSaver(self)
        self.image_processor = FakeImageProcessor(self)
        self.running = False
        self.stop_requested = False
        # False 时 stop 只记下请求，由测试调 finish 模拟相机晚一些才收尾。
        self.auto_finish_on_stop = True
        harness.cameras.append(self)

    def start(self):
        self._harness.camera_events.append("start")
        self.running = True

    def isRunning(self):
        return self.running

    def stop(self):
        self.stop_requested = True
        self._harness.camera_events.append("stop")
        if self.auto_finish_on_stop:
            self.finish()

    def finish(self):
        def _finish():
            self.running = False
            self.signal_finished.emit()

        threading.Thread(target=_finish, name="fake-fast-camera-finish", daemon=True).start()


class CloseProbe(QObject):
    """窗口的事件过滤器：每个 Close 事件和关窗成功后的 Hide 事件各记一份状态快照，不拦截事件。"""

    def __init__(self, snapshot):
        super().__init__()
        self._snapshot = snapshot
        self.close_snapshots = []
        self.hide_snapshots = []

    def _take(self):
        try:
            return self._snapshot()
        except Exception as exc:  # 事件过滤器里抛异常会让 PyQt 直接终止进程
            return f"snapshot failed: {exc!r}"

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Close:
            self.close_snapshots.append(self._take())
        elif event.type() == QEvent.Hide:
            self.hide_snapshots.append(self._take())
        return False


class Harness:
    """一个测试用的环境：替身、补丁、临时目录和要关掉的窗口。"""

    def __init__(self, legacy_main, tmp_path):
        self.main = legacy_main
        self.tmp_path = tmp_path
        self.control_dir = tmp_path / "control_wangbo"
        self.control_dir.mkdir()
        self.last_configuration = self.control_dir / "lastConfiguration.json"
        # 测试自己放进去的 lastConfiguration.json 的内容（没放就是 None）：收尾时它必须原样不变。
        self.last_configuration_seed = None
        self.base_config = AppConfig(
            backend=BackendConfig(simulation_mode=True),
            config_path=str(tmp_path / "sim_control_config.json"),
        )
        self.ports = ["COM7", "COM9"]
        self.camera_names = ["MV-FAKE-A", "MV-FAKE-B"]
        self.enum_gate = Gate("高速相机枚举")
        self.gates = [self.enum_gate]
        self.enumeration_threads = []
        self.mcu_threads = []
        self.mcu_port_parameters = []
        self.mcu_parameters = []
        self.mcu_stop_calls = 0
        self.cameras = []
        self.camera_events = []
        self.diagnostics = []
        self.forbidden_adapters = []
        self.windows = []
        self.probes = []
        self.stack = contextlib.ExitStack()
        try:
            self._install_patches()
        except BaseException:
            self.stack.close()
            raise

    def _install_patches(self):
        stack = self.stack
        # 与系统入口一样先设好进程级默认配置路径（入口用 set_default_config_path）：
        # 配置克隆（如 SIM 设备刷新时的 apply_real_hardware_preference）回落到的路径也在临时目录里。
        stack.enter_context(mock.patch.object(
            config_store, "_default_config_path_override", Path(self.base_config.config_path),
        ))
        # ROI 记录目录按 main.py 的 __file__ 定位：指到临时目录（窗口不再读写 lastConfiguration.json，
        # 测试里放在这个目录下的同名文件用来确认这一点）。
        stack.enter_context(mock.patch.object(self.main, "__file__", str(self.control_dir / "main.py")))
        stack.enter_context(patch_main_window_global(
            "load_app_config", side_effect=lambda *args, **kwargs: copy.deepcopy(self.base_config),
        ))
        self.save_app_config = stack.enter_context(patch_main_window_global("save_app_config"))
        stack.enter_context(patch_main_window_global("RuntimeDiagnostics", self._make_diagnostics))
        stack.enter_context(patch_main_window_global(
            "QSerialPortInfo", types.SimpleNamespace(availablePorts=self._available_ports),
        ))
        stack.enter_context(patch_main_window_global(
            "mvsdk", types.SimpleNamespace(CameraEnumerateDevice=self._enumerate_cameras),
        ))
        stack.enter_context(patch_main_window_global(
            "MCUTriggerThread", types.SimpleNamespace(MCUTriggerThread=lambda: FakeMcuThread(self)),
        ))
        stack.enter_context(patch_main_window_global(
            "FastCameraThread",
            types.SimpleNamespace(FastCameraThread=lambda camera_para: FakeFastCamera(self, camera_para)),
        ))
        self.dialogs = {
            name: stack.enter_context(mock.patch.object(QtWidgets.QMessageBox, name))
            for name in ("information", "warning", "critical", "question")
        }
        for adapter_class in REAL_ADAPTER_CLASSES:
            stack.enter_context(mock.patch.object(
                adapter_class, "__init__", self._forbidden_init(adapter_class.__name__),
            ))

    def _forbidden_init(self, name):
        harness = self

        def __init__(adapter, *args, **kwargs):
            harness.forbidden_adapters.append(name)
            raise AssertionError(f"测试里不能构造真实硬件 adapter：{name}")

        return __init__

    def _make_diagnostics(self, name, *args, **kwargs):
        diagnostics = FakeDiagnostics(name)
        self.diagnostics.append(diagnostics)
        return diagnostics

    def _available_ports(self):
        return [FakeSerialPort(name) for name in self.ports]

    def _enumerate_cameras(self):
        self.enum_gate.pass_through()
        self.enumeration_threads.append(threading.get_ident())
        return [FakeCameraInfo(name) for name in self.camera_names]

    def new_gate(self, name):
        gate = Gate(name)
        self.gates.append(gate)
        return gate

    def build_window(self):
        """构造真实的微流控主窗口并显示，等构造时启动的后台线程都结束。"""
        window = self.main.MainWindow()
        self.windows.append(window)
        _KEEP_ALIVE.append(window)
        window.resize(1440, 900)
        window.show()
        assert window.sim_app_config.backend.simulation_mode
        assert wait_for_qt_condition(
            lambda: all(getattr(window, attr, None) is None for attr in STARTUP_THREAD_ATTRS), 8,
        ), "主窗口构造时启动的后台线程没有按时结束"
        return window

    def watch_close(self, window, snapshot):
        probe = CloseProbe(snapshot)
        window.installEventFilter(probe)
        self.probes.append(probe)
        return probe

    def record_controller_shutdown(self, window, snapshot):
        """记下关窗流程每次请求 SIM controller 收尾时的状态快照（照常调用原方法）。

        关窗只有越过前面所有“还要等”的检查，才会走到请求 controller 收尾这一步。
        """
        controller = window.sim_acquisition_controller
        original_shutdown = controller.shutdown
        snapshots = []

        def recording_shutdown(*args, **kwargs):
            snapshots.append(snapshot())
            return original_shutdown(*args, **kwargs)

        self.stack.enter_context(mock.patch.object(controller, "shutdown", recording_shutdown))
        return snapshots

    def connect_mcu_and_camera(self, window):
        """点 Connect：单片机线程打开串口并报告状态 1 后，GUI 接着连上高速相机。"""
        window.ui.btn_portConnect.click()
        assert wait_for_qt_condition(lambda: self.camera_events == ["start"], 5), (
            "单片机连上后高速相机没有启动"
        )
        mcu = window.MCUTriggerThread
        camera = window.FastCameraThread
        assert isinstance(mcu, FakeMcuThread) and mcu.isRunning()
        assert isinstance(camera, FakeFastCamera) and camera.isRunning()
        return mcu, camera

    def teardown(self):
        problems = []
        try:
            for gate in self.gates:
                gate.release()
            for thread in self.mcu_threads:
                thread.worker.finish_shutdown_automatically = True
                with contextlib.suppress(RuntimeError):
                    if thread.worker.shutdown_requested.is_set() and thread.isRunning():
                        QMetaObject.invokeMethod(thread.worker, "finish_shutdown", Qt.QueuedConnection)
            for camera in self.cameras:
                camera.auto_finish_on_stop = True
                if camera.stop_requested and camera.running:
                    camera.finish()
            for window in self.windows:
                # 测试失败时关窗可能已超过 5 s 上限而停止重试：照超时提示再关一次。
                for _attempt in range(2):
                    if not window.isVisible():
                        break
                    window.close()
                    wait_for_qt_condition(lambda window=window: not window.isVisible(), 10)
                if window.isVisible():
                    problems.append("测试结束时主窗口没能关掉")
        finally:
            self.stack.close()
        if self.forbidden_adapters:
            problems.append(f"构造过真实硬件 adapter：{self.forbidden_adapters}")
        # SIM 配置的每次保存都落在临时目录里的那份配置上。
        for call in self.save_app_config.call_args_list:
            target = call.args[1] if len(call.args) > 1 else call.kwargs.get("path")
            if target is None or Path(target) != Path(self.base_config.config_path):
                problems.append(f"SIM 配置保存到了临时目录以外：{target!r}")
        for gate in self.gates:
            if gate.gui_thread_entries:
                problems.append(f"GUI 线程走进了闸「{gate.name}」{gate.gui_thread_entries} 次")
        if _file_bytes(self.last_configuration) != self.last_configuration_seed:
            problems.append(f"窗口读写了 {self.last_configuration}（内容变了）")
        assert not problems, "\n".join(problems)


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def legacy_main(monkeypatch):
    # control_wangbo 目录已由 tests/microfluidics/__init__.py 放进 sys.path；
    # main.py 顶部会 import 单片机、高速相机模块，没加载过时换成空模块（测试里再换成替身）。
    for name in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    return importlib.import_module("control_wangbo.main")


@pytest.fixture
def harness(app, legacy_main, tmp_path, tmp_path_factory, monkeypatch):
    from PyQt5.QtCore import QSettings

    environment = Harness(legacy_main, tmp_path)
    environment.smc_settings = QSettings(str(tmp_path_factory.mktemp("smc_settings") / "hardware.ini"), QSettings.IniFormat)
    # Old connection tests represent an operator who already selected COM7.
    environment.smc_settings.setValue(legacy_main._SMC_PORT_SETTING, "COM7")
    monkeypatch.setattr(legacy_main, "_smc_port_preferences", lambda: environment.smc_settings)
    try:
        yield environment
    finally:
        environment.teardown()


# ---- 1. 系统参数 ----

def set_parameter_values(window, values):
    ui = window.ui
    ui.spb_triggerCapture_time.setValue(values["spb_triggerCapture_time"])
    ui.spb_threshold_Bi.setValue(values["spb_threshold_Bi"])
    ui.spb_cellFlowThroughROI_X.setValue(values["spb_releaseROI_X"])
    ui.spb_minArea.setValue(values["spb_minArea"])


def read_parameter_values(window):
    """按参数表的键名读回界面值（``spb_releaseROI_X`` 对应控件 ``spb_cellFlowThroughROI_X``）。"""
    ui = window.ui
    return {
        "spb_triggerCapture_time": ui.spb_triggerCapture_time.value(),
        "spb_threshold_Bi": ui.spb_threshold_Bi.value(),
        "spb_releaseROI_X": ui.spb_cellFlowThroughROI_X.value(),
        "spb_minArea": ui.spb_minArea.value(),
    }


def test_system_settings_round_trip_restores_microfluidics_values_without_touching_files(harness):
    """场景 1：微流控参数经系统参数钩子往返：收集 → 检查 → 改值 → 应用后，界面回到收集时的值。

    窗口不读写 ``lastConfiguration.json``：构造前放进去的同名文件（内容不是合法 JSON）原样不变，
    没有弹错误框；``system_settings`` 之外的 SIM 值（曝光、保存路径）不受应用影响。
    """
    harness.last_configuration_seed = b"{ this is not json"
    harness.last_configuration.write_bytes(harness.last_configuration_seed)
    window = harness.build_window()
    harness.dialogs["critical"].assert_not_called()
    saved_values = {
        "spb_triggerCapture_time": 12.0,
        "spb_threshold_Bi": 321,
        "spb_releaseROI_X": 40,
        "spb_minArea": 77,
    }
    set_parameter_values(window, saved_values)
    assert read_parameter_values(window) == saved_values
    collected = window._collect_system_settings()
    for key, value in saved_values.items():
        assert collected[key] == value, key
    parsed, errors = window._validate_system_settings(collected)
    assert errors == []

    changed_values = {
        "spb_triggerCapture_time": 37.0,
        "spb_threshold_Bi": 654,
        "spb_releaseROI_X": 80,
        "spb_minArea": 133,
    }
    set_parameter_values(window, changed_values)
    assert read_parameter_values(window) == changed_values
    exposure_us = window.sim_app_config.camera.exposure_us
    save_folder = window.ui.edit_main_savePath_folder.text()

    window._apply_system_settings(parsed)
    assert read_parameter_values(window) == saved_values
    assert window._collect_system_settings() == collected
    assert window.sim_app_config.camera.exposure_us == exposure_us
    assert window.ui.edit_main_savePath_folder.text() == save_folder
    harness.dialogs["critical"].assert_not_called()
    harness.dialogs["warning"].assert_not_called()


def test_close_does_not_write_last_configuration(harness):
    """场景 1（关窗那一半）：关窗不再写 ``lastConfiguration.json``（旧版关窗时自动保存到这个文件）。"""
    window = harness.build_window()
    set_parameter_values(window, {
        "spb_triggerCapture_time": 21.0, "spb_threshold_Bi": 432, "spb_releaseROI_X": 64, "spb_minArea": 99,
    })
    window.close()
    assert wait_for_qt_condition(lambda: not window.isVisible(), 8), "窗口没有关掉"
    assert not harness.last_configuration.exists()
    harness.dialogs["critical"].assert_not_called()


# ---- 2. 单片机 Function 触发 SIM 正式采集 ----

def test_mcu_function_trigger_slot_requests_one_sim_formal_acquisition(harness):
    """场景 2：微流控槽 ``slot_sCMOS_Updata_functionTrigger`` 以 ``mcu_function_trigger`` 请求一次 SIM 正式采集。"""
    window = harness.build_window()
    with mock.patch.object(SimMainWindow, "trigger_sim_formal_acquisition", autospec=True) as trigger:
        window.slot_sCMOS_Updata_functionTrigger()
    trigger.assert_called_once_with(window, "mcu_function_trigger")


def test_mcu_worker_function_signal_requests_sim_acquisition_on_gui_thread(harness):
    """场景 2（信号路径）：单片机 worker 线程发出 Function 触发信号，GUI 线程里请求一次 SIM 正式采集。

    连接时串口号取自下拉框（上次保存的 COM7），在单片机线程里打开；
    状态 1 回到 GUI 后用枚举出的第一台高速相机建相机线程。
    """
    window = harness.build_window()
    assert combo_texts(window.ui.cmb_singleChip) == ["COM7", "COM9"]
    mcu, camera = harness.connect_mcu_and_camera(window)
    (parameter, port_thread), = harness.mcu_port_parameters
    assert parameter["comPort"] == "COM7"
    assert port_thread != threading.main_thread().ident
    assert camera.camera_para["camera_info"].GetProductName() == "MV-FAKE-A"
    assert not window.ui.btn_refresh.isEnabled()

    calls = []

    def record(owner, trigger_source="manual", raw_only=False):
        calls.append((owner, trigger_source, threading.current_thread() is threading.main_thread()))

    with mock.patch.object(
        SimMainWindow, "trigger_sim_formal_acquisition", autospec=True, side_effect=record,
    ) as trigger:
        QMetaObject.invokeMethod(mcu.worker, "emit_function_trigger", Qt.QueuedConnection)
        assert wait_for_qt_condition(lambda: trigger.call_count >= 1, 5), "单片机的 Function 信号没有到达 SIM 采集入口"
        QtTest.QTest.qWait(100)
    assert calls == [(window, "mcu_function_trigger", True)]
    trigger.assert_called_once_with(window, "mcu_function_trigger")


# ---- 3. 设备刷新 ----

def test_legacy_camera_refresh_runs_in_background_while_sim_camera_refresh_still_works(harness):
    """场景 3：Refresh 在后台枚举串口和高速相机；枚举挡住时 GUI 和 SIM 相机刷新照常可用。

    枚举中：按钮禁用、相机下拉框已清空、再次请求不叠加；心跳报告 ``legacy_camera_refresh``，
    队列里同时有 SIM 的 4 项和微流控的 4 项。完成后：下拉框填上新结果、三个引用清空、按钮恢复，
    心跳回到 idle。
    """
    window = harness.build_window()
    ui = window.ui
    beats = window.runtime_diagnostics.beats
    harness.ports = ["COM3"]
    harness.enum_gate.arm()
    ui.btn_refresh.click()
    assert harness.enum_gate.entered.wait(5), "Refresh 没有在后台开始枚举"
    thread = window._legacy_camera_refresh_thread
    assert thread is not None and thread.isRunning()
    assert isinstance(window._legacy_camera_refresh_worker, _ConnectWorker)
    assert not ui.btn_refresh.isEnabled()
    assert ui.cmb_fastCamera.count() == 0
    window.btn_refresh_camera_function()
    assert window._legacy_camera_refresh_thread is thread

    first_beat = len(beats)
    assert wait_for_qt_condition(lambda: len(beats) > first_beat, 3), "枚举进行中没有心跳"
    operation, queues = beats[-1]
    assert operation == "legacy_camera_refresh"
    assert set(queues) == HEARTBEAT_QUEUE_KEYS
    assert queues["legacy_camera_refresh"] == 1
    assert (queues["legacy_camera"], queues["mcu"], queues["recognition_dropped"]) == (0, 0, 0)

    ui.cmb_sCMOS_camera.clear()
    window.sim_available_cameras = []
    assert ui.btn_sCMOS_refresh.isEnabled()
    ui.btn_sCMOS_refresh.click()
    sim_cameras = combo_texts(ui.cmb_sCMOS_camera)
    assert sim_cameras
    assert sim_cameras == [
        str(device.get("display", f"Camera {index}")) for index, device in enumerate(window.sim_available_cameras)
    ]
    assert window._legacy_camera_refresh_thread is thread
    assert ui.cmb_fastCamera.count() == 0

    harness.enum_gate.release()
    assert wait_for_qt_condition(lambda: window._legacy_camera_refresh_thread is None, 5), "枚举完成后引用没有清空"
    assert combo_texts(ui.cmb_fastCamera) == ["MV-FAKE-A", "MV-FAKE-B"]
    assert combo_texts(ui.cmb_singleChip) == ["COM3"]
    assert [info.GetProductName() for info in window.cameraList] == ["MV-FAKE-A", "MV-FAKE-B"]
    assert window._legacy_camera_refresh_worker is None
    assert window._legacy_camera_refresh_bridge is None
    assert ui.btn_refresh.isEnabled()
    assert harness.enumeration_threads
    assert threading.main_thread().ident not in harness.enumeration_threads

    idle_beat = len(beats)
    assert wait_for_qt_condition(lambda: len(beats) > idle_beat, 3), "枚举完成后没有心跳"
    operation, queues = beats[-1]
    assert operation == "idle"
    assert queues["legacy_camera_refresh"] == 0
    harness.dialogs["warning"].assert_not_called()


# ---- 4. ROI 导出 ----

def make_roi_record(number):
    """与 ``slot_display_processed_ROI_image`` 记的字段相同的一条 ROI 记录。"""
    return {
        "ID": number,
        "roi_x": 10 * number,
        "roi_y": 20,
        "roi_w": 30,
        "roi_h": 40,
        "total_number": number,
        "miss_number": 0,
        "algorithm_time_μs": 100 + number,
        "interval_time_μs": 200 + number,
        "cell_area": 120 + number,
        "cell_cX": 15,
        "cell_cY": 16,
        "timestamp": f"10:00:0{number}:00{number}",
        "processing_way": 2,
        "Lenth(bottom)": 50 + number,
    }


def test_roi_export_writes_csv_before_removing_exported_records_and_reports(harness):
    """场景 4：CSV 写盘线程忙时导出只排队；写完后才扣掉已写的 3 条、更新计数并提示。

    导出开始后才到的第 4 条记录不在 CSV 里，也不会被扣掉。
    """
    window = harness.build_window()
    records = [make_roi_record(number) for number in (1, 2, 3)]
    late_record = make_roi_record(4)
    with window.lock:
        window.roi_data_queue.extend(records)
    window.ui.spb_roiDataNumber.setValue(3)
    information = harness.dialogs["information"]
    information.reset_mock()

    writer_busy = threading.Event()
    window._roi_export_executor.submit(writer_busy.wait, 10)
    try:
        assert window.ui.btn_exportROIData.isEnabled()
        window.ui.btn_exportROIData.click()
        with window.lock:
            window.roi_data_queue.append(late_record)
        QtTest.QTest.qWait(100)
        assert len(window.roi_data_queue) == 4
        assert window.ui.spb_roiDataNumber.value() == 3
        assert not list(window.output_dir.glob("ROI_recordData_*.csv"))
        information.assert_not_called()
    finally:
        writer_busy.set()

    assert wait_for_qt_condition(lambda: information.call_count >= 1, 5), "导出完成后没有提示"
    information.assert_called_once()
    owner, title, text = information.call_args.args
    assert owner is window
    assert title == "导出成功"
    prefix = "数据已保存至:\n"
    assert text.startswith(prefix)
    path = Path(text[len(prefix):])
    assert path.parent == window.output_dir
    assert harness.control_dir in path.parents
    assert path.name.startswith("ROI_recordData_") and path.suffix == ".csv"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert rows == [{key: str(value) for key, value in record.items()} for record in records]
    assert list(window.roi_data_queue) == [late_record]
    assert window.ui.spb_roiDataNumber.value() == 1
    harness.dialogs["warning"].assert_not_called()


# ---- 5. 关窗 ----

def test_close_waits_for_mcu_and_fast_camera_workers(harness):
    """场景 5a：单片机和高速相机 worker 都还没结束时关窗被推迟，两边的完成信号都到了才关。"""
    window = harness.build_window()
    mcu, camera = harness.connect_mcu_and_camera(window)
    beats = window.runtime_diagnostics.beats
    connected_beat = len(beats)
    assert wait_for_qt_condition(lambda: len(beats) > connected_beat, 3), "连上设备后没有心跳"
    _operation, queues = beats[-1]
    assert (queues["mcu"], queues["legacy_camera"], queues["recognition_dropped"]) == (1, 1, 3)

    mcu.worker.finish_shutdown_automatically = False
    camera.auto_finish_on_stop = False
    workers_released = lambda: (window.MCUTriggerThread is None, window.FastCameraThread is None)  # noqa: E731
    probe = harness.watch_close(window, workers_released)
    controller_shutdowns = harness.record_controller_shutdown(window, workers_released)
    started = time.monotonic()
    assert window.close() is False
    assert wait_for_qt_condition(lambda: window._close_legacy_cleanup_pending, 5), "关窗没有进入等 worker 收尾的状态"
    assert mcu.worker.shutdown_requested.wait(2)
    assert harness.mcu_stop_calls == 1
    assert harness.camera_events == ["start", "stop"]
    assert window._mcu_stop_pending is mcu
    assert window._legacy_camera_stop_pending is camera
    assert not window.legacy_display_timer.isActive()
    assert window.isVisible()
    assert controller_shutdowns == []

    QMetaObject.invokeMethod(mcu.worker, "finish_shutdown", Qt.QueuedConnection)
    assert wait_for_qt_condition(lambda: window.MCUTriggerThread is None, 5), "单片机收尾完成后引用没有释放"
    assert window._mcu_stop_pending is None
    QtTest.QTest.qWait(300)
    assert window.isVisible()
    assert window._close_legacy_cleanup_pending
    assert window.FastCameraThread is camera
    assert (True, False) in probe.close_snapshots
    assert controller_shutdowns == []

    camera.finish()
    assert wait_for_qt_condition(lambda: not window.isVisible(), 5), "两个 worker 都结束后窗口没有关"
    assert time.monotonic() - started < window._close_retry_timeout_s
    assert window.FastCameraThread is None
    assert window._legacy_camera_stop_pending is None
    assert not window._close_legacy_cleanup_pending
    assert probe.close_snapshots[0] == (False, False)
    assert probe.hide_snapshots == [(True, True)]
    # SIM controller 的收尾请求在两个 worker 都结束之后才发出。
    assert controller_shutdowns and set(controller_shutdowns) == {(True, True)}
    # 两个 worker 只各被请求停止一次（关窗重试不重复下发停止）。
    assert harness.mcu_stop_calls == 1
    assert harness.camera_events == ["start", "stop"]
    # 接受关闭前走完了 SIM 和微流控的最后清理。
    with pytest.raises(RuntimeError):
        window._roi_export_executor.submit(lambda: None)
    assert not window.runtime_heartbeat_timer.isActive()
    assert window.runtime_diagnostics.stopped
    assert not harness.last_configuration.exists()


def test_close_waits_for_enumeration_gui_callback_after_thread_stopped(harness):
    """场景 5b：枚举线程已结束、GUI 完成回调还没处理时先推迟关窗；回调清掉引用后才关。"""
    window = harness.build_window()
    # 先让 LED 收尾完成：第一次关窗要等的只剩枚举这一项（否则关窗先被 LED 关灯推迟）。
    led = window.led_power_controller
    led.shutdown()
    assert wait_for_qt_condition(lambda: led.is_shutdown, 5), "LED 收尾没有完成"
    harness.enum_gate.arm()
    window.btn_refresh_camera_function()
    thread = window._legacy_camera_refresh_thread
    assert thread is not None
    assert harness.enum_gate.entered.wait(5), "枚举没有在后台开始"
    harness.enum_gate.release()
    assert thread.wait(5000)
    # 线程已经结束，但完成回调还排在 GUI 事件队列里：引用还在、下拉框还没填。
    assert thread.isFinished()
    assert window._legacy_camera_refresh_thread is thread
    assert window.ui.cmb_fastCamera.count() == 0

    callback_done = lambda: window._legacy_camera_refresh_thread is None  # noqa: E731
    probe = harness.watch_close(window, callback_done)
    controller_shutdowns = harness.record_controller_shutdown(window, callback_done)
    assert window.close() is False
    assert window.isVisible()
    assert window._legacy_camera_refresh_thread is thread
    assert window._close_retry_started_at is not None
    # 关窗停在等枚举这一步：还没去关 SIM controller。
    assert controller_shutdowns == []
    assert not window._sim_controller_close_pending

    assert wait_for_qt_condition(lambda: not window.isVisible(), 5), "完成回调处理后窗口没有关"
    assert window._legacy_camera_refresh_thread is None
    assert window._legacy_camera_refresh_bridge is None
    assert combo_texts(window.ui.cmb_fastCamera) == ["MV-FAKE-A", "MV-FAKE-B"]
    assert probe.close_snapshots[0] is False
    assert probe.close_snapshots[-1] is True
    assert probe.hide_snapshots == [True]
    # SIM controller 的收尾请求在枚举回调清掉引用之后才发出。
    assert controller_shutdowns and set(controller_shutdowns) == {True}


@pytest.mark.parametrize("first_done", ["acquisition", "led"], ids=["acquisition_first", "led_first"])
def test_close_waits_for_led_off_and_acquisition_cancel(harness, first_done):
    """场景 5c：关窗同时开始 LED 关灯和采集取消；先完成的一边完成后窗口仍开着，两边都完成才关。"""
    led_gate = harness.new_gate("LED 关灯")
    led_outputs = []
    original_set_output = SimulatedLedPowerAdapter.set_output

    def gated_set_output(adapter, enabled, cancel_event=None):
        if enabled is False:
            led_gate.pass_through()
        result = original_set_output(adapter, enabled, cancel_event)
        led_outputs.append((enabled, result))
        return result

    harness.stack.enter_context(mock.patch.object(SimulatedLedPowerAdapter, "set_output", gated_set_output))
    window = harness.build_window()
    led = window.led_power_controller
    window.ui.btn_led_connect.click()
    assert wait_for_qt_condition(lambda: led.is_connected and not led.busy, 5), "LED 电源没有连上"
    assert led.output_on is False

    # 一次进行中的采集：controller 登记了 stop_event，GUI 也处于采集中。
    controller = window.sim_acquisition_controller
    task_id = "hooks-close-task"
    stop_event = threading.Event()
    controller._active_stop_events[task_id] = stop_event
    controller._current_stop_event = stop_event
    window.sim_acquisition_in_progress = True
    assert controller.is_busy

    led_gate.arm()
    probe = harness.watch_close(window, lambda: (led.is_shutdown, controller.is_busy))
    assert window.close() is False
    assert led.is_closing
    assert window._led_close_pending
    assert not window.ui.btn_led_connect.isEnabled()
    assert not window.ui.btn_led_power.isEnabled()
    assert stop_event.is_set()
    assert window._sim_formal_close_pending
    assert window.ui.lbl_main_zscan_status.text() == ACQUISITION_CLOSE_TEXT
    assert led_gate.entered.wait(5), "关窗没有开始关 LED"
    assert window.isVisible()

    def finish_acquisition():
        controller._worker.signal_acquisition_cancelled.emit(task_id, "cancelled by close")
        assert wait_for_qt_condition(lambda: not controller.is_busy, 2)

    def finish_led():
        led_gate.release()
        assert wait_for_qt_condition(lambda: led.is_shutdown, 5), "LED 关灯完成后没有进入已关闭状态"

    first, second = (finish_acquisition, finish_led) if first_done == "acquisition" else (finish_led, finish_acquisition)
    first()
    QtTest.QTest.qWait(300)
    assert window.isVisible()
    second()
    assert wait_for_qt_condition(lambda: not window.isVisible(), 5), "LED 和采集都完成后窗口没有关"

    assert led.is_shutdown
    assert led.output_on is False
    assert not led.is_connected
    # 最后一条输出命令是关，且回读为关。
    assert led_outputs[-1] == (False, False)
    assert not controller.is_busy
    assert not window.sim_acquisition_in_progress
    assert not window._sim_formal_close_pending
    assert probe.hide_snapshots == [(True, False)]


def test_close_waits_for_z_test_return_and_report(harness):
    """场景 5d：Z 位置测试进行中关窗，先取消、Return 回到起点、写完报告，然后才断开 Z 台并关窗。"""
    order = []
    writers = []
    step_gate = harness.new_gate("Z 测试步记录")
    finish_gate = harness.new_gate("Z 测试报告收尾")

    class GatedZWriter(ZStabilityTestWriter):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            writers.append(self)

        def submit_record(self, record):
            super().submit_record(record)
            kind = record.get("record_kind")
            order.append(f"submit_{kind}")
            if kind == "step":
                step_gate.pass_through()

        def finish(self, result):
            order.append("finish_started")
            finish_gate.pass_through()
            manifest = super().finish(result)
            order.append("finish_done")
            return manifest

    capture_root = harness.tmp_path / "test_captures"
    harness.stack.enter_context(patch_main_window_global("TEST_CAPTURE_ROOT", capture_root))
    harness.stack.enter_context(patch_main_window_global("ZStabilityTestWriter", GatedZWriter))
    window = harness.build_window()
    stage = window.sim_acquisition_controller.stage_adapter
    anchor = stage.get_position_um()
    original_disconnect = stage.disconnect

    def recording_disconnect(*args, **kwargs):
        order.append("stage_disconnect")
        return original_disconnect(*args, **kwargs)

    harness.stack.enter_context(mock.patch.object(stage, "disconnect", recording_disconnect))

    step_gate.arm()
    finish_gate.arm()
    window.ui.btn_main_zscan_run.click()
    assert step_gate.entered.wait(10), "Z 位置测试没有走到第一步"
    stop_event = window._zscan_move_stop_event
    assert window._zscan_move_thread is not None and stop_event is not None
    probe = harness.watch_close(window, lambda: (list(order), window._zscan_move_thread is None))
    assert window.close() is False
    assert stop_event.is_set()
    assert window._zscan_close_pending
    assert window.ui.lbl_main_zscan_status.text() == ZSCAN_CLOSE_TEXT
    assert not window.ui.btn_main_zscan_run.isEnabled()
    assert window.isVisible()

    step_gate.release()
    assert finish_gate.entered.wait(10), "取消后没有走到报告收尾"
    # 取消后先 Return（记一条 return 记录）并结束测试会话，才开始收尾报告。
    assert order == ["submit_step", "submit_return", "finish_started"]
    assert not stage.position_session_active
    assert stage.get_position_um() == anchor
    writer, = writers
    assert writer.check_health()["writer_finished"] is False
    QtTest.QTest.qWait(200)
    assert window.isVisible()

    finish_gate.release()
    assert wait_for_qt_condition(lambda: not window.isVisible(), 30), "报告写完后窗口没有关"
    assert order == ["submit_step", "submit_return", "finish_started", "finish_done", "stage_disconnect"]
    result = window._zscan_last_test_result
    assert result["status"] == "cancelled"
    outcome = result["return_outcome"]
    assert outcome["requested"] and outcome["attempted"] and outcome["succeeded"]
    assert outcome["final_z_um"] == anchor
    report = result["report"]
    assert report["save_status"] == "saved"
    assert report["writer_finished"] is True
    assert capture_root in Path(report["output_dir"]).parents
    assert report["files"]
    assert all(Path(name).is_file() for name in report["files"])
    status_text = window.ui.lbl_main_zscan_status.text()
    assert status_text.startswith("cancelled;") and status_text.endswith("; saved")
    assert probe.close_snapshots[0] == (["submit_step"], False)
    assert probe.hide_snapshots == [(order, True)]


@pytest.mark.parametrize(
    "phase", ["laser_on", "activation_in_flight", "native_returned_before_close"],
)
def test_late_laser_off_after_close_timeout_still_closes_window(harness, phase):
    """场景 5e：无相机调光出光时关窗，关光命令迟迟不返回；超过 5 s 上限后窗口保持响应、不再自己重试，
    迟到的关光完成后仍执行关光后续并关窗。

    三种时机：激光已开后关窗（关光命令卡住）；开光命令还在原生调用里（关窗请求取消，命令返回后关光）；
    开光的原生调用已返回但 GUI 完成回调还没处理时关窗（回调里补发关光命令，关光卡住）。
    """
    window = harness.build_window()
    controller = window.sim_acquisition_controller
    daq = controller.daq_adapter
    combo = window.ui.cmb_SLM_immediateRO
    window.ui.btn_SLM_connection.click()
    assert wait_for_qt_condition(
        lambda: window.sim_slm_connected and window._slm_connect_thread is None, 8,
    ), "仿真 SLM 没有连上"
    index = combo.findText(ALIGNMENT_RO)
    assert index > 0
    assert combo.isEnabled()

    laser_events = []
    low_gate = harness.new_gate("DAQ 关光")
    line_gate = harness.new_gate("DAQ 开光")
    original_set_all_low = daq.set_all_low
    original_set_line = daq.set_line

    def gated_set_all_low(device_name):
        low_gate.pass_through()
        result = original_set_all_low(device_name)
        laser_events.append("laser_off" if laser_events else "preflight_low")
        return result

    def gated_set_line(device_name, line_index, high):
        line_gate.pass_through()
        result = original_set_line(device_name, line_index, high)
        laser_events.append("laser_on" if high else "line_low")
        return result

    harness.stack.enter_context(mock.patch.object(daq, "set_all_low", gated_set_all_low))
    harness.stack.enter_context(mock.patch.object(daq, "set_line", gated_set_line))

    if phase == "activation_in_flight":
        line_gate.arm()
    # 切到非仿真后端和选图放在同一个同步步骤里：之后窗口一直处于“调光已占用”或“关窗中”，
    # ensure_sim_runtime 不会按新后端重建 controller（重建会构造真实 adapter）。
    window.sim_app_config.backend = dataclasses.replace(window.sim_app_config.backend, simulation_mode=False)
    combo.setCurrentIndex(index)
    combo.activated.emit(index)
    command_thread = window._sim_hardware_command_thread
    assert command_thread is not None
    assert window._sim_alignment_engaged()

    if phase == "laser_on":
        assert wait_for_qt_condition(lambda: window._sim_hardware_command_thread is None, 5), "开光命令没有完成"
        assert controller.is_immediate_live_engaged
        assert laser_events == ["preflight_low", "laser_on"]
        low_gate.arm()
    elif phase == "activation_in_flight":
        assert line_gate.entered.wait(5), "开光命令没有走到 DAQ"
        assert laser_events == ["preflight_low"]
    else:
        assert command_thread.wait(5000)
        assert controller.is_immediate_live_engaged
        assert laser_events == ["preflight_low", "laser_on"]
        low_gate.arm()

    set_all_low_before = daq.set_all_low_calls
    probe = harness.watch_close(
        window, lambda: (controller.is_immediate_live_engaged, window._sim_alignment_engaged()),
    )
    started = time.monotonic()
    assert window.close() is False
    if phase == "native_returned_before_close":
        assert window._sim_hardware_command_thread is command_thread
    if phase != "activation_in_flight":
        assert wait_for_qt_condition(low_gate.entered.is_set, 5), "关窗没有发出关光命令"

    assert wait_for_qt_condition(lambda: window._close_retry_timeout_reported, 8), "关窗重试没有在上限处停下"
    assert time.monotonic() - started >= window._close_retry_timeout_s - 0.1
    assert window.isVisible()
    assert window.ui.lbl_main_zscan_status.text() == CLOSE_TIMEOUT_TEXT
    assert controller.is_immediate_live_engaged
    assert window._sim_alignment_engaged()
    close_events = len(probe.close_snapshots)
    QtTest.QTest.qWait(400)
    assert len(probe.close_snapshots) == close_events
    assert window.isVisible()

    (line_gate if phase == "activation_in_flight" else low_gate).release()
    assert wait_for_qt_condition(lambda: not window.isVisible(), 8), "迟到的关光完成后窗口没有关"
    assert laser_events == ["preflight_low", "laser_on", "laser_off"]
    assert daq.set_all_low_calls > set_all_low_before
    assert not controller.is_immediate_live_engaged
    assert not window._sim_alignment_engaged()
    assert not window._close_retry_timeout_reported
    assert probe.hide_snapshots == [(False, False)]


def test_sort_roi_controls_preview_and_result_record(harness):
    import numpy as np

    window = harness.build_window()
    ui = window.ui
    image_parameters = QtTest.QSignalSpy(window.signal_sendImageProcessingPara)
    mcu_parameters = QtTest.QSignalSpy(window.signal_updataMCURecevieParameter)
    ui.spb_sortROI_X.setValue(4)
    ui.spb_sortROI_Y.setValue(5)
    ui.spb_sortROI_width.setValue(18)
    ui.spb_sortROI_height.setValue(19)
    ui.spb_sortFrames.setValue(37)
    ui.spb_triggerSort_time.setValue(17)
    assert window.roi_way[3] == (4, 5, 18, 19)
    assert image_parameters[-1][0]["sortFrames"] == 37
    assert image_parameters[-1][0]["sortROI_width"] == 18
    assert mcu_parameters[-1][0]["spb_triggerSort_time"] == 17
    assert window.roi_diff_disply_lb[3] is ui.lb_sortROIView_BgDiff_Bi
    ui.btn_sortROI_view.click()
    assert window.btn_sortROI_view_state and "#87CEEB" in ui.btn_sortROI_view.styleSheet()

    image = np.zeros((24, 24), dtype=np.uint16)
    window.background_frame = np.zeros_like(image)
    ui.spb_threshold_Bi.setValue(100)
    image[8:16, 5:10] = 4000
    mask = window._roi_background_diff(image, 0, 0, 16, 16)
    assert mask.shape == (16, 16) and mask[-1].any()
    assert not window._roi_background_diff(image, 0, 20, 16, 16).any()

    frame = np.zeros((19, 18), dtype=np.uint8)
    window.cell_ID = 7
    result = {
        "imageProcessing_way": 3, "algorithm_time": 12.5, "interval_time": 2,
        "total_add": 1, "miss_add": 0, "cell_area": 90,
        "cell_cX": 9, "cell_cY": 10, "roi_frame": frame,
        "processed_frame": frame, "target_frame": frame, "processing_state": 1,
    }
    window.slot_display_processed_ROI_image(result)
    window.slot_display_processed_ROI_image(dict(result, miss_add=1, processing_state=0, cell_area=0))
    assert ui.lb_sortCell_id.text() == "7"
    assert ui.lb_sortCell_total.text() == "2" and ui.lb_sortCell_miss.text() == "1"
    assert window.roi_data_queue[-1]["processing_way"] == 3
    assert window.roi_data_queue[-1]["total_number"] == 2
    assert window.roi_data_queue[-1]["miss_number"] == 1
    window.btn_recountCell_number_function()
    assert window.totalNumb_sort == window.sortCell_miss == 0
    assert not window.roi_data_queue
