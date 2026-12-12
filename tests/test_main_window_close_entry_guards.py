"""共用 SIM 主界面：关窗开始后各入口的拒绝，以及“DAQ 未同步”时出光和采集入口的拒绝（第二步 C4）。

作用：
    1. 入口表（``START_ENTRIES``）：关窗开始后，每个会开始新任务的入口都在第一次动硬件或界面状态之前
       直接返回——没有新的后台 worker 启动、没有硬件命令派发、没有对 controller 的调用、界面状态不变。
       “等硬件收尾”（LED 关灯还没完成）和“等写盘”（最终快照卡在慢盘里）两个阶段分别测。
       每个入口另有一条对照：不在关窗时同样的调用确实会触发这些动作，证明拒绝来自关窗检查而不是别的条件。
    2. 停止类分支（``STOP_ENTRIES``）：关窗开始后仍然执行（选回「无图案」关光、取消 Z 位置测试、断开 LED、
       关灯、停止 Live、宽场“重试关光”）。
    3. “DAQ 未同步”表：``_daq_output_block_reason`` 返回原因时，找样品出光（含全白 Test Pattern）、宽场、
       正式采集（手动 SIM9、原图 9 帧、Z-stack、自动对焦、单片机触发）都被拒绝：不关光、不调 controller、界面状态不变，
       手动操作在状态标签上写原因；返回 None 后照常。单帧采集和 Z 位置测试不输出 TTL，不拦。

维护要点：
    - 用 ``mock.MagicMock(spec=SimAcquisitionController)`` 当 controller，``QThread.start``、硬件命令派发和设备
      刷新换成只记录的替身，不碰真实硬件、不真的启动线程；
    - 窗口、弹窗和写盘替身来自 ``tests/main_window_close_support.py``；
    - DAQ 测试和 DAQ 刷新两个入口在 ``daq.py``（C5 负责），不在本表里。
"""

from __future__ import annotations


import contextlib
import threading
import types
from dataclasses import dataclass
from typing import Callable
from unittest import mock

import pytest
from PyQt5 import QtCore

from sim_control.controller import WHITE_TEST_PATTERN, SimAcquisitionController
from sim_control.main_window import SimMainWindow
from tests.main_window_close_support import (
    FakeLed,
    FakeSave,
    built_window,
    close_accepted,
    qt_app,
)
from tests.sim_main_window_support import patch_window_global, wait_for_qt_condition


@pytest.fixture(scope="module", autouse=True)
def _qt_application():
    return qt_app()


# ---------------------------------------------------------------------------
# 装置
# ---------------------------------------------------------------------------

class Rig:
    """一个测试窗口加上各种“只记录”的替身。"""

    def __init__(self, window, save, stack):
        self.window = window
        self.save = save
        self.stack = stack
        self.spawned: list[str] = []
        self.led = FakeLed()
        self.real_led = window.led_power_controller
        window.led_power_controller = self.led
        self.initial = {attr: getattr(window, attr, None) for attr in RUNTIME_ATTRS}
        self.real_controller = window.sim_acquisition_controller
        self.real_preview = window.sim_preview_controller
        self.controller = mock.MagicMock(spec=SimAcquisitionController)
        self.controller.is_busy = False
        self.controller.is_immediate_live_engaged = False
        self.controller.is_immediate_live_active = False
        self.controller.widefield_cleanup_pending = False
        self.controller.repertoire_profile = None
        self.controller.stage_adapter = types.SimpleNamespace(position_session_active=False)
        window.sim_acquisition_controller = self.controller
        self.preview = mock.MagicMock()
        self.preview.active = False
        self.preview.stopping = False
        window.sim_preview_controller = self.preview
        # 关光请求是“入口已经动手”的证据。
        window.stop_immediate_live_mode = mock.Mock()
        window._immediate_live_active_or_pending = lambda: False
        self._install_spawn_spies()

    def _install_spawn_spies(self):
        stack = self.stack
        rig = self

        def hardware_command(window_self, operation, on_success, on_error, title):
            rig.spawned.append(f"硬件命令：{title}")
            return True

        def device_refresh(window_self, kind, operation, show_dialog_on_error=False):
            rig.spawned.append(f"设备刷新：{kind}")
            return True

        class SpyThread(QtCore.QThread):
            """窗口各模块里的 ``QThread``：``start`` 只记录，不真的启动线程（别的模块里的线程不受影响）。"""

            def start(thread_self, *args):
                rig.spawned.append("QThread.start")

        stack.enter_context(mock.patch.object(SimMainWindow, "_start_sim_hardware_command", hardware_command))
        stack.enter_context(mock.patch.object(SimMainWindow, "_start_sim_device_refresh", device_refresh))
        stack.enter_context(patch_window_global("QThread", SpyThread))

    # 常用的前置状态
    def patch(self, name, value):
        self.stack.enter_context(mock.patch.object(SimMainWindow, name, value))

    def light_off_fails(self):
        """让入口发出关光请求之后看到“关光没成功”，在警告框（也是替身）那里停下，不再往下启动整套采集。"""
        self.window._immediate_live_active_or_pending = lambda: True

    def ready(self):
        """SIM 运行环境就绪、保存文件夹核对通过：让入口能一路走到动硬件的那一步。"""
        self.patch("_sim_runtime_ready", lambda window_self, retry=None: True)
        self.patch("_sim_save_folder_gate", lambda window_self, *, manual, what: True)

    def connected(self, *, camera=True, slm=True):
        self.window.sim_camera_connected = camera
        self.window.sim_slm_connected = slm

    def real_backend(self):
        """走真实后端的异步分支（controller 替身是 ``SimAcquisitionController`` 的 spec，认得出来）。"""
        self.window.sim_app_config.backend.simulation_mode = False

    def controller_calls(self) -> list[str]:
        return [call[0] for call in self.controller.mock_calls if call[0] and not call[0].startswith("__")]

    def restore(self):
        """把真实的 controller、预览和 LED 放回去：收尾时窗口要走真实的关闭流程，原来的后台线程才会退出。"""
        window = self.window
        window.sim_acquisition_controller = self.real_controller
        window.sim_preview_controller = self.real_preview
        window.led_power_controller = self.real_led
        window.__dict__.pop("stop_immediate_live_mode", None)
        window.__dict__.pop("_immediate_live_active_or_pending", None)

    def reset_observations(self):
        self.spawned.clear()
        self.controller.reset_mock()
        self.preview.reset_mock()
        self.window.stop_immediate_live_mode.reset_mock()


def ui_snapshot(window) -> dict:
    """入口被拒绝前后必须不变的界面和运行状态。"""
    ui = window.ui
    snapshot = {
        "status": ui.lbl_main_zscan_status.text(),
        "immediate_ro_index": ui.cmb_SLM_immediateRO.currentIndex(),
        "immediate_ro_count": ui.cmb_SLM_immediateRO.count(),
        "live_button": ui.btn_sCMOS_live.text(),
        "connect_button": ui.btn_sCMOS_connection.text(),
        "sim9_button": ui.btn_sim9_acquire.text(),
        "zscan_button": ui.btn_main_zscan_run.text(),
        "led_connect_enabled": ui.btn_led_connect.isEnabled(),
    }
    for attr in (
        "sim_preview_requested", "sim_preview_active", "sim_acquisition_in_progress", "_widefield_preparing",
        "_widefield_running", "_single_capture_job", "_zscan_move_in_progress", "_zscan_move_thread",
        "_cam_connect_thread", "_slm_connect_thread", "_sim_camera_apply_thread", "_sim_hardware_command_thread",
        "_sim_device_refresh_thread", "sim_camera_connected", "sim_slm_connected", "_immediate_pending",
        "sim_immediate_live_active", "_sim_alignment_owned",
    ):
        snapshot[attr] = repr(getattr(window, attr, None))
    return snapshot


RUNTIME_ATTRS = (
    "_zscan_move_thread", "_cam_connect_thread", "_slm_connect_thread", "_sim_camera_apply_thread",
    "_sim_hardware_command_thread", "_sim_device_refresh_thread", "_single_capture_job", "_daq_test_thread",
    # 入口会建 recon / 原图写盘线程；``QThread.start`` 换成了替身，这些线程不会跑也不会结束，不能留给关窗去等。
    # 窗口启动时已经建好的真线程要原样放回，不能丢引用（丢了会在线程还在跑时被销毁）。
    "sim_recon_thread", "sim_recon_worker", "sim_raw_stack_save_thread", "sim_raw_stack_save_worker",
    "sim_acquisition_in_progress", "_zscan_move_in_progress", "_widefield_running", "sim_preview_requested",
    "_widefield_preparing", "_immediate_pending",
)


def reset_runtime_state(window, initial: dict) -> None:
    """对照组的入口会留下线程引用和运行标志：收尾前放回建 rig 时的值，免得窗口关不掉。"""
    for attr, value in initial.items():
        setattr(window, attr, value)


@contextlib.contextmanager
def rig_window():
    """构造窗口和替身；退出时清掉对照组留下的运行状态再关窗。"""
    with contextlib.ExitStack() as stack:
        with built_window(FakeSave()) as (window, save, _dialogs):
            rig = Rig(window, save, stack)
            try:
                yield rig
            finally:
                reset_runtime_state(window, rig.initial)
                rig.restore()
                # 替身（尤其是 ``QThread.start``）先撤掉：收尾时真实的 LED、controller 要能启动自己的线程。
                stack.close()


def enter_phase(rig: Rig, phase: str) -> None:
    """让窗口停在某个关窗阶段，并开始关窗。"""
    window = rig.window
    window._set_sim_save_path_controls(folder="data/x", suffix="z", start_number=1, next_number=55)
    assert window.close() is False  # 第一次进入：LED 还没关好，停在“等硬件收尾”
    assert window._sim_stage_position_closing
    assert not close_accepted(window)
    if phase == "write":
        gate = rig.save.block()
        rig.led.finish()
        window.close()
        assert wait_for_qt_condition(rig.save.entered.is_set, 5), "最终快照没有开始写"
        assert window._close_final_save is not None
        assert not close_accepted(window)
        rig.gate = gate
    else:
        assert window._close_final_save is None


# ---------------------------------------------------------------------------
# 入口表
# ---------------------------------------------------------------------------

@dataclass
class Entry:
    """一个入口：怎么准备、怎么调用、怎么判断它真的动手了。"""

    name: str
    prepare: Callable[[Rig], None]
    call: Callable[[Rig], object]
    acted: Callable[[Rig], bool]  # 除了后台 worker、硬件命令和 controller 调用之外，这个入口动手的证据
    # 是否把“后台 worker / 硬件命令 / controller 调用”也算作动手的证据（停止类入口的证据是自己的 acted）。
    count_spawns: bool = True
    # 拒绝时下拉框回到「无图案」：这一项是预期的界面变化（其余状态仍须不变）。
    resets_dropdown: bool = False
    # 开始关窗之后才能造出的前置状态（例如 Live 窗口已隐藏、预览却还在停止）。
    after_phase: Callable[[Rig], None] | None = None
    # 这个入口的前置状态本身会让关窗停在“等硬件收尾”，造不出“等写盘”阶段。
    phases: tuple[str, ...] = ("hardware", "write")

    def __repr__(self) -> str:  # pytest 参数 id
        return self.name


def _noop(_rig):
    return False


def prepare_single_capture(rig: Rig):
    rig.ready()
    rig.patch("_can_start_single_capture", lambda window_self: True)
    rig.patch("_reserve_next_sim_save_spec", lambda window_self, **kwargs: {})
    rig.window.ensure_sim_raw_stack_save_worker = mock.Mock()
    rig.connected(slm=False)


def prepare_widefield(rig: Rig):
    rig.ready()
    rig.light_off_fails()
    rig.connected()


def prepare_formal(rig: Rig):
    rig.ready()
    rig.light_off_fails()
    rig.connected()


def prepare_camera_refresh(rig: Rig):
    rig.ready()
    rig.patch("prefer_real_sim_hardware", lambda window_self, **kwargs: None)
    rig.patch("_apply_sim_camera_device_list", lambda window_self, devices: rig.spawned.append("相机列表已应用"))
    rig.controller.refresh_available_camera_devices.return_value = []


def prepare_start_preview(rig: Rig):
    rig.connected(slm=False)
    rig.patch("_show_sim_live_view", lambda window_self: rig.spawned.append("显示 Live 窗口"))
    rig.patch("_start_sim_camera_config_apply", lambda window_self, *args, **kwargs: True)
    rig.patch("_set_sim_live_status", lambda window_self, text: None)


def prepare_live_button_disconnected(rig: Rig):
    rig.connected(camera=False, slm=False)
    rig.window.ui.btn_sCMOS_live.setEnabled(True)
    rig.patch("_show_sim_live_view", lambda window_self: rig.spawned.append("显示 Live 窗口"))
    rig.patch("_set_sim_live_status", lambda window_self, text: None)


def prepare_live_button_connected(rig: Rig):
    prepare_start_preview(rig)


def prepare_camera_connect(rig: Rig):
    rig.ready()
    rig.connected(camera=False, slm=False)


def prepare_camera_apply(rig: Rig):
    rig.connected(slm=False)
    rig.real_backend()
    rig.patch("_async_sim_hardware_available", staticmethod(lambda owner: True))


def prepare_apply_connected(rig: Rig):
    rig.connected(slm=False)


def prepare_slm_refresh(rig: Rig):
    rig.real_backend()
    rig.connected(camera=False, slm=True)


def prepare_slm_connect(rig: Rig):
    rig.ready()
    rig.connected(camera=False, slm=False)


def prepare_running_order(rig: Rig):
    rig.ready()
    rig.real_backend()
    rig.connected(camera=False, slm=True)


def prepare_immediate_ro(rig: Rig, data):
    combo = rig.window.ui.cmb_SLM_immediateRO
    if combo.findData(data) < 0:
        combo.addItem("图案", data)
    combo.blockSignals(True)
    combo.setCurrentIndex(combo.findData(data))
    combo.blockSignals(False)
    rig.window.sim_slm_connected = True
    rig.window.sim_camera_connected = False
    rig.patch("_request_sim_alignment", lambda window_self, ro_index: rig.spawned.append("无相机调光出光") or True)


def prepare_immediate_none(rig: Rig):
    rig.window.sim_slm_connected = True
    rig.window.sim_camera_connected = True
    rig.window.ui.cmb_SLM_immediateRO.setCurrentIndex(0)


def prepare_zscan_run(rig: Rig):
    rig.ready()
    rig.patch("_persist_main_zscan_config_from_ui", lambda window_self: None)


def prepare_zscan_cancel(rig: Rig):
    rig.window._zscan_move_thread = object()
    rig.window._zscan_move_stop_event = threading.Event()


def prepare_led_connect(rig: Rig):
    rig.led.is_connected = False
    rig.led.output_on = False


def prepare_led_disconnect(rig: Rig):
    rig.led.is_connected = True
    rig.led.output_on = False


def prepare_led_turn_on(rig: Rig):
    rig.led.is_connected = True
    rig.led.output_on = False


def prepare_led_turn_off(rig: Rig):
    rig.led.is_connected = True
    rig.led.output_on = True


def prepare_widefield_cleanup(rig: Rig):
    rig.controller.widefield_cleanup_pending = True
    rig.patch("_retry_widefield_cleanup", lambda window_self: rig.spawned.append("重试宽场关光") or True)


def prepare_abort_live(rig: Rig):
    rig.connected(slm=False)
    rig.patch("_abort_sim_live_view", lambda window_self: rig.spawned.append("停止 Live"))


def after_abort_live(rig: Rig):
    # 关窗一开始就取消了 Live 请求；预览还在停止的那一小段里再点按钮，仍然是停止类。
    rig.window.sim_preview_active = True
    rig.window.sim_preview_stop_in_progress = True


START_ENTRIES = [
    Entry("acquisition.trigger_single_capture", prepare_single_capture,
          lambda rig: rig.window.trigger_single_capture(),
          lambda rig: rig.preview.request_single_capture.called),
    Entry("acquisition.trigger_widefield_acquisition", prepare_widefield,
          lambda rig: rig.window.trigger_widefield_acquisition(),
          lambda rig: rig.window.stop_immediate_live_mode.called),
    Entry("acquisition.trigger_sim_formal_acquisition(manual)", prepare_formal,
          lambda rig: rig.window.trigger_sim_formal_acquisition(),
          lambda rig: rig.window.stop_immediate_live_mode.called),
    Entry("acquisition.trigger_sim_formal_acquisition(mcu)", prepare_formal,
          lambda rig: rig.window.trigger_sim_formal_acquisition(trigger_source="mcu_function_trigger"),
          lambda rig: rig.window.stop_immediate_live_mode.called),
    Entry("acquisition.trigger_sim_raw_9frame_acquisition", prepare_formal,
          lambda rig: rig.window.trigger_sim_raw_9frame_acquisition(),
          lambda rig: rig.window.stop_immediate_live_mode.called),
    Entry("camera_preview.refresh_sim_camera_devices", prepare_camera_refresh,
          lambda rig: rig.window.refresh_sim_camera_devices(),
          lambda rig: "相机列表已应用" in rig.spawned),
    Entry("camera_preview.start_sim_preview", prepare_start_preview,
          lambda rig: rig.window.start_sim_preview(),
          lambda rig: "显示 Live 窗口" in rig.spawned),
    Entry("camera_preview.btn_sCMOS_live_function(相机未连接)", prepare_live_button_disconnected,
          lambda rig: rig.window.btn_sCMOS_live_function(),
          lambda rig: "显示 Live 窗口" in rig.spawned),
    Entry("camera_preview.btn_sCMOS_live_function(开始 Live)", prepare_live_button_connected,
          lambda rig: rig.window.btn_sCMOS_live_function(),
          lambda rig: "显示 Live 窗口" in rig.spawned),
    Entry("camera_preview.btn_sCMOS_connection_function(连接)", prepare_camera_connect,
          lambda rig: rig.window.btn_sCMOS_connection_function(),
          lambda rig: getattr(rig.window, "_cam_connect_thread", None) is not None),
    Entry("camera_preview._start_sim_camera_config_apply", prepare_camera_apply,
          lambda rig: rig.window._start_sim_camera_config_apply(rig.window.sim_app_config.camera),
          lambda rig: getattr(rig.window, "_sim_camera_apply_thread", None) is not None),
    Entry("camera_preview.apply_connected_sim_camera_config", prepare_apply_connected,
          lambda rig: rig.window.apply_connected_sim_camera_config(),
          lambda rig: rig.controller.apply_camera_config.called),
    Entry("slm_find_sample.refresh_sim_slm_devices", prepare_slm_refresh,
          lambda rig: rig.window.refresh_sim_slm_devices(),
          lambda rig: any("SLM" in item for item in rig.spawned)),
    Entry("slm_find_sample.toggle_sim_slm_connection(连接)", prepare_slm_connect,
          lambda rig: rig.window.toggle_sim_slm_connection(),
          lambda rig: getattr(rig.window, "_slm_connect_thread", None) is not None),
    Entry("slm_find_sample.select_current_sim_running_order", prepare_running_order,
          lambda rig: rig.window.select_current_sim_running_order(),
          lambda rig: any("SLM" in item or "Running" in item for item in rig.spawned)),
    Entry("slm_find_sample.on_immediate_ro_changed(选板载图案)", lambda rig: prepare_immediate_ro(rig, 3),
          lambda rig: rig.window.on_immediate_ro_changed(),
          lambda rig: "无相机调光出光" in rig.spawned, resets_dropdown=True),
    Entry("slm_find_sample.on_immediate_ro_changed(选全白 Test Pattern)",
          lambda rig: prepare_immediate_ro(rig, WHITE_TEST_PATTERN),
          lambda rig: rig.window.on_immediate_ro_changed(),
          lambda rig: "无相机调光出光" in rig.spawned, resets_dropdown=True),
    Entry("zscan.on_main_zscan_run_clicked(开始)", prepare_zscan_run,
          lambda rig: rig.window.on_main_zscan_run_clicked(),
          lambda rig: "QThread.start" in rig.spawned),
    Entry("led._on_led_connect_clicked(连接)", prepare_led_connect,
          lambda rig: rig.window._on_led_connect_clicked(),
          lambda rig: rig.led.initialize.called),
    Entry("led._on_led_power_clicked(开灯)", prepare_led_turn_on,
          lambda rig: rig.window._on_led_power_clicked(),
          lambda rig: rig.led.toggle.called),
]

STOP_ENTRIES = [
    Entry("slm_find_sample.on_immediate_ro_changed(选回无图案：关光)", prepare_immediate_none,
          lambda rig: rig.window.on_immediate_ro_changed(),
          lambda rig: rig.window.stop_immediate_live_mode.called, count_spawns=False),
    Entry("zscan.on_main_zscan_run_clicked(运行中再点：取消)", prepare_zscan_cancel,
          lambda rig: rig.window.on_main_zscan_run_clicked(),
          lambda rig: rig.window._zscan_move_stop_event.is_set(), count_spawns=False, phases=("hardware",)),
    Entry("led._on_led_connect_clicked(断开)", prepare_led_disconnect,
          lambda rig: rig.window._on_led_connect_clicked(),
          lambda rig: rig.led.disconnect.called, count_spawns=False),
    Entry("led._on_led_power_clicked(关灯)", prepare_led_turn_off,
          lambda rig: rig.window._on_led_power_clicked(),
          lambda rig: rig.led.toggle.called, count_spawns=False),
    Entry("camera_preview.btn_sCMOS_live_function(Live 开着时再点：停止 Live)", prepare_abort_live,
          lambda rig: rig.window.btn_sCMOS_live_function(),
          lambda rig: "停止 Live" in rig.spawned, count_spawns=False, after_phase=after_abort_live),
    Entry("acquisition.trigger_widefield_acquisition(待清理：重试关光)", prepare_widefield_cleanup,
          lambda rig: rig.window.trigger_widefield_acquisition(),
          lambda rig: "重试宽场关光" in rig.spawned, count_spawns=False, phases=("hardware",)),
]


def acted(rig: Rig, entry: Entry) -> list[str]:
    """入口动手的证据：新启动的 worker、硬件命令和设备刷新、对 controller 的调用，加上入口自己的判断。"""
    evidence = []
    if entry.count_spawns:
        evidence.extend(item for item in rig.spawned if item.startswith(("硬件命令", "设备刷新", "QThread")))
        evidence.extend(f"controller.{name}" for name in rig.controller_calls())
    if entry.acted(rig):
        evidence.append("入口自己的动作")
    return evidence


def call_quietly(rig: Rig, entry: Entry) -> None:
    """对照组里入口可能因替身不全而在动手之后抛异常：只要证据在就行。"""
    try:
        entry.call(rig)
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------
# 测试
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("entry", START_ENTRIES, ids=repr)
def test_control_entry_acts_when_the_window_is_not_closing(entry):
    """对照：不在关窗时同样的调用确实会动手，下面的拒绝测试才说明问题。"""
    with rig_window() as rig:
        entry.prepare(rig)
        rig.reset_observations()
        call_quietly(rig, entry)
        assert acted(rig, entry), f"对照组里 {entry.name} 没有动手，前置条件不对"


@pytest.mark.parametrize("phase", ["hardware", "write"])
@pytest.mark.parametrize("entry", START_ENTRIES, ids=repr)
def test_start_entries_do_nothing_after_closing_begins(entry, phase):
    with rig_window() as rig:
        entry.prepare(rig)
        enter_phase(rig, phase)
        rig.reset_observations()
        before = ui_snapshot(rig.window)
        entry.call(rig)
        assert acted(rig, entry) == [], f"{entry.name} 在关窗后动手了：{acted(rig, entry)}"
        assert rig.spawned == [] or all(not item.startswith(("硬件命令", "设备刷新", "QThread")) for item in rig.spawned)
        after = ui_snapshot(rig.window)
        if entry.resets_dropdown:
            assert after.pop("immediate_ro_index") == 0
            before.pop("immediate_ro_index")
        changed = {key: (before[key], after[key]) for key in before if before[key] != after[key]}
        assert not changed, f"{entry.name} 改动了界面或运行状态：{changed}"
        assert not close_accepted(rig.window)


@pytest.mark.parametrize("phase", ["hardware", "write"])
@pytest.mark.parametrize("entry", STOP_ENTRIES, ids=repr)
def test_stop_branches_still_run_after_closing_begins(entry, phase):
    if phase not in entry.phases:
        pytest.skip("这个入口的前置状态会让关窗停在等硬件收尾，没有“等写盘”阶段")
    with rig_window() as rig:
        entry.prepare(rig)
        enter_phase(rig, phase)
        if entry.after_phase is not None:
            entry.after_phase(rig)
        rig.reset_observations()
        call_quietly(rig, entry)
        assert entry.acted(rig), f"{entry.name} 是停止类分支，关窗后应当照常执行"


def test_led_manual_actions_do_not_conflict_with_the_shutdown_started_by_closing():
    """关窗调 ``led.shutdown()`` 一次；之后手动连接、开灯都被窗口拒绝，真实 controller 也拒绝任何新操作。"""
    from sim_control.led_power_controller import LedPowerController  # 只看类的拒绝条件，不构造

    with rig_window() as rig:
        prepare_led_connect(rig)
        enter_phase(rig, "hardware")
        assert rig.led.shutdown.called
        rig.window._on_led_connect_clicked()
        rig.window._on_led_power_clicked()
        rig.led.initialize.assert_not_called()
        rig.led.toggle.assert_not_called()
    source = LedPowerController.initialize.__code__.co_names + LedPowerController.toggle.__code__.co_names
    assert "is_closing" in source and "is_shutdown" in source


# ---------------------------------------------------------------------------
# “DAQ 未同步”表
# ---------------------------------------------------------------------------

DAQ_REASON = "DAQ 线位还没有同步到硬件控制，请点 Refresh 重试"


@dataclass
class DaqEntry:
    name: str
    prepare: Callable[[Rig], None]
    call: Callable[[Rig], object]
    acted: Callable[[Rig], bool]
    manual: bool  # 手动操作：状态标签上要写原因
    resets_dropdown: bool = False  # 拒绝时下拉框回到「无图案」

    def __repr__(self) -> str:
        return self.name


def prepare_daq_formal(rig: Rig):
    rig.connected()
    rig.light_off_fails()
    rig.patch("_sim_runtime_ready", lambda window_self, retry=None: True)
    rig.gate_calls = []
    rig.patch("_sim_save_folder_gate", lambda window_self, *, manual, what: rig.gate_calls.append(what) or True)


def prepare_daq_widefield(rig: Rig):
    prepare_daq_formal(rig)


def prepare_daq_formal_z_scan(rig: Rig, *, select_focus_plane: bool):
    """正式采集的 Z-Scan 两种分支：开 Z-Scan 且不选焦面（Z-stack，只有手动原图入口），或开 Z-Scan 且选焦面（自动对焦）。"""
    prepare_daq_formal(rig)
    z_scan = rig.window.sim_app_config.z_scan
    z_scan.enabled = True
    z_scan.select_focus_plane = select_focus_plane


def prepare_daq_immediate(rig: Rig, data):
    prepare_immediate_ro(rig, data)
    rig.window.ui.lbl_main_zscan_status.setText("")


DAQ_BLOCKED = [
    DaqEntry("找样品出光：选板载图案", lambda rig: prepare_daq_immediate(rig, 3),
             lambda rig: rig.window.on_immediate_ro_changed(),
             lambda rig: "无相机调光出光" in rig.spawned, manual=True, resets_dropdown=True),
    DaqEntry("找样品出光：选全白 Test Pattern", lambda rig: prepare_daq_immediate(rig, WHITE_TEST_PATTERN),
             lambda rig: rig.window.on_immediate_ro_changed(),
             lambda rig: "无相机调光出光" in rig.spawned, manual=True, resets_dropdown=True),
    DaqEntry("宽场采集", prepare_daq_widefield,
             lambda rig: rig.window.trigger_widefield_acquisition(),
             lambda rig: rig.window.stop_immediate_live_mode.called, manual=True),
    DaqEntry("正式采集：手动 SIM9", prepare_daq_formal,
             lambda rig: rig.window.trigger_sim_formal_acquisition(),
             lambda rig: rig.window.stop_immediate_live_mode.called, manual=True),
    DaqEntry("正式采集：手动原图 9 帧", prepare_daq_formal,
             lambda rig: rig.window.trigger_sim_raw_9frame_acquisition(),
             lambda rig: rig.window.stop_immediate_live_mode.called, manual=True),
    DaqEntry("正式采集：Z-stack（手动原图，Z-Scan 开、不选焦面）",
             lambda rig: prepare_daq_formal_z_scan(rig, select_focus_plane=False),
             lambda rig: rig.window.trigger_sim_raw_9frame_acquisition(),
             lambda rig: rig.window.stop_immediate_live_mode.called, manual=True),
    DaqEntry("正式采集：自动对焦（手动 SIM9，Z-Scan 开、选焦面）",
             lambda rig: prepare_daq_formal_z_scan(rig, select_focus_plane=True),
             lambda rig: rig.window.trigger_sim_formal_acquisition(),
             lambda rig: rig.window.stop_immediate_live_mode.called, manual=True),
    DaqEntry("正式采集：单片机触发", prepare_daq_formal,
             lambda rig: rig.window.trigger_sim_formal_acquisition(trigger_source="mcu_function_trigger"),
             lambda rig: rig.window.stop_immediate_live_mode.called, manual=False),
]


def daq_unsynced():
    return mock.patch.object(SimMainWindow, "_daq_output_block_reason", return_value=DAQ_REASON)


@pytest.mark.parametrize("entry", DAQ_BLOCKED, ids=repr)
def test_daq_unsynced_blocks_light_and_acquisition_entries(entry):
    with rig_window() as rig:
        entry.prepare(rig)
        with daq_unsynced():
            rig.reset_observations()
            before = ui_snapshot(rig.window)
            printed = []
            with mock.patch("builtins.print", side_effect=lambda *args, **kwargs: printed.append(" ".join(map(str, args)))):
                entry.call(rig)
            # 没有发关光请求、没有出光或采集、没有调 controller、没有新 worker。
            assert not entry.acted(rig)
            assert rig.controller_calls() == []
            assert rig.spawned == []
            assert not rig.window.stop_immediate_live_mode.called
            # 拒绝发生在存图编号门槛之前（门槛可能触发扫描、改状态）。
            assert getattr(rig, "gate_calls", []) == []
            assert any(DAQ_REASON in line for line in printed), printed
            after = ui_snapshot(rig.window)
            after_status = after.pop("status")
            before.pop("status")
            if entry.resets_dropdown:
                assert after.pop("immediate_ro_index") == 0
                before.pop("immediate_ro_index")
            assert after == before
            if entry.manual:
                assert after_status == DAQ_REASON
            else:
                assert DAQ_REASON not in after_status
        # 对照：状态恢复后同一个调用照常动手。
        rig.reset_observations()
        with mock.patch.object(SimMainWindow, "_daq_output_block_reason", return_value=None):
            call_quietly(rig, types.SimpleNamespace(call=entry.call))
        assert entry.acted(rig), f"{entry.name} 在 DAQ 已同步时应当照常动手"


def test_daq_unsynced_keeps_the_dropdown_on_the_light_that_is_already_on():
    """已经在出光时再选另一个图案被拒绝：下拉框回到出光的那一项，不是「无图案」。"""
    with rig_window() as rig:
        prepare_immediate_ro(rig, 3)
        combo = rig.window.ui.cmb_SLM_immediateRO
        combo.addItem("另一个图案", 4)
        rig.controller.is_immediate_live_engaged = True
        rig.window.sim_immediate_active_ro_index = 3
        combo.blockSignals(True)
        combo.setCurrentIndex(combo.findData(4))
        combo.blockSignals(False)
        with daq_unsynced():
            rig.window.on_immediate_ro_changed()
        assert combo.currentData() == 3


def test_single_capture_and_z_position_test_do_not_output_ttl_and_are_not_blocked_by_daq_unsynced():
    """单帧采集只走相机预览 controller（``preview.py`` 里没有 DAQ）；Z 位置测试注释写明不启动相机、SLM 和 DAQ。"""
    single = START_ENTRIES[0]
    zscan = next(entry for entry in START_ENTRIES if entry.name.startswith("zscan."))
    for entry in (single, zscan):
        with rig_window() as rig:
            entry.prepare(rig)
            with daq_unsynced():
                rig.reset_observations()
                call_quietly(rig, entry)
                assert acted(rig, entry), f"{entry.name} 不输出 TTL，DAQ 未同步时不该被拦"
