"""两套系统登记表（``systems/__init__.py``）的回归测试。

作用：
    锁定 2026-12-03 用户确认的对应关系和目录约定：
        - 638 nm 那台 = SIM-Microfluidics（key ``microfluidics``，``start_mf.cmd``）；
        - 647 nm 那台 = SIM-FLM（key ``flm``，``start_flm.cmd``）；
        - 配置在 ``systems/<key>/config/sim_control_config.json``，核心的默认配置路径就是微流控那份；
        - FLM 暂时沿用微流控主界面，两套共用同一个 ``lastConfiguration.json``。

协作关系：
    上游：``unittest``、文件系统。
    下游：``systems``、``sim_control.config_store``。
"""

from __future__ import annotations

import unittest
from pathlib import Path, PurePosixPath

from sim_control.config_store import DEFAULT_CONFIG_PATH
from systems import FLM, MICROFLUIDICS, REPO_ROOT, SYSTEMS

PROJECT_ROOT = Path(__file__).resolve().parents[1]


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
        self.assertTrue(MICROFLUIDICS.config_path.exists(), "微流控配置受 git 跟踪，应随仓库存在")

    def test_start_scripts_exist_for_both_systems(self):
        self.assertEqual(MICROFLUIDICS.start_script, "start_mf.cmd")
        self.assertEqual(FLM.start_script, "start_flm.cmd")
        for info in SYSTEMS.values():
            self.assertTrue((PROJECT_ROOT / info.start_script).exists(), info.start_script)

    def test_flm_shares_the_microfluidics_main_window_settings_file_for_now(self):
        expected = PurePosixPath("systems/microfluidics/control_wangbo/lastConfiguration.json")
        self.assertEqual(MICROFLUIDICS.last_configuration_relpath, expected)
        self.assertEqual(FLM.last_configuration_relpath, expected)


if __name__ == "__main__":
    unittest.main()
