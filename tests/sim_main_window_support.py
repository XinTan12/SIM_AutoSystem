"""测试共用 SIM 主界面（``sim_control.main_window``）时用的工具。

- ``patch_window_global``：在 ``sim_control.main_window`` 的各个模块里同时替换同一个模块级名字。
  搬家前 SIM 方法都在 ``control_wangbo/main.py`` 一个模块里，测试写 ``mock.patch.object(main, name)``
  就能替换它们用到的全局名字；现在方法分散在多个混入类模块里，同一个名字（例如 ``save_app_config``）
  会被几个模块分别导入，必须一起替换，且共用同一个替身，断言才和搬家前一致。
- 字体、下拉框文字宽度和等待工具：原在 ``tests/microfluidics/test_ui_regressions.py``，
  根目录的测试不能导入微流控目录下的模块，所以搬到这里。

本模块不导入 ``control_wangbo`` 或 ``systems`` 下的系统专用代码（``tests/`` 根目录的边界规则）。
"""

from __future__ import annotations

import contextlib
import importlib
import os
import pkgutil
import sys
import time
from pathlib import Path
from types import ModuleType
from unittest import mock

from PyQt5 import QtGui, QtTest, QtWidgets

import sim_control.main_window as _window_package


def window_modules() -> list[ModuleType]:
    """``sim_control.main_window`` 包本身及其下全部模块（已导入的模块对象）。"""
    names = [_window_package.__name__] + [
        f"{_window_package.__name__}.{info.name}" for info in pkgutil.iter_modules(_window_package.__path__)
    ]
    return [importlib.import_module(name) for name in names]


@contextlib.contextmanager
def patch_window_global(name: str, new=mock.DEFAULT, *, extra_modules=(), **kwargs):
    """在定义了 ``name`` 的每个窗口模块里换成同一个替身，退出时全部还原。

    用法与 ``mock.patch.object(module, name, ...)`` 相同：不给 ``new`` 时新建 ``MagicMock``，
    ``side_effect``、``return_value`` 等关键字参数照传；``autospec=True`` 按第一个模块里的原对象建。
    ``extra_modules`` 是还要一起替换的模块（对象或模块名），例如微流控测试里的 ``control_wangbo.main``。
    没有任何模块定义这个名字时报错：说明测试替换的名字已经不存在，替换不会生效。
    """
    modules = window_modules() + [
        importlib.import_module(module) if isinstance(module, str) else module for module in extra_modules
    ]
    targets = []
    for module in modules:
        if name in vars(module) and module not in targets:
            targets.append(module)
    if not targets:
        raise AttributeError(f"sim_control.main_window 的模块里没有模块级名字 {name!r}")
    if new is mock.DEFAULT:
        if kwargs.pop("autospec", False):
            new = mock.create_autospec(getattr(targets[0], name), **kwargs)
        else:
            new = mock.MagicMock(**kwargs)
    elif kwargs:
        raise TypeError("给了 new 就不能再给 MagicMock 的关键字参数")
    with contextlib.ExitStack() as stack:
        for module in targets:
            stack.enter_context(mock.patch.object(module, name, new))
        yield new


def load_windows_gui_fonts():
    """Use the Windows font metrics in offscreen layout checks."""
    if sys.platform != "win32":
        return
    font_root = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts"
    for name in (
        "segoeui.ttf", "segoeuib.ttf", "arial.ttf", "arialbd.ttf", "ariali.ttf",
        "arialbi.ttf", "times.ttf", "timesbd.ttf",
    ):
        font_path = font_root / name
        if font_path.is_file():
            QtGui.QFontDatabase.addApplicationFont(str(font_path))


def combo_text_width(combo):
    """下拉框里实际显示文字的区域宽度（像素）。"""
    option = QtWidgets.QStyleOptionComboBox()
    combo.initStyleOption(option)
    return combo.style().subControlRect(
        QtWidgets.QStyle.CC_ComboBox, option, QtWidgets.QStyle.SC_ComboBoxEditField, combo,
    ).width()


def wait_for_qt_condition(predicate, timeout_seconds=5.0):
    """处理 Qt 事件直到 ``predicate()`` 为真；超时返回 False。"""
    deadline = time.monotonic() + timeout_seconds
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        QtTest.QTest.qWait(10)
    return True
