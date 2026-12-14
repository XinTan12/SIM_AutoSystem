"""FLM 系统（SIM-FLM，第四路红光 647 nm）的集成 GUI 启动入口。

作用：
    ``start_flm.cmd`` 用 ``python -m systems.flm.app`` 进入。启动前检查、配置路径
    （``systems/flm/config/sim_control_config.json``）和窗口标题都按 FLM 处理；
    主窗口是两套共用的 ``sim_control.main_window.SimMainWindow``，不带任何微流控控件，也没有
    系统专用参数（``check_system_settings=None``）。

协作关系：
    上游：``start_flm.cmd``、IDE 调试器 → 调 ``main()``。
    下游：``systems/launcher.py``、``sim_control.main_window``（在工厂里延迟导入）。

维护要点：
    - 不 import 任何 ``systems.microfluidics`` 代码、``control_wangbo``、``mvsdk``；边界测试
      ``tests/flm/test_flm_window_boundary.py`` 在子进程里真正执行 ``main()`` 并检查。
    - 不要在模块顶层 import PyQt5 或主窗口：启动前检查拒绝时不能加载它们。
    - FLM 有了专用控件后，把窗口工厂换成 ``systems/flm/`` 下继承 ``SimMainWindow`` 的实现。
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from systems.launcher import LaunchContext

# 本文件位于 ``systems/flm/``，仓库根在向上两级。
REPO_ROOT = Path(__file__).resolve().parents[2]


def create_main_window(context: LaunchContext) -> Any:
    """创建 FLM 主窗口（共用的 ``SimMainWindow``）。启动前检查通过后才由启动流程调用。

    窗口用 ``context`` 里严格读取的配置（不再自己读），配置锁也交给窗口，由关窗流程在写盘线程退出后释放。
    另一套系统的本机配置路径按系统登记表交给窗口（``sim_control`` 不能 import ``systems``），Save 按路径拒绝覆盖它们。
    """
    from sim_control.main_window import SimMainWindow
    from systems import SYSTEMS

    foreign = {key: str(info.config_path) for key, info in SYSTEMS.items() if key != context.system.key}
    return SimMainWindow(
        config=context.config, config_lock=context.config_lock, foreign_config_paths=foreign,
        expected_red_laser_nm=context.system.red_laser_nm,
    )


def main(argv: Sequence[str] | None = None) -> int:
    """启动 FLM 系统的集成主界面，返回进程退出码（拒绝启动 2，确认框选“否” 1）。"""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from systems import FLM
    from systems.launcher import run

    return run(FLM, create_main_window, argv=argv, check_system_settings=None)


if __name__ == "__main__":
    raise SystemExit(main())
