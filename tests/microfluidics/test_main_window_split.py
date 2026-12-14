"""微流控主窗口 ``MainWindow`` 在第一步拆分后的结构测试。

作用：
    SIM 部分搬进共用的 ``sim_control.main_window.SimMainWindow`` 后，微流控主窗口
    ``control_wangbo.main.MainWindow(SimMainWindow)`` 只剩微流控那一列。这里钉住两边的衔接：
        - 继承关系；``main.py`` 里自己修饰的槽和继承来的 SIM 槽都登记在 ``MainWindow`` 的元对象里；
        - 共用样式表 ``window_style.qss`` 与微流控表单根对象上的样式表（换根名字后）完全相同；
        - 两边算出的仓库根相同；
        - 构造真实的 ``MainWindow()``：SIM 面板控件挂在 ``self.ui`` 上且都在 ``panel_sim`` 之下，
          ``panel_sim`` 仍在微流控两列布局里；
        - 微流控覆盖的系统钩子（关窗要等的线程、卡顿日志里的操作和队列计数）。

协作关系：
    上游：``unittest``、``unittest.mock``、PyQt5 真实 QApplication（offscreen）。
    下游：``control_wangbo.main``（微流控主窗口）、``sim_control.main_window``、``sim_control.ui_sim_main_panel``。

维护要点：
    - 构造主窗口时不碰真实硬件、不写受跟踪文件：仿真配置；``load_app_config``/``save_app_config``、
      高速相机 SDK ``mvsdk`` 和串口枚举 ``QSerialPortInfo`` 用 ``patch_main_window_global`` 换成替身；
      弹窗换成 Mock。
    - ROI 记录目录按 ``main.py`` 的 ``__file__`` 定位：测试把它指到临时目录，
      不在源码目录里建当天的 ROI 记录文件夹。
"""

from __future__ import annotations

import contextlib
import importlib
import os
import re
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest import mock

# 主窗口在 offscreen 平台上构造，不在桌面上弹出；外部已指定平台时不覆盖（与 test_system_launcher.py 相同）。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import QtCore, QtWidgets  # noqa: E402
from PyQt5.QtCore import QMetaMethod  # noqa: E402

from sim_control.main_window import SimMainWindow  # noqa: E402
from sim_control.main_window import helpers as window_helpers  # noqa: E402
from sim_control.models import AppConfig, BackendConfig  # noqa: E402
from sim_control.ui_sim_main_panel import Ui_panel_sim  # noqa: E402
from tests.sim_main_window_support import wait_for_qt_condition  # noqa: E402

from .main_window_support import patch_main_window_global  # noqa: E402


PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONTROL_ROOT = PROJECT_ROOT / "systems" / "microfluidics" / "control_wangbo"
CELLSORTING_UI_PATH = CONTROL_ROOT / "CellSorting_ui.ui"
WINDOW_STYLE_PATH = PROJECT_ROOT / "sim_control" / "main_window" / "window_style.qss"

# ``control_wangbo/main.py`` 导入时会 ``import MCUTriggerThread`` 等同目录扁平模块；
# 测试机器可能缺少对应硬件 SDK，用空模块占位让 import 成功。
for _name in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
    sys.modules.setdefault(_name, types.ModuleType(_name))

# Designer 自动起名的布局容器（layoutWidget、layoutWidget1……），两份表单都有，挂到 self.ui 时跳过。
DESIGNER_LAYOUT_WIDGET = re.compile(r"layoutWidget\d*")
# PyQt5 5.15 的 ``pyqtSlot`` 给被修饰函数加的属性：每个重载一个签名。
PYQT_SLOT_MARKER = "__pyqtSignature__"
# 构造时启动的一次性后台线程（高速相机/串口枚举等）；引用都清空后才算启动完成。
STARTUP_THREAD_ATTRS = (
    "_legacy_camera_refresh_thread", "_sim_device_refresh_thread", "_main_daq_refresh_thread",
    "_sim_hardware_command_thread", "_sim_camera_apply_thread",
)
HEARTBEAT_QUEUE_KEYS = ("legacy_camera", "mcu", "legacy_camera_refresh", "recognition_dropped")


def _meta_signatures(meta, method_type, start=0):
    """元对象里某一类方法（槽或信号）的 C++ 签名集合。"""
    return {
        bytes(meta.method(index).methodSignature()).decode()
        for index in range(start, meta.methodCount())
        if meta.method(index).methodType() == method_type
    }


def _slot_signatures(attr, func):
    """PyQt 给这个 ``@pyqtSlot`` 函数登记的槽签名：放进一个只有它的临时 QObject 子类里读元对象。"""
    probe = type("_SlotProbe", (QtCore.QObject,), {attr: func})
    meta = probe.staticMetaObject
    return _meta_signatures(meta, QMetaMethod.Slot, start=meta.methodOffset())


class _NoSerialPorts:
    """串口枚举替身：不查询本机串口。"""

    @staticmethod
    def availablePorts():
        return []


class MainWindowSplitTests(unittest.TestCase):
    """微流控主窗口与共用 SIM 主界面的衔接。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance()
        if cls.app is None:
            cls.app = QtWidgets.QApplication([])
        cls.main = importlib.import_module("control_wangbo.main")

    @contextlib.contextmanager
    def _main_window(self):
        """构造真实的微流控主窗口，测完在替身仍生效时关掉。"""
        config = AppConfig(backend=BackendConfig(simulation_mode=True))
        fake_mvsdk = types.ModuleType("mvsdk")
        fake_mvsdk.CameraEnumerateDevice = lambda: []
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch_main_window_global("load_app_config", return_value=config))
            stack.enter_context(patch_main_window_global("save_app_config"))
            stack.enter_context(patch_main_window_global("mvsdk", fake_mvsdk))
            stack.enter_context(patch_main_window_global("QSerialPortInfo", _NoSerialPorts))
            control_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
            control_dir = control_dir / "control_wangbo"
            control_dir.mkdir()
            stack.enter_context(mock.patch.object(self.main, "__file__", str(control_dir / "main.py")))
            dialogs = [
                stack.enter_context(mock.patch.object(QtWidgets.QMessageBox, name))
                for name in ("information", "warning", "critical", "question")
            ]
            window = self.main.MainWindow()
            try:
                self.assertTrue(window.sim_app_config.backend.simulation_mode)
                self.assertTrue(wait_for_qt_condition(
                    lambda: all(getattr(window, attr, None) is None for attr in STARTUP_THREAD_ATTRS), 8
                ))
                yield window
            finally:
                window.close()
                closed = wait_for_qt_condition(
                    lambda: not window.isVisible() and not window.runtime_heartbeat_timer.isActive(), 8
                )
            self.assertTrue(closed, "微流控主窗口没有在测试结束前关掉")
            for dialog in dialogs:
                dialog.assert_not_called()

    def test_daq_red_laser_label_is_638(self):
        with self._main_window() as window:
            self.assertEqual(window.ui.lbl_main_daq_laser_red.text(), "Laser 638")
            self.assertFalse(hasattr(window.ui, "cmb_main_red_laser"))

    def test_main_window_is_a_sim_main_window(self):
        self.assertTrue(issubclass(self.main.MainWindow, SimMainWindow))

    def test_own_and_inherited_decorated_slots_are_registered(self):
        # 先确认 PyQt5 的标记属性名，否则下面的扫描什么也找不到也会通过。
        def probe_slot(self):
            return None

        self.assertTrue(hasattr(QtCore.pyqtSlot()(probe_slot), PYQT_SLOT_MARKER))
        window_cls = self.main.MainWindow
        registered = _meta_signatures(window_cls.staticMetaObject, QMetaMethod.Slot)
        found = []
        for cls in window_cls.__mro__:
            if not cls.__module__.startswith(("control_wangbo.main", "sim_control.main_window")):
                continue
            for attr, value in vars(cls).items():
                if isinstance(value, types.FunctionType) and hasattr(value, PYQT_SLOT_MARKER):
                    found.append((cls, attr, value))
        owners = {cls for cls, _attr, _func in found}
        self.assertIn(window_cls, owners)
        self.assertIn(SimMainWindow, owners)
        self.assertTrue(any(cls not in (window_cls, SimMainWindow) for cls in owners))
        for cls, attr, func in found:
            with self.subTest(slot=f"{cls.__module__}.{cls.__name__}.{attr}"):
                expected = _slot_signatures(attr, func)
                self.assertTrue(expected)
                self.assertEqual(sorted(expected - registered), [])

    def test_shared_window_style_matches_cellsorting_root_style_sheet(self):
        root = ET.parse(CELLSORTING_UI_PATH).getroot()
        form = root.find("widget")
        self.assertEqual(form.get("name"), "Single_Cell_Sorting")
        style_sheets = [
            prop.find("string").text for prop in form.findall("property") if prop.get("name") == "styleSheet"
        ]
        self.assertEqual(len(style_sheets), 1)
        self.assertIn("#Single_Cell_Sorting", style_sheets[0])
        self.assertEqual(
            WINDOW_STYLE_PATH.read_text(encoding="utf-8"),
            style_sheets[0].replace("#Single_Cell_Sorting", "#__ROOT__"),
        )

    def test_project_root_matches_sim_main_window_helpers(self):
        self.assertEqual(self.main.PROJECT_ROOT, window_helpers.PROJECT_ROOT)

    def test_sim_panel_is_mounted_in_panel_sim_inside_two_column_layout(self):
        reference_host = QtWidgets.QWidget()
        reference = Ui_panel_sim()
        reference.setupUi(reference_host)
        sim_names = [name for name in vars(reference) if not DESIGNER_LAYOUT_WIDGET.fullmatch(name)]
        self.assertTrue(sim_names)
        with self._main_window() as window:
            panel = window.ui.panel_sim

            def under_panel(obj):
                node = obj.parent()
                while node is not None:
                    if node is panel:
                        return True
                    node = node.parent()
                return False

            for name in sim_names:
                with self.subTest(sim_attr=name):
                    self.assertTrue(hasattr(window.ui, name))
                    value = getattr(window.ui, name)
                    self.assertIsInstance(value, QtCore.QObject)
                    self.assertTrue(under_panel(value))
            # 共用 SIM 面板装进的就是微流控表单里那个 panel_sim 容器，它仍在两列布局里。
            self.assertIs(panel.layout(), window.ui.layout_sim_panel)
            self.assertGreaterEqual(window.ui.layout_main_columns.indexOf(panel), 0)

    def test_microfluidics_hooks_report_legacy_camera_refresh_thread(self):
        with self._main_window() as window:
            self.assertIsNone(window._legacy_camera_refresh_thread)
            self.assertEqual(window._system_busy_threads(), (window._legacy_camera_refresh_thread,))
            self.assertIsNone(window._system_heartbeat_operation())
            self.assertEqual(sorted(window._system_heartbeat_queues()), sorted(HEARTBEAT_QUEUE_KEYS))

            # 枚举线程引用非空（只看引用、不看 isRunning）：关窗要等它，卡顿日志记成高速相机枚举。
            pending_thread = object()
            window._legacy_camera_refresh_thread = pending_thread
            try:
                self.assertEqual(window._system_busy_threads(), (pending_thread,))
                self.assertEqual(window._system_heartbeat_operation(), "legacy_camera_refresh")
                self.assertEqual(sorted(window._system_heartbeat_queues()), sorted(HEARTBEAT_QUEUE_KEYS))
            finally:
                window._legacy_camera_refresh_thread = None


if __name__ == "__main__":
    unittest.main()
