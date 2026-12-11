"""两套系统登记表（``systems/__init__.py``）的回归测试。

作用：
    锁定 2026-12-03 用户确认的对应关系和第二步的配置约定：
        - 638 nm 那台 = SIM-Microfluidics（key ``microfluidics``，``start_mf.cmd``）；
        - 647 nm 那台 = SIM-FLM（key ``flm``，``start_flm.cmd``）；
        - 每套系统一个本机配置 ``systems/<key>/config/sim_control_config.json``（git 不跟踪），
          核心的默认配置路径就是微流控那份；
        - 微流控有受跟踪的默认模板 ``sim_control_config.default.json``，FLM 没有（新建时用代码默认值）；
        - 登记表不再记 ``lastConfiguration.json`` 的位置，也不再记配置是否受跟踪。

协作关系：
    上游：``unittest``、文件系统。
    下游：``systems``、``sim_control.config_store``。

维护要点：
    - 不要求本机配置存在：提交后的干净检出里没有它。
"""

from __future__ import annotations

import unittest
from dataclasses import fields
from pathlib import Path, PurePosixPath

from sim_control.config_store import DEFAULT_CONFIG_PATH
from systems import FLM, MICROFLUIDICS, REPO_ROOT, SYSTEMS, SystemInfo

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MICROFLUIDICS_TEMPLATE = PurePosixPath("systems/microfluidics/config/sim_control_config.default.json")


class SystemRegistryTests(unittest.TestCase):
    def test_registry_lists_both_systems_with_their_red_lasers(self):
        self.assertEqual(set(SYSTEMS), {"microfluidics", "flm"})
        self.assertIs(SYSTEMS["microfluidics"], MICROFLUIDICS)
        self.assertIs(SYSTEMS["flm"], FLM)
        self.assertEqual((MICROFLUIDICS.display_name, MICROFLUIDICS.red_laser_nm), ("SIM-Microfluidics", 638))
        self.assertEqual((FLM.display_name, FLM.red_laser_nm), ("SIM-FLM", 647))

    def test_each_system_keeps_its_config_under_its_own_directory(self):
        self.assertEqual(REPO_ROOT, PROJECT_ROOT)
        for info in SYSTEMS.values():
            self.assertEqual(
                info.config_relpath,
                PurePosixPath(f"systems/{info.key}/config/sim_control_config.json"),
            )
            self.assertEqual(info.config_path, PROJECT_ROOT / "systems" / info.key / "config" / "sim_control_config.json")

    def test_core_default_config_path_is_the_microfluidics_config(self):
        self.assertEqual(DEFAULT_CONFIG_PATH, MICROFLUIDICS.config_path)

    def test_microfluidics_has_a_tracked_default_template_and_flm_has_none(self):
        self.assertEqual(MICROFLUIDICS.default_template_relpath, MICROFLUIDICS_TEMPLATE)
        root = Path("C:/some/repo")
        self.assertEqual(
            MICROFLUIDICS.default_template_path_in(root),
            root / "systems" / "microfluidics" / "config" / "sim_control_config.default.json",
        )
        self.assertTrue(MICROFLUIDICS.default_template_path_in(PROJECT_ROOT).is_file(), "模板随仓库提供")
        self.assertIsNone(FLM.default_template_relpath)
        self.assertIsNone(FLM.default_template_path_in(root))

    def test_registry_no_longer_records_last_configuration_or_tracking(self):
        self.assertEqual(
            [item.name for item in fields(SystemInfo)],
            ["key", "display_name", "config_relpath", "start_script", "red_laser_nm", "default_template_relpath"],
        )
        for name in ("last_configuration_relpath", "last_configuration_path_in", "config_tracked"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(MICROFLUIDICS, name))

    def test_local_config_files_are_ignored_but_the_template_is_not(self):
        lines = {
            line.strip()
            for line in (PROJECT_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
        self.assertIn("systems/microfluidics/config/sim_control_config.json", lines)
        self.assertIn("systems/flm/config/*.json", lines)
        # 只忽略本机配置这一个文件：模板和 production 示例照旧受跟踪。
        self.assertNotIn("systems/microfluidics/config/*.json", lines)
        self.assertFalse(any("default.json" in line for line in lines))

    def test_start_scripts_exist_for_both_systems(self):
        self.assertEqual(MICROFLUIDICS.start_script, "start_mf.cmd")
        self.assertEqual(FLM.start_script, "start_flm.cmd")
        for info in SYSTEMS.values():
            self.assertTrue((PROJECT_ROOT / info.start_script).exists(), info.start_script)


if __name__ == "__main__":
    unittest.main()
