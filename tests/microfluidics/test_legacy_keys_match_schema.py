"""共用核心认得的旧参数键（``sim_control.legacy_settings``）与微流控参数表一致。

作用：
    ``sim_control/legacy_settings.py`` 识别旧参数文件（两套系统拆分前共用的 ``lastConfiguration.json``）时，要认得
    ``sim_control``、SIM 相机界面值、保存路径和已删除的键这几组；共用核心不能导入
    ``systems/microfluidics/settings_schema.py``，只能自己再写一份。本测试钉住两边一致：
        - ``LEGACY_SIM_CAMERA_KEYS`` 与 ``SIM_CAMERA_LEGACY_KEYS``、``LEGACY_SAVE_PATH_KEYS`` 与
          ``SAVE_PATH_LEGACY_KEYS`` 集合相等；
        - 51 项微流控参数的键名和旧键名都不落在共用核心的任何一组里（落进去就会被当成 SIM 的键，
          不进 ``system_settings``）。
    再用真实的参数表跑一遍候选解析（调用方的传法：51 项键名加全部旧键名、``parse_microfluidics_settings``
    的错误列表）：旧键名原样进 ``system_settings``；参数表拒绝的值让整份文件被拒绝。

协作关系：
    下游：``sim_control.legacy_settings``、``systems.microfluidics.settings_schema``（只用全名导入；
          ``tests/microfluidics/__init__.py`` 把仓库根放进 ``sys.path``）。
"""

from __future__ import annotations

import pytest

from sim_control.legacy_settings import (
    KIND_LEGACY_PARAMS,
    LEGACY_RETIRED_KEYS,
    LEGACY_SAVE_PATH_KEYS,
    LEGACY_SIM_CAMERA_FALLBACK_KEYS,
    LEGACY_SIM_CAMERA_KEYS,
    LEGACY_SIM_SECTION_KEY,
    LegacyCameraValues,
    SettingsFileError,
    parse_settings_candidate,
)
from sim_control.models import SaveSettings
from systems.microfluidics.settings_schema import (
    MICROFLUIDICS_SETTINGS,
    SAVE_PATH_LEGACY_KEYS,
    SIM_CAMERA_LEGACY_KEYS,
    parse_microfluidics_settings,
)


def microfluidics_param_keys() -> tuple[str, ...]:
    """调用方传给共用核心的微流控参数键：51 项键名加全部旧键名。"""
    keys: list[str] = []
    for spec in MICROFLUIDICS_SETTINGS:
        keys.append(spec.key)
        keys.extend(spec.fallback_keys)
    return tuple(keys)


def check_microfluidics_settings(raw: dict) -> list[str]:
    return parse_microfluidics_settings(raw)[1]


def legacy_params_file() -> dict:
    """一份没有 sim_control 段的旧参数文件：51 项取参数表的缺省值，其中一项写成旧键名，再加 SIM 键。"""
    values, errors = parse_microfluidics_settings({})
    assert errors == []
    params = dict(values)
    for key in ("spb_sortROI_X", "spb_sortROI_Y", "spb_sortROI_width", "spb_sortROI_height", "spb_triggerSort_time", "spb_sortFrames"):
        params.pop(key)
    params["spb_triggerSort_time"] = params.pop("spb_triggerReleaseSort_time")
    params.update(
        {
            "spb_sCMOS_pixelWidth": 1152,
            "spb_sCMOS_pixelHeight": 1152,
            "spb_sCMOS_exposureTime": 20,
            "spb_sCMOS_displayGray_max": 65535,
            "spb_sCMOS_ROI_X": 576,
            "spb_sCMOS_ROI_Y": 576,
            "sim_save_folder": "D:/sim_data",
            "sim_save_prefix": "cells",
            "sim_save_start_number": 1,
            "sim_save_next_number": 4,
        }
    )
    return params


def test_sim_camera_keys_match_the_schema():
    assert set(LEGACY_SIM_CAMERA_KEYS) == set(SIM_CAMERA_LEGACY_KEYS)


def test_save_path_keys_match_the_schema():
    assert set(LEGACY_SAVE_PATH_KEYS) == set(SAVE_PATH_LEGACY_KEYS)


def test_microfluidics_keys_and_old_names_do_not_overlap_the_shared_groups():
    assert len(MICROFLUIDICS_SETTINGS) == 57
    shared = {
        LEGACY_SIM_SECTION_KEY,
        *LEGACY_SIM_CAMERA_KEYS,
        *LEGACY_SIM_CAMERA_FALLBACK_KEYS,
        *LEGACY_SAVE_PATH_KEYS,
        *LEGACY_RETIRED_KEYS,
    }
    assert sorted(set(microfluidics_param_keys()) & shared) == []


def test_candidate_with_the_real_schema_keeps_old_key_names():
    candidate = parse_settings_candidate(
        legacy_params_file(),
        system_param_keys=microfluidics_param_keys(),
        check_system_settings=check_microfluidics_settings,
    )
    assert candidate.kind == KIND_LEGACY_PARAMS
    assert candidate.identity is None
    assert len(candidate.system_settings) == 51
    assert "spb_triggerSort_time" in candidate.system_settings
    assert "spb_triggerReleaseSort_time" not in candidate.system_settings
    assert candidate.ignored_keys == ("spb_sCMOS_displayGray_max",)
    assert candidate.legacy_camera == LegacyCameraValues(width=1152, height=1152, exposure_ms=20, roi_x=576, roi_y=576)
    assert candidate.save == SaveSettings(folder="D:/sim_data", suffix="cells", start_number=1, next_number=4)


def test_schema_rejection_rejects_the_whole_file():
    params = legacy_params_file()
    params["spb_sCMOS_morphologyKernel_size"] = 0
    with pytest.raises(SettingsFileError) as info:
        parse_settings_candidate(
            params,
            system_param_keys=microfluidics_param_keys(),
            check_system_settings=check_microfluidics_settings,
        )
    assert info.value.kind == "bad_system_settings"
    assert "spb_sCMOS_morphologyKernel_size" in "\n".join(info.value.reasons)
