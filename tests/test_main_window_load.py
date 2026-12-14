"""共用 SIM 主界面的 Load（第二步 C5，方案第 6 项“Load”第 1–9 步）。

作用：
    钉住 ``btn_loadConfigureSettings_function`` 的前半段：解析、校验、互锁、先关光，以及不涉及硬件命令的
    完整 Load（仿真后端、没有 controller）：

    - 每种拒绝和中止（BOM、坏 JSON、无关 JSON、v27 配置或副本、身份不符、FLM 遇到身份未知的老参数文件、
      ``camera.exposure_us`` 是 ``"abc"``、某个数值 ``NaN``、DAQ 线位不合法、互锁、关光没确认、硬件命令线程
      不空闲）都不改界面和配置、不暂停写盘、不弹“成功”；
    - v25 导出和旧版整份配置都先关光；
    - 成功：SIM 设置、保存路径回填，最终快照只提交一次，写成后一个提示里说明配置文件已写入；
    - 写盘失败：提示失败、不说成功；
    - Load 或 Save 进行中再点 Load：被拒绝，提示“上一次加载或保存还没有完成”；
    - 回填控件出错和派发被拒绝：都走收尾，写盘恢复，配置是 Load 之前的线位，之后能再次 Load。

维护要点：
    - 窗口和对话框的工具在 ``tests/load_save_support.py``；真实后端路径（后台硬件命令）的测试在
      ``tests/test_main_window_daq_sync.py``。
    - 选文件对话框、提示框都经 ``_choose_settings_file`` / ``_show_settings_message``，测试里换成记录用的替身。
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import threading
import types
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from sim_control.main_window import SimMainWindow  # noqa: E402
from sim_control.main_window.settings import _LoadSession  # noqa: E402
from sim_control.models import AppConfig  # noqa: E402
from tests.load_save_support import (  # noqa: E402
    BASE_DEVICE,
    CANDIDATE_DEVICE,
    base_config,
    candidate_config,
    daq_config,
    legacy_full_payload,
    load_world,
    qt_app,
    v25_payload,
    write_config_file,
    write_payload,
)
from tests.sim_main_window_support import wait_for_qt_condition  # noqa: E402


class LoadTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def assert_nothing_changed(self, world, before_config, before_ui, before_version):
        window = world.window
        self.assertEqual(world.config_dump(), before_config, "配置变了")
        self.assertEqual(world.ui_snapshot(), before_ui, "界面变了")
        self.assertEqual(window._config_writer.latest_version, before_version, "提交过快照")
        self.assertFalse(window._config_writer.paused, "写盘线程还暂停着")
        self.assertTrue(world.idle(), "Load 还显示进行中")
        self.assertEqual(world.writes, [], "落过盘")
        self.assertEqual(len(world.messages), 1, world.messages)
        self.assertNotIn("已加载", world.messages[0][2], "弹了“成功”提示")


class LoadRejectionTests(LoadTestBase):
    """候选文件有问题：整份拒绝，界面、配置、写盘线程都不动。"""

    def bad_files(self) -> dict[str, str]:
        files = {}
        good = v25_payload()
        # BOM
        bom = self.root / "bom.json"
        bom.write_bytes(b"\xef\xbb\xbf" + json.dumps(good).encode("utf-8"))
        files["BOM"] = str(bom)
        # 坏 JSON
        broken = self.root / "broken.json"
        broken.write_text("{\"daq\": ", encoding="utf-8")
        files["坏 JSON"] = str(broken)
        # 无关 JSON
        files["无关 JSON"] = write_payload(self.root / "unrelated.json", {"随便": [1, 2, 3]})
        # 版本比程序新：整份配置和旧参数文件里的 sim_control 副本
        newer = copy.deepcopy(good)
        newer["config_version"] = 27
        files["v27 配置"] = write_payload(self.root / "v27.json", newer)
        files["v27 副本"] = write_payload(self.root / "v27_copy.json", {"sim_control": newer})
        # 身份不符：另一套系统的配置
        other = candidate_config(system="flm", red_laser_nm=647)
        files["身份不符"] = write_payload(self.root / "flm.json", v25_payload(other))
        # 原始字段：曝光是字符串
        bad_exposure = copy.deepcopy(good)
        bad_exposure["camera"]["exposure_us"] = "abc"
        files["曝光 abc"] = write_payload(self.root / "exposure.json", bad_exposure)
        # 数值 NaN（json.dumps 会写成 NaN 字面量）
        nan = copy.deepcopy(good)
        nan["z_scan"]["step_um"] = float("nan")
        files["NaN"] = write_payload(self.root / "nan.json", nan)
        # DAQ 线位不合法：两个角色用同一条线
        bad_daq = copy.deepcopy(good)
        bad_daq["daq"]["slm_trigger_line"] = bad_daq["daq"]["slm_enable_line"]
        files["DAQ 线位重复"] = write_payload(self.root / "daq.json", bad_daq)
        return files

    def test_each_bad_file_is_rejected_without_touching_anything(self):
        for label, path in self.bad_files().items():
            with self.subTest(label), TemporaryDirectory() as directory:
                with load_world(Path(directory)) as world:
                    before = (world.config_dump(), world.ui_snapshot(), world.window._config_writer.latest_version)
                    world.load(path)
                    world.wait_idle()
                    self.assert_nothing_changed(world, *before)

    def test_opposite_red_wavelength_is_rejected_before_config_or_daq_changes(self):
        path = write_config_file(self.root / "wrong_red.json", candidate_config(red_laser_nm=647))
        with load_world(self.root) as world:
            world.window._expected_red_laser_nm = 638
            before = (world.config_dump(), world.ui_snapshot(), world.window._config_writer.latest_version)
            world.load(path)
            world.wait_idle()
            self.assert_nothing_changed(world, *before)
            self.assertIn("638 nm", world.texts()[0])
            self.assertIn("647 nm", world.texts()[0])

    def test_unidentified_legacy_params_are_rejected_by_a_system_without_own_parameters(self):
        # 没有 sim_control 段的老参数文件：身份未知。基类窗口（FLM 同款）没有系统参数键，不接受。
        path = write_payload(self.root / "legacy.json", {"sim_save_folder": "x", "spb_sCMOS_exposureTime": 30})
        with load_world(self.root) as world:
            before = (world.config_dump(), world.ui_snapshot(), world.window._config_writer.latest_version)
            world.load(path)
            world.wait_idle()
            self.assert_nothing_changed(world, *before)
            self.assertIn("身份", world.texts()[0])

    def test_values_that_cannot_be_filled_back_into_the_controls_reject_the_whole_file(self):
        # 回填要用的换算（SIM 相机值、保存路径）在候选上先跑一遍：任何一个抛错，整份拒绝、什么都不动。
        path = write_config_file(self.root / "candidate.json", candidate_config())
        for name in ("_compute_sim_control_values", "_compute_save_control_values"):
            with self.subTest(name), TemporaryDirectory() as directory, load_world(Path(directory)) as world:
                window = world.window
                before = (world.config_dump(), world.ui_snapshot(), window._config_writer.latest_version)
                stop = mock.Mock()
                with mock.patch.object(window, "stop_immediate_live_mode", stop), \
                        mock.patch.object(SimMainWindow, name, side_effect=ValueError("换算出错")):
                    world.load(path)
                    world.wait_idle()
                self.assert_nothing_changed(world, *before)
                self.assertIn("设置里的值没法回填到界面", world.texts()[0])
                self.assertIn("换算出错", world.texts()[0])
                self.assertFalse(stop.called, "拒绝发生在关光之前")
                self.assertIsNone(window._load_session)

    def test_cancelling_the_file_dialog_does_nothing(self):
        with load_world(self.root) as world:
            version = world.window._config_writer.latest_version
            world.window.btn_loadConfigureSettings_function()
            self.assertEqual(world.messages, [])
            self.assertEqual(world.window._config_writer.latest_version, version)
            self.assertTrue(world.idle())


class LoadInterlockTests(LoadTestBase):
    def candidate_path(self) -> str:
        return write_config_file(self.root / "candidate.json", candidate_config())

    def run_blocked(self, patches, *, expect_text: str | None = None, stop_called: bool | None = None):
        path = self.candidate_path()
        with load_world(self.root) as world:
            window = world.window
            before = (world.config_dump(), world.ui_snapshot(), window._config_writer.latest_version)
            stop = mock.Mock()
            with mock.patch.object(window, "stop_immediate_live_mode", stop):
                with contextlib.ExitStack() as stack:
                    for patcher in patches(window, stop):
                        stack.enter_context(patcher)

                    world.load(path)
                    world.wait_idle()
            self.assert_nothing_changed(world, *before)
            if expect_text is not None:
                self.assertIn(expect_text, world.texts()[0])
            if stop_called is not None:
                self.assertEqual(stop.called, stop_called)
            self.assertIsNone(window._load_session)

    def test_sim_alignment_blocks_load(self):
        def patches(window, stop):
            return [mock.patch.object(SimMainWindow, "_block_during_sim_alignment", return_value=True)]

        # _block_during_sim_alignment 自己会弹提示，这里替成不弹的；Load 不再另外提示，所以没有“消息”可核对。
        path = self.candidate_path()
        with load_world(self.root) as world:
            window = world.window
            before = (world.config_dump(), world.ui_snapshot(), window._config_writer.latest_version)
            with mock.patch.object(SimMainWindow, "_block_during_sim_alignment", return_value=True):
                world.load(path)
            world.wait_idle()
            self.assertEqual(world.config_dump(), before[0])
            self.assertEqual(world.ui_snapshot(), before[1])
            self.assertEqual(window._config_writer.latest_version, before[2])
            self.assertFalse(window._config_writer.paused)
            self.assertNotIn("已加载", " ".join(world.texts()))

    def test_runtime_busy_blocks_load_before_stopping_the_light(self):
        self.run_blocked(
            lambda window, stop: [mock.patch.object(SimMainWindow, "_sim_runtime_busy", return_value=True)],
            expect_text="暂不能加载", stop_called=False,
        )

    def test_widefield_blocks_load(self):
        self.run_blocked(
            lambda window, stop: [mock.patch.object(SimMainWindow, "_widefield_owns_hardware", return_value=True)],
            expect_text="暂不能加载", stop_called=False,
        )

    def test_light_not_confirmed_off_aborts_with_the_new_wording(self):
        self.run_blocked(
            lambda window, stop: [
                mock.patch.object(window, "_immediate_live_active_or_pending", return_value=True),
            ],
            expect_text="找样品激光还没有确认关闭，请等它关闭后再加载", stop_called=True,
        )

    def test_command_thread_busy_after_light_off_aborts(self):
        def patches(window, stop):
            def stop_then_busy(*args, **kwargs):
                window._sim_hardware_command_thread = mock.Mock(name="busy thread")

            stop.side_effect = stop_then_busy
            return []

        path = self.candidate_path()
        with load_world(self.root) as world:
            window = world.window
            before = (world.config_dump(), world.ui_snapshot(), window._config_writer.latest_version)
            stop = mock.Mock()
            patches(window, stop)
            with mock.patch.object(window, "stop_immediate_live_mode", stop):
                world.load(path)
            try:
                world.wait_idle()
                self.assertIn("稍后再试", world.texts()[0])
                self.assertEqual(world.config_dump(), before[0])
                self.assertEqual(world.ui_snapshot(), before[1])
                self.assertFalse(window._config_writer.paused)
            finally:
                window._sim_hardware_command_thread = None

    def test_v25_export_and_old_full_config_also_turn_the_light_off_first(self):
        for label, payload in (
            ("v25 导出", v25_payload()),
            ("旧版整份配置", legacy_full_payload()),
            ("旧参数文件 sim_control 段", {"sim_control": legacy_full_payload()}),
        ):
            with self.subTest(label), TemporaryDirectory() as directory:
                path = write_payload(Path(directory) / "candidate.json", payload)
                with load_world(Path(directory)) as world:
                    window = world.window
                    stop = mock.Mock()
                    with mock.patch.object(window, "stop_immediate_live_mode", stop):
                        world.load(path)
                    world.wait_idle()
                    stop.assert_called_once_with(reset_dropdown=False)
                    self.assertEqual(world.levels(), ["information"], world.messages)


class LoadSuccessTests(LoadTestBase):
    def test_v25_file_fills_sim_settings_save_path_and_writes_the_final_snapshot_once(self):
        path = write_config_file(self.root / "candidate.json", candidate_config())
        with load_world(self.root) as world:
            window = world.window
            writer = window._config_writer
            version_before = writer.latest_version
            world.load(path)
            world.wait_idle()
            self.assertEqual(world.levels(), ["information"], world.messages)
            self.assertIn("已加载", world.texts()[0])
            self.assertIn("已写入", world.texts()[0])
            config = window.sim_app_config
            self.assertEqual(config.camera.exposure_us, 20_000)
            self.assertEqual(config.selected_laser_nm, 561)
            self.assertEqual(config.daq.device_name, CANDIDATE_DEVICE)
            ui = window.ui
            self.assertEqual(ui.spb_sCMOS_exposureTime.value(), 20)
            self.assertEqual(ui.cmb_main_daq_device.currentText(), CANDIDATE_DEVICE)
            self.assertEqual(ui.cmb_main_daq_slm_enable.currentText(), f"{CANDIDATE_DEVICE}/port0/line0")
            self.assertEqual(ui.edit_main_savePath_prefix.text(), "loaded")
            self.assertEqual(ui.spb_main_savePath_startNumber.value(), 7)
            self.assertFalse(writer.paused)
            # 本机配置的文件路径没变，最终快照写到它上面，只提交了一次（扫描可能另外调高编号）。
            self.assertEqual(config.config_path, world.config_path)
            self.assertEqual(world.disk_device(), CANDIDATE_DEVICE)
            self.assertEqual(world.disk()["camera"]["exposure_us"], 20_000)
            self.assertEqual(world.disk()["save"]["suffix"], "loaded")
            devices_written = [item["device"] for item in world.writes]
            self.assertEqual(devices_written[0], CANDIDATE_DEVICE, "磁盘上出现过 Load 之前的内容")
            self.assertEqual(set(devices_written), {CANDIDATE_DEVICE})

    def test_write_failure_is_reported_as_failure_not_success(self):
        path = write_config_file(self.root / "candidate.json", candidate_config())
        fail = threading.Event()
        with load_world(self.root, fail_writes=fail) as world:
            window = world.window
            fail.set()    # 窗口建好之后才让写盘失败（构造时的写盘要成功）
            world.load(path)
            world.wait_idle()
            self.assertEqual(world.levels(), ["warning"], world.messages)
            text = world.texts()[0]
            self.assertIn("写入失败", text)
            self.assertNotIn("已写入", text)
            self.assertNotIn("Loaded Successfully", text)
            # 设置已在界面上生效。
            self.assertEqual(window.sim_app_config.daq.device_name, CANDIDATE_DEVICE)
            fail.clear()

    def test_unreadable_candidate_after_a_good_load_still_loads_again(self):
        good = write_config_file(self.root / "candidate.json", candidate_config())
        bad = write_payload(self.root / "bad.json", {"随便": 1})
        with load_world(self.root) as world:
            world.load(good)
            world.wait_idle()
            world.load(bad)
            world.wait_idle()
            world.load(good)
            world.wait_idle()
            self.assertEqual(world.levels(), ["information", "warning", "information"])


class LoadExclusivityTests(LoadTestBase):
    def test_second_load_or_save_is_refused_while_a_load_is_pending(self):
        path = write_config_file(self.root / "candidate.json", candidate_config())
        with load_world(self.root) as world:
            window = world.window
            window._config_writer.pause()  # 让写盘结局一直不来，Load 停在“等写盘”
            world.load(path)
            self.assertFalse(world.idle())
            world.load(path)
            world.save(self.root / "export.json")
            refused = [text for level, _title, text in world.messages if "还没有完成" in text]
            self.assertEqual(len(refused), 2, world.messages)
            self.assertEqual(world.asked.count("load"), 1, "被拒绝的 Load 不该再弹选文件对话框")
            self.assertEqual(world.asked.count("save"), 0)
            window._config_writer.resume()
            world.wait_idle()
            # 结束之后又能 Load 和 Save。
            world.load(path)
            world.wait_idle()
            self.assertEqual(world.levels()[-1], "information")


class LoadFailureBeforeHardwareTests(LoadTestBase):
    """暂停写盘之后、硬件命令之前出错：都走收尾，写盘恢复，配置是 Load 之前的线位。"""

    def test_exception_while_refilling_controls_finishes_the_load(self):
        path = write_config_file(self.root / "candidate.json", candidate_config())
        with load_world(self.root) as world:
            window = world.window
            with mock.patch.object(window, "_init_recon_module_from_config", side_effect=RuntimeError("回填出错")):
                world.load(path)
                world.wait_idle()
            writer = window._config_writer
            self.assertFalse(writer.paused)
            self.assertEqual(window.sim_app_config.daq.device_name, BASE_DEVICE)
            self.assertEqual(window.ui.cmb_main_daq_device.currentText(), BASE_DEVICE)
            self.assertEqual(world.disk_device(), BASE_DEVICE)
            self.assertNotIn("information", world.levels())
            self.assertTrue(any("回填出错" in text for text in world.texts()), world.messages)
            # 之后能再次 Load 和 Save。
            world.load(path)
            world.wait_idle()
            self.assertEqual(world.levels()[-1], "information")
            self.assertEqual(window.sim_app_config.daq.device_name, CANDIDATE_DEVICE)
            world.save(self.root / "export.json")
            world.wait_idle()
            self.assertTrue((self.root / "export.json").exists())


class LoadReportWordingTests(unittest.TestCase):
    """``_load_report`` 拼出来的整句：每条问题自带句号，有问题时开头不说“已加载。”。

    用不带真窗口的替身当 ``self``：``_load_report`` 只用到提示框、DAQ 同步标志和结束进行中状态这几项。
    """

    def report(self, outcome: str, detail: str, problems: list[str]):
        shown = []
        host = types.SimpleNamespace(_settings_op="load", _load_session=None, _save_pending=False)
        session = _LoadSession(
            candidate=None, parsed_system=None, has_sim=False, base_daq=daq_config(BASE_DEVICE),
        )
        session.problems.extend(problems)
        host._load_session = session
        with mock.patch.object(
            SimMainWindow, "_show_settings_message", lambda _self, level, title, text: shown.append((level, text)),
        ):
            SimMainWindow._load_report(host, session, outcome, detail)
        self.assertIsNone(host._settings_op, "提示之后这次 Load 才结束")
        self.assertEqual(len(shown), 1)
        return shown[0]

    def test_without_problems_it_is_a_plain_success(self):
        self.assertEqual(self.report("written", "", []), ("information", "已加载。配置文件已写入。"))
        self.assertEqual(
            self.report("merged", "", []), ("information", "已加载。配置文件已写入（连同之后的改动）。"),
        )

    def test_problems_end_with_a_full_stop_and_the_opening_admits_them(self):
        level, text = self.report(
            "written", "",
            ["硬件命令没有完成：派发硬件命令时出错：dispatch boom", "回填界面时出错：控件没了。"],
        )
        self.assertEqual(level, "warning")
        self.assertEqual(
            text,
            "已加载，但有问题：硬件命令没有完成：派发硬件命令时出错：dispatch boom。回填界面时出错：控件没了。配置文件已写入。",
        )

    def test_unwritten_outcome_with_problems(self):
        level, text = self.report("unwritten", "", ["处理硬件结果时出错：bug"])
        self.assertEqual(level, "warning")
        self.assertEqual(text, "已加载，但有问题：处理硬件结果时出错：bug。配置文件没有写入（最终配置没有交给写盘线程）。")

    def test_unconfirmed_outcome_says_the_snapshot_was_handed_over(self):
        level, text = self.report("unconfirmed", "登记坏了", ["处理硬件结果时出错：bug"])
        self.assertEqual(level, "warning")
        self.assertEqual(
            text,
            "已加载，但有问题：处理硬件结果时出错：bug。"
            "最终配置已交给写盘线程，但无法确认是否写成（登记坏了）；关窗时会再写一次，也可以再点一次 Save。",
        )
        level, text = self.report("unconfirmed", "登记坏了", [])
        self.assertEqual(level, "warning")
        self.assertTrue(text.startswith("已加载。最终配置已交给写盘线程"), text)

    def test_failed_write_keeps_its_own_wording_and_separates_the_problems(self):
        level, text = self.report("failed", "磁盘已满", ["处理硬件结果时出错：bug"])
        self.assertEqual(level, "warning")
        self.assertEqual(
            text,
            "设置已加载到界面，但配置文件写入失败：磁盘已满。设置已在界面上生效，关窗时会再写一次，也可以再点一次 Save。"
            "另外有问题：处理硬件结果时出错：bug。",
        )


if __name__ == "__main__":
    unittest.main()
