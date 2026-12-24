"""微流控主窗口的 Load / Save（第二步 C5）。

作用：
    真实的微流控 ``MainWindow``（仿真后端、替身硬件，用 ``test_main_window_hooks_integration`` 的环境），
    经共用 ``SimMainWindow`` 的 Load/Save，检查微流控这一侧：

    - 身份未知的老参数文件（拆分前共用的 ``lastConfiguration.json``，没有 ``sim_control`` 段）微流控接受：
      微流控参数经钩子应用到控件并发给图像处理线程，保存路径和 SIM 相机界面值也回填；
    - 参数不合法（核尺寸 0、字符串、NaN、越界）整份拒绝：控件、发给图像处理线程的参数、配置都没变，不弹“成功”；
    - Save 导出的文件里 ``system_settings`` 是 51 项现名键（不带旧键名），导出再 Load 能原样恢复；
    - v25 配置里带不合法的 ``system_settings`` 同样整份拒绝。

维护要点：
    - 环境类和替身从 ``test_main_window_hooks_integration`` 导入（fixture 要连同依赖一起导入）。
    - 对话框替换见 ``tests/load_save_support.py`` 的说明：``_choose_settings_file`` 和 ``_show_settings_message``。
    - 写盘经 ``harness.save_app_config``（替身）：用它收到的快照核对最终快照。
"""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
from unittest import mock

import pytest

from sim_control.config_store import app_config_to_dict
from sim_control.main_window import SimMainWindow
from sim_control.models import AppConfig
from systems.microfluidics.settings_schema import MICROFLUIDICS_SETTINGS
from tests.load_save_support import REAL_SAVE_APP_CONFIG
from tests.sim_main_window_support import wait_for_qt_condition

from .test_main_window_hooks_integration import app, harness, legacy_main  # noqa: F401  (fixtures)


class Dialogs:
    """选文件对话框和提示框的替身：记下每条提示。"""

    def __init__(self):
        self.paths: list[str] = []
        self.messages: list[tuple[str, str, str]] = []

    def levels(self):
        return [level for level, _title, _text in self.messages]

    def texts(self):
        return [text for _level, _title, text in self.messages]


@pytest.fixture
def dialogs():
    recorder = Dialogs()

    def choose(_self, *, save):
        return recorder.paths.pop(0) if recorder.paths else ""

    def show(_self, level, title, text):
        recorder.messages.append((level, title, text))

    with mock.patch.object(SimMainWindow, "_choose_settings_file", choose), \
            mock.patch.object(SimMainWindow, "_show_settings_message", show):
        yield recorder


class SentParameters:
    """记下窗口每次发给图像处理线程的参数（普通函数当槽）。"""

    def __init__(self, window):
        self.items: list[dict] = []
        window.signal_sendImageProcessingPara.connect(self.record)

    def record(self, parameters):
        self.items.append(dict(parameters))


def wait_idle(window):
    assert wait_for_qt_condition(
        lambda: window._settings_op is None and window._load_session is None, 8,
    ), "Load/Save 没有按时结束"


def parameters_ui(window) -> dict:
    ui = window.ui
    return {
        "capture_time": ui.spb_triggerCapture_time.value(),
        "threshold": ui.spb_threshold_Bi.value(),
        "min_area": ui.spb_minArea.value(),
        "release_x": ui.spb_cellFlowThroughROI_X.value(),
        "kernel": window.sCMOS_morphologyKernel.shape[0],
    }


def write_json(path: Path, payload) -> str:
    text = json.dumps(payload, ensure_ascii=False, allow_nan=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


def snapshots_written(harness):
    """后台写盘线程交给写盘替身的配置快照（按时间顺序）。"""
    return [call.args[0] for call in harness.save_app_config.call_args_list]


def test_old_params_file_without_sim_control_is_accepted_by_microfluidics(harness, dialogs, tmp_path):
    window = harness.build_window()
    sent = SentParameters(window)
    folder = tmp_path / "images"
    legacy = {
        "spb_triggerCapture_time": 7,
        "spb_threshold_Bi": 90,
        "spb_minArea": 150,
        "spb_releaseROI_X": 12,
        "sim_save_folder": str(folder),
        "sim_save_suffix": "oldfile",
        "sim_save_start_number": 4,
        "spb_sCMOS_pixelWidth": 1152,
        "spb_sCMOS_pixelHeight": 1152,
        "spb_sCMOS_exposureTime": 30,
    }
    dialogs.paths.append(write_json(tmp_path / "lastConfiguration.json", legacy))
    before = len(sent.items)

    window.btn_loadConfigureSettings_function()
    wait_idle(window)

    assert dialogs.levels() == ["information"], dialogs.messages
    assert "已加载" in dialogs.texts()[0]
    values = parameters_ui(window)
    assert (values["capture_time"], values["threshold"], values["min_area"], values["release_x"]) == (7, 90, 150, 12)
    # 微流控参数经钩子应用，并发给了图像处理线程。
    assert len(sent.items) > before
    assert sent.items[-1]["threshold_Bi"] == 90 and sent.items[-1]["minArea"] == 150
    # 保存路径和 SIM 相机界面值回填。
    assert window.ui.edit_main_savePath_prefix.text() == "oldfile"
    assert window.ui.spb_main_savePath_startNumber.value() == 4
    assert window.ui.cmb_sCMOS_imageSize.currentText() == "1152 x 1152"
    assert window.ui.spb_sCMOS_exposureTime.value() == 30
    assert window.sim_app_config.camera.roi_width == 1152
    # 没有 SIM 候选：写盘线程没暂停过，最终快照里是新的微流控参数和保存路径。
    assert not window._config_writer.paused
    snapshot = snapshots_written(harness)[-1]
    assert snapshot.system_settings["spb_triggerCapture_time"] == 7
    assert snapshot.save.suffix == "oldfile"
    # 老参数文件不写 lastConfiguration.json。
    assert not (harness.control_dir / "lastConfiguration.json").exists()


def test_old_file_whose_camera_values_cannot_be_filled_back_is_rejected_whole(harness, dialogs, tmp_path):
    """旧相机值回填要用的换算（``_compute_legacy_camera_control_values``）出错：整份拒绝，控件、配置、写盘都不动。"""
    window = harness.build_window()
    sent = SentParameters(window)
    before_ui = parameters_ui(window)
    before_config = app_config_to_dict(window.sim_app_config)
    version = window._config_writer.latest_version
    payload = {"spb_triggerCapture_time": 9, "sim_save_suffix": "should-not-apply", "spb_sCMOS_pixelWidth": 1152,
               "spb_sCMOS_pixelHeight": 1152, "spb_sCMOS_exposureTime": 30}
    dialogs.paths.append(write_json(tmp_path / "old.json", payload))

    with mock.patch.object(SimMainWindow, "_compute_legacy_camera_control_values", side_effect=ValueError("换算出错")):
        window.btn_loadConfigureSettings_function()
        wait_idle(window)

    assert dialogs.levels() == ["warning"], dialogs.messages
    assert "设置里的值没法回填到界面" in dialogs.texts()[0]
    assert "已加载" not in dialogs.texts()[0]
    assert parameters_ui(window) == before_ui
    assert window.ui.edit_main_savePath_prefix.text() != "should-not-apply"
    assert app_config_to_dict(window.sim_app_config) == before_config
    assert sent.items == []
    assert window._config_writer.latest_version == version
    assert not window._config_writer.paused


@pytest.mark.parametrize(
    "label, patch",
    [
        ("核尺寸 0", {"spb_sCMOS_morphologyKernel_size": 0}),
        ("字符串", {"spb_minArea": "abc"}),
        ("NaN", {"spb_exposureTime": float("nan")}),
        ("越界", {"spb_threshold_Bi": 100000}),
        ("布尔", {"spb_triggerCapture_time": True}),
    ],
)
def test_invalid_microfluidics_parameters_reject_the_whole_old_file(harness, dialogs, tmp_path, label, patch):
    window = harness.build_window()
    sent = SentParameters(window)
    before_ui = parameters_ui(window)
    before_config = app_config_to_dict(window.sim_app_config)
    version = window._config_writer.latest_version
    payload = {"spb_triggerCapture_time": 9, "sim_save_suffix": "should-not-apply", **patch}
    dialogs.paths.append(write_json(tmp_path / "old.json", payload))

    window.btn_loadConfigureSettings_function()
    wait_idle(window)

    assert dialogs.levels() == ["warning"], (label, dialogs.messages)
    assert "已加载" not in dialogs.texts()[0]
    assert parameters_ui(window) == before_ui
    assert window.ui.edit_main_savePath_prefix.text() != "should-not-apply"
    assert app_config_to_dict(window.sim_app_config) == before_config
    assert sent.items == [], "参数不合法时不该发微流控参数"
    assert window._config_writer.latest_version == version
    assert not window._config_writer.paused


def test_v25_config_with_invalid_system_settings_is_rejected(harness, dialogs, tmp_path):
    window = harness.build_window()
    sent = SentParameters(window)
    before_ui = parameters_ui(window)
    config = AppConfig(system_settings={"spb_sCMOS_morphologyKernel_size": 0, "spb_minArea": 150})
    dialogs.paths.append(write_json(tmp_path / "v25.json", app_config_to_dict(config)))

    window.btn_loadConfigureSettings_function()
    wait_idle(window)

    assert dialogs.levels() == ["warning"], dialogs.messages
    assert parameters_ui(window) == before_ui
    assert sent.items == []


def test_save_exports_current_names_and_load_restores_them(harness, dialogs, tmp_path):
    window = harness.build_window()
    harness.save_app_config.side_effect = lambda config, path=None: REAL_SAVE_APP_CONFIG(config, path)
    window.ui.spb_triggerCapture_time.setValue(11)
    window.ui.spb_threshold_Bi.setValue(77)
    export = tmp_path / "export" / "mine.json"
    dialogs.paths.append(str(export))

    window.btn_saveConfigureSettings_function()
    wait_idle(window)

    assert dialogs.levels() == ["information"], dialogs.messages
    exported = json.loads(export.read_text(encoding="utf-8"))
    current_names = [spec.key for spec in MICROFLUIDICS_SETTINGS]
    assert len(current_names) == 57
    assert list(exported["system_settings"]) == current_names
    assert exported["system_settings"]["spb_triggerCapture_time"] == 11
    legacy_names = {key for spec in MICROFLUIDICS_SETTINGS for key in spec.fallback_keys}
    assert (legacy_names - set(current_names)).isdisjoint(exported["system_settings"])
    # 运行中配置的路径不变。
    assert window.sim_app_config.config_path == harness.base_config.config_path
    harness.save_app_config.reset_mock()

    # 改掉两个控件，再 Load 导出的文件：恢复成导出时的值，参数也发给了图像处理线程。
    window.ui.spb_triggerCapture_time.setValue(3)
    window.ui.spb_threshold_Bi.setValue(5)
    sent = SentParameters(window)
    dialogs.messages.clear()
    dialogs.paths.append(str(export))
    window.btn_loadConfigureSettings_function()
    wait_idle(window)
    assert dialogs.levels() == ["information"], dialogs.messages
    assert window.ui.spb_triggerCapture_time.value() == 11
    assert window.ui.spb_threshold_Bi.value() == 77
    assert sent.items and sent.items[-1]["threshold_Bi"] == 77
    harness.save_app_config.reset_mock()
