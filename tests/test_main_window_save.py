"""共用 SIM 主界面的 Save（第二步 C5，方案第 6 项“Save”）。

作用：
    - 导出到别的文件：写的是快照副本，运行中配置的 ``config_path`` 不变、写盘线程仍写本系统配置；导出文件是
      完整的 v25 配置（含 ``save`` 和 ``system_settings`` 段）；
    - 选本系统自己的配置（同一文件的不同写法也算）：不另写文件，提交快照后按写盘结局提示“已写入”“已写入
      （连同之后的改动）”或“写盘失败”；
    - 目标是另一套系统的配置：拒绝，文件原样；
    - 目标的互斥量被别的程序持有：拒绝，提示是 ``ConfigLockError`` 的中文；
    - Save 先把控件状态写回配置，DAQ 段一律取配置，不从下拉框回读；
    - 与 Load 共用“同一时间只进行一个”：Save 进行中再点 Save 或 Load 都被拒绝；关窗中直接返回。
"""

from __future__ import annotations

import json
import os
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from sim_control.config_lock import acquire_config_lock  # noqa: E402
from sim_control.main_window import SimMainWindow, settings as settings_module  # noqa: E402
from tests.load_save_support import (  # noqa: E402
    BASE_DEVICE,
    base_config,
    candidate_config,
    load_world,
    qt_app,
    v25_payload,
    write_payload,
)
from tests.sim_main_window_support import wait_for_qt_condition  # noqa: E402


class SaveTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)


class SaveExportTests(SaveTestBase):
    def test_export_writes_a_full_v25_config_and_keeps_the_running_config_path(self):
        target = self.root / "export" / "mine.json"
        with load_world(self.root) as world:
            window = world.window
            window.ui.spb_sCMOS_exposureTime.setValue(33)
            window.ui.edit_main_savePath_prefix.setText("exported")
            path_before = window.sim_app_config.config_path
            world.save(target)
            world.wait_idle()
            self.assertEqual(world.levels(), ["information"], world.messages)
            exported = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(exported["config_version"], 25)
            self.assertEqual(exported["system"], "microfluidics")
            self.assertEqual(exported["camera"]["exposure_us"], 33_000)
            self.assertEqual(exported["daq"]["device_name"], BASE_DEVICE)
            self.assertIn("save", exported)
            self.assertEqual(exported["save"]["suffix"], "exported")
            self.assertIn("system_settings", exported)
            # 运行中配置的路径不变，之后的写盘仍落在本系统配置上。
            self.assertEqual(window.sim_app_config.config_path, path_before)
            self.assertEqual(window._config_write_path, Path(world.config_path))
            window.sim_save_next_number = 41
            SimMainWindow._submit_sim_config_snapshot(window)
            self.assertTrue(wait_for_qt_condition(lambda: any(
                item["path"] == str(Path(world.config_path)) and item["next_number"] == 41 for item in world.writes
            )))
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["save"]["next_number"], exported["save"]["next_number"])

    def test_export_takes_daq_from_the_config_not_from_the_dropdowns(self):
        target = self.root / "mine.json"
        with load_world(self.root) as world:
            window = world.window
            combo = window.main_daq_line_combos["slm_enable_line"]
            # 下拉框里残留一个配置里没有的线位（例如 Load 回填失败的残留）：导出取配置。
            combo.blockSignals(True)
            combo.addItem(f"{BASE_DEVICE}/port0/line14")
            combo.setCurrentText(f"{BASE_DEVICE}/port0/line14")
            combo.blockSignals(False)
            world.save(target)
            world.wait_idle()
            exported = json.loads(target.read_text(encoding="utf-8"))
            self.assertEqual(exported["daq"]["slm_enable_line"], f"{BASE_DEVICE}/port0/line0")

    def test_cancelled_dialog_and_closing_do_nothing(self):
        with load_world(self.root) as world:
            window = world.window
            window.btn_saveConfigureSettings_function()      # 对话框取消
            self.assertEqual(world.messages, [])
            window._sim_stage_position_closing = True
            try:
                world.save(self.root / "x.json")
            finally:
                window._sim_stage_position_closing = False
            self.assertEqual(world.asked, ["save"])
            self.assertFalse((self.root / "x.json").exists())

    def test_another_systems_config_is_refused_and_left_untouched(self):
        target = self.root / "flm_config.json"
        other = candidate_config(system="flm", red_laser_nm=647)
        write_payload(target, v25_payload(other))
        before = target.read_bytes()
        with load_world(self.root) as world:
            world.save(target)
            world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertIn("flm", world.texts()[0])
            self.assertEqual(target.read_bytes(), before)

    def foreign_world(self, foreign: Path):
        return load_world(self.root, foreign_config_paths={"flm": str(foreign)})

    def test_another_systems_local_config_path_is_refused_even_when_the_file_does_not_exist(self):
        # 目标是另一套系统的本机配置路径，文件还没建：按路径拒绝，不能写出一份本系统内容的配置。
        foreign = self.root / "flm" / "config" / "sim_control_config.json"
        foreign.parent.mkdir(parents=True)
        with self.foreign_world(foreign) as world:
            world.save(foreign)
            world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertIn("flm", world.texts()[0])
            self.assertIn("本机配置", world.texts()[0])
            self.assertFalse(foreign.exists(), "不能写出文件")
            self.assertEqual({item["path"] for item in world.writes}, set())

    def test_another_systems_local_config_path_is_refused_for_other_spellings_and_broken_files(self):
        foreign = self.root / "flm" / "config" / "sim_control_config.json"
        foreign.parent.mkdir(parents=True)
        with self.foreign_world(foreign) as world:
            # 多一层 ``..`` 的写法。
            world.save(foreign.parent / ".." / "config" / foreign.name)
            world.wait_idle()
            self.assertFalse(foreign.exists())
            # 文件在，但带 BOM（内容判断读不出 system）：仍按路径拒绝，文件原样。
            foreign.write_bytes(b"\xef\xbb\xbf{ not json")
            before = foreign.read_bytes()
            world.save(foreign)
            world.wait_idle()
            self.assertEqual(foreign.read_bytes(), before)
            self.assertEqual(world.levels(), ["warning", "warning"], world.messages)
            self.assertTrue(all("flm" in text for text in world.texts()), world.texts())

    def test_a_different_new_file_is_still_exported_when_foreign_paths_are_given(self):
        foreign = self.root / "flm" / "config" / "sim_control_config.json"
        target = self.root / "mine.json"
        with self.foreign_world(foreign) as world:
            world.save(target)
            world.wait_idle()
            self.assertEqual(world.levels(), ["information"], world.messages)
            self.assertTrue(target.exists())

    def test_window_keeps_the_foreign_config_paths_it_was_built_with(self):
        foreign = self.root / "flm.json"
        with self.foreign_world(foreign) as world:
            self.assertEqual(dict(world.window._foreign_config_paths), {"flm": str(foreign)})
        with load_world(self.root) as world:
            self.assertEqual(dict(world.window._foreign_config_paths), {})

    def test_unrelated_existing_file_is_overwritten_without_a_system_check(self):
        target = self.root / "notes.json"
        write_payload(target, {"随便": 1})
        with load_world(self.root) as world:
            world.save(target)
            world.wait_idle()
            self.assertEqual(world.levels(), ["information"])
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["system"], "microfluidics")

    def test_target_held_by_another_program_is_refused(self):
        target = self.root / "busy.json"
        with load_world(self.root) as world:
            with acquire_config_lock(target):
                world.save(target)
                world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertFalse(target.exists())
            # 锁放开之后能写。
            world.save(target)
            world.wait_idle()
            self.assertTrue(target.exists())


class SaveLinkedTargetTests(SaveTestBase):
    """目标是符号链接：锁里读身份和写入都用拿锁时固定的 realpath，链接只解析一次；弹窗出了锁才弹。

    不依赖建链接的特权：让 ``os.path.realpath`` 把“链接路径”映射到真实文件，计它被问了几次。
    """

    def link_to(self, real: Path):
        link = self.root / "link_dir" / "link.json"
        link.parent.mkdir()
        real_realpath = os.path.realpath
        calls = {"link": 0}

        def fake_realpath(path, *args, **kwargs):
            if os.path.normcase(os.fspath(path)) == os.path.normcase(os.fspath(link)):
                calls["link"] += 1
                return os.fspath(real)
            return real_realpath(path, *args, **kwargs)

        return link, calls, mock.patch("os.path.realpath", fake_realpath)

    def test_identity_check_and_write_both_land_on_the_real_file_and_the_link_is_resolved_only_by_the_lock(self):
        real = self.root / "real_dir" / "real.json"
        real.parent.mkdir()
        link, calls, patcher = self.link_to(real)
        seen = {}
        original_acquire = settings_module.acquire_config_lock
        original_save = settings_module.save_app_config
        original_existing = SimMainWindow._existing_config_system

        def acquire(path):
            lock = original_acquire(path)
            seen["after_lock"] = calls["link"]
            seen["lock_path"] = lock.path
            return lock

        def save(config, path=None):
            seen["save_path"] = Path(path)
            seen["save_link_calls"] = calls["link"]
            return original_save(config, path)

        def existing(path):
            seen["identity_path"] = Path(path)
            return original_existing(path)

        with load_world(self.root) as world, patcher, mock.patch.object(
            settings_module, "acquire_config_lock", acquire,
        ), mock.patch.object(settings_module, "save_app_config", save), mock.patch.object(
            SimMainWindow, "_existing_config_system", staticmethod(existing),
        ):
            world.save(link)
            world.wait_idle()
            self.assertEqual(world.levels(), ["information"], world.messages)
            self.assertIn(str(link), world.texts()[0], "给用户看的提示仍写他选的路径")
            self.assertEqual(seen["lock_path"], real)
            self.assertEqual(seen["identity_path"], real)
            self.assertEqual(seen["save_path"], real)
            # 拿锁以后不再解析链接：读身份、写入都用锁记下的路径。
            self.assertEqual(seen["save_link_calls"], seen["after_lock"])
            self.assertEqual(calls["link"], seen["after_lock"])
        self.assertEqual(json.loads(real.read_text(encoding="utf-8"))["system"], "microfluidics")
        self.assertFalse(link.exists())

    def test_identity_is_read_from_the_real_file_so_another_systems_config_behind_the_link_is_refused(self):
        real = self.root / "real_dir" / "real.json"
        real.parent.mkdir()
        write_payload(real, v25_payload(candidate_config(system="flm", red_laser_nm=647)))
        before = real.read_bytes()
        link, _calls, patcher = self.link_to(real)
        with load_world(self.root) as world, patcher:
            world.save(link)
            world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertIn("flm", world.texts()[0])
            self.assertIn(str(link), world.texts()[0])
        self.assertEqual(real.read_bytes(), before)

    def test_another_systems_warning_is_shown_after_the_lock_is_released(self):
        target = self.root / "flm_config.json"
        write_payload(target, v25_payload(candidate_config(system="flm", red_laser_nm=647)))
        held_at_prompt = []
        locks = []
        original_acquire = settings_module.acquire_config_lock

        def acquire(path):
            lock = original_acquire(path)
            locks.append(lock)
            return lock

        with load_world(self.root) as world:
            previous = SimMainWindow._show_settings_message

            def show(owner, level, title, text):
                held_at_prompt.append([lock.held for lock in locks])
                previous(owner, level, title, text)

            with mock.patch.object(settings_module, "acquire_config_lock", acquire), mock.patch.object(
                SimMainWindow, "_show_settings_message", show,
            ):
                world.save(target)
                world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertIn("flm", world.texts()[0])
        self.assertEqual(held_at_prompt, [[False]], "弹窗时锁已经释放")

    def test_link_repointed_to_the_other_systems_config_before_the_lock_is_refused_by_path_inside_the_lock(self):
        # 按路径的检查先在锁外做一次；链接若在这之后、拿锁之前改指到另一套系统的本机配置（文件还不存在，
        # 按内容看不出身份），锁里按锁记下的路径再查一次，照样拒绝，不写出那份文件。
        harmless = self.root / "real_dir" / "real.json"
        harmless.parent.mkdir()
        foreign = self.root / "flm" / "config" / "sim_control_config.json"
        foreign.parent.mkdir(parents=True)
        link = self.root / "link_dir" / "link.json"
        link.parent.mkdir()
        real_realpath = os.path.realpath
        repointed = {"now": False}

        def fake_realpath(path, *args, **kwargs):
            if os.path.normcase(os.fspath(path)) == os.path.normcase(os.fspath(link)):
                return os.fspath(foreign if repointed["now"] else harmless)
            return real_realpath(path, *args, **kwargs)

        original_acquire = settings_module.acquire_config_lock

        def acquire(path):
            repointed["now"] = True  # 锁外的检查都做完了，链接在拿锁之前改指
            return original_acquire(path)

        with load_world(self.root, foreign_config_paths={"flm": str(foreign)}) as world, mock.patch(
            "os.path.realpath", fake_realpath,
        ), mock.patch.object(settings_module, "acquire_config_lock", acquire):
            world.save(link)
            world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertIn("flm", world.texts()[0])
            self.assertIn("本机配置", world.texts()[0], "按路径命中的两条提示措辞一致")
            self.assertIn(str(link), world.texts()[0], "给用户看的提示仍写他选的路径")
        self.assertTrue(repointed["now"], "确实走到了拿锁那一步")
        self.assertFalse(foreign.exists(), "另一套系统的本机配置不能被写出")
        self.assertFalse(harmless.exists())


class SaveOwnConfigTests(SaveTestBase):
    def test_choosing_the_own_config_submits_a_snapshot_and_reports_written(self):
        with load_world(self.root) as world:
            window = world.window
            window.ui.spb_sCMOS_exposureTime.setValue(44)
            version_before = window._config_writer.latest_version
            # 同一个文件的另一种写法（多一层 ``..``）也算本系统自己的配置。
            alias = Path(world.config_path).parent / ".." / Path(world.config_path).parent.name / Path(world.config_path).name
            world.save(alias)
            world.wait_idle()
            self.assertEqual(world.levels(), ["information"], world.messages)
            self.assertIn("已写入", world.texts()[0])
            self.assertGreater(window._config_writer.latest_version, version_before)
            self.assertEqual(world.disk()["camera"]["exposure_us"], 44_000)
            # 没有另写别的文件。
            self.assertEqual({item["path"] for item in world.writes}, {str(Path(world.config_path))})

    def test_merged_outcome_says_so(self):
        with load_world(self.root) as world:
            window = world.window
            window._config_writer.pause()
            world.save(world.config_path)
            self.assertFalse(world.idle())
            window.sim_save_next_number = 99
            SimMainWindow._submit_sim_config_snapshot(window)     # 又来了一份更新的：前一份被合并
            window._config_writer.resume()
            world.wait_idle()
            self.assertEqual(world.levels(), ["information"])
            self.assertIn("连同之后的改动", world.texts()[0])

    def test_failing_to_register_the_write_outcome_says_unconfirmed_not_failed(self):
        # 快照已经交给写盘线程，只是登记结局出错：不能说“保存失败”，也不能让这次 Save 一直挂着。
        with load_world(self.root) as world:
            window = world.window

            def boom(_self, version, callback):
                raise RuntimeError("登记坏了")

            with mock.patch.object(SimMainWindow, "_watch_config_write", boom):
                world.save(world.config_path)
                world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            text = world.texts()[0]
            self.assertIn("无法确认", text)
            self.assertIn("登记坏了", text)
            self.assertNotIn("保存失败", text)
            self.assertFalse(window._save_pending)
            world.save(world.config_path)
            world.wait_idle()
            self.assertEqual(world.levels(), ["warning", "information"], world.messages)

    def test_write_failure_is_reported(self):
        fail = threading.Event()
        with load_world(self.root, fail_writes=fail) as world:
            fail.set()
            world.save(world.config_path)
            world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            self.assertIn("写盘失败", world.texts()[0])
            fail.clear()

    def test_the_save_ends_only_after_the_prompt_is_shown(self):
        # 与 Load 一致：提示弹出期间（对话框还开着）再点 Save/Load 仍被拒绝；提示出错也要结束。
        for label, error in (("正常", None), ("提示本身出错", RuntimeError("弹窗坏了"))):
            with self.subTest(label), TemporaryDirectory() as directory, load_world(Path(directory)) as world:
                window = world.window
                during = []
                original = SimMainWindow._show_settings_message

                def show(owner, level, title, text, _error=error):
                    if "还没有完成" not in text:
                        during.append((window._settings_op, window._save_pending))
                    original(owner, level, title, text)
                    if _error is not None and "还没有完成" not in text:
                        raise _error

                with mock.patch.object(SimMainWindow, "_show_settings_message", show):
                    world.save(world.config_path)
                    wait_for_qt_condition(lambda: bool(during) and window._settings_op is None, 8.0)
                self.assertEqual(during, [("save", True)], "弹提示时这次 Save 还没有结束")
                self.assertIsNone(window._settings_op)
                self.assertFalse(window._save_pending)

    def test_second_save_and_load_are_refused_while_a_save_waits_for_the_disk(self):
        with load_world(self.root) as world:
            window = world.window
            window._config_writer.pause()
            world.save(world.config_path)
            self.assertFalse(world.idle())
            world.save(world.config_path)
            world.load(self.root / "whatever.json")
            self.assertEqual(sum("还没有完成" in text for text in world.texts()), 2, world.messages)
            self.assertEqual(world.asked, ["save"], "被拒绝的 Save/Load 不再弹选文件对话框")
            window._config_writer.resume()
            world.wait_idle()
            world.save(world.config_path)
            world.wait_idle()
            self.assertEqual(world.levels()[-1], "information")


class SaveLockedPathBecameLinkTests(SaveTestBase):
    """锁里的固定路径（``lock.path``）变成了符号链接（第 4 轮）：读身份不跟随链接，写入报错并说明链接。

    本机建不了符号链接：``os.lstat`` 对该路径返回带 ``S_IFLNK`` 的结果、``os.path.islink`` 返回真。
    文件内容是另一套系统的配置——若读身份时跟随了链接，会误报“另一套系统”；实际应报保存失败并说明链接，
    任何文件都不写。
    """

    def test_link_is_reported_as_a_save_failure_not_as_another_system(self):
        import stat

        target = self.root / "pinned.json"
        write_payload(target, v25_payload(candidate_config(system="flm", red_laser_nm=647)))
        before = target.read_bytes()
        real_lstat = os.lstat
        real_islink = os.path.islink

        def same(path) -> bool:
            return os.path.normcase(os.fspath(path)) == os.path.normcase(str(target))

        def fake_lstat(path, *args, **kwargs):
            result = real_lstat(path, *args, **kwargs)
            if not same(path):
                return result
            return os.stat_result(
                (
                    stat.S_IFLNK | 0o777, result.st_ino, result.st_dev, result.st_nlink, result.st_uid,
                    result.st_gid, result.st_size, int(result.st_atime), int(result.st_mtime), int(result.st_ctime),
                )
            )

        def fake_islink(path):
            return True if same(path) else real_islink(path)

        with load_world(self.root) as world, mock.patch.object(os, "lstat", fake_lstat), mock.patch.object(
            os.path, "islink", fake_islink,
        ):
            world.save(target)
            world.wait_idle()
            self.assertEqual(world.levels(), ["critical"], world.messages)
            self.assertIn("保存失败", world.texts()[0])
            self.assertIn("符号链接", world.texts()[0])
            self.assertNotIn("另一套系统", world.texts()[0])
        self.assertEqual(target.read_bytes(), before, "任何文件都不能被写")
        self.assertEqual(sorted(p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")), [])


class SaveLockedPathReplacedTests(SaveTestBase):
    """锁里读身份时，固定路径在检查之后、打开之前被换成了别的普通文件（codex 第 5 轮 blocking）。

    ``read_pinned_bytes`` 发现打开的不是检查过的那个文件，抛 ``ConfigTargetLinkError``。身份没核对成就不能写：
    写入前的链接检查对普通文件放行，被换进来的另一套系统配置会被覆盖。本机用替身模拟：``os.fstat`` 对这个
    文件的句柄报另一个 ``st_ino``。应报保存失败，目标文件字节不变，也不留临时文件。
    """

    def test_target_replaced_between_check_and_open_is_a_save_failure_and_is_not_overwritten(self):
        target = self.root / "replaced.json"
        write_payload(target, v25_payload(candidate_config(system="flm", red_laser_nm=647)))
        before = target.read_bytes()
        identity = os.stat(target)
        real_fstat = os.fstat

        def fake_fstat(fd, *args, **kwargs):
            result = real_fstat(fd, *args, **kwargs)
            if (result.st_dev, result.st_ino) != (identity.st_dev, identity.st_ino):
                return result
            return os.stat_result(
                (
                    result.st_mode, result.st_ino + 1, result.st_dev, result.st_nlink, result.st_uid,
                    result.st_gid, result.st_size, int(result.st_atime), int(result.st_mtime), int(result.st_ctime),
                )
            )

        with load_world(self.root) as world, mock.patch.object(os, "fstat", fake_fstat):
            world.save(target)
            world.wait_idle()
            self.assertEqual(world.levels(), ["critical"], world.messages)
            self.assertIn("保存失败", world.texts()[0])
            self.assertIn("换成了另一个文件", world.texts()[0])
            self.assertNotIn("另一套系统", world.texts()[0])
        self.assertEqual(target.read_bytes(), before, "被换进来的文件不能被覆盖")
        self.assertEqual(sorted(p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")), [])


if __name__ == "__main__":
    unittest.main()
