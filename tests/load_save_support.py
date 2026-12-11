"""Load / Save / DAQ 同步状态的测试共用工具（第二步 C5）。

作用：
    - 造候选设置文件：v25 配置、旧版整份配置、旧参数文件、各种坏文件；
    - ``load_world``：构造一个仿真配置的 ``SimMainWindow``，把选文件对话框和提示框换成记录用的替身，
      后台写盘经 ``save_app_config`` 记下每次落盘的内容（并真的写进临时目录）；
    - ``attach_real_backend_controller``：给窗口装一个仿真后端的真实 ``SimAcquisitionController``，并把窗口的
      后端标成“非仿真”，让 Load 和补同步走生产代码里的后台硬件命令路径（controller 和各 adapter 仍是仿真的）。

维护要点：
    - 本模块在 ``tests/`` 根目录，不导入系统专用代码；微流控的 Load/Save 测试在 ``tests/microfluidics/``。
    - 本机配置用非默认线位 ``Dev2``，候选文件用 ``Dev3``：两处线位不同，才能分清“原线位”和“候选线位”。
"""

from __future__ import annotations

import contextlib
import copy
import functools
import json
import threading
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

from PyQt5 import QtWidgets

from sim_control import config_store
from sim_control.config_store import app_config_to_dict
from sim_control.legacy_settings import parse_settings_candidate
from sim_control.controller import SimAcquisitionController
from sim_control.main_window import SimMainWindow
from sim_control.models import (
    DAQ_ROLE_ORDER,
    AppConfig,
    BackendConfig,
    DaqLineConfig,
    SaveSettings,
    default_daq_line_name,
)
from tests.sim_main_window_support import wait_for_qt_condition
import tests.test_main_window_config_writer as config_writer_tests
from tests.test_main_window_config_writer import built_window

# 真实的写盘函数：窗口模块里的同名全局会被替身换掉，这里先留一份。
REAL_SAVE_APP_CONFIG = config_store.save_app_config


def daq_config(device: str, *, slm_enable_line: int | None = None) -> DaqLineConfig:
    """某台设备上的规范线位；``slm_enable_line`` 给了就把 slm_enable 换到这条线（用来造“另一套线位”）。"""
    config = DaqLineConfig(
        device_name=device,
        **{role: default_daq_line_name(device, role) for role in DAQ_ROLE_ORDER},
    )
    if slm_enable_line is not None:
        config.slm_enable_line = f"{device}/port0/line{slm_enable_line}"
    return config


BASE_DEVICE = "Dev2"
CANDIDATE_DEVICE = "Dev3"


def base_config(**kwargs) -> AppConfig:
    """本机配置：仿真后端，DAQ 用非默认设备 Dev2。"""
    config = AppConfig(backend=BackendConfig(simulation_mode=True), daq=daq_config(BASE_DEVICE), **kwargs)
    return config


def candidate_config(**overrides) -> AppConfig:
    """候选设置：DAQ 换成 Dev3，曝光、波长、保存路径也和本机配置不同。"""
    config = AppConfig(backend=BackendConfig(simulation_mode=True), daq=daq_config(CANDIDATE_DEVICE))
    config.camera.exposure_us = 20_000
    config.selected_laser_nm = 561
    config.save = SaveSettings(folder="loaded-folder", suffix="loaded", start_number=7, next_number=9)
    for name, value in overrides.items():
        setattr(config, name, value)
    return config


def write_config_file(path: Path, config: AppConfig) -> str:
    """用真实的写盘函数把配置写成 v25 文件。"""
    REAL_SAVE_APP_CONFIG(copy.deepcopy(config), path)
    return str(path)


def write_payload(path: Path, payload: dict) -> str:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def v25_payload(config: AppConfig | None = None) -> dict:
    return app_config_to_dict(config or candidate_config())


def legacy_full_payload(config: AppConfig | None = None, version: int = 21) -> dict:
    """旧版整份配置：没有 v25 才有的段，版本号小于 25。"""
    payload = app_config_to_dict(config or candidate_config())
    payload.pop("save", None)
    payload.pop("system_settings", None)
    payload["config_version"] = version
    return payload


@dataclass
class World:
    """一个 Load/Save 测试环境：窗口、记录下来的提示和落盘、临时目录。"""

    window: SimMainWindow
    root: Path
    config_path: str
    messages: list = field(default_factory=list)       # [(级别, 标题, 文字)]
    writes: list = field(default_factory=list)         # 每次落盘：{"device", "next_number", "path"}
    dialogs: dict = field(default_factory=dict)
    paths: list = field(default_factory=list)          # 选文件对话框依次给出的路径
    asked: list = field(default_factory=list)          # 选文件对话框被问了几次（save 或 load）
    controller: SimAcquisitionController | None = None

    # ---- 操作 ----
    def load(self, path) -> None:
        self.paths.append(str(path))
        self.window.btn_loadConfigureSettings_function()

    def save(self, path) -> None:
        self.paths.append(str(path))
        self.window.btn_saveConfigureSettings_function()

    def idle(self) -> bool:
        window = self.window
        return (
            getattr(window, "_settings_op", None) is None
            and getattr(window, "_load_session", None) is None
        )

    def wait_idle(self, timeout: float = 8.0) -> None:
        assert wait_for_qt_condition(self.idle, timeout), "Load/Save 没有按时结束"

    # ---- 观察 ----
    def levels(self) -> list[str]:
        return [level for level, _title, _text in self.messages]

    def texts(self) -> list[str]:
        return [text for _level, _title, text in self.messages]

    def disk(self) -> dict:
        return json.loads(Path(self.config_path).read_text(encoding="utf-8"))

    def disk_device(self) -> str:
        return self.disk()["daq"]["device_name"]

    def config_dump(self) -> dict:
        return app_config_to_dict(self.window.sim_app_config)

    def ui_snapshot(self) -> dict:
        """界面上跟 Load 有关的几个值，用来核对“拒绝时界面没动”。"""
        ui = self.window.ui
        return {
            "exposure": ui.spb_sCMOS_exposureTime.value(),
            "laser": ui.cmb_sCMOS_laser.currentData(),
            "daq_device": ui.cmb_main_daq_device.currentText(),
            "daq_lines": {role: combo.currentText() for role, combo in self.window.main_daq_line_combos.items()},
            "save_folder": ui.edit_main_savePath_folder.text(),
            "save_suffix": ui.edit_main_savePath_prefix.text(),
            "start_number": ui.spb_main_savePath_startNumber.value(),
        }


@contextlib.contextmanager
def load_world(root: Path, *, config: AppConfig | None = None, fail_writes: threading.Event | None = None,
               foreign_config_paths: dict | None = None):
    """构造窗口并换掉对话框；退出时关窗。

    ``fail_writes`` 置位期间，后台写盘抛 ``OSError``（用来测写盘失败）；``foreign_config_paths`` 给了就
    当作入口工厂传给窗口的“另一套系统的本机配置路径”（系统名 -> 路径）。
    """
    if config is None:
        config = base_config()
    config_path = str(root / "sim_control_config.json")
    world: World | None = None

    def fake_save(config_to_write, path=None):
        if fail_writes is not None and fail_writes.is_set():
            raise OSError("磁盘已满")
        if world is not None:
            world.writes.append(
                {
                    "device": config_to_write.daq.device_name,
                    "next_number": config_to_write.save.next_number,
                    "path": str(path) if path is not None else "",
                }
            )
        return REAL_SAVE_APP_CONFIG(config_to_write, path)

    with contextlib.ExitStack() as build_stack:
        if foreign_config_paths is not None:
            build_stack.enter_context(mock.patch.object(
                config_writer_tests, "SimMainWindow",
                functools.partial(SimMainWindow, foreign_config_paths=foreign_config_paths),
            ))
        window, _save, dialogs = build_stack.enter_context(
            built_window(config, save_side_effect=fake_save, config_path=config_path)
        )
        world = World(window=window, root=root, config_path=config_path, dialogs=dialogs)
        # 窗口构造和启动时的设备刷新可能已经落过盘：只记 Load 开始以后的。
        world.writes.clear()

        def choose(_self, *, save: bool) -> str:
            world.asked.append("save" if save else "load")
            return world.paths.pop(0) if world.paths else ""

        def show(_self, level: str, title: str, text: str) -> None:
            world.messages.append((level, title, text))

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(SimMainWindow, "_choose_settings_file", choose))
            stack.enter_context(mock.patch.object(SimMainWindow, "_show_settings_message", show))
            try:
                yield world
            finally:
                # 窗口关闭前把后端标回仿真，免得关窗流程走真实硬件路径；写盘也恢复正常，关窗写最终快照要成功。
                window.sim_app_config.backend.simulation_mode = True
                if fail_writes is not None:
                    fail_writes.clear()


def attach_real_backend_controller(world: World) -> SimAcquisitionController:
    """用窗口启动时建好的仿真后端 controller，并把窗口的后端标成“非仿真”，让 Load 和补同步走后台硬件命令路径。

    controller 的线位和配置一致（C1：建好就用配置里的线位）。窗口关闭前 ``load_world`` 会把后端标回仿真。
    """
    window = world.window
    controller = window.sim_acquisition_controller
    assert isinstance(controller, SimAcquisitionController), "窗口启动后应该已经有 controller"
    backend = window.sim_app_config.backend
    backend.simulation_mode = False
    # 签名对得上：ensure_sim_runtime 不会把这个 controller 当成过期的而重建。
    signature = (backend.fusion_bt_sdk_path, backend.slm_sdk_path, backend.simulation_mode)
    window.sim_runtime_backend_signature = signature
    window.sim_preview_backend_signature = signature
    world.controller = controller
    return controller


class Gate:
    """让 controller 的某个方法停在后台线程里，直到测试放行；放行后调用原方法。"""

    def __init__(self, controller, method_name: str, *, fail: str | None = None):
        self.entered = threading.Event()
        self._open = threading.Event()
        self.calls: list = []
        self._original = getattr(controller, method_name)
        self._fail = fail
        self._patcher = mock.patch.object(controller, method_name, self._call)
        self._patcher.start()

    def _call(self, *args, **kwargs):
        self.calls.append(args)
        self.entered.set()
        self._open.wait(10)
        if self._fail is not None:
            raise RuntimeError(self._fail)
        return self._original(*args, **kwargs)

    def release(self) -> None:
        self._open.set()

    def stop(self) -> None:
        self._open.set()
        self._patcher.stop()


def busy_command(window, gate: threading.Event) -> None:
    """用一条会等 ``gate`` 的假命令占住硬件命令槽位。"""
    started = SimMainWindow._start_sim_hardware_command(
        window, lambda: gate.wait(10), lambda _result: None, lambda _message: None, "占位命令",
    )
    assert started is True


def qt_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def apply_sim_payload_to_host(host, payload: dict) -> None:
    """把一份 SIM 配置字典（整份，或 ``{"sim_control": {...}}``）的 SIM 部分合并进“假窗口”并回填控件。

    给只带一部分属性的假窗口用（替代旧的 ``apply_loaded_sim_settings_payload``）：走和真实 Load 相同的
    ``_load_apply_sim_config``，不涉及硬件命令和写盘；硬件部分由 ``test_main_window_daq_sync.py`` 钉住。
    """
    raw = payload if "sim_control" in payload else {"sim_control": payload}
    candidate = parse_settings_candidate(raw)
    SimMainWindow._load_apply_sim_config(host, candidate.sim_config)
    refresh = getattr(host, "refresh_sim_settings_summary", None)
    if callable(refresh):
        refresh()
