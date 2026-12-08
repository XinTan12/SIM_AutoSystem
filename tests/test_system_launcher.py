"""两套系统共用启动流程（``systems/launcher.py``）的回归测试。

作用：
    用假的弹窗、假的主窗口工厂和假的事件循环验证启动顺序：
        - 拒绝启动：退出码 2，不调主窗口工厂，不设默认配置路径，不写文件；
        - 确认框选“否”：退出码 1，同样不调工厂、不写文件；
        - 通过：先整理文件、再把默认配置路径设成本系统配置、有提示才弹一次，
          最后创建主窗口并在标题末尾加系统名；
        - 文件整理出错：按拒绝处理。
    ``MessageBoxStartupUiTests`` 另测真实弹窗类：正文按纯文本显示、能用鼠标选中，确认框默认和 Esc 都是“否”。

协作关系：
    上游：``unittest``、``tempfile``；需要一个已存在的 ``QApplication``（offscreen）。
    下游：``systems.launcher``、``systems.startup``、``sim_control.config_store``。

维护要点：
    - 先创建 ``QApplication``，避免启动流程在测试进程里设置 High-DPI 属性、影响其它 UI 测试。
    - 每个测试结束都复位进程级默认配置路径。
    - 测真实弹窗时必须把 ``QMessageBox.exec_`` 换成假的：Windows 上 offscreen 平台一显示 ``QMessageBox``
      进程就会崩溃。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt  # noqa: E402
from PyQt5.QtWidgets import QApplication, QMessageBox  # noqa: E402

from sim_control.config_store import (  # noqa: E402
    DEFAULT_CONFIG_PATH,
    app_config_to_dict,
    default_config_path,
    load_app_config,
    set_default_config_path,
)
from sim_control.models import AppConfig  # noqa: E402
from systems import FLM, MICROFLUIDICS  # noqa: E402
from systems import launcher  # noqa: E402

MF_CONFIG = Path("systems/microfluidics/config/sim_control_config.json")
FLM_CONFIG = Path("systems/flm/config/sim_control_config.json")
OLD_CONFIG = Path("config/sim_control_config.json")
LAST_CONFIGURATION = Path("systems/microfluidics/control_wangbo/lastConfiguration.json")


class FakeUi:
    def __init__(self, answers: list[bool] | None = None) -> None:
        self.answers = list(answers or [])
        self.calls: list[tuple[str, str]] = []

    def refuse(self, title: str, message: str) -> None:
        self.calls.append(("refuse", message))

    def confirm(self, title: str, message: str) -> bool:
        self.calls.append(("confirm", message))
        return self.answers.pop(0)

    def inform(self, title: str, message: str) -> None:
        self.calls.append(("inform", message))

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.calls]


class FakeWindow:
    def __init__(self) -> None:
        self.title = "Intelligent Super-Resolution Imaging"
        self.shown = False
        # 创建窗口时记录当时生效的默认配置路径：主界面里无参的 load_app_config() 就读它。
        self.config_path_seen = default_config_path()

    def windowTitle(self) -> str:
        return self.title

    def setWindowTitle(self, title: str) -> None:
        self.title = title

    def show(self) -> None:
        self.shown = True


class LauncherTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.windows: list[FakeWindow] = []
        set_default_config_path(None)
        self.addCleanup(set_default_config_path, None)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, relpath: Path, payload: object) -> Path:
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(payload if isinstance(payload, str) else json.dumps(payload, indent=4), encoding="utf-8")
        return path

    def snapshot(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in sorted(self.root.rglob("*"))
            if path.is_file()
        }

    def factory(self) -> FakeWindow:
        window = FakeWindow()
        self.windows.append(window)
        return window

    def run_launcher(self, ui: FakeUi) -> int:
        return launcher.run(MICROFLUIDICS, self.factory, ui=ui, repo_root=self.root, exec_loop=lambda app: 7)

    def test_refusal_exits_with_2_without_creating_the_window(self):
        self.write(MF_CONFIG, app_config_to_dict(AppConfig(system="flm", red_laser_nm=647)))
        before = self.snapshot()
        ui = FakeUi()

        exit_code = self.run_launcher(ui)

        self.assertEqual(exit_code, launcher.EXIT_REFUSED)
        self.assertEqual(ui.kinds(), ["refuse"])
        self.assertEqual(self.windows, [])
        self.assertEqual(default_config_path(), DEFAULT_CONFIG_PATH)
        self.assertEqual(self.snapshot(), before)

    def test_declining_a_confirmation_exits_with_1_without_writing(self):
        self.write(MF_CONFIG, app_config_to_dict(AppConfig(system="microfluidics", red_laser_nm=638)))
        self.write(
            LAST_CONFIGURATION,
            {"sim_control": app_config_to_dict(AppConfig(system="microfluidics", red_laser_nm=647))},
        )
        before = self.snapshot()
        ui = FakeUi(answers=[False])

        exit_code = self.run_launcher(ui)

        self.assertEqual(exit_code, launcher.EXIT_DECLINED)
        self.assertEqual(ui.kinds(), ["confirm"])
        self.assertEqual(self.windows, [])
        self.assertEqual(default_config_path(), DEFAULT_CONFIG_PATH)
        self.assertEqual(self.snapshot(), before)

    def test_declining_a_new_default_config_exits_with_1_without_writing(self):
        # FLM 没有自己的配置，微流控路径上也只有微流控的配置：要新建默认配置，先问。
        self.write(MF_CONFIG, app_config_to_dict(AppConfig(system="microfluidics", red_laser_nm=638)))
        before = self.snapshot()
        ui = FakeUi(answers=[False])

        exit_code = launcher.run(FLM, self.factory, ui=ui, repo_root=self.root, exec_loop=lambda app: 7)

        self.assertEqual(exit_code, launcher.EXIT_DECLINED)
        self.assertEqual(ui.kinds(), ["confirm"])
        self.assertIn("默认配置", ui.calls[0][1])
        self.assertEqual(self.windows, [])
        self.assertFalse((self.root / FLM_CONFIG).exists())
        self.assertEqual(self.snapshot(), before)

    def test_accepting_a_new_default_config_creates_it_for_the_system(self):
        self.write(MF_CONFIG, app_config_to_dict(AppConfig(system="microfluidics", red_laser_nm=638)))
        ui = FakeUi(answers=[True])

        exit_code = launcher.run(FLM, self.factory, ui=ui, repo_root=self.root, exec_loop=lambda app: 7)

        self.assertEqual(exit_code, 7)
        self.assertEqual(ui.kinds(), ["confirm", "inform"])
        created = load_app_config(self.root / FLM_CONFIG)
        self.assertEqual((created.system, created.red_laser_nm), ("flm", 647))
        self.assertEqual(self.windows[0].config_path_seen, self.root / FLM_CONFIG)
        self.assertEqual(self.windows[0].title, "Intelligent Super-Resolution Imaging - SIM-FLM")

    def test_successful_start_sets_config_path_before_creating_the_window(self):
        self.write(MF_CONFIG, app_config_to_dict(AppConfig(system="microfluidics", red_laser_nm=638)))
        ui = FakeUi()

        exit_code = self.run_launcher(ui)

        self.assertEqual(exit_code, 7)
        self.assertEqual(ui.kinds(), [], "没有动作时不弹提示")
        self.assertEqual(len(self.windows), 1)
        window = self.windows[0]
        self.assertTrue(window.shown)
        self.assertEqual(window.title, "Intelligent Super-Resolution Imaging - SIM-Microfluidics")
        self.assertEqual(window.config_path_seen, self.root / MF_CONFIG)
        self.assertEqual(default_config_path(), self.root / MF_CONFIG)

    def test_file_actions_run_before_the_window_and_are_reported_once(self):
        old = self.write(OLD_CONFIG, app_config_to_dict(AppConfig(system="microfluidics", red_laser_nm=638)))
        ui = FakeUi()

        exit_code = self.run_launcher(ui)

        self.assertEqual(exit_code, 7)
        self.assertEqual(ui.kinds(), ["inform"])
        self.assertFalse(old.exists())
        self.assertTrue((self.root / MF_CONFIG).exists())
        self.assertEqual(len(self.windows), 1)

    def test_accepted_confirmation_continues_to_the_window(self):
        self.write(MF_CONFIG, app_config_to_dict(AppConfig(system="microfluidics", red_laser_nm=638)))
        self.write(
            LAST_CONFIGURATION,
            {"sim_control": app_config_to_dict(AppConfig(system="microfluidics", red_laser_nm=647))},
        )
        ui = FakeUi(answers=[True])

        exit_code = self.run_launcher(ui)

        self.assertEqual(exit_code, 7)
        self.assertEqual(ui.kinds(), ["confirm"])
        self.assertEqual(len(self.windows), 1)

    def test_failed_file_action_is_treated_as_refusal(self):
        self.write(OLD_CONFIG, app_config_to_dict(AppConfig(system="microfluidics", red_laser_nm=638)))
        ui = FakeUi()

        with mock.patch.object(launcher, "apply_startup_plan", side_effect=PermissionError("locked")):
            exit_code = self.run_launcher(ui)

        self.assertEqual(exit_code, launcher.EXIT_REFUSED)
        self.assertEqual(ui.kinds(), ["refuse"])
        self.assertIn("locked", ui.calls[0][1])
        self.assertEqual(self.windows, [])
        self.assertEqual(default_config_path(), DEFAULT_CONFIG_PATH)


class MessageBoxStartupUiTests(unittest.TestCase):
    """真实弹窗：正文按纯文本显示、能用鼠标选中复制；确认框默认“否”。

    ``exec_`` 换成假的，不弹出模态框：Windows 上 offscreen 平台一显示 ``QMessageBox`` 进程就会崩溃。
    """

    MESSAGE = '要加的这一行（照抄整行，末尾的逗号也要）：\n    "system": "flm",\n<不是 HTML>'

    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def show_with(self, answer: int, call) -> tuple[QMessageBox, object]:
        shown: list[QMessageBox] = []

        def fake_exec(box: QMessageBox) -> int:
            shown.append(box)
            return answer

        with mock.patch.object(QMessageBox, "exec_", fake_exec):
            result = call(launcher.MessageBoxStartupUi())
        self.assertEqual(len(shown), 1)
        return shown[0], result

    def assert_plain_selectable(self, box: QMessageBox, icon: QMessageBox.Icon) -> None:
        self.assertEqual(box.icon(), icon)
        self.assertEqual(box.text(), self.MESSAGE)
        self.assertEqual(box.textFormat(), Qt.PlainText)
        self.assertTrue(int(box.textInteractionFlags()) & int(Qt.TextSelectableByMouse))

    def test_refusal_text_can_be_selected_and_copied(self):
        box, _ = self.show_with(QMessageBox.Ok, lambda ui: ui.refuse("标题", self.MESSAGE))
        self.assert_plain_selectable(box, QMessageBox.Critical)

    def test_notice_text_can_be_selected_and_copied(self):
        box, _ = self.show_with(QMessageBox.Ok, lambda ui: ui.inform("标题", self.MESSAGE))
        self.assert_plain_selectable(box, QMessageBox.Information)

    def test_confirmation_defaults_to_no_and_maps_the_answer(self):
        box, answer = self.show_with(QMessageBox.No, lambda ui: ui.confirm("标题", self.MESSAGE))
        self.assert_plain_selectable(box, QMessageBox.Question)
        self.assertIs(box.defaultButton(), box.button(QMessageBox.No))
        self.assertIs(box.escapeButton(), box.button(QMessageBox.No))
        self.assertFalse(answer)

        _, answer = self.show_with(QMessageBox.Yes, lambda ui: ui.confirm("标题", self.MESSAGE))
        self.assertTrue(answer)


if __name__ == "__main__":
    unittest.main()
