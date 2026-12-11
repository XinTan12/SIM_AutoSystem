"""微流控参数表里两个设备下拉框序号的 32 位范围（第二步 codex 第 2 轮第 3 条）。

作用：
    ``cmb_fastCamera`` / ``cmb_singleChip`` 的序号以前只限最小 -1、不设上限；``main.py`` 用
    ``setCurrentIndex(int)`` 回填，超过 32 位有符号整数时 PyQt 在参数转换处抛 ``OverflowError``：
    启动检查和 Load 预检放过，建窗或 Load 回填到一半才失败。现在上限是 2147483647，各条检查路径
    都在改动任何东西之前拒绝；合法的整数序号超出现有设备列表时照旧由控件回落到 -1，不抛错。

    - 参数表：拒绝 2147483648 和 2**40，错误里有字段名；接受 2147483647 和 -1；
    - 启动检查（``check_microfluidics_settings`` 经 ``plan_startup``）拒绝；
    - 迁移命令（旧参数文件里带这个值）整份拒绝，不写任何文件；
    - 主窗口 Load 一份带这个值的 v25 文件，整份拒绝、控件和配置都不动；
    - 参数表里交给 Qt 的整数项逐项有 32 位上限，只有交给 cv2 或 numpy、不交给 Qt 的项保持不限。

维护要点：
    - 窗口测试的环境和替身从 ``test_mf_load_save``、``test_main_window_hooks_integration`` 导入。
"""

from __future__ import annotations

import io
import json
import shutil
import tempfile
from pathlib import Path

import pytest

from sim_control.config_store import INT32_MAX, app_config_to_dict, save_app_config
from sim_control.models import AppConfig
from systems import MICROFLUIDICS, migrate_settings
from systems.microfluidics import app as microfluidics_app
from systems.microfluidics.settings_schema import MICROFLUIDICS_SETTINGS, parse_microfluidics_settings
from systems.startup import plan_startup
from tests.test_legacy_settings_v25 import legacy_config_raw, legacy_params_272017c

from .test_main_window_hooks_integration import app, harness, legacy_main  # noqa: F401  (fixtures)
from .test_mf_load_save import SentParameters, dialogs, parameters_ui, wait_idle  # noqa: F401  (fixtures)

COMBO_KEYS = ("cmb_fastCamera", "cmb_singleChip")
TOO_LARGE = (INT32_MAX + 1, 2**40)

# 参数表里允许不设上限的项：值不交给 Qt 的 int 参数，只走 Python 属性、信号里的 dict（不转 C int）、
# numpy 切片和 OpenCV。依据见 settings_schema.py 里各项 note 和 control_wangbo/main.py、sCMOSCameraThread.py：
#   functionROI_X/Y/width/height：main.py:641-644 赋给属性，main.py:1010-1013 放进 dict，经 pyqtSignal(dict)
#       （main.py:195）发给 sCMOS 线程，sCMOSCameraThread.py:200-203、210 只当 numpy 切片的边界；
#   spb_minLenth / spb_maxLenth / spb_sCMOS_minArea：只和 Python 数比较（sCMOSCameraThread.py:231、241）；
#   spb_threshold_Bi_sCMOS：cv2.threshold 的阈值（sCMOSCameraThread.py:220），不是 Qt；
#   spb_sCMOS_openTimes / closeTimes：cv2.morphologyEx 的 iterations（sCMOSCameraThread.py:225-226），不是 Qt。
UNBOUNDED_NOT_QT = {
    "spb_sCMOS_functionROI_X", "spb_sCMOS_functionROI_Y",
    "spb_sCMOS_functionROI_width", "spb_sCMOS_functionROI_height",
    "spb_minLenth", "spb_maxLenth", "spb_threshold_Bi_sCMOS",
    "spb_sCMOS_openTimes", "spb_sCMOS_closeTimes", "spb_sCMOS_minArea",
}


# ---------------------------------------------------------------------------
# 参数表
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", COMBO_KEYS)
@pytest.mark.parametrize("value", TOO_LARGE)
def test_combo_index_above_int32_is_rejected_with_the_key_name(key, value):
    values, errors = parse_microfluidics_settings({key: value})
    assert values == {}
    assert len(errors) == 1
    assert key in errors[0]


@pytest.mark.parametrize("key", COMBO_KEYS)
@pytest.mark.parametrize("value", [INT32_MAX, -1, 0, 37])
def test_combo_index_within_int32_is_accepted(key, value):
    values, errors = parse_microfluidics_settings({key: value})
    assert errors == []
    assert values[key] == value


@pytest.mark.parametrize("key", COMBO_KEYS)
def test_combo_index_integral_float_above_int32_is_rejected(key):
    """整数值小数先转 int 再比上限，2**31 写成 2147483648.0 也一样拒绝。"""
    values, errors = parse_microfluidics_settings({key: float(INT32_MAX + 1)})
    assert values == {}
    assert key in errors[0]


def test_combo_specs_cap_the_index_at_int32_and_the_note_says_where_it_comes_from():
    for key in COMBO_KEYS:
        spec = next(spec for spec in MICROFLUIDICS_SETTINGS if spec.key == key)
        assert (spec.minimum, spec.maximum) == (-1, INT32_MAX), key
        assert "32 位" in spec.note and "setCurrentIndex" in spec.note, key


def test_schema_int32_constant_matches_config_store():
    from systems.microfluidics import settings_schema

    assert settings_schema._INT32_MAX == INT32_MAX


def test_every_unbounded_item_is_known_not_to_reach_a_qt_int():
    """上限为 None 的项只能是登记过的“不交给 Qt”的那几项；新增不设上限的项会让这条失败，提醒逐项核对去向。"""
    for spec in MICROFLUIDICS_SETTINGS:
        if spec.maximum is None:
            assert spec.key in UNBOUNDED_NOT_QT, spec.key
            assert spec.widget is None, f"{spec.key} 有控件，必须有上限"


# ---------------------------------------------------------------------------
# 启动检查
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", COMBO_KEYS)
def test_startup_check_refuses_combo_index_above_int32(key):
    assert microfluidics_app.check_microfluidics_settings({key: INT32_MAX}) == []
    errors = microfluidics_app.check_microfluidics_settings({key: INT32_MAX + 1})
    assert len(errors) == 1 and key in errors[0]

    root = Path(tempfile.mkdtemp())
    try:
        path = MICROFLUIDICS.config_path_in(root)
        save_app_config(AppConfig(system="microfluidics", system_settings={key: INT32_MAX + 1}), path)
        plan = plan_startup(
            MICROFLUIDICS, repo_root=root, check_system_settings=microfluidics_app.check_microfluidics_settings
        )
        assert plan.refusal is not None and plan.config is None
        assert key in plan.refusal
    finally:
        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# 迁移命令
# ---------------------------------------------------------------------------


def _write_json(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


@pytest.mark.parametrize("key", COMBO_KEYS)
def test_migrate_refuses_combo_index_above_int32_and_writes_nothing(tmp_path, key):
    repo = tmp_path / "repo"
    config = _write_json(tmp_path / "b" / "config.json", legacy_config_raw(23))
    params = legacy_params_272017c()
    params[key] = INT32_MAX + 1
    last = _write_json(tmp_path / "b" / "last.json", params)

    out, err = io.StringIO(), io.StringIO()
    code = migrate_settings.main(
        ["--system", "microfluidics", "--config", str(config), "--last", str(last), "--write"],
        input_func=lambda prompt: pytest.fail(f"不该再提问：{prompt}"),
        out=out,
        err=err,
        repo_root=repo,
    )

    assert code == 2, err.getvalue()
    assert key in err.getvalue()
    assert not MICROFLUIDICS.config_path_in(repo).exists()


# ---------------------------------------------------------------------------
# 主窗口 Load
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("key", COMBO_KEYS)
def test_load_of_v25_file_with_combo_index_above_int32_is_rejected_whole(harness, dialogs, tmp_path, key):  # noqa: F811
    window = harness.build_window()
    sent = SentParameters(window)
    before_ui = parameters_ui(window)
    before_config = app_config_to_dict(window.sim_app_config)
    version = window._config_writer.latest_version
    config = AppConfig(system_settings={key: INT32_MAX + 1, "spb_minArea": 150})
    dialogs.paths.append(str(_write_json(tmp_path / "v25.json", app_config_to_dict(config))))

    window.btn_loadConfigureSettings_function()
    wait_idle(window)

    assert dialogs.levels() == ["warning"], dialogs.messages
    assert key in dialogs.texts()[0]
    assert parameters_ui(window) == before_ui
    assert app_config_to_dict(window.sim_app_config) == before_config
    assert sent.items == []
    assert window._config_writer.latest_version == version
    assert not window._config_writer.paused
