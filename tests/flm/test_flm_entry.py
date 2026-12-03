"""FLM 入口（``systems/flm/app.py`` 与 ``start_flm.cmd``）的回归测试。

作用：
    锁定 FLM 入口走两套共用的启动流程：系统 = FLM（配置 ``systems/flm/config/``、红光 647 nm），
    主窗口暂时用微流控的 ``create_main_window``；``start_flm.cmd`` 用项目 ``.venv`` 以模块方式启动。

协作关系：
    上游：``unittest``；``sys.path`` 由 ``tests/flm/__init__.py`` 设置。
    下游：``systems.flm.app``、``systems.launcher``（用 mock 替换，不创建窗口）。
"""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class FlmEntryTests(unittest.TestCase):
    def test_flm_main_runs_the_shared_launcher_for_flm(self):
        import systems.launcher
        from systems import FLM
        from systems.flm import app as flm_app
        from systems.microfluidics.app import create_main_window

        with mock.patch.object(systems.launcher, "run", return_value=5) as run:
            exit_code = flm_app.main(argv=["start_flm"])

        self.assertEqual(exit_code, 5)
        run.assert_called_once_with(FLM, create_main_window, argv=["start_flm"])

    def test_start_flm_script_runs_the_flm_module_with_project_venv(self):
        source = (PROJECT_ROOT / "start_flm.cmd").read_text(encoding="utf-8")

        self.assertIn(r'"%ROOT%.venv\Scripts\python.exe" -m systems.flm.app', source)
        self.assertIn('cd /d "%ROOT%"', source)


if __name__ == "__main__":
    unittest.main()
