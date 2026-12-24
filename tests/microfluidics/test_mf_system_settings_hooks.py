"""微流控主窗口的系统参数钩子：``_system_param_keys`` 等 6 个覆盖（第二步 C2）。

作用：
    ``SimMainWindow`` 把本系统配置里的 ``system_settings`` 段交给系统窗口解释，微流控 ``MainWindow``
    覆盖这几个钩子（参数表在 ``systems/microfluidics/settings_schema.py``）：

    - ``_system_param_keys``：51 项参数在旧参数文件里的全部键名（含旧键名），给旧格式识别用；
    - ``_system_settings_checker``：不依赖窗口的检查函数 ``raw -> 错误列表``；
    - ``_validate_system_settings``：检查并解析，有错误整份拒绝，不碰控件、不发信号；
    - ``_apply_system_settings``：只做 setValue / setCurrentIndex 和属性赋值，用解析结果；
    - ``_collect_system_settings``：生成快照时的当前 51 项，键名用参数表现名，不写旧键名。

    测试构造真实的微流控主窗口（仿真后端、替身硬件，用 ``test_main_window_hooks_integration`` 的
    环境），检查：采集 → 解析 → 应用 → 再采集两次相同；核尺寸为 0、字符串、NaN、布尔、越界被拒绝且
    控件和信号都没动；旧键名回退到现名；设备枚举里没有的下拉框序号按现有做法落到 -1；应用时的
    防回环标志和最后一次参数发送；窗口构造和关闭不再读写 ``lastConfiguration.json``。

协作关系：
    上游：pytest、PyQt5；``tests/microfluidics/__init__.py`` 放好 ``sys.path``。
    下游：``control_wangbo.main.MainWindow``、``systems.microfluidics.settings_schema``。
          环境类和替身从 ``test_main_window_hooks_integration`` 导入（fixture 要连同依赖一起导入）。

维护要点：
    - 51 项的样例值按参数表的上下限生成，新增或改参数表时不用改本文件；只有窗口对某项有额外
      归一化（如宽高取 8 / 2 的倍数）时，往返的起点取“应用后再采集”的值。
"""

from __future__ import annotations

import math
from unittest import mock

import pytest
from PyQt5 import QtTest

from systems.microfluidics.settings_schema import MICROFLUIDICS_SETTINGS, parse_microfluidics_settings

from .test_main_window_hooks_integration import app, harness, legacy_main  # noqa: F401  (fixtures)


def sample_raw(index_value: int = 1) -> dict:
    """每一项都取一个在上下限内、又不等于默认值的值。"""
    raw = {}
    for spec in MICROFLUIDICS_SETTINGS:
        if spec.kind == "index":
            raw[spec.key] = index_value
            continue
        low = spec.minimum if spec.minimum is not None else spec.default
        high = spec.maximum if spec.maximum is not None else low + 100
        value = low + (high - low) // 3
        if value == spec.default:
            value = low + (high - low) // 2
        raw[spec.key] = float(value) if spec.kind == "float" else int(value)
    raw["spb_sCMOS_morphologyKernel_size"] = 21  # 核是 n×n 的数组，样例用小一点的
    return raw


def parsed_defaults() -> dict:
    return parse_microfluidics_settings({})[0]


# ---- 不依赖窗口的钩子 ----

def test_system_param_keys_are_current_names_then_legacy_names_in_table_order(legacy_main):
    keys = legacy_main.MainWindow._system_param_keys(object())

    expected = []
    for spec in MICROFLUIDICS_SETTINGS:
        expected.extend([spec.key, *spec.fallback_keys])
    assert list(keys) == list(dict.fromkeys(expected))
    assert isinstance(keys, tuple)
    assert len(keys) == len(set(keys)) == len(set(expected))
    # 旧键名都在（旧参数文件可能只有旧键名）：
    for legacy in (
        "spb_triggerSort_time", "spb_triggerElasticityMeasurement_time", "spb_trappedIntervalTime",
        "spb_sortFrames", "spb_sCMOS_elasticityMeasurementROI_X", "spb_sCMOS_elasticityMeasurementROI_height",
    ):
        assert legacy in keys
    # SIM 相机、保存路径和 sim_control 不属于微流控参数：
    for foreign in ("spb_sCMOS_exposureTime", "sim_save_folder", "sim_control"):
        assert foreign not in keys


def test_system_settings_checker_needs_no_window_and_reports_parse_errors(legacy_main):
    checker = legacy_main.MainWindow._system_settings_checker(object())

    assert callable(checker)
    assert checker({}) == []
    assert checker(sample_raw()) == []
    errors = checker({"spb_sCMOS_morphologyKernel_size": 0, "spb_cameraGain": "12"})
    assert len(errors) == 2
    assert any("spb_sCMOS_morphologyKernel_size" in error for error in errors)
    assert any("spb_cameraGain" in error for error in errors)
    assert checker([]) and checker(None)  # 不是对象


# ---- 采集、往返 ----

def test_collect_writes_the_57_current_names_in_table_order_and_parses_back(harness):
    window = harness.build_window()

    collected = window._collect_system_settings()

    assert list(collected) == [spec.key for spec in MICROFLUIDICS_SETTINGS]
    parsed, errors = parse_microfluidics_settings(collected)
    assert errors == []
    assert parsed == collected
    for legacy in ("sim_control", "sim_save_folder"):
        assert legacy not in collected
    # 核尺寸写的是核的边长；下拉框序号来自当前枚举结果。
    assert collected["spb_sCMOS_morphologyKernel_size"] == window.sCMOS_morphologyKernel.shape[0]
    assert collected["cmb_singleChip"] == window.ui.cmb_singleChip.currentIndex()
    assert collected["cmb_fastCamera"] == window.ui.cmb_fastCamera.currentIndex()


def test_collect_validate_apply_collect_round_trip_is_stable(harness):
    window = harness.build_window()
    parsed_sample, errors = window._validate_system_settings(sample_raw())
    assert errors == []
    window._apply_system_settings(parsed_sample)
    first = window._collect_system_settings()
    assert first["spb_triggerCapture_time"] == parsed_sample["spb_triggerCapture_time"]

    window._apply_system_settings(parsed_defaults())
    assert window._collect_system_settings() != first

    parsed, errors = window._validate_system_settings(first)
    assert errors == []
    window._apply_system_settings(parsed)
    assert window._collect_system_settings() == first
    # 再来一遍，还是同样：应用结果本身也是不动点。
    parsed_again, _ = window._validate_system_settings(window._collect_system_settings())
    window._apply_system_settings(parsed_again)
    assert window._collect_system_settings() == first
    harness.dialogs["critical"].assert_not_called()


def test_apply_sets_widgets_and_attributes_from_the_parsed_values(harness):
    window = harness.build_window()
    raw = sample_raw()
    parsed, errors = window._validate_system_settings(raw)
    assert errors == []

    window._apply_system_settings(parsed)

    ui = window.ui
    assert ui.cmb_fastCamera.currentIndex() == 1
    assert ui.cmb_singleChip.currentText() == "COM7"  # This PC's local preference wins.
    assert ui.spb_threshold_Bi.value() == raw["spb_threshold_Bi"]
    assert ui.spb_cellFlowThroughROI_X.value() == raw["spb_releaseROI_X"]
    assert ui.spb_collectedROI_width.value() == raw["spb_collectedCellsROI_width"]
    assert ui.spb_triggerFunction_time.value() == raw["spb_triggerFunction_time"]
    assert ui.spb_trapFrames.value() == raw["spb_trapFrames"]
    assert ui.spb_sCMOS_postTriggerBuffer.value() == raw["spb_sCMOS_postTriggerBuffer"]
    assert (window.functionROI_X, window.functionROI_Y) == (
        raw["spb_sCMOS_functionROI_X"], raw["spb_sCMOS_functionROI_Y"],
    )
    assert (window.functionROI_width, window.functionROI_height) == (
        raw["spb_sCMOS_functionROI_width"], raw["spb_sCMOS_functionROI_height"],
    )
    assert window.function_min_delta_lenth == raw["spb_minLenth"]
    assert window.function_max_delta_lenth == raw["spb_maxLenth"]
    assert window.sCMOS_Bi_threshold == raw["spb_threshold_Bi_sCMOS"]
    assert window.sCMOS_openTimes == raw["spb_sCMOS_openTimes"]
    assert window.sCMOS_closeTimes == raw["spb_sCMOS_closeTimes"]
    assert window.sCMOS_minArea == raw["spb_sCMOS_minArea"]
    assert window.sCMOS_morphologyKernel.shape == (21, 21)
    # 应用后 Capture ROI 的 Y 和高跟 Release ROI 绑定（update_image_processing_para 的老规矩）。
    assert ui.spb_captureROI_Y.value() == ui.spb_cellFlowThroughROI_Y.value()
    assert ui.spb_captureROI_height.value() == ui.spb_cellFlowThroughROI_height.value()


def test_legacy_key_names_fall_back_to_the_current_names(harness):
    window = harness.build_window()
    raw = {
        "spb_triggerSort_time": 17.0,
        "spb_triggerElasticityMeasurement_time": 4000.0,
        "spb_trappedIntervalTime": 45,
        "spb_sortFrames": 60,
        "spb_sCMOS_elasticityMeasurementROI_X": 9,
        "spb_sCMOS_elasticityMeasurementROI_width": 33,
    }

    parsed, errors = window._validate_system_settings(raw)
    assert errors == []
    window._apply_system_settings(parsed)

    ui = window.ui
    assert not hasattr(ui, "spb_triggerReleaseSort_time")
    assert ui.spb_triggerSort_time.value() == 17
    assert ui.spb_triggerFunction_time.value() == 4000
    assert ui.spb_trapFrames.value() == 45
    assert ui.spb_collectFrames.value() == 60
    assert window.functionROI_X == 9 and window.functionROI_width == 33
    collected = window._collect_system_settings()
    assert collected["spb_triggerReleaseSort_time"] == 17
    assert collected["spb_triggerSort_time"] == 17
    assert collected["spb_sortFrames"] == 60


def test_retired_release_sort_round_trips_without_changing_sort_pulse(harness):
    window = harness.build_window()
    parsed, errors = window._validate_system_settings({"spb_triggerReleaseSort_time": 9})
    assert errors == []
    window._apply_system_settings(parsed)
    assert not hasattr(window.ui, "spb_triggerReleaseSort_time")
    assert window.ui.spb_triggerSort_time.value() == 1
    window.ui.spb_triggerSort_time.setValue(17)
    saved = window._collect_system_settings()
    assert saved["spb_triggerReleaseSort_time"] == 9
    assert saved["spb_triggerSort_time"] == 17


# ---- 拒绝 ----

REJECTED = [
    pytest.param({"spb_sCMOS_morphologyKernel_size": 0}, "spb_sCMOS_morphologyKernel_size", id="kernel-zero"),
    pytest.param({"spb_pixelWidth": "816"}, "spb_pixelWidth", id="string"),
    pytest.param({"spb_exposureTime": math.nan}, "spb_exposureTime", id="nan"),
    pytest.param({"spb_frameRate": math.inf}, "spb_frameRate", id="infinity"),
    pytest.param({"spb_cameraGain": True}, "spb_cameraGain", id="bool"),
    pytest.param({"spb_cameraGain": 126}, "spb_cameraGain", id="above-maximum"),
    pytest.param({"spb_threshold_Bi": -1}, "spb_threshold_Bi", id="below-minimum"),
    pytest.param({"spb_trapFrames": 30.5}, "spb_trapFrames", id="fractional-int"),
    pytest.param({"cmb_fastCamera": None}, "cmb_fastCamera", id="null"),
    pytest.param({"spb_sCMOS_functionROI_width": 0}, "spb_sCMOS_functionROI_width", id="function-roi-zero-width"),
]


@pytest.mark.parametrize(("raw", "key"), REJECTED)
def test_invalid_settings_are_rejected_as_a_whole_and_leave_controls_and_signals_alone(harness, raw, key):
    window = harness.build_window()
    window._apply_system_settings(window._validate_system_settings(sample_raw())[0])
    before = window._collect_system_settings()
    parameter_spy = QtTest.QSignalSpy(window.signal_sendImageProcessingPara)
    gain_spy = QtTest.QSignalSpy(window.ui.spb_cameraGain.valueChanged)
    mixed = {**sample_raw(), **raw}  # 其余项都是好的：一项不过，整份拒绝

    parsed, errors = window._validate_system_settings(mixed)

    assert parsed is None
    assert errors and any(key in error for error in errors)
    assert window._collect_system_settings() == before
    assert len(parameter_spy) == 0 and len(gain_spy) == 0


@pytest.mark.parametrize("raw", [[], None, "x", 3])
def test_non_object_settings_are_rejected(harness, raw):
    window = harness.build_window()

    parsed, errors = window._validate_system_settings(raw)

    assert parsed is None and errors


# ---- 设备枚举下拉框的回退 ----

def test_old_smc_index_is_parsed_but_cannot_replace_local_port_preference(harness):
    window = harness.build_window()
    assert [window.ui.cmb_singleChip.itemText(i) for i in range(window.ui.cmb_singleChip.count())] == ["COM7", "COM9"]

    parsed, errors = window._validate_system_settings({"cmb_singleChip": 5, "cmb_fastCamera": 7})
    assert errors == []
    assert (parsed["cmb_singleChip"], parsed["cmb_fastCamera"]) == (5, 7)  # 解析不改值
    window._apply_system_settings(parsed)
    # 相机的旧索引越界保持原行为；串口保留按名称设置的本机选择。
    assert window.ui.cmb_singleChip.currentText() == "COM7"
    assert window.ui.cmb_fastCamera.currentIndex() == -1

    parsed, errors = window._validate_system_settings({"cmb_singleChip": 1, "cmb_fastCamera": 1})
    assert errors == []
    window._apply_system_settings(parsed)
    assert window.ui.cmb_singleChip.currentText() == "COM7"
    assert window.ui.cmb_fastCamera.currentText() == "MV-FAKE-B"
    assert window._collect_system_settings()["cmb_singleChip"] == 0


# ---- 防回环标志和参数发送 ----

def test_apply_sets_the_loading_flag_only_while_applying_and_sends_parameters_last(harness):
    window = harness.build_window()
    flags_during_change = []
    window.ui.spb_threshold_Bi.valueChanged.connect(
        lambda _value: flags_during_change.append(window._loading_configure_settings)
    )
    update_flags = []
    original_update = window.update_image_processing_para

    def recording_update():
        update_flags.append(window._loading_configure_settings)
        return original_update()

    parsed, _ = window._validate_system_settings({"spb_threshold_Bi": 555})
    assert window._loading_configure_settings is False
    with mock.patch.object(window, "update_image_processing_para", recording_update):
        window._apply_system_settings(parsed)

    assert flags_during_change == [True]
    assert update_flags == [True]  # 直接调用的最后一次；控件信号连着的是原来的绑定方法
    assert window._loading_configure_settings is False

    # 嵌套在别人设的 True 里（启动或 Load 的整个过程）：应用完仍是 True，不提前放开。
    window._loading_configure_settings = True
    window._apply_system_settings(parsed)
    assert window._loading_configure_settings is True
    window._loading_configure_settings = False


def test_apply_keeps_the_existing_signal_per_value_behavior(harness):
    """“每改一个值都发一次参数”是明确不改的现状：应用时不屏蔽控件信号。"""
    window = harness.build_window()
    spy = QtTest.QSignalSpy(window.signal_sendImageProcessingPara)
    parsed, _ = window._validate_system_settings({"spb_threshold_Bi": 556, "spb_minArea": 90})

    window._apply_system_settings(parsed)

    assert len(spy) >= 1


# ---- 不再有参数文件 ----

def test_window_does_not_open_last_configuration_at_construction_or_close(harness):
    seed = b'{"spb_threshold_Bi": 777, "spb_minArea": 66}'
    harness.last_configuration_seed = seed
    harness.last_configuration.write_bytes(seed)

    window = harness.build_window()

    assert window.ui.spb_threshold_Bi.value() != 777
    assert window.ui.spb_minArea.value() != 66
    harness.dialogs["critical"].assert_not_called()
    window.close()
    QtTest.QTest.qWait(300)
    assert harness.last_configuration.read_bytes() == seed  # 收尾时 teardown 还会再核对一次
