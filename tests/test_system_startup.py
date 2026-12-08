"""启动前检查（``systems/startup.py``）各分支的回归测试。

作用：
    在临时目录里搭一个只含配置文件的“仓库”，逐条验证启动前检查的三类结论：
        - 拒绝：旧位置与新位置内容冲突、文件读不了（含开头带 BOM）、配置或 lastConfiguration 的
          SIM 段属于另一套系统（提示里先给另一套系统的入口）；拒绝时不写任何文件；
        - 确认：要新建默认配置、实际生效红光与本系统不符；
        - 动作：旧位置迁到新位置、内容相同的旧文件改名 ``.pre-split.bak``、接管另一套系统路径上属于
          本系统的配置（多是 FLM 接管落在微流控路径上的自己的配置）、新建默认配置。

协作关系：
    上游：``unittest``、``tempfile``（``tests/conftest.py`` 把临时目录放到仓库内 ``.codex_tmp_pyc/``）。
    下游：``systems.startup``、``systems``（登记表）、``sim_control.config_store``。

维护要点：
    - 这里只用登记表和启动检查，不 import 任何系统专用代码（有边界测试钉住）。
    - “旧配置”用 v23 且不带 ``system`` 字段的 payload 表示，身份按红光推断（647 → flm）。
    - “照提示改完”的用例用 ``follow_fix_list`` 照弹窗清单逐项手改文件（要加的那一行从弹窗里原样抄；
      清单说某份开头带 BOM 时先去掉 BOM），钉住照清单改一遍后，下一次启动不会再因推断的身份被拒，
      清单里也不多不少（不列的文件由之后的启动读到它时在那一步处理）。
"""

from __future__ import annotations

import json
import re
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

# 弹窗清单里的一项：“- 路径（可选括注）：改法”；做法说明那几行不以 .json 路径开头，不会被当成清单项。
FIX_ITEM = re.compile(r"^- (?P<path>[\w./-]+\.json)(?:（[^）]*）)?：(?P<action>.+)$", re.MULTILINE)
ADD_LINE_HEADER = "要加的这一行（照抄整行，末尾的逗号也要）：\n"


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


def with_z_scan_enabled(payload: dict, value: object) -> dict:
    """把 SIM 配置的 ``z_scan.enabled`` 设成 ``value``，返回同一个 dict。

    造“值相等、只有类型不同”的一对时，两份都显式设（``True`` 与 ``1.0``），不依赖默认值。
    """
    payload["z_scan"]["enabled"] = value
    return payload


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

    def insert_line(self, relpath: Path, line: str, *, after: str) -> None:
        """紧跟第一个以 ``after`` 结尾的行插入 ``line``，像用户在记事本里手改那样。"""
        path = self.root / relpath
        lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
        index = next(i for i, text in enumerate(lines) if text.rstrip().endswith(after))
        lines.insert(index + 1, line + "\n")
        path.write_text("".join(lines), encoding="utf-8")

    def set_system_value(self, relpath: Path, key: str, *, in_sim_section: bool) -> None:
        path = self.root / relpath
        payload = json.loads(path.read_text(encoding="utf-8"))
        (payload["sim_control"] if in_sim_section else payload)["system"] = key
        path.write_text(json.dumps(payload, indent=4), encoding="utf-8")

    def follow_fix_list(self, refusal: str) -> list[str]:
        """照弹窗清单逐项手改文件，要加的那一行原样抄自弹窗；返回改过的文件（按清单顺序）。"""
        line = refusal.split(ADD_LINE_HEADER, 1)[1].split("\n", 1)[0] if ADD_LINE_HEADER in refusal else None
        edited: list[str] = []
        previous = ""
        for item in FIX_ITEM.finditer(refusal):
            action = previous if item["action"].startswith("同样修改") else item["action"]
            previous = action
            relpath = Path(item["path"])
            if "BOM" in item["action"]:
                # 弹窗说这份开头带 BOM：像记事本“另存为”选“UTF-8”那样去掉 BOM，再同样修改。
                path = self.root / relpath
                path.write_text(path.read_text(encoding="utf-8-sig"), encoding="utf-8")
            changed = re.fullmatch(r'把(顶层| "sim_control" 段里)的 "system" 改成 "([^"]+)"', action)
            if action in ("在开头的 { 后面加一行", '在 "sim_control": { 后面加一行'):
                self.assertIsNotNone(line, "清单要加一行，弹窗却没写出那一行")
                self.insert_line(relpath, line, after="{" if "开头" in action else '"sim_control": {')
            elif changed:
                self.set_system_value(relpath, changed[2], in_sim_section=changed[1] != "顶层")
            else:
                self.fail(f"看不懂的清单项：{item.group(0)}")
            edited.append(item["path"])
        self.assertTrue(edited, "弹窗里没有清单")
        return edited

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

    def test_old_config_differing_only_in_value_types_is_refused(self):
        # 新位置那份只把一个布尔值手改成 1.0：Python 里 True == 1.0，只用 == 比会当成内容相同，第 1 步会打算把
        # 旧位置那份改名备查。值的类型不同就算内容不同，要用户选定用哪一份。
        self.write(OLD_CONFIG, with_z_scan_enabled(legacy_payload(638), True))
        self.write(MF_CONFIG, with_z_scan_enabled(legacy_payload(638), 1.0))

        self.assert_refused_without_writes(MICROFLUIDICS, "都有配置，但内容不同")

    def test_old_config_of_the_other_system_is_refused(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(OLD_CONFIG, legacy_payload(647))

        # 旧配置没写 system：说明身份是按红光推断的，用户才不会误以为文件写明了属于 FLM；
        # 它很可能就是本机的旧配置，所以还要给“写明 system 后照常迁移”这条路。
        refusal = self.assert_refused_without_writes(
            MICROFLUIDICS, "SIM-FLM", "start_flm.cmd", "按第四路红光 647 nm 推断"
        )
        self.assertIn("这份配置也是本机自己的", refusal)
        self.assertIn("- config/sim_control_config.json：在开头的 { 后面加一行", refusal)
        # 要加的那一行单独成行，后面不跟说明，照抄就是合法 JSON（旧版把全角括注紧贴在逗号后）。
        self.assertIn(ADD_LINE_HEADER + '    "system": "microfluidics",', refusal)
        self.assertNotIn('",（', refusal)
        # 新位置那份与它不同：不列进清单，改完再启动时要选定用哪一份。
        self.assertNotIn("- systems/microfluidics/config/sim_control_config.json", refusal)
        self.assertIn("另一份不同的配置 systems/microfluidics/config/sim_control_config.json", refusal)

    def test_old_config_of_the_other_system_alone_is_moved_after_the_fix(self):
        self.write(OLD_CONFIG, legacy_payload(647))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertNotIn("新位置", refusal)

        self.assertEqual(self.follow_fix_list(refusal), [OLD_CONFIG.as_posix()])
        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_MOVE])
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 647 的确认")

    def test_old_config_of_the_other_system_equal_to_new_asks_to_fix_both(self):
        # modify/delete 后按 README 用备份覆盖了新位置：两份是同一份配置，只改旧的会撞上“内容不同”。
        self.write(MF_CONFIG, legacy_payload(647))
        self.write(OLD_CONFIG, legacy_payload(647))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertIn("- systems/microfluidics/config/sim_control_config.json（与上一份内容相同）：同样修改", refusal)

        self.assertEqual(self.follow_fix_list(refusal), [OLD_CONFIG.as_posix(), MF_CONFIG.as_posix()])
        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_RENAME])
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 647 的确认")

    def test_old_config_with_blank_system_is_changed_in_both_copies(self):
        # 旧配置 system 为空、新位置有相同的一份：两份都“改值”，改完仍相同，启动时旧的那份改名备查。
        payload = current_payload("microfluidics", 647)
        payload["system"] = ""
        self.write(OLD_CONFIG, payload)
        self.write(MF_CONFIG, payload)

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, '文件里的 "system" 为空')
        self.assertIn('- config/sim_control_config.json：把顶层的 "system" 改成 "microfluidics"', refusal)
        self.assertNotIn(ADD_LINE_HEADER, refusal)
        self.assertEqual(self.follow_fix_list(refusal), [OLD_CONFIG.as_posix(), MF_CONFIG.as_posix()])

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_RENAME])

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

    def test_old_last_configuration_differing_only_in_value_types_is_refused(self):
        # 只把整数 12 手改成 12.0：值的类型不同，同样算内容不同。
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))
        changed = last_configuration(legacy_payload(638))
        changed["spb_threshold_Bi"] = 12.0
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
        self.assertIn('- systems/microfluidics/control_wangbo/lastConfiguration.json：在 "sim_control": { 后面加一行', refusal)
        self.assertIn(ADD_LINE_HEADER + '    "system": "flm",', refusal)
        # FLM 自己的配置写明了 flm，不用改，不列进清单。
        self.assertNotIn("systems/flm/config", refusal)

    def test_microfluidics_refuses_last_configuration_from_flm(self):
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))

        refusal = self.assert_refused_without_writes(
            MICROFLUIDICS, "lastConfiguration.json", "SIM-FLM", "按第四路红光 647 nm 推断"
        )
        self.assertIn("红光下拉曾切到另一种波长", refusal)
        # 配置按红光 638 推断就是微流控，不用改；lastConfiguration.json 是微流控自己的，不提醒“仓库自带”。
        self.assertEqual(self.follow_fix_list(refusal), [LAST_CONFIGURATION.as_posix()])
        self.assertNotIn("新克隆", refusal)

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 647 的确认")

    def test_microfluidics_that_saved_647_fixes_config_and_last_configuration_together(self):
        # 微流控那台曾存过 647、正常改名跟随：配置和 lastConfiguration 都被推断成 FLM，一张清单列全。
        self.write(MF_CONFIG, legacy_payload(647))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertEqual(self.follow_fix_list(refusal), [LAST_CONFIGURATION.as_posix(), MF_CONFIG.as_posix()])

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual(plan.actions, ())
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 647 的确认")

    def test_flm_that_saved_638_names_the_config_it_will_take_over(self):
        # FLM 那台曾存过 638、正常改名跟随：它的配置还在微流控路径上，也被推断成微流控。
        # 清单要点名这一份，照着把两份都写明后，下次启动只剩红光确认。
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))

        refusal = self.assert_refused_without_writes(FLM, "按第四路红光 638 nm 推断")
        self.assertIn(
            "- systems/microfluidics/config/sim_control_config.json（SIM-FLM 第一次启动时从这里接管）：在开头的 {",
            refusal,
        )
        self.assertEqual(self.follow_fix_list(refusal), [LAST_CONFIGURATION.as_posix(), MF_CONFIG.as_posix()])
        plan = plan_startup(FLM, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_COPY])
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 638 的确认")
        apply_startup_plan(plan)
        self.assertEqual(load_app_config(self.root / FLM_CONFIG).system, "flm")

    def test_flm_does_not_list_a_config_that_names_microfluidics(self):
        # 微流控路径上的配置写明了 microfluidics：不是 FLM 的，不能列成“从这里接管”。
        self.write(MF_CONFIG, current_payload("microfluidics", 638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))

        refusal = self.assert_refused_without_writes(FLM, "按第四路红光 638 nm 推断")
        self.assertNotIn("接管", refusal)
        self.assertEqual(self.follow_fix_list(refusal), [LAST_CONFIGURATION.as_posix()])

        plan = plan_startup(FLM, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_CREATE_DEFAULT])
        self.assertEqual(len(plan.confirmations), 2, "新建默认配置和红光 638 各问一次")

    def test_flm_is_warned_that_a_fresh_clone_ships_microfluidics_settings(self):
        # FLM 借用微流控目录下的 lastConfiguration.json：新克隆时那是仓库自带的微流控设置，不该照第三种做法改。
        warning = ("新克隆或重置过", "仓库自带的 SIM-Microfluidics 设置", "前两种做法")
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))
        inferred = self.assert_refused_without_writes(FLM, "按第四路红光 638 nm 推断", *warning)
        # 提醒放在第三种做法里、清单之前，先读到提醒再看要改哪些文件。
        self.assertLess(inferred.index("新克隆"), inferred.index("第三种做法要改的文件"))

        # 仓库里的那份以后要是写明了 microfluidics，照第三种做法改值同样会用上微流控的设置。
        self.write(LAST_CONFIGURATION, last_configuration(current_payload("microfluidics", 638)))
        self.assert_refused_without_writes(FLM, "（第四路红光 638 nm）", *warning)

    def test_flm_is_not_warned_about_an_old_location_file(self):
        # 旧位置的 lastConfiguration.json 这一版已不入库，不会是仓库自带的；删除它 git 里也不会显示。
        self.write(FLM_CONFIG, current_payload("flm", 647))
        self.write(OLD_LAST_CONFIGURATION, last_configuration(legacy_payload(638)))

        refusal = self.assert_refused_without_writes(FLM, "control_wangbo/lastConfiguration.json", "推断")
        self.assertNotIn("新克隆", refusal)
        self.assertNotIn("git 里显示为删除", refusal)
        self.assertEqual(self.follow_fix_list(refusal), [OLD_LAST_CONFIGURATION.as_posix()])

        plan = plan_startup(FLM, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_MOVE])

    def test_flm_is_not_warned_when_last_configuration_names_an_unregistered_system(self):
        # 写明的是未登记的系统，就不是仓库自带的微流控设置；再提醒“仓库自带”就和首句自相矛盾。
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(current_payload("lightsheet", 638)))

        refusal = self.assert_refused_without_writes(FLM, 'system="lightsheet"（未登记的系统，第四路红光 638 nm）')
        self.assertNotIn("新克隆", refusal)
        self.assertNotIn("仓库自带", refusal)
        # 第一种做法写明用备份覆盖哪个文件。
        self.assertIn(
            "1. 用这台机器自己的 lastConfiguration.json 备份覆盖 "
            "systems/microfluidics/control_wangbo/lastConfiguration.json；",
            refusal,
        )

    def test_blank_system_in_last_configuration_is_changed_in_place(self):
        # SIM 段里 system 键在、值为空：清单要“改值”，照“加一行”做会写出重复的键。
        sim = current_payload("microfluidics", 647)
        sim["system"] = ""
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(sim))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, '文件里的 "system" 为空')
        self.assertIn('lastConfiguration.json：把 "sim_control" 段里的 "system" 改成 "microfluidics"', refusal)
        self.assertNotIn(ADD_LINE_HEADER, refusal)
        self.assertEqual(self.follow_fix_list(refusal), [LAST_CONFIGURATION.as_posix()])
        self.assertIsNone(plan_startup(MICROFLUIDICS, repo_root=self.root).refusal)

    def test_flm_does_not_list_a_config_it_will_take_over_anyway(self):
        # 微流控路径上的配置按红光 647 推断就是 FLM 的，第 4 步会接管它，不用改。
        self.write(MF_CONFIG, legacy_payload(647))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(638)))

        refusal = self.assert_refused_without_writes(FLM, "按第四路红光 638 nm 推断")
        self.assertEqual(self.follow_fix_list(refusal), [LAST_CONFIGURATION.as_posix()])

        plan = plan_startup(FLM, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_COPY])

    def test_config_checked_while_moving_from_the_old_location_is_not_mentioned(self):
        self.write(OLD_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertNotIn("sim_control_config.json", refusal)

    def test_duplicate_old_last_configuration_is_moved_aside_first(self):
        # modify/delete 后按 README 用备份覆盖了新位置：只改新位置那份，下次会因两份不同再被拒绝。
        self.write(MF_CONFIG, legacy_payload(638))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))
        old_last = self.write(OLD_LAST_CONFIGURATION, last_configuration(legacy_payload(647)))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertIn("先把旧位置那份内容相同的 control_wangbo/lastConfiguration.json 删除或改名", refusal)

        old_last.unlink()
        self.assertEqual(self.follow_fix_list(refusal), [LAST_CONFIGURATION.as_posix()])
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
        # 微流控用的是自己目录下的 lastConfiguration.json，不提醒“仓库自带”。
        self.assertNotIn("新克隆", refusal)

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


class SwitchedRedLaserAfterModifyDeleteTests(StartupTestCase):
    """红光下拉切过再保存、更新时又遇到 modify/delete：新旧位置各有一份相同的配置和 lastConfiguration，
    四份都按红光被推断成另一套系统。第 1 步的清单要一次列全，照着改完下次启动只剩红光确认。"""

    def write_four_files(self, red_laser_nm: int) -> None:
        for relpath in (OLD_CONFIG, MF_CONFIG):
            self.write(relpath, legacy_payload(red_laser_nm))
        for relpath in (OLD_LAST_CONFIGURATION, LAST_CONFIGURATION):
            self.write(relpath, last_configuration(legacy_payload(red_laser_nm)))

    def test_microfluidics_fixes_all_four_files_in_one_go(self):
        self.write_four_files(647)

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertEqual(
            self.follow_fix_list(refusal),
            [p.as_posix() for p in (OLD_CONFIG, MF_CONFIG, LAST_CONFIGURATION, OLD_LAST_CONFIGURATION)],
        )

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_RENAME, ACTION_RENAME])
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 647 的确认")

    def test_flm_fixes_its_old_config_and_both_last_configurations(self):
        self.write_four_files(638)

        refusal = self.assert_refused_without_writes(FLM, "按第四路红光 638 nm 推断")
        # 微流控路径那份不列：旧位置那份会直接移到 FLM 自己的位置，不经过接管。
        self.assertEqual(
            self.follow_fix_list(refusal),
            [p.as_posix() for p in (OLD_CONFIG, LAST_CONFIGURATION, OLD_LAST_CONFIGURATION)],
        )

        plan = plan_startup(FLM, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_MOVE, ACTION_RENAME])
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 638 的确认")
        apply_startup_plan(plan)
        self.assertEqual(load_app_config(self.root / FLM_CONFIG).system, "flm")

    def test_last_configurations_that_differ_are_left_out_of_the_list(self):
        # 新旧两份 lastConfiguration 不同：不知道用户会留哪一份，不列；下次启动先请用户选定。
        self.write(OLD_CONFIG, legacy_payload(647))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))
        changed = last_configuration(legacy_payload(647))
        changed["spb_threshold_Bi"] = 99
        self.write(OLD_LAST_CONFIGURATION, changed)

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertEqual(self.follow_fix_list(refusal), [OLD_CONFIG.as_posix()])

        self.assert_refused_without_writes(MICROFLUIDICS, "都有 lastConfiguration.json，但内容不同")

    def test_unreadable_last_configuration_is_left_out_of_the_list(self):
        # 列清单时读不了的文件不列，也不能让检查本身出错；下次启动在它自己那一步报 BOM。
        self.write(OLD_CONFIG, legacy_payload(647))
        path = self.root / LAST_CONFIGURATION
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(last_configuration(legacy_payload(647)), indent=4), encoding="utf-8-sig")

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertNotIn("BOM", refusal)
        self.assertEqual(self.follow_fix_list(refusal), [OLD_CONFIG.as_posix()])

        self.assert_refused_without_writes(MICROFLUIDICS, "lastConfiguration.json", "BOM")

    def write_with_bom(self, relpath: Path, payload: dict) -> None:
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=4), encoding="utf-8-sig")

    def test_identical_config_with_a_bom_is_listed_with_a_note(self):
        # 新位置那份与旧位置内容相同，只是开头多了 BOM：照样列出并提醒去掉 BOM，免得改完又因 BOM 被拒一次。
        self.write(OLD_CONFIG, legacy_payload(647))
        self.write_with_bom(MF_CONFIG, legacy_payload(647))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertIn(
            "- systems/microfluidics/config/sim_control_config.json（与上一份内容相同）：同样修改，"
            "两份改完后内容要一致；这份开头带 BOM，要用“另存为”保存，编码选“UTF-8”",
            refusal,
        )
        self.assertEqual(self.follow_fix_list(refusal), [OLD_CONFIG.as_posix(), MF_CONFIG.as_posix()])

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_RENAME])
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 647 的确认")

    def test_identical_old_last_configuration_with_a_bom_is_listed_with_a_note(self):
        self.write(OLD_CONFIG, legacy_payload(647))
        self.write(LAST_CONFIGURATION, last_configuration(legacy_payload(647)))
        self.write_with_bom(OLD_LAST_CONFIGURATION, last_configuration(legacy_payload(647)))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertIn("- control_wangbo/lastConfiguration.json（与上一份内容相同）：同样修改，", refusal)
        self.assertIn("这份开头带 BOM", refusal)
        self.assertEqual(
            self.follow_fix_list(refusal),
            [p.as_posix() for p in (OLD_CONFIG, LAST_CONFIGURATION, OLD_LAST_CONFIGURATION)],
        )

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_MOVE, ACTION_RENAME])
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 647 的确认")

    def test_copy_differing_only_in_value_types_is_not_listed_as_identical(self):
        # 新位置那份只把一个布尔值手改成 1.0，解析时不认：它与旧位置那份内容不同，不能当成“只多 BOM”的
        # 副本列进清单、附上多余的 BOM 提醒；按“新位置有另一份不同的配置”处理，改完再启动时请用户选定。
        self.write(OLD_CONFIG, with_z_scan_enabled(legacy_payload(647), True))
        self.write(MF_CONFIG, with_z_scan_enabled(legacy_payload(647), 1.0))

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertNotIn("BOM", refusal)
        self.assertIn("另一份不同的配置 systems/microfluidics/config/sim_control_config.json", refusal)
        self.assertEqual(self.follow_fix_list(refusal), [OLD_CONFIG.as_posix()])

        self.assert_refused_without_writes(MICROFLUIDICS, "都有配置，但内容不同")

    def test_last_configurations_differing_only_in_value_types_are_left_out_of_the_list(self):
        # lastConfiguration 那对同理：旧位置那份只把 SIM 段的一个布尔值手改成 1.0，与新位置那份内容不同，
        # 两份都不列，也没有 BOM 提醒；改完再启动时请用户选定用哪一份。
        self.write(OLD_CONFIG, legacy_payload(647))
        self.write(LAST_CONFIGURATION, last_configuration(with_z_scan_enabled(legacy_payload(647), True)))
        changed = last_configuration(with_z_scan_enabled(legacy_payload(647), 1.0))
        self.write(OLD_LAST_CONFIGURATION, changed)

        refusal = self.assert_refused_without_writes(MICROFLUIDICS, "按第四路红光 647 nm 推断")
        self.assertNotIn("BOM", refusal)
        self.assertEqual(self.follow_fix_list(refusal), [OLD_CONFIG.as_posix()])

        self.assert_refused_without_writes(MICROFLUIDICS, "都有 lastConfiguration.json，但内容不同")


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

    def test_microfluidics_taking_over_from_the_flm_path_is_not_told_to_git_checkout(self):
        # 微流控那台受跟踪的配置被删了，FLM 路径上有一份写明 microfluidics 的：照样接管。FLM 路径的配置不入库，
        # git checkout 还原不了，只提示删除或改名。
        self.write(FLM_CONFIG, current_payload("microfluidics", 638))

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual([action.kind for action in plan.actions], [ACTION_COPY])

        notices = apply_startup_plan(plan)

        self.assertNotIn("git checkout", notices[0])
        self.assertIn(
            "systems/flm/config/sim_control_config.json 是 SIM-FLM 的配置位置，确认无误后可以把它删除或改名。",
            notices[0],
        )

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
        self.assertEqual(self.follow_fix_list(refusal), [MF_CONFIG.as_posix()])

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertEqual(len(plan.confirmations), 1, "只剩红光 647 的确认")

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
        self.assertIn('把顶层的 "system" 改成 "microfluidics"', refusal)
        self.assertNotIn("加一行", refusal)
        self.assertEqual(self.follow_fix_list(refusal), [MF_CONFIG.as_posix()])
        self.assertIsNone(plan_startup(MICROFLUIDICS, repo_root=self.root).refusal)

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
