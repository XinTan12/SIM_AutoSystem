"""项目启动入口命名与职责的回归测试。

作用：
    本测试文件锁死几个易漂移事实，避免后续重构再次错放入口：
        1. 微流控入口 ``systems/microfluidics/app.py`` 必须启动 ``control_wangbo`` 集成主界面，
           **不**含 ``SimControlWindow``，并经两套共用的启动流程（含启动前检查）；
           仓库根不再有 ``app.py``，旧 ``sim_control_app.py`` 已移除。
        2. Windows 启动脚本 ``start_mf.cmd`` 用 ``.venv\\Scripts\\python.exe -m systems.microfluidics.app``
           启动，不再调用任何 ``sim_control_app.py`` / 旧脚本名。
        3. 直接运行 ``control_wangbo/main.py`` 时，在加载任何硬件模块之前转到微流控入口。
        4. 独立 SIM 采集 GUI 入口保留在 ``sim_control/sim_acquisition_app.py``，并支持
           ``--config`` 命令行参数。

协作关系：
    上游：``pytest``、文件系统。
    下游：``systems/microfluidics/app.py``、``start_mf.cmd``、``control_wangbo/main.py``、
    ``sim_control/sim_acquisition_app.py``。

维护要点：
    - 2026-05-11 决策日志确认入口命名约定；2026-12-03 两套系统按目录拆分后，入口移到
      ``systems/<系统>/app.py``。改动入口时务必同步本测试。
    - 不真正启动 Qt 应用：入口流程用 mock 替换启动器，其余只做文件与源码断言。
"""

import ast
import subprocess
import sys
from pathlib import Path
from unittest import mock


# 仓库根 = 本测试文件向上三层目录（tests/microfluidics/ → tests/ → 仓库根）。
PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_project_app_entrypoint_targets_integrated_main_window():
    """微流控入口应启动 control_wangbo 集成主界面，而不是独立 SIM 窗口。"""
    # 1) 入口文件必须存在；缺失即重构错放。
    app_path = PROJECT_ROOT / "systems" / "microfluidics" / "app.py"

    assert app_path.exists()
    source = app_path.read_text(encoding="utf-8")

    # 2) 必含 ``control_wangbo`` 与 ``MainWindow`` 字符串，且不引入 ``SimControlWindow``。
    assert "control_wangbo" in source
    assert "MainWindow" in source
    assert "SimControlWindow" not in source
    # 3) 仓库根的旧入口都不应再存在（旧 ``sim_control_app.py`` 见 2026-05-11 入口迁移决策）。
    assert not (PROJECT_ROOT / "app.py").exists()
    assert not (PROJECT_ROOT / "sim_control_app.py").exists()


def test_start_script_runs_project_app_entrypoint():
    """``start_mf.cmd`` 必须用项目 ``.venv`` 以模块方式启动微流控入口。"""
    # 1) 文件存在性 + 文本内容双重锁定。
    start_script = PROJECT_ROOT / "start_mf.cmd"

    assert start_script.exists()
    source = start_script.read_text(encoding="utf-8")

    # 2) 必须用项目 ``.venv`` 的 python 以 ``-m systems.microfluidics.app`` 启动；其它路径都视为错。
    assert '"%ROOT%.venv\\Scripts\\python.exe"' in source
    assert "-m systems.microfluidics.app" in source
    # 3) 旧入口字符串与旧脚本文件名都不应出现，避免 hybrid 状态。
    assert "app.py" not in source
    assert "sim_control_app.py" not in source
    assert not (PROJECT_ROOT / "start_sim_control.cmd").exists()


def test_sim_acquisition_app_preserves_standalone_sim_gui_entrypoint():
    """独立 SIM 入口必须仍指向 ``SimControlWindow`` 并支持 ``--config``。"""
    sim_app_path = PROJECT_ROOT / "sim_control" / "sim_acquisition_app.py"

    assert sim_app_path.exists()
    source = sim_app_path.read_text(encoding="utf-8")

    # 1) 独立入口启动独立窗口，不应误引集成主界面。
    assert "SimControlWindow" in source
    assert "control_wangbo" not in source
    # 2) ``--config`` 命令行参数保留，便于调试不同配置文件。
    assert "--config" in source


def test_microfluidics_main_runs_the_shared_launcher():
    """微流控入口把“系统 = 微流控、主窗口 = 集成主界面、微流控参数检查”交给共用启动流程。"""
    import systems.launcher
    from systems import MICROFLUIDICS
    from systems.microfluidics import app as microfluidics_app

    with mock.patch.object(systems.launcher, "run", return_value=3) as run:
        exit_code = microfluidics_app.main(argv=["start_mf"])

    assert exit_code == 3
    run.assert_called_once_with(
        MICROFLUIDICS,
        microfluidics_app.create_main_window,
        argv=["start_mf"],
        check_system_settings=microfluidics_app.check_microfluidics_settings,
    )


def test_microfluidics_window_factory_hands_the_strict_config_and_the_lock_to_the_window():
    """窗口用启动流程严格读取的那份配置，不再自己按默认路径读；配置锁交给窗口，由关窗流程释放。

    用替身模块代替 ``control_wangbo.main``，不加载高速相机 DLL。
    """
    import sys
    import types

    from systems import FLM, MICROFLUIDICS
    from systems.launcher import LaunchContext
    from systems.microfluidics import app as microfluidics_app

    window_class = mock.Mock()
    fake_main = types.ModuleType("control_wangbo.main")
    fake_main.MainWindow = window_class
    config, lock = object(), object()
    context = LaunchContext(MICROFLUIDICS, Path("E:/mf/sim_control_config.json"), config, lock)
    with mock.patch.dict(sys.modules, {"control_wangbo.main": fake_main}):
        window = microfluidics_app.create_main_window(context)

    # 另一套系统（FLM）的本机配置路径交给窗口，Save 按路径拒绝覆盖它。
    window_class.assert_called_once_with(
        config=config, config_lock=lock, foreign_config_paths={"flm": str(FLM.config_path)},
        expected_red_laser_nm=638,
    )
    assert window is window_class.return_value


def test_microfluidics_entry_reaches_the_launcher_before_pyqt5_is_imported():
    """``systems.launcher`` 先加载系统 C++ 运行库再导入 PyQt5；入口若更早导入 PyQt5，这一步就白做了。"""
    script = (
        "import sys, types\n"
        "seen = []\n"
        "def run(*args, **kwargs):\n"
        "    seen.append('PyQt5' in sys.modules)\n"
        "    return 0\n"
        "sys.modules['systems.launcher'] = types.SimpleNamespace(run=run)\n"
        "from systems.microfluidics import app\n"
        "app.main([])\n"
        "assert seen == [False], seen\n"
    )
    subprocess.run([sys.executable, "-c", script], cwd=PROJECT_ROOT, check=True, timeout=60)


def test_only_system_specific_windows_launchers_are_present():
    assert not (PROJECT_ROOT / "start.cmd").exists()
    assert (PROJECT_ROOT / "start_mf.cmd").is_file()
    assert (PROJECT_ROOT / "start_flm.cmd").is_file()


def test_direct_run_of_main_window_delegates_before_loading_hardware_modules():
    """直接运行 ``main.py`` 时，转发块必须排在 ``import mvsdk`` 等之前，且文件里只有这一个 ``__main__`` 块。"""
    main_path = PROJECT_ROOT / "systems" / "microfluidics" / "control_wangbo" / "main.py"
    tree = ast.parse(main_path.read_text(encoding="utf-8"))

    def is_main_guard(node):
        return (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "__name__"
            and isinstance(node.test.comparators[0], ast.Constant)
            and node.test.comparators[0].value == "__main__"
        )

    guards = [index for index, node in enumerate(tree.body) if is_main_guard(node)]
    first_import = next(
        index for index, node in enumerate(tree.body) if isinstance(node, (ast.Import, ast.ImportFrom))
    )
    mvsdk_import = next(
        index
        for index, node in enumerate(tree.body)
        if isinstance(node, ast.Import) and any(alias.name == "mvsdk" for alias in node.names)
    )

    assert len(guards) == 1
    assert guards[0] < first_import < mvsdk_import
    guard_source = ast.unparse(tree.body[guards[0]])
    assert "systems.microfluidics.app" in guard_source
    assert "MainWindow" not in guard_source
