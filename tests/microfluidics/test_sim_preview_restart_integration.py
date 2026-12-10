"""微流控主窗口里与 SIM 预览、参数文件相关的几条测试（从 ``tests/test_sim_preview_restart.py`` 拆出）。

作用：
    ``tests/test_sim_preview_restart.py`` 在 ``tests/`` 根目录测共用 SIM 主界面 ``SimMainWindow``；
    下面三条要看微流控代码才能测，所以放在这里，测试名和断言与搬家前相同：
        1. ``control_wangbo/main.py`` 的参数文件 ``lastConfiguration.json`` 默认放在模块所在目录，
           不随启动时的工作目录变；
        2. 参数文件方法（``collect_current_settings``、``load_configure_settings``，第一步仍留在
           微流控 ``MainWindow``）和高速相机参数 ``update_image_processing_para`` 不再含已删除的
           SIM 相机灰度上限 ``spb_sCMOS_displayGray_max``；
        3. 微流控旧 sCMOS 线程（``sCMOSCameraThread``）的 ROI 预览按 uint16 全量程压到 8 位。

协作关系：
    上游：``unittest``、``importlib``、``inspect``、``numpy``、PyQt5；``tests/microfluidics/__init__.py``
          把 ``control_wangbo`` 所在目录放进 ``sys.path``。
    下游：``control_wangbo.main.MainWindow``、``control_wangbo/main.py`` 源码、
          ``sCMOSCameraThread.ImageProcessor``。

维护要点：
    - 和搬家前一样，导入 ``control_wangbo.main`` 前给 ``MCUTriggerThread`` / ``mvsdk`` /
      ``FastCameraThread`` 注入空 stub（缺厂商 SDK 的机器上也能导入）。
"""

from __future__ import annotations

import importlib
import inspect
import sys
import types
import unittest
from pathlib import Path

import numpy as np
from PyQt5 import QtWidgets


PROJECT_ROOT = Path(__file__).resolve().parents[2]
CONTROL_ROOT = PROJECT_ROOT / "systems" / "microfluidics" / "control_wangbo"

sys.modules.setdefault("MCUTriggerThread", types.ModuleType("MCUTriggerThread"))
sys.modules.setdefault("mvsdk", types.ModuleType("mvsdk"))
sys.modules.setdefault("FastCameraThread", types.ModuleType("FastCameraThread"))


def load_legacy_main_module():
    """导入微流控主窗口模块 ``control_wangbo.main``。"""
    return importlib.import_module("control_wangbo.main")


class SimPreviewRestartTests(unittest.TestCase):
    """微流控主窗口模块里参数文件默认路径的测试（原在根目录同名类中）。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance()
        if cls.app is None:
            cls.app = QtWidgets.QApplication([])

    def test_main_window_uses_module_local_default_configuration_path(self):
        source = (CONTROL_ROOT / "main.py").read_text(encoding="utf-8")

        self.assertIn('default_path = Path(__file__).parent / "lastConfiguration.json"', source)
        self.assertNotIn('default_path = Path(os.getcwd()) / "lastConfiguration.json"', source)


class SimPreviewPollingTests(unittest.TestCase):
    """微流控参数文件方法和旧 sCMOS 线程的显示参数测试（原在根目录同名类中）。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance()
        if cls.app is None:
            cls.app = QtWidgets.QApplication([])

    def test_sim_camera_gray_max_is_absent_from_settings_and_worker_payload(self):
        legacy_main = load_legacy_main_module()
        self.assertNotIn(
            "spb_sCMOS_displayGray_max",
            inspect.getsource(legacy_main.MainWindow.collect_current_settings),
        )
        self.assertNotIn(
            "spb_sCMOS_displayGray_max",
            inspect.getsource(legacy_main.MainWindow.load_configure_settings),
        )
        parameter_source = inspect.getsource(legacy_main.MainWindow.update_image_processing_para)
        self.assertNotIn('sCMOS_para["displayGray_max"]', parameter_source)

    def test_legacy_sim_roi_preview_uses_uint16_full_range(self):
        from sCMOSCameraThread import ImageProcessor

        frame = np.array([[0, 32768, 65535]], dtype=np.uint16)
        displayed = ImageProcessor.convert_16bit_to_8bit(None, frame)

        np.testing.assert_array_equal(displayed, np.array([[0, 127, 255]], dtype=np.uint8))


if __name__ == "__main__":
    unittest.main()
