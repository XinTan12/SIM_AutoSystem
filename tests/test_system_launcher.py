"""两套系统共用启动流程（``systems/launcher.py``）的回归测试。

作用：
    用假的弹窗、假的主窗口工厂、假的事件循环和假的互斥量接口验证启动顺序：
        - 先拿本系统配置的互斥量，再做启动检查；已被持有（第二个实例）：拒绝、退出码 2，不检查、
          不调窗口工厂、不写文件；
        - 拒绝启动：退出码 2；确认框选“否”：退出码 1；两种都不调工厂、不设默认配置路径、不写文件
          （首次启动选“否”不建配置文件夹、不留临时文件），锁已释放；
        - 新建配置：选“是”后微流控用模板、FLM 用代码默认值，新建出错（``OSError``、模板没通过严格读取）
          按拒绝处理；
        - 通过：把默认配置路径设成本系统配置，再把 ``LaunchContext``（严格读取的配置、持有中的锁）交给
          工厂，标题末尾加系统名；事件循环返回后释放锁；工厂抛异常也释放锁再抛出；
        - ``check_system_settings`` 传到了启动检查。
    ``MessageBoxStartupUiTests`` 另测真实弹窗类：正文按纯文本显示、能用鼠标选中，确认框默认和 Esc 都是“否”。

协作关系：
    上游：``unittest``、``tempfile``；需要一个已存在的 ``QApplication``（offscreen）。
    下游：``systems.launcher``、``systems.startup``、``sim_control.config_store``、``sim_control.config_lock``。

维护要点：
    - 先创建 ``QApplication``，避免启动流程在测试进程里设置 High-DPI 属性、影响其它 UI 测试。
    - 每个测试结束都复位进程级默认配置路径。
    - 互斥量用 ``FakeNamedMutexes`` 替换 ``config_lock._kernel32_api``：按名字计数打开的句柄，同 Windows
      命名互斥量“有句柄开着就存在”的语义，可以直接看锁有没有放掉。
    - 测真实弹窗时必须把 ``QMessageBox.exec_`` 换成假的：Windows 上 offscreen 平台一显示 ``QMessageBox``
      进程就会崩溃。
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt  # noqa: E402
from PyQt5.QtWidgets import QApplication, QMessageBox  # noqa: E402

from sim_control import config_lock  # noqa: E402
from sim_control.config_lock import acquire_config_lock, config_lock_name  # noqa: E402
from sim_control.config_store import (  # noqa: E402
    DEFAULT_CONFIG_PATH,
    app_config_to_dict,
    default_config_path,
    load_app_config_strict,
    set_default_config_path,
)
from sim_control.models import AppConfig, BackendConfig  # noqa: E402
from systems import FLM, MICROFLUIDICS  # noqa: E402
from systems import launcher  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MF_CONFIG = Path("systems/microfluidics/config/sim_control_config.json")
MF_TEMPLATE = Path("systems/microfluidics/config/sim_control_config.default.json")
FLM_CONFIG = Path("systems/flm/config/sim_control_config.json")
ERROR_ALREADY_EXISTS = 183


def payload(system: str, red_laser_nm: int, **fields) -> dict:
    """一份能通过严格读取的 v25 配置。"""
    config = AppConfig(system=system, red_laser_nm=red_laser_nm, backend=BackendConfig(simulation_mode=True), **fields)
    return json.loads(json.dumps(app_config_to_dict(config)))


class FakeNamedMutexes:
    """kernel32 替身：按名字数打开的句柄。名字已有句柄开着时，新句柄照样给，``GetLastError()`` 是 183。"""

    def __init__(self) -> None:
        self._next_handle = 100
        self._names: dict[int, str] = {}

    def create_mutex(self, name: str) -> tuple[int | None, int]:
        already = name in self._names.values()
        self._next_handle += 1
        self._names[self._next_handle] = name
        return self._next_handle, ERROR_ALREADY_EXISTS if already else 0

    def close_handle(self, handle: int) -> None:
        del self._names[handle]

    def open_handles(self, path: Path) -> int:
        name = config_lock_name(path)
        return sum(1 for value in self._names.values() if value == name)


class FakeUi:
    def __init__(self, answers: list[bool] | None = None) -> None:
        self.answers = list(answers or [])
        self.calls: list[tuple[str, str]] = []

    def refuse(self, title: str, message: str) -> None:
        self.calls.append(("refuse", message))

    def confirm(self, title: str, message: str) -> bool:
        self.calls.append(("confirm", message))
        return self.answers.pop(0)

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.calls]


class FakeWindow:
    def __init__(self, context: launcher.LaunchContext) -> None:
        self.context = context
        self.title = "Intelligent Super-Resolution Imaging"
        self.shown = False
        # 创建窗口时记录当时的状态：默认配置路径（主界面里无参的 load_app_config() 读它）和锁。
        self.config_path_seen = default_config_path()
        self.lock_held_at_creation = context.config_lock.held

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
        self.mutexes = FakeNamedMutexes()
        patcher = mock.patch.object(config_lock, "_kernel32_api", lambda: self.mutexes)
        patcher.start()
        self.addCleanup(patcher.stop)
        set_default_config_path(None)
        self.addCleanup(set_default_config_path, None)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, relpath: Path, content: object) -> Path:
        path = self.root / relpath
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content, indent=2), encoding="utf-8")
        return path

    def copy_template(self) -> Path:
        target = self.root / MF_TEMPLATE
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PROJECT_ROOT / MF_TEMPLATE, target)
        return target

    def snapshot(self) -> dict[str, bytes | None]:
        """所有文件和文件夹（文件夹记为 None）。"""
        return {
            path.relative_to(self.root).as_posix(): (path.read_bytes() if path.is_file() else None)
            for path in sorted(self.root.rglob("*"))
        }

    def factory(self, context: launcher.LaunchContext) -> FakeWindow:
        window = FakeWindow(context)
        self.windows.append(window)
        return window

    def run_launcher(self, system, ui: FakeUi, **kwargs) -> int:
        kwargs.setdefault("exec_loop", lambda app: 7)
        return launcher.run(system, self.factory, ui=ui, repo_root=self.root, **kwargs)

    def assert_lock_released(self, relpath: Path) -> None:
        self.assertEqual(self.mutexes.open_handles(self.root / relpath), 0, "锁没有放掉")

    def assert_not_started(self, before: dict) -> None:
        self.assertEqual(self.windows, [])
        self.assertEqual(default_config_path(), DEFAULT_CONFIG_PATH)
        self.assertEqual(self.snapshot(), before)

    def test_second_instance_is_refused_before_the_startup_check(self):
        self.write(MF_CONFIG, payload("microfluidics", 638))
        before = self.snapshot()
        held = acquire_config_lock(self.root / MF_CONFIG)
        self.addCleanup(held.release)
        ui = FakeUi()

        with mock.patch.object(launcher, "plan_startup") as plan_startup:
            exit_code = self.run_launcher(MICROFLUIDICS, ui)

        self.assertEqual(exit_code, launcher.EXIT_REFUSED)
        self.assertEqual(ui.kinds(), ["refuse"])
        self.assertIn("已有主界面", ui.calls[0][1])
        plan_startup.assert_not_called()
        self.assert_not_started(before)
        # 第一个实例的锁不受影响：只剩它那一个句柄。
        self.assertTrue(held.held)
        self.assertEqual(self.mutexes.open_handles(self.root / MF_CONFIG), 1)

    def test_lock_is_taken_before_the_startup_check(self):
        self.write(FLM_CONFIG, payload("flm", 647))
        seen: list[int] = []
        real_plan = launcher.plan_startup

        def plan_while_locked(*args, **kwargs):
            seen.append(self.mutexes.open_handles(self.root / FLM_CONFIG))
            return real_plan(*args, **kwargs)

        with mock.patch.object(launcher, "plan_startup", side_effect=plan_while_locked):
            exit_code = self.run_launcher(FLM, FakeUi())

        self.assertEqual(exit_code, 7)
        self.assertEqual(seen, [1])

    def test_refusal_exits_with_2_without_window_or_writes_and_releases_the_lock(self):
        self.write(MF_CONFIG, payload("flm", 647))
        before = self.snapshot()
        ui = FakeUi()

        exit_code = self.run_launcher(MICROFLUIDICS, ui)

        self.assertEqual(exit_code, launcher.EXIT_REFUSED)
        self.assertEqual(ui.kinds(), ["refuse"])
        self.assertIn("配置属于另一套系统", ui.calls[0][1])
        self.assert_not_started(before)
        self.assert_lock_released(MF_CONFIG)

    def test_declining_a_new_config_exits_with_1_and_leaves_nothing_behind(self):
        before = self.snapshot()
        ui = FakeUi(answers=[False])

        exit_code = self.run_launcher(FLM, ui)

        self.assertEqual(exit_code, launcher.EXIT_DECLINED)
        self.assertEqual(ui.kinds(), ["confirm"])
        self.assertIn("迁移命令", ui.calls[0][1])
        self.assert_not_started(before)
        self.assertEqual(before, {}, "没有新建配置文件夹，也没有临时文件")
        self.assert_lock_released(FLM_CONFIG)

    def test_declining_the_red_laser_confirmation_exits_with_1(self):
        self.write(MF_CONFIG, payload("microfluidics", 647, selected_laser_nm=647))
        before = self.snapshot()
        ui = FakeUi(answers=[False])

        exit_code = self.run_launcher(MICROFLUIDICS, ui)

        self.assertEqual(exit_code, launcher.EXIT_DECLINED)
        self.assertEqual(ui.kinds(), ["confirm"])
        self.assertIn("647 nm", ui.calls[0][1])
        self.assert_not_started(before)
        self.assert_lock_released(MF_CONFIG)

    def test_accepted_red_laser_confirmation_continues_to_the_window(self):
        self.write(MF_CONFIG, payload("microfluidics", 647, selected_laser_nm=647))
        ui = FakeUi(answers=[True])

        exit_code = self.run_launcher(MICROFLUIDICS, ui)

        self.assertEqual(exit_code, 7)
        self.assertEqual(ui.kinds(), ["confirm"])
        self.assertEqual(len(self.windows), 1)
        self.assertEqual(self.windows[0].context.config.red_laser_nm, 647)

    def test_accepting_a_new_flm_config_creates_it_from_code_defaults(self):
        ui = FakeUi(answers=[True])

        exit_code = self.run_launcher(FLM, ui)

        self.assertEqual(exit_code, 7)
        self.assertEqual(ui.kinds(), ["confirm"], "新建后不再弹提示")
        config_path = self.root / FLM_CONFIG
        on_disk = load_app_config_strict(config_path, system="flm")
        self.assertEqual((on_disk.system, on_disk.red_laser_nm), ("flm", 647))
        window = self.windows[0]
        self.assertEqual(app_config_to_dict(window.context.config), app_config_to_dict(on_disk))
        # 拿锁之后窗口拿到的是锁记下的真实路径（照 realpath 比较，临时目录路径本身不一定是规范形式）
        self.assertEqual(window.config_path_seen, Path(os.path.realpath(config_path)))
        self.assertEqual(window.title, "Intelligent Super-Resolution Imaging - SIM-FLM")
        self.assertEqual([path.name for path in config_path.parent.iterdir()], ["sim_control_config.json"])
        self.assert_lock_released(FLM_CONFIG)

    def test_accepting_a_new_microfluidics_config_uses_the_template(self):
        template = self.copy_template()
        ui = FakeUi(answers=[True])

        exit_code = self.run_launcher(MICROFLUIDICS, ui)

        self.assertEqual(exit_code, 7)
        self.assertIn("模板", ui.calls[0][1])
        self.assertEqual(
            json.loads((self.root / MF_CONFIG).read_text(encoding="utf-8")),
            json.loads(template.read_text(encoding="utf-8")),
        )
        self.assertEqual(self.windows[0].context.config.system, "microfluidics")

    def test_successful_start_passes_strict_config_and_held_lock_to_the_factory(self):
        raw = payload("microfluidics", 638, system_settings={"k": [1, 2]})
        config_path = self.write(MF_CONFIG, raw)
        before = self.snapshot()
        lock_during_loop: list[int] = []
        ui = FakeUi()

        def exec_loop(app):
            lock_during_loop.append(self.mutexes.open_handles(config_path))
            return 7

        exit_code = self.run_launcher(MICROFLUIDICS, ui, exec_loop=exec_loop)

        self.assertEqual(exit_code, 7)
        self.assertEqual(ui.kinds(), [])
        self.assertEqual(len(self.windows), 1)
        window = self.windows[0]
        context = window.context
        self.assertIs(context.system, MICROFLUIDICS)
        pinned = Path(os.path.realpath(config_path))  # 拿锁之后用的固定路径
        self.assertEqual(context.config_path, pinned)
        self.assertEqual(json.loads(json.dumps(app_config_to_dict(context.config))), raw)
        self.assertEqual(context.config.config_path, str(pinned))
        self.assertTrue(window.lock_held_at_creation)
        self.assertEqual(context.config_lock.path, pinned)
        self.assertEqual(lock_during_loop, [1])
        self.assertTrue(window.shown)
        self.assertEqual(window.title, "Intelligent Super-Resolution Imaging - SIM-Microfluidics")
        self.assertEqual(window.config_path_seen, pinned)
        self.assertEqual(default_config_path(), pinned)
        # 事件循环返回后释放锁；启动本身不写文件。
        self.assertFalse(context.config_lock.held)
        self.assert_lock_released(MF_CONFIG)
        self.assertEqual(self.snapshot(), before)

    def test_check_system_settings_reaches_the_startup_check(self):
        self.write(MF_CONFIG, payload("microfluidics", 638, system_settings={"size": 0}))
        seen: list[dict] = []

        def check(settings: dict) -> list[str]:
            seen.append(settings)
            return ["size = 0，不合格"] if settings.get("size") == 0 else []

        before = self.snapshot()
        ui = FakeUi()
        exit_code = self.run_launcher(MICROFLUIDICS, ui, check_system_settings=check)

        self.assertEqual(exit_code, launcher.EXIT_REFUSED)
        self.assertEqual(seen, [{"size": 0}])
        self.assertIn("size = 0，不合格", ui.calls[0][1])
        self.assert_not_started(before)
        self.assert_lock_released(MF_CONFIG)

        self.write(MF_CONFIG, payload("microfluidics", 638, system_settings={"size": 3}))
        self.assertEqual(self.run_launcher(MICROFLUIDICS, FakeUi(), check_system_settings=check), 7)
        self.assertEqual(seen[-1], {"size": 3})

    def test_failed_creation_is_refused_and_releases_the_lock(self):
        ui = FakeUi(answers=[True])

        with mock.patch.object(launcher, "apply_startup_plan", side_effect=PermissionError("locked")):
            exit_code = self.run_launcher(FLM, ui)

        self.assertEqual(exit_code, launcher.EXIT_REFUSED)
        self.assertEqual(ui.kinds(), ["confirm", "refuse"])
        self.assertIn("locked", ui.calls[1][1])
        self.assert_not_started({})
        self.assert_lock_released(FLM_CONFIG)

    def test_template_failing_strict_read_is_refused_without_creating_the_config(self):
        broken = payload("microfluidics", 638)
        broken["config_version"] = 24
        self.write(MF_TEMPLATE, broken)
        before = self.snapshot()
        ui = FakeUi(answers=[True])

        exit_code = self.run_launcher(MICROFLUIDICS, ui)

        self.assertEqual(exit_code, launcher.EXIT_REFUSED)
        self.assertEqual(ui.kinds(), ["confirm", "refuse"])
        self.assertIn("配置版本过旧", ui.calls[1][1])
        self.assertIn("sim_control_config.default.json", ui.calls[1][1])
        self.assert_not_started(before)
        self.assert_lock_released(MF_CONFIG)

    def test_window_factory_exception_releases_the_lock_and_propagates(self):
        self.write(FLM_CONFIG, payload("flm", 647))

        def broken_factory(context):
            raise RuntimeError("window failed")

        with self.assertRaisesRegex(RuntimeError, "window failed"):
            launcher.run(FLM, broken_factory, ui=FakeUi(), repo_root=self.root, exec_loop=lambda app: 7)

        self.assert_lock_released(FLM_CONFIG)

    def test_event_loop_exception_still_releases_the_lock(self):
        self.write(FLM_CONFIG, payload("flm", 647))

        def broken_loop(app):
            raise RuntimeError("loop failed")

        with self.assertRaisesRegex(RuntimeError, "loop failed"):
            self.run_launcher(FLM, FakeUi(), exec_loop=broken_loop)

        self.assert_lock_released(FLM_CONFIG)


class MessageBoxStartupUiTests(unittest.TestCase):
    """真实弹窗：正文按纯文本显示、能用鼠标选中复制；确认框默认“否”。

    ``exec_`` 换成假的，不弹出模态框：Windows 上 offscreen 平台一显示 ``QMessageBox`` 进程就会崩溃。
    """

    MESSAGE = '迁移命令（照抄这一行）：\n    .\\.venv\\Scripts\\python.exe -m systems.migrate_settings\n<不是 HTML>'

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
