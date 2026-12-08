"""两套系统共用的 Qt 启动流程。

作用：
    ``systems/<key>/app.py`` 都调用 ``run(系统, 主窗口工厂)``，顺序固定为：
        1. 设 High-DPI 属性并创建 ``QApplication``（属性必须在创建之前设，否则 Qt 静默忽略）；
        2. 启动前检查（``systems/startup.py``）：拒绝 → 弹窗、退出码 2；
           逐个确认，任一选“否” → 退出码 1；两种情况都不写任何文件、不 import 主窗口；
        3. 执行检查给出的文件动作，再把进程级默认配置路径设成本系统的配置
           （主界面里无参的 ``load_app_config()`` 因此读本系统配置）；有提示就弹一次；
        4. 调主窗口工厂创建主窗口，标题末尾加系统名，显示并进入事件循环。

协作关系：
    上游：``systems/microfluidics/app.py``、``systems/flm/app.py``。
    下游：``systems/startup.py``、``sim_control.config_store.set_default_config_path``、主窗口工厂。

维护要点：
    - 不在这里 import 任何系统专用代码；主窗口由入口以工厂函数传入。
    - 弹窗经 ``StartupUi`` 注入，测试里换成假对象：真实模态框会阻塞测试，而且在 Windows 上，
      offscreen 平台一显示 ``QMessageBox`` 进程就会崩溃。
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QMessageBox

from sim_control.config_store import set_default_config_path

from . import SystemInfo
from .startup import apply_startup_plan, plan_startup

# 拒绝启动（内容冲突、身份不符、文件读不了、文件整理失败）。
EXIT_REFUSED = 2
# 用户在确认框里选了“否”。
EXIT_DECLINED = 1


class StartupUi(Protocol):
    """启动检查用到的三种弹窗。"""

    def refuse(self, title: str, message: str) -> None: ...

    def confirm(self, title: str, message: str) -> bool: ...

    def inform(self, title: str, message: str) -> None: ...


class MessageBoxStartupUi:
    """用 ``QMessageBox`` 实现的弹窗；确认框默认按钮是“否”。

    正文一律按纯文本显示，并且可以用鼠标选中复制：拒绝弹窗里有要照抄进文件的那一行和文件路径，
    提示里有可以直接执行的 git 命令。``QMessageBox`` 的静态方法做不到这一点，所以自己构造。
    """

    def refuse(self, title: str, message: str) -> None:
        self._show(self._box(QMessageBox.Critical, title, message))

    def confirm(self, title: str, message: str) -> bool:
        box = self._box(QMessageBox.Question, title, message)
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        box.setEscapeButton(QMessageBox.No)  # Esc 和关闭窗口都按“否”处理
        return self._show(box) == QMessageBox.Yes

    def inform(self, title: str, message: str) -> None:
        self._show(self._box(QMessageBox.Information, title, message))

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


def run(
    system: SystemInfo,
    window_factory: Callable[[], Any],
    *,
    argv: Sequence[str] | None = None,
    ui: StartupUi | None = None,
    repo_root: Path | None = None,
    exec_loop: Callable[[QApplication], int] | None = None,
) -> int:
    """按固定顺序启动一套系统的集成主界面，返回进程退出码。

    ``ui``、``repo_root``、``exec_loop`` 只给测试注入用：分别替换弹窗、仓库根和事件循环。
    """
    app = QApplication.instance()
    if app is None:
        QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
        QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
        app = QApplication(list(argv) if argv is not None else sys.argv)
    ui = ui if ui is not None else MessageBoxStartupUi()
    title = f"{system.display_name} 启动检查"

    plan = plan_startup(system, repo_root=repo_root)
    if plan.refusal is not None:
        ui.refuse(title, plan.refusal)
        return EXIT_REFUSED
    for question in plan.confirmations:
        if not ui.confirm(title, question):
            return EXIT_DECLINED

    try:
        notices = apply_startup_plan(plan)
    except OSError as exc:
        ui.refuse(
            title,
            f"启动前整理配置文件时出错：{exc}\n\n请检查上面提到的文件后重新启动。",
        )
        return EXIT_REFUSED
    set_default_config_path(plan.config_path)
    if notices:
        ui.inform(title, "\n\n".join(notices))

    window = window_factory()
    base_title = window.windowTitle()
    window.setWindowTitle(f"{base_title} - {system.display_name}" if base_title else system.display_name)
    window.show()
    return int(exec_loop(app) if exec_loop is not None else app.exec_())
