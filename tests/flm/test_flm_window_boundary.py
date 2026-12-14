"""FLM 入口的边界测试：在子进程里真正执行 ``systems.flm.app.main()``（方案第二步第 9 项）。

作用：
    FLM 第二步起直接用共用的 ``SimMainWindow``，不再借微流控主界面。这里在干净的子进程里走完整条启动
    流程（拿锁、启动检查、建窗口、显示、事件循环、释放锁），然后检查：
        - ``sys.modules`` 里没有 ``systems.microfluidics``、``control_wangbo``、``mvsdk``、``CellSorting_ui``
          （以及 ``control_wangbo`` 目录下用扁平名加载的 ``MCUTriggerThread``、``FastCameraThread``）；
        - 窗口是 ``SimMainWindow``，标题末尾是 SIM-FLM；窗口上（子对象名和 ``self.ui`` 的属性名）找不到任何
          微流控控件名：解析 ``CellSorting_ui.ui`` 的 XML 拿控件名，去掉空容器 ``panel_sim`` 和 Designer 自动起名的
          ``layoutWidget*``；本测试不 import 微流控代码；
        - 工厂收到的配置就是临时仓库里的 FLM 配置、锁在建窗口时持有，事件循环返回后释放；没构造真实硬件 adapter；
          窗口能正常关掉。

    子进程脚本只替换外围：把 ``systems.launcher.run`` 包一层，补上临时仓库根（里面放一份通过严格读取、后端为仿真的
    FLM v25 配置）、自动选“是”的假弹窗和立即返回的事件循环；第一步录制运行记录时替换过的硬件枚举函数照样替换
    （串口枚举 ``QSerialPortInfo`` 换成返回空列表的替身；高速相机 ``mvsdk`` 属于微流控，不能加载，也就不放替身）；
    五个真实硬件 adapter 一构造就记下并报错。

协作关系：
    上游：pytest（``tmp_path``）、``subprocess``；``sys.path`` 由 ``tests/flm/__init__.py`` 设置。
    下游：子进程里的 ``systems.flm.app``、``systems.launcher``、``sim_control.main_window``；本进程只用登记表和
          ``sim_control.config_store`` 写临时配置。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

from sim_control.config_store import load_app_config_strict, save_app_config
from sim_control.models import AppConfig, BackendConfig
from systems import FLM

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CELLSORTING_UI_PATH = PROJECT_ROOT / "systems" / "microfluidics" / "control_wangbo" / "CellSorting_ui.ui"
DESIGNER_LAYOUT_WIDGET = re.compile(r"layoutWidget\d*")
MICROFLUIDICS_MODULES = (
    "systems.microfluidics", "control_wangbo", "mvsdk", "CellSorting_ui", "MCUTriggerThread", "FastCameraThread",
)

CHILD_SCRIPT = r'''
import json
import os
import sys
import time
import traceback
from pathlib import Path

os.environ["QT_QPA_PLATFORM"] = "offscreen"
repo_root, temp_root = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(repo_root))

# 外围 1：串口枚举换成返回空列表的替身（适配器里用到时才 from PyQt5.QtSerialPort import）。
import PyQt5.QtSerialPort as qt_serial_port


class NoSerialPorts:
    @staticmethod
    def availablePorts():
        return []


qt_serial_port.QSerialPortInfo = NoSerialPorts

# 外围 2：真实硬件 adapter 一构造就记下并报错；仿真后端不该用到它们。
from sim_control import adapters, stage_adapter
from sim_control.led_power_controller import LedPowerController

forbidden = []


def forbid(cls):
    def __init__(self, *args, **kwargs):
        forbidden.append(cls.__name__)
        raise AssertionError(f"测试里不能构造真实硬件 adapter：{cls.__name__}")

    cls.__init__ = __init__


for real_adapter in (
    adapters.FusionBtCameraAdapter, adapters.KopinSlmAdapter, adapters.NIDaqAdapter,
    adapters.KoradLedPowerAdapter, stage_adapter.Ti2ZStageAdapter, LedPowerController,
):
    forbid(real_adapter)

# 外围 3：启动器补上临时仓库根、自动选“是”的弹窗、立即返回的事件循环，并记下工厂造出的窗口。
import systems.launcher as launcher

__EXTRA_SETUP__

real_run = launcher.run
ui_calls = []
captured = {}


class YesUi:
    def refuse(self, title, message):
        ui_calls.append(["refuse", message])

    def confirm(self, title, message):
        ui_calls.append(["confirm", message])
        return True


def wrapped_run(system, window_factory, **kwargs):
    def factory(context):
        captured["lock_held_in_factory"] = context.config_lock.held
        window = window_factory(context)
        captured["window"] = window
        captured["context"] = context
        return window

    def exec_loop(app):
        # 启动器里的 app 是局部变量，run 返回后 QApplication 会被销毁、窗口跟着崩溃：在这里留一份引用。
        captured["app"] = app
        try:
            __EXEC_CHECKS__
        except Exception:
            captured["exec_error"] = traceback.format_exc()
        return 0

    kwargs.update(repo_root=temp_root, ui=YesUi(), exec_loop=exec_loop)
    return real_run(system, factory, **kwargs)


launcher.run = wrapped_run

from systems.flm import app as flm_app

exit_code = flm_app.main(argv=["flm_boundary_test"])
result = {"exit_code": exit_code, "ui_calls": ui_calls, "modules": sorted(sys.modules), "forbidden": forbidden, "exec_error": captured.get("exec_error")}

from PyQt5 import QtCore, QtTest

window = captured.get("window")
if window is not None:
    context = captured["context"]
    result.update(
        window_class=f"{type(window).__module__}.{type(window).__name__}",
        title=window.windowTitle(),
        object_names=sorted({child.objectName() for child in window.findChildren(QtCore.QObject)} - {""}),
        ui_names=sorted(vars(window.ui)),
        config_path=str(context.config_path),
        config_system=context.config.system,
        red_laser_label=window.ui.lbl_main_daq_laser_red.text(),
        lock_held_in_factory=captured["lock_held_in_factory"],
        lock_held_after_run=context.config_lock.held,
    )
    window.close()
    deadline = time.monotonic() + 15
    while (window.isVisible() or window.runtime_heartbeat_timer.isActive()) and time.monotonic() < deadline:
        QtTest.QTest.qWait(10)
    result["closed"] = not window.isVisible() and not window.runtime_heartbeat_timer.isActive()
    result["forbidden"] = forbidden
print("RESULT " + json.dumps(result, ensure_ascii=False), flush=True)
# 窗口已关、结果已输出：直接退出，不让解释器收尾时析构 Qt 对象影响退出码。
os._exit(0)
'''


def microfluidics_widget_names() -> set[str]:
    """``CellSorting_ui.ui`` 里的控件名，去掉空容器 ``panel_sim`` 和 Designer 自动起名的 ``layoutWidget*``。"""
    root = ET.parse(CELLSORTING_UI_PATH).getroot()
    names = {element.get("name") for element in root.iter("widget") if element.get("name")}
    return {name for name in names if name != "panel_sim" and not DESIGNER_LAYOUT_WIDGET.fullmatch(name)}


def run_flm_main(temp_root: Path, *, extra_setup: str = "", exec_checks: str = "") -> dict:
    from textwrap import dedent, indent

    child_script = CHILD_SCRIPT.replace("__EXTRA_SETUP__", dedent(extra_setup)).replace(
        "            __EXEC_CHECKS__", indent(dedent(exec_checks).strip() or "pass", " " * 12),
    )
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
    completed = subprocess.run(
        [sys.executable, "-c", child_script, str(PROJECT_ROOT), str(temp_root)],
        cwd=str(temp_root),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )
    lines = [line for line in completed.stdout.splitlines() if line.startswith("RESULT ")]
    assert completed.returncode == 0 and lines, f"子进程失败（{completed.returncode}）：\n{completed.stderr[-4000:]}"
    result = json.loads(lines[-1][len("RESULT "):])
    assert not result["exec_error"], result["exec_error"]
    return result


def test_flm_main_builds_a_sim_main_window_without_microfluidics_code(tmp_path):
    config_path = FLM.config_path_in(tmp_path)
    save_app_config(
        AppConfig(system="flm", red_laser_nm=647, backend=BackendConfig(simulation_mode=True)), config_path
    )
    # 这份配置能通过启动检查用的严格读取，启动时不问、不拒。
    assert load_app_config_strict(config_path, system="flm").backend.simulation_mode is True

    result = run_flm_main(tmp_path)

    assert result["exit_code"] == 0
    assert result["ui_calls"] == []
    assert result["forbidden"] == []
    modules = result["modules"]
    # 子进程确实走了 FLM 入口和共用主界面。
    assert "systems.flm.app" in modules
    assert "sim_control.main_window.window" in modules
    loaded_microfluidics = [
        name for name in modules
        if any(name == prefix or name.startswith(prefix + ".") for prefix in MICROFLUIDICS_MODULES)
    ]
    assert loaded_microfluidics == []

    assert result["window_class"] == "sim_control.main_window.window.SimMainWindow"
    assert result["title"] == "SIM Control - SIM-FLM"
    legacy_names = microfluidics_widget_names()
    assert "panel_fast_camera" in legacy_names  # 确认真的解析到了微流控表单
    assert sorted(legacy_names & set(result["object_names"])) == []
    assert sorted(legacy_names & set(result["ui_names"])) == []
    assert "panel_sim" in result["ui_names"]
    led_names = {"grp_sim_led_actions", "layout_sim_led_actions", "btn_led_connect", "btn_led_power"}
    assert led_names.isdisjoint(result["object_names"])
    assert led_names.isdisjoint(result["ui_names"])

    assert result["config_path"] == str(config_path)
    assert result["config_system"] == "flm"
    assert result["red_laser_label"] == "Laser 647"
    assert result["lock_held_in_factory"] is True
    assert result["lock_held_after_run"] is False
    assert result["closed"] is True
