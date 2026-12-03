"""启动前检查（``systems/startup.py``）各分支的回归测试。

作用：
    在临时目录里搭一个只含配置文件的“仓库”，逐条验证启动前检查的三类结论：
        - 拒绝：旧位置与新位置内容冲突、文件读不了（含开头带 BOM）、配置或 lastConfiguration 的
          SIM 段属于另一套系统（提示里先给另一套系统的入口）；拒绝时不写任何文件；
        - 确认：要新建默认配置、实际生效红光与本系统不符；
        - 动作：旧位置迁到新位置、内容相同的旧文件改名 ``.pre-split.bak``、FLM 接管落在微流控路径上的
          自己的配置、新建默认配置。

协作关系：
    上游：``unittest``、``tempfile``（``tests/conftest.py`` 把临时目录放到仓库内 ``.codex_tmp_pyc/``）。
    下游：``systems.startup``、``systems``（登记表）、``sim_control.config_store``。

维护要点：
    - 这里只用登记表和启动检查，不 import 任何系统专用代码（有边界测试钉住）。
    - “旧配置”用 v23 且不带 ``system`` 字段的 payload 表示，身份按红光推断（647 → flm）。
    - “照提示改完”的用例用 ``add_system_line`` 按弹窗原话手改文件，钉住照提示做一次就能走通。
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

    def add_system_line(self, relpath: Path, key: str, *, after: str = "{") -> None:
        """照弹窗原话手改：紧跟第一个以 ``after`` 结尾的行，加一行 ``"system": "<key>",``。"""
        path = self.root / relpath
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        index = next(i for i, line in enumerate(lines) if line.rstrip().endswith(after))
        lines.insert(index + 1, f'"system": "{key}",\n')
        path.write_text("".join(lines), encoding="utf-8")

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

        # 旧配置没写 system：说明身份是按红光推断的，用户才不会误以为文件写明了属于 FLM；
        # 它很可能就是本机的旧配置，所以还要给“写明 system 后照常迁移”这条路。
        refusal = self.assert_refused_without_writes(
            MICROFLUIDICS, "SIM-FLM", "start_flm.cmd", "按第四路红光 647 nm 推断"
        )
        self.assertIn("这份配置要是本机自己的", refusal)
        # 整行连逗号写出，照抄就是合法 JSON；新位置那份与它不同，改完再启动时要选定用哪一份。
        self.assertIn('在该文件开头的 { 后面加一行 "system": "microfluidics",（行末带逗号），再启动', refusal)
        self.assertIn("另一份不同的配置 systems/microfluidics/config/sim_control_config.json", refusal)

    def test_old_config_of_the_other_system_alone_is_moved_after_the_fix(self):
        self.write(OLD_CONFIG, legacy_payload(647))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertNotIn("新位置", refusal)

        self.add_system_line(OLD_CONFIG, "microfluidics")
        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_MOVE])
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 647 的确认")

    def test_old_config_of_the_other_system_equal_to_new_asks_to_fix_both(self):
        # modify/delete 后按 README 用备份覆盖了新位置：两份是同一份配置，只改旧的会撞上“内容不同”。
        self.write(MF_CONFIG, legacy_payload(647))
        self.write(OLD_CONFIG, legacy_payload(647))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertIn("新位置与它内容相同的 systems/microfluidics/config/sim_control_config.json 也同样修改", refusal)

        self.add_system_line(OLD_CONFIG, "microfluidics")
        self.add_system_line(MF_CONFIG, "microfluidics")
        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_RENAME])
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 647 的确认")

    def test_old_config_that_names_the_other_system_is_only_moved_aside(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(OLD_CONFIG, current_payload("flm", 647))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "SIM-FLM", "请先把该文件移走或改名")
        self.assertNotIn("推断", refusal)
        self.assertNotIn("本机自己的", refusal)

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

        self.assert_refused_without_writes(MICROFLUIDICS, "都有 lastConfiguration.json，但内容不同")


class LastConfigurationIdentityTests(StartupTestCase):
    def test_flm_refuses_last_configuration_from_microfluidics(self):
        # FLM 那台新克隆或重置后，仓库里自带的 lastConfiguration（638）会被拒绝一次。
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(FLM_CONFIG, current_payload("flm", 647))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))

        refusal = self.assert_refused_without_writes(FLM, "lastConfiguration.json", "SIM-Microfluidics", "638")
        self.assertIn("备份", refusal)
        self.assertIn("删除", refusal)
        # 身份是按红光推断的：配置文件也可能没写 system，点名是哪一份。
        self.assertIn('在该文件的 "sim_control": { 后面加一行 "system": "flm",（行末带逗号）', refusal)
        self.assertIn("配置文件 systems/flm/config/sim_control_config.json 如果也没写", refusal)

    def test_microfluidics_refuses_last_configuration_from_flm(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))

        refusal = self.assert_refused_without_writes(
            MICROFLUIDICS, "lastConfiguration.json", "SIM-FLM", "按第四路红光 647 nm 推断"
        )
        self.assertIn("红光下拉曾切到另一种波长", refusal)
        self.assertIn('加一行 "system": "microfluidics",', refusal)
        self.assertIn("配置文件 systems/microfluidics/config/sim_control_config.json 如果也没写", refusal)

    def test_flm_that_saved_638_names_the_config_it_will_take_over(self):
        # FLM 那台曾存过 638、正常改名跟随：它的配置还在微流控路径上，也被推断成微流控。
        # 弹窗要点名这一份，照着把两份都写明后，下次启动只剩红光确认。
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))

        refusal = self.assert_refused_without_writes(FLM, "按第四路红光 638 nm 推断")
        self.assertIn(
            "配置文件 systems/microfluidics/config/sim_control_config.json（SIM-FLM 第一次启动时从这里接管）如果也没写",
            refusal,
        )

        self.add_system_line(MF_CONFIG, "flm")
        self.add_system_line(LAST_CONFIGURATION, "flm", after='"sim_control": {')
        plan = plan_startup(FLM, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_COPY])
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 638 的确认")
        apply_startup_plan(plan)
        self.assertEqual(load_app_config(self.root / FLM_CONFIG).system, "flm")

    def test_config_checked_while_moving_from_the_old_location_is_not_mentioned(self):
        self.write(OLD_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertNotIn("如果也没写", refusal)

    def test_duplicate_old_last_configuration_is_moved_aside_first(self):
        # modify/delete 后按 README 用备份覆盖了新位置：只改新位置那份，下次会因两份不同再被拒绝。
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))
        old_last = self.write(OLD_LAST_CONFIGURATION, last_configuration(legacy_payload(647)))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertIn("先把旧位置那份内容相同的 control_wangbo/lastConfiguration.json 删除或改名", refusal)

        old_last.unlink()
        self.add_system_line(LAST_CONFIGURATION, "microfluidics", after='"sim_control": {')
        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual(plan.actions, ())
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 647 的确认")

    def test_refusal_of_last_configuration_points_to_the_other_entry_first(self):
        # FLM 那台把微流控路径还原成仓库版本后误点 start_mf.cmd：lastConfiguration 是 FLM 的。
        # 先提示换入口，免得用户照着“删除”做了，以微流控身份启动、退出时再把它写成微流控的。
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(FLM_CONFIG, current_payload("flm", 647))
        self.write(LAST_CONFIGURATION, last_configuration(current_payload("flm", 647)))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "lastConfiguration.json", "SIM-FLM")
        self.assertIn("start_flm.cmd", refusal)
        self.assertLess(refusal.index("start_flm.cmd"), refusal.index("删除"))
        # 文件写明了 system：不说“推断”，也不举“红光下拉切过”的例子；照提示要改值，而不是再加一行重复的键。
        self.assertIn("（第四路红光 647 nm）", refusal)
        self.assertNotIn("推断", refusal)
        self.assertNotIn("红光下拉", refusal)
        self.assertNotIn("如果也没写", refusal)
        self.assertIn('把该文件的 "sim_control" 段里的 "system" 改成 "microfluidics"', refusal)
        self.assertNotIn("加一行", refusal)

    def test_unregistered_system_in_last_configuration_gets_one_note_and_no_entry_hint(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(current_payload("lightsheet", 638)))

        refusal = self.assert_refused_without_writes(
            MICROFLUIDICS, 'system="lightsheet"（未登记的系统，第四路红光 638 nm）'
        )
        self.assertNotIn(".cmd", refusal)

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
        # 旧配置没有 system 字段：说明是按红光推断的，并提示要“加一行”，而不只是“改为”。
        self.assertIn("按第四路红光 647 nm 推断", refusal)
        self.assertIn('在该文件开头的 { 后面加一行 "system": "microfluidics",（行末带逗号）', refusal)

    def test_config_that_names_the_other_system_is_refused_without_inference_note(self):
        self.write(MF_CONFIG, current_payload("flm", 647))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "SIM-FLM", "start_flm.cmd")
        self.assertNotIn("推断", refusal)
        self.assertIn('把该文件顶层的 "system" 改成 "microfluidics"', refusal)
        self.assertNotIn("加一行", refusal)

    def test_blank_system_field_is_reported_and_fixed_in_place(self):
        # system 键在、值为空：按红光推断，但提示要“改值”，照“加一行”做会写出重复的键。
        payload = current_payload("microfluidics", 647)
        payload["system"] = ""
        self.write(MF_CONFIG, payload)

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "SIM-FLM", '文件里的 "system" 为空')
        self.assertIn('把该文件顶层的 "system" 改成 "microfluidics"', refusal)
        self.assertNotIn("加一行", refusal)

    def test_nan_system_is_an_unregistered_name_not_a_blank_one(self):
        # JSON 的 NaN 在 config_store 里变成合格式的 "nan"：按未登记的系统说，不能再说“为空、按红光推断”。
        payload = current_payload("microfluidics", 638)
        payload["system"] = float("nan")
        self.write(MF_CONFIG, payload)

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, 'system="nan"（未登记的系统）')
        self.assertNotIn("推断", refusal)
        self.assertIn('把该文件顶层的 "system" 改成 "microfluidics"', refusal)

    def test_unregistered_system_key_is_refused(self):
        self.write(MF_CONFIG, current_payload("lightsheet", 638))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "lightsheet", "未登记")
        self.assertNotIn("推断", refusal)
        self.assertNotIn(".cmd", refusal, "未登记的系统没有入口可提示")


class ByteOrderMarkTests(StartupTestCase):
    """主界面按 UTF-8（不带 BOM）读配置；带 BOM 的文件要在启动前拦下，免得主窗口一启动就报错退出。"""

    def write_with_bom(self, relpath: Path, payload: object) -> Path:
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=4), encoding="utf-8-sig")
        return path

    def test_config_with_bom_is_refused(self):
        self.write_with_bom(MF_CONFIG, legacy_payload(638))

        self.assert_refused_without_writes(
            MICROFLUIDICS, "systems/microfluidics/config/sim_control_config.json", "BOM", "UTF-8", "PowerShell"
        )

    def test_last_configuration_with_bom_is_refused(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write_with_bom(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))

        self.assert_refused_without_writes(MICROFLUIDICS, "lastConfiguration.json", "BOM")

    def test_main_window_config_loader_rejects_bom(self):
        # 钉住拒绝的理由：config_store 按 UTF-8 读配置，BOM 会报错。以后读取改成认 BOM 时，
        # 启动前检查也可以一起放宽（lastConfiguration.json 由主界面自己读，要另外确认）。
        path = self.write_with_bom(MF_CONFIG, legacy_payload(638))

        with self.assertRaises(json.JSONDecodeError):
            load_app_config(path)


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
