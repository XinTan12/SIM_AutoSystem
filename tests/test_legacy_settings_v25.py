"""旧格式识别与候选设置（``sim_control.legacy_settings``）的测试（方案第二步第 2 项）。

作用：
    1. 识别：v25 配置、旧版配置、旧参数文件三类，以及更新版本（``too_new``）、``config_version`` 不是整数
       （``bad_version``）、不是 JSON 对象（``not_object``）、无关 JSON（``unrelated``）几种拒绝；
    2. 候选：v25 配置走严格读取，kind 和原因照转；旧 SIM 对象（旧版配置、旧参数文件里没有版本或小于 25 的
       ``sim_control`` 副本）先升级再按 v25 检查；``sim_control`` 副本按它自己声明的版本选路径；身份取
       ``system``，没有时按红光推断；
    3. 旧参数文件里的 SIM 相机界面值、保存路径、系统参数：缺省、旧键名回退、类型先查、编号规范化；
       不认识的键按文件顺序列进 ``ignored_keys``；
    4. 只读：不改入参；``load_settings_candidate`` 遇到 BOM、坏 JSON、文件不存在各报对应 kind，错误带路径；
    5. 合并：``merge_sim_candidate`` 换上 SIM 那几段、其余不动、不与候选共用对象；
       ``merge_legacy_sim_control_payload`` 的结果与改动前相同；
    6. SIM 曝光换算搬到 ``sim_camera_presets`` 后 ``helpers`` 再导出同一个对象；导入
       ``sim_control.legacy_settings`` 不会带进 PyQt5 或系统专用代码。

协作关系：
    下游：``sim_control.legacy_settings``、``sim_control.config_store``、``sim_control.models``、
          ``sim_control.sim_camera_presets``；曝光再导出那条导入 ``sim_control.main_window.helpers``（PyQt5）。

维护要点：
    - 本文件是共用核心测试，不 import 系统专用代码（``systems.*``、``control_wangbo``）。微流控参数的键名按
      272017c 版参数文件照抄；与微流控参数表 ``settings_schema`` 的一致性由
      ``tests/microfluidics/test_legacy_keys_match_schema.py`` 钉住。
    - 272017c 版受跟踪的 ``lastConfiguration.json``（62 个键）照抄在 ``_LEGACY_PARAMS_272017C``，实验文件夹、
      后缀和编号换成了中性值；测试里不调用 git。
    - 用 pytest 的 ``tmp_path``；``tests/conftest.py`` 换掉的是 ``tempfile.TemporaryDirectory``，不影响它。
"""

from __future__ import annotations

import codecs
import copy
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sim_control import sim_camera_presets  # noqa: E402
from sim_control.config_store import (  # noqa: E402
    StrictConfigError,
    app_config_from_dict,
    app_config_to_dict,
    parse_v25_payload,
)
from sim_control.legacy_settings import (  # noqa: E402
    KIND_LEGACY_CONFIG,
    KIND_LEGACY_PARAMS,
    KIND_V25_CONFIG,
    LEGACY_RETIRED_KEYS,
    LEGACY_SAVE_PATH_KEYS,
    LEGACY_SIM_CAMERA_FALLBACK_KEYS,
    LEGACY_SIM_CAMERA_KEYS,
    LEGACY_SIM_SECTION_KEY,
    LegacyCameraValues,
    SettingsCandidate,
    SettingsFileError,
    classify_settings_payload,
    clone_sim_app_config,
    load_settings_candidate,
    merge_legacy_sim_control_payload,
    merge_sim_candidate,
    parse_settings_candidate,
)
from sim_control.models import (  # noqa: E402
    AppConfig,
    BackendConfig,
    CameraConfig,
    DaqLineConfig,
    LedPowerConfig,
    ReconstructionConfig,
    SaveSettings,
    TimingConfig,
    ZScanConfig,
)


# ---------------------------------------------------------------------------
# 样例
# ---------------------------------------------------------------------------

# 272017c 版参数文件里换成中性值的保存路径和编号（原文件是一个实验目录、实验名后缀和编号 1/37）。
LEGACY_FOLDER = "D:\\SIM_data\\legacy_run"
LEGACY_SUFFIX = "sample"
LEGACY_START_NUMBER = 2
LEGACY_NEXT_NUMBER = 5

# 272017c 版受跟踪的 lastConfiguration.json：62 个键，顺序照原文件。
_LEGACY_PARAMS_272017C = {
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
    "sim_save_folder": LEGACY_FOLDER,
    "sim_save_prefix": LEGACY_SUFFIX,
    "sim_save_start_number": LEGACY_START_NUMBER,
    "sim_save_next_number": LEGACY_NEXT_NUMBER,
    "sim_control": {
        "daq": {
            "device_name": "Dev1",
            "slm_enable_line": "Dev1/port0/line0",
            "slm_trigger_line": "Dev1/port0/line1",
            "slm_finish_line": "Dev1/port0/line2",
            "camera_trigger_line": "Dev1/port0/line8",
            "laser_405_line": "Dev1/port0/line9",
            "laser_488_line": "Dev1/port0/line10",
            "laser_561_line": "Dev1/port0/line11",
            "laser_red_line": "Dev1/port0/line12",
        },
        "camera": {
            "device_index": 0,
            "device_label": "",
            "roi_x": 0,
            "roi_y": 0,
            "roi_width": 2304,
            "roi_height": 2304,
            "exposure_us": 10000,
            "bit_depth": 16,
            "timeout_ms": 5000,
            "trigger_mode": "external_level",
        },
        "timing": {
            "sample_rate_hz": 1000000,
            "edge_pulse_us": 50,
            "inter_frame_gap_us": 50000,
            "slm_enable_guard_us": 1000,
        },
        "backend": {
            "fusion_bt_sdk_path": "",
            "slm_sdk_path": "",
            "ti2_dll_path": "",
            "ti2_sdk_module_path": "",
            "simulation_mode": False,
        },
        "led_power": {
            "port": "",
            "baud_rate": 9600,
            "timeout_ms": 1000,
            "usb_vid": 1046,
            "usb_pid": 20497,
        },
        "z_scan": {
            "enabled": False,
            "start_um": None,
            "select_focus_plane": False,
            "return_to_initial_z": False,
            "direction": "center_down",
            "step_um": 0.1,
            "num_steps": 60,
            "exposure_preset_ms": 20,
            "focus_metric": "sml",
            "stability": {
                "position_tolerance_um": 0.05,
                "stability_band_um": 0.02,
                "stable_duration_ms": 100.0,
                "poll_interval_ms": 10.0,
                "timeout_ms": 2000.0,
            },
            "test_observation_ms": 1000.0,
            "acquisition_position_check": {
                "position_tolerance_um": 0.01,
                "poll_interval_ms": 1.0,
                "timeout_ms": 2000.0,
            },
        },
        "reconstruction": {
            "enabled": True,
            "backend": "sim_wiener_gpu",
            "device": "cuda",
            "dtype": "single",
            "otf_405_path": "",
            "otf_488_path": "",
            "otf_561_path": "",
            "otf_638_path": "",
            "otf_647_path": "",
            "background_path": "",
            "output_path": "data/reconstruction",
            "wiener": 2.0,
            "pixel_size_nm": 65.0,
            "excitation_na": 1.35,
            "theta_ratio": [1, 1, 1],
            "recon_group_batch": 1,
            "use_saved_params": False,
            "saved_params_fallback": "fail",
            "estimated_params_405_path": "",
            "estimated_params_488_path": "",
            "estimated_params_561_path": "",
            "estimated_params_638_path": "",
            "estimated_params_647_path": "",
            "save_reconstruction_output": True,
            "async_save_reconstruction_output": True,
            "save_queue_maxsize": 4,
        },
        "pattern_files": ["", "", "", "", "", "", "", "", ""],
        "selected_running_order": "",
        "selected_laser_nm": 488,
        "red_laser_nm": 638,
        "config_version": 19,
    },
}

# 272017c 版文件里不属于微流控参数的 11 个键：5 项 SIM 相机界面值、已删除的灰度上限、4 项保存路径
# （后缀用的是旧键名 sim_save_prefix）和 sim_control。其余 51 个是微流控参数。
NON_MICROFLUIDICS_KEYS_272017C = frozenset(
    {
        "spb_sCMOS_pixelWidth",
        "spb_sCMOS_pixelHeight",
        "spb_sCMOS_exposureTime",
        "spb_sCMOS_displayGray_max",
        "spb_sCMOS_ROI_X",
        "spb_sCMOS_ROI_Y",
        "sim_save_folder",
        "sim_save_prefix",
        "sim_save_start_number",
        "sim_save_next_number",
        "sim_control",
    }
)


def legacy_params_272017c() -> dict:
    """272017c 版参数文件的深拷贝（各用例随便改，不互相影响）。"""
    return copy.deepcopy(_LEGACY_PARAMS_272017C)


def microfluidics_keys_272017c() -> tuple[str, ...]:
    """272017c 版文件里的 51 个微流控参数键，按文件顺序。"""
    return tuple(key for key in _LEGACY_PARAMS_272017C if key not in NON_MICROFLUIDICS_KEYS_272017C)


def v25_raw(**fields) -> dict:
    """一份合法的 v25 原始字典（经 JSON 往返，数组是 list，与从文件读出来的一样）。"""
    return json.loads(json.dumps(app_config_to_dict(AppConfig(**fields))))


def legacy_config_raw(version: int | None = 23, **fields) -> dict:
    """一份旧版配置：去掉 v24/v25 才有的 ``system``、``save``、``system_settings``；``version`` 为 None 时没有版本号。"""
    raw = v25_raw(**fields)
    for key in ("system", "save", "system_settings"):
        raw.pop(key)
    if version is None:
        raw.pop("config_version")
    else:
        raw["config_version"] = version
    return raw


def classify_error(raw: object, **kwargs) -> SettingsFileError:
    with pytest.raises(SettingsFileError) as info:
        classify_settings_payload(raw, **kwargs)
    return info.value


def candidate_error(raw: object, **kwargs) -> SettingsFileError:
    with pytest.raises(SettingsFileError) as info:
        parse_settings_candidate(raw, **kwargs)
    return info.value


def reasons_text(error: SettingsFileError) -> str:
    return "\n".join(error.reasons)


def write_json(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def test_272017c_sample_has_62_keys_and_51_microfluidics_keys():
    assert len(_LEGACY_PARAMS_272017C) == 62
    assert len(microfluidics_keys_272017c()) == 51


# ---------------------------------------------------------------------------
# 1. 识别
# ---------------------------------------------------------------------------


def test_legacy_key_groups():
    assert LEGACY_SIM_SECTION_KEY == "sim_control"
    assert LEGACY_SIM_CAMERA_KEYS == (
        "spb_sCMOS_pixelWidth", "spb_sCMOS_pixelHeight", "spb_sCMOS_exposureTime",
        "spb_sCMOS_ROI_X", "spb_sCMOS_ROI_Y",
    )
    assert LEGACY_SIM_CAMERA_FALLBACK_KEYS == ("spb_sCMOS_ringBufferCapacity", "spb_sCMOS_delayTime")
    assert LEGACY_SAVE_PATH_KEYS == (
        "sim_save_folder", "sim_save_suffix", "sim_save_start_number", "sim_save_next_number", "sim_save_prefix",
    )
    assert LEGACY_RETIRED_KEYS == ("spb_sCMOS_displayGray_max",)
    groups = (
        (LEGACY_SIM_SECTION_KEY,),
        LEGACY_SIM_CAMERA_KEYS,
        LEGACY_SIM_CAMERA_FALLBACK_KEYS,
        LEGACY_SAVE_PATH_KEYS,
        LEGACY_RETIRED_KEYS,
    )
    flat = [key for group in groups for key in group]
    assert len(flat) == len(set(flat))


def test_classify_v25_config():
    assert classify_settings_payload(v25_raw()) == KIND_V25_CONFIG
    assert classify_settings_payload(v25_raw(system="flm", red_laser_nm=647)) == KIND_V25_CONFIG


@pytest.mark.parametrize("version", [23, 19, 0, None])
def test_classify_legacy_config(version):
    assert classify_settings_payload(legacy_config_raw(version)) == KIND_LEGACY_CONFIG


def test_classify_legacy_params_with_and_without_sim_section():
    params = legacy_params_272017c()
    assert classify_settings_payload(params) == KIND_LEGACY_PARAMS
    del params["sim_control"]
    assert classify_settings_payload(params) == KIND_LEGACY_PARAMS


@pytest.mark.parametrize(
    "key",
    ["sim_control", "spb_sCMOS_pixelWidth", "spb_sCMOS_delayTime", "sim_save_prefix", "spb_sCMOS_displayGray_max"],
)
def test_classify_any_known_key_marks_a_legacy_params_file(key):
    assert classify_settings_payload({"unknown": 1, key: {}}) == KIND_LEGACY_PARAMS


def test_classify_counts_system_param_keys_only_when_given():
    raw = {"spb_minArea": 120}
    assert classify_settings_payload(raw, system_param_keys=("spb_minArea",)) == KIND_LEGACY_PARAMS
    assert classify_error(raw).kind == "unrelated"


@pytest.mark.parametrize("raw", [[], "text", 1, None, [{"daq": {}}]])
def test_classify_rejects_non_object(raw):
    assert classify_error(raw).kind == "not_object"
    assert candidate_error(raw).kind == "not_object"


@pytest.mark.parametrize("version", [True, "25", 25.0, None, [25]])
def test_classify_rejects_non_integer_version(version):
    raw = v25_raw()
    raw["config_version"] = version
    error = classify_error(raw)
    assert error.kind == "bad_version"
    assert "config_version" in reasons_text(error)


def test_classify_rejects_newer_config_and_asks_for_a_code_update():
    raw = v25_raw()
    raw["config_version"] = 26
    error = classify_error(raw)
    assert error.kind == "too_new"
    assert "v26" in reasons_text(error)
    assert "更新代码" in reasons_text(error)


def test_classify_rejects_newer_version_before_looking_at_sections():
    assert classify_error({"config_version": 26}).kind == "too_new"
    assert classify_error({"config_version": 26, "sim_save_folder": "D:/x"}).kind == "too_new"


@pytest.mark.parametrize(
    "raw",
    [
        {"config_version": 25},
        {"config_version": 23},
        {"foo": 1},
        {},
        {"daq": {}, "camera": {}},
        {"daq": {}, "timing": {}, "config_version": 25},
        {"camera": {}, "sim_save_folder": "D:/x"},
    ],
)
def test_classify_rejects_unrelated_json(raw):
    error = classify_error(raw)
    assert error.kind == "unrelated"
    assert "不是 SIM 配置，也不是旧参数文件" in str(error)


def test_classify_does_not_modify_the_input():
    raw = v25_raw()
    snapshot = copy.deepcopy(raw)
    classify_settings_payload(raw)
    assert raw == snapshot


# ---------------------------------------------------------------------------
# 2. v25 配置
# ---------------------------------------------------------------------------


def test_v25_microfluidics_export_becomes_a_full_candidate():
    save = SaveSettings(folder="D:/sim_data/run", suffix="cells", start_number=3, next_number=8)
    settings = {"spb_minArea": 120, "spb_triggerSort_time": 9.0, "nested": {"values": [1, 2]}}
    raw = v25_raw(system="microfluidics", save=save, system_settings=settings)
    received = []

    def check(system_settings):
        received.append(system_settings)
        return []

    candidate = parse_settings_candidate(raw, system_param_keys=("spb_minArea",), check_system_settings=check)

    assert isinstance(candidate, SettingsCandidate)
    assert candidate.kind == KIND_V25_CONFIG
    assert candidate.has_sim_section is True
    assert candidate.identity == "microfluidics"
    assert candidate.identity_inferred is False
    expected = AppConfig(system="microfluidics", save=save, system_settings=settings)
    assert app_config_to_dict(candidate.sim_config) == app_config_to_dict(expected)
    assert candidate.legacy_camera is None
    assert candidate.save == save
    assert candidate.system_settings == settings
    assert candidate.system_settings is not candidate.sim_config.system_settings
    assert candidate.system_settings["nested"] is not candidate.sim_config.system_settings["nested"]
    assert candidate.ignored_keys == ()
    assert received == [settings]


def test_v25_flm_config_identity_is_its_system():
    candidate = parse_settings_candidate(v25_raw(system="flm", red_laser_nm=647))
    assert candidate.kind == KIND_V25_CONFIG
    assert candidate.identity == "flm"
    assert candidate.identity_inferred is False
    assert candidate.sim_config.red_laser_nm == 647
    assert candidate.save == SaveSettings()
    assert candidate.system_settings == {}


def test_v25_identity_is_stripped():
    raw = v25_raw(system="flm", red_laser_nm=647)
    raw["system"] = "  flm "
    assert parse_settings_candidate(raw).identity == "flm"


@pytest.mark.parametrize(
    "mutate, kind",
    [
        (lambda raw: raw.pop("system"), "bad_system"),
        (lambda raw: raw.pop("led_power"), "missing_keys"),
        (lambda raw: raw["backend"].__setitem__("simulation_mode", "false"), "bad_fields"),
        (lambda raw: raw["camera"].__setitem__("exposure_us", "abc"), "bad_fields"),
        (lambda raw: raw["camera"].__setitem__("exposure_us", float("nan")), "bad_fields"),
        (lambda raw: raw["save"].__setitem__("next_number", 0), "bad_save"),
        (lambda raw: raw["daq"].__setitem__("laser_red_line", "Dev1/port0/line0"), "bad_daq"),
        (lambda raw: raw["reconstruction"].__setitem__("objective_id", "no_such_objective"), "parse_failed"),
    ],
)
def test_v25_errors_keep_the_strict_reading_kind_and_reasons(mutate, kind):
    raw = v25_raw()
    mutate(raw)
    with pytest.raises(StrictConfigError) as strict:
        parse_v25_payload(copy.deepcopy(raw))
    error = candidate_error(raw)
    assert error.kind == kind == strict.value.kind
    assert error.reasons == strict.value.reasons


def test_v25_integral_float_is_accepted_and_parsed_as_int():
    raw = v25_raw()
    raw["camera"]["roi_width"] = 2304.0
    candidate = parse_settings_candidate(raw)
    assert candidate.sim_config.camera.roi_width == 2304
    assert type(candidate.sim_config.camera.roi_width) is int


def test_v25_system_settings_errors_reject_the_file():
    raw = v25_raw(system_settings={"spb_minArea": 0})
    error = candidate_error(raw, check_system_settings=lambda settings: ["spb_minArea = 0，超出允许范围"])
    assert error.kind == "bad_system_settings"
    assert error.reasons == ["spb_minArea = 0，超出允许范围"]


# ---------------------------------------------------------------------------
# 3. 旧版配置（整份是一份旧 SIM 对象）
# ---------------------------------------------------------------------------


def test_legacy_v23_config_is_upgraded_and_identity_inferred_from_red_laser():
    candidate = parse_settings_candidate(legacy_config_raw(23, selected_laser_nm=561))
    assert candidate.kind == KIND_LEGACY_CONFIG
    assert candidate.has_sim_section is True
    assert candidate.identity == "microfluidics"
    assert candidate.identity_inferred is True
    assert candidate.sim_config.config_version == 25
    assert candidate.sim_config.system == "microfluidics"
    assert candidate.sim_config.selected_laser_nm == 561
    assert candidate.legacy_camera is None
    assert candidate.save is None
    assert candidate.system_settings is None
    assert candidate.ignored_keys == ()


def test_legacy_config_without_version_is_upgraded():
    candidate = parse_settings_candidate(legacy_config_raw(None, selected_laser_nm=405))
    assert candidate.kind == KIND_LEGACY_CONFIG
    assert candidate.sim_config.selected_laser_nm == 405
    assert candidate.sim_config.config_version == 25


def test_legacy_config_without_system_and_red_647_is_flm():
    candidate = parse_settings_candidate(legacy_config_raw(23, red_laser_nm=647))
    assert candidate.identity == "flm"
    assert candidate.identity_inferred is True
    assert candidate.sim_config.red_laser_nm == 647


@pytest.mark.parametrize(
    "system, red_laser_nm, identity, inferred",
    [
        ("flm", 638, "flm", False),
        (" flm ", 638, "flm", False),
        ("", 647, "flm", True),
        ("   ", 638, "microfluidics", True),
    ],
)
def test_legacy_config_identity_uses_a_nonblank_system(system, red_laser_nm, identity, inferred):
    raw = legacy_config_raw(23, red_laser_nm=red_laser_nm)
    raw["system"] = system
    candidate = parse_settings_candidate(raw)
    assert candidate.identity == identity
    assert candidate.identity_inferred is inferred


def test_legacy_config_bad_value_left_by_compat_conversion_is_rejected_after_upgrade():
    raw = legacy_config_raw(23)
    raw["camera"]["exposure_us"] = "abc"
    error = candidate_error(raw)
    assert error.kind == "bad_fields"
    assert "camera.exposure_us" in reasons_text(error)


def test_legacy_config_parser_errors_are_parse_failed():
    raw = legacy_config_raw(23)
    raw["reconstruction"]["objective_id"] = "no_such_objective"
    error = candidate_error(raw)
    assert error.kind == "parse_failed"
    assert "no_such_objective" in reasons_text(error)


def test_legacy_config_bad_daq_lines_are_rejected():
    raw = legacy_config_raw(23)
    raw["daq"]["laser_red_line"] = "Dev1/port0/line0"
    assert candidate_error(raw).kind == "bad_daq"


def test_legacy_config_integral_float_is_parsed_as_int():
    raw = legacy_config_raw(23)
    raw["camera"]["roi_width"] = 2304.0
    candidate = parse_settings_candidate(raw)
    assert candidate.sim_config.camera.roi_width == 2304
    assert type(candidate.sim_config.camera.roi_width) is int


# ---------------------------------------------------------------------------
# 4. 旧参数文件
# ---------------------------------------------------------------------------


def test_272017c_params_file_for_microfluidics():
    params = legacy_params_272017c()
    keys = microfluidics_keys_272017c()
    received = []

    def check(system_settings):
        received.append(system_settings)
        return []

    candidate = parse_settings_candidate(params, system_param_keys=keys, check_system_settings=check)

    assert candidate.kind == KIND_LEGACY_PARAMS
    assert candidate.has_sim_section is True
    # v19 的 SIM 副本没有 system，按红光 638 推断为微流控。
    assert candidate.identity == "microfluidics"
    assert candidate.identity_inferred is True
    sim_config = candidate.sim_config
    assert sim_config.config_version == 25
    assert sim_config.camera.roi_width == 2304
    assert sim_config.camera.exposure_us == 10000
    assert sim_config.z_scan.direction == "center_down"
    assert sim_config.reconstruction.excitation_na == 1.35
    assert sim_config.reconstruction.objective_id == "oil_100x"  # 副本里没有，升级时补默认值
    # 有 SIM 段时不用参数文件里的 SIM 相机界面值（同现有读取代码）。
    assert candidate.legacy_camera is None
    assert candidate.save == SaveSettings(
        folder=LEGACY_FOLDER,
        suffix=LEGACY_SUFFIX,
        start_number=LEGACY_START_NUMBER,
        next_number=LEGACY_NEXT_NUMBER,
    )
    assert list(candidate.system_settings) == list(keys)
    assert candidate.system_settings == {key: params[key] for key in keys}
    assert received == [candidate.system_settings]
    assert candidate.ignored_keys == ("spb_sCMOS_displayGray_max",)


def test_272017c_params_file_for_flm_ignores_microfluidics_keys():
    params = legacy_params_272017c()
    candidate = parse_settings_candidate(params)
    assert candidate.kind == KIND_LEGACY_PARAMS
    assert candidate.system_settings is None
    expected_ignored = tuple(
        key for key in params if key not in NON_MICROFLUIDICS_KEYS_272017C or key == "spb_sCMOS_displayGray_max"
    )
    assert candidate.ignored_keys == expected_ignored
    assert len(candidate.ignored_keys) == 52
    assert candidate.save.folder == LEGACY_FOLDER


def test_params_file_without_sim_section_has_unknown_identity_and_camera_values():
    params = legacy_params_272017c()
    del params["sim_control"]
    candidate = parse_settings_candidate(params, system_param_keys=microfluidics_keys_272017c())
    assert candidate.kind == KIND_LEGACY_PARAMS
    assert candidate.has_sim_section is False
    assert candidate.identity is None
    assert candidate.identity_inferred is False
    assert candidate.sim_config is None
    assert candidate.legacy_camera == LegacyCameraValues(width=2304, height=2304, exposure_ms=10, roi_x=0, roi_y=0)
    assert candidate.save.next_number == LEGACY_NEXT_NUMBER
    assert len(candidate.system_settings) == 51


def test_sim_section_declaring_a_newer_version_rejects_the_whole_file():
    params = legacy_params_272017c()
    params["sim_control"]["config_version"] = 26
    error = candidate_error(params)
    assert error.kind == "too_new"
    assert "sim_control" in reasons_text(error)
    assert "v26" in reasons_text(error)


@pytest.mark.parametrize("version", ["24", 25.0, True, None])
def test_sim_section_with_a_non_integer_version_rejects_the_whole_file(version):
    params = legacy_params_272017c()
    params["sim_control"]["config_version"] = version
    error = candidate_error(params)
    assert error.kind == "bad_version"
    assert "sim_control" in reasons_text(error)


def test_v25_sim_section_with_empty_daq_is_rejected():
    section = v25_raw()
    section["daq"] = {}
    error = candidate_error({"sim_control": section, "sim_save_folder": "D:/x"})
    assert error.kind == "bad_fields"
    assert "daq.slm_enable_line" in reasons_text(error)
    assert "sim_control" in reasons_text(error)


def test_v25_sim_section_is_parsed_strictly_and_identity_taken_from_it():
    params = {"sim_control": v25_raw(system="flm", red_laser_nm=647), "sim_save_folder": "D:/x"}
    candidate = parse_settings_candidate(params)
    assert candidate.kind == KIND_LEGACY_PARAMS
    assert candidate.has_sim_section is True
    assert candidate.identity == "flm"
    assert candidate.identity_inferred is False
    assert candidate.sim_config.system == "flm"
    assert candidate.sim_config.red_laser_nm == 647


def test_v25_sim_section_without_system_is_rejected():
    section = v25_raw()
    section.pop("system")
    assert candidate_error({"sim_control": section}).kind == "bad_system"


def test_system_settings_check_is_not_applied_to_the_sim_section():
    section = v25_raw(system_settings={"spb_minArea": 0})
    candidate = parse_settings_candidate(
        {"sim_control": section},
        system_param_keys=("spb_minArea",),
        check_system_settings=lambda settings: ["不该被调用"],
    )
    assert candidate.system_settings is None


def test_old_sim_section_without_system_infers_identity_from_red_laser():
    params = legacy_params_272017c()
    params["sim_control"]["red_laser_nm"] = 647
    candidate = parse_settings_candidate(params)
    assert candidate.identity == "flm"
    assert candidate.identity_inferred is True


def test_old_sim_section_with_system_is_not_inferred():
    params = legacy_params_272017c()
    params["sim_control"]["system"] = "flm"
    candidate = parse_settings_candidate(params)
    assert candidate.identity == "flm"
    assert candidate.identity_inferred is False


@pytest.mark.parametrize("section", [None, [], "sim", 0])
def test_sim_section_must_be_an_object(section):
    error = candidate_error({"sim_control": section, "sim_save_folder": "D:/x"})
    assert error.kind == "bad_fields"
    assert "sim_control" in reasons_text(error)


def test_old_sim_section_bad_value_is_rejected_after_upgrade():
    params = legacy_params_272017c()
    params["sim_control"]["camera"]["exposure_us"] = "abc"
    error = candidate_error(params)
    assert error.kind == "bad_fields"
    assert "camera.exposure_us" in reasons_text(error)
    assert "sim_control" in reasons_text(error)


def test_old_sim_section_parser_errors_are_parse_failed():
    params = legacy_params_272017c()
    params["sim_control"]["camera"]["no_such_field"] = 1
    error = candidate_error(params)
    assert error.kind == "parse_failed"
    assert "sim_control" in reasons_text(error)


# 旧相机值 --------------------------------------------------------------------


def test_legacy_camera_defaults_when_only_some_keys_are_present():
    candidate = parse_settings_candidate({"spb_sCMOS_ROI_X": 8})
    assert candidate.legacy_camera == LegacyCameraValues(width=2304, height=2304, exposure_ms=10, roi_x=8, roi_y=0)


def test_legacy_camera_reads_old_roi_key_names():
    candidate = parse_settings_candidate({"spb_sCMOS_ringBufferCapacity": 12, "spb_sCMOS_delayTime": 16})
    assert (candidate.legacy_camera.roi_x, candidate.legacy_camera.roi_y) == (12, 16)


def test_legacy_camera_prefers_the_current_key_and_does_not_check_an_unused_old_key():
    candidate = parse_settings_candidate(
        {"spb_sCMOS_ROI_X": 4, "spb_sCMOS_ringBufferCapacity": "unused", "spb_sCMOS_ROI_Y": 8}
    )
    assert (candidate.legacy_camera.roi_x, candidate.legacy_camera.roi_y) == (4, 8)


@pytest.mark.parametrize(
    "stored, expected_ms",
    [(25, 25), (10.6, 11), (0, 1), (-5, 1), (25000, 25), (20_000_000, 10_000)],
)
def test_legacy_camera_exposure_is_normalized_to_ms(stored, expected_ms):
    candidate = parse_settings_candidate({"spb_sCMOS_exposureTime": stored})
    assert candidate.legacy_camera.exposure_ms == expected_ms


def test_legacy_camera_integral_floats_become_int():
    candidate = parse_settings_candidate(
        {
            "spb_sCMOS_pixelWidth": 1152.0,
            "spb_sCMOS_pixelHeight": 1152.0,
            "spb_sCMOS_ROI_X": 576.0,
            "spb_sCMOS_delayTime": 4.0,
            "spb_sCMOS_exposureTime": 20.0,
        }
    )
    camera = candidate.legacy_camera
    assert camera == LegacyCameraValues(width=1152, height=1152, exposure_ms=20, roi_x=576, roi_y=4)
    assert all(type(value) is int for value in (camera.width, camera.height, camera.exposure_ms, camera.roi_x, camera.roi_y))


def test_legacy_camera_size_and_roi_are_not_range_checked_here():
    candidate = parse_settings_candidate({"spb_sCMOS_pixelWidth": 999, "spb_sCMOS_ROI_X": -8})
    assert candidate.legacy_camera.width == 999
    assert candidate.legacy_camera.roi_x == -8


@pytest.mark.parametrize(
    "key, value",
    [
        ("spb_sCMOS_pixelWidth", "2304"),
        ("spb_sCMOS_pixelHeight", True),
        ("spb_sCMOS_ROI_X", None),
        ("spb_sCMOS_ROI_Y", 1.5),
        ("spb_sCMOS_ringBufferCapacity", float("nan")),
        ("spb_sCMOS_delayTime", float("inf")),
        ("spb_sCMOS_pixelWidth", [2304]),
        ("spb_sCMOS_exposureTime", "10"),
        ("spb_sCMOS_exposureTime", float("-inf")),
        ("spb_sCMOS_exposureTime", False),
        ("spb_sCMOS_exposureTime", 10**400),
    ],
)
def test_legacy_camera_type_errors_reject_the_file(key, value):
    error = candidate_error({key: value})
    assert error.kind == "bad_legacy_camera"
    assert key in reasons_text(error)


def test_legacy_camera_reports_every_bad_value():
    error = candidate_error({"spb_sCMOS_pixelWidth": "2304", "spb_sCMOS_exposureTime": None})
    assert error.kind == "bad_legacy_camera"
    assert len(error.reasons) == 2


def test_legacy_camera_is_none_without_camera_keys():
    assert parse_settings_candidate({"sim_save_folder": "D:/x"}).legacy_camera is None


# 保存路径 --------------------------------------------------------------------


def test_legacy_save_defaults():
    assert parse_settings_candidate({"sim_save_folder": "D:/sim_data"}).save == SaveSettings(
        folder="D:/sim_data", suffix="", start_number=1, next_number=1
    )
    assert parse_settings_candidate({"sim_save_next_number": 9}).save == SaveSettings(
        folder=SaveSettings().folder, suffix="", start_number=1, next_number=9
    )


def test_legacy_save_suffix_falls_back_to_the_old_prefix_key():
    assert parse_settings_candidate({"sim_save_prefix": "cells"}).save.suffix == "cells"
    candidate = parse_settings_candidate({"sim_save_suffix": "new", "sim_save_prefix": ["unused"]})
    assert candidate.save.suffix == "new"


def test_legacy_save_folder_and_suffix_are_kept_verbatim():
    candidate = parse_settings_candidate({"sim_save_folder": "  ", "sim_save_suffix": " a/b "})
    assert (candidate.save.folder, candidate.save.suffix) == ("  ", " a/b ")


def test_legacy_save_next_number_defaults_to_the_start_number():
    assert parse_settings_candidate({"sim_save_start_number": 5}).save.next_number == 5


@pytest.mark.parametrize(
    "start, next_number, expected",
    [
        (0, 3, (1, 3)),
        (123456, 200000, (99999, 200000)),
        (5, 0, (5, 1)),
        (5, -3, (5, 1)),
        (3.0, 7.0, (3, 7)),
    ],
)
def test_legacy_save_numbers_are_normalized(start, next_number, expected):
    save = parse_settings_candidate({"sim_save_start_number": start, "sim_save_next_number": next_number}).save
    assert (save.start_number, save.next_number) == expected
    assert type(save.start_number) is int and type(save.next_number) is int


@pytest.mark.parametrize(
    "key, value",
    [
        ("sim_save_folder", 1),
        ("sim_save_folder", None),
        ("sim_save_suffix", None),
        ("sim_save_prefix", ["a"]),
        ("sim_save_start_number", "5"),
        ("sim_save_next_number", True),
        ("sim_save_start_number", 2.5),
        ("sim_save_next_number", float("nan")),
        ("sim_save_start_number", 10**400),
    ],
)
def test_legacy_save_type_errors_reject_the_file(key, value):
    error = candidate_error({key: value})
    assert error.kind == "bad_legacy_save"
    assert key in reasons_text(error)


def test_legacy_save_is_none_without_save_keys():
    assert parse_settings_candidate({"spb_sCMOS_ROI_X": 0}).save is None


# 系统参数与被忽略的键 ----------------------------------------------------------


def test_system_settings_take_param_keys_in_file_order_with_old_names_and_deep_copies():
    nested = {"values": [1, 2]}
    raw = {"sim_save_folder": "D:/x", "spb_triggerSort_time": 9.0, "foo": 1, "spb_minArea": 120, "deep": nested}
    candidate = parse_settings_candidate(
        raw,
        system_param_keys=("spb_minArea", "spb_triggerReleaseSort_time", "spb_triggerSort_time", "deep"),
    )
    assert list(candidate.system_settings) == ["spb_triggerSort_time", "spb_minArea", "deep"]
    assert candidate.system_settings["deep"] == nested
    assert candidate.system_settings["deep"] is not nested
    assert candidate.ignored_keys == ("foo",)


def test_system_settings_check_errors_reject_the_file():
    error = candidate_error(
        {"spb_minArea": 0},
        system_param_keys=("spb_minArea",),
        check_system_settings=lambda settings: ["第一条", "第二条"],
    )
    assert error.kind == "bad_system_settings"
    assert error.reasons == ["第一条", "第二条"]


def test_system_settings_check_exception_is_reported():
    def check(settings):
        raise RuntimeError("boom")

    error = candidate_error({"spb_minArea": 0}, system_param_keys=("spb_minArea",), check_system_settings=check)
    assert error.kind == "bad_system_settings"
    assert "boom" in reasons_text(error)


def test_system_settings_check_gets_a_copy():
    def check(settings):
        settings["spb_minArea"] = 0
        return []

    candidate = parse_settings_candidate(
        {"spb_minArea": 120}, system_param_keys=("spb_minArea",), check_system_settings=check
    )
    assert candidate.system_settings == {"spb_minArea": 120}


def test_system_settings_are_none_without_param_keys_and_the_check_is_not_called():
    candidate = parse_settings_candidate(
        {"sim_save_folder": "D:/x"},
        system_param_keys=("spb_minArea",),
        check_system_settings=lambda settings: ["不该被调用"],
    )
    assert candidate.system_settings is None


def test_ignored_keys_keep_file_order_and_include_retired_keys():
    raw = {
        "zzz": 1,
        "spb_sCMOS_displayGray_max": 65535,
        "sim_save_folder": "D:/x",
        "aaa": 2,
        "config_version": 20,
        "spb_sCMOS_delayTime": 0,
    }
    assert parse_settings_candidate(raw).ignored_keys == ("zzz", "spb_sCMOS_displayGray_max", "aaa", "config_version")


# ---------------------------------------------------------------------------
# 5. 只读：入参不变；读文件
# ---------------------------------------------------------------------------


def _v25_with_float_and_extra_keys() -> dict:
    raw = v25_raw()
    raw["camera"]["roi_width"] = 2304.0
    raw["camera"]["extra_camera_key"] = 1
    raw["extra_top_level_key"] = {"a": 1}
    return raw


def _legacy_config_from_272017c() -> dict:
    return legacy_params_272017c()["sim_control"]


def _params_without_sim_section() -> dict:
    params = legacy_params_272017c()
    del params["sim_control"]
    return params


@pytest.mark.parametrize(
    "make_raw",
    [_v25_with_float_and_extra_keys, _legacy_config_from_272017c, legacy_params_272017c, _params_without_sim_section],
)
def test_parse_does_not_modify_the_input(make_raw):
    raw = make_raw()
    snapshot = copy.deepcopy(raw)
    parse_settings_candidate(
        raw, system_param_keys=microfluidics_keys_272017c(), check_system_settings=lambda settings: []
    )
    assert raw == snapshot


def test_load_settings_candidate_reads_a_file(tmp_path):
    path = write_json(tmp_path / "lastConfiguration.json", legacy_params_272017c())
    candidate = load_settings_candidate(path, system_param_keys=microfluidics_keys_272017c())
    assert candidate.kind == KIND_LEGACY_PARAMS
    assert len(candidate.system_settings) == 51
    assert load_settings_candidate(str(path)).kind == KIND_LEGACY_PARAMS


def test_load_settings_candidate_passes_the_system_check(tmp_path):
    path = write_json(tmp_path / "config.json", v25_raw(system_settings={"spb_minArea": 0}))
    with pytest.raises(SettingsFileError) as info:
        load_settings_candidate(path, check_system_settings=lambda settings: ["核尺寸不对"])
    assert info.value.kind == "bad_system_settings"
    assert info.value.path == str(path)


@pytest.mark.parametrize("bom", [codecs.BOM_UTF8, codecs.BOM_UTF16_LE])
def test_load_settings_candidate_rejects_bom(tmp_path, bom):
    path = tmp_path / "config.json"
    path.write_bytes(bom + json.dumps(v25_raw()).encode("utf-8"))
    with pytest.raises(SettingsFileError) as info:
        load_settings_candidate(path)
    assert info.value.kind == "bom"
    assert info.value.path == str(path)
    assert str(path) in str(info.value)


@pytest.mark.parametrize("content", ["{", "", "{'a': 1}"])
def test_load_settings_candidate_rejects_broken_json(tmp_path, content):
    path = tmp_path / "config.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(SettingsFileError) as info:
        load_settings_candidate(path)
    assert info.value.kind == "not_json"


def test_load_settings_candidate_rejects_a_missing_file_without_creating_it(tmp_path):
    path = tmp_path / "missing_dir" / "config.json"
    with pytest.raises(SettingsFileError) as info:
        load_settings_candidate(path)
    assert info.value.kind == "missing"
    assert not path.parent.exists()


def test_load_settings_candidate_reports_candidate_errors_with_the_path(tmp_path):
    path = write_json(tmp_path / "other.json", {"foo": 1})
    with pytest.raises(SettingsFileError) as info:
        load_settings_candidate(path)
    assert info.value.kind == "unrelated"
    assert info.value.path == str(path)
    assert str(path) in str(info.value)


def test_load_settings_candidate_rejects_a_non_object_file(tmp_path):
    path = write_json(tmp_path / "list.json", [1, 2])
    with pytest.raises(SettingsFileError) as info:
        load_settings_candidate(path)
    assert info.value.kind == "not_object"


def test_settings_file_error_is_a_value_error_with_a_readable_message():
    error = SettingsFileError("unrelated", ["原因一", "原因二"], "D:/x.json")
    assert isinstance(error, ValueError)
    assert (error.kind, error.reasons, error.path) == ("unrelated", ["原因一", "原因二"], "D:/x.json")
    text = str(error)
    assert "D:/x.json" in text
    assert "不是 SIM 配置，也不是旧参数文件" in text
    assert "- 原因一" in text and "- 原因二" in text
    assert "D:/x.json" not in str(SettingsFileError("too_new", ["原因"]))


# ---------------------------------------------------------------------------
# 6. 合并
# ---------------------------------------------------------------------------


def _merge_base() -> AppConfig:
    return AppConfig(
        system="flm",
        red_laser_nm=647,
        selected_laser_nm=647,
        selected_running_order="RO_base",
        backend=BackendConfig(fusion_bt_sdk_path="E:/sdk/dcam", slm_sdk_path="E:/sdk/r11", simulation_mode=True),
        led_power=LedPowerConfig(port="COM7"),
        save=SaveSettings(folder="D:/keep", suffix="keep", start_number=2, next_number=5),
        system_settings={"keep": {"values": [1]}},
        config_path="E:/flm/sim_control_config.json",
    )


def _merge_candidate() -> AppConfig:
    return AppConfig(
        daq=DaqLineConfig(device_name="Dev2"),
        camera=CameraConfig(roi_width=1152, roi_height=1152, exposure_us=20_000),
        timing=TimingConfig(edge_pulse_us=80),
        z_scan=ZScanConfig(step_um=0.2, num_steps=30),
        reconstruction=ReconstructionConfig(wiener=3.0, objective_id="wi_60x"),
        pattern_files=[f"pattern_{index}" for index in range(9)],
        selected_running_order="RO_candidate",
        selected_laser_nm=561,
        red_laser_nm=638,
        system="microfluidics",
        backend=BackendConfig(slm_sdk_path="X:/other"),
        led_power=LedPowerConfig(port="COM1"),
        save=SaveSettings(folder="D:/other"),
        system_settings={"other": 2},
        config_path="E:/other.json",
    )


def test_merge_sim_candidate_replaces_sim_sections_and_keeps_the_rest():
    base = _merge_base()
    candidate = _merge_candidate()
    base_snapshot = (app_config_to_dict(base), base.config_path)
    candidate_snapshot = (app_config_to_dict(candidate), candidate.config_path)

    merged = merge_sim_candidate(base, candidate)

    for name in ("daq", "camera", "timing", "z_scan", "reconstruction", "pattern_files"):
        assert getattr(merged, name) == getattr(candidate, name)
        assert getattr(merged, name) is not getattr(candidate, name)
    assert merged.selected_laser_nm == 561
    assert merged.red_laser_nm == 638
    assert merged.selected_running_order == ""
    assert merged.config_path == base.config_path
    assert merged.backend == base.backend
    assert merged.led_power == base.led_power
    assert merged.system == "flm"
    assert merged.save == base.save
    assert merged.system_settings == base.system_settings
    assert merged is not base
    assert merged.save is not base.save
    assert merged.system_settings is not base.system_settings
    assert (app_config_to_dict(base), base.config_path) == base_snapshot
    assert (app_config_to_dict(candidate), candidate.config_path) == candidate_snapshot


def test_merge_sim_candidate_does_not_share_objects_with_the_candidate():
    candidate = _merge_candidate()
    merged = merge_sim_candidate(_merge_base(), candidate)
    merged_snapshot = app_config_to_dict(merged)

    candidate.daq.device_name = "Dev9"
    candidate.camera.roi_width = 1
    candidate.timing.edge_pulse_us = 1
    candidate.z_scan.num_steps = 1  # ZStabilitySettings 等嵌套对象是冻结的，改不了；这里改 z_scan 自己的字段
    candidate.reconstruction.theta_ratio = (2, 2, 2)
    candidate.pattern_files[0] = "changed"

    assert app_config_to_dict(merged) == merged_snapshot


def _merge_before_refactor(base_config, legacy_payload):
    """改动前 ``merge_legacy_sim_control_payload`` 的函数体（原样抄来），用来钉住改动前后结果相同。"""
    merged = clone_sim_app_config(base_config)
    if not legacy_payload:
        return merged

    legacy_config = app_config_from_dict(legacy_payload)
    merged.daq = legacy_config.daq
    merged.camera = legacy_config.camera
    merged.timing = legacy_config.timing
    merged.z_scan = legacy_config.z_scan
    merged.reconstruction = legacy_config.reconstruction
    merged.pattern_files = list(legacy_config.pattern_files)
    merged.selected_running_order = legacy_config.selected_running_order
    merged.selected_laser_nm = legacy_config.selected_laser_nm
    merged.red_laser_nm = legacy_config.red_laser_nm
    merged.selected_running_order = ""
    merged.config_path = base_config.config_path
    return merged


def _merged_snapshot(config: AppConfig) -> tuple[dict, str]:
    return app_config_to_dict(config), config.config_path


@pytest.mark.parametrize(
    "make_payload",
    [
        lambda: None,
        lambda: {},
        lambda: legacy_params_272017c()["sim_control"],
        lambda: v25_raw(system="microfluidics", selected_laser_nm=405),
        lambda: {
            "backend": {"deprecated_camera_mode": True, "fusion_bt_sdk_path": ""},
            "camera": {"device_index": 0, "roi_width": 608, "roi_height": 304, "exposure_us": 25},
        },
    ],
)
def test_merge_legacy_sim_control_payload_matches_the_pre_refactor_result(make_payload):
    after = merge_legacy_sim_control_payload(_merge_base(), make_payload())
    before = _merge_before_refactor(_merge_base(), make_payload())
    assert _merged_snapshot(after) == _merged_snapshot(before)


def test_merge_legacy_sim_control_payload_hand_written_expectation():
    base = _merge_base()
    merged = merge_legacy_sim_control_payload(base, legacy_params_272017c()["sim_control"])

    # 换上 272017c 副本里的 SIM 段（副本没有的 objective_id 用默认值）。
    assert merged.camera == CameraConfig(roi_width=2304, roi_height=2304, exposure_us=10_000)
    assert merged.z_scan.enabled is False
    assert merged.z_scan.direction == "center_down"
    assert (merged.z_scan.step_um, merged.z_scan.num_steps, merged.z_scan.exposure_preset_ms) == (0.1, 60, 20)
    assert merged.reconstruction.excitation_na == 1.35
    assert merged.reconstruction.objective_id == "oil_100x"
    assert merged.daq == DaqLineConfig()
    assert merged.timing == TimingConfig()
    assert merged.pattern_files == [""] * 9
    assert (merged.selected_laser_nm, merged.red_laser_nm) == (488, 638)
    assert merged.selected_running_order == ""
    # 其余保持当前配置。
    assert merged.system == "flm"
    assert merged.config_path == "E:/flm/sim_control_config.json"
    assert merged.backend == base.backend
    assert merged.led_power == base.led_power
    assert merged.save == base.save
    assert merged.system_settings == {"keep": {"values": [1]}}


def test_merge_legacy_sim_control_payload_without_payload_returns_a_copy_of_the_base():
    base = _merge_base()
    merged = merge_legacy_sim_control_payload(base, {})
    assert merged is not base
    assert app_config_to_dict(merged) == app_config_to_dict(base)


# ---------------------------------------------------------------------------
# 7. 曝光换算搬家、导入边界
# ---------------------------------------------------------------------------


EXPOSURE_NAMES = (
    "SIM_EXPOSURE_MIN_MS",
    "SIM_EXPOSURE_MAX_MS",
    "SIM_EXPOSURE_DEFAULT_MS",
    "sim_exposure_us_to_ms",
    "sim_exposure_ms_to_us",
    "normalize_legacy_sim_exposure_setting",
)


def test_exposure_conversion_lives_in_sim_camera_presets():
    assert (
        sim_camera_presets.SIM_EXPOSURE_MIN_MS,
        sim_camera_presets.SIM_EXPOSURE_MAX_MS,
        sim_camera_presets.SIM_EXPOSURE_DEFAULT_MS,
    ) == (1, 10_000, 10)
    assert sim_camera_presets.sim_exposure_us_to_ms(10_000) == 10
    assert sim_camera_presets.sim_exposure_ms_to_us(10) == 10_000
    assert sim_camera_presets.normalize_legacy_sim_exposure_setting(25_000) == 25


def test_main_window_helpers_reexport_the_same_exposure_objects():
    from sim_control.main_window import helpers

    for name in EXPOSURE_NAMES:
        assert getattr(helpers, name) is getattr(sim_camera_presets, name), name


def test_importing_legacy_settings_loads_neither_pyqt5_nor_system_code():
    script = textwrap.dedent(
        """
        import builtins
        import sys

        BLOCKED = ("PyQt5", "systems", "control_wangbo")

        def is_blocked(name):
            return any(name == root or name.startswith(root + ".") for root in BLOCKED)

        real_import = builtins.__import__

        def blocked_import(name, globals=None, locals=None, fromlist=(), level=0):
            if level == 0 and is_blocked(name):
                raise ImportError("blocked import: " + name)
            return real_import(name, globals, locals, fromlist, level)

        builtins.__import__ = blocked_import

        import sim_control.legacy_settings

        print("loaded:", sorted(name for name in sys.modules if is_blocked(name)))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(PROJECT_ROOT),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "loaded: []" in result.stdout


# ---------------------------------------------------------------------------
# 整数必须落在 32 位有符号范围内：界面控件（QSpinBox）只收这个范围，超出时 PyQt 抛 OverflowError
# ---------------------------------------------------------------------------

_INT32_MAX = 2**31 - 1


def test_v25_config_rejects_integer_outside_32_bit_range():
    raw = v25_raw()
    raw["z_scan"]["num_steps"] = 2**40
    error = candidate_error(raw)
    assert error.kind == "bad_fields"
    assert "z_scan.num_steps" in reasons_text(error)
    assert "32 位" in reasons_text(error)


def test_v25_config_accepts_integer_at_32_bit_limit():
    raw = v25_raw()
    raw["z_scan"]["num_steps"] = _INT32_MAX
    assert parse_settings_candidate(raw).sim_config.z_scan.num_steps == _INT32_MAX


def test_legacy_config_rejects_integer_outside_32_bit_range_after_upgrade():
    raw = legacy_config_raw(23)
    raw["camera"]["roi_width"] = 2**31
    error = candidate_error(raw)
    assert error.kind == "bad_fields"
    assert "camera.roi_width" in reasons_text(error)
    assert "32 位" in reasons_text(error)


def test_v25_sim_section_rejects_integer_outside_32_bit_range():
    params = legacy_params_272017c()
    section = v25_raw()
    section["camera"]["roi_width"] = 2**40
    params["sim_control"] = section
    error = candidate_error(params)
    assert error.kind == "bad_fields"
    assert "camera.roi_width" in reasons_text(error)
    assert "sim_control" in reasons_text(error)


def test_old_sim_section_rejects_integer_outside_32_bit_range_after_upgrade():
    params = legacy_params_272017c()
    params["sim_control"]["z_scan"]["num_steps"] = 2**40
    error = candidate_error(params)
    assert error.kind == "bad_fields"
    assert "z_scan.num_steps" in reasons_text(error)
    assert "sim_control" in reasons_text(error)


@pytest.mark.parametrize(
    "key",
    ["spb_sCMOS_pixelWidth", "spb_sCMOS_pixelHeight", "spb_sCMOS_ROI_X", "spb_sCMOS_ROI_Y"],
)
@pytest.mark.parametrize("value", [2**31, -(2**31) - 1, float(2**40)])
def test_legacy_camera_rejects_integer_outside_32_bit_range(key, value):
    error = candidate_error({key: value})
    assert error.kind == "bad_legacy_camera"
    assert key in reasons_text(error)
    assert "32 位" in reasons_text(error)


def test_legacy_camera_accepts_integer_at_32_bit_limits():
    candidate = parse_settings_candidate({"spb_sCMOS_pixelWidth": _INT32_MAX, "spb_sCMOS_ROI_X": -(2**31)})
    assert candidate.legacy_camera.width == _INT32_MAX
    assert candidate.legacy_camera.roi_x == -(2**31)


@pytest.mark.parametrize("value", [2**31, -(2**31) - 1, 2**40])
def test_legacy_save_start_number_rejects_integer_outside_32_bit_range(value):
    error = candidate_error({"sim_save_start_number": value})
    assert error.kind == "bad_legacy_save"
    assert "sim_save_start_number" in reasons_text(error)
    assert "32 位" in reasons_text(error)


@pytest.mark.parametrize("value", [_INT32_MAX, 2**31, 20261211143001, 2**40])
def test_legacy_save_next_number_is_not_limited_to_32_bit(value):
    # 不套 32 位范围：保存文件夹里有 14 位时间戳开头的文件时，下一个号会超过 32 位（见 test_config_v25 里同名原因）。
    assert parse_settings_candidate({"sim_save_next_number": value}).save.next_number == value


def test_legacy_save_next_number_still_must_be_an_integer():
    for value in ("5", True, 2.5, None):
        error = candidate_error({"sim_save_next_number": value})
        assert error.kind == "bad_legacy_save"
        assert "sim_save_next_number" in reasons_text(error)


def test_v25_candidate_accepts_save_next_number_beyond_32_bit():
    raw = v25_raw(save=SaveSettings(folder="D:/x", next_number=20261211143001))
    assert parse_settings_candidate(raw).save.next_number == 20261211143001
