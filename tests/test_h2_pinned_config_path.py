"""集成启动在拿锁之后用同一个固定目标的回归测试（第二步 codex 第 2 轮第 2 条）。

作用：
    配置路径是符号链接时，``acquire_config_lock`` 按真实路径命名互斥量并把它记在 ``ConfigLock.path``。
    拿锁之后启动检查的读取、新建配置、``set_default_config_path``、交给窗口的 ``LaunchContext.config_path``
    都必须用这个固定路径，不能各自再解析一次链接（否则链接在弹窗期间被改指，会锁住 A、读写 B）。
    这里不依赖建符号链接的特权：用替身 ``os.path.realpath`` 把“链接路径”在拿锁时映射到 A，
    拿到锁之后映射到 B（照 ``tests/test_config_v25.py`` 的做法），断言读取、新建、交给窗口的全是 A，B 既不被读也不被写。
    另测 ``plan_startup(config_path=...)`` 可选参数：读取和新建用传入的路径，提示里仍写登记表的相对路径。

协作关系：
    下游：``systems.launcher``、``systems.startup``、``sim_control.config_lock``、``sim_control.config_store``。
    复用 ``tests/test_system_launcher.py`` 的假互斥量、假弹窗和假窗口。

维护要点：
    - 链接改指发生在 ``launcher.acquire_config_lock`` 返回之后，替身只改“链接路径”的解析结果，其余路径照旧。
    - 要放过的弹窗、窗口都用假对象；测试结束复位进程级默认配置路径。
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication  # noqa: E402

from sim_control import config_lock  # noqa: E402
from sim_control.config_store import (  # noqa: E402
    DEFAULT_CONFIG_PATH,
    app_config_to_dict,
    default_config_path,
    load_app_config_strict,
    set_default_config_path,
)
from sim_control.models import AppConfig, BackendConfig, SaveSettings  # noqa: E402
from systems import FLM, MICROFLUIDICS  # noqa: E402
from systems import launcher, startup  # noqa: E402
from tests.test_system_launcher import FakeNamedMutexes, FakeUi, FakeWindow  # noqa: E402

MF_CONFIG = Path("systems/microfluidics/config/sim_control_config.json")
FLM_CONFIG = Path("systems/flm/config/sim_control_config.json")


def payload(system: str, red_laser_nm: int, **fields) -> dict:
    config = AppConfig(system=system, red_laser_nm=red_laser_nm, backend=BackendConfig(simulation_mode=True), **fields)
    return json.loads(json.dumps(app_config_to_dict(config)))


class FlippingRealpath:
    """``os.path.realpath`` 替身：``flipped`` 之前把链接路径映射到 A，之后映射到 B；其余路径照旧。"""

    def __init__(self, link: Path, first: Path, second: Path) -> None:
        self.link = os.path.normcase(os.fspath(link))
        self.first = os.fspath(first)
        self.second = os.fspath(second)
        self.flipped = False
        self.real = os.path.realpath

    def __call__(self, path, *args, **kwargs):
        if os.path.normcase(os.fspath(path)) == self.link:
            return self.second if self.flipped else self.first
        return self.real(path, *args, **kwargs)


class PinnedLaunchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self._tmp.name))
        self.mutexes = FakeNamedMutexes()
        self.windows: list[FakeWindow] = []
        patcher = mock.patch.object(config_lock, "_kernel32_api", lambda: self.mutexes)
        patcher.start()
        self.addCleanup(patcher.stop)
        set_default_config_path(None)
        self.addCleanup(set_default_config_path, None)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def factory(self, context: launcher.LaunchContext) -> FakeWindow:
        window = FakeWindow(context)
        self.windows.append(window)
        return window

    def run_with_swapping_link(self, system, link: Path, target_a: Path, target_b: Path, ui: FakeUi):
        """跑一遍启动流程；拿到锁之后链接改指 B。返回记录下来的调用路径。"""
        realpath = FlippingRealpath(link, target_a, target_b)
        real_acquire = launcher.acquire_config_lock
        calls: dict[str, list] = {"load": [], "save": [], "default": [], "lock_a_handles_in_loop": []}
        real_load = startup.load_app_config_strict
        real_save = startup.save_app_config

        def acquire(path):
            lock = real_acquire(path)
            realpath.flipped = True  # 弹窗开着的时候，链接被改指
            return lock

        def load(path, *args, **kwargs):
            calls["load"].append(Path(path))
            return real_load(path, *args, **kwargs)

        def save(config, path, *args, **kwargs):
            calls["save"].append(Path(path))
            return real_save(config, path, *args, **kwargs)

        def set_default(path):
            calls["default"].append(path)
            return set_default_config_path(path)

        def exec_loop(app):
            calls["lock_a_handles_in_loop"].append(
                (self.mutexes.open_handles(target_a), self.mutexes.open_handles(target_b))
            )
            return 7

        with mock.patch.object(os.path, "realpath", realpath), \
                mock.patch.object(launcher, "acquire_config_lock", acquire), \
                mock.patch.object(startup, "load_app_config_strict", load), \
                mock.patch.object(startup, "save_app_config", save), \
                mock.patch.object(launcher, "set_default_config_path", set_default):
            exit_code = launcher.run(
                system, self.factory, ui=ui, repo_root=self.root, exec_loop=exec_loop
            )
        calls["exit_code"] = exit_code
        return calls

    def test_existing_config_is_read_and_passed_on_through_the_locked_target(self):
        link = self.root / MF_CONFIG
        target_a = self.root / "real_a" / "cfg.json"
        target_b = self.root / "real_b" / "cfg.json"
        raw_a = payload("microfluidics", 638, save=SaveSettings(next_number=11))
        raw_b = payload("microfluidics", 638, save=SaveSettings(next_number=22))
        for path, raw in ((target_a, raw_a), (target_b, raw_b)):
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(raw), encoding="utf-8")
        bytes_b = target_b.read_bytes()
        bytes_a = target_a.read_bytes()

        calls = self.run_with_swapping_link(MICROFLUIDICS, link, target_a, target_b, FakeUi())

        self.assertEqual(calls["exit_code"], 7)
        self.assertEqual(calls["load"], [target_a], "启动检查读的不是锁住的那份")
        self.assertEqual(calls["save"], [])
        self.assertEqual(calls["default"], [target_a])
        self.assertEqual(len(self.windows), 1)
        context = self.windows[0].context
        self.assertEqual(context.config_path, target_a)
        self.assertEqual(context.config_lock.path, target_a)
        self.assertEqual(context.config.save.next_number, 11)
        self.assertEqual(calls["lock_a_handles_in_loop"], [(1, 0)])
        self.assertEqual(target_b.read_bytes(), bytes_b, "B 被写了")
        self.assertEqual(target_a.read_bytes(), bytes_a)
        self.assertEqual(self.mutexes.open_handles(target_a), 0, "锁没有放掉")

    def test_new_config_is_created_at_the_locked_target_not_the_swapped_one(self):
        link = self.root / FLM_CONFIG
        target_a = self.root / "real_a" / "cfg.json"
        target_b = self.root / "real_b" / "cfg.json"
        target_b.parent.mkdir(parents=True)
        raw_b = payload("flm", 647, save=SaveSettings(next_number=22))
        target_b.write_text(json.dumps(raw_b), encoding="utf-8")
        bytes_b = target_b.read_bytes()

        ui = FakeUi([True])
        calls = self.run_with_swapping_link(FLM, link, target_a, target_b, ui)

        self.assertEqual(calls["exit_code"], 7)
        self.assertEqual(ui.kinds(), ["confirm"])
        self.assertEqual(calls["load"][0], target_a, "先读的不是锁住的那份")
        self.assertEqual(set(calls["load"]), {target_a})
        self.assertEqual(calls["save"], [target_a])
        self.assertEqual(calls["default"], [target_a])
        self.assertTrue(target_a.is_file(), "新配置没有建在锁住的那份")
        self.assertEqual(load_app_config_strict(target_a, system="flm").system, "flm")
        self.assertEqual(target_b.read_bytes(), bytes_b, "B 被写了")
        self.assertEqual(self.windows[0].context.config_path, target_a)
        self.assertEqual(self.windows[0].context.config.save.next_number, SaveSettings().next_number)
        self.assertFalse(link.exists(), "链接路径本身被当成了写入目标")


class PlanStartupPinnedPathTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self._tmp.name))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_config_path_argument_is_read_instead_of_the_registered_path(self):
        pinned = self.root / "elsewhere" / "pinned.json"
        pinned.parent.mkdir(parents=True)
        pinned.write_text(json.dumps(payload("flm", 647)), encoding="utf-8")
        # 登记表路径上放一份红光不符的配置：读到它的话会多出一条确认
        registered = self.root / FLM_CONFIG
        registered.parent.mkdir(parents=True)
        registered.write_text(json.dumps(payload("flm", 638)), encoding="utf-8")

        plan = startup.plan_startup(FLM, repo_root=self.root, config_path=pinned)

        self.assertIsNone(plan.refusal)
        self.assertEqual(plan.config_path, pinned)
        self.assertEqual(plan.confirmations, ())
        self.assertEqual(plan.config.red_laser_nm, 647)

    def test_missing_pinned_path_plans_creation_there_and_names_the_registered_relpath(self):
        pinned = self.root / "elsewhere" / "pinned.json"
        before = sorted(self.root.rglob("*"))

        plan = startup.plan_startup(FLM, repo_root=self.root, config_path=pinned)

        self.assertTrue(plan.needs_create)
        self.assertEqual(plan.config_path, pinned)
        self.assertIn(FLM_CONFIG.as_posix(), plan.confirmations[0])
        self.assertNotIn("pinned.json", plan.confirmations[0])
        self.assertEqual(sorted(self.root.rglob("*")), before, "plan_startup 不能写任何东西")
        config = startup.apply_startup_plan(plan)
        self.assertTrue(pinned.is_file())
        self.assertEqual(config.system, "flm")
        self.assertFalse((self.root / FLM_CONFIG).exists())

    def test_registered_path_with_something_on_it_is_refused_even_if_the_pinned_target_is_missing(self):
        """登记表路径上有东西（如断开的符号链接）、锁记下的目标不存在：照旧拒绝，不新建（第 3 轮复审）。"""
        registered = self.root / FLM_CONFIG
        registered.parent.mkdir(parents=True)
        registered.write_text("{}", encoding="utf-8")
        pinned = self.root / "elsewhere" / "missing.json"
        before = sorted(self.root.rglob("*"))

        plan = startup.plan_startup(FLM, repo_root=self.root, config_path=pinned)

        self.assertIsNotNone(plan.refusal)
        self.assertFalse(plan.needs_create)
        self.assertIsNone(plan.config)
        self.assertEqual(sorted(self.root.rglob("*")), before, "plan_startup 不能写任何东西")
        self.assertFalse(pinned.exists())
        with self.assertRaises(ValueError):
            startup.apply_startup_plan(plan)
        self.assertFalse(pinned.exists(), "拒绝之后不该新建文件")

    def test_dangling_registered_symlink_is_refused_not_recreated(self):
        registered = self.root / FLM_CONFIG
        registered.parent.mkdir(parents=True)
        missing_target = self.root / "gone" / "cfg.json"
        try:
            os.symlink(missing_target, registered)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"这里建不了符号链接：{exc}")

        plan = startup.plan_startup(FLM, repo_root=self.root, config_path=missing_target)

        self.assertIsNotNone(plan.refusal)
        self.assertFalse(plan.needs_create)
        self.assertFalse(missing_target.exists())

    def test_refusal_names_the_registered_path_not_the_pinned_one(self):
        pinned = self.root / "elsewhere" / "pinned.json"
        pinned.parent.mkdir(parents=True)
        bad = payload("flm", 647)
        del bad["camera"]  # 内容不合格
        pinned.write_text(json.dumps(bad), encoding="utf-8")
        registered = self.root / FLM_CONFIG

        plan = startup.plan_startup(FLM, repo_root=self.root, config_path=pinned)

        self.assertIsNotNone(plan.refusal)
        self.assertIn(str(registered), plan.refusal)
        self.assertNotIn("pinned.json", plan.refusal)
        self.assertEqual(plan.config_path, pinned, "读写仍用固定路径")

    def test_refusal_for_too_old_version_also_names_the_registered_path(self):
        pinned = self.root / "elsewhere" / "pinned.json"
        pinned.parent.mkdir(parents=True)
        old = payload("flm", 647)
        old["config_version"] = 23
        pinned.write_text(json.dumps(old), encoding="utf-8")

        plan = startup.plan_startup(FLM, repo_root=self.root, config_path=pinned)

        self.assertIn(str(self.root / FLM_CONFIG), plan.refusal)
        self.assertNotIn("pinned.json", plan.refusal)

    def test_default_behavior_without_config_path_is_unchanged(self):
        registered = self.root / FLM_CONFIG
        registered.parent.mkdir(parents=True)
        registered.write_text(json.dumps(payload("flm", 647)), encoding="utf-8")

        plan = startup.plan_startup(FLM, repo_root=self.root)

        self.assertEqual(plan.config_path, registered)
        self.assertIsNone(plan.refusal)


if __name__ == "__main__":
    unittest.main()
