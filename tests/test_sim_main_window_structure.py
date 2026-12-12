"""共用 SIM 主界面 ``SimMainWindow`` 的结构测试（第一步拆分后）。

作用：
    钉住 SIM 部分从微流控主窗口搬进 ``sim_control.main_window`` 之后的结构：
        - 导入边界：子进程里导入 ``sim_control.main_window`` 不会带进微流控模块；导入
          ``sim_control.legacy_settings`` 不会带进 PyQt5；
        - 元对象：混入类和 ``SimMainWindow`` 里 ``@pyqtSlot`` 修饰的方法都登记成槽；4 个 SIM 信号在，
          微流控主窗口的信号不在；
        - 单独构造（FLM 以后就这样用）：对象名、标题、样式表根选择器、SIM 面板控件齐全、没有微流控
          表单的控件；走默认钩子能关窗，关窗时只保存一次配置；
        - ``_setup_sim_panel``：重名报错，Designer 自动起名的 ``layoutWidget*`` 跳过；
        - 路径常量与搬家前一致，样式表占位符替换。

协作关系：
    上游：``unittest``、``subprocess``、PyQt5 真实 QApplication（offscreen）。
    下游：``sim_control.main_window``、``sim_control.ui_sim_main_panel``、``sim_control.legacy_settings``。

维护要点：
    - 本文件在 ``tests/`` 根目录，不导入微流控代码（有边界测试）；只读取微流控表单
      ``CellSorting_ui.ui`` 和主窗口源文件 ``main.py`` 的文本做比对。
    - 单独构造窗口时用仿真配置，``patch_window_global`` 替换 ``load_app_config``/``save_app_config``，
      不探测真实硬件、不写配置文件；弹窗也换成 Mock，出错路径不会卡住测试。
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

# 窗口在 offscreen 平台上构造，不在桌面上弹出；外部已指定平台时不覆盖（与 test_system_launcher.py 相同）。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtCore, QtWidgets  # noqa: E402
from PyQt5.QtCore import QMetaMethod  # noqa: E402

from sim_control.main_window import SimMainWindow, load_window_style  # noqa: E402
from sim_control.main_window import helpers as window_helpers  # noqa: E402
from sim_control.models import AppConfig, BackendConfig  # noqa: E402
from sim_control.ui_sim_main_panel import Ui_panel_sim  # noqa: E402
from tests.sim_main_window_support import patch_window_global, wait_for_qt_condition  # noqa: E402


PROJECT_ROOT = Path(__file__).resolve().parents[1]
CONTROL_ROOT = PROJECT_ROOT / "systems" / "microfluidics" / "control_wangbo"
# 只读文本，不导入：微流控表单和微流控主窗口源文件。
CELLSORTING_UI_PATH = CONTROL_ROOT / "CellSorting_ui.ui"
LEGACY_MAIN_PATH = CONTROL_ROOT / "main.py"
WINDOW_STYLE_PATH = PROJECT_ROOT / "sim_control" / "main_window" / "window_style.qss"

# Designer 自动起名的布局容器（layoutWidget、layoutWidget1……），两份表单都有，挂到 self.ui 时跳过。
DESIGNER_LAYOUT_WIDGET = re.compile(r"layoutWidget\d*")
# PyQt5 5.15 的 ``pyqtSlot`` 给被修饰函数加的属性：每个重载一个签名（不透明的 capsule）。
PYQT_SLOT_MARKER = "__pyqtSignature__"
# 微流控专用的模块：导入共用 SIM 主界面时一个都不能加载（按模块名或其子模块判断）。
MICROFLUIDICS_MODULES = (
    "mvsdk", "MCUTriggerThread", "FastCameraThread", "CellSorting_ui",
    "control_wangbo", "systems.microfluidics", "systems.flm",
)
SIM_SIGNALS = (
    "signal_zscan_status",
    "signal_reconstruction_config_changed",
    "signal_request_raw_save",
    "signal_request_single_frame_save",
)
# 构造时可能启动的一次性后台线程；引用都清空后才算启动完成。
STARTUP_THREAD_ATTRS = (
    "_sim_device_refresh_thread", "_main_daq_refresh_thread",
    "_sim_hardware_command_thread", "_sim_camera_apply_thread",
)


def _qt_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _matches_module(name, prefixes):
    return any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)


def _meta_signatures(meta, method_type, start=0):
    """元对象里某一类方法（槽或信号）的 C++ 签名集合，例如 ``_runtime_heartbeat()``。"""
    return {
        bytes(meta.method(index).methodSignature()).decode()
        for index in range(start, meta.methodCount())
        if meta.method(index).methodType() == method_type
    }


def _meta_names(meta, method_type):
    return {
        bytes(meta.method(index).name()).decode()
        for index in range(meta.methodCount())
        if meta.method(index).methodType() == method_type
    }


def _slot_signatures(attr, func):
    """PyQt 给这个 ``@pyqtSlot`` 函数登记的槽签名：放进一个只有它的临时 QObject 子类里读元对象。"""
    probe = type("_SlotProbe", (QtCore.QObject,), {attr: func})
    meta = probe.staticMetaObject
    return _meta_signatures(meta, QMetaMethod.Slot, start=meta.methodOffset())


def _decorated_slots(window_cls, module_prefixes):
    """``window_cls`` 的 MRO 里来自给定模块的类中，所有 ``@pyqtSlot`` 修饰的函数：``[(类, 属性名, 函数)]``。"""
    found = []
    for cls in window_cls.__mro__:
        if not cls.__module__.startswith(module_prefixes):
            continue
        for attr, value in vars(cls).items():
            if isinstance(value, types.FunctionType) and hasattr(value, PYQT_SLOT_MARKER):
                found.append((cls, attr, value))
    return found


def _cellsorting_widget_names():
    """解析微流控表单 XML，得到其中全部控件名（``<widget name=...>``）。"""
    root = ET.parse(CELLSORTING_UI_PATH).getroot()
    return {element.get("name") for element in root.iter("widget") if element.get("name")}


class SimMainWindowImportBoundaryTests(unittest.TestCase):
    """在干净的子进程里导入，看 ``sys.modules`` 里多了哪些模块。"""

    def _modules_after_import(self, module):
        code = "\n".join((
            "import json, sys",
            f"import {module}",
            "print(json.dumps(sorted(sys.modules)))",
        ))
        env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONIOENCODING="utf-8")
        completed = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(PROJECT_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=180,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        return json.loads(completed.stdout.strip().splitlines()[-1])

    def test_importing_sim_main_window_loads_no_microfluidics_modules(self):
        loaded = self._modules_after_import("sim_control.main_window")
        # 确认子进程真的导入了整个窗口包（各混入类模块都在）。
        self.assertIn("sim_control.main_window.window", loaded)
        self.assertIn("sim_control.main_window.acquisition", loaded)
        self.assertEqual([name for name in loaded if _matches_module(name, MICROFLUIDICS_MODULES)], [])

    def test_importing_legacy_settings_loads_no_pyqt(self):
        loaded = self._modules_after_import("sim_control.legacy_settings")
        self.assertIn("sim_control.legacy_settings", loaded)
        self.assertEqual([name for name in loaded if _matches_module(name, ("PyQt5",))], [])


class SimMainWindowMetaObjectTests(unittest.TestCase):
    """混入类里的槽必须由 PyQt 登记进 ``SimMainWindow`` 的元对象，排队调用和按名字调用才找得到。"""

    def test_pyqt_slot_marker_attribute(self):
        # 下面的扫描靠这个属性名找被修饰的函数；PyQt 改名时这里先失败，免得扫描什么也找不到还通过。
        def probe_slot(self, value):
            return None

        def plain_method(self, value):
            return None

        decorated = QtCore.pyqtSlot(int)(probe_slot)
        self.assertTrue(hasattr(decorated, PYQT_SLOT_MARKER))
        self.assertFalse(hasattr(plain_method, PYQT_SLOT_MARKER))
        self.assertEqual(_slot_signatures("probe_slot", decorated), {"probe_slot(int)"})

    def test_decorated_slots_of_mixins_and_window_are_registered(self):
        registered = _meta_signatures(SimMainWindow.staticMetaObject, QMetaMethod.Slot)
        found = _decorated_slots(SimMainWindow, ("sim_control.main_window",))
        owners = {cls for cls, _attr, _func in found}
        # 窗口类自己和混入类里都有被修饰的槽，扫描才算覆盖到了混入类。
        self.assertIn(SimMainWindow, owners)
        self.assertTrue(any(cls is not SimMainWindow for cls in owners))
        for cls, attr, func in found:
            with self.subTest(slot=f"{cls.__module__}.{cls.__name__}.{attr}"):
                expected = _slot_signatures(attr, func)
                self.assertTrue(expected)
                self.assertEqual(sorted(expected - registered), [])

    def test_sim_signals_are_registered_and_microfluidics_signals_are_not(self):
        signal_names = _meta_names(SimMainWindow.staticMetaObject, QMetaMethod.Signal)
        for name in SIM_SIGNALS:
            with self.subTest(signal=name):
                self.assertIn(name, signal_names)
        # 微流控主窗口的信号从它的源文件文本里找（类体里的 ``xxx = pyqtSignal(...)``）。
        legacy_signals = re.findall(
            r"^\s+(\w+)\s*=\s*pyqtSignal\(", LEGACY_MAIN_PATH.read_text(encoding="utf-8"), flags=re.MULTILINE,
        )
        self.assertIn("signal_roi_export_finished", legacy_signals)
        self.assertEqual(sorted(set(legacy_signals) & signal_names), [])


class SimMainWindowStandaloneTests(unittest.TestCase):
    """单独构造 ``SimMainWindow``：仿真配置、不碰真实硬件、不写配置文件。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _qt_app()

    @contextlib.contextmanager
    def _patched_environment(self):
        config = AppConfig(backend=BackendConfig(simulation_mode=True))
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch_window_global("load_app_config", return_value=config))
            save_app_config = stack.enter_context(patch_window_global("save_app_config"))
            dialogs = {
                name: stack.enter_context(mock.patch.object(QtWidgets.QMessageBox, name))
                for name in ("information", "warning", "critical", "question")
            }
            yield save_app_config, dialogs

    def test_standalone_window_has_only_sim_panel_and_closes_with_default_hooks(self):
        with self._patched_environment() as (save_app_config, dialogs):
            window = SimMainWindow()
            closed = False
            try:
                # 仿真后端：相机/SLM/DAQ 枚举都走仿真适配器，不碰真实硬件。
                self.assertTrue(window.sim_app_config.backend.simulation_mode)
                self.assertTrue(wait_for_qt_condition(
                    lambda: all(getattr(window, attr, None) is None for attr in STARTUP_THREAD_ATTRS)
                ))

                self.assertEqual(window.objectName(), "SimMainWindow")
                self.assertEqual(window.windowTitle(), "SIM Control")
                style = window.styleSheet()
                self.assertIn("#SimMainWindow", style)
                self.assertNotIn("__ROOT__", style)

                # self.ui 上有 SIM 面板表单的全部属性；面板放在窗口自己的滚动区域里。
                reference_host = QtWidgets.QWidget()
                reference = Ui_panel_sim()
                reference.setupUi(reference_host)
                self.assertTrue(vars(reference))
                for name in vars(reference):
                    with self.subTest(sim_attr=name):
                        self.assertTrue(hasattr(window.ui, name))
                self.assertIs(window.sim_scroll_area.widget(), window.sim_content_widget)
                self.assertTrue(window.sim_content_widget.isAncestorOf(window.ui.panel_sim))

                # 微流控表单的控件（空容器 panel_sim 和 Designer 的 layoutWidget* 除外）一个都没有。
                legacy_names = {
                    name for name in _cellsorting_widget_names()
                    if name != "panel_sim" and not DESIGNER_LAYOUT_WIDGET.fullmatch(name)
                }
                self.assertIn("panel_fast_camera", legacy_names)
                child_names = {child.objectName() for child in window.findChildren(QtCore.QObject)}
                self.assertEqual(sorted(legacy_names & set(vars(window.ui))), [])
                self.assertEqual(sorted(legacy_names & child_names), [])

                # 关窗走基类默认钩子：后台收尾完成后真正关掉，关窗时只保存一次配置。
                save_app_config.reset_mock()
                window.show()
                self.app.processEvents()
                window.close()
                closed = wait_for_qt_condition(
                    lambda: not window.isVisible() and not window.runtime_heartbeat_timer.isActive()
                )
                self.assertTrue(closed, "SimMainWindow 没有在超时前关掉")
                save_app_config.assert_called_once()
                for name, dialog in dialogs.items():
                    with self.subTest(dialog=name):
                        dialog.assert_not_called()
            finally:
                if not closed:
                    # 断言失败时也在替身还在的时候关窗，避免真的写配置文件或留下定时器。
                    window.close()
                    wait_for_qt_condition(lambda: not window.runtime_heartbeat_timer.isActive())


class SetupSimPanelTests(unittest.TestCase):
    """``SimMainWindow._setup_sim_panel``：把 SIM 面板装进已有容器，控件挂到宿主的 ``self.ui`` 上。"""

    @classmethod
    def setUpClass(cls):
        cls.app = _qt_app()

    def test_existing_name_on_host_ui_raises(self):
        host = types.SimpleNamespace(ui=types.SimpleNamespace(btn_sCMOS_refresh=object()))
        panel = QtWidgets.QWidget()
        self.addCleanup(panel.close)
        with self.assertRaises(RuntimeError) as caught:
            SimMainWindow._setup_sim_panel(host, panel)
        self.assertIn("btn_sCMOS_refresh", str(caught.exception))

    def test_designer_layout_widgets_are_skipped(self):
        # 宿主没有这些名字：除 layoutWidget* 外全部挂上，layoutWidget* 不挂。
        host = types.SimpleNamespace(ui=types.SimpleNamespace())
        panel = QtWidgets.QWidget()
        self.addCleanup(panel.close)
        sim_ui = SimMainWindow._setup_sim_panel(host, panel)
        layout_widgets = [name for name in vars(sim_ui) if DESIGNER_LAYOUT_WIDGET.fullmatch(name)]
        self.assertTrue(layout_widgets)
        for name, value in vars(sim_ui).items():
            with self.subTest(attr=name):
                if name in layout_widgets:
                    self.assertFalse(hasattr(host.ui, name))
                else:
                    self.assertIs(getattr(host.ui, name), value)

        # 宿主已有同名的 layoutWidget*（微流控表单就有）：不算重名，也不覆盖。
        existing = {name: object() for name in layout_widgets}
        host = types.SimpleNamespace(ui=types.SimpleNamespace(**existing))
        other_panel = QtWidgets.QWidget()
        self.addCleanup(other_panel.close)
        SimMainWindow._setup_sim_panel(host, other_panel)
        for name, value in existing.items():
            with self.subTest(existing=name):
                self.assertIs(getattr(host.ui, name), value)


class SimMainWindowPathAndStyleTests(unittest.TestCase):
    def test_project_root_and_raw_stack_default_folder_match_pre_split_definition(self):
        self.assertEqual(window_helpers.PROJECT_ROOT, PROJECT_ROOT)
        # 搬家前（提交 272017c）control_wangbo/main.py 的定义：
        #   PROJECT_ROOT = Path(__file__).resolve().parents[3]
        #   SIM_RAW_STACK_DEFAULT_FOLDER = PROJECT_ROOT / "data" / "sim_9frames"
        # 按原文件位置照原公式算（只用路径，不导入它）。
        legacy_project_root = LEGACY_MAIN_PATH.resolve().parents[3]
        self.assertEqual(legacy_project_root, PROJECT_ROOT)
        self.assertEqual(window_helpers.SIM_RAW_STACK_DEFAULT_FOLDER, legacy_project_root / "data" / "sim_9frames")

    def test_load_window_style_replaces_root_placeholder(self):
        raw = WINDOW_STYLE_PATH.read_text(encoding="utf-8")
        self.assertIn("#__ROOT__", raw)
        styled = load_window_style("X")
        self.assertEqual(styled, raw.replace("__ROOT__", "X"))
        self.assertNotIn("__ROOT__", styled)
        self.assertIn("#X ", styled)


if __name__ == "__main__":
    unittest.main()
