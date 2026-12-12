"""两套 SIM 系统的登记表。

作用：
    本仓库同时服务两套 SIM 显微系统，按 ``systems/<key>/`` 目录管理各自的入口、配置和专用代码：
        - ``microfluidics``：SIM-Microfluidics，第四路红光 638 nm，带微流控分选；
        - ``flm``：SIM-FLM，第四路红光 647 nm。
    两套共用的核心在 ``sim_control/``。这里登记每套系统的 key、显示名、配置文件位置（及它是否受 git
    跟踪）、启动脚本、红光波长，以及它的主界面使用的 ``lastConfiguration.json`` 位置。

    配置里的 ``system`` 字段决定“这份配置属于哪套系统”；``red_laser_nm`` 仍只表示第四路
    红光波长（2026-06-27 决策）。没有 ``system`` 的旧配置按红光推断：647 → flm，其余 → microfluidics。

协作关系：
    上游：``systems/<key>/app.py``（各系统入口）、``systems/startup.py``（启动前检查）、测试。
    下游：无（只用标准库）。

维护要点：
    - 新增系统时在这里登记，并新建 ``systems/<key>/app.py`` 与 ``start_<名字>.cmd``。
    - FLM 暂时沿用微流控的主界面，所以两套的 ``last_configuration_relpath`` 现在指向同一个文件；
      FLM 有了自己的主界面后改成它自己的位置。
    - ``sim_control/`` 不能 import 本包（共用核心不依赖系统专用代码），有边界测试钉住。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path, PurePosixPath

# 仓库根：本文件在 ``systems/`` 下，向上一级。
REPO_ROOT = Path(__file__).resolve().parent.parent

# 微流控主界面的 lastConfiguration.json（主界面按 ``Path(main.py).parent`` 读写它）。
_MICROFLUIDICS_LAST_CONFIGURATION = PurePosixPath("systems/microfluidics/control_wangbo/lastConfiguration.json")


@dataclass(frozen=True)
class SystemInfo:
    """一套 SIM 系统的登记信息；路径都相对仓库根记录，用 ``*_in(repo_root)`` 换成绝对路径。"""

    key: str
    display_name: str
    config_relpath: PurePosixPath
    last_configuration_relpath: PurePosixPath
    start_script: str
    red_laser_nm: int
    # 配置文件受 git 跟踪（仓库里有这份文件）；启动前检查接管它之后，据此提示能不能用 git checkout 还原。
    config_tracked: bool = False

    @property
    def config_path(self) -> Path:
        """本系统配置文件在当前仓库里的绝对路径。"""
        return self.config_path_in(REPO_ROOT)

    def config_path_in(self, repo_root: Path) -> Path:
        return Path(repo_root, *self.config_relpath.parts)

    def last_configuration_path_in(self, repo_root: Path) -> Path:
        return Path(repo_root, *self.last_configuration_relpath.parts)


MICROFLUIDICS = SystemInfo(
    key="microfluidics",
    display_name="SIM-Microfluidics",
    config_relpath=PurePosixPath("systems/microfluidics/config/sim_control_config.json"),
    last_configuration_relpath=_MICROFLUIDICS_LAST_CONFIGURATION,
    start_script="start_mf.cmd",
    red_laser_nm=638,
    config_tracked=True,
)

FLM = SystemInfo(
    key="flm",
    display_name="SIM-FLM",
    config_relpath=PurePosixPath("systems/flm/config/sim_control_config.json"),
    # 暂时沿用微流控主界面，因此与微流控共用同一个 lastConfiguration.json。
    last_configuration_relpath=_MICROFLUIDICS_LAST_CONFIGURATION,
    start_script="start_flm.cmd",
    red_laser_nm=647,
    # 本机首次启动时生成，不入库（.gitignore 忽略）。
    config_tracked=False,
)

SYSTEMS: dict[str, SystemInfo] = {info.key: info for info in (MICROFLUIDICS, FLM)}

__all__ = ["FLM", "MICROFLUIDICS", "REPO_ROOT", "SYSTEMS", "SystemInfo"]
