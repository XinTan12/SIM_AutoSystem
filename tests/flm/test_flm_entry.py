"""FLM 入口（``systems/flm/app.py`` 与 ``start_flm.cmd``）的回归测试。

作用：
    锁定 FLM 入口走两套共用的启动流程：系统 = FLM（配置 ``systems/flm/config/``、红光 647 nm），
    主窗口工厂是本入口自己的 ``create_main_window``（共用的 ``SimMainWindow``），没有系统专用参数检查；
    源码里不 import 任何微流控代码；``start_flm.cmd`` 用项目 ``.venv`` 以模块方式启动。
    真正执行入口、检查加载了哪些模块和窗口上有哪些控件，见 ``test_flm_window_boundary.py``。

协作关系：
    上游：``unittest``；``sys.path`` 由 ``tests/flm/__init__.py`` 设置。
    下游：``systems.flm.app``、``systems.launcher``（用 mock 替换，不创建窗口）。
"""

from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[2]
FLM_APP_PATH = PROJECT_ROOT / "systems" / "flm" / "app.py"


class FlmEntryTests(unittest.TestCase):
    def test_flm_main_runs_the_shared_launcher_with_its_own_window_factory(self):
        import systems.launcher
        from systems import FLM
        from systems.flm import app as flm_app

        with mock.patch.object(systems.launcher, "run", return_value=5) as run:
            exit_code = flm_app.main(argv=["start_flm"])

        self.assertEqual(exit_code, 5)
        run.assert_called_once_with(FLM, flm_app.create_main_window, argv=["start_flm"], check_system_settings=None)

    def test_flm_entry_reaches_the_launcher_before_pyqt5_is_imported(self):
        """``systems.launcher`` 先加载系统 C++ 运行库再导入 PyQt5；入口若更早导入 PyQt5，这一步就白做了。"""
        script = (
            "import sys, types\n"
            "seen = []\n"
            "def run(*args, **kwargs):\n"
            "    seen.append('PyQt5' in sys.modules)\n"
            "    return 0\n"
            "sys.modules['systems.launcher'] = types.SimpleNamespace(run=run)\n"
            "from systems.flm import app\n"
            "app.main([])\n"
            "assert seen == [False], seen\n"
        )
        subprocess.run([sys.executable, "-c", script], cwd=PROJECT_ROOT, check=True, timeout=60)

    def test_window_factory_hands_the_strict_config_and_the_lock_to_the_window(self):
        """窗口用启动流程严格读取的那份配置，不再自己按默认路径读；配置锁交给窗口，由关窗流程释放。"""
        import sim_control.main_window
        from systems.flm import app as flm_app
        from systems.launcher import LaunchContext
        from systems import FLM, MICROFLUIDICS

        config, lock = object(), object()
        context = LaunchContext(FLM, Path("E:/flm/sim_control_config.json"), config, lock)
        with mock.patch.object(sim_control.main_window, "SimMainWindow") as window_class:
            window = flm_app.create_main_window(context)

        # 另一套系统（微流控）的本机配置路径交给窗口，Save 按路径拒绝覆盖它。
        window_class.assert_called_once_with(
            config=config, config_lock=lock,
            foreign_config_paths={"microfluidics": str(MICROFLUIDICS.config_path)},
            expected_red_laser_nm=647,
        )
        self.assertIs(window, window_class.return_value)

    def test_flm_app_source_imports_no_microfluidics_code(self):
        tree = ast.parse(FLM_APP_PATH.read_text(encoding="utf-8"))
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module)
                modules.update(f"{node.module}.{alias.name}" for alias in node.names)
        self.assertIn("sim_control.main_window.SimMainWindow", modules)
        offenders = sorted(
            name for name in modules
            if name.split(".")[0] in {"control_wangbo", "mvsdk", "CellSorting_ui"}
            or name == "systems.microfluidics" or name.startswith("systems.microfluidics.")
        )
        self.assertEqual(offenders, [])

    def test_start_flm_script_runs_the_flm_module_with_project_venv(self):
        source = (PROJECT_ROOT / "start_flm.cmd").read_text(encoding="utf-8")

        self.assertIn(r'"%ROOT%.venv\Scripts\python.exe" -m systems.flm.app', source)
        self.assertIn('cd /d "%ROOT%"', source)


if __name__ == "__main__":
    unittest.main()
