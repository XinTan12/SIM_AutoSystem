"""独立 SIM 采集 GUI 命令行入口（``sim_control.sim_acquisition_app``）的测试。

作用：
    1. ``--config`` 必填：缺失或为空时 argparse 报错退出（退出码非 0），不创建 QApplication。
    2. ``--config`` 指向的文件不存在时：stderr 说明、返回 2、不创建任何文件和窗口。指向两套系统
       拆分前的旧位置 ``<仓库根>/config/sim_control_config.json``（按 resolve 后比较）时说明里列出新位置，
       其它路径提示先用本系统入口确认新建（或运行迁移命令导入）。
    3. 文件存在时，在创建 QApplication 之前先拿这份配置的互斥量（被别的程序持有 → stderr 说明、返回 2），
       再严格读取（不分系统，``system`` 只要求格式合法；不合格 → stderr 给出原因和怎么办、返回 2，
       版本过旧时提示迁移命令）；都不改动文件。
    4. 通过后把读到的配置交给 ``SimControlWindow(config_path=..., config=...)``；锁在窗口运行期间持有，
       事件循环返回后（或建窗口出错时）释放。

协作关系：
    上游：``unittest``、``unittest.mock``。
    下游：``sim_control.sim_acquisition_app``、``sim_control.config_lock``、``sim_control.config_store``。

维护要点：
    - 不真的创建 QApplication 或窗口：``QApplication`` 与 ``SimControlWindow`` 都换成 mock。
    - 互斥量用按名字计数句柄的替身替换 ``config_lock._kernel32_api``，能直接看锁有没有放掉。
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sim_control import config_lock, sim_acquisition_app  # noqa: E402
from sim_control.config_lock import acquire_config_lock, config_lock_name  # noqa: E402
from sim_control.config_store import app_config_to_dict  # noqa: E402
from sim_control.models import AppConfig, BackendConfig, SaveSettings  # noqa: E402

REAL_RETIRED_CONFIG_PATH = PROJECT_ROOT / "config" / "sim_control_config.json"
ERROR_ALREADY_EXISTS = 183


def valid_payload(system: str = "microfluidics", **fields) -> dict:
    """一份能通过严格读取的 v25 配置。"""
    config = AppConfig(system=system, backend=BackendConfig(simulation_mode=True), **fields)
    return json.loads(json.dumps(app_config_to_dict(config)))


class FakeNamedMutexes:
    """kernel32 替身：按名字数打开的句柄；名字已有句柄开着时，``GetLastError()`` 是 183。"""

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


class SimAcquisitionAppCliTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.temp_root = Path(temp_dir.name)
        self.mutexes = FakeNamedMutexes()
        lock_patcher = mock.patch.object(config_lock, "_kernel32_api", lambda: self.mutexes)
        lock_patcher.start()
        self.addCleanup(lock_patcher.stop)
        qapp_patcher = mock.patch.object(sim_acquisition_app, "QApplication")
        window_patcher = mock.patch.object(sim_acquisition_app, "SimControlWindow")
        self.qapp = qapp_patcher.start()
        self.addCleanup(qapp_patcher.stop)
        self.window_cls = window_patcher.start()
        self.addCleanup(window_patcher.stop)
        self.qapp.return_value.exec_.return_value = 0

    def _run_main(self, *args: str) -> tuple[int, str]:
        stderr = io.StringIO()
        with mock.patch.object(sys, "argv", ["sim_acquisition_app", *args]), contextlib.redirect_stderr(stderr):
            result = sim_acquisition_app.main()
        return result, stderr.getvalue()

    def _write(self, path: Path, content: object, *, encoding: str = "utf-8") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content, indent=2), encoding=encoding)
        return path

    def _assert_no_qt_objects_created(self) -> None:
        self.qapp.assert_not_called()
        self.qapp.setAttribute.assert_not_called()
        self.window_cls.assert_not_called()

    def test_config_argument_is_required(self):
        with self.assertRaises(SystemExit) as caught:
            self._run_main()

        self.assertNotEqual(caught.exception.code, 0)
        self._assert_no_qt_objects_created()

    def test_empty_config_argument_is_rejected(self):
        for value in ("", "   "):
            with self.subTest(value=value):
                with self.assertRaises(SystemExit) as caught:
                    self._run_main("--config", value)

                self.assertNotEqual(caught.exception.code, 0)
                self._assert_no_qt_objects_created()

    def test_retired_location_is_the_pre_split_repo_config(self):
        self.assertEqual(
            sim_acquisition_app.RETIRED_CONFIG_PATH.resolve(),
            REAL_RETIRED_CONFIG_PATH.resolve(),
        )

    def test_missing_retired_location_returns_2_without_creating_anything(self):
        retired = self.temp_root / "config" / "sim_control_config.json"
        # 写法不同但 resolve 后相同的路径，确认按 resolve 后比较。
        spelled_differently = self.temp_root / "config" / "sub" / ".." / "sim_control_config.json"

        with mock.patch.object(sim_acquisition_app, "RETIRED_CONFIG_PATH", retired):
            result, stderr = self._run_main("--config", str(spelled_differently))

        self.assertEqual(result, 2)
        self.assertIn("该路径已不再使用", stderr)
        self.assertIn("systems\\microfluidics\\config\\sim_control_config.json", stderr)
        self.assertIn("systems\\flm\\config\\sim_control_config.json", stderr)
        self.assertFalse(retired.exists())
        self.assertFalse(retired.parent.exists())
        self._assert_no_qt_objects_created()

    @unittest.skipIf(REAL_RETIRED_CONFIG_PATH.exists(), "本机旧位置 config/sim_control_config.json 仍有文件")
    def test_real_missing_retired_location_returns_2(self):
        result, stderr = self._run_main("--config", str(REAL_RETIRED_CONFIG_PATH))

        self.assertEqual(result, 2)
        self.assertIn("该路径已不再使用", stderr)
        self.assertFalse(REAL_RETIRED_CONFIG_PATH.exists())
        self._assert_no_qt_objects_created()

    def test_valid_file_at_retired_location_starts_like_any_other_path(self):
        retired = self._write(self.temp_root / "config" / "sim_control_config.json", valid_payload())

        with mock.patch.object(sim_acquisition_app, "RETIRED_CONFIG_PATH", retired):
            result, stderr = self._run_main("--config", str(retired))

        self.assertEqual(result, 0)
        self.assertEqual(stderr, "")
        self.window_cls.assert_called_once_with(config_path=os.path.realpath(retired), config=mock.ANY)

    def test_missing_config_returns_2_without_creating_anything(self):
        # 例如 FLM 那台还没运行过 start_flm.cmd：不能让窗口在 FLM 路径新建一份微流控身份的默认配置。
        config_path = self.temp_root / "systems" / "flm" / "config" / "sim_control_config.json"

        result, stderr = self._run_main("--config", str(config_path))

        self.assertEqual(result, 2)
        self.assertIn(str(config_path), stderr)
        self.assertIn("不新建配置", stderr)
        self.assertIn("start_flm.cmd", stderr)
        self.assertIn("迁移命令", stderr)
        self.assertNotIn("该路径已不再使用", stderr)
        self.assertFalse(config_path.exists())
        self.assertFalse(config_path.parent.exists())
        self._assert_no_qt_objects_created()

    def test_directory_is_not_accepted_as_config(self):
        result, stderr = self._run_main("--config", str(self.temp_root))

        self.assertEqual(result, 2)
        self.assertIn("配置文件不存在", stderr)
        self._assert_no_qt_objects_created()

    def test_strictly_read_config_is_handed_to_the_window_while_the_lock_is_held(self):
        raw = valid_payload(
            "flm",
            red_laser_nm=647,
            save=SaveSettings(folder="D:/sim", suffix="cell", start_number=3, next_number=9),
            system_settings={"k": [1, {"a": 2}]},
        )
        config_path = self._write(self.temp_root / "flm" / "sim_control_config.json", raw)
        lock_during_loop: list[int] = []

        def exec_loop():
            lock_during_loop.append(self.mutexes.open_handles(config_path))
            return 0

        self.qapp.return_value.exec_.side_effect = exec_loop

        result, stderr = self._run_main("--config", str(config_path))

        self.assertEqual(result, 0)
        self.assertEqual(stderr, "")
        self.qapp.assert_called_once()
        self.window_cls.assert_called_once_with(config_path=os.path.realpath(config_path), config=mock.ANY)
        config = self.window_cls.call_args.kwargs["config"]
        self.assertIsInstance(config, AppConfig)
        self.assertEqual(json.loads(json.dumps(app_config_to_dict(config))), raw)
        self.assertEqual(config.config_path, os.path.realpath(config_path))
        self.window_cls.return_value.show.assert_called_once_with()
        self.qapp.return_value.exec_.assert_called_once_with()
        self.assertEqual(lock_during_loop, [1])
        self.assertEqual(self.mutexes.open_handles(config_path), 0, "事件循环返回后应释放锁")

    def test_lock_read_and_window_all_get_the_resolved_real_path(self):
        # 互斥量按 realpath 命名，之后每次保存都跟着窗口的 config_path 走：拿锁、严格读取、建窗口必须共用同一个
        # 只解析一次的真实路径，否则链接在运行中被改指向别处时，写入会落到没锁的文件上。不依赖建符号链接的特权：
        # 让 realpath 把链接路径映射到真实路径；映射只生效一次，之后再解析链接路径会得到另一个文件。
        real = self._write(self.temp_root / "real" / "sim_control_config.json", valid_payload("flm", red_laser_nm=647))
        link = self.temp_root / "link" / "sim_control_config.json"
        link.parent.mkdir()
        link.write_text("not the real config", encoding="utf-8")  # 链接路径上的文件：若被读取就通不过严格读取
        real_realpath = os.path.realpath
        resolved: list[str] = []

        def fake_realpath(path, *args, **kwargs):
            if os.path.normcase(os.fspath(path)) == os.path.normcase(os.fspath(link)):
                resolved.append(os.fspath(path))
                return os.fspath(real) if len(resolved) == 1 else os.fspath(self.temp_root / "elsewhere.json")
            return real_realpath(path, *args, **kwargs)

        with mock.patch.object(config_lock.os.path, "realpath", fake_realpath):
            result, stderr = self._run_main("--config", str(link))

        self.assertEqual((result, stderr), (0, ""))
        self.assertEqual(resolved, [str(link)], "链接路径只该被解析一次")
        self.window_cls.assert_called_once_with(config_path=str(real), config=mock.ANY)
        self.assertEqual(self.window_cls.call_args.kwargs["config"].config_path, str(real))
        self.assertEqual(self.window_cls.call_args.kwargs["config"].system, "flm")  # 读的是真实文件
        self.assertEqual(self.mutexes.open_handles(real), 0, "事件循环返回后应释放锁")

    def test_lock_is_taken_on_the_resolved_real_path(self):
        real = self._write(self.temp_root / "real" / "sim_control_config.json", valid_payload())
        link = self.temp_root / "link" / "sim_control_config.json"
        link.parent.mkdir()
        link.write_text("{}", encoding="utf-8")
        real_realpath = os.path.realpath
        held = []

        def fake_realpath(path, *args, **kwargs):
            if os.path.normcase(os.fspath(path)) == os.path.normcase(os.fspath(link)):
                return os.fspath(real)
            return real_realpath(path, *args, **kwargs)

        def exec_loop():
            held.append(self.mutexes.open_handles(real))
            return 0

        self.qapp.return_value.exec_.side_effect = exec_loop
        with mock.patch.object(config_lock.os.path, "realpath", fake_realpath):
            result, _stderr = self._run_main("--config", str(link))

        self.assertEqual(result, 0)
        self.assertEqual(held, [1], "锁应当按真实文件的名字持有")

    def test_lock_function_gets_the_argument_as_given_and_read_and_window_use_the_lock_path(self):
        # 第 4 轮 blocking 1：入口不再自己 realpath，路径只由拿锁函数解析一次；严格读取（pinned）和建窗都用 ``lock.path``。
        real = self._write(self.temp_root / "real" / "sim_control_config.json", valid_payload("flm", red_laser_nm=647))
        link = self.temp_root / "link" / "sim_control_config.json"
        link.parent.mkdir()
        link.write_text("not the real config", encoding="utf-8")
        real_realpath = os.path.realpath
        resolved: list[str] = []

        def fake_realpath(path, *args, **kwargs):
            if os.path.normcase(os.fspath(path)) == os.path.normcase(os.fspath(link)):
                resolved.append(os.fspath(path))
                # codex 的场景：第一次得到 A，第二次得到 B；入口若自己解析一次再交给拿锁函数，三者就会不一致
                return os.fspath(real) if len(resolved) == 1 else os.fspath(self.temp_root / "elsewhere.json")
            return real_realpath(path, *args, **kwargs)

        lock_args: list[str] = []
        read_calls: list[tuple[str, dict]] = []
        real_acquire = sim_acquisition_app.acquire_config_lock
        real_load = sim_acquisition_app.load_app_config_strict

        def spy_acquire(path, *args, **kwargs):
            lock_args.append(os.fspath(path))
            return real_acquire(path, *args, **kwargs)

        def spy_load(path, *args, **kwargs):
            read_calls.append((os.fspath(path), dict(kwargs)))
            return real_load(path, *args, **kwargs)

        with mock.patch.object(config_lock.os.path, "realpath", fake_realpath), \
                mock.patch.object(sim_acquisition_app, "acquire_config_lock", spy_acquire), \
                mock.patch.object(sim_acquisition_app, "load_app_config_strict", spy_load):
            result, stderr = self._run_main("--config", str(link))

        self.assertEqual((result, stderr), (0, ""))
        self.assertEqual(lock_args, [str(link)], "拿锁函数收到的应当是 --config 原样")
        self.assertEqual(resolved, [str(link)], "链接路径只该被解析一次")
        self.assertEqual(len(read_calls), 1)
        self.assertEqual(read_calls[0][0], str(real), "严格读取用锁记下的路径")
        self.assertTrue(read_calls[0][1].get("pinned"), "固定路径读取要求不跟随链接")
        self.window_cls.assert_called_once_with(config_path=str(real), config=mock.ANY)

    def test_pinned_strict_read_failure_on_a_link_is_reported_with_the_given_path(self):
        # 拿锁之后固定路径变成了链接：严格读取（pinned）抛 link，入口报错退出，提示里写用户传入的路径，不建窗。
        config_path = self._write(self.temp_root / "sim_control_config.json", valid_payload())
        def load_sees_a_link(path, *args, **kwargs):
            raise sim_acquisition_app.StrictConfigError("link", ["路径现在是符号链接"], os.fspath(path))

        with mock.patch.object(sim_acquisition_app, "load_app_config_strict", load_sees_a_link):
            result, stderr = self._run_main("--config", str(config_path))

        self.assertEqual(result, 2)
        self.assertIn(str(config_path), stderr)
        self.assertIn("符号链接", stderr)
        self.assertIn("链接", stderr.splitlines()[-1], "要有针对链接的提示，不是通用的“改好配置文件”")
        self.assertNotIn("改好这份配置文件", stderr)
        self.assertEqual(self.mutexes.open_handles(config_path), 0)
        self._assert_no_qt_objects_created()

    def test_any_well_formed_system_is_accepted(self):
        for system in ("microfluidics", "flm", "another_rig"):
            with self.subTest(system=system):
                self.window_cls.reset_mock()
                config_path = self._write(self.temp_root / system / "sim_control_config.json", valid_payload(system))

                result, stderr = self._run_main("--config", str(config_path))

                self.assertEqual((result, stderr), (0, ""))
                self.assertEqual(self.window_cls.call_args.kwargs["config"].system, system)

    def test_second_instance_is_refused_before_qt(self):
        config_path = self._write(self.temp_root / "sim_control_config.json", valid_payload())
        held = acquire_config_lock(config_path)
        self.addCleanup(held.release)

        result, stderr = self._run_main("--config", str(config_path))

        self.assertEqual(result, 2)
        self.assertIn("已有主界面", stderr)
        self._assert_no_qt_objects_created()
        self.assertEqual(self.mutexes.open_handles(config_path), 1, "只剩第一个实例的锁")

    def test_configs_failing_strict_read_are_refused_before_qt_without_changes(self):
        v24 = valid_payload()
        v24["config_version"] = 24
        v26 = valid_payload()
        v26["config_version"] = 26
        no_system = valid_payload()
        no_system.pop("system")
        cases = (
            ("v24", v24, "utf-8", ("配置版本过旧", "systems.migrate_settings", "--write")),
            ("v26", v26, "utf-8", ("配置版本比程序新", "更新代码")),
            ("空对象", {}, "utf-8", ("config_version",)),
            ('"daq": {}', dict(valid_payload(), daq={}), "utf-8", ("daq.",)),
            ("缺 system", no_system, "utf-8", ("缺少 system",)),
            ("BOM", valid_payload(), "utf-8-sig", ("BOM",)),
        )
        for index, (name, content, encoding, needles) in enumerate(cases):
            with self.subTest(name):
                config_path = self._write(
                    self.temp_root / f"case{index}" / "sim_control_config.json", content, encoding=encoding
                )
                before = config_path.read_bytes()

                result, stderr = self._run_main("--config", str(config_path))

                self.assertEqual(result, 2)
                self.assertIn("未通过检查", stderr)
                self.assertIn(str(config_path), stderr)
                for needle in needles:
                    self.assertIn(needle, stderr)
                self._assert_no_qt_objects_created()
                self.assertEqual(config_path.read_bytes(), before)
                self.assertEqual(sorted(path.name for path in config_path.parent.iterdir()), ["sim_control_config.json"])
                self.assertEqual(self.mutexes.open_handles(config_path), 0)

    def test_lock_is_released_when_creating_the_window_fails(self):
        config_path = self._write(self.temp_root / "sim_control_config.json", valid_payload())
        self.window_cls.side_effect = RuntimeError("window failed")

        with self.assertRaisesRegex(RuntimeError, "window failed"):
            self._run_main("--config", str(config_path))

        self.assertEqual(self.mutexes.open_handles(config_path), 0)


if __name__ == "__main__":
    unittest.main()
