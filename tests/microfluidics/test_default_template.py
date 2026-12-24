"""微流控默认模板 ``systems/microfluidics/config/sim_control_config.default.json`` 的测试。

作用：
    微流控的本机配置不入库，启动检查在确认后用这份模板新建。这里钉住：
        - 模板通过严格读取（``system="microfluidics"``，加微流控入口传给启动检查的 51 项参数检查）；
        - ``config_version`` 是 25、``system`` 是 ``microfluidics``，文件没有 BOM；
        - ``system_settings`` 的键正好是参数表的 51 项（顺序照 ``MICROFLUIDICS_SETTINGS``），没有 SIM 相机
          界面值、保存路径、``sim_control`` 副本和已删除的 ``spb_sCMOS_displayGray_max``；值都是检查后原样的值；
        - ``save`` 是 ``SaveSettings()`` 的中性默认值（不带某次实验的目录和编号）；
        - 启动检查用模板新建的配置与模板内容相同；
        - 把模板里的形态学核尺寸改成 0，微流控入口的检查函数让启动检查拒绝，不写任何文件。

协作关系：
    上游：pytest（``tmp_path``）；``tests/microfluidics/__init__.py`` 设置 ``sys.path``。
    下游：模板文件、``sim_control.config_store``、``systems.startup``、``systems.microfluidics.app``
          （检查函数）、``systems.microfluidics.settings_schema``。

维护要点：
    - 不读本机配置 ``sim_control_config.json``：提交后的干净检出里没有它。
    - 模板由仓库外的一次性脚本生成（写法同 ``save_app_config``）；改模板内容时同步本测试。
"""

from __future__ import annotations

import codecs
import json
import shutil
from dataclasses import asdict
from pathlib import Path

from sim_control.config_store import (
    STRICT_TOP_LEVEL_KEYS,
    app_config_to_dict,
    load_app_config_strict,
)
from sim_control.models import SaveSettings
from systems import MICROFLUIDICS
from systems.microfluidics.app import check_microfluidics_settings
from systems.microfluidics.settings_schema import (
    MICROFLUIDICS_SETTINGS,
    SAVE_PATH_LEGACY_KEYS,
    SIM_CAMERA_LEGACY_KEYS,
    parse_microfluidics_settings,
)
from systems.startup import apply_startup_plan, plan_startup

PROJECT_ROOT = Path(__file__).resolve().parents[2]
TEMPLATE_PATH = PROJECT_ROOT / "systems" / "microfluidics" / "config" / "sim_control_config.default.json"


def template_raw() -> dict:
    return json.loads(TEMPLATE_PATH.read_text(encoding="utf-8"))


def snapshot(root: Path) -> dict[str, bytes | None]:
    """目录下所有文件和文件夹（文件夹记为 None）。"""
    return {
        path.relative_to(root).as_posix(): (path.read_bytes() if path.is_file() else None)
        for path in sorted(root.rglob("*"))
    }


def test_registry_points_at_this_template():
    assert MICROFLUIDICS.default_template_path_in(PROJECT_ROOT) == TEMPLATE_PATH


def test_template_passes_strict_read_with_the_microfluidics_check():
    config = load_app_config_strict(
        TEMPLATE_PATH, system="microfluidics", check_system_settings=check_microfluidics_settings
    )

    assert config.system == "microfluidics"
    assert config.config_version == 25
    assert config.red_laser_nm == 638


def test_template_is_v25_without_bom_and_has_every_top_level_key():
    data = TEMPLATE_PATH.read_bytes()
    assert not data.startswith(codecs.BOM_UTF8)
    raw = json.loads(data.decode("utf-8"))

    assert raw["config_version"] == 25
    assert raw["system"] == "microfluidics"
    assert set(raw) == set(STRICT_TOP_LEVEL_KEYS)
    # 内容就是 save_app_config 会写出的样子：读回再转成字典，一项不差（含值的类型）。
    config = load_app_config_strict(TEMPLATE_PATH, system="microfluidics")
    assert json.dumps(app_config_to_dict(config), sort_keys=True) == json.dumps(raw, sort_keys=True)


def test_template_system_settings_are_exactly_the_57_settings_in_table_order():
    settings = template_raw()["system_settings"]

    assert list(settings) == [spec.key for spec in MICROFLUIDICS_SETTINGS]
    assert len(settings) == 57
    for key in (*SIM_CAMERA_LEGACY_KEYS, *SAVE_PATH_LEGACY_KEYS, "sim_control", "spb_sCMOS_displayGray_max"):
        assert key not in settings
    # 值都是检查后原样的值（检查不改任何一项的值或类型）。
    parsed, errors = parse_microfluidics_settings(settings)
    assert errors == []
    assert [(key, type(value), value) for key, value in parsed.items()] == [
        (key, type(value), value) for key, value in settings.items()
    ]


def test_template_save_section_is_the_neutral_default():
    save = template_raw()["save"]

    assert save == asdict(SaveSettings())
    assert save == {"folder": "data/sim_9frames", "suffix": "", "start_number": 1, "next_number": 1}


def test_startup_creates_the_microfluidics_config_from_this_template(tmp_path):
    template = MICROFLUIDICS.default_template_path_in(tmp_path)
    template.parent.mkdir(parents=True)
    shutil.copyfile(TEMPLATE_PATH, template)

    plan = plan_startup(MICROFLUIDICS, repo_root=tmp_path, check_system_settings=check_microfluidics_settings)
    assert plan.needs_create
    assert plan.create_from_template == template
    created = apply_startup_plan(plan, check_system_settings=check_microfluidics_settings)

    config_path = MICROFLUIDICS.config_path_in(tmp_path)
    assert created.config_path == str(config_path)
    assert json.loads(config_path.read_text(encoding="utf-8")) == template_raw()


def test_kernel_size_zero_is_refused_by_the_startup_check_without_writing(tmp_path):
    raw = template_raw()
    raw["system_settings"]["spb_sCMOS_morphologyKernel_size"] = 0
    config_path = MICROFLUIDICS.config_path_in(tmp_path)
    config_path.parent.mkdir(parents=True)
    config_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
    before = snapshot(tmp_path)

    plan = plan_startup(MICROFLUIDICS, repo_root=tmp_path, check_system_settings=check_microfluidics_settings)

    assert plan.refusal is not None
    assert "system_settings" in plan.refusal
    assert "spb_sCMOS_morphologyKernel_size" in plan.refusal
    assert plan.config is None and not plan.needs_create and plan.confirmations == ()
    assert snapshot(tmp_path) == before
