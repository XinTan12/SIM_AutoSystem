"""配置格式 v25：``save``/``system_settings`` 两段、v24 → v25 迁移、严格读取和原子写的测试。

作用：
    1. v24 → v25 迁移只补默认 ``save`` 和空 ``system_settings``；``app_config_to_dict`` 写出 15 个
       顶层键；两段经字典和 JSON 文件往返都不丢内容，``system_settings`` 是深拷贝。
    2. 严格读取（``read_config_json`` / ``parse_v25_payload`` / ``load_app_config_strict``）按方案
       第二步第 1 项的 1–8 条逐条拒绝，``StrictConfigError.kind`` 说明是哪一条；文件缺失时不新建文件。
    3. 原始字段检查 ``check_raw_app_config`` 和整数值小数规范化 ``normalize_integral_floats``。
    4. 受跟踪的微流控默认模板能通过严格读取；production 示例（v23，只作字段参考）原样被拒绝、在内存里迁移后
       能解析，过程中不写文件。
    5. ``save_app_config`` 原子写：中途失败时旧文件不变、临时文件被删；正常写入不留临时文件；
       ``os.replace`` 碰上 Windows 短暂占用（WinError 5/32）时退避重试，持续占用和其他错误照旧失败。

协作关系：
    下游：``sim_control.config_store``、``sim_control.models``。

维护要点：
    - 本文件是共用核心测试，不 import 任何系统专用代码（``systems.*``、``control_wangbo``）。
    - 用 pytest 的 ``tmp_path``；``tests/conftest.py`` 换掉的是 ``tempfile.TemporaryDirectory``，不影响它。
"""

from __future__ import annotations

import codecs
import copy
import errno
import json
import logging
import os
import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sim_control import config_store  # noqa: E402
from sim_control.config_store import (  # noqa: E402
    CURRENT_CONFIG_VERSION,
    STRICT_TOP_LEVEL_KEYS,
    StrictConfigError,
    _MIGRATIONS,
    _migrate_v24_to_v25,
    app_config_from_dict,
    app_config_to_dict,
    check_raw_app_config,
    load_app_config,
    load_app_config_strict,
    normalize_integral_floats,
    parse_v25_payload,
    read_config_json,
    save_app_config,
    validate_app_config,
)
from sim_control.models import AppConfig, SaveSettings  # noqa: E402


CONFIG_LOGGER = "sim_control.config_store"
MICROFLUIDICS_CONFIG_DIR = PROJECT_ROOT / "systems" / "microfluidics" / "config"
# v24 的 13 个顶层键；v25 在此之外加 ``save`` 和 ``system_settings``。
V24_TOP_LEVEL_KEYS = {
    "daq", "camera", "timing", "backend", "led_power", "z_scan", "reconstruction", "pattern_files",
    "selected_running_order", "selected_laser_nm", "red_laser_nm", "system", "config_version",
}
DEFAULT_SAVE_PAYLOAD = {"folder": "data/sim_9frames", "suffix": "", "start_number": 1, "next_number": 1}


def valid_raw() -> dict:
    """一份合法的 v25 原始字典（经 JSON 往返，数组是 list，与从文件读出来的一样）。"""
    return json.loads(json.dumps(app_config_to_dict(AppConfig())))


def write_json(path: Path, payload: object) -> Path:
    """按 JSON 文本写文件；``NaN``/``Infinity`` 按 Python ``json`` 的默认写法写出。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def strict_error(raw: object, **kwargs) -> StrictConfigError:
    """``parse_v25_payload`` 必须拒绝 ``raw``；返回抛出的异常供断言 ``kind``/``reasons``。"""
    with pytest.raises(StrictConfigError) as caught:
        parse_v25_payload(raw, **kwargs)
    return caught.value


def reasons_text(error: StrictConfigError) -> str:
    return "\n".join(error.reasons)


# ---------------------------------------------------------------------------
# 版本、迁移和两段新字段
# ---------------------------------------------------------------------------


def test_current_version_is_25_and_migration_is_registered():
    assert CURRENT_CONFIG_VERSION == 25
    assert AppConfig().config_version == CURRENT_CONFIG_VERSION
    assert app_config_to_dict(AppConfig())["config_version"] == 25
    assert _MIGRATIONS[-1] == (24, _migrate_v24_to_v25)


def test_save_settings_defaults_and_app_config_fields():
    assert SaveSettings() == SaveSettings(folder="data/sim_9frames", suffix="", start_number=1, next_number=1)
    config = AppConfig()
    assert config.save == SaveSettings()
    assert config.system_settings == {}
    # 默认值是各自新建的，不在实例之间共用。
    assert AppConfig().system_settings is not config.system_settings
    assert AppConfig().save is not config.save


def test_v24_to_v25_migration_adds_default_save_and_empty_system_settings():
    payload = {"config_version": 24, "system": "flm", "red_laser_nm": 647, "selected_laser_nm": 647}
    original = copy.deepcopy(payload)

    migrated = _migrate_v24_to_v25(copy.deepcopy(payload))
    config = app_config_from_dict(payload)

    assert migrated["config_version"] == 25
    assert migrated["save"] == DEFAULT_SAVE_PAYLOAD
    assert migrated["system_settings"] == {}
    assert config.config_version == 25
    assert config.save == SaveSettings()
    assert config.system_settings == {}
    assert (config.system, config.red_laser_nm) == ("flm", 647)
    # 迁移在副本上做，调用方的字典不被改动。
    assert payload == original


def test_v24_to_v25_migration_keeps_existing_sections():
    payload = {
        "config_version": 24,
        "save": {"folder": "F:/data", "suffix": "x", "start_number": 3, "next_number": 9},
        "system_settings": {"key": [1, 2]},
    }

    migrated = _migrate_v24_to_v25(copy.deepcopy(payload))

    assert migrated["save"] == payload["save"]
    assert migrated["system_settings"] == payload["system_settings"]


def test_older_configs_reach_v25_with_default_sections():
    for payload in ({}, {"config_version": 1}, {"config_version": 23, "red_laser_nm": 647}):
        config = app_config_from_dict(payload)
        assert config.config_version == 25
        assert config.save == SaveSettings()
        assert config.system_settings == {}


def test_app_config_to_dict_writes_15_top_level_keys():
    payload = app_config_to_dict(AppConfig())

    assert len(payload) == 15
    assert tuple(payload) == STRICT_TOP_LEVEL_KEYS
    assert set(STRICT_TOP_LEVEL_KEYS) == V24_TOP_LEVEL_KEYS | {"save", "system_settings"}
    assert "config_path" not in payload
    assert payload["save"] == DEFAULT_SAVE_PAYLOAD
    assert payload["system_settings"] == {}


def test_save_and_system_settings_round_trip_with_nested_content(tmp_path):
    settings = {
        "spinBox_kernel": 5,
        "nested": {"values": [1, 2.5, {"deep": "值"}], "flag": True, "none": None},
        "empty": {},
    }
    save = SaveSettings(folder="F:/实验/2026-12", suffix="cellA", start_number=5, next_number=37)
    config = AppConfig(save=save, system_settings=copy.deepcopy(settings))

    payload = app_config_to_dict(config)
    assert payload["save"] == {"folder": "F:/实验/2026-12", "suffix": "cellA", "start_number": 5, "next_number": 37}
    assert payload["system_settings"] == settings
    # 写出的是深拷贝：改字典不影响配置对象。
    payload["system_settings"]["nested"]["values"][2]["deep"] = "changed"
    payload["save"]["next_number"] = 99
    assert config.system_settings == settings
    assert config.save.next_number == 37

    source = app_config_to_dict(config)
    restored = app_config_from_dict(source)
    assert restored.save == save
    assert restored.system_settings == settings
    # 解析出来的也是深拷贝：改源字典不影响解析结果。
    source["system_settings"]["nested"]["flag"] = False
    assert restored.system_settings == settings

    path = tmp_path / "sim_control_config.json"
    save_app_config(config, path)
    assert json.loads(path.read_text(encoding="utf-8"))["system_settings"] == settings
    for loaded in (load_app_config(path), load_app_config_strict(path)):
        assert loaded.save == save
        assert loaded.system_settings == settings


def test_app_config_from_dict_accepts_integral_float_save_numbers():
    config = app_config_from_dict({
        "config_version": 25,
        "save": {"folder": "x", "suffix": "", "start_number": 3.0, "next_number": 7.0},
    })

    assert (config.save.start_number, config.save.next_number) == (3, 7)
    assert type(config.save.start_number) is int
    assert type(config.save.next_number) is int


def test_app_config_from_dict_fills_missing_save_fields_with_defaults():
    assert app_config_from_dict({"config_version": 25}).save == SaveSettings()
    config = app_config_from_dict({"config_version": 25, "save": {"suffix": "abc"}})
    assert config.save == SaveSettings(suffix="abc")


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("start_number", 0),
        ("start_number", -1),
        ("start_number", "1"),
        ("start_number", True),
        ("start_number", 1.5),
        ("start_number", None),
        ("start_number", float("nan")),
        ("next_number", 0),
        ("next_number", "abc"),
        ("next_number", float("inf")),
        ("folder", None),
        ("folder", 3),
        ("suffix", None),
        ("suffix", ["a"]),
    ],
)
def test_app_config_from_dict_rejects_invalid_save_fields(field_name, value):
    payload = {"config_version": 25, "save": dict(DEFAULT_SAVE_PAYLOAD, **{field_name: value})}

    with pytest.raises(ValueError, match=rf"save\.{field_name}"):
        app_config_from_dict(payload)


@pytest.mark.parametrize("value", [None, [], "data", 1])
def test_app_config_from_dict_rejects_non_object_save(value):
    with pytest.raises(ValueError, match="save"):
        app_config_from_dict({"config_version": 25, "save": value})


@pytest.mark.parametrize("value", [None, [], "data", 1])
def test_app_config_from_dict_rejects_non_object_system_settings(value):
    with pytest.raises(ValueError, match="system_settings"):
        app_config_from_dict({"config_version": 25, "system_settings": value})


# ---------------------------------------------------------------------------
# 严格读取：文件层（第 1–2 条）
# ---------------------------------------------------------------------------


def test_strict_error_is_value_error_with_readable_message():
    error = StrictConfigError("bad_fields", ["camera.exposure_us 必须是整数"], path="E:/cfg.json")

    assert isinstance(error, ValueError)
    assert (error.kind, error.reasons, error.path) == ("bad_fields", ["camera.exposure_us 必须是整数"], "E:/cfg.json")
    text = str(error)
    assert "E:/cfg.json" in text
    assert "camera.exposure_us 必须是整数" in text


def test_strict_missing_file_is_rejected_without_creating_files(tmp_path):
    missing_in_new_dir = tmp_path / "absent_dir" / "sim_control_config.json"
    missing_in_existing_dir = tmp_path / "sim_control_config.json"

    for path in (missing_in_new_dir, missing_in_existing_dir):
        for reader in (read_config_json, load_app_config_strict):
            with pytest.raises(StrictConfigError) as caught:
                reader(path)
            assert caught.value.kind == "missing"
            assert str(path) in str(caught.value)

    assert not missing_in_new_dir.parent.exists()
    assert list(tmp_path.iterdir()) == []


def test_strict_directory_path_is_rejected_as_missing(tmp_path):
    with pytest.raises(StrictConfigError) as caught:
        read_config_json(tmp_path)

    assert caught.value.kind == "missing"


@pytest.mark.parametrize("bom", [codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE])
def test_strict_rejects_bom(tmp_path, bom):
    path = tmp_path / "sim_control_config.json"
    path.write_bytes(bom + json.dumps(valid_raw()).encode("utf-8"))

    for reader in (read_config_json, load_app_config_strict):
        with pytest.raises(StrictConfigError) as caught:
            reader(path)
        assert caught.value.kind == "bom"


@pytest.mark.parametrize(
    "content",
    [
        b'{"config_version": 25, ',
        b"",
        b"not json",
        b'{"text": "\xe9"}',
    ],
)
def test_strict_rejects_broken_json(tmp_path, content):
    path = tmp_path / "sim_control_config.json"
    path.write_bytes(content)

    with pytest.raises(StrictConfigError) as caught:
        load_app_config_strict(path)

    assert caught.value.kind == "not_json"


@pytest.mark.parametrize("content", ["[1, 2]", "25", '"text"', "null"])
def test_strict_rejects_json_that_is_not_an_object(tmp_path, content):
    path = tmp_path / "sim_control_config.json"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(StrictConfigError) as caught:
        load_app_config_strict(path)

    assert caught.value.kind == "not_object"


def test_parse_v25_payload_rejects_non_object():
    assert strict_error([valid_raw()]).kind == "not_object"


def test_read_config_json_returns_the_object(tmp_path):
    payload = {"config_version": 23, "anything": [1, 2]}
    path = write_json(tmp_path / "cfg.json", payload)

    assert read_config_json(path) == payload
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cfg.json"]


# ---------------------------------------------------------------------------
# 严格读取：版本、系统身份、顶层键（第 3–5 条）
# ---------------------------------------------------------------------------


def test_strict_rejects_older_version_and_points_to_migration_command(tmp_path):
    raw = valid_raw()
    raw["config_version"] = 24
    path = write_json(tmp_path / "sim_control_config.json", raw)

    with pytest.raises(StrictConfigError) as caught:
        load_app_config_strict(path)

    assert caught.value.kind == "too_old"
    assert "python -m systems.migrate_settings" in str(caught.value)
    assert caught.value.path == str(path)


def test_strict_rejects_newer_version():
    raw = valid_raw()
    raw["config_version"] = 27

    error = strict_error(raw)

    assert error.kind == "too_new"
    assert "更新代码" in str(error)


@pytest.mark.parametrize("value", ["25", True, 25.0, None, [25]])
def test_strict_rejects_non_integer_version(value):
    raw = valid_raw()
    raw["config_version"] = value

    assert strict_error(raw).kind == "bad_version"


def test_strict_rejects_missing_version():
    raw = valid_raw()
    del raw["config_version"]

    assert strict_error(raw).kind == "bad_version"


@pytest.mark.parametrize("value", ["", "   ", "FLM", "1abc", "a-b", None, 647, ["flm"]])
def test_strict_rejects_invalid_system(value):
    raw = valid_raw()
    raw["system"] = value

    assert strict_error(raw).kind == "bad_system"


def test_strict_rejects_missing_system_without_red_laser_inference():
    raw = valid_raw()
    del raw["system"]
    raw["red_laser_nm"] = 647

    assert strict_error(raw).kind == "bad_system"


def test_strict_rejects_system_mismatch():
    raw = valid_raw()
    raw["system"] = "flm"

    error = strict_error(raw, system="microfluidics")

    assert error.kind == "system_mismatch"
    assert "flm" in str(error)
    assert parse_v25_payload(raw, system="flm").system == "flm"


@pytest.mark.parametrize("key", ["timing", "save", "system_settings", "pattern_files", "red_laser_nm"])
def test_strict_rejects_missing_top_level_key(key):
    raw = valid_raw()
    del raw[key]

    error = strict_error(raw)

    assert error.kind == "missing_keys"
    assert key in reasons_text(error)


# ---------------------------------------------------------------------------
# 严格读取：原始字段（第 6–7 条）
# ---------------------------------------------------------------------------


def test_strict_rejects_null_daq_section():
    raw = valid_raw()
    raw["daq"] = None

    error = strict_error(raw)

    assert error.kind == "bad_fields"
    assert "daq" in reasons_text(error)


def test_strict_rejects_empty_daq_section():
    raw = valid_raw()
    raw["daq"] = {}

    error = strict_error(raw)

    assert error.kind == "bad_fields"
    for field_path in ("daq.device_name", "daq.slm_enable_line", "daq.laser_red_line"):
        assert field_path in reasons_text(error)


@pytest.mark.parametrize(
    ("section", "field_name"),
    [
        ("camera", "exposure_us"),
        ("timing", "sample_rate_hz"),
        ("backend", "simulation_mode"),
        ("led_power", "voltage_v"),
        ("reconstruction", "objective_id"),
        ("z_scan", "start_um"),
    ],
)
def test_strict_rejects_missing_nested_field(section, field_name):
    raw = valid_raw()
    del raw[section][field_name]

    error = strict_error(raw)

    assert error.kind == "bad_fields"
    assert f"{section}.{field_name}" in reasons_text(error)


def test_strict_rejects_missing_deeply_nested_field():
    raw = valid_raw()
    del raw["z_scan"]["stability"]["timeout_ms"]

    error = strict_error(raw)

    assert error.kind == "bad_fields"
    assert "z_scan.stability.timeout_ms" in reasons_text(error)


@pytest.mark.parametrize(
    ("section", "field_name", "value"),
    [
        # 字符串形式的布尔、数字都拒绝；现有解析会把 "false" 做 bool() 变成 True。
        ("backend", "simulation_mode", "false"),
        ("backend", "simulation_mode", 0),
        ("camera", "exposure_us", "abc"),
        ("camera", "exposure_us", "10000"),
        # 非有限值：Python json 把 NaN/Infinity 读成 float。
        ("camera", "exposure_us", float("inf")),
        ("reconstruction", "wiener", float("nan")),
        ("led_power", "voltage_v", float("nan")),
        ("timing", "inter_frame_gap_us", float("-inf")),
        # 整数字段给布尔或非整数值小数；小数字段给布尔。
        ("camera", "roi_width", True),
        ("timing", "sample_rate_hz", False),
        ("camera", "roi_width", 2304.5),
        ("reconstruction", "wiener", True),
        ("reconstruction", "wiener", "2.0"),
        # 字符串字段、可空字段、列表和定长数组。
        ("camera", "trigger_mode", 1),
        ("daq", "laser_red_line", None),
        ("z_scan", "start_um", "abc"),
        ("z_scan", "start_um", float("nan")),
        ("reconstruction", "theta_ratio", [1, 1]),
        ("reconstruction", "theta_ratio", "111"),
        ("z_scan", "stability", None),
        ("z_scan", "stability", []),
    ],
)
def test_strict_rejects_wrong_raw_field_types(section, field_name, value):
    raw = valid_raw()
    raw[section][field_name] = value

    error = strict_error(raw)

    assert error.kind == "bad_fields"
    assert f"{section}.{field_name}" in reasons_text(error)


def test_strict_rejects_bad_nested_values_inside_arrays_and_sub_objects():
    cases = [
        (("reconstruction", "theta_ratio"), ["1", 1, 1], "reconstruction.theta_ratio[0]"),
        (("reconstruction", "theta_ratio"), [1, 1, 1.5], "reconstruction.theta_ratio[2]"),
    ]
    for (section, field_name), value, expected_path in cases:
        raw = valid_raw()
        raw[section][field_name] = value
        error = strict_error(raw)
        assert error.kind == "bad_fields"
        assert expected_path in reasons_text(error)

    raw = valid_raw()
    raw["z_scan"]["stability"]["poll_interval_ms"] = "1"
    error = strict_error(raw)
    assert error.kind == "bad_fields"
    assert "z_scan.stability.poll_interval_ms" in reasons_text(error)


@pytest.mark.parametrize(
    ("key", "value", "expected_path"),
    [
        ("selected_laser_nm", True, "selected_laser_nm"),
        ("selected_laser_nm", "488", "selected_laser_nm"),
        ("red_laser_nm", float("nan"), "red_laser_nm"),
        ("selected_running_order", None, "selected_running_order"),
        ("pattern_files", "abc", "pattern_files"),
        ("pattern_files", [1] + [""] * 8, "pattern_files[0]"),
    ],
)
def test_strict_rejects_wrong_top_level_field_types(key, value, expected_path):
    raw = valid_raw()
    raw[key] = value

    error = strict_error(raw)

    assert error.kind == "bad_fields"
    assert expected_path in reasons_text(error)


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("start_number", 0),
        ("start_number", "1"),
        ("start_number", True),
        ("start_number", 1.5),
        ("next_number", -3),
        ("next_number", float("nan")),
        ("folder", None),
        ("suffix", 5),
    ],
)
def test_strict_rejects_bad_save_fields(field_name, value):
    raw = valid_raw()
    raw["save"][field_name] = value

    error = strict_error(raw)

    assert error.kind == "bad_save"
    assert f"save.{field_name}" in reasons_text(error)


@pytest.mark.parametrize("value", [None, [], "data/sim_9frames"])
def test_strict_rejects_non_object_save(value):
    raw = valid_raw()
    raw["save"] = value

    assert strict_error(raw).kind == "bad_save"


def test_strict_rejects_missing_save_field():
    raw = valid_raw()
    del raw["save"]["next_number"]

    error = strict_error(raw)

    assert error.kind == "bad_save"
    assert "save.next_number" in reasons_text(error)


@pytest.mark.parametrize("value", [[], ["a"], "settings", None, 1])
def test_strict_rejects_non_object_system_settings(value):
    raw = valid_raw()
    raw["system_settings"] = value

    error = strict_error(raw)

    assert error.kind == "bad_system_settings"
    assert "system_settings" in reasons_text(error)


def test_strict_reports_every_bad_field_and_uses_bad_fields_for_mixed_sections():
    raw = valid_raw()
    raw["camera"]["exposure_us"] = "abc"
    raw["save"]["start_number"] = 0

    error = strict_error(raw)

    assert error.kind == "bad_fields"
    assert "camera.exposure_us" in reasons_text(error)
    assert "save.start_number" in reasons_text(error)


# ---------------------------------------------------------------------------
# 严格读取：解析、DAQ 线位、系统参数（第 8 条）
# ---------------------------------------------------------------------------


def test_strict_reports_system_settings_errors_from_system_check():
    raw = valid_raw()
    raw["system_settings"] = {"spinBox_kernel": 0}
    received = []

    def check(settings):
        received.append(copy.deepcopy(settings))
        return ["spinBox_kernel 必须 ≥ 1"]

    error = strict_error(raw, check_system_settings=check)

    assert error.kind == "bad_system_settings"
    assert error.reasons == ["spinBox_kernel 必须 ≥ 1"]
    assert received == [{"spinBox_kernel": 0}]


def test_strict_reports_exception_from_system_check_as_bad_system_settings():
    def check(settings):
        raise RuntimeError("boom")

    error = strict_error(valid_raw(), check_system_settings=check)

    assert error.kind == "bad_system_settings"
    assert "boom" in reasons_text(error)


@pytest.mark.parametrize(
    ("field_name", "value"),
    [
        ("laser_red_line", "Dev1/port0/line11"),  # 与 561 重复
        ("camera_trigger_line", "Dev1/port1/line3"),  # 不在 port0
        ("device_name", "Dev2"),  # 设备名与线位不符
        ("laser_405_line", "Dev1-line9"),  # 线名格式不对
        ("slm_enable_line", "Dev1/port0/line16"),  # 线号超出 0..15
    ],
)
def test_strict_rejects_invalid_daq_lines(field_name, value):
    raw = valid_raw()
    raw["daq"][field_name] = value

    assert strict_error(raw).kind == "bad_daq"


@pytest.mark.parametrize(
    ("section", "field_name", "value"),
    [
        ("reconstruction", "objective_id", "oil_200x"),
        ("led_power", "baud_rate", 0),
        ("z_scan", "test_observation_ms", 0),
    ],
)
def test_strict_reports_parser_errors_as_parse_failed(section, field_name, value):
    raw = valid_raw()
    raw[section][field_name] = value

    error = strict_error(raw)

    assert error.kind == "parse_failed"
    assert error.reasons


# ---------------------------------------------------------------------------
# 严格读取：通过的情况
# ---------------------------------------------------------------------------


def test_strict_accepts_extra_keys_and_logs_them(tmp_path, caplog):
    raw = valid_raw()
    raw["_comment"] = "说明"
    raw["camera"]["extra_field"] = 1
    raw["daq"]["laser_640_line"] = "Dev1/port0/line13"
    raw["led_power"]["output_enabled"] = True
    raw["z_scan"]["stability"]["settle_ms"] = 5.0
    raw["save"]["note"] = "x"
    raw["reconstruction"]["extra"] = None
    raw["system_settings"] = {"anything": 1}
    path = write_json(tmp_path / "sim_control_config.json", raw)
    caplog.set_level(logging.INFO, logger=CONFIG_LOGGER)

    config = load_app_config_strict(path)

    logged = "\n".join(record.getMessage() for record in caplog.records if record.name == CONFIG_LOGGER)
    for extra_path in (
        "_comment",
        "camera.extra_field",
        "daq.laser_640_line",
        "led_power.output_enabled",
        "z_scan.stability.settle_ms",
        "save.note",
        "reconstruction.extra",
    ):
        assert extra_path in logged
    # system_settings 的内容不归核心检查，不当成多余键。
    assert "anything" not in logged
    assert not hasattr(config.camera, "extra_field")
    assert not hasattr(config.daq, "laser_640_line")
    assert config.system_settings == {"anything": 1}


def test_strict_accepts_integral_float_and_saves_it_back_as_int(tmp_path):
    raw = valid_raw()
    raw["camera"]["roi_width"] = 2304.0
    raw["camera"]["roi_height"] = 2304.0
    path = write_json(tmp_path / "sim_control_config.json", raw)
    assert '"roi_width": 2304.0' in path.read_text(encoding="utf-8")

    config = load_app_config_strict(path)

    assert config.camera.roi_width == 2304
    assert type(config.camera.roi_width) is int
    assert type(config.camera.roi_height) is int

    out = tmp_path / "saved.json"
    save_app_config(config, out)
    text = out.read_text(encoding="utf-8")
    assert '"roi_width": 2304,' in text
    assert type(json.loads(text)["camera"]["roi_width"]) is int
    assert load_app_config_strict(out).camera.roi_width == 2304


def test_strict_sets_config_path_to_the_read_path_and_passes_system_check(tmp_path):
    raw = valid_raw()
    raw["system"] = "flm"
    raw["red_laser_nm"] = 647
    raw["selected_laser_nm"] = 647
    raw["system_settings"] = {"key": {"nested": [1, 2]}}
    path = write_json(tmp_path / "flm" / "sim_control_config.json", raw)
    received = []

    def check(settings):
        received.append(settings)
        return []

    config = load_app_config_strict(path, system="flm", check_system_settings=check)

    assert config.config_path == str(path)
    assert (config.system, config.red_laser_nm, config.config_version) == ("flm", 647, 25)
    assert received == [{"key": {"nested": [1, 2]}}]
    assert config.system_settings == {"key": {"nested": [1, 2]}}
    # 不新建、不改写任何文件。
    assert sorted(p.name for p in path.parent.iterdir()) == ["sim_control_config.json"]


def test_strict_does_not_apply_acquisition_readiness_checks():
    """默认配置启用重建却没填 OTF：采集前的 ``validate_app_config`` 会报错，存着的配置照样能读。"""
    config = parse_v25_payload(valid_raw())

    assert validate_app_config(config)
    assert config == app_config_from_dict(valid_raw())


def test_strict_accepts_null_and_number_for_optional_float():
    for value in (None, 1.5, 2):
        raw = valid_raw()
        raw["z_scan"]["start_um"] = value
        assert parse_v25_payload(raw).z_scan.start_um == value


# ---------------------------------------------------------------------------
# check_raw_app_config / normalize_integral_floats
# ---------------------------------------------------------------------------


def test_check_raw_app_config_accepts_dict_from_app_config_to_dict():
    """``app_config_to_dict`` 的结果（``theta_ratio`` 是 tuple）和 JSON 读回的结果都通过。"""
    assert check_raw_app_config(app_config_to_dict(AppConfig())) == []
    assert check_raw_app_config(valid_raw()) == []


def test_check_raw_app_config_returns_dotted_paths():
    raw = valid_raw()
    raw["camera"]["exposure_us"] = "abc"
    del raw["z_scan"]["stability"]["timeout_ms"]
    raw["system_settings"] = []

    errors = check_raw_app_config(raw)

    text = "\n".join(errors)
    assert len(errors) == 3
    assert "camera.exposure_us" in text
    assert "z_scan.stability.timeout_ms" in text
    assert "system_settings" in text


def test_check_raw_app_config_rejects_non_object():
    assert check_raw_app_config([]) != []


def test_check_raw_app_config_does_not_inspect_system_settings_content():
    raw = valid_raw()
    raw["system_settings"] = {"x": float("nan"), "y": "z", "nested": {"a": None}}

    assert check_raw_app_config(raw) == []


def test_normalize_integral_floats_converts_only_integer_fields_and_keeps_input():
    raw = valid_raw()
    raw["camera"]["roi_width"] = 2304.0
    raw["camera"]["roi_x"] = 2304.5  # 非整数值小数不动，留给检查报错
    raw["z_scan"]["num_steps"] = 10.0
    raw["reconstruction"]["theta_ratio"] = [1.0, 1, 2.0]
    raw["reconstruction"]["wiener"] = 2.0
    raw["led_power"]["baud_rate"] = 9600.0
    raw["save"]["next_number"] = 3.0
    raw["selected_laser_nm"] = 488.0
    raw["system_settings"] = {"x": 2.0}
    original = copy.deepcopy(raw)

    result = normalize_integral_floats(raw)

    assert raw == original
    assert type(raw["camera"]["roi_width"]) is float
    assert result is not raw
    assert result["camera"] is not raw["camera"]
    assert result["camera"]["roi_width"] == 2304 and type(result["camera"]["roi_width"]) is int
    assert result["camera"]["roi_x"] == 2304.5
    assert type(result["z_scan"]["num_steps"]) is int
    assert result["reconstruction"]["theta_ratio"] == [1, 1, 2]
    assert all(type(value) is int for value in result["reconstruction"]["theta_ratio"])
    assert type(result["reconstruction"]["wiener"]) is float
    assert type(result["led_power"]["baud_rate"]) is int
    assert type(result["save"]["next_number"]) is int
    assert type(result["selected_laser_nm"]) is int
    assert type(result["system_settings"]["x"]) is float


# ---------------------------------------------------------------------------
# 受跟踪的微流控模板和 production 示例
# ---------------------------------------------------------------------------


def _config_dir_snapshot():
    return {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in MICROFLUIDICS_CONFIG_DIR.iterdir()}


def test_tracked_template_passes_strict_read():
    """受跟踪的是 v25 默认模板；本机配置 sim_control_config.json 不入库，这里不读它。"""
    before = _config_dir_snapshot()

    config = load_app_config_strict(
        MICROFLUIDICS_CONFIG_DIR / "sim_control_config.default.json", system="microfluidics"
    )

    assert config.system == "microfluidics"
    assert config.config_version == 25
    assert config.save == SaveSettings()
    assert len(config.system_settings) == 51
    assert _config_dir_snapshot() == before


def test_tracked_production_example_is_v23_reference_only():
    """production 示例只作字段参考：原样过不了严格读取（版本过旧），在内存里迁移后能解析，过程中不写文件。"""
    path = MICROFLUIDICS_CONFIG_DIR / "sim_control_config.production.example.json"
    before = _config_dir_snapshot()
    raw = read_config_json(path)
    assert raw["config_version"] == 23
    with pytest.raises(StrictConfigError) as caught:
        load_app_config_strict(path)
    assert caught.value.kind == "too_old"

    migrated = app_config_to_dict(app_config_from_dict(raw))
    config = parse_v25_payload(migrated, system="microfluidics")

    assert config.system == "microfluidics"
    assert config.config_version == 25
    assert config.save == SaveSettings()
    assert config.system_settings == {}
    assert _config_dir_snapshot() == before


# ---------------------------------------------------------------------------
# 原子写
# ---------------------------------------------------------------------------


def _temp_name(target: Path) -> str:
    return f".{target.name}.{os.getpid()}.tmp"


def test_save_app_config_replaces_from_same_directory_temp_file(tmp_path, monkeypatch):
    target = tmp_path / "sim_control_config.json"
    config = AppConfig(save=SaveSettings(next_number=12), system_settings={"k": 1})
    real_replace = os.replace
    real_fsync = os.fsync
    replace_calls = []
    fsync_calls = []

    def recording_replace(source, destination):
        replace_calls.append((Path(source), Path(destination)))
        assert Path(source).exists()
        return real_replace(source, destination)

    def recording_fsync(fd):
        fsync_calls.append(fd)
        return real_fsync(fd)

    monkeypatch.setattr(config_store.os, "replace", recording_replace)
    monkeypatch.setattr(config_store.os, "fsync", recording_fsync)

    saved = save_app_config(config, target)

    assert saved == target
    assert config.config_path == str(target)
    # 真的碰上 Windows 短暂占用时会重试同一对路径，所以只要求每次都是“同目录临时文件 → 目标”。
    assert replace_calls
    assert set(replace_calls) == {(tmp_path / _temp_name(target), target)}
    assert len(fsync_calls) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sim_control_config.json"]
    # JSON 格式不变：两格缩进、保留中文。
    assert target.read_text(encoding="utf-8") == json.dumps(app_config_to_dict(config), indent=2, ensure_ascii=False)


def test_save_app_config_creates_missing_parent_directory(tmp_path):
    target = tmp_path / "new" / "dir" / "sim_control_config.json"

    save_app_config(AppConfig(), target)

    assert json.loads(target.read_text(encoding="utf-8"))["config_version"] == 25
    assert sorted(p.name for p in target.parent.iterdir()) == ["sim_control_config.json"]


def _write_old_config(target: Path) -> bytes:
    save_app_config(AppConfig(system="flm", red_laser_nm=647, selected_laser_nm=647), target)
    return target.read_bytes()


def test_save_failure_on_replace_keeps_old_file_and_removes_temp(tmp_path, monkeypatch):
    target = tmp_path / "sim_control_config.json"
    old_bytes = _write_old_config(target)

    def failing_replace(source, destination):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(config_store.os, "replace", failing_replace)

    with pytest.raises(OSError, match="simulated replace failure"):
        save_app_config(AppConfig(save=SaveSettings(next_number=50)), target)

    assert target.read_bytes() == old_bytes
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sim_control_config.json"]


def test_save_failure_during_json_dump_keeps_old_file_and_removes_temp(tmp_path, monkeypatch):
    target = tmp_path / "sim_control_config.json"
    old_bytes = _write_old_config(target)

    def failing_dump(payload, handle, **kwargs):
        handle.write('{"config_version": 25, "daq": {')
        raise RuntimeError("simulated dump failure")

    monkeypatch.setattr(config_store.json, "dump", failing_dump)

    with pytest.raises(RuntimeError, match="simulated dump failure"):
        save_app_config(AppConfig(), target)

    assert target.read_bytes() == old_bytes
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sim_control_config.json"]


def test_save_failure_during_fsync_keeps_old_file_and_removes_temp(tmp_path, monkeypatch):
    target = tmp_path / "sim_control_config.json"
    old_bytes = _write_old_config(target)

    def failing_fsync(fd):
        raise OSError("simulated fsync failure")

    monkeypatch.setattr(config_store.os, "fsync", failing_fsync)

    with pytest.raises(OSError, match="simulated fsync failure"):
        save_app_config(AppConfig(), target)

    assert target.read_bytes() == old_bytes
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sim_control_config.json"]


# ---------------------------------------------------------------------------
# 原子写：Windows 上 os.replace 碰上短暂占用时重试
# ---------------------------------------------------------------------------


def _replace_lock_error(source, destination, winerror: int) -> PermissionError:
    """构造 Windows 上 ``os.replace`` 碰上文件被占用时那种异常：带 winerror 和两个文件名（提示文字不影响测试）。"""
    error = PermissionError(errno.EACCES, "拒绝访问。", os.fspath(source), winerror, os.fspath(destination))
    # 非 Windows 平台的构造函数不设 winerror，补上后各平台的测试含义一致。
    error.winerror = winerror
    return error


@pytest.mark.parametrize("winerror", [5, 32])
def test_save_retries_transient_windows_lock_and_writes_config(tmp_path, monkeypatch, winerror):
    # 后台程序（杀毒软件等）短暂开着目标文件时是 WinError 5，开着临时文件时是 WinError 32；重试后应写成。
    target = tmp_path / "sim_control_config.json"
    _write_old_config(target)
    config = AppConfig(save=SaveSettings(folder="D:/数据/run", next_number=7), system_settings={"k": [1, 2]})
    real_replace = os.replace
    injected: list[str] = []
    pending = 2

    def flaky_replace(source, destination):
        nonlocal pending
        if Path(destination) != target:
            return real_replace(source, destination)
        if pending:
            pending -= 1
            injected.append(Path(destination).name)
            raise _replace_lock_error(source, destination, winerror)
        # 真的碰上占用时照常抛出、由被测代码接着重试；只数注入的次数，真实占用多出来的尝试不影响断言。
        return real_replace(source, destination)

    monkeypatch.setattr(config_store.os, "replace", flaky_replace)

    assert save_app_config(config, target) == target

    assert injected == ["sim_control_config.json"] * 2
    assert target.read_text(encoding="utf-8") == json.dumps(app_config_to_dict(config), indent=2, ensure_ascii=False)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sim_control_config.json"]


@pytest.mark.parametrize(
    ("winerror", "reason"),
    [
        (5, "仍被拒绝访问：可能另一个程序还开着这个文件，也可能是文件只读或文件夹不可写"),
        (32, "仍被占用：另一个程序还开着这个文件"),
    ],
    ids=["winerror5", "winerror32"],
)
def test_save_gives_up_on_persistent_windows_lock_and_names_retries_and_cause(
    tmp_path, monkeypatch, winerror, reason
):
    target = tmp_path / "sim_control_config.json"
    old_bytes = _write_old_config(target)
    attempts: list[str] = []
    sleeps: list[float] = []

    def locked_replace(source, destination):
        attempts.append(Path(destination).name)
        raise _replace_lock_error(source, destination, winerror)

    monkeypatch.setattr(config_store.os, "replace", locked_replace)
    # 只记下退避间隔、不真等：替换全被注入的占用拦住，不会碰上真实占用。
    monkeypatch.setattr(config_store.time, "sleep", sleeps.append)

    with pytest.raises(PermissionError) as caught:
        save_app_config(AppConfig(save=SaveSettings(next_number=50)), target)

    delays = config_store._REPLACE_RETRY_DELAYS_S
    assert delays == (0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.3)
    assert attempts == ["sim_control_config.json"] * (len(delays) + 1)
    assert sleeps == list(delays)
    assert f"已重试 10 次、等了约 1.0 s，{reason}" in str(caught.value)
    assert isinstance(caught.value.__cause__, PermissionError)
    assert target.read_bytes() == old_bytes
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sim_control_config.json"]


@pytest.mark.parametrize(
    "make_error",
    [
        pytest.param(lambda source, destination: PermissionError(errno.EACCES, "权限不足"), id="permission-without-winerror"),
        pytest.param(lambda source, destination: _replace_lock_error(source, destination, 33), id="other-winerror"),
        pytest.param(lambda source, destination: OSError(errno.ENOSPC, "磁盘已满"), id="disk-full"),
    ],
)
def test_save_fails_at_once_on_non_transient_replace_error(tmp_path, monkeypatch, make_error):
    # 只重试 WinError 5/32 的 PermissionError；没有 winerror 的权限错误（非 Windows 平台）、别的错误码和
    # 磁盘满都一次就失败，报错里不提“已重试”。
    target = tmp_path / "sim_control_config.json"
    old_bytes = _write_old_config(target)
    attempts: list[str] = []
    raised: list[OSError] = []
    sleeps: list[float] = []

    def failing_replace(source, destination):
        attempts.append(Path(destination).name)
        error = make_error(source, destination)
        raised.append(error)
        raise error

    monkeypatch.setattr(config_store.os, "replace", failing_replace)
    monkeypatch.setattr(config_store.time, "sleep", sleeps.append)

    with pytest.raises(OSError) as caught:
        save_app_config(AppConfig(), target)

    assert attempts == ["sim_control_config.json"]
    assert sleeps == []
    assert caught.value is raised[0]
    assert "已重试" not in str(caught.value)
    assert target.read_bytes() == old_bytes
    assert sorted(p.name for p in tmp_path.iterdir()) == ["sim_control_config.json"]


# ---------------------------------------------------------------------------
# 原子写：底层写入不解析链接。路径在拿锁时已固定成真实路径（``ConfigLock.path``），这里写的就是给定路径；
# 给定路径是符号链接（运行期间被移走并换成链接）时明确报错，不跟随、不替换
# ---------------------------------------------------------------------------


def _try_file_symlink(link: Path, real: Path) -> None:
    """建文件符号链接；本机没有权限（Windows 需要特权，WinError 1314）或不支持时跳过测试。"""
    try:
        os.symlink(real, link)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"建不了文件符号链接：{exc}")


def test_save_with_a_pinned_real_path_keeps_the_link_and_a_link_path_is_refused(tmp_path):
    # 启动流程先 realpath（拿锁时固定）再写：链接仍是链接，真实文件被更新；直接对链接路径写则报错。
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    real = real_dir / "real.json"
    old_bytes = _write_old_config(real)
    link_dir = tmp_path / "link_dir"
    link_dir.mkdir()
    link = link_dir / "link.json"
    _try_file_symlink(link, real)

    save_app_config(AppConfig(save=SaveSettings(next_number=77)), Path(os.path.realpath(link)))

    assert link.is_symlink(), "链接被替换成了普通文件，之后按链接路径启动会拿到另一把锁"
    assert load_app_config(real).save.next_number == 77
    assert sorted(p.name for p in real_dir.iterdir()) == ["real.json"]
    assert sorted(p.name for p in link_dir.iterdir()) == ["link.json"]

    updated_bytes = real.read_bytes()
    assert updated_bytes != old_bytes
    with pytest.raises(config_store.ConfigTargetLinkError):
        save_app_config(AppConfig(save=SaveSettings(next_number=99)), link)
    assert link.is_symlink()
    assert real.read_bytes() == updated_bytes
    assert sorted(p.name for p in real_dir.iterdir()) == ["real.json"]
    assert sorted(p.name for p in link_dir.iterdir()) == ["link.json"]


def _forbid_realpath(monkeypatch) -> None:
    def realpath_must_not_be_called(path, *args, **kwargs):
        raise AssertionError(f"底层写入不应再解析链接：os.path.realpath({path!r})")

    monkeypatch.setattr(config_store.os.path, "realpath", realpath_must_not_be_called)


def test_save_writes_the_given_path_and_never_calls_realpath(tmp_path, monkeypatch):
    # 新契约：save_app_config 不调用 realpath，写的就是给定路径（临时文件建在它的目录，替换到它本身）。
    target_dir = tmp_path / "pinned_dir"
    target_dir.mkdir()
    target = target_dir / "pinned.json"
    old_bytes = _write_old_config(target)
    real_replace = os.replace
    replace_calls = []

    def recording_replace(source, destination):
        replace_calls.append((Path(source), Path(destination)))
        return real_replace(source, destination)

    _forbid_realpath(monkeypatch)
    monkeypatch.setattr(config_store.os, "replace", recording_replace)

    returned = save_app_config(AppConfig(save=SaveSettings(next_number=88)), target)

    assert returned == target
    assert target.read_bytes() != old_bytes
    assert load_app_config(target).save.next_number == 88
    assert replace_calls == [(target_dir / _temp_name(target), target)]
    assert sorted(p.name for p in target_dir.iterdir()) == ["pinned.json"]


def test_save_to_a_link_path_raises_and_touches_nothing(tmp_path, monkeypatch):
    # 不依赖建符号链接的特权：islink 把“链接路径”判成链接、realpath 若被调用会指向另一个文件 B。
    # 持 A 的锁写 B 的场景：必须报 ConfigTargetLinkError，A 处不出现新文件，B 的字节不变，没有临时文件。
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    real = real_dir / "real.json"
    old_bytes = _write_old_config(real)
    link_dir = tmp_path / "link_dir"
    link_dir.mkdir()
    link = link_dir / "link.json"
    real_islink = os.path.islink

    def fake_islink(path):
        if os.path.normcase(os.fspath(path)) == os.path.normcase(os.fspath(link)):
            return True
        return real_islink(path)

    replace_calls = []
    _forbid_realpath(monkeypatch)
    monkeypatch.setattr(config_store.os.path, "islink", fake_islink)
    monkeypatch.setattr(config_store.os, "replace", lambda source, destination: replace_calls.append(destination))

    config = AppConfig(save=SaveSettings(next_number=55))
    with pytest.raises(config_store.ConfigTargetLinkError) as caught:
        save_app_config(config, link)

    assert isinstance(caught.value, OSError)
    message = str(caught.value)
    assert "符号链接" in message
    assert "拿锁时固定" in message
    assert "不跟随" in message
    assert "移动" in message
    assert str(link) in message
    assert real.read_bytes() == old_bytes
    assert not link.exists() and not os.path.lexists(link), "链接路径处出现了新文件"
    assert replace_calls == []
    assert sorted(p.name for p in real_dir.iterdir()) == ["real.json"]
    assert sorted(p.name for p in link_dir.iterdir()) == []


# ---------------------------------------------------------------------------
# 整数必须落在 32 位有符号范围内：QSpinBox.setValue 只收这个范围，超出时 PyQt 抛 OverflowError
# ---------------------------------------------------------------------------

INT32_MAX = 2**31 - 1
INT32_MIN = -(2**31)


@pytest.mark.parametrize(
    "section, field_name, value",
    [
        ("z_scan", "num_steps", 2**40),
        ("camera", "roi_width", 2**31),
        ("camera", "roi_height", float(2**40)),  # 整数值小数规范成 int 之后同样要在范围内
        ("timing", "sample_rate_hz", -(2**31) - 1),
        ("camera", "roi_x", 10**30),
    ],
)
def test_strict_rejects_integers_outside_32_bit_range(section, field_name, value):
    raw = valid_raw()
    raw[section][field_name] = value

    error = strict_error(raw)

    assert error.kind == "bad_fields"
    text = reasons_text(error)
    assert f"{section}.{field_name}" in text
    assert "32 位" in text


@pytest.mark.parametrize(
    "section, field_name, value",
    [
        ("z_scan", "num_steps", INT32_MAX),
        ("camera", "roi_width", INT32_MAX),
        ("camera", "roi_x", INT32_MIN),
        ("camera", "roi_height", float(INT32_MAX)),
    ],
)
def test_strict_accepts_integers_at_32_bit_limits(section, field_name, value):
    raw = valid_raw()
    raw[section][field_name] = value

    config = parse_v25_payload(raw)

    assert getattr(getattr(config, section), field_name) == int(value)
    assert type(getattr(getattr(config, section), field_name)) is int


def test_strict_does_not_apply_32_bit_range_to_float_fields():
    raw = valid_raw()
    raw["z_scan"]["step_um"] = 1e12  # float 字段只查有限，不受 32 位整数范围约束

    parse_v25_payload(raw)


def test_strict_rejects_save_start_number_outside_32_bit_range():
    raw = valid_raw()
    raw["save"]["start_number"] = 2**40

    error = strict_error(raw)

    assert "save.start_number" in reasons_text(error)
    assert "32 位" in reasons_text(error)


@pytest.mark.parametrize("value", [20261211143001, 2**40, 10**30])
def test_strict_accepts_save_next_number_beyond_32_bit(value):
    # “下一个号”不套 32 位范围：存图编号扫描认任意位数的开头数字（``[0-9]+_``），保存文件夹里有别的软件存的、
    # 文件名以 14 位时间戳开头的 TIFF 时，下一个号就变成时间戳 + 1，窗口随即把它写进本机配置。若下次启动
    # 严格读取拒绝这份程序自己写的配置，系统就起不来。它从不交给控件（起始号才进 QSpinBox，且先夹到 1–99999），
    # 所以对它做 32 位检查防不了任何溢出、只会误伤。
    raw = valid_raw()
    raw["save"]["next_number"] = value

    config = parse_v25_payload(raw)

    assert config.save.next_number == value


def test_strict_still_requires_save_next_number_to_be_a_positive_integer():
    for value in (0, -5, 1.5, "7", True):
        raw = valid_raw()
        raw["save"]["next_number"] = value

        error = strict_error(raw)

        assert "save.next_number" in reasons_text(error)


def test_check_raw_app_config_reports_every_out_of_range_integer():
    raw = valid_raw()
    raw["z_scan"]["num_steps"] = 2**40
    raw["camera"]["roi_width"] = 2**31

    problems = check_raw_app_config(raw)

    assert len([p for p in problems if "32 位" in p]) == 2
