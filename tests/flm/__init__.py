"""SIM-FLM 专用测试。

导入本包时把仓库根放进 ``sys.path``，以便 ``import systems.flm``。FLM 暂时沿用微流控主界面，
这里的测试只验证 FLM 入口本身（不创建主窗口）。
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
