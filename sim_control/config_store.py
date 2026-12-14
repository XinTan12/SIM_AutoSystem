"""SIM 配置文件读写、版本迁移与校验。

作用：
    本文件是 ``AppConfig`` 数据类与磁盘上 JSON 配置文件之间的唯一桥梁：
        - ``load_app_config(path)``：从 JSON 读取并升级到当前 schema 版本（宽松读取：补缺失字段、
          做兼容转换；读旧文件、迁移命令读旧配置时用）。
        - ``load_app_config_strict(path, system=...)``：严格读取本系统的正式配置（v25/v26），在补任何
          默认值之前逐条检查，不合格抛 ``StrictConfigError``，不新建、不改写文件；相关的
          ``read_config_json`` / ``parse_v25_payload`` / ``check_raw_app_config`` /
          ``normalize_integral_floats`` 也给旧格式识别和迁移命令用。
        - ``save_app_config(config, path)``：把 ``AppConfig`` 原子地写回 JSON（同目录临时文件 +
          fsync + ``os.replace``，失败时目标文件不变）。写的就是调用方给的固定路径，不解析链接；
          路径是符号链接时抛 ``ConfigTargetLinkError``。
        - ``app_config_from_dict`` / ``app_config_to_dict``：纯转换函数，
          便于测试与界面层不依赖文件系统。
        - ``_MIGRATIONS`` 串联版本迁移（v0→v1→v2→v3），让旧配置不会因为字段
          变更而失效。
        - ``validate_app_config``：在加载/保存前做范围校验，把错误尽早暴露。

协作关系：
    上游：``sim_control/gui.py``、``systems/microfluidics/control_wangbo/main.py``、
          ``systems/<系统>/app.py`` 等所有需要持久化配置的入口。
    下游：``models.py``（数据类与默认值）。
    相关：``tests/test_config_validation.py`` / ``test_legacy_sim_config_migration.py`` /
          ``test_config_system_identity.py`` / ``test_config_v25.py``（v25、严格读取、原子写）
          覆盖本文件全部分支。

关键概念：
    - ``CURRENT_CONFIG_VERSION``：直连 DIO 默认版本与旧配置的迁移目标。
      ``AOTF_CONFIG_VERSION`` 是仅由显式离线导入启用的微流控本机配置版本。
    - ``default_config_path()`` / ``set_default_config_path()``：进程级默认配置路径。
      各系统入口在 import 主窗口前把它设成本系统的配置路径；没设时就是
      ``DEFAULT_CONFIG_PATH``（微流控配置）。设了覆盖后，无参 ``load_app_config()``
      找不到文件会直接报错，不新建默认配置，也不回落到 ``LEGACY_CONFIG_PATH``。
    - ``LEGACY_CONFIG_PATH``：仓库根目录的旧 ``sim_control_config.json``，
      仅在没有覆盖、且默认路径没有文件时回落使用，加载后立刻迁移到默认目录。
    - 迁移链：``v0→v1``（640nm → 638nm 重命名）、``v1→v2``（补 simulation_mode
      默认）、``v2→v3``（补 ``selected_running_order``）……``v23→v24``（补顶层
      ``system`` 系统身份：缺失时按红光推断，647 → ``flm``，其余 → ``microfluidics``）、
      ``v24→v25``（补默认存图设置 ``save`` 和空的系统专用参数 ``system_settings``）。
    - ``system_settings``：系统专用参数（微流控的界面参数等），本文件只原样读写深拷贝，
      严格读取只查它是 JSON 对象，内容交给系统代码传入的检查函数。
    - ``system``：这份配置属于哪套 SIM 系统。本文件只校验格式
      （``^[a-z][a-z0-9_]*$``），不认识具体有哪些系统（登记表在 ``systems/``）。

维护要点：
    - 直连 DIO 配置结构变更须同步处理旧版本迁移，不能由迁移隐式启用 AOTF。
    - ``save_app_config`` 会把 ``config_path`` 写回 ``config`` 对象，确保
      下次保存默认沿用相同路径。
    - 不要在本文件做硬件 SDK 调用或 GUI 弹窗；它只处理纯文本配置 IO。
"""

from __future__ import annotations

import codecs
from collections.abc import Callable
import copy
from dataclasses import asdict, fields as dataclass_fields, is_dataclass
from decimal import Decimal
from functools import lru_cache
import json
import logging
import math
from numbers import Real
import os
from pathlib import Path
import re
import stat
import time
import types
import typing

from .aotf import AotfConfig
from .models import (
    AppConfig,
    DEFAULT_MASK_RADIUS_MM,
    DEFAULT_SIM_OBJECTIVE_ID,
    BackendConfig,
    CameraConfig,
    DaqLineConfig,
    LedPowerConfig,
    DEFAULT_RED_LASER_NM,
    DEFAULT_SYSTEM,
    RED_EQUIVALENT_WAVELENGTHS,
    RED_LASER_CHOICES,
    ReconstructionConfig,
    SIM_OBJECTIVES,
    SLM_ENABLE_GUARD_RECOMMENDED_US,
    SUPPORTED_LASERS,
    SaveSettings,
    TimingConfig,
    Z_SCAN_CENTER_DIRECTIONS,
    Z_SCAN_DIRECTIONS,
    Z_SCAN_EXPOSURE_PRESETS_MS,
    Z_SCAN_FOCUS_METRICS,
    ZScanConfig,
    supported_lasers_for,
)
from .sim_camera_presets import DEFAULT_SIM_CAMERA_SIZE
from .waveform import parse_line_name, validate_daq_line_config
from .z_stability import (
    ZAcquisitionPositionSettings,
    ZStabilitySettings,
    validate_z_acquisition_position_settings,
    validate_z_stability_settings,
)


logger = logging.getLogger(__name__)


# 仓库根目录（``sim_control/`` 的上一级）。其它路径常量都以它为基准。
APP_ROOT = Path(__file__).resolve().parent.parent
# 默认配置文件路径：微流控系统（SIM-Microfluidics）的配置。两套系统各有配置，见 ``systems/`` 登记表。
DEFAULT_CONFIG_PATH = APP_ROOT / "systems" / "microfluidics" / "config" / "sim_control_config.json"
# 旧版本的根目录配置路径。新代码不再使用，但加载逻辑会回落兼容，免得用户的旧 JSON 丢失。
LEGACY_CONFIG_PATH = APP_ROOT / "sim_control_config.json"

# 默认与旧配置的迁移目标仍为直连 DIO v25；AOTF v26 只能显式启用。
CURRENT_CONFIG_VERSION = 25
AOTF_CONFIG_VERSION = 26
DEFAULT_RECONSTRUCTION_OUTPUT_DIR = "data/reconstruction"
RECONSTRUCTION_SAVED_PARAMS_FALLBACKS = {"fail", "estimate"}

# 配置顶层 ``system`` 的合法格式：小写字母开头，后面只有小写字母、数字、下划线。
# 共用核心只校验格式，不认识具体有哪些系统（系统登记表在 ``systems/``，核心不能 import 它）。
_SYSTEM_KEY_PATTERN = re.compile(r"[a-z][a-z0-9_]*")
# 旧配置没有 ``system`` 时按红光推断：第四路红光 647 nm 那台是 SIM-FLM，其余是默认系统
# （SIM-Microfluidics，红光 638 nm）。
_FLM_SYSTEM = "flm"
_FLM_RED_LASER_NM = 647

# 进程级默认配置路径覆盖；``None`` 表示没有覆盖，默认路径就是 ``DEFAULT_CONFIG_PATH``。
# 由各系统入口在 import 主窗口前用 ``set_default_config_path`` 设置。
_default_config_path_override: Path | None = None


def set_default_config_path(path: str | os.PathLike[str] | None) -> None:
    """设置进程级默认配置路径覆盖；传 ``None`` 复位为 ``DEFAULT_CONFIG_PATH``。

    用途：
        两套系统各有配置文件。系统入口（``systems/<系统>/app.py``）在 import 主窗口之前
        调用本函数，把默认路径设成本系统的配置；此后无参 ``load_app_config()``、
        ``config_path`` 为空的 ``save_app_config``、``app_config_from_dict`` 的路径回落
        都落到这份配置上，主窗口代码不用改。

    注意：
        覆盖生效时，无参 ``load_app_config()`` 遇到文件不存在会抛 ``FileNotFoundError``，
        不会新建默认配置（文件由系统入口的启动前检查负责准备）。
        空字符串不是合法路径，直接报 ``ValueError``；要复位请传 ``None``。
    """
    global _default_config_path_override
    if path is None:
        _default_config_path_override = None
        return
    path_text = os.fspath(path)
    if not str(path_text).strip():
        raise ValueError("Default config path override must not be empty; pass None to reset it.")
    _default_config_path_override = Path(path_text)


def default_config_path() -> Path:
    """返回当前生效的默认配置路径：设了覆盖就返回覆盖，否则返回 ``DEFAULT_CONFIG_PATH``。"""
    if _default_config_path_override is not None:
        return _default_config_path_override
    return DEFAULT_CONFIG_PATH


def infer_system_from_red_laser(red_laser_nm: object) -> str:
    """按第四路红光波长推断配置属于哪套系统：647 → ``"flm"``，其余 → ``"microfluidics"``。

    只用于没有 ``system`` 的配置（schema v24 之前的旧配置，或 ``system`` 缺失/为空）。
    能用 ``int()`` 转成整数且等于 647 才算 FLM，字符串 ``"647"`` 也算；转不成整数的
    （``None``、``"abc"`` 等）一律按默认系统 ``microfluidics`` 处理。
    """
    try:
        red_nm = int(red_laser_nm)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_SYSTEM
    return _FLM_SYSTEM if red_nm == _FLM_RED_LASER_NM else DEFAULT_SYSTEM


def _is_blank_system(value: object) -> bool:
    """``system`` 是否为空字符串（去掉首尾空白后为空）；``None`` 等非字符串不算空。"""
    return isinstance(value, str) and not value.strip()


def _merge_list(values: list[str], desired_length: int = 9) -> list[str]:
    """把 pattern 文件列表对齐到 ``desired_length``（默认 9 = SIM9 帧数）。

    用途：
        旧配置可能只存 0/6/12 项 pattern；本函数保证写回 JSON 与加载后内存
        中的列表长度始终为 9，避免下游 ``run_single_acquisition`` 越界。
    """
    # 1) 先截断到目标长度（多余项丢弃，通常表示旧 schema 多写了备份槽位）。
    merged = list(values[:desired_length])
    # 2) 不足则用空字符串补齐到 ``desired_length``；空字符串表示「该槽位未使用」。
    if len(merged) < desired_length:
        merged.extend([""] * (desired_length - len(merged)))
    return merged


def _parse_bool_field(value: object, field_name: str) -> bool:
    """严格解析配置布尔值，并兼容旧 JSON 的 0/1 与字符串表示。"""
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in ("true", "1"):
            return True
        if normalized in ("false", "0"):
            return False
    raise ValueError(
        f"{field_name} must be a boolean (true/false or 1/0), got {value!r}"
    )


def _migrate_red_laser_aliases(payload: dict) -> dict:
    """归一**最老的错误红光命名 640** 到默认 638；**不再**触碰 647 与 DAQ 线键。

    双机红光（638/647）说明：638 与 647 都是真实、合法的机器红光波长身份，历史上"统一
    压成 638"的逻辑会丢失 647 机器身份，已废除。本函数只处理最老的错误命名 ``640``
    （既不是 638 也不是 647 的合法身份，是早期笔误），把 ``selected_laser_nm`` 与
    ``otf_640_path``/``estimated_params_640_path`` 归一到默认红光 638。

    DAQ 红光线键的中性化（``laser_638/647/640_line`` → ``laser_red_line``）以及 647 身份
    的推断/保留，统一交给 ``_migrate_v12_to_v13``——这里**刻意不动 DAQ**，以免在迁移链
    早期（v0→v1 / v11→v12）就把 ``laser_647_line`` 证据消耗掉，导致 v13 无法据它推断红光。
    """
    selected = payload.get("selected_laser_nm")
    try:
        selected_nm = int(selected) if selected is not None else None
    except (TypeError, ValueError):
        selected_nm = None
    if selected_nm == 640:
        payload["selected_laser_nm"] = 638

    if isinstance(payload.get("reconstruction"), dict):
        reconstruction = dict(payload.get("reconstruction") or {})
        for legacy_key, current_key in (
            ("otf_640_path", "otf_638_path"),
            ("estimated_params_640_path", "estimated_params_638_path"),
        ):
            value = reconstruction.pop(legacy_key, "")
            if value and current_key not in reconstruction:
                reconstruction[current_key] = value
        payload["reconstruction"] = reconstruction
    return payload


def _infer_red_laser_nm(payload: dict) -> int:
    """从 payload 推断机器第四路红光波长（638/647）。

    优先级：① 显式 ``red_laser_nm``（校验 ∈ RED_LASER_CHOICES，否则默认）；
    ② 647 证据（``selected_laser_nm==647`` / daq 非空 ``laser_647_line`` /
    reconstruction 非空 ``otf_647_path`` 或 ``estimated_params_647_path``）→ 647；
    ③ 否则默认 ``DEFAULT_RED_LASER_NM``（638）。

    必须在合并 ``laser_647_line``→``laser_red_line`` **之前**调用，否则线键证据已被消耗。
    """
    explicit = payload.get("red_laser_nm")
    try:
        explicit_nm = int(explicit) if explicit is not None else None
    except (TypeError, ValueError):
        explicit_nm = None
    if explicit_nm in RED_LASER_CHOICES:
        return explicit_nm

    selected = payload.get("selected_laser_nm")
    try:
        selected_nm = int(selected) if selected is not None else None
    except (TypeError, ValueError):
        selected_nm = None
    if selected_nm == 647:
        return 647

    daq = payload.get("daq") or {}
    if isinstance(daq, dict) and str(daq.get("laser_647_line", "")).strip():
        return 647

    reconstruction = payload.get("reconstruction") or {}
    if isinstance(reconstruction, dict) and (
        str(reconstruction.get("otf_647_path", "")).strip()
        or str(reconstruction.get("estimated_params_647_path", "")).strip()
    ):
        return 647

    return DEFAULT_RED_LASER_NM


def _migrate_v0_to_v1(payload: dict) -> dict:
    """v0 -> v1 migration: rename legacy 640 nm red-laser fields to 638 nm."""
    payload = _migrate_red_laser_aliases(payload)
    payload["config_version"] = 1
    return payload


def _migrate_v1_to_v2(payload: dict) -> dict:
    """v1 → v2 迁移：补齐 ``backend.simulation_mode`` 默认字段。"""
    # 1) backend 段是可选的，缺失时按空字典处理。
    backend = dict(payload.get("backend") or {})
    # 2) 旧配置不一定写过 simulation_mode，``setdefault`` 保证不覆盖用户已设置的值。
    backend.setdefault("simulation_mode", False)
    payload["backend"] = backend
    # 3) 版本号 +1，链式迁移逻辑据此前进。
    payload["config_version"] = 2
    return payload


def _migrate_v2_to_v3(payload: dict) -> dict:
    """v2 → v3 迁移：补齐 ``selected_running_order`` 字段。

    背景：
        2026-04-26 SLM 改走 Running Order 之后新增此字段；旧配置缺少该键时
        给空字符串作为安全默认（GUI 会显示「SLM 未连接」）。
    """
    # 仅当顶层字典缺少键时补默认值；``setdefault`` 不会覆盖已有数据。
    payload.setdefault("selected_running_order", "")
    payload["config_version"] = 3
    return payload


def _migrate_v3_to_v4(payload: dict) -> dict:
    """v3 → v4 migration: add pre-SIM z-scan autofocus settings."""
    payload.setdefault("z_scan", asdict(ZScanConfig()))
    payload["config_version"] = 4
    return payload


def _migrate_v4_to_v5(payload: dict) -> dict:
    """v4 -> v5 migration: add SIM9 reconstruction settings."""
    payload.setdefault("reconstruction", asdict(ReconstructionConfig()))
    payload["config_version"] = 5
    return payload


def _migrate_v5_to_v6(payload: dict) -> dict:
    """v5 -> v6 migration: add reconstruction output path and enable recon by default."""
    reconstruction = dict(payload.get("reconstruction") or {})
    reconstruction["enabled"] = True
    reconstruction.setdefault("output_path", "")
    payload["reconstruction"] = reconstruction
    payload["config_version"] = 6
    return payload


def _reconstruction_output_dir_from_legacy_value(value: object) -> str:
    raw = str(value or "").strip()
    if not raw:
        return DEFAULT_RECONSTRUCTION_OUTPUT_DIR
    trimmed = raw.rstrip("/\\")
    if trimmed.lower().endswith((".tif", ".tiff")):
        separator_index = max(trimmed.rfind("/"), trimmed.rfind("\\"))
        if separator_index > 0:
            return trimmed[:separator_index]
        return DEFAULT_RECONSTRUCTION_OUTPUT_DIR
    return raw


def _migrate_v6_to_v7(payload: dict) -> dict:
    """v6 -> v7 migration: treat reconstruction output_path as an output directory."""
    reconstruction = dict(payload.get("reconstruction") or {})
    reconstruction["output_path"] = _reconstruction_output_dir_from_legacy_value(
        reconstruction.get("output_path", "")
    )
    payload["reconstruction"] = reconstruction
    payload["config_version"] = 7
    return payload


def _migrate_v7_to_v8(payload: dict) -> dict:
    """v7 -> v8 migration: drop formal Z-scan cancel return-to-start setting."""
    z_scan = dict(payload.get("z_scan") or {})
    z_scan.pop("return_to_start_on_cancel", None)
    payload["z_scan"] = z_scan
    payload["config_version"] = 8
    return payload


def _migrate_v8_to_v9(payload: dict) -> dict:
    """v8 -> v9 migration: raise slm_enable_guard_us below the R11 tHWAT margin.

    背景：
        R11 数据手册 PD0011CA Table 7-1 规定 EXT_RUN 拉高后最长 500 µs（tHWAT）
        才进入 Active Mode；旧默认 guard=50 µs 会让首个 SLM trigger 在 [HWA h]
        RO 激活完成前被丢弃（第一帧黑帧 + 图案错位一帧）。低于推荐值的旧配置
        统一抬到 ``SLM_ENABLE_GUARD_RECOMMENDED_US``；用户仍可事后手动调低。
    """
    timing = dict(payload.get("timing") or {})
    try:
        guard_value = int(timing.get("slm_enable_guard_us", 0))
    except (TypeError, ValueError):
        guard_value = 0
    if guard_value < SLM_ENABLE_GUARD_RECOMMENDED_US:
        timing["slm_enable_guard_us"] = SLM_ENABLE_GUARD_RECOMMENDED_US
    payload["timing"] = timing
    payload["config_version"] = 9
    return payload


def _migrate_v9_to_v10(payload: dict) -> dict:
    """v9 -> v10 migration: 补齐 BackendConfig 的 Ti2 路径字段默认空串。

    背景：
        v10 把 Nikon Ti2 ZDrive 的 DLL / SDK wrapper 路径纳入 ``BackendConfig``，
        以便按配置定位 SDK 而非硬编码推导（见 AGENTS.md「SDK 定位不要硬编码，
        优先走配置」）。旧配置没有这两个键，统一 ``setdefault`` 为空字符串；
        空串表示沿用 ``Ti2ZStageAdapter`` 内部默认推导路径，运行行为与 v9 一致。
    """
    backend = dict(payload.get("backend") or {})
    backend.setdefault("ti2_dll_path", "")
    backend.setdefault("ti2_sdk_module_path", "")
    payload["backend"] = backend
    payload["config_version"] = 10
    return payload


def _migrate_v10_to_v11(payload: dict) -> dict:
    """v10 -> v11 migration: 补齐 saved-params 与异步落盘相关重建字段。

    背景：
        v11 为 SIM9 重建新增 saved-params 快路径（~45ms 热）与异步落盘控制。生产现场
        标定好每波长 ``.mat`` 后可置 ``use_saved_params=True``；但旧配置通常还没有
        ``.mat`` 路径。为遵守"仿真优先"硬约束、避免升级后默认配置直接无法重建，迁移时
        若旧配置没有任何 ``estimated_params_*_path``，强制 ``use_saved_params=False``，
        让旧配置升级后仍走 estimate 路径，由用户标定后自行开启 saved。
    """
    reconstruction = dict(payload.get("reconstruction") or {})
    reconstruction.setdefault("use_saved_params", False)
    reconstruction.setdefault("saved_params_fallback", "fail")
    for wavelength in SUPPORTED_LASERS:
        reconstruction.setdefault(f"estimated_params_{wavelength}_path", "")
    reconstruction.setdefault("save_reconstruction_output", True)
    reconstruction.setdefault("async_save_reconstruction_output", True)
    reconstruction.setdefault("save_queue_maxsize", 4)
    has_saved_params = any(
        str(reconstruction.get(f"estimated_params_{wavelength}_path", "")).strip()
        for wavelength in SUPPORTED_LASERS
    )
    if not has_saved_params:
        reconstruction["use_saved_params"] = False
    payload["reconstruction"] = reconstruction
    payload["config_version"] = 11
    return payload


def _migrate_v11_to_v12(payload: dict) -> dict:
    """v11 -> v12 migration: 归一最老的错误红光命名 640，并补齐 638 重建字段。

    注意：双机红光改造后本步**不再**把 647 压成 638（647 身份保留给 v13 推断）；
    ``_migrate_red_laser_aliases`` 现在只处理 640。这里仍 ``setdefault`` 638 OTF/params
    字段，保证旧 v11 配置升级后有完整的 638 字段。
    """
    payload = _migrate_red_laser_aliases(payload)
    reconstruction = dict(payload.get("reconstruction") or {})
    reconstruction.setdefault("otf_638_path", "")
    reconstruction.setdefault("estimated_params_638_path", "")
    payload["reconstruction"] = reconstruction
    payload["config_version"] = 12
    return payload


def _migrate_v12_to_v13(payload: dict) -> dict:
    """v12 -> v13 migration: 第四路红光波长按机器可配置（638/647）。

    取代历史"统一压成 638"：
      1) **先**按 647 证据推断 ``red_laser_nm``（``_infer_red_laser_nm`` 须在合并线键前调）；
      2) DAQ 红光线键 ``laser_638/647/640_line`` 统一合并到中性 ``laser_red_line``
         （保留线值，首个非空者胜出，不覆盖已有 ``laser_red_line``）；
      3) reconstruction 补齐 647 OTF/params 字段；
      4) 校正 ``selected_laser_nm`` 使其 ∈ ``supported_lasers_for(red_laser_nm)``
         （选中的另一红光身份归位到本机红光；非红光的 405/488/561 保持不变）。
    """
    # 1) 先推断红光身份（必须在消耗 laser_647_line 之前）。
    red_laser_nm = _infer_red_laser_nm(payload)
    payload["red_laser_nm"] = red_laser_nm

    # 2) DAQ 红光线键统一中性化为 laser_red_line。
    daq = dict(payload.get("daq") or {})
    legacy_laser_line = ""
    for legacy_key in ("laser_640_line", "laser_647_line", "laser_638_line"):
        value = daq.pop(legacy_key, "")
        if value and not legacy_laser_line:
            legacy_laser_line = value
    if legacy_laser_line and not str(daq.get("laser_red_line", "")).strip():
        daq["laser_red_line"] = legacy_laser_line
    if daq or "daq" in payload:
        payload["daq"] = daq

    # 3) 补齐 647 重建字段（与 638 字段并存，按机器波长取用）。
    reconstruction = dict(payload.get("reconstruction") or {})
    reconstruction.setdefault("otf_647_path", "")
    reconstruction.setdefault("estimated_params_647_path", "")
    payload["reconstruction"] = reconstruction

    # 4) 校正 selected_laser_nm：选中的红光身份归位到本机红光，保证三方一致。
    selected = payload.get("selected_laser_nm")
    try:
        selected_nm = int(selected) if selected is not None else None
    except (TypeError, ValueError):
        selected_nm = None
    if selected_nm in RED_EQUIVALENT_WAVELENGTHS and selected_nm != red_laser_nm:
        payload["selected_laser_nm"] = red_laser_nm

    payload["config_version"] = 13
    return payload


def _migrate_v13_to_v14(payload: dict) -> dict:
    """v13 -> v14 migration: persist focus selection and discard stale absolute Z starts.

    Existing Z-Scan behavior selected the best focus plane.  Defaulting the new flag to
    ``True`` preserves that behavior instead of silently switching upgraded configs to the
    reserved Z-stack mode.  ``start_um`` is intentionally reset because each run must start
    from the stage's current position rather than a machine-specific saved coordinate.
    """
    z_scan = dict(payload.get("z_scan") or {})
    z_scan.setdefault("select_focus_plane", True)
    z_scan["start_um"] = None
    payload["z_scan"] = z_scan
    payload["config_version"] = 14
    return payload


def _migrate_v14_to_v15(payload: dict) -> dict:
    """v14 -> v15 migration: add opt-out return-to-initial-Z behavior.

    The removed ``return_to_start_on_cancel`` flag had different cancellation
    semantics and must not seed the new normal-completion return option.
    """
    z_scan = dict(payload.get("z_scan") or {})
    z_scan.pop("return_to_start_on_cancel", None)
    z_scan.setdefault("return_to_initial_z", True)
    payload["z_scan"] = z_scan
    payload["config_version"] = 15
    return payload


def _parse_z_stability_payload(payload: object) -> ZStabilitySettings:
    """Keep explicit settings intact and reject malformed stability objects."""
    if not isinstance(payload, dict):
        raise ValueError("z_scan.stability must be an object.")
    unknown_fields = set(payload) - set(asdict(ZStabilitySettings()))
    if unknown_fields:
        names = ", ".join(sorted(str(name) for name in unknown_fields))
        raise ValueError(f"z_scan.stability contains unknown fields: {names}.")
    return ZStabilitySettings(**payload)


def _migrate_v15_to_v16(payload: dict) -> dict:
    """v15 -> v16: persist readback stability thresholds before Z imaging."""
    z_scan_payload = payload.get("z_scan", {})
    if not isinstance(z_scan_payload, dict):
        raise ValueError("z_scan must be an object.")
    z_scan = dict(z_scan_payload)
    stability = _parse_z_stability_payload(z_scan.get("stability", {}))
    z_scan["stability"] = asdict(stability)
    payload["z_scan"] = z_scan
    payload["config_version"] = 16
    return payload


def validate_z_scan_test_observation_ms(value: object) -> float:
    """Return a finite positive test observation time without coercing strings or bools."""
    message = "z_scan.test_observation_ms must be a finite number greater than 0."
    if isinstance(value, bool) or not isinstance(value, Real):
        raise ValueError(message)
    try:
        observation_ms = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(message) from exc
    if not math.isfinite(observation_ms) or observation_ms <= 0.0:
        raise ValueError(message)
    return observation_ms


def _migrate_v16_to_v17(payload: dict) -> dict:
    """v16 -> v17: add position-test observation time without changing calibrated thresholds."""
    z_scan_payload = payload.get("z_scan", {})
    if not isinstance(z_scan_payload, dict):
        raise ValueError("z_scan must be an object.")
    z_scan = dict(z_scan_payload)
    z_scan.setdefault("test_observation_ms", ZScanConfig().test_observation_ms)
    payload["z_scan"] = z_scan
    payload["config_version"] = 17
    return payload


def _parse_z_acquisition_position_payload(payload: object) -> ZAcquisitionPositionSettings:
    """Parse the formal acquisition gate without borrowing legacy stability values."""
    if not isinstance(payload, dict):
        raise ValueError("z_scan.acquisition_position_check must be an object.")
    unknown_fields = set(payload) - set(asdict(ZAcquisitionPositionSettings()))
    if unknown_fields:
        names = ", ".join(sorted(str(name) for name in unknown_fields))
        raise ValueError(f"z_scan.acquisition_position_check contains unknown fields: {names}.")
    settings = ZAcquisitionPositionSettings(**payload)
    validate_z_acquisition_position_settings(settings)
    return settings


def _migrate_v17_to_v18(payload: dict) -> dict:
    """Add pre/post-capture single-read gates; preserve legacy and custom settings."""
    z_scan_payload = payload.get("z_scan", {})
    if not isinstance(z_scan_payload, dict):
        raise ValueError("z_scan must be an object.")
    z_scan = dict(z_scan_payload)
    settings = _parse_z_acquisition_position_payload(z_scan.get("acquisition_position_check", {}))
    z_scan["acquisition_position_check"] = asdict(settings)
    payload["z_scan"] = z_scan
    payload["config_version"] = 18
    return payload


def validate_led_power_config(config: LedPowerConfig) -> None:
    """仅校验串口参数；工作预设错误不能阻断连接和关闭输出。"""
    if not isinstance(config.port, str):
        raise ValueError("led_power.port must be a string.")
    for field_name in ("baud_rate", "timeout_ms"):
        value = getattr(config, field_name)
        if type(value) is not int or value <= 0:
            raise ValueError(f"led_power.{field_name} must be a positive integer.")
    for field_name in ("usb_vid", "usb_pid"):
        value = getattr(config, field_name)
        if type(value) is not int or not 0 <= value <= 0xFFFF:
            raise ValueError(f"led_power.{field_name} must be an integer between 0 and 65535.")


def validate_led_power_output_config(config: LedPowerConfig) -> None:
    """确认 OFF 后校验预设；按十进制分辨率检查，不静默四舍五入。"""
    for field_name, units, precision in (
        ("voltage_v", 100, "0.01 V"), ("current_a", 1000, "0.001 A"),
    ):
        value = getattr(config, field_name)
        if type(value) not in (int, float):
            raise ValueError(f"led_power.{field_name} must be a number (not a boolean).")
        decimal_value = Decimal(str(value))
        if not decimal_value.is_finite() or decimal_value < 0:
            raise ValueError(f"led_power.{field_name} must be finite and non-negative.")
        numerator, denominator = decimal_value.as_integer_ratio()
        if (numerator * units) % denominator:
            raise ValueError(f"led_power.{field_name} must have {precision} precision.")
    for field_name in ("ovp_enabled", "ocp_enabled"):
        if type(getattr(config, field_name)) is not bool:
            raise ValueError(f"led_power.{field_name} must be a boolean.")


def _parse_led_power_payload(payload: object) -> LedPowerConfig:
    if not isinstance(payload, dict):
        raise ValueError("led_power must be an object.")
    unknown = set(payload) - set(LedPowerConfig.__dataclass_fields__)
    if unknown:
        names = ", ".join(sorted(unknown))
        raise ValueError(f"led_power contains unknown fields: {names}.")
    config = LedPowerConfig(**payload)
    validate_led_power_config(config)
    config.port = config.port.strip()
    return config


def _migrate_v18_to_v19(payload: dict) -> dict:
    """补齐 LED 连接参数，保留已有自定义值及其它配置段。"""
    led_payload = payload.get("led_power", {})
    if not isinstance(led_payload, dict):
        raise ValueError("led_power must be an object.")
    led_power = dict(led_payload)
    defaults = asdict(LedPowerConfig())
    for name in ("port", "baud_rate", "timeout_ms", "usb_vid", "usb_pid"):
        led_power.setdefault(name, defaults[name])
    payload["led_power"] = led_power
    payload["config_version"] = 19
    return payload


def _migrate_v19_to_v20(payload: dict) -> dict:
    """仅补缺失工作预设，保留已有值；非法预设在确认关闭输出后报错。"""
    led_payload = payload.get("led_power", {})
    if not isinstance(led_payload, dict):
        raise ValueError("led_power must be an object.")
    led_power = dict(led_payload)
    defaults = asdict(LedPowerConfig())
    for name in ("voltage_v", "current_a", "ovp_enabled", "ocp_enabled"):
        led_power.setdefault(name, defaults[name])
    payload["led_power"] = led_power
    payload["config_version"] = 20
    return payload


def _migrate_v20_to_v21(payload: dict) -> dict:
    """Add the radius selector without changing existing machine or calibration settings."""
    payload.setdefault("mask_radius_mm", DEFAULT_MASK_RADIUS_MM)
    payload["config_version"] = 21
    return payload


def _migrate_v21_to_v22(payload: dict) -> dict:
    """Derive mask radius from the connected SLM instead of saved settings."""
    payload.pop("mask_radius_mm", None)
    payload["config_version"] = 22
    return payload


def _migrate_v22_to_v23(payload: dict) -> dict:
    """Persist the selected objective used by the illumination NA calculation."""
    reconstruction = dict(payload.get("reconstruction") or {})
    reconstruction.setdefault("objective_id", DEFAULT_SIM_OBJECTIVE_ID)
    payload["reconstruction"] = reconstruction
    payload["config_version"] = 23
    return payload


def _migrate_v23_to_v24(payload: dict) -> dict:
    """v23 -> v24：补顶层 ``system``（这份配置属于哪套 SIM 系统）。

    ``system`` 缺失或为空字符串时按第四路红光推断（``infer_system_from_red_laser``）：
    ``red_laser_nm`` 为 647 → ``flm``，其余 → ``microfluidics``；没有 ``red_laser_nm`` 时按默认
    红光 638，即 ``microfluidics``。本步在迁移链末尾，更老的配置已经过 v12→v13 的红光归一
    （640 → 638、按 647 证据推断 ``red_laser_nm``），所以这里用的是归一后的值。
    已有的非空 ``system`` 原样保留，格式留给 ``app_config_from_dict`` 校验。
    """
    if "system" not in payload or _is_blank_system(payload["system"]):
        payload["system"] = infer_system_from_red_laser(
            payload.get("red_laser_nm", DEFAULT_RED_LASER_NM)
        )
    payload["config_version"] = 24
    return payload


def _migrate_v24_to_v25(payload: dict) -> dict:
    """v24 -> v25：补存图设置 ``save`` 和系统专用参数 ``system_settings``。

    没有 ``save`` 就补默认值（默认文件夹、无后缀、起始号和下一个号都是 1），没有
    ``system_settings`` 就补空对象；已有的原样保留，类型留给 ``app_config_from_dict`` 校验。
    旧的存图设置和微流控参数原来在共用的 ``lastConfiguration.json`` 里，由迁移命令另行导入，
    这里不去找。
    """
    if "save" not in payload:
        payload["save"] = asdict(SaveSettings())
    if "system_settings" not in payload:
        payload["system_settings"] = {}
    payload["config_version"] = 25
    return payload


# 迁移链表：(适用起始版本, 迁移函数)；按顺序串联，逐版本前进。
_MIGRATIONS: list[tuple[int, callable]] = [
    (0, _migrate_v0_to_v1),
    (1, _migrate_v1_to_v2),
    (2, _migrate_v2_to_v3),
    (3, _migrate_v3_to_v4),
    (4, _migrate_v4_to_v5),
    (5, _migrate_v5_to_v6),
    (6, _migrate_v6_to_v7),
    (7, _migrate_v7_to_v8),
    (8, _migrate_v8_to_v9),
    (9, _migrate_v9_to_v10),
    (10, _migrate_v10_to_v11),
    (11, _migrate_v11_to_v12),
    (12, _migrate_v12_to_v13),
    (13, _migrate_v13_to_v14),
    (14, _migrate_v14_to_v15),
    (15, _migrate_v15_to_v16),
    (16, _migrate_v16_to_v17),
    (17, _migrate_v17_to_v18),
    (18, _migrate_v18_to_v19),
    (19, _migrate_v19_to_v20),
    (20, _migrate_v20_to_v21),
    (21, _migrate_v21_to_v22),
    (22, _migrate_v22_to_v23),
    (23, _migrate_v23_to_v24),
    (24, _migrate_v24_to_v25),
]


def _run_migrations(payload: dict) -> dict:
    """按版本顺序执行配置迁移，把旧 JSON 升级到当前 schema。

    用途：
        新加载的 dict 可能是 v0 / v1 / v2 / v3 任一版本；本函数把它一路升到
        ``CURRENT_CONFIG_VERSION``。中途若某步抛错，迁移在出错点停止，
        外层调用方应捕获并提示用户重置或手动迁移。
    """
    # 1) 读取当前版本号，缺失视为 v0（最古早格式）。
    version = int(payload.get("config_version", 0))
    # 2) 依次比对迁移起始版本，命中则执行并刷新本地版本号。
    for from_version, migrate_fn in _MIGRATIONS:
        if version <= from_version:
            payload = migrate_fn(payload)
            # 迁移函数自身会写新版本号；这里再读一次以容忍迁移函数遗漏。
            version = int(payload.get("config_version", from_version + 1))
    return payload


def _parse_system_field(payload: dict, red_laser_nm: int) -> str:
    """解析配置顶层 ``system``：去首尾空白；缺失或为空时按 ``red_laser_nm`` 推断；校验格式。

    只校验格式 ``^[a-z][a-z0-9_]*$``，不认识具体系统；不合法（如 ``"FLM"``、``"1abc"``、
    ``"a-b"``、JSON ``null``）时抛 ``ValueError``，与 ``objective_id`` 未知时的报错方式一致。
    """
    if "system" not in payload:
        return infer_system_from_red_laser(red_laser_nm)
    raw_system = payload["system"]
    system = str(raw_system).strip()
    if not system:
        return infer_system_from_red_laser(red_laser_nm)
    if _SYSTEM_KEY_PATTERN.fullmatch(system) is None:
        raise ValueError(
            f"Invalid system: {raw_system!r} (expected lowercase letters, digits or "
            "underscores, starting with a letter)"
        )
    return system


def _parse_save_number(value: object, field_name: str) -> int:
    """存图编号：不小于 1 的整数；整数值小数（如 ``3.0``）收下并转成 ``int``，布尔、字符串都拒绝。"""
    number: int | None = None
    if isinstance(value, bool):
        number = None
    elif isinstance(value, int):
        number = value
    elif isinstance(value, float) and math.isfinite(value) and value.is_integer():
        number = int(value)
    if number is None or number < 1:
        raise ValueError(f"{field_name} must be an integer >= 1, got {value!r}.")
    return number


def _parse_save_payload(payload: object) -> SaveSettings:
    """解析 ``save`` 段（schema v25）：缺的字段用默认值；类型或取值不对就报错并写明字段。"""
    if not isinstance(payload, dict):
        raise ValueError("save must be an object.")
    defaults = SaveSettings()
    texts: dict[str, str] = {}
    for name in ("folder", "suffix"):
        value = payload.get(name, getattr(defaults, name))
        if not isinstance(value, str):
            raise ValueError(f"save.{name} must be a string, got {value!r}.")
        texts[name] = value
    return SaveSettings(
        folder=texts["folder"],
        suffix=texts["suffix"],
        start_number=_parse_save_number(payload.get("start_number", defaults.start_number), "save.start_number"),
        next_number=_parse_save_number(payload.get("next_number", defaults.next_number), "save.next_number"),
    )


def _parse_system_settings_payload(payload: object) -> dict:
    """解析 ``system_settings`` 段（schema v25）：必须是 JSON 对象，深拷贝原样保留，内容由系统代码解释。"""
    if not isinstance(payload, dict):
        raise ValueError("system_settings must be an object.")
    return copy.deepcopy(payload)


def app_config_to_dict(config: AppConfig) -> dict:
    """把 ``AppConfig`` 展开为可写入 JSON 的 schema 字典。

    用途：
        - ``save_app_config`` 在写盘前调用本函数得到纯字典。
        - 单元测试可以脱离文件直接断言 JSON 结构。

    维护要点：
        - 不把本机绝对 ``config_path`` 写入 JSON：避免在多机环境下回放配置时
          锁定到陌生路径。
        - 强制对 ``pattern_files`` 做 ``_merge_list`` 对齐，保证 9 项不变。
        - v25 共写出 15 个顶层键（``STRICT_TOP_LEVEL_KEYS``），含 ``save`` 和 ``system_settings``。
    """
    # 1) ``asdict`` 递归把 dataclass 转成 dict，子配置一并展开。
    payload = asdict(config)
    # 2) 移除本机路径，避免不同机器加载时出现陌生绝对路径。
    payload.pop("config_path", None)
    # 3) 强制对 pattern_files 做长度对齐，写盘格式始终 9 项。
    payload["pattern_files"] = _merge_list(payload.get("pattern_files", []))
    # 4) ``system_settings`` 原样写出深拷贝：写出的字典与配置对象互不影响。
    payload["system_settings"] = copy.deepcopy(config.system_settings)
    # 5) 写盘前强制标当前 schema 版本：防止 ``AppConfig`` 默认值漂移时写出
    #    过期版本号、导致下次加载重跑迁移（迁移非幂等时会出错）。
    if config.aotf is None:
        if config.config_version == AOTF_CONFIG_VERSION:
            raise ValueError("AOTF v26 cannot be serialized without its AOTF settings")
        payload.pop("aotf", None)
        payload["config_version"] = CURRENT_CONFIG_VERSION
    else:
        validate_aotf_installation(config)
        payload["aotf"] = config.aotf.to_payload()
        payload["config_version"] = AOTF_CONFIG_VERSION
    return payload


def app_config_from_dict(payload: dict) -> AppConfig:
    """从 JSON 字典恢复 ``AppConfig``，并完成旧字段兼容、默认值补齐。

    流程：
        1. 复制 dict 防止外部副作用，再跑迁移链升级 schema 版本。
        2. 逐段构造子 dataclass（DAQ/Camera/Timing/Backend）。
        3. 补齐 9 项 pattern_files，解析并校验 ``system``，并强制 ``config_version`` 标到当前版本。
        4. 解析 ``save``（文件夹、后缀是字符串；两个号是不小于 1 的整数）和 ``system_settings``
           （必须是 JSON 对象，深拷贝原样保留）；缺这两段时用默认值，类型不对报 ``ValueError``。

    注意：
        本函数既补缺失字段、又做兼容转换，看不出原始 JSON 的类型错误；本系统的正式配置要先经
        ``check_raw_app_config`` 检查原始字段（严格读取 ``parse_v25_payload`` 已包含这一步）。
    """
    # 1) 用 dict 副本喂迁移链，避免修改调用方传入的对象。
    #    注意：绝不在迁移链外再调用 ``_migrate_red_laser_aliases``——历史上那条二次调用会把
    #    每次加载的 647 机器配置重新压回 638（命门）。红光身份归一只在迁移链内（v13）处理。
    payload = _run_migrations(dict(payload))
    version = int(payload.get("config_version", CURRENT_CONFIG_VERSION))
    if version > AOTF_CONFIG_VERSION:
        raise ValueError(f"Unsupported SIM configuration version: {version}")
    if version != AOTF_CONFIG_VERSION and "aotf" in payload:
        raise ValueError("AOTF settings require config_version 26")
    if version == AOTF_CONFIG_VERSION:
        daq_raw = payload.get("daq")
        keys = {item.name for item in dataclass_fields(DaqLineConfig)}
        if not isinstance(daq_raw, dict) or not keys.issubset(daq_raw):
            raise ValueError("AOTF v26 requires explicit DAQ device and wiring")
        system_raw = payload.get("system")
        if not isinstance(system_raw, str) or system_raw.strip() != "microfluidics":
            raise ValueError("AOTF v26 requires explicit microfluidics system identity")
        if "red_laser_nm" not in payload:
            raise ValueError("AOTF v26 requires an explicit red wavelength")
    # 2) 各子配置直接用 ``**`` 解包：缺失字段由 dataclass 默认值兜底。
    daq = DaqLineConfig(**(payload.get("daq") or {}))
    camera = CameraConfig(**(payload.get("camera") or {}))
    timing = TimingConfig(**(payload.get("timing") or {}))
    # 3) backend 段需要显式 ``str(...)`` / ``bool(...)`` 规整，因为旧 JSON
    #    可能用 ``null`` 或 ``1/0`` 表达，dataclass 默认值无法直接吸收。
    backend_payload = payload.get("backend") or {}
    backend = BackendConfig(
        fusion_bt_sdk_path=str(backend_payload.get("fusion_bt_sdk_path", "")),
        slm_sdk_path=str(backend_payload.get("slm_sdk_path", "")),
        ti2_dll_path=str(backend_payload.get("ti2_dll_path", "")),
        ti2_sdk_module_path=str(backend_payload.get("ti2_sdk_module_path", "")),
        simulation_mode=bool(backend_payload.get("simulation_mode", False)),
    )
    led_power = _parse_led_power_payload(payload.get("led_power", {}))
    z_scan_payload = payload.get("z_scan", {})
    if not isinstance(z_scan_payload, dict):
        raise ValueError("z_scan must be an object.")
    z_scan = ZScanConfig(
        enabled=_parse_bool_field(z_scan_payload.get("enabled", True), "z_scan.enabled"),
        start_um=(
            None
            if z_scan_payload.get("start_um", None) in (None, "")
            else float(z_scan_payload.get("start_um"))
        ),
        select_focus_plane=_parse_bool_field(
            z_scan_payload.get("select_focus_plane", True),
            "z_scan.select_focus_plane",
        ),
        return_to_initial_z=_parse_bool_field(
            z_scan_payload.get("return_to_initial_z", True),
            "z_scan.return_to_initial_z",
        ),
        direction=str(z_scan_payload.get("direction", "positive_z")),
        step_um=float(z_scan_payload.get("step_um", 0.3)),
        num_steps=int(z_scan_payload.get("num_steps", 10)),
        exposure_preset_ms=int(z_scan_payload.get("exposure_preset_ms", 8)),
        focus_metric=str(z_scan_payload.get("focus_metric", "sml")),
        stability=_parse_z_stability_payload(z_scan_payload.get("stability", {})),
        test_observation_ms=validate_z_scan_test_observation_ms(
            z_scan_payload.get("test_observation_ms", ZScanConfig().test_observation_ms)
        ),
        acquisition_position_check=_parse_z_acquisition_position_payload(
            z_scan_payload.get("acquisition_position_check", {})
        ),
    )
    reconstruction_payload = payload.get("reconstruction") or {}
    objective_id = str(reconstruction_payload.get("objective_id", DEFAULT_SIM_OBJECTIVE_ID))
    if objective_id not in SIM_OBJECTIVES:
        raise ValueError(f"Unknown SIM objective: {objective_id!r}")
    theta_values = tuple(int(value) for value in reconstruction_payload.get("theta_ratio", (1, 1, 1)))
    if len(theta_values) != 3:
        theta_values = (1, 1, 1)
    reconstruction = ReconstructionConfig(
        enabled=bool(reconstruction_payload.get("enabled", True)),
        backend=str(reconstruction_payload.get("backend", "sim_wiener_gpu")),
        device=str(reconstruction_payload.get("device", "cuda")),
        dtype=str(reconstruction_payload.get("dtype", "single")),
        otf_405_path=str(reconstruction_payload.get("otf_405_path", "")),
        otf_488_path=str(reconstruction_payload.get("otf_488_path", "")),
        otf_561_path=str(reconstruction_payload.get("otf_561_path", "")),
        otf_638_path=str(reconstruction_payload.get("otf_638_path", "")),
        otf_647_path=str(reconstruction_payload.get("otf_647_path", "")),
        background_path=str(reconstruction_payload.get("background_path", "")),
        output_path=str(reconstruction_payload.get("output_path", DEFAULT_RECONSTRUCTION_OUTPUT_DIR)),
        wiener=float(reconstruction_payload.get("wiener", 2.0)),
        pixel_size_nm=float(reconstruction_payload.get("pixel_size_nm", 65.0)),
        excitation_na=float(reconstruction_payload.get("excitation_na", 1.49)),
        objective_id=objective_id,
        theta_ratio=theta_values,
        recon_group_batch=int(reconstruction_payload.get("recon_group_batch", 1)),
        use_saved_params=bool(reconstruction_payload.get("use_saved_params", False)),
        saved_params_fallback=str(reconstruction_payload.get("saved_params_fallback", "fail")),
        estimated_params_405_path=str(reconstruction_payload.get("estimated_params_405_path", "")),
        estimated_params_488_path=str(reconstruction_payload.get("estimated_params_488_path", "")),
        estimated_params_561_path=str(reconstruction_payload.get("estimated_params_561_path", "")),
        estimated_params_638_path=str(reconstruction_payload.get("estimated_params_638_path", "")),
        estimated_params_647_path=str(reconstruction_payload.get("estimated_params_647_path", "")),
        save_reconstruction_output=bool(reconstruction_payload.get("save_reconstruction_output", True)),
        async_save_reconstruction_output=bool(
            reconstruction_payload.get("async_save_reconstruction_output", True)
        ),
        save_queue_maxsize=int(reconstruction_payload.get("save_queue_maxsize", 4)),
    )
    # 4) pattern_files 对齐到 9，并提取顶层用户选择字段。
    pattern_files = _merge_list(payload.get("pattern_files", []))
    selected_running_order = str(payload.get("selected_running_order", ""))
    selected_laser_nm = int(payload.get("selected_laser_nm", 488))
    red_laser_nm = int(payload.get("red_laser_nm", DEFAULT_RED_LASER_NM))
    # 5) 系统身份：缺失或为空时按上面解析出的红光推断；格式不合法直接报错，不静默改成默认系统。
    system = _parse_system_field(payload, red_laser_nm)
    # 6) 存图设置与系统专用参数（v25）：缺失时用默认值，类型不对报错。
    save = _parse_save_payload(payload.get("save", {}))
    system_settings = _parse_system_settings_payload(payload.get("system_settings", {}))
    # 7) ``config_path`` 在 JSON 中通常为空，回落到当前默认配置路径（``default_config_path()``，
    #    系统入口设过覆盖时就是本系统的配置）的字符串。
    config_path = str(payload.get("config_path", default_config_path()))
    aotf = AotfConfig.from_payload(payload.get("aotf")) if version == AOTF_CONFIG_VERSION else None
    config = AppConfig(
        daq=daq,
        camera=camera,
        timing=timing,
        backend=backend,
        led_power=led_power,
        z_scan=z_scan,
        reconstruction=reconstruction,
        pattern_files=pattern_files,
        selected_running_order=selected_running_order,
        selected_laser_nm=selected_laser_nm,
        red_laser_nm=red_laser_nm,
        system=system,
        save=save,
        system_settings=system_settings,
        config_version=version,
        config_path=config_path,
        aotf=aotf,
    )
    validate_aotf_installation(config)
    return config


def validate_aotf_installation(config: AppConfig) -> None:
    """Prevent a v26 calibration from being used with another system or DIO wiring."""
    if config.aotf is None:
        if config.config_version == AOTF_CONFIG_VERSION:
            raise ValueError("Missing AOTF settings for config_version 26")
        return
    if config.system != "microfluidics" or config.red_laser_nm != 638:
        raise ValueError("AOTF v26 is only supported on microfluidics with the 638 nm red channel")
    config.aotf.validate()
    validate_daq_line_config(config.daq)
    for role, expected in (
        ("laser_405_line", 9), ("laser_488_line", 10), ("laser_561_line", 11), ("laser_red_line", 12),
    ):
        device, port, line = parse_line_name(getattr(config.daq, role))
        if (device, port, line) != (config.daq.device_name, 0, expected):
            raise ValueError(f"AOTF {role} must use {config.daq.device_name}/port0/line{expected}")


def validate_app_config(config: AppConfig) -> list[str]:
    """集中校验 ``AppConfig`` 字段范围，把错误打包成可在 UI 弹窗中显示的字符串列表。

    返回：
        错误信息列表；空列表表示通过校验。

    维护要点：
        - 错误消息使用英文短句，方便日志/界面统一；调用方可自行翻译。
        - 校验维度覆盖相机 ROI、曝光、超时；时序采样率与脉冲宽度；激光波长与 pattern 数量。
    """
    errors: list[str] = []
    try:
        validate_aotf_installation(config)
    except (ValueError, TypeError) as exc:
        errors.append(str(exc))
    camera = config.camera
    timing = config.timing

    # 1) 相机基本字段必须为正整数，否则 DCAM 设置时会被 SDK 拒绝。
    if camera.exposure_us <= 0:
        errors.append("camera.exposure_us must be greater than 0.")
    if camera.roi_width <= 0:
        errors.append("camera.roi_width must be greater than 0.")
    if camera.roi_height <= 0:
        errors.append("camera.roi_height must be greater than 0.")
    if camera.roi_x < 0:
        errors.append("camera.roi_x must be >= 0.")
    if camera.roi_y < 0:
        errors.append("camera.roi_y must be >= 0.")
    # 2) ROI 不能超过 Fusion BT 传感器物理边界；尺寸统一引用
    #    ``sim_camera_presets.DEFAULT_SIM_CAMERA_SIZE``，避免 2304 双源硬编码。
    sensor_width, sensor_height = DEFAULT_SIM_CAMERA_SIZE
    if camera.roi_x + camera.roi_width > sensor_width:
        errors.append(f"camera ROI width exceeds the {sensor_width} px sensor bounds.")
    if camera.roi_y + camera.roi_height > sensor_height:
        errors.append(f"camera ROI height exceeds the {sensor_height} px sensor bounds.")
    # 3) 相机超时不应小于 100 ms，否则容易误报 timeout。
    if camera.timeout_ms < 100:
        errors.append("camera.timeout_ms must be >= 100.")

    # 4) DAQ 时序：采样率不能低于 1 kHz，脉冲与保护时间必须为正。
    if timing.sample_rate_hz < 1000:
        errors.append("timing.sample_rate_hz must be >= 1000.")
    if timing.edge_pulse_us <= 0:
        errors.append("timing.edge_pulse_us must be greater than 0.")
    if timing.slm_enable_guard_us <= 0:
        errors.append("timing.slm_enable_guard_us must be greater than 0.")
    if timing.inter_frame_gap_us < 0:
        errors.append("timing.inter_frame_gap_us must be >= 0.")

    z_scan = config.z_scan
    try:
        validate_z_acquisition_position_settings(z_scan.acquisition_position_check)
    except (TypeError, ValueError) as exc:
        errors.append(f"z_scan.acquisition_position_check: {exc}")
    try:
        validate_z_stability_settings(z_scan.stability)
    except (TypeError, ValueError) as exc:
        errors.append(f"z_scan.stability: {exc}")
    try:
        validate_z_scan_test_observation_ms(z_scan.test_observation_ms)
    except (TypeError, ValueError) as exc:
        errors.append(str(exc))
    if z_scan.direction not in Z_SCAN_DIRECTIONS:
        errors.append(f"z_scan.direction must be one of {Z_SCAN_DIRECTIONS}.")
    if z_scan.step_um <= 0:
        errors.append("z_scan.step_um must be greater than 0.")
    if not 1 <= z_scan.num_steps <= 1000:
        errors.append("z_scan.num_steps must be between 1 and 1000.")
    elif z_scan.direction in Z_SCAN_CENTER_DIRECTIONS and z_scan.num_steps % 2 != 0:
        errors.append("z_scan.num_steps must be even for center directions.")
    if int(z_scan.exposure_preset_ms) not in Z_SCAN_EXPOSURE_PRESETS_MS:
        errors.append(f"z_scan.exposure_preset_ms must be one of {Z_SCAN_EXPOSURE_PRESETS_MS}.")
    if z_scan.focus_metric not in Z_SCAN_FOCUS_METRICS:
        errors.append(f"z_scan.focus_metric must be one of {Z_SCAN_FOCUS_METRICS}.")

    reconstruction = config.reconstruction
    if reconstruction.backend != "sim_wiener_gpu":
        errors.append("reconstruction.backend must be 'sim_wiener_gpu'.")
    if reconstruction.dtype not in {"single", "float32", "fp32", "double", "float64", "fp64"}:
        errors.append("reconstruction.dtype must be single/float32/fp32 or double/float64/fp64.")
    if reconstruction.wiener <= 0:
        errors.append("reconstruction.wiener must be greater than 0.")
    if reconstruction.pixel_size_nm <= 0:
        errors.append("reconstruction.pixel_size_nm must be greater than 0.")
    if reconstruction.excitation_na <= 0:
        errors.append("reconstruction.excitation_na must be greater than 0.")
    if reconstruction.objective_id not in SIM_OBJECTIVES:
        errors.append("reconstruction.objective_id must identify a supported SIM objective.")
    if reconstruction.recon_group_batch < 1:
        errors.append("reconstruction.recon_group_batch must be >= 1.")
    if reconstruction.output_path.strip().lower().endswith((".tif", ".tiff")):
        errors.append("reconstruction.output_path must be an output directory, not a TIFF file.")
    if tuple(reconstruction.theta_ratio) == () or any(int(value) <= 0 for value in reconstruction.theta_ratio):
        errors.append("reconstruction.theta_ratio values must be positive.")
    if reconstruction.saved_params_fallback not in RECONSTRUCTION_SAVED_PARAMS_FALLBACKS:
        errors.append(
            "reconstruction.saved_params_fallback must be one of "
            f"{sorted(RECONSTRUCTION_SAVED_PARAMS_FALLBACKS)}."
        )
    if reconstruction.save_queue_maxsize < 1:
        errors.append("reconstruction.save_queue_maxsize must be >= 1.")
    if reconstruction.enabled:
        otf_field = f"otf_{int(config.selected_laser_nm)}_path"
        if not reconstruction.otf_path_for_wavelength(config.selected_laser_nm).strip():
            errors.append(f"reconstruction.{otf_field} must be set when reconstruction is enabled.")
        # saved-params 生产档：启用 saved 时所选波长 .mat 必须配置且存在；缺失直接阻止
        # 正式采集（不静默降级），与 saved_params_fallback="fail" 的安全语义一致。
        if reconstruction.use_saved_params:
            params_field = f"estimated_params_{int(config.selected_laser_nm)}_path"
            params_path = reconstruction.estimated_params_path_for_wavelength(config.selected_laser_nm).strip()
            if not params_path:
                errors.append(
                    f"reconstruction.{params_field} must be set when use_saved_params is enabled."
                )
            elif not Path(params_path).is_file():
                errors.append(
                    f"reconstruction.{params_field} file does not exist: {params_path}"
                )

    # 5) 顶层用户选择：红光波长身份合法；采集波长必须在本机四档内；非 RO 模式 pattern 9 项。
    if config.red_laser_nm not in RED_LASER_CHOICES:
        errors.append(f"red_laser_nm must be one of {RED_LASER_CHOICES}.")
    machine_lasers = supported_lasers_for(config.red_laser_nm)
    if config.selected_laser_nm not in machine_lasers:
        errors.append(f"selected_laser_nm must be one of {machine_lasers}.")
    if not config.selected_running_order and len(config.pattern_files) != 9:
        errors.append("pattern_files must contain exactly 9 entries.")
    return errors


def load_app_config(path: str | Path | None = None) -> AppConfig:
    """从指定（或默认）路径读取配置，完成迁移和数据类转换。

    路径解析顺序：
        1. 传入 ``path`` 不为空 → 直接使用。
        2. ``path`` 为空 → 用 ``default_config_path()``（设了覆盖就是覆盖路径，否则
           ``DEFAULT_CONFIG_PATH``）。
           - 覆盖生效且文件不存在 → 抛 ``FileNotFoundError``（消息带路径）；不新建默认配置，
             也不回落到 ``LEGACY_CONFIG_PATH``。
           - 没有覆盖、``DEFAULT_CONFIG_PATH`` 不存在但 ``LEGACY_CONFIG_PATH`` 存在
             → 读旧路径并立刻搬到默认路径。
        3. 路径都不存在（且没有覆盖，或显式传了 ``path``）→ 创建默认 ``AppConfig`` 并写盘，
           返回新对象。

    副作用：
        - 当回落到旧路径或创建默认时，会**写盘**保存一份新的默认配置。
        - 修改返回的 ``AppConfig.config_path`` 字段为实际加载路径。
    """
    # 1) 解析候选路径：显式参数优先，否则用当前默认路径（可能是系统入口设的覆盖）。
    config_path = Path(path or default_config_path())
    # 2) 覆盖生效、调用方又没传 path：文件应由系统入口的启动前检查准备好。找不到就报错，
    #    不在这里新建默认配置，也不走下面的旧路径回落，免得悄悄用错或写出另一套默认值。
    if not path and _default_config_path_override is not None and not config_path.exists():
        raise FileNotFoundError(
            f"SIM config file not found: {config_path} "
            "(default config path is overridden; no default config is created)"
        )
    # 3) 旧路径回落：仅当用户未显式指定 ``path`` 且默认文件不存在时启用，
    #    避免显式指向某个不存在的路径时被旧路径"吞掉"。
    if not path and not config_path.exists() and LEGACY_CONFIG_PATH.exists():
        with LEGACY_CONFIG_PATH.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        config = app_config_from_dict(payload)
        config.config_path = str(config_path)
        # 把旧路径内容立刻另存到新路径，下次启动就走正常分支。
        save_app_config(config, config_path)
        return config
    # 4) 默认路径不存在：创建默认 AppConfig 并写盘，返回新对象。
    if not config_path.exists():
        config = AppConfig(config_path=str(config_path))
        save_app_config(config, config_path)
        return config
    # 5) 正常路径：读 JSON → 迁移 → 构造 AppConfig，并记录实际加载路径。
    with config_path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)
    config = app_config_from_dict(payload)
    config.config_path = str(config_path)
    return config


def save_app_config(config: AppConfig, path: str | Path | None = None) -> Path:
    """把当前 ``AppConfig`` 写回 JSON 文件，并记录实际保存路径。

    路径选择：
        优先使用显式 ``path`` 参数；其次使用 ``config.config_path``；最后回落
        到 ``default_config_path()``（设了覆盖就是覆盖路径，否则 ``DEFAULT_CONFIG_PATH``）。

    路径约定：
        调用方负责传入固定好的真实路径（拿锁时的 ``ConfigLock.path``），这里写的就是这个路径，不再解析
        链接。经链接打开的配置因此写回真实文件、链接本身不被替换；路径在运行期间变成符号链接时抛
        ``ConfigTargetLinkError``（``OSError`` 子类），不写任何东西。

    副作用：
        - 创建目标目录（``mkdir(parents=True, exist_ok=True)``）。
        - 修改 ``config.config_path`` 字段，反映本次保存位置。
        - 用 UTF-8 写盘，并保留中文（``ensure_ascii=False``）以便人读。
        - 原子写：先写同目录的临时文件 ``.<文件名>.<进程号>.tmp``，flush 并 ``os.fsync`` 后用
          ``os.replace`` 换成目标文件；任何一步失败都先删掉临时文件再把异常抛给调用方，
          目标文件保持原样（要么是旧的，要么是新的完整文件）。
        - Windows 上替换碰上文件被短暂占用（WinError 5/32）时退避重试，最多多等约 1 s
          （``_replace_with_retry``）；调用线程会被阻塞这么久。
    """
    # 1) 解析最终保存路径：显式参数 → 配置自身记录 → 当前默认路径（可能是系统入口设的覆盖）。
    config_path = Path(path or config.config_path or default_config_path())
    # 2) 创建目录（若不存在）；``exist_ok`` 避免重复创建抛错。
    config_path.parent.mkdir(parents=True, exist_ok=True)
    # 3) 更新 AppConfig 自身的路径字段，方便上层显示「上次保存到这里」。
    config.config_path = str(config_path)
    # 4) 转 dict（自动剔除 config_path、对齐 pattern_files）并原子写盘。
    payload = app_config_to_dict(config)
    _write_json_atomically(config_path, payload)
    return config_path


# Windows 上，文件刚写完、刚改名后常被后台程序（杀毒软件、资源管理器、索引或同步软件等）短暂打开，
# 哪怕只是读属性的句柄，这时 ``os.replace`` 也会报 PermissionError：目标被打开是 WinError 5，源（临时
# 文件）被打开是 WinError 32。``z_stability_test_io`` 写 run.json 时实测过（提交 e513818，Defender
# 实时防护开着）：占用 0.35–18 ms，约 0.1%–0.4% 的替换会碰上。这里照同样的做法，只对这两种错误做
# 有限次退避重试（最多试 11 次、合计约 1 s）；仍失败或其他错误照旧抛出。代价是 Windows 上文件只读或
# 文件夹不可写（也是 WinError 5）要多等约 1 s 才报失败。非 Windows 平台的异常没有 winerror，不重试。
_TRANSIENT_REPLACE_WINERRORS = frozenset((5, 32))
_REPLACE_RETRY_DELAYS_S = (0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.3)


def _replace_with_retry(source: Path, target: Path) -> None:
    """``os.replace``，容忍 Windows 上短暂的文件占用（WinError 5/32）；其他错误立即抛出。"""
    for delay_s in (*_REPLACE_RETRY_DELAYS_S, None):
        # 每次替换前都复查：开头那次检查之后、临时文件落盘或上一次重试等待期间，目标可能被换成符号链接，
        # 这时 ``os.replace`` 会把链接换掉。复查与替换之间仍有极短的空隙，Windows 上没有不跟随链接的替换原语。
        _refuse_link_target(target)
        try:
            os.replace(source, target)
            return
        except PermissionError as exc:
            if getattr(exc, "winerror", None) not in _TRANSIENT_REPLACE_WINERRORS:
                raise
            if delay_s is None:
                # 重试用完仍失败：报错里注明重试过、等了多久，排查时能和一次就失败区分开。WinError 32 是
                # 被占用；WinError 5 可能仍被占用，也可能是文件只读或文件夹不可写，不能一概说成被占用。
                if exc.winerror == 32:
                    reason = "仍被占用：另一个程序还开着这个文件"
                else:
                    reason = "仍被拒绝访问：可能另一个程序还开着这个文件，也可能是文件只读或文件夹不可写"
                raise PermissionError(
                    exc.errno,
                    f"{exc.strerror}（已重试 {len(_REPLACE_RETRY_DELAYS_S)} 次、"
                    f"等了约 {sum(_REPLACE_RETRY_DELAYS_S):.1f} s，{reason}）",
                    exc.filename,
                    exc.winerror,
                    exc.filename2,
                ) from exc
        time.sleep(delay_s)


class ConfigTargetLinkError(OSError):
    """固定的配置路径现在是符号链接：拿锁时固定的目标在运行期间被换成了链接，拒绝读取或写入。"""


def _refuse_link_target(target: Path) -> None:
    """``target`` 现在是符号链接就抛 ``ConfigTargetLinkError``（写入用）。"""
    if os.path.islink(target):
        raise ConfigTargetLinkError(
            f"配置文件路径 {target} 现在是符号链接。程序只写拿锁时固定下来的那个文件，"
            "不跟随链接写到别处，也不把链接换成普通文件；请检查它是否在程序运行期间被移动或换成了链接。"
        )


def read_pinned_bytes(path: str | os.PathLike[str]) -> bytes:
    """读拿锁时固定下来的配置路径的字节，不跟随末级符号链接。

    只做 ``islink`` 再 ``open`` 中间有空隙：检查之后、打开之前路径可能被换成链接，``open`` 会跟过去读到
    别的文件。所以先 ``os.lstat``（不跟随链接）：是符号链接就抛 ``ConfigTargetLinkError``；再打开，
    用 ``os.fstat`` 取实际打开的文件，与打开前 ``lstat`` 的 ``(st_dev, st_ino)`` 比较，不同说明打开前一刻
    路径被换过，同样抛 ``ConfigTargetLinkError``。路径不存在时照常抛 ``FileNotFoundError``，其他读不了的情况
    抛对应的 ``OSError``。

    只管末级部件：上级目录若是链接，拿锁时解析出的真实路径里已经没有。
    """
    location = os.fspath(path)
    before = os.lstat(location)
    if stat.S_ISLNK(before.st_mode):
        raise ConfigTargetLinkError(
            f"配置文件路径 {location} 现在是符号链接。程序只读拿锁时固定下来的那个文件，"
            "不跟随链接读到别处；请检查它是否在程序运行期间被移动或换成了链接。"
        )
    with open(location, "rb") as handle:
        opened = os.fstat(handle.fileno())
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ConfigTargetLinkError(
                f"配置文件路径 {location} 在检查之后、打开之前被换成了另一个文件（可能是符号链接）。"
                "程序只读拿锁时固定下来的那个文件，没有读取；请检查它是否在程序运行期间被移动或换成了链接。"
            )
        return handle.read()


def _write_json_atomically(target: Path, payload: dict) -> None:
    """把 ``payload`` 原子地写成 ``target``：同目录临时文件 → flush + fsync → ``os.replace``。

    临时文件名是 ``.<文件名>.<进程号>.tmp``，与目标同目录（``os.replace`` 不能跨盘）。写入格式与原来直接写目标
    文件时相同（文本模式、UTF-8、两格缩进、保留中文）。替换碰上 Windows 短暂占用时按
    ``_replace_with_retry`` 退避重试。任何一步失败（含中断、重试用完）都先删临时文件再重新抛出，
    目标文件不被碰到；删临时文件本身失败只记日志，抛出的仍是原来的异常。

    ``target`` 必须是调用方固定好的真实路径（拿锁时的 ``ConfigLock.path``），这里写的就是它：只做
    ``os.path.abspath`` 的字面规范化，不跟随链接。互斥量按 ``realpath`` 命名，若底层再解析一次，运行期间
    被移走并换成链接的路径会让调用方持 A 的锁写到 B。所以 ``target`` 现在是符号链接时抛
    ``ConfigTargetLinkError``（``OSError`` 子类），不建临时文件、不动任何文件，也不把链接换成普通文件；
    之后每次 ``os.replace`` 之前（含 Windows 占用重试的每一次）都复查一次，临时文件落盘期间或重试等待期间
    出现的链接同样抛错，失败处理会删掉临时文件。
    """
    target = Path(os.path.abspath(os.fspath(target)))
    _refuse_link_target(target)
    temp_path = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, ensure_ascii=False)
            handle.flush()
            os.fsync(handle.fileno())
        _replace_with_retry(temp_path, target)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError as cleanup_error:
            logger.warning("删不掉配置临时文件 %s：%s", temp_path, cleanup_error)
        raise


# ============================================================================
# 严格读取（schema v25）
# ----------------------------------------------------------------------------
# 本系统的正式配置一律用 ``load_app_config_strict`` 读：在补任何默认值之前依次检查，任一条不过就
# 抛 ``StrictConfigError``，不新建、不改写任何文件。各条与方案第二步第 1 项的编号对应：
#   1. 文件存在；2. 没有 BOM、是 JSON 对象（``read_config_json``）；
#   3. ``config_version`` 是整数且正好是 25；4. ``system`` 格式合法、与入口一致（不按红光推断）；
#   5. ``STRICT_TOP_LEVEL_KEYS`` 一个不缺；6–7. 按 ``AppConfig`` 各数据类逐层查原始字段（含 ``save``）；
#   8. 通过后规范整数值小数、解析，再查 DAQ 线位和系统专用参数（``parse_v25_payload``）。
# 不拿整个 ``validate_app_config`` 当拒绝条件：它还含采集前的就绪检查（例如启用重建时 OTF 路径
# 必须已填），存着的配置可以暂时不满足；正式采集前 worker 照旧跑它。
# ============================================================================

# 迁移命令（在 ``systems/``，共用核心只在提示里引用它的名字，不 import）。
_MIGRATION_COMMAND = "python -m systems.migrate_settings"

# ``StrictConfigError.kind`` → 提示里的中文标题。
_STRICT_KIND_TITLES = {
    "missing": "配置文件不存在",
    "link": "配置文件路径现在是符号链接",
    "bom": "配置文件开头有 BOM",
    "not_json": "配置文件读不了或不是合法的 JSON",
    "not_object": "配置的顶层不是 JSON 对象",
    "bad_version": "config_version 不合法",
    "too_old": "配置版本过旧",
    "too_new": "配置版本比程序新",
    "bad_system": "system 不合法",
    "system_mismatch": "配置属于另一套系统",
    "missing_keys": "缺少顶层字段",
    "bad_fields": "字段缺失或类型不对",
    "bad_save": "save 段不合法",
    "bad_system_settings": "system_settings 段不合法",
    "parse_failed": "配置解析失败",
    "bad_daq": "DAQ 线位不合法",
}


class StrictConfigError(ValueError):
    """严格读取拒绝一份配置。

    属性：
        kind: 哪一条没过：``missing``（文件不存在）、``link``（只在 ``pinned=True`` 时：固定路径现在是符号链接，
            不是 ``missing``，调用方不能因此提议新建）、``bom``、``not_json``（读不了、不是 UTF-8
            或不是合法 JSON）、``not_object``、``bad_version``、``too_old``、``too_new``、
            ``bad_system``、``system_mismatch``、``missing_keys``、``bad_fields``、``bad_save``、
            ``bad_system_settings``、``parse_failed``、``bad_daq``。
        reasons: 中文原因列表，字段写成点路径（如 ``camera.exposure_us``）。
        path: 读取的文件；只解析字典（``parse_v25_payload``）时为空。

    ``str(e)`` 是一段可直接给用户看的中文：标题（含文件路径）加逐条原因。
    """

    def __init__(self, kind: str, reasons: list[str], path: str = "") -> None:
        self.kind = kind
        self.reasons = [str(reason) for reason in reasons]
        self.path = str(path)
        super().__init__(kind, self.reasons, self.path)

    def __str__(self) -> str:
        title = _STRICT_KIND_TITLES.get(self.kind, self.kind)
        head = f"配置文件 {self.path} 未通过检查：{title}" if self.path else f"配置未通过检查：{title}"
        if not self.reasons:
            return head
        return head + "\n" + "\n".join(f"- {reason}" for reason in self.reasons)


# ``AppConfig`` 里不写进 JSON 的字段：``config_path`` 由实际读取路径赋值。
# AOTF has its own fail-closed v26 parser, not the generic v25 walker.
_NON_PERSISTED_APP_CONFIG_FIELDS = frozenset({"config_path", "aotf"})

# ``app_config_to_dict`` 写出的顶层键（v25 共 15 个），按 ``AppConfig`` 字段顺序。
STRICT_TOP_LEVEL_KEYS: tuple[str, ...] = tuple(
    item.name for item in dataclass_fields(AppConfig) if item.name not in _NON_PERSISTED_APP_CONFIG_FIELDS
)

# 类型注解推不出、要单独写明的取值规则（显式小表）：字段点路径 → 最小值。目前只有存图编号。
_RAW_FIELD_MINIMUMS = {
    "save.start_number": 1,
    "save.next_number": 1,
}

_UNION_ORIGINS = (typing.Union, types.UnionType)
_NONE_TYPE = type(None)

# 配置文件开头不允许的 BOM（UTF-32 LE 以 UTF-16 LE 的 BOM 开头，先查长的）。
_FORBIDDEN_BOMS = (
    (codecs.BOM_UTF8, "UTF-8"),
    (codecs.BOM_UTF32_LE, "UTF-32 LE"),
    (codecs.BOM_UTF32_BE, "UTF-32 BE"),
    (codecs.BOM_UTF16_LE, "UTF-16 LE"),
    (codecs.BOM_UTF16_BE, "UTF-16 BE"),
)


@lru_cache(maxsize=None)
def _persisted_field_hints(cls: type) -> tuple[tuple[str, object], ...]:
    """数据类各持久化字段的 ``(名字, 类型注解)``，按定义顺序；``AppConfig.config_path`` 不算。"""
    hints = typing.get_type_hints(cls)
    excluded = _NON_PERSISTED_APP_CONFIG_FIELDS if cls is AppConfig else frozenset()
    return tuple((item.name, hints[item.name]) for item in dataclass_fields(cls) if item.name not in excluded)


def _is_dataclass_type(hint: object) -> bool:
    return isinstance(hint, type) and is_dataclass(hint)


def _join_path(parent: str, name: str) -> str:
    return f"{parent}.{name}" if parent else name


def _describe_raw_value(value: object) -> str:
    """原始 JSON 值在提示里的中文描述，例如“字符串 'abc'”“NaN”“null”。"""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return f"布尔值 {'true' if value else 'false'}"
    if isinstance(value, int):
        try:
            return f"整数 {value}"
        except ValueError:  # 超过 Python 整数转字符串的位数上限
            return "位数极多的整数"
    if isinstance(value, float):
        if math.isnan(value):
            return "NaN"
        if math.isinf(value):
            return "Infinity" if value > 0 else "-Infinity"
        return f"小数 {value!r}"
    if isinstance(value, str):
        text = value if len(value) <= 40 else value[:40] + "…"
        return f"字符串 {text!r}"
    if isinstance(value, (list, tuple)):
        return f"数组（{len(value)} 个元素）"
    if isinstance(value, dict):
        return "JSON 对象"
    return type(value).__name__


def _actual_text(value: object) -> str:
    """提示里的“实际是…”：中文描述直接接上，英文开头的（null、NaN、JSON 对象等）前面空一格。"""
    description = _describe_raw_value(value)
    separator = " " if description[:1].isascii() else ""
    return f"实际是{separator}{description}"


def _is_finite_number(value: int | float) -> bool:
    try:
        return math.isfinite(value)
    except OverflowError:  # 转不成 float 的超大整数
        return False


# 界面控件（``QSpinBox``）只收 32 位有符号整数：``setValue`` 收到范围外的整数时 PyQt 直接抛
# ``OverflowError``（发生在 Qt 夹到控件范围之前），建窗或回填就会失败。所以配置里所有整数字段
# （含整数值的小数）都必须落在这个范围内；业务上的上下限（如曝光范围）不在这里管。
INT32_MIN = -(2**31)
INT32_MAX = 2**31 - 1

# 不套 32 位范围的整数字段（点路径）。``save.next_number`` 从不交给控件（只进文件名和预览标签；起始号才进
# ``QSpinBox``，且先夹到 1–99999）。存图编号扫描认任意位数的开头数字（``save_numbering`` 的 ``[0-9]+_``），
# 保存文件夹里有别的软件存的、文件名以 14 位时间戳开头的 TIFF 时，“下一个号”会变成时间戳 + 1 并写进本机配置；
# 若严格读取因此拒绝程序自己写的配置，下次启动就起不来，而这个检查防不了任何溢出。其余检查（整数、不小于 1）照旧。
_RAW_INT32_EXEMPT_PATHS = frozenset({"save.next_number"})


def int32_range_problem(label: str, value: int | float) -> str | None:
    """``value`` 是有限的整数（或整数值小数）时，查它在不在 32 位有符号整数范围内；在范围内返回 None。"""
    if INT32_MIN <= value <= INT32_MAX:
        return None
    return (
        f"{label} 必须在 32 位有符号整数范围内（{INT32_MIN} 到 {INT32_MAX}），"
        f"界面控件只收 32 位整数，{_actual_text(value)}"
    )


def _check_raw_scalar(hint: object, value: object, path: str, problems: list[str], *, or_null: bool) -> None:
    """查一个标量字段（bool/int/float/str）。``or_null`` 只影响提示里的期望写法。"""
    null_text = "或 null" if or_null else ""
    actual = _actual_text(value)
    if hint is bool:
        if not isinstance(value, bool):
            problems.append(f"{path} 必须是布尔值 true/false{null_text}，{actual}")
        return
    if hint is str:
        if not isinstance(value, str):
            problems.append(f"{path} 必须是字符串{null_text}，{actual}")
        return
    # int / float：都拒绝布尔和字符串，都必须是有限值（Python json 会把 NaN/Infinity 读成 float）。
    expected = "整数" if hint is int else "数值（整数或小数）"
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        problems.append(f"{path} 必须是{expected}{null_text}，{actual}")
    elif not _is_finite_number(value):
        problems.append(f"{path} 必须是有限数值，{actual}")
    elif hint is int and isinstance(value, float) and not value.is_integer():
        problems.append(f"{path} 必须是整数{null_text}，{actual}")
    elif hint is int and path not in _RAW_INT32_EXEMPT_PATHS and (
        problem := int32_range_problem(path, value)
    ) is not None:
        problems.append(problem)


def _check_raw_value(hint: object, value: object, path: str, problems: list[str], *, or_null: bool = False) -> None:
    """按类型注解 ``hint`` 查一个原始 JSON 值，问题追加到 ``problems``。

    规则（全部由类型注解推出）：
        - 数据类：必须是 JSON 对象，逐个查字段（``_check_raw_object``）；
        - ``bool``：只收 true/false；``str``：只收字符串；
        - ``int``：收整数和整数值小数（如 2304.0），拒绝布尔、字符串、非整数值小数、非有限值；
        - ``float``：收整数和小数，拒绝布尔、字符串、非有限值；
        - ``X | None``：收 null，或按 ``X`` 查；
        - ``list[X]``：JSON 数组（Python 的 list/tuple），逐个元素按 ``X`` 查，路径写成 ``a.b[0]``；
        - ``tuple[X, Y, Z]``：元素个数固定的 JSON 数组，逐位查；``tuple[X, ...]`` 同 ``list[X]``；
        - ``dict`` / ``dict[K, V]``：只查是 JSON 对象，不看内容（``system_settings`` 由系统自己查）；
        - ``Any``：不查。
    推不出规则的注解直接抛 ``TypeError``：新增字段时由测试暴露，补规则后再用。
    """
    if hint is typing.Any:
        return
    if _is_dataclass_type(hint):
        if not isinstance(value, dict):
            problems.append(f"{path} 必须是 JSON 对象，{_actual_text(value)}")
            return
        _check_raw_object(hint, value, path, problems)
        return
    origin = typing.get_origin(hint)
    if origin in _UNION_ORIGINS:
        args = typing.get_args(hint)
        members = [arg for arg in args if arg is not _NONE_TYPE]
        allows_null = len(members) < len(args)
        if value is None and allows_null:
            return
        if len(members) != 1:
            raise TypeError(f"严格读取推不出 {path} 的原始字段规则：{hint!r}")
        _check_raw_value(members[0], value, path, problems, or_null=allows_null)
        return
    if hint in (bool, int, float, str):
        _check_raw_scalar(hint, value, path, problems, or_null=or_null)
        return
    null_text = "或 null" if or_null else ""
    if hint is dict or origin is dict:
        if not isinstance(value, dict):
            problems.append(f"{path} 必须是 JSON 对象{null_text}，{_actual_text(value)}")
        return
    if origin in (list, tuple):
        args = typing.get_args(hint)
        if not isinstance(value, (list, tuple)):
            problems.append(f"{path} 必须是 JSON 数组{null_text}，{_actual_text(value)}")
            return
        if origin is tuple and args and not (len(args) == 2 and args[1] is Ellipsis):
            if len(value) != len(args):
                problems.append(f"{path} 必须是 {len(args)} 个元素的 JSON 数组，实际有 {len(value)} 个元素")
                return
            for index, (item_hint, item) in enumerate(zip(args, value)):
                _check_raw_value(item_hint, item, f"{path}[{index}]", problems)
            return
        if args:
            for index, item in enumerate(value):
                _check_raw_value(args[0], item, f"{path}[{index}]", problems)
        return
    raise TypeError(f"严格读取推不出 {path} 的原始字段规则：{hint!r}")


def _check_raw_field(hint: object, data: dict, name: str, path: str, problems: list[str]) -> None:
    """查对象 ``data`` 里的一个字段：必须在，类型对，再查显式小表里的取值规则。"""
    if name not in data:
        problems.append(f"缺少字段 {path}")
        return
    value = data[name]
    count_before = len(problems)
    _check_raw_value(hint, value, path, problems)
    minimum = _RAW_FIELD_MINIMUMS.get(path)
    if minimum is not None and len(problems) == count_before and value < minimum:
        problems.append(f"{path} 必须是不小于 {minimum} 的整数，{_actual_text(value)}")


def _log_extra_keys(cls: type, data: dict, path: str) -> None:
    """多出来的键不拒绝，只记日志。"""
    known = {name for name, _ in _persisted_field_hints(cls)}
    for key in data:
        if key not in known and not (cls is AppConfig and key == "aotf"):
            logger.info("配置里有多出来的键，不影响读取，已忽略：%s", _join_path(path, str(key)))


def _check_raw_object(cls: type, data: dict, path: str, problems: list[str]) -> None:
    for name, hint in _persisted_field_hints(cls):
        _check_raw_field(hint, data, name, _join_path(path, name), problems)
    _log_extra_keys(cls, data, path)


def _raw_field_problems(raw: object) -> list[tuple[str, str]]:
    """逐层查原始配置字典；返回 ``[(顶层字段名, 中文问题)]``，顶层不是对象时字段名为空串。"""
    if not isinstance(raw, dict):
        return [("", f"配置必须是 JSON 对象，{_actual_text(raw)}")]
    problems: list[tuple[str, str]] = []
    for name, hint in _persisted_field_hints(AppConfig):
        section_problems: list[str] = []
        _check_raw_field(hint, raw, name, name, section_problems)
        problems.extend((name, text) for text in section_problems)
    if raw.get("config_version") == AOTF_CONFIG_VERSION:
        try:
            AotfConfig.from_payload(raw.get("aotf"))
        except ValueError as exc:
            problems.append(("aotf", str(exc)))
    elif "aotf" in raw:
        problems.append(("aotf", "AOTF settings require config_version 26"))
    _log_extra_keys(AppConfig, raw, "")
    return problems


def check_raw_app_config(raw: dict) -> list[str]:
    """按 ``AppConfig`` 各数据类的定义逐层检查原始配置字典，返回中文错误列表（空列表表示通过）。

    在任何兼容转换之前查原始 JSON（``app_config_from_dict`` 会补缺失字段、做 ``bool("false")``
    这类转换，解析之后就看不出来了）：
        - 每一段、每个持久化字段都要在（``config_path`` 不算）；``"daq": null``、``"daq": {}`` 都不过；
        - 类型按字段的类型注解查，规则见 ``_check_raw_value``；``save`` 的两个号还要不小于 1；
        - 多出来的键不拒绝，只记 INFO 日志；``system_settings`` 只查是 JSON 对象，内容不看。
    ``app_config_to_dict`` 的结果（数组是 tuple）也能直接查。错误里的字段写成点路径，例如
    ``camera.exposure_us``、``reconstruction.theta_ratio[0]``。
    """
    return [text for _, text in _raw_field_problems(raw)]


def _normalize_raw_value(hint: object, value: object) -> object:
    """按类型注解把整数字段里的整数值小数换成 ``int``；数据类对象就地处理，其余返回新值。"""
    if _is_dataclass_type(hint):
        if isinstance(value, dict):
            for name, field_hint in _persisted_field_hints(hint):
                if name in value:
                    value[name] = _normalize_raw_value(field_hint, value[name])
        return value
    origin = typing.get_origin(hint)
    if origin in _UNION_ORIGINS:
        members = [arg for arg in typing.get_args(hint) if arg is not _NONE_TYPE]
        if value is None or len(members) != 1:
            return value
        return _normalize_raw_value(members[0], value)
    if hint is int:
        if isinstance(value, float) and math.isfinite(value) and value.is_integer():
            return int(value)
        return value
    if origin in (list, tuple) and isinstance(value, (list, tuple)):
        args = typing.get_args(hint)
        if origin is tuple and args and not (len(args) == 2 and args[1] is Ellipsis):
            if len(args) != len(value):
                return value
            return type(value)(_normalize_raw_value(item_hint, item) for item_hint, item in zip(args, value))
        if args:
            return type(value)(_normalize_raw_value(args[0], item) for item in value)
    return value


def normalize_integral_floats(raw: dict) -> dict:
    """返回 ``raw`` 的深拷贝，其中整数字段里的整数值小数（如 ``2304.0``）规范成 ``int``；不改入参。

    只处理类型注解是 ``int`` 的字段（含 ``X | None``、数组元素里的 ``int``）；小数字段、
    ``system_settings`` 的内容、多出来的键原样保留。应在 ``check_raw_app_config`` 通过之后调用：
    现有解析会原样保留 ``2304.0``，交给 ``QSpinBox.setValue()`` 之类的整数接口会出错。
    """
    result = copy.deepcopy(raw)
    return _normalize_raw_value(AppConfig, result)


def _drop_unknown_raw_keys(hint: object, value: object) -> None:
    """就地删掉各数据类段里多出来的键（检查时已记日志）；``system_settings`` 等字典字段的内容不动。

    多出来的键按方案不拒绝，但现有解析会拒绝其中一部分：``DaqLineConfig(**...)`` 这类构造遇到
    陌生键抛 ``TypeError``，``led_power`` 和 ``z_scan`` 的两个子段按现有规则报 unknown fields。
    所以严格读取在解析前把它们去掉。
    """
    if _is_dataclass_type(hint):
        if not isinstance(value, dict):
            return
        field_hints = dict(_persisted_field_hints(hint))
        for key in list(value):
            if key in field_hints:
                _drop_unknown_raw_keys(field_hints[key], value[key])
            elif not (hint is AppConfig and key == "aotf"):
                del value[key]
        return
    if typing.get_origin(hint) in _UNION_ORIGINS:
        for member in typing.get_args(hint):
            if _is_dataclass_type(member):
                _drop_unknown_raw_keys(member, value)


# 固定路径读取时发现是符号链接（或打开前被换过）的原因文字；不带路径（标题里已有，且路径可能是解析后的真实路径）。
_PINNED_LINK_REASON = (
    "配置文件路径现在是符号链接（或在读取前被换成了别的文件）。程序只读拿锁时固定下来的那个文件，"
    "不跟随链接读到别处；请检查它是否在程序运行期间被移动或换成了链接。"
)


def read_config_json(path: str | Path, *, pinned: bool = False) -> dict:
    """严格读取第 1–2 条：文件存在、开头没有 BOM、是 UTF-8 的 JSON 对象；返回读到的字典。

    ``pinned=True`` 表示 ``path`` 是拿锁时固定下来的真实路径：用 ``read_pinned_bytes`` 读，不跟随末级符号链接；
    现在是链接（含断开的链接）抛 ``link``，不归为 ``missing``。默认 ``False`` 读用户选的文件，照旧允许链接。

    只读，不新建任何文件或目录。不合格时抛 ``StrictConfigError``：不存在或不是文件 → ``missing``；
    有 BOM → ``bom``；读不了（权限等）、不是 UTF-8、JSON 解析失败 → ``not_json``；顶层不是对象 →
    ``not_object``。读不了不算 ``missing``：调用方遇到 ``missing`` 可能提议新建默认配置，不能把
    一份暂时读不了的配置覆盖掉。
    """
    config_path = Path(path)
    location = str(config_path)
    if pinned:
        try:
            pinned_is_link = stat.S_ISLNK(os.lstat(config_path).st_mode)
        except OSError:  # 不存在或查不了：交给下面照常判断
            pinned_is_link = False
        if pinned_is_link:
            raise StrictConfigError("link", [_PINNED_LINK_REASON], location)
    try:
        is_file = config_path.is_file()
        exists = is_file or config_path.exists()
    except OSError as exc:  # 连文件信息都查不了（如没有权限）：不知道在不在，不当作“不存在”
        raise StrictConfigError("not_json", [f"读不了配置文件：{exc}"], location) from exc
    if not is_file:
        if exists:
            reason = f"路径存在，但不是文件：{config_path}"
        else:
            reason = f"找不到配置文件：{config_path}（严格读取不会新建配置）"
        raise StrictConfigError("missing", [reason], location)
    try:
        data = read_pinned_bytes(config_path) if pinned else config_path.read_bytes()
    except ConfigTargetLinkError as exc:
        raise StrictConfigError("link", [_PINNED_LINK_REASON], location) from exc
    except OSError as exc:
        raise StrictConfigError("not_json", [f"读不了配置文件：{exc}"], location) from exc
    for bom, label in _FORBIDDEN_BOMS:
        if data.startswith(bom):
            raise StrictConfigError(
                "bom", [f"文件开头有 {label} BOM，请另存为不带 BOM 的 UTF-8"], location
            )
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StrictConfigError("not_json", [f"文件不是 UTF-8 文本：{exc}"], location) from exc
    try:
        payload = json.loads(text)
    except (ValueError, RecursionError) as exc:
        raise StrictConfigError("not_json", [f"JSON 解析失败：{exc}"], location) from exc
    if not isinstance(payload, dict):
        raise StrictConfigError(
            "not_object", [f"配置的顶层必须是 JSON 对象，{_actual_text(payload)}"], location
        )
    return payload


def _check_strict_version(raw: dict) -> None:
    """严格读取第 3 条：``config_version`` 是整数（布尔不算）且正好是当前版本。"""
    if "config_version" not in raw:
        raise StrictConfigError(
            "bad_version",
            [f"缺少 config_version；如果这是旧版配置，请先运行迁移命令 {_MIGRATION_COMMAND}"],
        )
    version = raw["config_version"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise StrictConfigError(
            "bad_version", [f"config_version 必须是整数，{_actual_text(version)}"]
        )
    if version < CURRENT_CONFIG_VERSION:
        raise StrictConfigError(
            "too_old",
            [
                f"这份配置是 v{version}，当前程序要求 v{CURRENT_CONFIG_VERSION}；"
                f"请先运行迁移命令 {_MIGRATION_COMMAND}"
            ],
        )
    if version > AOTF_CONFIG_VERSION:
        raise StrictConfigError(
            "too_new",
            [
                f"这份配置是 v{version}，比当前程序支持的 v{AOTF_CONFIG_VERSION} 新，"
                "是更新版本的程序写的；请先更新代码再打开，免得旧程序丢掉新字段后再写回"
            ],
        )


def _check_strict_system(raw: dict, expected: str | None) -> None:
    """严格读取第 4 条：``system`` 是格式合法的非空字符串（不按红光推断）；给了入口系统时还要相等。"""
    if "system" not in raw:
        raise StrictConfigError("bad_system", ["缺少 system（严格读取不按红光推断系统）"])
    value = raw["system"]
    if not isinstance(value, str):
        raise StrictConfigError(
            "bad_system", [f"system 必须是字符串，{_actual_text(value)}"]
        )
    system_key = value.strip()
    if not system_key:
        raise StrictConfigError("bad_system", ["system 为空（严格读取不按红光推断系统）"])
    if _SYSTEM_KEY_PATTERN.fullmatch(system_key) is None:
        raise StrictConfigError(
            "bad_system",
            [f"system 格式不对：{value!r}（只能有小写字母、数字、下划线，并以字母开头）"],
        )
    if expected is not None and system_key != expected:
        raise StrictConfigError(
            "system_mismatch", [f"这份配置属于系统 {system_key!r}，不是当前入口的 {expected!r}"]
        )


def parse_v25_payload(
    raw: dict,
    *,
    system: str | None = None,
    check_system_settings: Callable[[dict], list[str]] | None = None,
) -> AppConfig:
    """严格读取第 3–8 条：检查一份 v25/v26 原始配置字典并解析成 ``AppConfig``；不合格抛 ``StrictConfigError``。

    参数：
        raw: 从文件读出的原始字典（不会被修改）。
        system: 入口所属的系统；给了就要求 ``raw["system"]`` 与它相等，否则 ``system_mismatch``。
        check_system_settings: 系统专用参数的检查函数（由系统代码传入，共用核心不 import
            ``systems``），收到 ``system_settings`` 的深拷贝，返回错误列表；有错误或抛异常 →
            ``bad_system_settings``。

    顺序：版本 → 系统身份 → 顶层键 → 原始字段（``check_raw_app_config``；全是 ``save`` 段的问题 →
    ``bad_save``，全是 ``system_settings`` 不是对象 → ``bad_system_settings``，其余 → ``bad_fields``，
    原因逐条列出）→ ``normalize_integral_floats`` 并去掉已记日志的多余键 → ``app_config_from_dict``
    （抛错 → ``parse_failed``）→ ``validate_daq_line_config``（不合法 → ``bad_daq``）→ 系统专用参数。
    返回对象的 ``config_path`` 是 ``app_config_from_dict`` 的回落值；读文件时由
    ``load_app_config_strict`` 换成实际读取的路径。
    """
    if not isinstance(raw, dict):
        raise StrictConfigError(
            "not_object", [f"配置的顶层必须是 JSON 对象，{_actual_text(raw)}"]
        )
    _check_strict_version(raw)
    _check_strict_system(raw, system)
    keys = STRICT_TOP_LEVEL_KEYS + (("aotf",) if raw["config_version"] == AOTF_CONFIG_VERSION else ())
    missing_keys = [key for key in keys if key not in raw]
    if missing_keys:
        raise StrictConfigError("missing_keys", [f"缺少顶层字段 {key}" for key in missing_keys])
    problems = _raw_field_problems(raw)
    if problems:
        sections = {section for section, _ in problems}
        if sections == {"save"}:
            kind = "bad_save"
        elif sections == {"system_settings"}:
            kind = "bad_system_settings"
        else:
            kind = "bad_fields"
        raise StrictConfigError(kind, [text for _, text in problems])

    payload = normalize_integral_floats(raw)
    _drop_unknown_raw_keys(AppConfig, payload)
    try:
        config = app_config_from_dict(payload)
    except Exception as exc:  # 解析器抛什么都按“解析失败”拒绝，原因照抄
        raise StrictConfigError("parse_failed", [str(exc) or type(exc).__name__]) from exc
    try:
        validate_daq_line_config(config.daq)
    except (TypeError, ValueError) as exc:
        raise StrictConfigError("bad_daq", [f"daq：{exc}"]) from exc
    if check_system_settings is not None:
        try:
            errors = check_system_settings(copy.deepcopy(raw["system_settings"]))
        except Exception as exc:  # 检查函数出错也不放行
            raise StrictConfigError(
                "bad_system_settings", [f"系统参数检查出错：{type(exc).__name__}: {exc}"]
            ) from exc
        if errors:
            raise StrictConfigError("bad_system_settings", [str(error) for error in errors])
    return config


def load_app_config_strict(
    path: str | Path,
    *,
    system: str | None = None,
    check_system_settings: Callable[[dict], list[str]] | None = None,
    pinned: bool = False,
) -> AppConfig:
    """严格读取一份本系统的正式配置：``read_config_json`` + ``parse_v25_payload``。

    ``pinned=True`` 表示 ``path`` 是拿锁时固定的真实路径：不跟随末级符号链接，是链接抛 ``kind == "link"``
    （见 ``read_config_json``）。默认 ``False`` 行为不变。

    不新建、不改写任何文件（与 ``load_app_config`` 不同，文件不存在时不会写默认配置）。不合格时抛
    ``StrictConfigError``，``path`` 是这份文件；通过时返回的 ``AppConfig.config_path`` 是实际读取的路径。
    """
    config_path = Path(path)
    raw = read_config_json(config_path, pinned=pinned)
    try:
        config = parse_v25_payload(raw, system=system, check_system_settings=check_system_settings)
    except StrictConfigError as exc:
        raise StrictConfigError(exc.kind, exc.reasons, str(config_path)) from exc
    config.config_path = str(config_path)
    return config
