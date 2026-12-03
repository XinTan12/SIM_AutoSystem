"""启动前检查（``systems/startup.py``）各分支的回归测试。

作用：
    在临时目录里搭一个只含配置文件的“仓库”，逐条验证启动前检查的三类结论：
        - 拒绝：旧位置与新位置内容冲突、文件读不了、配置或 lastConfiguration 的 SIM 段属于另一套系统；
          拒绝时不写任何文件；
        - 确认：要新建默认配置、实际生效红光与本系统不符；
        - 动作：旧位置迁到新位置、内容相同的旧文件改名 ``.pre-split.bak``、FLM 接管落在微流控路径上的
          自己的配置、新建默认配置。

协作关系：
    上游：``unittest``、``tempfile``（``tests/conftest.py`` 把临时目录放到仓库内 ``.codex_tmp_pyc/``）。
    下游：``systems.startup``、``systems``（登记表）、``sim_control.config_store``。

维护要点：
    - 这里只用登记表和启动检查，不 import 任何系统专用代码（有边界测试钉住）。
    - “旧配置”用 v23 且不带 ``system`` 字段的 payload 表示，身份按红光推断（647 → flm）。
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from sim_control.config_store import app_config_to_dict, load_app_config
from sim_control.models import AppConfig
from systems import FLM, MICROFLUIDICS
from systems.startup import (
    ACTION_COPY,
    ACTION_CREATE_DEFAULT,
    ACTION_MOVE,
    ACTION_RENAME,
    apply_startup_plan,
    plan_startup,
)

MF_CONFIG = Path("systems/microfluidics/config/sim_control_config.json")
FLM_CONFIG = Path("systems/flm/config/sim_control_config.json")
LAST_CONFIGURATION = Path("systems/microfluidics/control_wangbo/lastConfiguration.json")
OLD_CONFIG = Path("config/sim_control_config.json")
OLD_LAST_CONFIGURATION = Path("control_wangbo/lastConfiguration.json")


def legacy_payload(red_laser_nm: int) -> dict:
    """拆分前（schema v23）的配置：没有 ``system`` 字段，身份只能按红光推断。"""
    payload = app_config_to_dict(AppConfig(red_laser_nm=red_laser_nm))
    payload.pop("system", None)
    payload["config_version"] = 23
    return payload


def current_payload(system: str, red_laser_nm: int) -> dict:
    """新版（带 ``system`` 字段）的配置。"""
    return app_config_to_dict(AppConfig(system=system, red_laser_nm=red_laser_nm))


def last_configuration(sim_payload: dict | None) -> dict:
    """主界面的 lastConfiguration.json：界面参数加可选的 ``sim_control`` 段。"""
    settings: dict = {"spb_threshold_Bi": 12, "sim_save_folder": "D:/data"}
    if sim_payload is not None:
        settings["sim_control"] = sim_payload
    return settings


class StartupTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, relpath: Path, payload: object, *, indent: int = 4) -> Path:
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        text = payload if isinstance(payload, str) else json.dumps(payload, indent=indent)
        path.write_text(text, encoding="utf-8")
        return path

    def snapshot(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def assert_refused_without_writes(self, system, *needles: str) -> str:
        before = self.snapshot()
        plan = plan_startup(system, repo_root=self.root)
        self.assertIsNotNone(plan.refusal, "应拒绝启动")
        self.assertEqual(plan.actions, ())
        self.assertEqual(plan.confirmations, ())
        for needle in needles:
            self.assertIn(needle, plan.refusal)
        with self.assertRaises(ValueError):
            apply_startup_plan(plan)
        self.assertEqual(self.snapshot(), before, "拒绝启动时不能写任何文件")
        return plan.refusal


class CleanStartTests(StartupTestCase):
    def test_clean_microfluidics_start_needs_nothing(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual(plan.actions, ())
        self.assertEqual(plan.confirmations, ())
        self.assertEqual(plan.config_path, self.root / MF_CONFIG)

    def test_clean_flm_start_needs_nothing(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(FLM_CONFIG, current_payload("flm", 647))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))

        plan = plan_startup(FLM, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual(plan.actions, ())
        self.assertEqual(plan.confirmations, ())
        self.assertEqual(plan.config_path, self.root / FLM_CONFIG)

    def test_last_configuration_without_sim_section_is_not_checked(self):
        self.write(FLM_CONFIG, current_payload("flm", 647))
        self.write(LAST_CONFIGURATION, last_configuration(None))

        plan = plan_startup(FLM, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual(plan.confirmations, ())


class OldConfigLocationTests(StartupTestCase):
    def test_old_config_alone_is_moved_to_the_new_location(self):
        old = self.write(OLD_CONFIG, legacy_payload(638))
        old_bytes = old.read_bytes()

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_MOVE])
        self.assertEqual(plan.confirmations, ())

        notices = apply_startup_plan(plan)

        self.assertFalse(old.exists())
        self.assertEqual((self.root / MF_CONFIG).read_bytes(), old_bytes)
        self.assertEqual(len(notices), 1)
        self.assertIn("config/sim_control_config.json", notices[0])

    def test_old_config_equal_to_new_is_renamed_to_backup(self):
        new = self.write(MF_CONFIG, legacy_payload(638))
        # 缩进不同、JSON 相等，也算内容相同。
        old = self.write(OLD_CONFIG, legacy_payload(638), indent=2)
        new_bytes = new.read_bytes()

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_RENAME])

        apply_startup_plan(plan)

        self.assertFalse(old.exists())
        self.assertTrue((self.root / "config" / "sim_control_config.json.pre-split.bak").exists())
        self.assertEqual(new.read_bytes(), new_bytes)

    def test_backup_never_overwrites_an_existing_backup(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(OLD_CONFIG, legacy_payload(638))
        earlier_backup = self.write(Path("config/sim_control_config.json.pre-split.bak"), "earlier")

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        apply_startup_plan(plan)

        self.assertEqual(earlier_backup.read_text(encoding="utf-8"), "earlier")
        self.assertTrue((self.root / "config" / "sim_control_config.json.pre-split.1.bak").exists())

    def test_old_config_different_from_new_is_refused(self):
        self.write(MF_CONFIG, legacy_payload(638))
        changed = legacy_payload(638)
        changed["selected_laser_nm"] = 561
        self.write(OLD_CONFIG, changed)

        self.assert_refused_without_writes(
            MICROFLUIDICS, "config/sim_control_config.json", "systems/microfluidics/config/sim_control_config.json"
        )

    def test_old_config_of_the_other_system_is_refused(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(OLD_CONFIG, legacy_payload(647))

        self.assert_refused_without_writes(MICROFLUIDICS, "SIM-FLM", "start_flm.cmd")

    def test_unreadable_old_config_is_refused(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(OLD_CONFIG, "{not json")

        self.assert_refused_without_writes(MICROFLUIDICS, "config/sim_control_config.json")

    def test_flm_moves_its_old_config_left_by_a_running_gui(self):
        # FLM 那台更新时 GUI 开着，旧进程退出时把 647 配置写回了旧位置。
        self.write(MF_CONFIG, legacy_payload(638))
        old = self.write(OLD_CONFIG, legacy_payload(647))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))

        plan = plan_startup(FLM, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_MOVE])
        self.assertEqual(plan.confirmations, ())

        apply_startup_plan(plan)

        self.assertFalse(old.exists())
        self.assertEqual(load_app_config(self.root / FLM_CONFIG).system, "flm")


class OldLastConfigurationTests(StartupTestCase):
    def test_old_last_configuration_alone_is_moved(self):
        self.write(MF_CONFIG, legacy_payload(638))
        old_last = self.write(OLD_LAST_CONFIGURATION, last_configuration(legacy_payload(638)))
        old_bytes = old_last.read_bytes()

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_MOVE])

        apply_startup_plan(plan)

        self.assertFalse(old_last.exists())
        self.assertEqual((self.root / LAST_CONFIGURATION).read_bytes(), old_bytes)

    def test_identity_of_the_old_last_configuration_is_checked_before_moving(self):
        # 新位置还没有 lastConfiguration.json 时，要按旧文件判断身份。
        self.write(FLM_CONFIG, current_payload("flm", 647))
        self.write(OLD_LAST_CONFIGURATION, last_configuration(legacy_payload(638)))

        self.assert_refused_without_writes(FLM, "control_wangbo/lastConfiguration.json", "SIM-Microfluidics")

    def test_old_last_configuration_equal_to_new_is_renamed(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))
        old_last = self.write(OLD_LAST_CONFIGURATION, last_configuration(legacy_payload(638)))

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_RENAME])
        apply_startup_plan(plan)

        self.assertFalse(old_last.exists())
        self.assertTrue((self.root / "control_wangbo" / "lastConfiguration.json.pre-split.bak").exists())

    def test_old_last_configuration_different_from_new_is_refused(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))
        changed = last_configuration(legacy_payload(638))
        changed["spb_threshold_Bi"] = 99
        self.write(OLD_LAST_CONFIGURATION, changed)

        self.assert_refused_without_writes(MICROFLUIDICS, "lastConfiguration.json")


class LastConfigurationIdentityTests(StartupTestCase):
    def test_flm_refuses_last_configuration_from_microfluidics(self):
        # FLM 那台新克隆或重置后，仓库里自带的 lastConfiguration（638）会被拒绝一次。
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(FLM_CONFIG, current_payload("flm", 647))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))

        refusal = self.assert_refused_without_writes(FLM, "lastConfiguration.json", "SIM-Microfluidics", "638")
        self.assertIn("备份", refusal)
        self.assertIn("删除", refusal)

    def test_microfluidics_refuses_last_configuration_from_flm(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))

        self.assert_refused_without_writes(MICROFLUIDICS, "lastConfiguration.json", "SIM-FLM", "647")

    def test_unreadable_last_configuration_is_refused(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, "[1, 2")

        self.assert_refused_without_writes(MICROFLUIDICS, "lastConfiguration.json")


class MissingConfigTests(StartupTestCase):
    def test_flm_takes_over_its_config_from_the_microfluidics_path(self):
        # FLM 那台 git stash pop 后，它自己的 647 配置落在了微流控路径上。
        mf_config = self.write(MF_CONFIG, legacy_payload(647))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))
        mf_bytes = mf_config.read_bytes()

        plan = plan_startup(FLM, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_COPY])
        self.assertEqual(plan.confirmations, ())

        notices = apply_startup_plan(plan)

        self.assertEqual((self.root / FLM_CONFIG).read_bytes(), mf_bytes)
        self.assertEqual(mf_config.read_bytes(), mf_bytes, "来源文件保持不动")
        self.assertIn("git checkout -- systems/microfluidics/config/sim_control_config.json", notices[0])

    def test_flm_without_own_config_asks_before_creating_a_default_one(self):
        self.write(MF_CONFIG, legacy_payload(638))

        plan = plan_startup(FLM, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_CREATE_DEFAULT])
        self.assertEqual(len(plan.confirmations), 1)
        self.assertIn("默认配置", plan.confirmations[0])
        self.assertFalse((self.root / FLM_CONFIG).exists(), "检查本身不写盘")

        apply_startup_plan(plan)

        created = load_app_config(self.root / FLM_CONFIG)
        self.assertEqual(created.system, "flm")
        self.assertEqual(created.red_laser_nm, 647)

    def test_unreadable_config_of_the_other_system_blocks_takeover(self):
        self.write(MF_CONFIG, "{broken")

        self.assert_refused_without_writes(FLM, "systems/microfluidics/config/sim_control_config.json")


class ConfigIdentityTests(StartupTestCase):
    def test_config_of_the_other_system_is_refused(self):
        # 在 FLM 那台误用微流控入口：微流控路径上是 FLM 的配置。
        self.write(MF_CONFIG, legacy_payload(647))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "SIM-FLM", "start_flm.cmd")
        self.assertIn('"system"', refusal)

    def test_unregistered_system_key_is_refused(self):
        self.write(MF_CONFIG, current_payload("lightsheet", 638))

        self.assert_refused_without_writes(MICROFLUIDICS, "lightsheet", "未登记")


class RedLaserConfirmationTests(StartupTestCase):
    def test_effective_red_laser_of_last_configuration_must_match_or_be_confirmed(self):
        # 微流控那台有人把红光下拉切到 647 并保存：身份仍是微流控，但实际生效红光不符。
        self.write(MF_CONFIG, current_payload("microfluidics", 638))
        self.write(LAST_CONFIGURATION, last_configuration(current_payload("microfluidics", 647)))

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual(plan.actions, ())
        self.assertEqual(len(plan.confirmations), 1)
        self.assertIn("647", plan.confirmations[0])
        self.assertIn("638", plan.confirmations[0])
        self.assertIn("lastConfiguration.json", plan.confirmations[0])

    def test_red_laser_of_config_is_used_when_last_configuration_has_no_sim_section(self):
        self.write(FLM_CONFIG, current_payload("flm", 638))
        self.write(LAST_CONFIGURATION, last_configuration(None))

        plan = plan_startup(FLM, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual(len(plan.confirmations), 1)
        self.assertIn("systems/flm/config/sim_control_config.json", plan.confirmations[0])


class ApplyTests(StartupTestCase):
    def test_apply_never_overwrites_a_file_that_appeared_after_planning(self):
        old = self.write(OLD_CONFIG, legacy_payload(638))
        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.write(MF_CONFIG, "appeared later")

        with self.assertRaises(FileExistsError):
            apply_startup_plan(plan)

        self.assertTrue(old.exists())
        self.assertEqual((self.root / MF_CONFIG).read_text(encoding="utf-8"), "appeared later")


if __name__ == "__main__":
    unittest.main()
