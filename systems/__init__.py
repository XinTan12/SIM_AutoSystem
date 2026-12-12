"""两套 SIM 系统的登记表。

作用：
    本仓库同时服务两套 SIM 显微系统，按 ``systems/<key>/`` 目录管理各自的入口、配置和专用代码：
        - ``microfluidics``：SIM-Microfluidics，第四路红光 638 nm，带微流控分选；
        - ``flm``：SIM-FLM，第四路红光 647 nm。
    两套共用的核心在 ``sim_control/``，两套的主界面都是共用的 ``SimMainWindow``（微流控在其上再加一列）。
    这里登记每套系统的 key、显示名、配置文件位置、默认模板位置、启动脚本和红光波长。

    每套系统各有一个本机配置 ``systems/<key>/config/sim_control_config.json``（git 不跟踪，``.gitignore``
    忽略）：SIM 设置、保存设置 ``save`` 和系统专用参数 ``system_settings`` 都在这一个文件里。微流控另有
    受 git 跟踪的默认模板 ``sim_control_config.default.json``，本机首次启动（没有本机配置）并经用户确认后
    用它新建；FLM 没有模板，新建时用代码默认值。

    配置里的 ``system`` 字段决定“这份配置属于哪套系统”；``red_laser_nm`` 仍只表示第四路
    红光波长（2026-06-27 决策）。

协作关系：
    上游：``systems/<key>/app.py``（各系统入口）、``systems/startup.py``（启动前检查）、测试。
    下游：无（只用标准库）。

维护要点：
    - 新增系统时在这里登记，并新建 ``systems/<key>/app.py`` 与 ``start_<名字>.cmd``。
    - ``sim_control/`` 不能 import 本包（共用核心不依赖系统专用代码），有边界测试钉住。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

# 仓库根：本文件在 ``systems/`` 下，向上一级。
REPO_ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class SystemInfo:
    """一套 SIM 系统的登记信息；路径都相对仓库根记录，用 ``*_in(repo_root)`` 换成绝对路径。"""

    key: str
    display_name: str
    config_relpath: PurePosixPath
    start_script: str
    red_laser_nm: int
    # 受 git 跟踪的默认模板：本机配置不存在、用户确认新建时用它；没有模板的系统（FLM）用代码默认值。
    default_template_relpath: PurePosixPath | None = None

    @property
    def config_path(self) -> Path:
        """本系统配置文件在当前仓库里的绝对路径。"""
        return self.config_path_in(REPO_ROOT)

    def config_path_in(self, repo_root: Path) -> Path:
        return Path(repo_root, *self.config_relpath.parts)

    def default_template_path_in(self, repo_root: Path) -> Path | None:
        """默认模板在给定仓库根下的绝对路径；没有模板（FLM）返回 ``None``。"""
        if self.default_template_relpath is None:
            return None
        return Path(repo_root, *self.default_template_relpath.parts)


MICROFLUIDICS = SystemInfo(
    key="microfluidics",
    display_name="SIM-Microfluidics",
    config_relpath=PurePosixPath("systems/microfluidics/config/sim_control_config.json"),
    start_script="start_mf.cmd",
    red_laser_nm=638,
    default_template_relpath=PurePosixPath("systems/microfluidics/config/sim_control_config.default.json"),
)

FLM = SystemInfo(
    key="flm",
    display_name="SIM-FLM",
    config_relpath=PurePosixPath("systems/flm/config/sim_control_config.json"),
    start_script="start_flm.cmd",
    red_laser_nm=647,
)

SYSTEMS: dict[str, SystemInfo] = {info.key: info for info in (MICROFLUIDICS, FLM)}

__all__ = ["FLM", "MICROFLUIDICS", "REPO_ROOT", "SYSTEMS", "SystemInfo"]
