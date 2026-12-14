"""旧格式识别、候选设置和 SIM 段合并（不依赖 Qt；两套系统共用）。

作用：
    Load 按钮和迁移命令读到一份 JSON 后，先用本模块识别它是哪一类、属于哪套系统，并在内存里解析出
    “候选设置”；候选全部检查通过之后，调用方才去改配置、界面和硬件。本模块只读、不写任何文件，也不改
    入参（先深拷贝再处理）。

    识别（``classify_settings_payload``），按顺序判断：
        1. 不是 JSON 对象 → 拒绝（``not_object``）；
        2. 有 ``config_version`` 时：不是整数（含布尔、字符串、``25.0``）→ ``bad_version``；大于 25 → ``too_new``；
        3. ``daq``、``camera``、``timing`` 三段都在：版本正好 25 → v25 配置（``KIND_V25_CONFIG``）；没有版本或
           小于 25 → 旧版配置（``KIND_LEGACY_CONFIG``）；
        4. 三段都不在、至少有一个认得的参数键（``sim_control``、下面几组旧键、调用方给的 ``system_param_keys``）
           → 旧参数文件（``KIND_LEGACY_PARAMS``：两套系统拆分前共用的 ``lastConfiguration.json``）；
        5. 其余（三段只有一部分、只有一个 ``config_version``、无关的 JSON）→ ``unrelated``。

    候选（``parse_settings_candidate``；读文件用 ``load_settings_candidate``；结果是 ``SettingsCandidate``）：
        - v25 配置：整份走严格读取 ``parse_v25_payload``（原始字段、整数值小数、DAQ 线位、系统参数），得到
          SIM 设置、``save`` 和 ``system_settings``；身份是去掉空白的 ``system``。
        - 旧版配置：整份是一份“旧 SIM 对象”（见下）；``save``、``system_settings`` 为 None（文件里没有）。
        - 旧参数文件：
            * 有 ``sim_control`` 段：必须是 JSON 对象，按它**自己声明的版本**选路径——没有或小于 25 走
              “旧 SIM 对象”，正好 25 走严格读取（不查系统参数），大于 25 或不是整数整份拒绝；身份取这一段；
            * 没有这一段：身份未知（``identity`` 为 None），SIM 相机界面值算成 ``LegacyCameraValues``；
            * 保存路径 ``sim_save_*`` 算成 ``SaveSettings``；``system_param_keys`` 里的键（旧键名原样）收进
              ``system_settings``，交给调用方给的检查函数；不认识的顶层键列进 ``ignored_keys``。
        - “旧 SIM 对象”（没有版本或小于 25）：照旧走升级链和兼容转换（``app_config_from_dict``，缺 ``system``
          时按红光推断），再用 ``app_config_to_dict`` 转成 v25 字典，对这份字典做严格读取的检查（兼容转换留下
          的坏值，例如 ``"exposure_us": "abc"``，在这一步被拒绝）。原因：``app_config_from_dict`` 不管原来是
          几版，最后都标成当前版本，不能拿它判断版本。
        - 任何一项不通过就整份拒绝，抛 ``SettingsFileError``。不拿 ``validate_app_config`` 当拒绝条件：它还含
          采集前的就绪检查（例如启用重建时 OTF 路径必须已填），存着的设置可以暂时不满足。

    合并：``merge_sim_candidate`` 把已解析的 SIM 候选的那几段换进当前配置，其余不动；
    ``merge_legacy_sim_control_payload`` 收原始 ``sim_control`` 字典（宽松解析），旧版每次启动都用它合并
    参数文件里的 SIM 段，迁移命令照它算旧版实际在用的设置。

协作关系：
    上游：SIM 主界面的 Load（``sim_control/main_window/``）、迁移命令 ``systems/migrate_settings.py``、
          ``main_window/helpers.py``（``clone_sim_app_config``）。
    下游：``config_store``（升级链、严格读取、读文件）、``models``、``sim_camera_presets``（SIM 相机缺省尺寸、
          曝光换算）。

维护要点：
    - 不导入 PyQt5（迁移命令只导入本模块，不会拉起界面代码），也不导入 ``systems``：微流控参数的键名
      （``system_param_keys``，51 项键名加旧键名）和检查函数（``check_system_settings``）由调用方传入。
    - 下面几组旧键名与微流控参数表 ``systems/microfluidics/settings_schema.py`` 的一致性由
      ``tests/microfluidics/test_legacy_keys_match_schema.py`` 钉住，改一边要同步改另一边。
    - 旧相机值、保存路径的缺省和旧键名回退照 272017c 版的读取代码（微流控 ``main.py`` 的
      ``load_configure_settings``、``_apply_loaded_sim_save_path_settings``；第二步起 Load 改用本模块，
      这两个已删除）；类型在任何换算之前先查。
"""

from __future__ import annotations

from collections.abc import Callable, Collection
import copy
from dataclasses import dataclass
import functools
from pathlib import Path

from sim_control.config_store import (
    AOTF_CONFIG_VERSION,
    CURRENT_CONFIG_VERSION,
    StrictConfigError,
    _actual_text,
    _is_finite_number,
    int32_range_problem,
    app_config_from_dict,
    app_config_to_dict,
    parse_v25_payload,
    read_config_json,
)
from sim_control.models import AppConfig, SaveSettings
from sim_control.sim_camera_presets import (
    DEFAULT_SIM_CAMERA_SIZE,
    SIM_EXPOSURE_DEFAULT_MS,
    normalize_legacy_sim_exposure_setting,
)


# ============================================================================
# 旧参数文件（lastConfiguration.json）里共用核心认得的键
# ============================================================================

# SIM 配置副本所在的段。
LEGACY_SIM_SECTION_KEY = "sim_control"
# 5 项 SIM 相机界面值（``camera`` 段的镜像）；只在文件没有 sim_control 段时用（同现有读取代码）。
LEGACY_SIM_CAMERA_KEYS: tuple[str, ...] = (
    "spb_sCMOS_pixelWidth", "spb_sCMOS_pixelHeight", "spb_sCMOS_exposureTime",
    "spb_sCMOS_ROI_X", "spb_sCMOS_ROI_Y",
)
# ROI 起点的旧键名（现有读取代码的回退）：ROI_X ← spb_sCMOS_ringBufferCapacity，ROI_Y ← spb_sCMOS_delayTime
LEGACY_SIM_CAMERA_FALLBACK_KEYS: tuple[str, ...] = ("spb_sCMOS_ringBufferCapacity", "spb_sCMOS_delayTime")
# 保存路径和编号；最后一个 sim_save_prefix 是 sim_save_suffix 的旧键名（只读）。
LEGACY_SAVE_PATH_KEYS: tuple[str, ...] = (
    "sim_save_folder", "sim_save_suffix", "sim_save_start_number", "sim_save_next_number", "sim_save_prefix",
)
# SIM 侧已删除、读写代码都不再用的键：识别时算“已知键”，候选里忽略
LEGACY_RETIRED_KEYS: tuple[str, ...] = ("spb_sCMOS_displayGray_max",)

# 识别结果。
KIND_V25_CONFIG = "v25_config"
KIND_LEGACY_CONFIG = "legacy_config"
KIND_LEGACY_PARAMS = "legacy_params"

# 配置的三段：都在才是配置（v25 或旧版），都不在才可能是旧参数文件。
_CONFIG_SECTIONS: tuple[str, ...] = ("daq", "camera", "timing")
# 共用核心认得的参数键（调用方给的系统参数键另算）。
_SHARED_LEGACY_KEYS = frozenset(
    (
        LEGACY_SIM_SECTION_KEY,
        *LEGACY_SIM_CAMERA_KEYS,
        *LEGACY_SIM_CAMERA_FALLBACK_KEYS,
        *LEGACY_SAVE_PATH_KEYS,
        *LEGACY_RETIRED_KEYS,
    )
)

_WIDTH_KEY, _HEIGHT_KEY, _EXPOSURE_KEY, _ROI_X_KEY, _ROI_Y_KEY = LEGACY_SIM_CAMERA_KEYS
_ROI_X_OLD_KEY, _ROI_Y_OLD_KEY = LEGACY_SIM_CAMERA_FALLBACK_KEYS
_FOLDER_KEY, _SUFFIX_KEY, _START_NUMBER_KEY, _NEXT_NUMBER_KEY, _SUFFIX_OLD_KEY = LEGACY_SAVE_PATH_KEYS

# 旧相机值：(字段, 依次试的键, 都不在时的缺省值, 是否整数)，照 272017c 版 load_configure_settings 的读法。
_LEGACY_CAMERA_FIELDS: tuple[tuple[str, tuple[str, ...], int, bool], ...] = (
    ("width", (_WIDTH_KEY,), DEFAULT_SIM_CAMERA_SIZE[0], True),
    ("height", (_HEIGHT_KEY,), DEFAULT_SIM_CAMERA_SIZE[1], True),
    ("exposure_ms", (_EXPOSURE_KEY,), SIM_EXPOSURE_DEFAULT_MS, False),
    ("roi_x", (_ROI_X_KEY, _ROI_X_OLD_KEY), 0, True),
    ("roi_y", (_ROI_Y_KEY, _ROI_Y_OLD_KEY), 0, True),
)
# 起始号的上限，同 save_path.py 的 _coerce_sim_save_start_number。
_SAVE_START_NUMBER_MAX = 99999

# ``SettingsFileError.kind`` → 提示里的中文标题。
_KIND_TITLES = {
    # 读文件（read_config_json 的 kind 原样转来）
    "missing": "文件不存在",
    "bom": "文件开头有 BOM",
    "not_json": "文件读不了或不是合法的 JSON",
    "not_object": "顶层不是 JSON 对象",
    # 识别
    "bad_version": "config_version 不合法",
    "too_new": "版本比程序新",
    "unrelated": "不是 SIM 配置，也不是旧参数文件",
    # 候选校验：SIM 设置走严格读取，kind 原样转来
    "too_old": "配置版本过旧",
    "bad_system": "system 不合法",
    "system_mismatch": "配置属于另一套系统",
    "missing_keys": "缺少顶层字段",
    "bad_fields": "字段缺失或类型不对",
    "bad_save": "save 段不合法",
    "bad_system_settings": "系统参数不合法",
    "parse_failed": "SIM 设置解析失败",
    "bad_daq": "DAQ 线位不合法",
    # 候选校验：旧参数文件
    "bad_legacy_camera": "SIM 相机界面值不合法",
    "bad_legacy_save": "保存路径不合法",
}


class SettingsFileError(ValueError):
    """识别或候选校验不通过：整份文件拒绝（界面、配置和硬件都不动）。

    属性：
        kind: 哪一条没过。读文件：``missing``、``bom``、``not_json``、``not_object``（照 ``read_config_json``）；
            识别：``not_object``、``bad_version``、``too_new``、``unrelated``；SIM 设置的检查照转严格读取的
            kind（``bad_system``、``missing_keys``、``bad_fields``、``bad_save``、``bad_system_settings``、
            ``parse_failed``、``bad_daq`` 等）；旧参数文件另有 ``bad_legacy_camera``、``bad_legacy_save``，
            系统参数检查不过是 ``bad_system_settings``。
        reasons: 中文原因列表；旧参数文件 ``sim_control`` 段的问题以“sim_control 段：”开头。
        path: 读取的文件；只解析字典（``parse_settings_candidate``）时为空。

    ``str(e)`` 是一段可直接给用户看的中文：标题（含文件路径）加逐条原因，写法同 ``StrictConfigError``。
    """

    def __init__(self, kind: str, reasons: list[str], path: str = "") -> None:
        self.kind = kind
        self.reasons = [str(reason) for reason in reasons]
        self.path = str(path)
        super().__init__(kind, self.reasons, self.path)

    def __str__(self) -> str:
        title = _KIND_TITLES.get(self.kind, self.kind)
        head = f"设置文件 {self.path} 未通过检查：{title}" if self.path else f"设置未通过检查：{title}"
        if not self.reasons:
            return head
        return head + "\n" + "\n".join(f"- {reason}" for reason in self.reasons)


@dataclass(frozen=True)
class LegacyCameraValues:
    """不带 sim_control 段的旧参数文件里的 SIM 相机界面值，已查过类型、按现有读取代码补了缺省和旧键名回退。

    尺寸是否在预设里、ROI 是否越界不在这里判断：窗口照现有做法回退和规范化（``coerce_sim_camera_size``、
    ``normalize_sim_camera_roi``）。
    """

    width: int
    height: int
    exposure_ms: int      # 已经过 normalize_legacy_sim_exposure_setting
    roi_x: int
    roi_y: int


@dataclass(frozen=True)
class SettingsCandidate:
    """一份设置文件在内存里解析出的候选设置；文件里没有的部分为 None，提交时不动对应的现有设置。"""

    kind: str                         # 上面三类之一
    has_sim_section: bool             # 旧参数文件有没有 sim_control 段；另两类恒为 True
    identity: str | None              # 系统 key；身份未知（旧参数文件没有 sim_control 段）为 None
    identity_inferred: bool           # 身份是按红光推断的（原始 SIM 对象里没有非空的 system）
    sim_config: AppConfig | None      # SIM 候选：已过原始字段检查、规范整数值小数、解析、DAQ 线位校验
    legacy_camera: LegacyCameraValues | None
    save: SaveSettings | None
    system_settings: dict | None      # 原始键值的深拷贝（旧键名原样保留）
    ignored_keys: tuple[str, ...]     # 旧参数文件里不认识、会被忽略的顶层键（按文件里的顺序）


# ============================================================================
# 合并
# ============================================================================


def clone_sim_app_config(config):
    """通过配置序列化往返生成深拷贝，避免直接修改调用方持有的 AppConfig。"""
    return app_config_from_dict(app_config_to_dict(config))


def merge_sim_candidate(base_config: AppConfig, candidate: AppConfig) -> AppConfig:
    """把已解析的 SIM 候选合并进当前配置，返回新对象；两个入参都不改，结果也不与它们共用对象。

    从 ``clone_sim_app_config(base_config)`` 出发，换上候选的 daq、camera、timing、z_scan、reconstruction、
    pattern_files、selected_laser_nm、red_laser_nm；``selected_running_order`` 置空（连上 SLM 后按新波长重选）；
    ``config_path`` 保持当前配置的。backend（SDK 路径、仿真开关）、led_power、``system``（配置归属）、
    ``save``、``system_settings`` 都不动。若源或目标是 AOTF v26，本机的 DAQ、红光及整个 AOTF
    段都不由实验文件覆盖，实验的红光选择映射到本机固定红光波长。
    """
    merged = clone_sim_app_config(base_config)
    # AOTF wiring and its commissioning are tied to the machine, never to an experiment.
    # Preserve them even when the current machine is still v25 and the source is v26.
    keep_local_wiring = base_config.aotf is not None or candidate.aotf is not None
    if not keep_local_wiring:
        merged.daq = copy.deepcopy(candidate.daq)
    merged.camera = copy.deepcopy(candidate.camera)
    merged.timing = copy.deepcopy(candidate.timing)
    merged.z_scan = copy.deepcopy(candidate.z_scan)
    merged.reconstruction = copy.deepcopy(candidate.reconstruction)
    merged.pattern_files = list(candidate.pattern_files)
    merged.selected_laser_nm = candidate.selected_laser_nm
    # 机器红光身份必须随配置一起合并，否则加载 647 机器配置会回落默认 638。
    if not keep_local_wiring:
        merged.red_laser_nm = candidate.red_laser_nm
    elif candidate.selected_laser_nm in (638, 647):
        # A stored "red" selection refers to this machine's fixed red channel.
        merged.selected_laser_nm = base_config.red_laser_nm
    merged.selected_running_order = ""
    # LED 的本机连接参数和工作预设由当前机器管理，旧实验配置不覆盖它。
    merged.config_path = base_config.config_path
    return merged


def merge_legacy_sim_control_payload(base_config, legacy_payload):
    """把旧配置文件中的 SIM 片段合并到当前默认配置，同时保留当前配置路径。

    ``legacy_payload`` 是原始的 ``sim_control`` 字典，用 ``app_config_from_dict`` 宽松解析后交给
    ``merge_sim_candidate``；为空时返回 ``base_config`` 的拷贝（``clone_sim_app_config``）。
    """
    if not legacy_payload:
        return clone_sim_app_config(base_config)
    return merge_sim_candidate(base_config, app_config_from_dict(legacy_payload))


# ============================================================================
# 识别
# ============================================================================


def _declared_version(payload: dict, owner: str) -> int | None:
    """一份 SIM 对象（整份文件，或 sim_control 段）自己声明的 ``config_version``；没有时返回 None。

    不是整数（布尔、字符串、``25.0`` 都不算）→ ``bad_version``；大于当前版本 → ``too_new``。
    ``owner`` 是原因里的主语（“这份文件”“sim_control 段”）。
    """
    if "config_version" not in payload:
        return None
    version = payload["config_version"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise SettingsFileError(
            "bad_version", [f"{owner}的 config_version 必须是整数，{_actual_text(version)}"]
        )
    if version > AOTF_CONFIG_VERSION:
        raise SettingsFileError(
            "too_new",
            [
                f"{owner}是 v{version}，比当前程序支持的 v{AOTF_CONFIG_VERSION} 新，是更新版本的程序写的；"
                "请先更新代码再打开，免得旧程序丢掉新字段后再写回"
            ],
        )
    return version


def classify_settings_payload(raw: object, *, system_param_keys: Collection[str] = ()) -> str:
    """识别一份设置 JSON 是哪一类：返回 ``KIND_V25_CONFIG`` / ``KIND_LEGACY_CONFIG`` / ``KIND_LEGACY_PARAMS``。

    参数：
        raw: 读到的 JSON（不会被修改）。
        system_param_keys: 系统专用参数的键（含旧键名），由系统代码传入（微流控传 51 项键名加旧键名，FLM 传空）；
            文件里只有这类键时也认作旧参数文件。

    判断顺序见模块文档串；哪一类都不是时抛 ``SettingsFileError``（``not_object``、``bad_version``、
    ``too_new``、``unrelated``）。
    """
    if not isinstance(raw, dict):
        raise SettingsFileError("not_object", [f"顶层必须是 JSON 对象，{_actual_text(raw)}"])
    version = _declared_version(raw, "这份文件")
    if version == AOTF_CONFIG_VERSION:
        # A declared v26 file must go through its strict parser even if sections are missing.
        return KIND_V25_CONFIG
    present = [name for name in _CONFIG_SECTIONS if name in raw]
    if len(present) == len(_CONFIG_SECTIONS):
        return KIND_V25_CONFIG if version == CURRENT_CONFIG_VERSION else KIND_LEGACY_CONFIG
    known = _SHARED_LEGACY_KEYS | frozenset(system_param_keys)
    if not present and any(key in known for key in raw):
        return KIND_LEGACY_PARAMS
    if present:
        missing = [name for name in _CONFIG_SECTIONS if name not in raw]
        detail = f"有 {'、'.join(present)} 段，缺 {'、'.join(missing)} 段（SIM 配置这三段都要在）"
    else:
        detail = "没有 daq、camera、timing 段，也没有认得的参数键（sim_control、sim_save_*、spb_sCMOS_* 等）"
    raise SettingsFileError("unrelated", [f"不是 SIM 配置，也不是旧参数文件：{detail}"])


# ============================================================================
# 候选
# ============================================================================


def _parse_v25_object(
    payload: dict,
    *,
    check_system_settings: Callable[[dict], list[str]] | None,
    where: str,
) -> AppConfig:
    """声明 v25 的 SIM 对象：严格读取，``StrictConfigError`` 换成 ``SettingsFileError``（kind 不变）。

    ``where`` 加在每条原因前面（整份文件为空，sim_control 段是“sim_control 段：”）。
    """
    try:
        return parse_v25_payload(payload, system=None, check_system_settings=check_system_settings)
    except StrictConfigError as exc:
        raise SettingsFileError(exc.kind, [where + reason for reason in exc.reasons]) from exc


def _has_nonblank_system(payload: dict) -> bool:
    value = payload.get("system")
    return isinstance(value, str) and bool(value.strip())


def _parse_old_sim_object(payload: dict, *, where: str) -> tuple[AppConfig, bool]:
    """没有版本或小于 25 的 SIM 对象：先走升级链和兼容转换，再把结果当 v25 字典严格检查。

    返回 ``(SIM 候选, 身份是否按红光推断)``；``payload`` 必须是调用方自己的副本（升级链会改它）。
    """
    inferred = not _has_nonblank_system(payload)
    try:
        upgraded = app_config_to_dict(app_config_from_dict(payload))
    except Exception as exc:  # 升级链和解析器抛什么都按“解析失败”拒绝，原因照抄
        raise SettingsFileError("parse_failed", [where + (str(exc) or type(exc).__name__)]) from exc
    return _parse_v25_object(upgraded, check_system_settings=None, where=where), inferred


def _parse_sim_section(section: object) -> tuple[AppConfig, bool]:
    """旧参数文件的 sim_control 段：按它自己声明的版本选路径；返回 ``(SIM 候选, 身份是否按红光推断)``。"""
    owner = f"{LEGACY_SIM_SECTION_KEY} 段"
    if not isinstance(section, dict):
        raise SettingsFileError("bad_fields", [f"{owner}必须是 JSON 对象，{_actual_text(section)}"])
    where = f"{owner}："
    if _declared_version(section, owner) in (CURRENT_CONFIG_VERSION, AOTF_CONFIG_VERSION):
        return _parse_v25_object(section, check_system_settings=None, where=where), False
    return _parse_old_sim_object(section, where=where)


def _integer_problem(label: str, value: object, *, limit_to_int32: bool = True) -> str | None:
    """整数（收有限的整数值小数，如 2304.0）；布尔、字符串、null、非整数值小数、非有限值都不收。

    还要在 32 位有符号整数范围内：这些值最终交给界面控件（``QSpinBox``），范围外的整数会让 PyQt 抛
    ``OverflowError``（与严格读取的原始字段检查同一条规则）。``limit_to_int32=False`` 只给“下一个号”用：
    它不交给控件，且保存文件夹里有 14 位时间戳开头的文件时会合法地超过 32 位（同 ``save.next_number``）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return f"{label} 必须是整数，{_actual_text(value)}"
    if not _is_finite_number(value):
        return f"{label} 必须是有限数值，{_actual_text(value)}"
    if isinstance(value, float) and not value.is_integer():
        return f"{label} 必须是整数，{_actual_text(value)}"
    return int32_range_problem(label, value) if limit_to_int32 else None


def _number_problem(label: str, value: object) -> str | None:
    """数值（整数或小数）；布尔、字符串、null、非有限值都不收。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return f"{label} 必须是数值（整数或小数），{_actual_text(value)}"
    if not _is_finite_number(value):
        return f"{label} 必须是有限数值，{_actual_text(value)}"
    return None


def _string_problem(label: str, value: object) -> str | None:
    if not isinstance(value, str):
        return f"{label} 必须是字符串，{_actual_text(value)}"
    return None


def _pick(payload: dict, keys: tuple[str, ...]) -> tuple[str | None, object]:
    """依次试 ``keys``，返回 ``(原因里用的键名, 值)``；都不在时返回 ``(None, None)``。"""
    for key in keys:
        if key in payload:
            label = key if key == keys[0] else f"{key}（{keys[0]} 的旧键名）"
            return label, payload[key]
    return None, None


def _parse_legacy_camera(payload: dict) -> LegacyCameraValues:
    """不带 sim_control 段的旧参数文件里的 SIM 相机界面值：先查类型，再补缺省、换算曝光。"""
    values: dict[str, int | float] = {}
    problems: list[str] = []
    for name, keys, default, integral in _LEGACY_CAMERA_FIELDS:
        label, value = _pick(payload, keys)
        if label is None:
            values[name] = default
            continue
        problem = _integer_problem(label, value) if integral else _number_problem(label, value)
        if problem is not None:
            problems.append(problem)
        else:
            values[name] = int(value) if integral else value
    if problems:
        raise SettingsFileError("bad_legacy_camera", problems)
    return LegacyCameraValues(
        width=values["width"],
        height=values["height"],
        exposure_ms=normalize_legacy_sim_exposure_setting(values["exposure_ms"]),
        roi_x=values["roi_x"],
        roi_y=values["roi_y"],
    )


def _parse_legacy_save(payload: dict) -> SaveSettings:
    """旧参数文件里的保存路径和编号：先查类型，再补缺省、规范编号；文件夹和后缀原样保留（窗口应用时再规范化）。"""
    folder_label, folder = _pick(payload, (_FOLDER_KEY,))
    suffix_label, suffix = _pick(payload, (_SUFFIX_KEY, _SUFFIX_OLD_KEY))
    start_label, start_number = _pick(payload, (_START_NUMBER_KEY,))
    next_label, next_number = _pick(payload, (_NEXT_NUMBER_KEY,))
    problems = [
        problem
        for label, value, check in (
            (folder_label, folder, _string_problem),
            (suffix_label, suffix, _string_problem),
            (start_label, start_number, _integer_problem),
            # “下一个号”不套 32 位范围（它不交给控件，见 ``_integer_problem``）。
            (next_label, next_number, functools.partial(_integer_problem, limit_to_int32=False)),
        )
        if label is not None and (problem := check(label, value)) is not None
    ]
    if problems:
        raise SettingsFileError("bad_legacy_save", problems)
    if folder_label is None:
        folder = SaveSettings().folder
    if suffix_label is None:
        suffix = ""
    if start_label is None:
        start_number = 1
    if next_label is None:
        next_number = start_number  # 缺键时等于起始号（规范之前的值，同现有读取代码）
    return SaveSettings(
        folder=folder,
        suffix=suffix,
        start_number=max(1, min(_SAVE_START_NUMBER_MAX, int(start_number))),
        next_number=max(1, int(next_number)),
    )


def _collect_system_settings(
    payload: dict,
    system_param_keys: frozenset[str],
    check_system_settings: Callable[[dict], list[str]] | None,
) -> dict | None:
    """旧参数文件里属于 ``system_param_keys`` 的键（按文件顺序、旧键名原样）；一个都没有时返回 None。"""
    present = [key for key in payload if key in system_param_keys]
    if not present:
        return None
    settings = {key: payload[key] for key in present}  # payload 已是入参的深拷贝
    if check_system_settings is not None:
        try:
            errors = check_system_settings(copy.deepcopy(settings))
        except Exception as exc:  # 检查函数出错也不放行（同严格读取）
            raise SettingsFileError(
                "bad_system_settings", [f"系统参数检查出错：{type(exc).__name__}: {exc}"]
            ) from exc
        if errors:
            raise SettingsFileError("bad_system_settings", [str(error) for error in errors])
    return settings


def _parse_legacy_params(
    payload: dict,
    *,
    system_param_keys: frozenset[str],
    check_system_settings: Callable[[dict], list[str]] | None,
) -> SettingsCandidate:
    """旧参数文件的候选；``payload`` 是入参的深拷贝。"""
    has_sim_section = LEGACY_SIM_SECTION_KEY in payload
    sim_config: AppConfig | None = None
    identity: str | None = None
    identity_inferred = False
    legacy_camera: LegacyCameraValues | None = None
    if has_sim_section:
        sim_config, identity_inferred = _parse_sim_section(payload[LEGACY_SIM_SECTION_KEY])
        identity = sim_config.system
    elif any(key in payload for key in (*LEGACY_SIM_CAMERA_KEYS, *LEGACY_SIM_CAMERA_FALLBACK_KEYS)):
        # 现有读取代码只在没有 sim_control 段时才用这几项。
        legacy_camera = _parse_legacy_camera(payload)
    save = _parse_legacy_save(payload) if any(key in payload for key in LEGACY_SAVE_PATH_KEYS) else None
    system_settings = _collect_system_settings(payload, system_param_keys, check_system_settings)
    known = _SHARED_LEGACY_KEYS | system_param_keys
    ignored_keys = tuple(key for key in payload if key not in known or key in LEGACY_RETIRED_KEYS)
    return SettingsCandidate(
        kind=KIND_LEGACY_PARAMS,
        has_sim_section=has_sim_section,
        identity=identity,
        identity_inferred=identity_inferred,
        sim_config=sim_config,
        legacy_camera=legacy_camera,
        save=save,
        system_settings=system_settings,
        ignored_keys=ignored_keys,
    )


def parse_settings_candidate(
    raw: object,
    *,
    system_param_keys: Collection[str] = (),
    check_system_settings: Callable[[dict], list[str]] | None = None,
) -> SettingsCandidate:
    """识别一份设置 JSON 并在内存里解析出候选设置；任何一项不通过抛 ``SettingsFileError``，整份拒绝。

    参数：
        raw: 读到的 JSON（不会被修改：先深拷贝再处理）。
        system_param_keys: 同 ``classify_settings_payload``；旧参数文件里这些键收进 ``system_settings``。
        check_system_settings: 系统专用参数的检查函数（微流控传 ``parse_microfluidics_settings`` 的错误列表，
            FLM 传 None），收到 ``system_settings`` 的深拷贝，返回中文错误列表；有错误或抛异常 →
            ``bad_system_settings``。用在 v25 配置的 ``system_settings`` 和旧参数文件的系统参数上，不用在旧参数
            文件的 ``sim_control`` 副本上。

    各类候选的内容见模块文档串和 ``SettingsCandidate``。
    """
    kind = classify_settings_payload(raw, system_param_keys=system_param_keys)
    payload = copy.deepcopy(raw)
    if kind == KIND_V25_CONFIG:
        config = _parse_v25_object(payload, check_system_settings=check_system_settings, where="")
        return SettingsCandidate(
            kind=kind,
            has_sim_section=True,
            identity=config.system,
            identity_inferred=False,
            sim_config=config,
            legacy_camera=None,
            save=copy.deepcopy(config.save),
            system_settings=copy.deepcopy(config.system_settings),
            ignored_keys=(),
        )
    if kind == KIND_LEGACY_CONFIG:
        config, identity_inferred = _parse_old_sim_object(payload, where="")
        return SettingsCandidate(
            kind=kind,
            has_sim_section=True,
            identity=config.system,
            identity_inferred=identity_inferred,
            sim_config=config,
            legacy_camera=None,
            save=None,
            system_settings=None,
            ignored_keys=(),
        )
    return _parse_legacy_params(
        payload,
        system_param_keys=frozenset(system_param_keys),
        check_system_settings=check_system_settings,
    )


def load_settings_candidate(
    path: str | Path,
    *,
    system_param_keys: Collection[str] = (),
    check_system_settings: Callable[[dict], list[str]] | None = None,
) -> SettingsCandidate:
    """读一份设置文件并解析出候选设置：``read_config_json`` + ``parse_settings_candidate``；只读，不新建任何文件。

    文件不存在、开头有 BOM、读不了或不是合法 JSON、顶层不是对象时按严格读取的 kind（``missing``、``bom``、
    ``not_json``、``not_object``）拒绝；之后的拒绝同 ``parse_settings_candidate``。错误都带 ``path``。
    """
    location = str(Path(path))
    try:
        raw = read_config_json(path)
    except StrictConfigError as exc:
        raise SettingsFileError(exc.kind, exc.reasons, location) from exc
    try:
        return parse_settings_candidate(
            raw,
            system_param_keys=system_param_keys,
            check_system_settings=check_system_settings,
        )
    except SettingsFileError as exc:
        raise SettingsFileError(exc.kind, exc.reasons, location) from exc
