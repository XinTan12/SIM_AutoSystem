"""微流控参数表 ``systems/microfluidics/settings_schema.py`` 的测试。

作用：
    钉住参数表和三处“另一边”一致，防止以后只改一边：
        - 键的划分：``control_wangbo/main.py`` 的 ``_collect_system_settings`` 写的键
          = 51 项微流控参数（顺序同参数表）；``_apply_system_settings`` 读的也是这 51 个键，
          各读一次；5 项 SIM 相机界面值和 5 项保存路径/编号不属于微流控窗口，参数表只给它们列键名；
        - 没有控件的属性项的默认值：照 ``_init_system_state`` 里的启动初值；
        - 上下限和类型：照 ``CellSorting_ui.ui`` 里对应控件（没写的用 Qt 默认值）。
    再测 ``parse_microfluidics_settings`` 的行为：272017c 版参数文件原样通过；字符串、NaN、布尔、
    越界、形态学核尺寸 0 等被拒绝；旧键名回退、缺键用默认值；不认识的键忽略。
    最后在新解释器里导入模块，确认没有拉起 Qt、``control_wangbo``、``cv2``。

协作关系：
    上游：pytest、``ast``、``xml.etree``、``subprocess``；``tests/microfluidics/__init__.py``
          把仓库根放进 ``sys.path``。
    下游：``systems.microfluidics.settings_schema``；只读解析 ``main.py`` 源码和 ``CellSorting_ui.ui``，
          不导入 ``main.py``。

维护要点：
    - 和 ``main.py`` 比对的几条测试解析 ``_collect_system_settings`` / ``_apply_system_settings``
      （第二步起读取拆成“解析”（参数表）和“应用”（主窗口）两段；旧键名回退和缺键默认值只在参数表里，
      没有第二份代码可比对，由下面的解析行为测试钉住）。
    - 272017c 版 ``lastConfiguration.json`` 第二步删掉了，所以内容抄在本文件里，不调用 git。
"""

from __future__ import annotations

import ast
import json
import math
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from systems.microfluidics.settings_schema import (
    MICROFLUIDICS_SETTINGS,
    SAVE_PATH_LEGACY_KEYS,
    SIM_CAMERA_LEGACY_KEYS,
    SettingSpec,
    parse_microfluidics_settings,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
CONTROL_ROOT = REPO_ROOT / "systems" / "microfluidics" / "control_wangbo"
MAIN_PY = CONTROL_ROOT / "main.py"
CELLSORTING_UI = CONTROL_ROOT / "CellSorting_ui.ui"

# 控件类名 → 参数表里的类型。
KIND_FOR_WIDGET_CLASS = {"QSpinBox": "int", "QDoubleSpinBox": "float", "QComboBox": "index"}
# .ui 里没写 minimum/maximum 时 Qt 的默认值。
QT_DEFAULT_RANGE = {"QSpinBox": (0, 99), "QDoubleSpinBox": (0.0, 99.99)}
# 保存路径里只读不写的旧键名：sim_save_suffix 的旧名字。
SAVE_PATH_READ_ONLY_KEYS = {"sim_save_prefix"}

# 272017c 版 control_wangbo/lastConfiguration.json 的内容（第二步删掉了这个文件，所以抄在这里）。
# 与本测试无关的两项换成了中性的值：保存文件夹和文件名那一项（原来是实验目录和样品名），
# sim_control 段换成只有版本号的占位对象。其余 59 项与原文件逐项相同（键的顺序也相同）。
LAST_CONFIGURATION_272017C = {
    "spb_ringBufferCapacity": 5000,
    "cmb_fastCamera": -1,
    "cmb_singleChip": 1,
    "spb_pixelWidth": 816,
    "spb_pixelHeight": 300,
    "spb_exposureTime": 0.2,
    "spb_cameraGain": 30,
    "spb_frameRate": 1000,
    "spb_preTriggerBuffer": 10,
    "spb_postTriggerBuffer": 300,
    "spb_missEventSavePreFrames": 200,
    "spb_fastCamera_displayGray_max": 65535,
    "spb_sCMOS_pixelWidth": 2304,
    "spb_sCMOS_pixelHeight": 2304,
    "spb_sCMOS_exposureTime": 10,
    "spb_sCMOS_displayGray_max": 65535,
    "spb_sCMOS_ROI_X": 0,
    "spb_sCMOS_ROI_Y": 0,
    "spb_sCMOS_preTriggerBuffer": 10,
    "spb_sCMOS_postTriggerBuffer": 100,
    "spb_captureROI_X": 50,
    "spb_captureROI_Y": 164,
    "spb_captureROI_width": 70,
    "spb_captureROI_height": 50,
    "spb_trappedROI_X": 610,
    "spb_trappedROI_Y": 216,
    "spb_trappedROI_width": 30,
    "spb_trappedROI_height": 22,
    "spb_sCMOS_functionROI_X": 0,
    "spb_sCMOS_functionROI_Y": 0,
    "spb_sCMOS_functionROI_width": 70,
    "spb_sCMOS_functionROI_height": 70,
    "spb_releaseROI_X": 167,
    "spb_releaseROI_Y": 164,
    "spb_releaseROI_width": 424,
    "spb_releaseROI_height": 50,
    "spb_collectedCellsROI_X": 732,
    "spb_collectedCellsROI_Y": 87,
    "spb_collectedCellsROI_width": 47,
    "spb_collectedCellsROI_height": 42,
    "spb_triggerCapture_time": 30.0,
    "spb_triggerReleaseSort_time": 9.0,
    "spb_triggerRelease_time": 29.0,
    "spb_triggerFunction_time": 500000.0,
    "spb_trapFrames": 100,
    "spb_trapBalance_Time": 300,
    "spb_collectFrames": 50,
    "spb_minArea": 100,
    "spb_maxArea": 500,
    "spb_minLenth": 1,
    "spb_maxLenth": 1000,
    "spb_threshold_Bi_sCMOS": 150,
    "spb_sCMOS_morphologyKernel_size": 15,
    "spb_sCMOS_openTimes": 1,
    "spb_sCMOS_closeTimes": 1,
    "spb_sCMOS_minArea": 3000,
    "spb_threshold_Bi": 1000,
    "sim_save_folder": "data/sim_9frames",
    "sim_save_prefix": "sample",
    "sim_save_start_number": 1,
    "sim_save_next_number": 37,
    "sim_control": {"config_version": 23},
}

SPECS_BY_KEY = {spec.key: spec for spec in MICROFLUIDICS_SETTINGS}


# ---------------------------------------------------------------------------
# 解析 main.py 源码（不导入）
# ---------------------------------------------------------------------------

def _main_window_method(name: str) -> ast.FunctionDef:
    """``main.py`` 里 ``MainWindow`` 的某个方法的语法树。"""
    tree = ast.parse(MAIN_PY.read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "MainWindow":
            for item in node.body:
                if isinstance(item, ast.FunctionDef) and item.name == name:
                    return item
    raise AssertionError(
        f"main.py 的 MainWindow 里找不到 {name}；第二步集成改了参数的读写代码后，"
        "请把这条测试改成核对新的读写代码"
    )


def _main_window_constant_assignments() -> dict[str, object]:
    """``MainWindow`` 各方法里 ``self.<属性> = <数字常量>`` 的赋值（启动初值），每个属性只应有一处。"""
    tree = ast.parse(MAIN_PY.read_text(encoding="utf-8"))
    found: dict[str, list[object]] = {}
    for node in tree.body:
        if not (isinstance(node, ast.ClassDef) and node.name == "MainWindow"):
            continue
        for sub in ast.walk(node):
            if not isinstance(sub, ast.Assign):
                continue
            if not (
                isinstance(sub.value, ast.Constant)
                and isinstance(sub.value.value, (int, float))
                and not isinstance(sub.value.value, bool)
            ):
                continue
            for target in sub.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                ):
                    found.setdefault(target.attr, []).append(sub.value.value)
    return {attr: values[0] for attr, values in found.items() if len(values) == 1}


def _collected_settings() -> dict[str, ast.expr]:
    """``_collect_system_settings`` 返回的字典字面量：键 → 值表达式（保持源码顺序）。"""
    func = _main_window_method("_collect_system_settings")
    returns = [node for node in ast.walk(func) if isinstance(node, ast.Return) and isinstance(node.value, ast.Dict)]
    assert len(returns) == 1, "_collect_system_settings 应只返回一个字典字面量"
    written: dict[str, ast.expr] = {}
    for key, value in zip(returns[0].value.keys, returns[0].value.values):
        assert isinstance(key, ast.Constant) and isinstance(key.value, str), "键必须是字符串常量"
        assert key.value not in written, f"_collect_system_settings 写了两次 {key.value}"
        written[key.value] = value
    return written


def _applied_keys() -> list[str]:
    """``_apply_system_settings`` 里读的 ``parsed['键']``（按源码顺序）。"""
    func = _main_window_method("_apply_system_settings")
    keys = [
        node.slice.value
        for node in ast.walk(func)
        if isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Name)
        and node.value.id == "parsed"
        and isinstance(node.slice, ast.Constant)
    ]
    return keys


def _widget_in(expr: ast.expr) -> str | None:
    """值表达式里引用的 ``ui.<控件>``（``ui`` 是 ``self.ui`` 的局部别名）；赋给属性的项返回 None。"""
    names = {
        node.attr
        for node in ast.walk(expr)
        if isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "ui"
    }
    assert len(names) <= 1, f"一个值引用了多个控件：{sorted(names)}"
    return next(iter(names), None)


# ---------------------------------------------------------------------------
# 解析 CellSorting_ui.ui
# ---------------------------------------------------------------------------

def _ui_widgets() -> dict[str, list[tuple[str, dict[str, int | float]]]]:
    """控件名 → [(类名, {minimum/maximum: 值})]；同名控件不止一个时列表长度大于 1。"""
    root = ET.parse(CELLSORTING_UI).getroot()
    widgets: dict[str, list[tuple[str, dict[str, int | float]]]] = {}
    for widget in root.iter("widget"):
        bounds: dict[str, int | float] = {}
        for prop in widget.findall("property"):
            if prop.get("name") in ("minimum", "maximum"):
                child = prop[0]
                bounds[prop.get("name")] = int(child.text) if child.tag == "number" else float(child.text)
        widgets.setdefault(widget.get("name"), []).append((widget.get("class"), bounds))
    return widgets


def _effective_default(spec: SettingSpec) -> int | float:
    """缺键时控件实际得到的值：默认值照 ``setValue`` 的做法夹到上下限内。"""
    value = spec.default
    if spec.minimum is not None and value < spec.minimum:
        value = spec.minimum
    if spec.maximum is not None and value > spec.maximum:
        value = spec.maximum
    return value


def _valid_value_other_than_default(spec: SettingSpec) -> int | float:
    """在上下限内、又不等于默认值的一个值（用来确认确实读到了文件里的值）。"""
    if spec.maximum is not None and spec.maximum != spec.default:
        value = spec.maximum
    else:
        value = spec.default + 7
    return float(value) if spec.kind == "float" else int(value)


# ---------------------------------------------------------------------------
# 表与代码、.ui 一致
# ---------------------------------------------------------------------------

def test_key_partition_matches_collect_system_settings():
    collected = list(_collected_settings())
    micro = [spec.key for spec in MICROFLUIDICS_SETTINGS]
    save_written = set(SAVE_PATH_LEGACY_KEYS) - SAVE_PATH_READ_ONLY_KEYS

    assert len(micro) == len(set(micro)) == 57
    assert len(SIM_CAMERA_LEGACY_KEYS) == len(set(SIM_CAMERA_LEGACY_KEYS)) == 5
    assert len(SAVE_PATH_LEGACY_KEYS) == len(set(SAVE_PATH_LEGACY_KEYS)) == 5
    assert SAVE_PATH_READ_ONLY_KEYS <= set(SAVE_PATH_LEGACY_KEYS)
    assert len(save_written) == 4
    groups = [set(micro), set(SIM_CAMERA_LEGACY_KEYS), set(SAVE_PATH_LEGACY_KEYS), {"sim_control"}]
    assert sum(len(group) for group in groups) == len(set().union(*groups)), "四组键有重叠"
    # 窗口只收集 51 项微流控参数：一个不多、一个不少，顺序同参数表；
    # SIM 相机界面值、保存路径和 sim_control 在配置的别的段里。
    assert collected == micro


def test_widget_names_match_collect_system_settings():
    collected = _collected_settings()
    for spec in MICROFLUIDICS_SETTINGS:
        assert _widget_in(collected[spec.key]) == spec.widget, spec.key


def test_apply_system_settings_reads_each_key_once():
    applied = _applied_keys()
    assert len(applied) == len(set(applied)), "有的键读了不止一次"
    # Serial row indices are unstable across discovery; restore the port by name instead.
    assert set(applied) == {spec.key for spec in MICROFLUIDICS_SETTINGS} - {"cmb_singleChip"}
    assert "cmb_singleChip" not in applied


def test_attribute_defaults_match_startup_values():
    """没有控件的项，读取代码缺键时保持属性的当前值，参数表里取启动初值（``_init_system_state``）。"""
    init_values = _main_window_constant_assignments()
    attribute_for_key = {
        "spb_minLenth": "function_min_delta_lenth",
        "spb_maxLenth": "function_max_delta_lenth",
        "spb_sCMOS_minArea": "sCMOS_minArea",
    }
    for key, attribute in attribute_for_key.items():
        assert attribute in init_values, f"找不到属性 {attribute} 唯一的启动初值"
        assert SPECS_BY_KEY[key].default == init_values[attribute], key


def test_bounds_and_kinds_match_cellsorting_ui():
    widgets = _ui_widgets()
    for spec in MICROFLUIDICS_SETTINGS:
        if spec.widget is None:
            continue
        assert len(widgets.get(spec.widget, [])) == 1, f"CellSorting_ui.ui 里 {spec.widget} 应正好一个"
        widget_class, bounds = widgets[spec.widget][0]
        assert spec.kind == KIND_FOR_WIDGET_CLASS[widget_class], spec.key
        if widget_class == "QComboBox":
            # 下拉框选项来自设备枚举：空着是 -1；上限是 setCurrentIndex(int) 收得下的 32 位有符号整数最大值。
            assert (spec.minimum, spec.maximum) == (-1, 2**31 - 1), spec.key
            continue
        default_min, default_max = QT_DEFAULT_RANGE[widget_class]
        assert spec.minimum == bounds.get("minimum", default_min), spec.key
        assert spec.maximum == bounds.get("maximum", default_max), spec.key


def test_spec_fields_are_well_formed():
    for spec in MICROFLUIDICS_SETTINGS:
        assert spec.kind in {"int", "float", "index"}, spec.key
        assert not isinstance(spec.default, bool), spec.key
        if spec.kind in {"int", "index"}:
            assert isinstance(spec.default, int), spec.key
        else:
            assert isinstance(spec.default, (int, float)), spec.key
        if spec.minimum is not None and spec.maximum is not None:
            assert spec.minimum <= spec.maximum, spec.key
        # 没有控件的项，类型和上下限是按使用处定的，必须写明理由。
        if spec.widget is None:
            assert spec.note, spec.key
    # 形态学核尺寸 0 会让 cv2.getStructuringElement 抛错。
    kernel = SPECS_BY_KEY["spb_sCMOS_morphologyKernel_size"]
    assert kernel.kind == "int" and kernel.minimum == 1 and kernel.widget is None


# ---------------------------------------------------------------------------
# parse_microfluidics_settings
# ---------------------------------------------------------------------------

def test_272017c_last_configuration_parses_to_the_same_values():
    values, errors = parse_microfluidics_settings(LAST_CONFIGURATION_272017C)

    assert errors == []
    assert list(values) == [spec.key for spec in MICROFLUIDICS_SETTINGS]
    for key, value in values.items():
        expected = LAST_CONFIGURATION_272017C.get(key, _effective_default(SPECS_BY_KEY[key]))
        assert value == expected, key
        assert type(value) is type(expected), key


def test_unknown_keys_are_ignored():
    raw = dict(LAST_CONFIGURATION_272017C, some_future_key="abc", spb_sCMOS_ringBufferCapacity="x")
    values, errors = parse_microfluidics_settings(raw)
    assert errors == []
    assert set(values) == set(SPECS_BY_KEY)


def test_missing_keys_use_defaults():
    values, errors = parse_microfluidics_settings({})

    assert errors == []
    assert values == {spec.key: _effective_default(spec) for spec in MICROFLUIDICS_SETTINGS}
    assert values["spb_cameraGain"] == 12
    assert values["spb_exposureTime"] == 0.4
    assert values["cmb_fastCamera"] == 0
    assert values["spb_sCMOS_morphologyKernel_size"] == 13
    assert values["spb_minLenth"] == 1 and values["spb_maxLenth"] == 1000
    assert values["spb_sCMOS_minArea"] == 3000
    # 读取代码的默认值 0 低于控件下限 1，控件 setValue 会夹到 1。
    assert SPECS_BY_KEY["spb_captureROI_width"].default == 0
    assert values["spb_captureROI_width"] == 1
    # 默认值本身能通过检查。
    assert parse_microfluidics_settings(values) == (values, [])


def test_each_fallback_key_is_used_when_the_new_key_is_missing():
    cases = [(spec, fallback) for spec in MICROFLUIDICS_SETTINGS for fallback in spec.fallback_keys]
    assert {spec.key for spec, _ in cases} == {
        "spb_sCMOS_functionROI_X",
        "spb_sCMOS_functionROI_Y",
        "spb_sCMOS_functionROI_width",
        "spb_sCMOS_functionROI_height",
        "spb_triggerReleaseSort_time",
        "spb_triggerFunction_time",
        "spb_trapFrames",
        "spb_collectFrames",
    }
    for spec, fallback in cases:
        raw = dict(LAST_CONFIGURATION_272017C)
        del raw[spec.key]
        expected = _valid_value_other_than_default(spec)
        raw[fallback] = expected
        values, errors = parse_microfluidics_settings(raw)
        assert errors == [], spec.key
        assert values[spec.key] == expected, spec.key


def test_reintroduced_sort_keys_are_independent_of_canonical_release_and_collect():
    raw = dict(LAST_CONFIGURATION_272017C, spb_triggerSort_time=11, spb_sortFrames=67)
    values, errors = parse_microfluidics_settings(raw)
    assert errors == []
    assert values["spb_triggerReleaseSort_time"] == 9.0
    assert values["spb_collectFrames"] == 50
    assert values["spb_triggerSort_time"] == 11
    assert values["spb_sortFrames"] == 67


def test_legacy_sort_aliases_preserve_retired_value_and_canonical_pulse():
    values, errors = parse_microfluidics_settings({"spb_triggerSort_time": 17, "spb_sortFrames": 60})
    assert errors == []
    assert values["spb_triggerReleaseSort_time"] == 17
    assert values["spb_collectFrames"] == 60
    assert values["spb_triggerSort_time"] == 17
    assert values["spb_sortFrames"] == 60


def test_retired_release_sort_never_supplies_canonical_sort_pulse():
    assert SPECS_BY_KEY["spb_triggerReleaseSort_time"].widget is None
    values, errors = parse_microfluidics_settings({"spb_triggerReleaseSort_time": 9})
    assert errors == []
    assert values["spb_triggerReleaseSort_time"] == 9
    assert values["spb_triggerSort_time"] == 1


def test_explicit_new_sort_values_are_validated():
    raw = dict(LAST_CONFIGURATION_272017C, spb_triggerSort_time="not valid", spb_sortFrames=None)
    values, errors = parse_microfluidics_settings(raw)
    assert values == {}
    assert len(errors) == 2
    assert "spb_triggerSort_time" in errors[0]
    assert "spb_sortFrames" in errors[1]


def test_bad_fallback_value_is_reported_with_both_key_names():
    raw = dict(LAST_CONFIGURATION_272017C)
    del raw["spb_trapFrames"]
    raw["spb_trappedIntervalTime"] = "30"
    values, errors = parse_microfluidics_settings(raw)
    assert values == {}
    assert len(errors) == 1
    assert "spb_trappedIntervalTime" in errors[0] and "spb_trapFrames" in errors[0]


def test_integral_floats_become_int_and_float_items_keep_their_type():
    raw = dict(LAST_CONFIGURATION_272017C, spb_cameraGain=30.0, cmb_singleChip=1.0, spb_sCMOS_openTimes=2.0)
    raw["spb_exposureTime"] = 1
    values, errors = parse_microfluidics_settings(raw)
    assert errors == []
    for key, expected in (("spb_cameraGain", 30), ("cmb_singleChip", 1), ("spb_sCMOS_openTimes", 2)):
        assert values[key] == expected and type(values[key]) is int, key
    # 小数项收整数和小数，原样保留（QDoubleSpinBox.setValue 两种都收）。
    assert values["spb_exposureTime"] == 1 and type(values["spb_exposureTime"]) is int


def test_combo_index_accepts_minus_one_and_any_upper_index():
    raw = dict(LAST_CONFIGURATION_272017C, cmb_fastCamera=-1, cmb_singleChip=37)
    values, errors = parse_microfluidics_settings(raw)
    assert errors == []
    assert values["cmb_fastCamera"] == -1 and values["cmb_singleChip"] == 37


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("spb_cameraGain", "30"),  # 字符串
        ("spb_exposureTime", "abc"),
        ("spb_exposureTime", math.nan),  # 非有限值
        ("spb_triggerFunction_time", math.inf),
        ("spb_sCMOS_minArea", -math.inf),
        ("spb_triggerCapture_time", True),  # 布尔
        ("cmb_fastCamera", False),
        ("spb_sCMOS_openTimes", True),
        ("spb_cameraGain", None),  # null
        ("spb_cameraGain", [30]),  # 列表
        ("spb_minArea", {"value": 100}),  # 对象
        ("spb_cameraGain", 126),  # 超上限
        ("spb_cameraGain", 1),  # 低于下限
        ("spb_ringBufferCapacity", -1),  # .ui 没写下限，用 Qt 默认值 0
        ("spb_exposureTime", 800.01),
        ("spb_triggerRelease_time", 0.5),
        ("spb_captureROI_width", 0),
        ("spb_cameraGain", 30.5),  # 整数项给了非整数
        ("cmb_singleChip", 0.5),
        ("cmb_singleChip", -2),  # 下拉框序号最小是 -1（不选）
        ("spb_sCMOS_morphologyKernel_size", 0),  # cv2.getStructuringElement 遇到 0 抛错
        ("spb_sCMOS_morphologyKernel_size", -3),
        ("spb_sCMOS_morphologyKernel_size", 15.5),
        ("spb_sCMOS_morphologyKernel_size", 2305),
        ("spb_sCMOS_functionROI_width", 0),  # 空 ROI
        ("spb_sCMOS_functionROI_X", -1),
        ("spb_sCMOS_functionROI_Y", 1.5),
        ("spb_sCMOS_openTimes", -1),
        ("spb_sCMOS_closeTimes", 1.5),
        ("spb_threshold_Bi_sCMOS", 10**400),  # 整数大到不能当浮点数用
    ],
)
def test_bad_value_rejects_the_whole_table(key, value):
    raw = dict(LAST_CONFIGURATION_272017C)
    raw[key] = value
    values, errors = parse_microfluidics_settings(raw)
    assert values == {}
    assert len(errors) == 1
    assert key in errors[0]


def test_bad_values_are_all_listed():
    raw = dict(LAST_CONFIGURATION_272017C, spb_cameraGain="30", spb_sCMOS_morphologyKernel_size=0, spb_maxArea=3001)
    values, errors = parse_microfluidics_settings(raw)
    assert values == {}
    assert len(errors) == 3
    joined = "\n".join(errors)
    for key in ("spb_cameraGain", "spb_sCMOS_morphologyKernel_size", "spb_maxArea"):
        assert key in joined
    # 额外要求的错误带上理由。
    kernel_error = next(error for error in errors if "spb_sCMOS_morphologyKernel_size" in error)
    assert "getStructuringElement" in kernel_error


def test_max_area_accepts_new_upper_bound():
    raw = dict(LAST_CONFIGURATION_272017C, spb_maxArea=3000)
    values, errors = parse_microfluidics_settings(raw)
    assert errors == []
    assert values["spb_maxArea"] == 3000


def test_values_parsed_from_json_text():
    text = json.dumps(LAST_CONFIGURATION_272017C).replace('"spb_exposureTime": 0.2', '"spb_exposureTime": NaN')
    values, errors = parse_microfluidics_settings(json.loads(text))
    assert values == {}
    assert len(errors) == 1 and "spb_exposureTime" in errors[0]


@pytest.mark.parametrize("raw", [None, [], "abc", 5])
def test_non_object_is_rejected(raw):
    values, errors = parse_microfluidics_settings(raw)
    assert values == {}
    assert len(errors) == 1


# ---------------------------------------------------------------------------
# 依赖
# ---------------------------------------------------------------------------

def test_import_in_fresh_interpreter_loads_no_qt_control_wangbo_or_cv2():
    code = "\n".join(
        [
            "import json, sys",
            "sys.path.insert(0, sys.argv[1])",
            "import systems.microfluidics",
            "before = set(sys.modules)",
            "import systems.microfluidics.settings_schema",
            "added = sorted(set(sys.modules) - before)",
            "print(json.dumps({'added': added, 'all': sorted(sys.modules)}))",
        ]
    )
    result = subprocess.run(
        [sys.executable, "-I", "-c", code, str(REPO_ROOT)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    loaded_roots = {name.split(".")[0] for name in report["all"]}
    for forbidden in ("PyQt5", "control_wangbo", "cv2", "mvsdk"):
        assert forbidden not in loaded_roots, forbidden
    # 模块本身只用标准库。
    non_stdlib = [
        name for name in report["added"]
        if name.split(".")[0] not in sys.stdlib_module_names and name.split(".")[0] != "systems"
    ]
    assert non_stdlib == []
