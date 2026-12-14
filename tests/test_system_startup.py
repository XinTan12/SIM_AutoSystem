"""启动前检查（``systems/startup.py``）各分支的回归测试。

作用：
    在临时目录里搭一个只含配置文件（和需要时的模板）的“仓库”，逐条验证启动检查只看本系统这一份
    本机配置：
        - 不存在：问一次是否新建（提示里先说“原来有设置的话选否、运行迁移命令”），检查本身不写文件、
          不建文件夹；执行时微流控用模板、FLM 用代码默认值新建，原子写、不留临时文件，目标在检查之后
          出现就不覆盖；模板不合格时不写任何文件；
        - 存在但没通过严格读取（v24、v27、BOM、坏 JSON、缺 ``system``、身份不符、``"daq": {}``、
          系统参数不合格）：拒绝，文字含严格读取的原因和怎么办，不写文件；
        - 通过：不问；红光与本系统不符时问一次；
        - 另一套系统的配置缺失、损坏或红光不同，都不影响本系统。

协作关系：
    上游：``unittest``、``tempfile``（``tests/conftest.py`` 把临时目录放到仓库内 ``.codex_tmp_pyc/``）。
    下游：``systems.startup``、``systems``（登记表）、``sim_control.config_store``；模板直接读仓库里的文件。

维护要点：
    - 这里只用登记表和启动检查，不 import 任何系统专用代码（有边界测试钉住）。微流控的 51 项参数检查
      在 ``tests/microfluidics/test_default_template.py`` 里测；这里用替身检查函数验证它被传进严格读取。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sim_control.config_store import StrictConfigError, app_config_to_dict, load_app_config_strict
from sim_control.models import AppConfig, BackendConfig
from systems import FLM, MICROFLUIDICS
from systems.startup import StartupPlan, apply_startup_plan, plan_startup

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MF_CONFIG = Path("systems/microfluidics/config/sim_control_config.json")
MF_TEMPLATE = Path("systems/microfluidics/config/sim_control_config.default.json")
FLM_CONFIG = Path("systems/flm/config/sim_control_config.json")
REPO_TEMPLATE = PROJECT_ROOT / MF_TEMPLATE
KERNEL_KEY = "spb_sCMOS_morphologyKernel_size"


def payload(system: str, red_laser_nm: int, **fields) -> dict:
    """一份能通过严格读取的 v25 配置（经 JSON 往返，与从文件读出来的一样）。"""
    config = AppConfig(
        system=system,
        red_laser_nm=red_laser_nm,
        backend=BackendConfig(simulation_mode=True),
        **fields,
    )
    return json.loads(json.dumps(app_config_to_dict(config)))


def kernel_check(raw: dict) -> list[str]:
    """替身系统参数检查：只认形态学核尺寸，0 不合格（微流控真实检查的一条规则）。"""
    if raw.get(KERNEL_KEY) == 0:
        return [f"{KERNEL_KEY} = 0，不符合要求：形态学核尺寸必须是 1–2304 的整数"]
    return []


class StartupTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, relpath: Path, content: object, *, encoding: str = "utf-8") -> Path:
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        text = content if isinstance(content, str) else json.dumps(content, indent=2)
        path.write_text(text, encoding=encoding)
        return path

    def copy_template(self) -> Path:
        target = self.root / MF_TEMPLATE
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(REPO_TEMPLATE, target)
        return target

    def snapshot(self) -> dict[str, bytes | None]:
        """临时仓库里所有文件和文件夹（文件夹记为 None），用来确认没写文件、没建文件夹。"""
        return {
            path.relative_to(self.root).as_posix(): (path.read_bytes() if path.is_file() else None)
            for path in sorted(self.root.rglob("*"))
        }

    def assert_refused_without_writes(self, system, *needles: str, check=None) -> StartupPlan:
        before = self.snapshot()
        plan = plan_startup(system, repo_root=self.root, check_system_settings=check)
        self.assertIsNotNone(plan.refusal, "应拒绝启动")
        self.assertIsNone(plan.config)
        self.assertFalse(plan.needs_create)
        self.assertEqual(plan.confirmations, ())
        for needle in needles:
            self.assertIn(needle, plan.refusal)
        with self.assertRaises(ValueError):
            apply_startup_plan(plan, check_system_settings=check)
        self.assertEqual(self.snapshot(), before, "拒绝启动时不能写任何文件")
        return plan


class MissingConfigTests(StartupTestCase):
    def test_missing_microfluidics_config_asks_before_creating_from_the_template(self):
        template = self.copy_template()
        before = self.snapshot()

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)

        self.assertIsNone(plan.refusal)
        self.assertIsNone(plan.config)
        self.assertTrue(plan.needs_create)
        self.assertEqual(plan.create_from_template, template)
        self.assertEqual(plan.config_path, self.root / MF_CONFIG)
        self.assertEqual(len(plan.confirmations), 1)
        question = plan.confirmations[0]
        for needle in (
            "SIM-Microfluidics",
            "systems/microfluidics/config/sim_control_config.json",
            "原来有设置",
            "“否”",
            "README",
            "迁移命令",
            "“是”",
            "模板 systems/microfluidics/config/sim_control_config.default.json",
        ):
            self.assertIn(needle, question)
        self.assertEqual(self.snapshot(), before, "检查本身不写文件")

    def test_missing_flm_config_asks_before_creating_from_code_defaults(self):
        plan = plan_startup(FLM, repo_root=self.root)

        self.assertTrue(plan.needs_create)
        self.assertIsNone(plan.create_from_template)
        self.assertEqual(len(plan.confirmations), 1)
        self.assertIn("systems/flm/config/sim_control_config.json", plan.confirmations[0])
        self.assertIn("代码默认值", plan.confirmations[0])
        self.assertIn("迁移命令", plan.confirmations[0])
        # 检查不建文件夹：选“否”时什么也不留下。
        self.assertEqual(self.snapshot(), {})

    def test_creating_from_the_template_copies_it_and_leaves_no_temp_file(self):
        template = self.copy_template()
        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)

        created = apply_startup_plan(plan)

        config_path = self.root / MF_CONFIG
        self.assertEqual(created.config_path, str(config_path))
        self.assertEqual(
            json.loads(config_path.read_text(encoding="utf-8")),
            json.loads(template.read_text(encoding="utf-8")),
        )
        self.assertEqual(app_config_to_dict(created), app_config_to_dict(load_app_config_strict(config_path)))
        self.assertEqual(sorted(path.name for path in config_path.parent.iterdir()), sorted([
            "sim_control_config.default.json", "sim_control_config.json",
        ]))

    def test_creating_flm_config_uses_code_defaults_for_flm(self):
        plan = plan_startup(FLM, repo_root=self.root)

        created = apply_startup_plan(plan)

        config_path = self.root / FLM_CONFIG
        self.assertEqual((created.system, created.red_laser_nm), ("flm", 647))
        self.assertEqual(
            json.loads(config_path.read_text(encoding="utf-8")),
            json.loads(json.dumps(app_config_to_dict(AppConfig(system="flm", red_laser_nm=647)))),
        )
        self.assertEqual([path.name for path in config_path.parent.iterdir()], ["sim_control_config.json"])

    def test_creation_never_overwrites_a_config_that_appeared_after_planning(self):
        self.copy_template()
        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        self.write(MF_CONFIG, "appeared later")

        with self.assertRaises(FileExistsError):
            apply_startup_plan(plan)

        self.assertEqual((self.root / MF_CONFIG).read_text(encoding="utf-8"), "appeared later")

    def test_a_broken_or_missing_template_is_refused_without_writing(self):
        broken = payload("microfluidics", 638)
        broken["config_version"] = 24
        for name, setup in (
            ("v24 模板", lambda: self.write(MF_TEMPLATE, broken)),
            ("模板缺失", lambda: (self.root / MF_TEMPLATE).unlink(missing_ok=True)),
        ):
            with self.subTest(name):
                setup()
                plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
                before = self.snapshot()

                with self.assertRaises(StrictConfigError):
                    apply_startup_plan(plan)

                self.assertEqual(self.snapshot(), before)
                self.assertFalse((self.root / MF_CONFIG).exists())

    def test_mismatched_template_red_wavelength_is_refused_before_writing(self):
        self.write(MF_TEMPLATE, payload("microfluidics", 647))
        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)
        before = self.snapshot()

        with self.assertRaisesRegex(StrictConfigError, "638 nm.*647 nm"):
            apply_startup_plan(plan)

        self.assertEqual(self.snapshot(), before)
        self.assertFalse((self.root / MF_CONFIG).exists())

    def test_the_system_check_is_applied_to_the_template_and_the_new_file(self):
        raw = payload("microfluidics", 638, system_settings={KERNEL_KEY: 0})
        self.write(MF_TEMPLATE, raw)
        plan = plan_startup(MICROFLUIDICS, repo_root=self.root, check_system_settings=kernel_check)
        before = self.snapshot()

        with self.assertRaises(StrictConfigError) as caught:
            apply_startup_plan(plan, check_system_settings=kernel_check)

        self.assertEqual(caught.exception.kind, "bad_system_settings")
        self.assertEqual(self.snapshot(), before)

        seen: list[dict] = []

        def recording_check(settings: dict) -> list[str]:
            seen.append(settings)
            return []

        raw["system_settings"] = {KERNEL_KEY: 15}
        self.write(MF_TEMPLATE, raw)
        apply_startup_plan(plan, check_system_settings=recording_check)
        # 模板和新写出的文件各检查一次。
        self.assertEqual(seen, [{KERNEL_KEY: 15}, {KERNEL_KEY: 15}])


class ExistingConfigTests(StartupTestCase):
    def test_valid_config_passes_without_questions_or_writes(self):
        raw = payload("microfluidics", 638, system_settings={KERNEL_KEY: 15})
        self.write(MF_CONFIG, raw)
        before = self.snapshot()

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root, check_system_settings=kernel_check)

        self.assertIsNone(plan.refusal)
        self.assertFalse(plan.needs_create)
        self.assertEqual(plan.confirmations, ())
        self.assertIsNotNone(plan.config)
        self.assertEqual(json.loads(json.dumps(app_config_to_dict(plan.config))), raw)
        self.assertEqual(plan.config.config_path, str(self.root / MF_CONFIG))
        self.assertIs(apply_startup_plan(plan, check_system_settings=kernel_check), plan.config)
        self.assertEqual(self.snapshot(), before)

    def test_old_version_is_refused_with_the_migration_command(self):
        for version, system_present in ((24, True), (23, False)):
            with self.subTest(version=version):
                raw = payload("microfluidics", 638)
                raw["config_version"] = version
                if not system_present:
                    raw.pop("system")
                self.write(MF_CONFIG, raw)

                plan = self.assert_refused_without_writes(
                    MICROFLUIDICS,
                    "配置版本过旧",
                    "lastConfiguration.json",
                    "仓库外",
                    "README",
                    r".\.venv\Scripts\python.exe -m systems.migrate_settings --system microfluidics",
                    "--config",
                    "--last",
                    "--write",
                    "--overwrite",
                )
                self.assertIn(str(self.root / MF_CONFIG), plan.refusal)

    def test_newer_version_asks_to_update_the_code(self):
        raw = payload("flm", 647)
        raw["config_version"] = 27
        self.write(FLM_CONFIG, raw)

        self.assert_refused_without_writes(FLM, "配置版本比程序新", "更新代码")

    def test_unreadable_or_malformed_configs_are_refused_with_the_reason(self):
        valid = payload("microfluidics", 638)
        no_system = dict(valid)
        no_system.pop("system")
        empty_daq = dict(valid, daq={})
        cases = (
            ("BOM", lambda: self.write(MF_CONFIG, valid, encoding="utf-8-sig"), ("BOM",)),
            ("坏 JSON", lambda: self.write(MF_CONFIG, "{"), ("JSON",)),
            ("缺 system", lambda: self.write(MF_CONFIG, no_system), ("system 不合法", "缺少 system")),
            ('"daq": {}', lambda: self.write(MF_CONFIG, empty_daq), ("字段缺失或类型不对", "daq.")),
        )
        for name, setup, needles in cases:
            with self.subTest(name):
                setup()
                plan = self.assert_refused_without_writes(MICROFLUIDICS, *needles, "改好这份文件")
                self.assertIn(str(self.root / MF_CONFIG), plan.refusal)

    def test_config_of_the_other_system_is_refused_with_a_fix_for_this_file_only(self):
        self.write(MF_CONFIG, payload("flm", 647))

        plan = self.assert_refused_without_writes(
            MICROFLUIDICS, "配置属于另一套系统", "'flm'", '"system" 改成 "microfluidics"', "备份"
        )
        self.assertNotIn("start_flm.cmd", plan.refusal)

    def test_failed_system_settings_check_is_refused_before_any_window(self):
        self.write(MF_CONFIG, payload("microfluidics", 638, system_settings={KERNEL_KEY: 0}))

        self.assert_refused_without_writes(
            MICROFLUIDICS, "system_settings 段不合法", KERNEL_KEY, check=kernel_check
        )

    def test_a_folder_in_place_of_the_config_is_refused_not_replaced(self):
        (self.root / MF_CONFIG).mkdir(parents=True)
        self.copy_template()

        self.assert_refused_without_writes(MICROFLUIDICS, "不是文件")

    def test_red_laser_different_from_the_system_is_refused_without_writes(self):
        self.write(MF_CONFIG, payload("microfluidics", 647, selected_laser_nm=647))
        before = self.snapshot()

        plan = plan_startup(MICROFLUIDICS, repo_root=self.root)

        self.assertIsNone(plan.config)
        self.assertEqual(plan.confirmations, ())
        self.assertIn("647 nm", plan.refusal)
        self.assertIn("638 nm", plan.refusal)
        self.assertEqual(self.snapshot(), before)


class OtherSystemIndependenceTests(StartupTestCase):
    """启动结果只看本系统的配置：另一套系统的文件不存在、损坏或红光不同都不影响。"""

    def other_system_states(self, other_relpath: Path, other_system: str, other_red: int):
        broken = payload(other_system, other_red)
        broken["config_version"] = 23
        return (
            ("另一套没有配置", lambda: (self.root / other_relpath).unlink(missing_ok=True)),
            ("另一套配置是坏 JSON", lambda: self.write(other_relpath, "{")),
            ("另一套配置是 v23", lambda: self.write(other_relpath, broken)),
            ("另一套配置写着本系统", lambda: self.write(other_relpath, payload("microfluidics", 638))),
            ("另一套红光不同", lambda: self.write(other_relpath, payload(other_system, 638 if other_red == 647 else 647))),
        )

    def outcome(self, system) -> tuple:
        plan = plan_startup(system, repo_root=self.root)
        return (
            plan.refusal,
            plan.needs_create,
            plan.create_from_template,
            plan.confirmations,
            None if plan.config is None else app_config_to_dict(plan.config),
        )

    def test_microfluidics_ignores_every_state_of_the_flm_config(self):
        for own_state in ("有效", "缺失"):
            with self.subTest(own_state=own_state):
                if own_state == "有效":
                    self.write(MF_CONFIG, payload("microfluidics", 638))
                else:
                    (self.root / MF_CONFIG).unlink(missing_ok=True)
                    self.copy_template()
                (self.root / FLM_CONFIG).unlink(missing_ok=True)
                expected = self.outcome(MICROFLUIDICS)
                self.assertIsNone(expected[0])
                for name, setup in self.other_system_states(FLM_CONFIG, "flm", 647):
                    with self.subTest(name):
                        setup()
                        self.assertEqual(self.outcome(MICROFLUIDICS), expected)

    def test_flm_ignores_every_state_of_the_microfluidics_config(self):
        for own_state in ("有效", "缺失"):
            with self.subTest(own_state=own_state):
                if own_state == "有效":
                    self.write(FLM_CONFIG, payload("flm", 647))
                else:
                    (self.root / FLM_CONFIG).unlink(missing_ok=True)
                (self.root / MF_CONFIG).unlink(missing_ok=True)
                expected = self.outcome(FLM)
                self.assertIsNone(expected[0])
                for name, setup in self.other_system_states(MF_CONFIG, "microfluidics", 638):
                    with self.subTest(name):
                        setup()
                        self.assertEqual(self.outcome(FLM), expected)


class StrictReadArgumentsTests(StartupTestCase):
    def test_strict_read_gets_the_system_key_and_the_check_function(self):
        self.write(FLM_CONFIG, payload("flm", 647))

        with mock.patch("systems.startup.load_app_config_strict", wraps=load_app_config_strict) as strict:
            plan = plan_startup(FLM, repo_root=self.root, check_system_settings=kernel_check)

        self.assertIsNone(plan.refusal)
        # 没给锁路径（直接调用）：按登记表路径读，照旧跟随链接。
        strict.assert_called_once_with(
            self.root / FLM_CONFIG, system="flm", check_system_settings=kernel_check, pinned=False
        )

    def test_strict_read_is_pinned_when_given_the_lock_path(self):
        self.write(FLM_CONFIG, payload("flm", 647))
        locked = self.root / FLM_CONFIG

        with mock.patch("systems.startup.load_app_config_strict", wraps=load_app_config_strict) as strict:
            plan = plan_startup(FLM, repo_root=self.root, check_system_settings=kernel_check, config_path=locked)

        self.assertIsNone(plan.refusal)
        strict.assert_called_once_with(locked, system="flm", check_system_settings=kernel_check, pinned=True)


if __name__ == "__main__":
    unittest.main()
