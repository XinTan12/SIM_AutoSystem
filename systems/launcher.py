"""两套系统共用的 Qt 启动流程。

作用：
    ``systems/<key>/app.py`` 都调用 ``run(系统, 主窗口工厂)``，顺序固定为：
        1. 设 High-DPI 属性并创建 ``QApplication``（属性必须在创建之前设，否则 Qt 静默忽略）；
        2. 拿本系统配置文件的互斥量（``sim_control.config_lock``）：已被别的主界面、独立 SIM 采集 GUI
           或迁移命令持有 → 弹窗说明、退出码 2；
        3. 启动前检查（``systems/startup.py``）：拒绝 → 弹窗、退出码 2；
           逐个确认，任一选“否” → 退出码 1；两种情况都不写任何文件、不 import 主窗口；
        4. 执行检查给出的文件动作（没有配置且用户确认时新建），把进程级默认配置路径设成本系统的配置
           （主界面里无参的 ``load_app_config()`` 因此读本系统配置）；
        5. 调主窗口工厂（收到 ``LaunchContext``：严格读取的配置、持有中的锁），标题末尾加系统名，
           显示并进入事件循环。

协作关系：
    上游：``systems/microfluidics/app.py``、``systems/flm/app.py``。
    下游：``systems/startup.py``、``sim_control.config_lock``、``sim_control.config_store``、主窗口工厂。

维护要点：
    - 不在这里 import 任何系统专用代码；主窗口由入口以工厂函数传入。
    - 锁：每个提前返回的分支都先 ``release()``；工厂抛异常也先释放再抛出；事件循环返回后在 ``finally``
      里释放（幂等，窗口关闭时可能已先自己释放）。
    - 拿到锁之后读取、新建、``set_default_config_path`` 和交给窗口的 ``config_path`` 都用 ``ConfigLock.path``
      （拿锁时解析好的真实路径），不再按原路径解析第二次：符号链接在弹窗期间被改指也不会锁住 A、读写 B。
    - 弹窗经 ``StartupUi`` 注入，测试里换成假对象：真实模态框会阻塞测试，而且在 Windows 上，
      offscreen 平台一显示 ``QMessageBox`` 进程就会崩溃。
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from sim_control.cpp_runtime import preload_system_msvcp140

preload_system_msvcp140()  # 必须排在第一次导入 PyQt5 之前，原因见 sim_control/cpp_runtime.py

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QMessageBox

from sim_control.config_lock import ConfigLock, ConfigLockError, acquire_config_lock
from sim_control.config_store import StrictConfigError, set_default_config_path
from sim_control.models import AppConfig

from . import REPO_ROOT, SystemInfo
from .startup import apply_startup_plan, plan_startup

# 拒绝启动（配置没通过严格读取、文件读写失败、别的程序已在用这份配置）。
EXIT_REFUSED = 2
# 用户在确认框里选了“否”。
EXIT_DECLINED = 1


class StartupUi(Protocol):
    """启动检查用到的两种弹窗。"""

    def refuse(self, title: str, message: str) -> None: ...

    def confirm(self, title: str, message: str) -> bool: ...


class MessageBoxStartupUi:
    """用 ``QMessageBox`` 实现的弹窗；确认框默认按钮是“否”。

    正文一律按纯文本显示，并且可以用鼠标选中复制：拒绝弹窗里有要照抄的迁移命令和文件路径。``QMessageBox`` 的静态方法做不到这一点，所以自己构造。
    """

    def refuse(self, title: str, message: str) -> None:
        self._show(self._box(QMessageBox.Critical, title, message))

    def confirm(self, title: str, message: str) -> bool:
        box = self._box(QMessageBox.Question, title, message)
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        box.setEscapeButton(QMessageBox.No)  # Esc 和关闭窗口都按“否”处理
        return self._show(box) == QMessageBox.Yes

    @staticmethod
    def _box(icon: QMessageBox.Icon, title: str, message: str) -> QMessageBox:
        box = QMessageBox(icon, title, message)
        box.setTextFormat(Qt.PlainText)
        # 只开鼠标选中：不让正文抢键盘焦点，回车仍落在默认按钮上（确认框是“否”）。
        box.setTextInteractionFlags(Qt.TextSelectableByMouse)
        return box

    @staticmethod
    def _show(box: QMessageBox) -> int:
        return box.exec_()


@dataclass(frozen=True)
class LaunchContext:
    """启动检查通过后交给主窗口工厂的上下文。"""

    system: SystemInfo
    config_path: Path
    config: AppConfig  # 通过严格读取的本系统配置
    config_lock: ConfigLock  # 本进程持有的配置互斥量


def run(
    system: SystemInfo,
    window_factory: Callable[[LaunchContext], Any],
    *,
    argv: Sequence[str] | None = None,
    ui: StartupUi | None = None,
    repo_root: Path | None = None,
    exec_loop: Callable[[QApplication], int] | None = None,
    check_system_settings: Callable[[dict], list[str]] | None = None,
) -> int:
    """按固定顺序启动一套系统的集成主界面，返回进程退出码。

    ``ui``、``repo_root``、``exec_loop`` 只给测试注入用：分别替换弹窗、仓库根和事件循环。
    ``check_system_settings`` 是系统专用参数的检查函数（微流控的 51 项），传给启动检查。
    """
    app = QApplication.instance()
    if app is None:
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
        app = QApplication(list(argv) if argv is not None else sys.argv)
    ui = ui if ui is not None else MessageBoxStartupUi()
    title = f"{system.display_name} 启动检查"
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    config_path = system.config_path_in(root)

    try:
        config_lock = acquire_config_lock(config_path)
    except ConfigLockError as exc:
        ui.refuse(title, exc.message)
        return EXIT_REFUSED
    try:
        # 拿到锁之后一律用锁记下的真实路径：读取、新建、交给窗口的都是它，不再按原路径解析第二次。
        plan = plan_startup(
            system,
            repo_root=repo_root,
            check_system_settings=check_system_settings,
            config_path=config_lock.path,
        )
        if plan.refusal is not None:
            ui.refuse(title, plan.refusal)
            return EXIT_REFUSED
        for question in plan.confirmations:
            if not ui.confirm(title, question):
                return EXIT_DECLINED
        try:
            config = apply_startup_plan(plan, check_system_settings=check_system_settings)
        except StrictConfigError as exc:
            ui.refuse(title, f"{exc}\n\n请检查上面提到的文件后重新启动。")
            return EXIT_REFUSED
        except OSError as exc:
            ui.refuse(title, f"启动前处理配置文件时出错：{exc}\n\n请检查上面提到的文件后重新启动。")
            return EXIT_REFUSED
        set_default_config_path(plan.config_path)

        window = window_factory(LaunchContext(system, plan.config_path, config, config_lock))
        base_title = window.windowTitle()
        window.setWindowTitle(f"{base_title} - {system.display_name}" if base_title else system.display_name)
        window.show()
        return int(exec_loop(app) if exec_loop is not None else app.exec_())
    finally:
        config_lock.release()
