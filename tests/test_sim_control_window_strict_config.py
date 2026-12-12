"""独立 SIM 采集 GUI（``SimControlWindow``）严格读取配置的行为测试。

作用：
    钉住方案第二步“验证”里独立 GUI 这一侧的三条：
        1. ``camera.roi_width`` / ``roi_height`` 写成整数值的小数（``2304.0``）：严格读取通过、
           窗口能建、控件值是整数 2304、保存后文件里写回整数 ``2304``（不是 ``2304.0``）。
        2. 带非空 ``save`` 段和 ``system_settings`` 的 v25 配置：读进来、再保存一遍，两段原样不变
           （独立 GUI 不认识 ``system_settings`` 的内容，但不能丢）；Load Config 之后再保存同样不丢。
        3. Load Config 指向的文件不存在：界面上报错，不新建文件，``window.config`` 不变。

协作关系：
    上游：``pytest``、PyQt5（离屏平台）、真实 ``QApplication``。
    下游：``sim_control.gui.SimControlWindow``、``sim_control.config_store``。

维护要点：
    - 本文件在 tests 根目录，只 import ``sim_control``，不 import 任何系统专用代码。
    - 窗口用仿真后端（``simulation_mode=True``），不探测真实硬件；建过的窗口必须等关窗收尾完成。
    - 用 pytest 的 ``tmp_path``（``tests/conftest.py`` 换掉的是 ``tempfile.TemporaryDirectory``）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from PyQt5 import QtWidgets


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sim_control.config_store import (  # noqa: E402
    StrictConfigError,
    app_config_to_dict,
    load_app_config_strict,
    save_app_config,
)
from sim_control.gui import SimControlWindow  # noqa: E402
from sim_control.models import AppConfig, BackendConfig  # noqa: E402
from tests.sim_main_window_support import wait_for_qt_condition  # noqa: E402


# 错误标签没有错误时显示的占位文字（``SimControlWindow`` 初始值）。
NO_ERROR_TEXT = "-"


@pytest.fixture(scope="module")
def qt_app():
    """共用一个 ``QApplication``（已有就复用）。"""
    app = QtWidgets.QApplication.instance()
    if app is None:
        app = QtWidgets.QApplication([])
    return app


@pytest.fixture
def windows(qt_app):
    """登记测试里建的窗口，测试结束时逐个关窗并等收尾完成。"""
    created: list[SimControlWindow] = []
    yield created
    for window in created:
        window.close()
        assert wait_for_qt_condition(
            lambda w=window: w._close_ready and not w.runtime_heartbeat_timer.isActive()
        ), "SimControlWindow 没有在测试收尾前完成关闭"


def _write_v25(path: Path, mutate=None) -> dict:
    """用仿真后端写一份合法的 v25 配置；``mutate(payload)`` 可改字典后再写回。返回写入的字典。"""
    save_app_config(AppConfig(backend=BackendConfig(simulation_mode=True)), path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    if mutate is not None:
        mutate(payload)
        path.write_text(json.dumps(payload), encoding="utf-8")
    return payload


def _build_window(path: Path, windows: list) -> SimControlWindow:
    """按独立 GUI 入口的写法建窗：先严格读取，再把读到的配置交给窗口。"""
    config = load_app_config_strict(path)
    window = SimControlWindow(config_path=str(path), config=config)
    windows.append(window)
    return window


def test_integral_float_roi_is_normalized_to_int(tmp_path, windows):
    """``roi_width`` 写成 ``2304.0``：能读、能建窗、控件是 2304，保存后文件里是整数 ``2304``。"""
    path = tmp_path / "sim_config.json"

    def mutate(payload):
        payload["camera"]["roi_width"] = 2304.0
        payload["camera"]["roi_height"] = 2304.0

    _write_v25(path, mutate)
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(raw["camera"]["roi_width"], float)  # 前提：文件里确实是小数写法

    window = _build_window(path, windows)

    assert window.spin_roi_width.value() == 2304
    assert window.config.camera.roi_width == 2304
    assert isinstance(window.config.camera.roi_width, int)

    window._save_config_to_disk()

    assert window.lbl_current_error.text() == NO_ERROR_TEXT
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["camera"]["roi_width"] == 2304
    assert type(saved["camera"]["roi_width"]) is int
    assert type(saved["camera"]["roi_height"]) is int


def test_save_and_system_settings_survive_load_and_save(tmp_path, windows):
    """非空 ``save`` 段和 ``system_settings`` 经“读 → 保存”“Load Config → 保存”都原样不变。"""
    path = tmp_path / "sim_config.json"
    save_section = {
        "folder": "D:/sim_data/独立GUI",
        "suffix": "_keep",
        "start_number": 7,
        "next_number": 42,
    }
    system_settings = {"keep": 1, "nested": {"list": [1, 2.5, "x"], "flag": True}}

    def mutate(payload):
        payload["save"] = dict(save_section)
        payload["system_settings"] = json.loads(json.dumps(system_settings))

    _write_v25(path, mutate)
    window = _build_window(path, windows)

    window._save_config_to_disk()

    assert window.lbl_current_error.text() == NO_ERROR_TEXT
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["save"] == save_section
    assert saved["system_settings"] == system_settings

    # Load Config 也走严格读取：从磁盘重读后再保存，两段同样不丢。
    window._load_config_from_disk()
    assert window.lbl_current_error.text() == NO_ERROR_TEXT
    assert window.config.save.next_number == 42
    assert window.config.system_settings == system_settings
    window._save_config_to_disk()

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["save"] == save_section
    assert saved["system_settings"] == system_settings
    # 其余顶层键没因此多出或丢失。
    assert set(saved) == set(app_config_to_dict(window.config))


def test_load_config_with_missing_file_reports_error_and_keeps_config(tmp_path, windows):
    """Load Config 指向的文件被删掉了：报错、不新建文件、``window.config`` 和控件不变。"""
    path = tmp_path / "sim_config.json"
    _write_v25(path)
    window = _build_window(path, windows)
    original_config = window.config
    original_width = window.spin_roi_width.value()
    path.unlink()
    assert list(tmp_path.iterdir()) == []

    window._load_config_from_disk()

    assert window.lbl_current_error.text() != NO_ERROR_TEXT
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []  # 没有新建配置，也没有残留的临时文件
    assert window.config is original_config
    assert window.spin_roi_width.value() == original_width


def test_strict_read_rejects_roi_width_beyond_32_bit_before_building_the_window(tmp_path):
    """``camera.roi_width = 2**40``：严格读取就拒绝（QSpinBox 只收 32 位整数），不会读到建窗才抛 OverflowError。"""
    path = tmp_path / "sim_config.json"

    def mutate(payload):
        payload["camera"]["roi_width"] = 2**40

    _write_v25(path, mutate)

    with pytest.raises(StrictConfigError) as caught:
        load_app_config_strict(path)

    assert caught.value.kind == "bad_fields"
    assert "camera.roi_width" in "\n".join(caught.value.reasons)
    assert "32 位" in "\n".join(caught.value.reasons)


def test_load_config_with_roi_width_beyond_32_bit_reports_error_and_keeps_config(tmp_path, windows):
    """Load Config 指向的文件里 ``roi_width = 2**40``：整份拒绝，``window.config`` 和控件不变。"""
    path = tmp_path / "sim_config.json"
    _write_v25(path)
    window = _build_window(path, windows)
    original_config = window.config
    original_width = window.spin_roi_width.value()
    bad = json.loads(path.read_text(encoding="utf-8"))
    bad["camera"]["roi_width"] = 2**40
    path.write_text(json.dumps(bad), encoding="utf-8")

    window._load_config_from_disk()

    assert window.lbl_current_error.text() != NO_ERROR_TEXT
    assert window.config is original_config
    assert window.spin_roi_width.value() == original_width


def test_load_config_refuses_a_pinned_path_that_became_a_symlink(tmp_path, windows, monkeypatch):
    """窗口绑定的固定路径变成符号链接：Load Config 不跟随链接去读别处，报错，``window.config`` 和控件不变。

    本机建不了符号链接：``os.lstat`` 对该路径返回带 ``S_IFLNK`` 的结果；磁盘上仍是一份合法配置，
    所以没有“不跟随”的话，Load 会读成功。
    """
    import os
    import stat

    path = tmp_path / "sim_config.json"
    _write_v25(path)
    window = _build_window(path, windows)
    original_config = window.config
    original_width = window.spin_roi_width.value()
    window.spin_roi_width.setValue(original_width - 2)  # 控件上的未保存改动：Load 失败时不能被盖掉
    edited_width = window.spin_roi_width.value()

    real_lstat = os.lstat

    def fake_lstat(target, *args, **kwargs):
        result = real_lstat(target, *args, **kwargs)
        if os.path.normcase(os.fspath(target)) != os.path.normcase(str(path)):
            return result
        return os.stat_result(
            (
                stat.S_IFLNK | 0o777, result.st_ino, result.st_dev, result.st_nlink, result.st_uid,
                result.st_gid, result.st_size, int(result.st_atime), int(result.st_mtime), int(result.st_ctime),
            )
        )

    monkeypatch.setattr(os, "lstat", fake_lstat)

    window._load_config_from_disk()

    assert window.lbl_current_error.text() != NO_ERROR_TEXT
    assert "符号链接" in window.lbl_current_error.text()
    assert window.config is original_config
    assert window.spin_roi_width.value() == edited_width
