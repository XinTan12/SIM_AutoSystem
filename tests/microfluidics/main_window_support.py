"""微流控主窗口测试的共用工具。

``patch_main_window_global`` 同时替换 ``control_wangbo.main`` 和共用 SIM 主界面
（``sim_control.main_window``）各模块里的同名全局名字：微流控主窗口 ``MainWindow`` 继承
``SimMainWindow``，一次操作可能先后走到两边的代码。
"""

from __future__ import annotations

from unittest import mock

from tests.sim_main_window_support import patch_window_global


def patch_main_window_global(name: str, new=mock.DEFAULT, **kwargs):
    """用法同 ``tests.sim_main_window_support.patch_window_global``，另外也替换 ``control_wangbo.main``。"""
    return patch_window_global(name, new, extra_modules=("control_wangbo.main",), **kwargs)
