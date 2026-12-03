"""微流控系统（SIM-Microfluidics）专用测试。

这里的测试依赖 ``systems/microfluidics/`` 下的代码（主界面 ``control_wangbo/`` 与入口 ``app.py``）。
导入本包时统一把三个目录放进 ``sys.path``：

- ``systems/microfluidics/control_wangbo/``：``main.py`` 用扁平 import 加载同目录模块
  （``MCUTriggerThread``、``mvsdk``、``CellSorting_ui`` 等）；
- ``systems/microfluidics/``：让 ``control_wangbo`` 作为顶层包名可导入（全仓库只用这一个名字，
  不用 ``systems.microfluidics.control_wangbo``，否则同一文件会以两个模块名各加载一次）；
- 仓库根：``sim_control`` 等共用核心。

``systems/microfluidics`` 排在仓库根之前：``control_wangbo`` 没有 ``__init__.py``，是命名空间包，
仓库根下若残留旧 ``control_wangbo/`` 目录，排在前面的目录先被搜索。
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MICROFLUIDICS_ROOT = REPO_ROOT / "systems" / "microfluidics"
CONTROL_ROOT = MICROFLUIDICS_ROOT / "control_wangbo"

# 依次插到最前面，最终顺序为 control_wangbo/ → systems/microfluidics → 仓库根；已在 sys.path 里的不重复插。
for _path in (REPO_ROOT, MICROFLUIDICS_ROOT, CONTROL_ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))
