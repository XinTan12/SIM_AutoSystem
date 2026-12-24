"""独立 SIM 采集 GUI 的命令行入口。

作用：
    本文件用于**单独**启动 ``SimControlWindow``，便于在不打开项目集成主界面的
    情况下调试 SIM 采集链路：相机配置、
    SLM Running Order、NI USB-6423 波形输出、9 帧采集与预览等。
    它与各系统入口 ``systems/<系统>/app.py``（``start_mf.cmd`` / ``start_flm.cmd``）的核心差异是：
    后者启动集成主界面，本入口只启动独立 SIM 采集窗口 ``SimControlWindow``。

协作关系：
    上游：``python -m sim_control.sim_acquisition_app --config <path>`` 命令行。
    下游：``sim_control.gui.SimControlWindow`` 主窗口（承载所有 SIM UI 与
          控制器交互）。
    相关：
        - ``systems/<系统>/app.py``：项目集成主界面入口（``start_mf.cmd`` / ``start_flm.cmd``）。
        - 各系统的配置文件：微流控 ``systems/microfluidics/config/sim_control_config.json``，
          FLM ``systems/flm/config/sim_control_config.json``。

关键概念：
    - 命令行参数 ``--config``：**必填**，显式指定本次使用的配置 JSON。两套系统各有配置，
      本入口属于共用核心、不经各系统入口的启动前检查，所以不再默认回落到某一套系统的配置。
    - 配置文件必须已存在：``--config`` 指向的文件不存在时打印说明并以退出码 2 返回，不新建配置。
      否则窗口会在该路径新建一份 ``system`` 为微流控的默认配置；落在 FLM 路径上时，之后
      ``start_flm.cmd`` 会拒绝启动。
    - 先拿配置互斥量、再严格读取（``load_app_config_strict``，不指定系统，只要求 ``system`` 是合法的非空字符串）：
      已有主界面或另一个独立 GUI 在用这份配置、或配置没通过严格读取（版本过旧等）→ 打印原因、返回 2；
      通过后把读到的配置交给 ``SimControlWindow(config_path=..., config=...)``，锁持有到事件循环结束。
    - 旧位置 ``config/sim_control_config.json``：两套系统拆分后已不再使用。``--config``
      指向它且文件不存在时，说明里改为列出两套系统的新位置。

维护要点：
    - 入口必须保持轻量：不要在 ``main()`` 中执行硬件 SDK 连接、文件 IO 或
      耗时初始化；这些应留给 ``SimControlWindow`` 或 ``SimAcquisitionController``。
    - 配置存在性检查、拿锁和严格读取必须放在创建 ``QApplication`` / 窗口之前（窗口加载配置时会在缺失
      路径新建默认配置）。
    - 与集成主界面入口一致，High-DPI 属性必须在 ``QApplication`` 实例化之前设置，
      否则会被 Qt 忽略。
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

from .cpp_runtime import preload_system_msvcp140

preload_system_msvcp140()  # 必须排在第一次导入 PyQt5 之前，原因见 cpp_runtime.py

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication

from .config_lock import ConfigLockError, acquire_config_lock
from .config_store import APP_ROOT, StrictConfigError, load_app_config_strict
from .gui import SimControlWindow


# 两套系统拆分前的配置位置（``<仓库根>/config/sim_control_config.json``），现已不再使用。
RETIRED_CONFIG_PATH = APP_ROOT / "config" / "sim_control_config.json"
# ``--config`` 指向旧位置且文件不存在时打印的说明（Windows 写法，方便直接复制到命令行）。
RETIRED_CONFIG_MESSAGE = (
    "该路径已不再使用：微流控用 systems\\microfluidics\\config\\sim_control_config.json，"
    "FLM 用 systems\\flm\\config\\sim_control_config.json"
)
# ``--config`` 指向旧位置以外、不存在的文件时打印的说明。
MISSING_CONFIG_MESSAGE = (
    "独立 SIM 采集窗口不新建配置。请检查路径；这台机器还没有本系统的配置时，先用本系统的入口"
    "（微流控 start_mf.cmd，FLM start_flm.cmd）启动一次集成主界面，由启动前检查确认后新建；"
    "原来有设置的话，按 README 的更新步骤运行迁移命令导入。"
)


def _config_path_argument(value: str) -> str:
    """``--config`` 的取值检查：空字符串不算给了配置（否则窗口会悄悄回落到默认配置）。"""
    if not value.strip():
        raise argparse.ArgumentTypeError("--config 不能为空，请指定本系统的配置 JSON 路径。")
    return value


def parse_args() -> argparse.Namespace:
    """解析命令行参数，得到本次启动要使用的配置文件路径。

    返回：
        ``argparse.Namespace``，包含 ``config`` 字符串字段。
        ``--config`` 必填；缺失或为空时 argparse 打印用法并以退出码 2 结束进程。
    """
    # 1) 构建 argparse 解析器：只暴露一个参数 ``--config``，保持调试入口极简。
    parser = argparse.ArgumentParser(description="Launch the standalone SIM acquisition window.")
    # 2) ``--config`` 必填：两套系统各有配置，不再默认指向某一套。
    parser.add_argument(
        "--config",
        required=True,
        type=_config_path_argument,
        help=(
            "Path to the SIM control JSON config file, e.g. "
            "systems\\microfluidics\\config\\sim_control_config.json or "
            "systems\\flm\\config\\sim_control_config.json."
        ),
    )
    # 3) 命中 ``--help`` 时由 argparse 直接打印帮助并退出；否则返回参数命名空间。
    return parser.parse_args()


def _is_retired_config_path(config_arg: str) -> bool:
    """``--config`` 是否指向旧位置 ``<仓库根>/config/sim_control_config.json``（resolve 后比较）。"""
    return Path(config_arg).resolve() == RETIRED_CONFIG_PATH.resolve()


def _strict_failure_hint(error: StrictConfigError) -> str:
    """严格读取没通过时，在原因后面补一句怎么办（``str(error)`` 已有标题和逐条原因）。"""
    if error.kind == "too_old":
        return (
            "这是旧版本的配置：先把它和对应的 lastConfiguration.json 复制到仓库外备份，再按 README 的更新步骤运行"
            r"迁移命令 .\.venv\Scripts\python.exe -m systems.migrate_settings --system <系统> "
            "--config <备份的配置> --last <备份的 lastConfiguration.json>（先预览，确认后加 --write）。"
        )
    if error.kind == "too_new":
        return "请先更新代码再打开这份配置。"
    if error.kind == "link":
        return "配置文件路径在启动过程中变成了符号链接，为避免读写到别处，已拒绝启动；请确认它没有被移动或替换后再启动。"
    return "请照上面的原因改好这份配置文件后再启动。"


def main() -> int:
    """解析配置参数，创建 ``QApplication`` 并显示独立 SIM 采集窗口。

    返回：
        Qt 事件循环的退出码，由 ``raise SystemExit(main())`` 转给操作系统；
        配置文件不存在、配置锁被别的程序持有、或配置没通过严格读取时返回 2（不创建任何文件和窗口）。

    副作用：
        - 拿这份配置的互斥量，事件循环返回后（或建窗口出错时）释放。
        - 设置进程级 Qt High-DPI 属性。
        - 创建 ``QApplication`` 与 ``SimControlWindow``，进入事件循环阻塞当前线程。
    """
    # 1) 先解析参数，拿到本次要用的配置路径；任何后续步骤都依赖它。
    args = parse_args()
    # 2) 配置文件必须已存在：不存在就说明并返回 2（指向已停用的旧位置时列出两套系统的新位置）。
    #    必须在创建 QApplication / 窗口之前，免得窗口在缺失路径新建一份微流控身份的默认配置。
    if not Path(args.config).is_file():
        hint = RETIRED_CONFIG_MESSAGE if _is_retired_config_path(args.config) else MISSING_CONFIG_MESSAGE
        print(f"--config 指向的配置文件不存在：{args.config}\n{hint}", file=sys.stderr)
        return 2
    # 3) 路径只在拿锁时解析一次：互斥量按 realpath 命名，拿锁函数把解析结果记在 ``config_lock.path``。入口不再
    #    自己先解析一次再交给它（两次解析可能得到不同结果，窗口就会绑定 A 而持有 B 的锁）：直接把 ``args.config``
    #    交给拿锁函数，之后严格读取（固定路径，不跟随末级链接）和 ``SimControlWindow(config_path=...)`` 都用
    #    ``config_lock.path``；每次保存（``save_app_config(self.config, self.config.config_path)``）也跟着
    #    ``config_path`` 走，写入到的就是锁住的文件。给用户看的提示（不存在、旧位置、没通过检查）仍写他传入的路径 ``args.config``。
    try:
        config_lock = acquire_config_lock(args.config)
    except ConfigLockError as exc:
        print(exc.message, file=sys.stderr)
        return 2
    config_path = os.fspath(config_lock.path)
    try:
        # 4) 严格读取：不指定系统（只要求 ``system`` 合法），没有系统专用参数检查；不合格就说明原因和怎么办。
        try:
            config = load_app_config_strict(config_path, pinned=True)
        except StrictConfigError as exc:
            exc.path = args.config  # 提示里写用户传入的路径，不写解析后的真实路径
            print(f"{exc}\n{_strict_failure_hint(exc)}", file=sys.stderr)
            return 2
        # 5) 与集成主界面入口一致：High-DPI 属性必须先于 QApplication 创建。
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
        # 6) 创建 QApplication 后立即实例化主窗口，把已读到的配置交给它。
        app = QApplication(sys.argv)
        window = SimControlWindow(config_path=config_path, config=config)
        window.show()
        # 7) 进入 Qt 事件循环；返回值通常是 0（正常退出）或非 0（异常退出）。
        return app.exec_()
    finally:
        config_lock.release()


if __name__ == "__main__":
    # 直接命令行运行时，把 ``main()`` 返回值作为进程退出码交回操作系统。
    raise SystemExit(main())
