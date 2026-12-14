"""微流控系统（SIM-Microfluidics）的集成 GUI 启动入口。

作用：
    ``start_mf.cmd`` 用 ``python -m systems.microfluidics.app`` 进入；直接运行
    ``systems/microfluidics/control_wangbo/main.py`` 也会转到这里。本文件只做两件事：
    把 import 路径配好，再把“系统 = 微流控、主窗口 = control_wangbo 集成主界面、系统专用参数检查 = 微流控 51 项”交给
    ``systems/launcher.py`` 的共用启动流程（含启动前检查）。
    真正的微流控控制、相机/SLM/DAQ 初始化等业务都在主窗口和 SIM ``SimAcquisitionController`` 中完成，
    因此本入口必须保持轻量，任何硬件阻塞调用、文件 IO 或耗时初始化都不应直接放在这里。

协作关系：
    上游：``start_mf.cmd``、``control_wangbo/main.py`` 的直接运行转发、IDE 调试器 → 调 ``main()``。
    下游：``systems/launcher.py``、``control_wangbo/main.py``（集成主窗口 ``MainWindow``）。
    相关：FLM 不用本文件（``systems/flm/app.py`` 直接用共用的 ``SimMainWindow``）；
    ``sim_control/sim_acquisition_app.py`` 是独立调 SIM 采集 GUI 的另一个入口。

关键概念：
    - ``configure_import_paths()``：把仓库根目录、``systems/microfluidics`` 和 ``control_wangbo/``
      写到 ``sys.path`` 前部，使得在任何工作目录下启动都能 import 历史模块。
    - ``control_wangbo`` 只以这一个顶层包名导入（经 ``systems/microfluidics``），
      不用 ``systems.microfluidics.control_wangbo``，否则同一文件会以两个模块名各加载一次。

维护要点：
    - 不要在模块顶层 import PyQt5 或主窗口；主窗口在 ``create_main_window()`` 里延迟导入，
      保证启动前检查拒绝时不会加载相机 DLL 等模块。
    - 微流控的 ``system_settings`` 由 ``systems.microfluidics.settings_schema`` 的 51 项参数表检查；
      ``check_microfluidics_settings`` 是传给启动检查的函数（只返回错误列表，不改值）。
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from systems.launcher import LaunchContext

# 本文件位于 ``systems/microfluidics/``，仓库根在向上两级。``__file__`` 在打包/调试两种场景下都可用。
MICROFLUIDICS_ROOT = Path(__file__).resolve().parent
REPO_ROOT = MICROFLUIDICS_ROOT.parents[1]
# ``control_wangbo`` 是队友历史微流控控制代码所在目录，主界面 import 必须依赖它。
CONTROL_WANGBO_ROOT = MICROFLUIDICS_ROOT / "control_wangbo"


def configure_import_paths() -> None:
    """把仓库根、``systems/microfluidics`` 和 ``control_wangbo/`` 写入 ``sys.path``，让任意工作目录都能启动。

    用途：
        ``control_wangbo/main.py`` 内部以 ``import xxx`` 形式加载同目录的历史模块
        （FastCameraThread、MCUTriggerThread 等），所以 ``control_wangbo/`` 本身要在 ``sys.path`` 上；
        ``systems/microfluidics`` 让 ``control_wangbo`` 可作为顶层包导入；仓库根提供 ``sim_control``。

    副作用：
        修改进程级 ``sys.path``。重复调用是幂等的（已存在则跳过）。
    """
    # 依次插到最前面，最终顺序为 control_wangbo/ → systems/microfluidics → 仓库根。
    for path in (REPO_ROOT, MICROFLUIDICS_ROOT, CONTROL_WANGBO_ROOT):
        path_text = str(path)
        if path_text not in sys.path:
            sys.path.insert(0, path_text)


def check_microfluidics_settings(raw: dict) -> list[str]:
    """微流控 ``system_settings`` 的检查函数：返回错误列表，空列表表示 51 项都合格。"""
    from systems.microfluidics.settings_schema import parse_microfluidics_settings

    return parse_microfluidics_settings(raw)[1]


def create_main_window(context: LaunchContext) -> Any:
    """创建集成主窗口（微流控主界面）。启动前检查通过后才由启动流程调用。

    窗口用 ``context`` 里严格读取的配置（不再自己读），配置锁也交给窗口，由关窗流程在写盘线程退出后释放。
    另一套系统的本机配置路径按系统登记表交给窗口（``sim_control`` 不能 import ``systems``），Save 按路径拒绝覆盖它们。
    """
    configure_import_paths()
    from control_wangbo.main import MainWindow
    from systems import SYSTEMS

    foreign = {key: str(info.config_path) for key, info in SYSTEMS.items() if key != context.system.key}
    return MainWindow(
        config=context.config, config_lock=context.config_lock, foreign_config_paths=foreign,
        expected_red_laser_nm=context.system.red_laser_nm,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """启动微流控系统的集成主界面，返回进程退出码（拒绝启动 2，确认框选“否” 1）。"""
    configure_import_paths()
    from systems import MICROFLUIDICS
    from systems.launcher import run

    return run(MICROFLUIDICS, create_main_window, argv=argv, check_system_settings=check_microfluidics_settings)


if __name__ == "__main__":
    # ``python -m systems.microfluidics.app`` 运行时，把 ``main()`` 返回值作为进程退出码。
    raise SystemExit(main())
