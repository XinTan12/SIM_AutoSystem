"""迁移命令 ``systems/migrate_settings.py`` 的测试（方案第二步第 7 项）。

作用：
    用临时目录里的“旧配置备份 + 旧 lastConfiguration 备份”跑 ``main``，核对：
    1. 旧版实际生效的 SIM 设置：照 ``merge_sim_candidate`` 合并，副本里没有的字段取默认值（``objective_id`` 的
       例子）；``--prefer config`` 改用配置文件里的值；差异表列出两边的值和采用哪一边；
    2. 拒绝：BOM、坏 JSON、文件不存在、两个参数放反、``sim_control`` 副本是 v27、身份不符（含按红光推断）、
       目标就是备份本身、目标已存在而没加 ``--overwrite``、结果过不了严格读取、锁被占用、预览之后目标被改动；
    3. 确认：lastConfiguration 没有 SIM 段时问一次，答 n 退出码 1、答 y 继续、``--last-from-this-machine`` 不问；
    4. FLM 只导入保存路径、列出被忽略的微流控键；微流控导入 ``system_settings`` 和保存路径；
    5. 只预览不建任何文件或目录，也不改两份备份；``--write`` 写出的文件能通过严格读取；
    6. 仓库里受跟踪的 production 示例（v23）加按 272017c 格式构造的 lastConfiguration，迁移结果通过严格读取；
    7. 导入迁移命令不会带进 PyQt5、主窗口或 ``control_wangbo``。

协作关系：
    下游：``systems.migrate_settings``、``sim_control.legacy_settings``、``sim_control.config_store``、
          ``sim_control.config_lock``、``systems.microfluidics.settings_schema``。样例 JSON（272017c 版参数文件、
          v25 / 旧版配置）取自 ``tests/test_legacy_settings_v25.py``。

维护要点：
    - 放在 ``tests/microfluidics/``：要用微流控参数表（只用全名 ``systems.microfluidics.settings_schema`` 导入）。
    - 每个用例用自己的 ``tmp_path``：``acquire_config_lock`` 同一进程对同一路径第二次拿锁也被拒，路径不同才互不影响。
    - 测试不调用 git；production 示例是受跟踪的文件，提交之后仍在原处。
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from sim_control import config_lock
from sim_control.config_store import StrictConfigError, app_config_to_dict, load_app_config_strict
from sim_control.models import AppConfig, ReconstructionConfig
from systems import SYSTEMS
from systems import migrate_settings
from systems.microfluidics.settings_schema import parse_microfluidics_settings
from tests.microfluidics import REPO_ROOT as PROJECT_ROOT
from tests.test_legacy_settings_v25 import (
    LEGACY_FOLDER,
    LEGACY_NEXT_NUMBER,
    LEGACY_START_NUMBER,
    LEGACY_SUFFIX,
    legacy_config_raw,
    legacy_params_272017c,
    microfluidics_keys_272017c,
    v25_raw,
)


PRODUCTION_EXAMPLE = PROJECT_ROOT / "systems" / "microfluidics" / "config" / "sim_control_config.production.example.json"


# ---------------------------------------------------------------------------
# 样例与运行辅助
# ---------------------------------------------------------------------------


class Answers:
    """替代 ``input``：按顺序给答案并记下每次的提示；答案用完还被问就让测试失败。

    ``hook`` 在每次被问时先执行（用来在“预览之后、确认之前”改动目标文件）。
    """

    def __init__(self, *answers: str, hook=None) -> None:
        self.answers = list(answers)
        self.prompts: list[str] = []
        self.hook = hook

    def __call__(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.hook is not None:
            self.hook()
        if not self.answers:
            raise AssertionError(f"不该再提问：{prompt}")
        return self.answers.pop(0)


@dataclass
class Outcome:
    code: int
    out: str
    err: str
    ask: Answers


def write_json(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def target_of(repo: Path, system: str = "microfluidics") -> Path:
    return SYSTEMS[system].config_path_in(repo)


def run(
    repo: Path,
    config: Path,
    last: Path,
    *extra: str,
    system: str = "microfluidics",
    answers: Answers | tuple[str, ...] = (),
) -> Outcome:
    ask = answers if isinstance(answers, Answers) else Answers(*answers)
    out, err = io.StringIO(), io.StringIO()
    code = migrate_settings.main(
        ["--system", system, "--config", str(config), "--last", str(last), *extra],
        input_func=ask,
        out=out,
        err=err,
        repo_root=repo,
    )
    return Outcome(code, out.getvalue(), err.getvalue(), ask)


def adopted_text(out: str, path: str) -> str:
    """差异表里 ``path`` 那一行“采用”后面的文字（一行一个字段）。"""
    line = next(line for line in out.splitlines() if line.strip().startswith(path) and "采用" in line)
    return line.split("采用", 1)[1]


def check_microfluidics_settings(raw: dict) -> list[str]:
    return parse_microfluidics_settings(raw)[1]


def read_target(repo: Path, system: str = "microfluidics") -> dict:
    return json.loads(target_of(repo, system).read_text(encoding="utf-8"))


def mf_config_v23() -> dict:
    """拆分前的仓库配置：旧版（v23）、配置里写 ``sil_100x``，红光 638。"""
    return legacy_config_raw(23, reconstruction=ReconstructionConfig(objective_id="sil_100x"))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """仓库根：故意不建，只预览时不应出现任何文件或目录。"""
    return tmp_path / "repo"


@pytest.fixture
def backups(tmp_path: Path) -> tuple[Path, Path]:
    """（旧配置备份, 旧 lastConfiguration 备份）：微流控 v23 配置 + 272017c 版参数文件。"""
    folder = tmp_path / "backup"
    config = write_json(folder / "sim_control_config.json", mf_config_v23())
    last = write_json(folder / "lastConfiguration.json", legacy_params_272017c())
    return config, last


# ---------------------------------------------------------------------------
# 旧版实际生效的值、差异表、--prefer
# ---------------------------------------------------------------------------


def test_default_merge_takes_defaults_for_fields_missing_in_the_copy(repo, backups) -> None:
    config, last = backups
    outcome = run(repo, config, last)
    assert outcome.code == 0, outcome.err
    # 配置写 sil_100x，副本（v19）里没有 objective_id：旧版启动合并后实际生效的是默认值 oil_100x
    assert "reconstruction.objective_id" in outcome.out
    assert "sil_100x" in outcome.out and "oil_100x" in outcome.out
    assert "oil_100x" in adopted_text(outcome.out, "reconstruction.objective_id")


def test_written_result_uses_the_effective_value_and_prefer_config_overrides_it(tmp_path, backups) -> None:
    config, last = backups
    repo_default = tmp_path / "repo_default"
    assert run(repo_default, config, last, "--write", answers=("y",)).code == 0
    assert read_target(repo_default)["reconstruction"]["objective_id"] == "oil_100x"

    repo_prefer = tmp_path / "repo_prefer"
    outcome = run(repo_prefer, config, last, "--prefer", "config", "--write", answers=("y",))
    assert outcome.code == 0, outcome.err
    assert read_target(repo_prefer)["reconstruction"]["objective_id"] == "sil_100x"


def test_diff_table_lists_both_values_and_the_adopted_side(repo, backups, tmp_path) -> None:
    config, last = backups
    default = run(repo, config, last)
    assert "副本" in default.out and "配置文件" in default.out
    prefer = run(tmp_path / "other", config, last, "--prefer", "config")
    assert "sil_100x" in adopted_text(prefer.out, "reconstruction.objective_id")


def test_default_merge_matches_merge_sim_candidate_for_the_merged_sections(repo, backups, tmp_path) -> None:
    """合并的那几段取副本，其余（backend、led_power、save、system_settings）取配置本身。"""
    config, last = backups
    config_payload = json.loads(config.read_text(encoding="utf-8"))
    config_payload["backend"]["slm_sdk_path"] = "D:/keep/this/sdk"
    write_json(config, config_payload)
    run(repo, config, last, "--write", answers=("y",))
    saved = read_target(repo)
    last_sim = legacy_params_272017c()["sim_control"]
    assert saved["backend"]["slm_sdk_path"] == "D:/keep/this/sdk"
    assert saved["timing"]["edge_pulse_us"] == last_sim["timing"]["edge_pulse_us"]
    assert saved["selected_running_order"] == ""
    assert saved["system"] == "microfluidics"
    assert saved["config_version"] == 25
    assert "config_path" not in saved


# ---------------------------------------------------------------------------
# 微流控、FLM 的导入内容
# ---------------------------------------------------------------------------


def test_microfluidics_imports_system_settings_and_save_path(repo, backups) -> None:
    config, last = backups
    outcome = run(repo, config, last, "--write", answers=("y",))
    assert outcome.code == 0, outcome.err
    saved = read_target(repo)
    assert set(saved["system_settings"]) == set(microfluidics_keys_272017c())
    assert saved["system_settings"]["spb_captureROI_X"] == 50
    assert saved["save"] == {
        "folder": LEGACY_FOLDER,
        "suffix": LEGACY_SUFFIX,  # 旧键名 sim_save_prefix
        "start_number": LEGACY_START_NUMBER,
        "next_number": LEGACY_NEXT_NUMBER,
    }
    # 5 项 SIM 相机界面值是 camera 段的镜像，不单独导入；已删除的灰度上限列为被忽略的键
    assert "spb_sCMOS_pixelWidth" not in saved["system_settings"]
    assert "spb_sCMOS_exposureTime" in outcome.out
    assert "spb_sCMOS_displayGray_max" in outcome.out


def test_microfluidics_keeps_config_system_settings_when_last_has_none(repo, tmp_path) -> None:
    saved_settings = {"spb_captureROI_X": 77}
    config = write_json(
        tmp_path / "b" / "config.json", v25_raw(system_settings=copy.deepcopy(saved_settings))
    )
    params = {"sim_save_folder": LEGACY_FOLDER, "sim_save_start_number": 3}
    last = write_json(tmp_path / "b" / "last.json", params)
    outcome = run(repo, config, last, "--last-from-this-machine", "--write", answers=("y",))
    assert outcome.code == 0, outcome.err
    saved = read_target(repo)
    assert saved["system_settings"] == saved_settings
    assert saved["save"]["folder"] == LEGACY_FOLDER and saved["save"]["start_number"] == 3


def test_flm_imports_only_the_save_path_and_lists_ignored_microfluidics_keys(repo, tmp_path) -> None:
    config = write_json(
        tmp_path / "b" / "config.json", v25_raw(system="flm", red_laser_nm=647, system_settings={"keep": 1})
    )
    params = legacy_params_272017c()
    params.pop("sim_control")  # 没有 SIM 段：身份未知，要靠 --last-from-this-machine
    last = write_json(tmp_path / "b" / "last.json", params)
    outcome = run(repo, config, last, "--last-from-this-machine", "--write", system="flm", answers=("y",))
    assert outcome.code == 0, outcome.err
    saved = read_target(repo, "flm")
    assert saved["system"] == "flm"
    assert saved["system_settings"] == {"keep": 1}
    assert saved["save"]["folder"] == LEGACY_FOLDER
    assert "spb_captureROI_X" in outcome.out  # 被忽略的微流控键
    assert not target_of(repo, "microfluidics").exists()


# ---------------------------------------------------------------------------
# 读文件、识别、放反
# ---------------------------------------------------------------------------


def test_bom_file_is_refused_and_named(repo, backups, tmp_path) -> None:
    config, last = backups
    bom = tmp_path / "bom.json"
    bom.write_bytes(b"\xef\xbb\xbf" + config.read_bytes())
    outcome = run(repo, bom, last)
    assert outcome.code == 2
    assert "BOM" in outcome.err and "--config" in outcome.err and str(bom) in outcome.err
    outcome = run(repo, config, bom)
    assert outcome.code == 2 and "--last" in outcome.err


def test_broken_json_and_missing_file_are_refused(repo, backups, tmp_path) -> None:
    config, last = backups
    broken = tmp_path / "broken.json"
    broken.write_text("{ not json", encoding="utf-8")
    outcome = run(repo, config, broken)
    assert outcome.code == 2 and "JSON" in outcome.err and str(broken) in outcome.err
    missing = tmp_path / "nope.json"
    outcome = run(repo, missing, last)
    assert outcome.code == 2 and "找不到" in outcome.err and str(missing) in outcome.err
    assert not target_of(repo).exists()


def test_unrelated_json_is_refused(repo, backups, tmp_path) -> None:
    config, _ = backups
    other = write_json(tmp_path / "other.json", {"config_version": 23})
    outcome = run(repo, config, other)
    assert outcome.code == 2 and "--last" in outcome.err


def test_swapped_arguments_get_their_own_message(repo, backups) -> None:
    config, last = backups
    outcome = run(repo, last, config)
    assert outcome.code == 2
    assert "放反" in outcome.err
    assert not target_of(repo).exists()


def test_config_must_be_a_config_and_last_must_be_params(repo, backups, tmp_path) -> None:
    config, last = backups
    outcome = run(repo, last, last)
    assert outcome.code == 2 and "--config" in outcome.err
    outcome = run(repo, config, config)
    assert outcome.code == 2 and "--last" in outcome.err


@pytest.mark.parametrize("which", ["config", "last"])
def test_sim_copy_or_config_newer_than_v25_is_refused(repo, backups, which) -> None:
    config, last = backups
    if which == "last":
        payload = json.loads(last.read_text(encoding="utf-8"))
        payload["sim_control"]["config_version"] = 27
        write_json(last, payload)
    else:
        payload = json.loads(config.read_text(encoding="utf-8"))
        payload["config_version"] = 27
        write_json(config, payload)
    outcome = run(repo, config, last)
    assert outcome.code == 2
    assert "v27" in outcome.err
    assert not target_of(repo).exists()


# ---------------------------------------------------------------------------
# 身份
# ---------------------------------------------------------------------------


def test_config_of_another_system_is_refused(repo, tmp_path, backups) -> None:
    _, last = backups
    config = write_json(tmp_path / "flm.json", v25_raw(system="flm", red_laser_nm=647))
    outcome = run(repo, config, last)
    assert outcome.code == 2
    assert "flm" in outcome.err and "microfluidics" in outcome.err and "--config" in outcome.err
    # 文件里写明了 system：只请核对备份，不教改法。
    assert "副本" not in outcome.err


def test_legacy_config_inferred_as_another_system_is_refused(repo, tmp_path, backups) -> None:
    _, last = backups
    config = write_json(tmp_path / "red647.json", legacy_config_raw(23, red_laser_nm=647))
    outcome = run(repo, config, last)
    assert outcome.code == 2
    assert "推断" in outcome.err and "flm" in outcome.err


def test_last_sim_copy_of_another_system_is_refused(repo, backups) -> None:
    config, last = backups
    payload = json.loads(last.read_text(encoding="utf-8"))
    payload["sim_control"]["red_laser_nm"] = 647  # 副本没有 system：按红光推断成 flm
    write_json(last, payload)
    outcome = run(repo, config, last)
    assert outcome.code == 2
    assert "--last" in outcome.err and "flm" in outcome.err and "推断" in outcome.err
    assert not target_of(repo).exists()


def test_inferred_config_refusal_says_how_to_mark_a_copy_and_the_marked_copy_migrates(
    repo, tmp_path, backups
) -> None:
    """这台机器存过另一种红光时，没写 system 的备份会被推断错：提示写明在副本里加哪一行，照做后的副本能迁移。"""
    _, last = backups
    raw = legacy_config_raw(23, red_laser_nm=647)
    config = write_json(tmp_path / "red647.json", raw)
    outcome = run(repo, config, last)
    assert outcome.code == 2
    assert "副本" in outcome.err and '"system": "microfluidics",' in outcome.err and "647 nm" in outcome.err
    marked = write_json(tmp_path / "red647_marked.json", {"system": "microfluidics", **raw})
    outcome = run(repo, marked, last)
    assert outcome.code == 0, outcome.err
    preview = run(repo, marked, last, "--prefer", "config")
    assert preview.code == 0 and "638 nm" in preview.out
    refused = run(repo, marked, last, "--prefer", "config", "--write", answers=("y",))
    assert refused.code == 2 and "638 nm" in refused.err and "647 nm" in refused.err
    assert not target_of(repo).exists()


def test_inferred_last_copy_refusal_says_how_to_mark_the_sim_section(repo, backups) -> None:
    config, last = backups
    payload = json.loads(last.read_text(encoding="utf-8"))
    payload["sim_control"]["red_laser_nm"] = 647
    write_json(last, payload)
    outcome = run(repo, config, last)
    assert outcome.code == 2
    assert '"sim_control": {' in outcome.err and '"system": "microfluidics",' in outcome.err
    payload["sim_control"] = {"system": "microfluidics", **payload["sim_control"]}
    write_json(last, payload)
    outcome = run(repo, config, last)
    assert outcome.code == 0, outcome.err


def last_without_sim_section(tmp_path: Path) -> Path:
    params = legacy_params_272017c()
    params.pop("sim_control")
    return write_json(tmp_path / "b" / "last_no_sim.json", params)


def test_last_without_sim_section_asks_once_and_no_stops_with_code_1(repo, backups, tmp_path) -> None:
    config, _ = backups
    last = last_without_sim_section(tmp_path)
    ask = Answers("n")
    outcome = run(repo, config, last, answers=ask)
    assert outcome.code == 1
    assert len(ask.prompts) == 1 and "这台机器" in ask.prompts[0]
    assert not target_of(repo).exists()


def test_last_without_sim_section_continues_on_y_and_flag_skips_the_question(repo, backups, tmp_path) -> None:
    config, _ = backups
    last = last_without_sim_section(tmp_path)
    ask = Answers("y")
    outcome = run(repo, config, last, answers=ask)
    assert outcome.code == 0, outcome.err
    assert len(ask.prompts) == 1
    skipped = Answers()
    outcome = run(repo, config, last, "--last-from-this-machine", answers=skipped)
    assert outcome.code == 0, outcome.err
    assert skipped.prompts == []


def test_end_of_input_counts_as_no(repo, backups, tmp_path) -> None:
    config, _ = backups
    last = last_without_sim_section(tmp_path)

    def eof(prompt: str) -> str:
        raise EOFError

    out, err = io.StringIO(), io.StringIO()
    code = migrate_settings.main(
        ["--system", "microfluidics", "--config", str(config), "--last", str(last)],
        input_func=eof,
        out=out,
        err=err,
        repo_root=repo,
    )
    assert code == 1


# ---------------------------------------------------------------------------
# 结果的严格读取
# ---------------------------------------------------------------------------


def test_microfluidics_parameter_out_of_range_in_last_is_refused_with_the_field(repo, backups) -> None:
    config, last = backups
    payload = json.loads(last.read_text(encoding="utf-8"))
    payload["spb_sCMOS_morphologyKernel_size"] = 0
    assert parse_microfluidics_settings(payload)[1], "样例应当过不了微流控参数检查"
    write_json(last, payload)
    outcome = run(repo, config, last, "--write", answers=("y",))
    assert outcome.code == 2
    assert "spb_sCMOS_morphologyKernel_size" in outcome.err
    assert not target_of(repo).exists()


def test_result_that_fails_strict_read_is_refused_and_lists_the_fields(repo, backups, monkeypatch) -> None:
    config, last = backups

    def reject(raw, *, system=None, check_system_settings=None):
        raise StrictConfigError("bad_fields", ["camera.exposure_us 必须是整数，实际是字符串 'abc'"])

    monkeypatch.setattr(migrate_settings, "parse_v25_payload", reject)
    outcome = run(repo, config, last, "--write", answers=("y",))
    assert outcome.code == 2
    assert "camera.exposure_us" in outcome.err
    assert not repo.exists()


# ---------------------------------------------------------------------------
# 目标
# ---------------------------------------------------------------------------


def test_target_that_is_a_backup_itself_is_refused(repo, backups) -> None:
    _, last = backups
    target = write_json(target_of(repo), mf_config_v23())
    before = digest(target)
    outcome = run(repo, target, last, "--overwrite", "--write", answers=("y",))
    assert outcome.code == 2
    assert "同一个文件" in outcome.err
    assert digest(target) == before


def test_existing_target_is_only_previewed_without_overwrite(repo, backups) -> None:
    config, last = backups
    target = write_json(target_of(repo), mf_config_v23())
    before = digest(target)
    outcome = run(repo, config, last)
    assert outcome.code == 0, outcome.err
    assert "--overwrite" in outcome.out
    assert "config_version" in outcome.out  # 目标与新结果的差异
    assert digest(target) == before
    # 想写但没加 --overwrite：拒绝，目标不动，也不问
    ask = Answers()
    outcome = run(repo, config, last, "--write", answers=ask)
    assert outcome.code == 2 and "--overwrite" in outcome.err
    assert ask.prompts == []
    assert digest(target) == before


def test_overwrite_replaces_an_existing_target(repo, backups) -> None:
    config, last = backups
    target = write_json(target_of(repo), mf_config_v23())
    outcome = run(repo, config, last, "--overwrite", "--write", answers=("y",))
    assert outcome.code == 0, outcome.err
    assert read_target(repo)["config_version"] == 25


def test_unreadable_target_is_replaced_as_a_whole_and_says_so(repo, backups) -> None:
    config, last = backups
    target = target_of(repo)
    target.parent.mkdir(parents=True)
    target.write_text("{ broken", encoding="utf-8")
    outcome = run(repo, config, last, "--overwrite")
    assert outcome.code == 0, outcome.err
    assert "读不了" in outcome.out and "整份替换" in outcome.out


def test_target_changed_after_preview_aborts_without_writing(repo, backups) -> None:
    config, last = backups
    target = write_json(target_of(repo), mf_config_v23())
    changed = b'{"changed": "after preview"}'

    def modify() -> None:
        target.write_bytes(changed)

    ask = Answers("y", hook=modify)
    outcome = run(repo, config, last, "--overwrite", "--write", answers=ask)
    assert outcome.code == 2
    assert "重新运行" in outcome.err
    assert target.read_bytes() == changed


def test_target_created_after_preview_aborts_without_writing(repo, backups) -> None:
    config, last = backups
    target = target_of(repo)
    created = b'{"created": "after preview"}'

    def create() -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(created)

    outcome = run(repo, config, last, "--write", answers=Answers("y", hook=create))
    assert outcome.code == 2
    assert target.read_bytes() == created


def test_declining_the_write_confirmation_exits_with_1(repo, backups) -> None:
    config, last = backups
    ask = Answers("n")
    outcome = run(repo, config, last, "--write", answers=ask)
    assert outcome.code == 1
    assert len(ask.prompts) == 1 and str(target_of(repo)) in ask.prompts[0]
    assert not target_of(repo).exists()


def test_confirmation_ignores_a_leading_bom(repo, backups) -> None:
    """Windows PowerShell 5.1 经管道送给 Python 的文字开头带 BOM：``"y" | python ...`` 读到的是 ``"\\ufeffy"``。"""
    config, last = backups
    outcome = run(repo, config, last, "--write", answers=("﻿y",))
    assert outcome.code == 0, outcome.err
    assert target_of(repo).exists()


# ---------------------------------------------------------------------------
# 只预览、不改备份
# ---------------------------------------------------------------------------


def test_preview_creates_no_files_or_directories_and_leaves_backups_alone(repo, backups) -> None:
    config, last = backups
    before = (digest(config), digest(last))
    outcome = run(repo, config, last)
    assert outcome.code == 0, outcome.err
    assert not repo.exists()
    assert (digest(config), digest(last)) == before
    assert "预览" in outcome.out and "--write" in outcome.out


def test_preview_does_not_create_the_config_directory_in_an_existing_repo(repo, backups) -> None:
    config, last = backups
    repo.mkdir()
    outcome = run(repo, config, last)
    assert outcome.code == 0, outcome.err
    assert list(repo.rglob("*")) == []


def test_write_leaves_backups_alone_and_no_temporary_file(repo, backups) -> None:
    config, last = backups
    before = (digest(config), digest(last))
    outcome = run(repo, config, last, "--write", answers=("y",))
    assert outcome.code == 0, outcome.err
    assert (digest(config), digest(last)) == before
    assert [path.name for path in target_of(repo).parent.iterdir()] == [target_of(repo).name]


# ---------------------------------------------------------------------------
# 锁
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="配置锁只在 Windows 上互斥")
def test_held_lock_refuses_the_write(repo, backups) -> None:
    config, last = backups
    held = config_lock.acquire_config_lock(target_of(repo))
    try:
        ask = Answers()
        outcome = run(repo, config, last, "--write", answers=ask)
    finally:
        held.release()
    assert outcome.code == 2
    assert "关掉" in outcome.err
    assert ask.prompts == []
    assert not repo.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="配置锁只在 Windows 上互斥")
def test_lock_is_released_after_the_write(repo, backups) -> None:
    config, last = backups
    assert run(repo, config, last, "--write", answers=("y",)).code == 0
    again = config_lock.acquire_config_lock(target_of(repo))
    again.release()


@pytest.mark.skipif(sys.platform != "win32", reason="配置锁只在 Windows 上互斥")
def test_lock_is_released_when_the_user_declines(repo, backups) -> None:
    config, last = backups
    assert run(repo, config, last, "--write", answers=("n",)).code == 1
    again = config_lock.acquire_config_lock(target_of(repo))
    again.release()


# ---------------------------------------------------------------------------
# 写入后的内容
# ---------------------------------------------------------------------------


def test_written_file_passes_strict_read_and_matches_the_preview_result(repo, backups) -> None:
    config, last = backups
    outcome = run(repo, config, last, "--write", answers=("y",))
    assert outcome.code == 0, outcome.err
    target = target_of(repo)
    assert str(target) in outcome.out
    loaded = load_app_config_strict(
        target, system="microfluidics", check_system_settings=check_microfluidics_settings
    )
    assert loaded.system == "microfluidics" and loaded.config_version == 25
    assert json.loads(json.dumps(app_config_to_dict(loaded))) == read_target(repo)


def test_readback_mismatch_is_refused_and_says_the_file_cannot_be_trusted(repo, backups, monkeypatch) -> None:
    config, last = backups
    real_load = migrate_settings.load_app_config_strict

    def altered(path, **kwargs):
        loaded = real_load(path, **kwargs)
        loaded.selected_laser_nm = 405 if loaded.selected_laser_nm != 405 else 488
        return loaded

    monkeypatch.setattr(migrate_settings, "load_app_config_strict", altered)
    outcome = run(repo, config, last, "--write", answers=("y",))
    assert outcome.code == 2
    assert "不一致" in outcome.err and "不可信" in outcome.err
    assert "没有写入任何文件" not in outcome.err


def test_flm_written_file_passes_strict_read(repo, tmp_path) -> None:
    config = write_json(tmp_path / "b" / "config.json", legacy_config_raw(23, red_laser_nm=647))
    last = write_json(tmp_path / "b" / "last.json", {"sim_save_folder": LEGACY_FOLDER})
    outcome = run(repo, config, last, "--last-from-this-machine", "--write", system="flm", answers=("y",))
    assert outcome.code == 0, outcome.err
    loaded = load_app_config_strict(target_of(repo, "flm"), system="flm")
    assert loaded.system == "flm" and loaded.red_laser_nm == 647
    assert loaded.save.folder == LEGACY_FOLDER


def test_production_example_with_a_272017c_last_configuration_migrates(repo, tmp_path) -> None:
    assert PRODUCTION_EXAMPLE.is_file()
    last = write_json(tmp_path / "b" / "lastConfiguration.json", legacy_params_272017c())
    before = digest(PRODUCTION_EXAMPLE)
    preview = run(repo, PRODUCTION_EXAMPLE, last)
    assert preview.code == 0, preview.err
    assert not repo.exists()
    outcome = run(repo, PRODUCTION_EXAMPLE, last, "--write", answers=("y",))
    assert outcome.code == 0, outcome.err
    loaded = load_app_config_strict(
        target_of(repo), system="microfluidics", check_system_settings=check_microfluidics_settings
    )
    assert loaded.save.folder == LEGACY_FOLDER
    assert digest(PRODUCTION_EXAMPLE) == before


# ---------------------------------------------------------------------------
# 参数、依赖
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--system", "microfluidics"],
        ["--system", "nope", "--config", "a", "--last", "b"],
        ["--system", "flm", "--config", "a", "--last", "b", "--prefer", "last"],
    ],
)
def test_bad_arguments_exit_with_2(argv, repo) -> None:
    out, err = io.StringIO(), io.StringIO()
    code = migrate_settings.main(argv, input_func=Answers(), out=out, err=err, repo_root=repo)
    assert code == 2
    assert err.getvalue()
    assert not repo.exists()


def test_importing_the_command_does_not_pull_in_qt_or_the_main_window() -> None:
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(PROJECT_ROOT)!r})\n"
        "import systems.migrate_settings\n"
        "bad = sorted(name for name in sys.modules if name.split('.')[0] in "
        "('PyQt5', 'control_wangbo', 'cv2', 'nidaqmx') or name in "
        "('systems.launcher', 'systems.microfluidics.app', 'systems.flm.app'))\n"
        "print(bad)\n"
        "raise SystemExit(1 if bad else 0)\n"
    )
    completed = subprocess.run(
        [sys.executable, "-I", "-c", script], capture_output=True, text=True, encoding="utf-8"
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
