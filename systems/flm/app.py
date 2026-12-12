"""FLM 系统（SIM-FLM，第四路红光 647 nm）的集成 GUI 启动入口。

作用：
    ``start_flm.cmd`` 用 ``python -m systems.flm.app`` 进入。启动前检查、配置路径
    （``systems/flm/config/sim_control_config.json``）和窗口标题都按 FLM 处理；
    FLM 专用的主界面还没有，暂时沿用微流控的集成主界面（``systems/microfluidics/control_wangbo``）。

协作关系：
    上游：``start_flm.cmd``、IDE 调试器 → 调 ``main()``。
    下游：``systems/launcher.py``；主窗口工厂暂时用 ``systems.microfluidics.app.create_main_window``。

维护要点：
    - FLM 有了自己的主界面后，把 ``main()`` 里的窗口工厂换成 ``systems/flm/`` 下的实现，
      并同步修改 ``systems/__init__.py`` 里 FLM 的 ``last_configuration_relpath``。
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from pathlib import Path

# 本文件位于 ``systems/flm/``，仓库根在向上两级。
REPO_ROOT = Path(__file__).resolve().parents[2]


def main(argv: Sequence[str] | None = None) -> int:
    """启动 FLM 系统的集成主界面，返回进程退出码（拒绝启动 2，确认框选“否” 1）。"""
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from systems import FLM
    from systems.launcher import run

    # 暂时沿用微流控主界面。
    from systems.microfluidics.app import create_main_window

    return run(FLM, create_main_window, argv=argv)


if __name__ == "__main__":
    raise SystemExit(main())
