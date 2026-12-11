"""Save 登记写盘结局失败时，进行中标记要等提示弹完再清（第二步 codex 第 4 轮 non-blocking 第 1 条）。

作用：
    钉住与 Load 一致的串行约定：“同一时间只进行一个 Load 或 Save”从开始到给出结果提示为止。
    登记失败分支（``_watch_config_write`` 抛异常）以前在弹 warning 之前就把 ``_save_pending``、``_settings_op``
    清掉，提示弹出期间再点 Save/Load 不会被拒绝；现在弹完才清，弹窗本身出错也要清。

维护要点：
    - 替换 ``_show_settings_message`` 记下弹窗那一刻的两个标记；Load/Save 的测试环境来自 ``tests/load_save_support.py``。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from sim_control.main_window import SimMainWindow  # noqa: E402
from tests.load_save_support import load_world, qt_app  # noqa: E402


class SaveRegisterFailureSerialTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = qt_app()

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_busy_flags_stay_until_the_unconfirmed_warning_returns(self):
        # 弹窗本身出错时，异常照旧交给按钮入口的兜底（再弹“保存失败”）；标记同样要清掉。
        for label, error, prefix in (
            ("正常", None, ["warning"]),
            ("弹窗本身出错", RuntimeError("弹窗坏了"), ["warning", "critical"]),
        ):
            with self.subTest(label), TemporaryDirectory() as directory, load_world(Path(directory)) as world:
                window = world.window
                during = []
                original = SimMainWindow._show_settings_message

                def boom(_self, version, callback):
                    raise RuntimeError("登记坏了")

                def show(owner, level, title, text, _error=error):
                    original(owner, level, title, text)
                    if level == "warning":
                        during.append((level, window._settings_op, window._save_pending))
                        if _error is not None:
                            raise _error

                with mock.patch.object(SimMainWindow, "_watch_config_write", boom), mock.patch.object(
                    SimMainWindow, "_show_settings_message", show,
                ):
                    world.save(world.config_path)
                self.assertEqual(during, [("warning", "save", True)], "弹提示时这次 Save 还没有结束")
                self.assertIn("无法确认", world.texts()[0])
                self.assertIsNone(window._settings_op, "弹完（或弹窗出错）之后标记已清")
                self.assertFalse(window._save_pending)
                # 之后能再 Save：这次登记正常，写成后给出“已写入”。
                world.save(world.config_path)
                world.wait_idle()
                self.assertEqual(world.levels(), [*prefix, "information"], world.messages)

    def test_a_second_save_or_load_during_the_warning_is_refused(self):
        with load_world(self.root) as world:
            window = world.window
            seen = []
            original = SimMainWindow._show_settings_message

            def boom(_self, version, callback):
                raise RuntimeError("登记坏了")

            def show(owner, level, title, text):
                if level == "warning" and "无法确认" in text:
                    # 提示还开着：再点 Save/Load 都应被“还没有完成”的提示拒绝，不开始新的操作。
                    world.paths.extend([world.config_path, str(self.root / "whatever.json")])
                    window.btn_saveConfigureSettings_function()
                    window.btn_loadConfigureSettings_function()
                    seen.append(window._settings_op)
                original(owner, level, title, text)

            with mock.patch.object(SimMainWindow, "_watch_config_write", boom), mock.patch.object(
                SimMainWindow, "_show_settings_message", show,
            ):
                world.save(world.config_path)
            self.assertEqual(seen, ["save"])
            self.assertEqual(sum("还没有完成" in text for text in world.texts()), 2, world.messages)
            self.assertIsNone(window._settings_op)


if __name__ == "__main__":
    unittest.main()
