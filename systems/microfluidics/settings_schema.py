"""微流控那 57 项界面参数的表和检查（不依赖 Qt）。

作用：
    微流控主界面的参数原来存在 ``control_wangbo/lastConfiguration.json``：``main.py`` 的
    ``MainWindow.collect_current_settings()`` 写，``load_configure_settings()`` 逐项
    ``configure_settings.get(键, 默认值)`` 后 ``setValue`` / ``setCurrentIndex`` 或赋给属性。
    第二步起其中 57 项微流控参数原样（键名不改）放进本机配置的 ``system_settings`` 段。
    Load、启动检查和迁移命令都要在改动任何东西之前整份检查这 57 项：本模块给出参数表
    ``MICROFLUIDICS_SETTINGS`` 和检查函数 ``parse_microfluidics_settings``，任何一项不过就整份拒绝。
    现在的读取是逐个 ``setValue``：越界的值被控件静默夹到范围内，类型不对会在中途抛错，前面的已经改了。

    参数文件里的键按读取代码分四组：
        - 57 项微流控参数：``MICROFLUIDICS_SETTINGS``；
        - 5 项 SIM 相机界面值：``SIM_CAMERA_LEGACY_KEYS``（``camera`` 段的镜像，第二步起不再单独保存）；
        - 保存路径和编号：``SAVE_PATH_LEGACY_KEYS``（写 4 项，另有 1 个只读的旧键名）；
        - ``sim_control``：SIM 配置副本。
    受跟踪的 272017c 版文件共 62 个键，比现在的代码多写一个 ``spb_sCMOS_displayGray_max``（已删除的
    SIM 相机灰度上限，现在既不写也不读，不属于任何一组），保存后缀用的是旧键名 ``sim_save_prefix``。

    每一项的规则：
        - 键在就用；不在就依次试旧键名；都不在用默认值（同 ``load_configure_settings``）。
          默认值照 ``.get`` 抄；其中 6 项（Capture、Trapped、Collected 三个 ROI 的宽和高）默认 0，
          低于控件下限 1，控件 ``setValue`` 会夹到 1，所以缺键时这里也给夹到上下限内的值。
        - 类型：``"int"``（``QSpinBox``）和 ``"index"``（``QComboBox`` 的序号）收整数和整数值小数，
          小数转成 ``int``（``QSpinBox.setValue(30.0)`` 会抛 ``TypeError``）；``"float"``
          （``QDoubleSpinBox``）收整数和小数，原样保留。都拒绝布尔、字符串、null、列表、对象和
          非有限值（NaN、Infinity）。
        - 上下限：有控件的照抄 ``CellSorting_ui.ui``，没写的用 Qt 的默认值（``QSpinBox`` 0–99，
          ``QDoubleSpinBox`` 0–99.99）；下拉框 -1 到 2147483647（32 位有符号整数）。没有控件、赋给属性的 11 项
          按使用处的要求定，理由写在各项的 ``note`` 里。超出就报错，不夹。

协作关系：
    上游：主窗口 Load 的检查（``_validate_system_settings``）、启动检查和迁移命令（经严格读取的
          ``check_system_settings`` 参数传入）、测试。
    下游：只用标准库。

维护要点：
    - 不导入 Qt、``control_wangbo``、``cv2`` 或任何硬件库：启动检查和迁移命令在建窗口、枚举硬件之前
      就要用它。只用 ``systems.microfluidics.settings_schema`` 这个名字导入（``tests/microfluidics`` 把
      ``systems/microfluidics`` 也放进了 ``sys.path``，用短名字会把同一个文件加载两份）。
    - 改 ``CellSorting_ui.ui`` 里这些控件的上下限，或改读取代码的默认值、旧键名时，同步改这张表；
      ``tests/microfluidics/test_settings_schema.py`` 逐项比对。
    - 应用解析结果（主窗口）：有控件的 ``setValue`` / ``setCurrentIndex``；
      ``spb_sCMOS_morphologyKernel_size`` 先用 ``cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (n, n))``
      生成核，再赋给属性 ``sCMOS_morphologyKernel``；其余没有控件的直接赋给属性（属性名见各项 ``note``）。
      下拉框序号只限 -1 到 2147483647（控件收不下更大的值）；不超过上限但超出当前枚举结果时，窗口照现有做法处理，这里不拒绝。
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass

# 下拉框序号的上限：界面控件 ``setCurrentIndex(int)`` 只收 32 位有符号整数（与
# ``sim_control.config_store.INT32_MAX`` 同值；这里不导入它，免得本模块拖进共用核心的依赖）。
_INT32_MAX = 2**31 - 1


@dataclass(frozen=True)
class SettingSpec:
    """一项微流控参数的规则。

    - ``key``：参数文件 / ``system_settings`` 里的键名（``collect_current_settings`` 写的那个）；
    - ``kind``：``"int"`` | ``"float"`` | ``"index"``（下拉框序号）；
    - ``default``：与 ``load_configure_settings`` 里 ``.get`` 的默认值相同；那里的默认值是属性当前值的
      （读取代码缺键时保持原值），取 ``main.py`` 里该属性的启动初值；
    - ``minimum`` / ``maximum``：有控件的照抄 ``CellSorting_ui.ui``（没写的用 Qt 默认值），
      没有控件的按使用处的要求定；``None`` 表示不限；
    - ``fallback_keys``：旧键名，顺序同 ``load_configure_settings``；
    - ``widget``：对应的控件对象名；赋给属性的项为 ``None``；
    - ``note``：额外要求和特殊处理的说明。上下限不是照抄控件的项（下拉框、没有控件的项），第一句就是
      要求本身，超出上下限时错误信息引用这一句。
    """

    key: str
    kind: str
    default: int | float
    minimum: int | float | None
    maximum: int | float | None
    fallback_keys: tuple[str, ...] = ()
    widget: str | None = None
    note: str = ""


def _spin(key, default, minimum, maximum, *, widget=None, fallback_keys=(), note=""):
    """``QSpinBox`` 控件的项；控件名不写时与键名相同。"""
    return SettingSpec(key, "int", default, minimum, maximum, tuple(fallback_keys), widget or key, note)


def _double(key, default, minimum, maximum, *, fallback_keys=(), note=""):
    """``QDoubleSpinBox`` 控件的项；控件名与键名相同。"""
    return SettingSpec(key, "float", default, minimum, maximum, tuple(fallback_keys), key, note)


def _combo(key, device_text):
    """``QComboBox`` 序号的项；控件名与键名相同。"""
    note = (
        f"{device_text}下拉框的序号必须在 -1（不选）到 2147483647 之间。上限来自 32 位有符号整数："
        "回填用 setCurrentIndex(int)，更大的值 PyQt 在参数转换处抛 OverflowError。选项来自设备枚举：没有设备时控件是 -1，"
        "collect_current_settings 照写 -1；不超过上限的序号超出现有选项时 setCurrentIndex 落到 -1，不抛错，"
        "这种越界窗口照现有做法处理，这里不拒绝。"
    )
    return SettingSpec(key, "index", 0, -1, _INT32_MAX, (), key, note)


def _attribute(key, kind, default, minimum, maximum, *, fallback_keys=(), note):
    """没有控件、读进属性的项。"""
    return SettingSpec(key, kind, default, minimum, maximum, tuple(fallback_keys), None, note)


_NOTE_QT_DEFAULT_MINIMUM = "CellSorting_ui.ui 没写 minimum，用 QSpinBox 的默认值 0。"
_NOTE_ROI_SIZE_DEFAULT = "读取代码缺键时的默认值 0 低于控件下限 1，控件 setValue 会夹到 1；缺键时这里同样给 1。"
_NOTE_NO_DECIMALS = "控件不保留小数，小数部分由控件四舍五入（不报错）。"


def _function_roi_note(rule, attribute, old_key, reason):
    return (
        f"{rule}。没有控件，读进属性 {attribute}（旧键名 {old_key}）。经 update_image_processing_para 发给"
        " sCMOS 图像处理（sCMOSCameraThread.ImageProcessor，现在没有接上），按 frame[y:y+h, x:x+w] 切 ROI："
        f"小数切片抛 TypeError；{reason}"
    )


def _area_or_length_note(attribute, initial, usage):
    return (
        f"整数、小数都行，不设上下限。没有控件，读进属性 {attribute}；读取代码缺键时保持当前值，这里取启动初值"
        f" {initial}。只在 sCMOS 图像处理（现在没有接上）里{usage}，有限值都不抛错。"
    )


def _iterations_note(rule, attribute):
    return (
        f"{rule}必须是不小于 0 的整数（0 表示不做）。没有控件，读进属性 {attribute}，在 sCMOS 图像处理"
        "（现在没有接上）里当 cv2.morphologyEx 的 iterations：小数、布尔抛错；负数 cv2 不报错，但次数为负没有意义。"
    )


# 57 项微流控参数，顺序同 collect_current_settings。
MICROFLUIDICS_SETTINGS: tuple[SettingSpec, ...] = (
    # Hardware Connection 模块
    _spin("spb_ringBufferCapacity", 5000, 0, 5000, note=_NOTE_QT_DEFAULT_MINIMUM),
    _combo("cmb_fastCamera", "高速相机"),
    _combo("cmb_singleChip", "单片机串口"),
    # Camera Settings 模块：Fast Camera
    _spin(
        "spb_pixelWidth", 816, 48, 816,
        note="控件改值后 spb_ROI_value_changed_function 会把它向下取成 8 的倍数（不报错）。",
    ),
    _spin(
        "spb_pixelHeight", 624, 44, 624,
        note="控件改值后 spb_ROI_value_changed_function 会把它向下取成 2 的倍数（不报错）。",
    ),
    _double("spb_exposureTime", 0.4, 0.1, 800.0, note="控件保留 2 位小数，多出的位数由控件四舍五入（不报错）。"),
    _spin("spb_cameraGain", 12, 2, 125),
    _spin("spb_frameRate", 1500, 10, 5000),
    _spin("spb_preTriggerBuffer", 10, 0, 500, note=_NOTE_QT_DEFAULT_MINIMUM),
    _spin("spb_postTriggerBuffer", 300, 0, 1000, note=_NOTE_QT_DEFAULT_MINIMUM),
    _spin("spb_missEventSavePreFrames", 300, 0, 1000, note=_NOTE_QT_DEFAULT_MINIMUM),
    _spin("spb_fastCamera_displayGray_max", 5000, 1, 65535),
    # Camera Settings 模块：sCMOS（只有这两项属于微流控，其余是 SIM 相机界面值）
    _spin("spb_sCMOS_preTriggerBuffer", 10, 0, 500, note=_NOTE_QT_DEFAULT_MINIMUM),
    _spin("spb_sCMOS_postTriggerBuffer", 200, 0, 1000, note=_NOTE_QT_DEFAULT_MINIMUM),
    # Capture ROI 模块
    _spin("spb_captureROI_X", 0, 0, 816),
    _spin(
        "spb_captureROI_Y", 0, 0, 624,
        note="Load 之后 update_image_processing_para 会把它改成 Release ROI 的 Y（spb_cellFlowThroughROI_Y）。",
    ),
    _spin("spb_captureROI_width", 0, 1, 816, note=_NOTE_ROI_SIZE_DEFAULT),
    _spin(
        "spb_captureROI_height", 0, 1, 624,
        note=_NOTE_ROI_SIZE_DEFAULT
        + "Load 之后 update_image_processing_para 会把它改成 Release ROI 的高（spb_cellFlowThroughROI_height）。",
    ),
    # Trapped ROI 模块
    _spin("spb_trappedROI_X", 0, 0, 816),
    _spin("spb_trappedROI_Y", 0, 0, 624),
    _spin("spb_trappedROI_width", 0, 1, 816, note=_NOTE_ROI_SIZE_DEFAULT),
    _spin("spb_trappedROI_height", 0, 1, 624, note=_NOTE_ROI_SIZE_DEFAULT),
    # Sort ROI 模块（沿用旧版默认坐标和尺寸）
    _spin("spb_sortROI_X", 0, 0, 816),
    _spin("spb_sortROI_Y", 0, 0, 624),
    _spin("spb_sortROI_width", 40, 1, 816),
    _spin("spb_sortROI_height", 40, 1, 624),
    # Function Measurement ROI 模块（没有控件）
    _attribute(
        "spb_sCMOS_functionROI_X", "int", 0, 0, None,
        fallback_keys=("spb_sCMOS_elasticityMeasurementROI_X",),
        note=_function_roi_note(
            "Function ROI 的 X 必须是不小于 0 的整数", "functionROI_X", "spb_sCMOS_elasticityMeasurementROI_X",
            "负数会从另一头切，可能切出空 ROI，让 cv2.GaussianBlur 抛错。",
        ),
    ),
    _attribute(
        "spb_sCMOS_functionROI_Y", "int", 0, 0, None,
        fallback_keys=("spb_sCMOS_elasticityMeasurementROI_Y",),
        note=_function_roi_note(
            "Function ROI 的 Y 必须是不小于 0 的整数", "functionROI_Y", "spb_sCMOS_elasticityMeasurementROI_Y",
            "负数会从另一头切，可能切出空 ROI，让 cv2.GaussianBlur 抛错。",
        ),
    ),
    _attribute(
        "spb_sCMOS_functionROI_width", "int", 70, 1, None,
        fallback_keys=("spb_sCMOS_elasticityMeasurementROI_width",),
        note=_function_roi_note(
            "Function ROI 的宽必须是不小于 1 的整数", "functionROI_width", "spb_sCMOS_elasticityMeasurementROI_width",
            "宽为 0 切出空 ROI，cv2.GaussianBlur 抛错。",
        ),
    ),
    _attribute(
        "spb_sCMOS_functionROI_height", "int", 70, 1, None,
        fallback_keys=("spb_sCMOS_elasticityMeasurementROI_height",),
        note=_function_roi_note(
            "Function ROI 的高必须是不小于 1 的整数", "functionROI_height", "spb_sCMOS_elasticityMeasurementROI_height",
            "高为 0 切出空 ROI，cv2.GaussianBlur 抛错。",
        ),
    ),
    # Release ROI 模块（键名是 spb_releaseROI_*，控件是 spb_cellFlowThroughROI_*）
    _spin("spb_releaseROI_X", 0, 0, 816, widget="spb_cellFlowThroughROI_X"),
    _spin("spb_releaseROI_Y", 0, 0, 624, widget="spb_cellFlowThroughROI_Y"),
    _spin("spb_releaseROI_width", 320, 1, 816, widget="spb_cellFlowThroughROI_width"),
    _spin("spb_releaseROI_height", 40, 1, 624, widget="spb_cellFlowThroughROI_height"),
    # Collected Cells ROI 模块（键名是 spb_collectedCellsROI_*，控件是 spb_collectedROI_*）
    _spin("spb_collectedCellsROI_X", 0, 0, 816, widget="spb_collectedROI_X"),
    _spin("spb_collectedCellsROI_Y", 0, 0, 624, widget="spb_collectedROI_Y"),
    _spin("spb_collectedCellsROI_width", 0, 1, 816, widget="spb_collectedROI_width", note=_NOTE_ROI_SIZE_DEFAULT),
    _spin("spb_collectedCellsROI_height", 0, 1, 624, widget="spb_collectedROI_height", note=_NOTE_ROI_SIZE_DEFAULT),
    # Trigger Control 模块（单位 ms，发给单片机）
    _double("spb_triggerCapture_time", 1, 1.0, 254.0, note=_NOTE_NO_DECIMALS),
    _attribute(
        "spb_triggerReleaseSort_time", "float", 1, 1.0, 254.0,
        fallback_keys=("spb_triggerSort_time",),
        note="Legacy preset value: 1-254 ms. Retained for round-trip only, not a valve setting.",
    ),
    _double("spb_triggerSort_time", 1, 1.0, 254.0, note=_NOTE_NO_DECIMALS),
    _double("spb_triggerRelease_time", 1, 1.0, 250.0, note=_NOTE_NO_DECIMALS),
    _double(
        "spb_triggerFunction_time", 1, 1.0, 600000.0,
        fallback_keys=("spb_triggerElasticityMeasurement_time",), note=_NOTE_NO_DECIMALS,
    ),
    # Image Processing Settings 模块
    _spin("spb_trapFrames", 30, 0, 5000, fallback_keys=("spb_trappedIntervalTime",)),
    _spin("spb_trapBalance_Time", 300, 0, 1000),
    _spin("spb_sortFrames", 50, 0, 200),
    _spin("spb_collectFrames", 50, 0, 200, fallback_keys=("spb_sortFrames",)),
    _spin("spb_minArea", 120, 50, 300),
    _spin("spb_maxArea", 300, 100, 3000),
    _attribute(
        "spb_minLenth", "float", 1, None, None,
        note=_area_or_length_note("function_min_delta_lenth", 1, "和轮廓最下沿的 y 比较"),
    ),
    _attribute(
        "spb_maxLenth", "float", 1000, None, None,
        note=_area_or_length_note("function_max_delta_lenth", 1000, "和轮廓最下沿的 y 比较"),
    ),
    _attribute(
        "spb_threshold_Bi_sCMOS", "float", 150, None, None,
        note=(
            "整数、小数都行，不设上下限。没有控件，读进属性 sCMOS_Bi_threshold。只在 sCMOS 图像处理（现在没有接上）"
            "里当 cv2.threshold 的阈值（收小数），有限值都不抛错。"
        ),
    ),
    _attribute(
        "spb_sCMOS_morphologyKernel_size", "int", 13, 1, 2304,
        note=(
            "形态学核尺寸必须是 1–2304 的整数（cv2.getStructuringElement 遇到 0 会抛错）。没有控件：读取时用"
            " cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (n, n)) 生成核，赋给属性 sCMOS_morphologyKernel"
            "（保存时写核的边长）。n 为 0 或负数抛 cv2.error，小数、布尔抛 TypeError；上限 2304 是相机画面的最大边长，"
            "核再大没有意义，还要分配 n² 字节，过大时内存不足抛错。读取代码缺键默认 13（启动初值是 15）。"
        ),
    ),
    _attribute(
        "spb_sCMOS_openTimes", "int", 1, 0, None,
        note=_iterations_note("开运算次数", "sCMOS_openTimes"),
    ),
    _attribute(
        "spb_sCMOS_closeTimes", "int", 1, 0, None,
        note=_iterations_note("闭运算次数", "sCMOS_closeTimes"),
    ),
    _attribute(
        "spb_sCMOS_minArea", "float", 3000, None, None,
        note=_area_or_length_note("sCMOS_minArea", 3000, "和轮廓面积比较"),
    ),
    # Binary ROI 模块
    _spin("spb_threshold_Bi", 120, 0, 10000),
)

# 5 项 SIM 相机界面值（参数文件里 SIM 相机控件的镜像）。第二步起不再单独保存，只在手动 Load 不带
# sim_control 段的老参数文件时用，读法照 load_configure_settings（sim_control 侧照这里实现，不能导入本模块）：
SIM_CAMERA_LEGACY_KEYS: tuple[str, ...] = (
    # 宽、高：缺键默认 DEFAULT_SIM_CAMERA_SIZE（2304, 2304），int() 后拼成 "宽 x 高" 在
    # cmb_sCMOS_imageSize 的预设里找，找不到选第一项（refresh_sim_camera_size_choices）。
    "spb_sCMOS_pixelWidth",
    "spb_sCMOS_pixelHeight",
    # 曝光：缺键默认 SIM_EXPOSURE_DEFAULT_MS（10），经 normalize_legacy_sim_exposure_setting 换算成毫秒
    # （大于 10000 的按微秒算），再夹到 1–10000 ms。
    "spb_sCMOS_exposureTime",
    # ROI 起点：旧键名 spb_sCMOS_ringBufferCapacity（X）、spb_sCMOS_delayTime（Y），都没有时默认 0。
    "spb_sCMOS_ROI_X",
    "spb_sCMOS_ROI_Y",
)
# 填进控件后由 sync_sim_camera_config_from_ui(save_to_disk=False) 写进 SIM 配置的 camera 段：
# size_from_sim_camera_label + normalize_sim_camera_roi 定 ROI，sim_exposure_ms_to_us 换回微秒。
# 272017c 版文件里的 spb_sCMOS_displayGray_max 是已删除的 SIM 相机灰度上限，现在的代码不读，不算在内。

# 保存路径和编号（272017c 版 _apply_loaded_sim_save_path_settings 的读法，现由 sim_control/legacy_settings.py
# 解析）。第二步起放进配置的 save 段。
SAVE_PATH_LEGACY_KEYS: tuple[str, ...] = (
    "sim_save_folder",  # 缺键默认 SIM_RAW_STACK_DEFAULT_FOLDER（仓库根/data/sim_9frames），相对路径按仓库根解析
    "sim_save_suffix",  # 缺键再试旧键名 sim_save_prefix，都没有为空；经 _sanitize_sim_save_suffix 清理
    "sim_save_prefix",  # sim_save_suffix 的旧键名：只读，现在的代码不写
    "sim_save_start_number",  # 缺键默认 1；_coerce_sim_save_start_number 转 int（失败用 1），夹到 1–99999
    "sim_save_next_number",  # 缺键默认等于起始号；_coerce_sim_save_next_number 转 int（失败用起始号），不小于 1
)


_KIND_TEXT = {"int": "整数", "index": "整数（下拉框序号）", "float": "数"}


def parse_microfluidics_settings(raw: dict) -> tuple[dict, list[str]]:
    """检查并解析微流控参数，返回 ``(解析结果, 错误列表)``。

    ``raw`` 是配置的 ``system_settings``，或旧参数文件整份。逐项照 ``SettingSpec`` 的规则取值、
    查类型和上下限；不认识的键忽略（旧参数文件里的 SIM 相机界面值、保存路径、``sim_control`` 等）。

    错误列表是中文、带键名的句子，每个出错的项一句，全部列出。没有错误时解析结果正好含
    ``MICROFLUIDICS_SETTINGS`` 的 57 个键（按表的顺序）；有错误时解析结果为空字典：调用方整份拒绝，
    不应用其中任何一项。
    """
    if not isinstance(raw, Mapping):
        return {}, [f"微流控参数应为 JSON 对象，实际是{_describe(raw)}"]
    values: dict[str, int | float] = {}
    errors: list[str] = []
    for spec in MICROFLUIDICS_SETTINGS:
        source_key = next((key for key in (spec.key, *spec.fallback_keys) if key in raw), None)
        if source_key is None:
            values[spec.key] = _default_value(spec)
            continue
        value, error = _check_value(spec, source_key, raw[source_key])
        if error is None:
            values[spec.key] = value
        else:
            errors.append(error)
    if errors:
        return {}, errors
    return values, []


def _default_value(spec: SettingSpec) -> int | float:
    """缺键时的值：默认值照控件 ``setValue`` 的做法夹到上下限内。"""
    value = spec.default
    if spec.minimum is not None and value < spec.minimum:
        value = spec.minimum
    if spec.maximum is not None and value > spec.maximum:
        value = spec.maximum
    return value


def _check_value(spec: SettingSpec, source_key: str, value: object) -> tuple[int | float | None, str | None]:
    """检查一项的值，返回 ``(规范后的值, None)`` 或 ``(None, 错误)``。"""
    label = spec.key if source_key == spec.key else f"{source_key}（{spec.key} 的旧键名）"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"{label} 应为{_KIND_TEXT[spec.kind]}，实际是{_describe(value)}"
    if isinstance(value, float):
        if not math.isfinite(value):
            return None, f"{label} 应为有限的数，实际是 {_format_number(value)}"
        if spec.kind != "float":
            if not value.is_integer():
                return None, f"{label} 应为{_KIND_TEXT[spec.kind]}，实际是小数 {_format_number(value)}"
            value = int(value)
    elif spec.kind == "float":
        try:
            float(value)
        except OverflowError:
            return None, f"{label} 是{_format_number(value)}，超出浮点数的范围"
    too_small = spec.minimum is not None and value < spec.minimum
    too_large = spec.maximum is not None and value > spec.maximum
    if too_small or too_large:
        return None, f"{label} = {_format_number(value)}，{_range_problem(spec)}"
    return value, None


def _range_problem(spec: SettingSpec) -> str:
    """超出上下限时说明允许的范围和出处。"""
    if spec.widget is not None and spec.kind != "index":
        bounds = f"{_format_number(spec.minimum)}–{_format_number(spec.maximum)}"
        return f"超出允许范围 {bounds}（照 CellSorting_ui.ui 里控件 {spec.widget} 的上下限）"
    # 下拉框和没有控件的项：note 的第一句就是要求本身。
    return f"不符合要求：{spec.note.split('。', 1)[0]}"


def _format_number(value: int | float) -> str:
    """错误信息里的数：整数值小数写成整数；非有限值用 JSON 的写法；过大的整数不展开。"""
    if isinstance(value, int):
        return str(value) if value.bit_length() <= 64 else "一个过大的整数"
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return repr(value)


def _describe(value: object) -> str:
    """错误信息里说明非数值的东西是什么（用 JSON 的叫法）。"""
    if value is None:
        return " null"
    if isinstance(value, bool):
        return f"布尔值 {'true' if value else 'false'}"
    if isinstance(value, str):
        return f"字符串 {json.dumps(value, ensure_ascii=False)}"
    if isinstance(value, (list, tuple)):
        return "列表"
    if isinstance(value, Mapping):
        return "对象"
    return f" {type(value).__name__}"
