"""独立 SIM 采集 GUI 命令行入口（``sim_control.sim_acquisition_app``）的测试。

作用：
    1. ``--config`` 必填：缺失或为空时 argparse 报错退出（退出码非 0），不创建 QApplication。
    2. ``--config`` 指向的文件不存在时：stderr 说明、返回 2、不创建任何文件和窗口。指向两套系统
       拆分前的旧位置 ``<仓库根>/config/sim_control_config.json``（按 resolve 后比较）时说明里列出新位置，
       其它路径提示先用本系统入口生成配置（窗口会在缺失路径新建微流控身份的默认配置，FLM 路径上尤其不行）。
    3. 文件存在时（包括旧位置文件仍存在）照旧创建 QApplication 和 ``SimControlWindow``。

协作关系：
    上游：``unittest``、``unittest.mock``。
    下游：``sim_control.sim_acquisition_app``。

维护要点：
    - 不真的创建 QApplication 或窗口：``QApplication`` 与 ``SimControlWindow`` 都换成 mock。
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sim_control import sim_acquisition_app  # noqa: E402

REAL_RETIRED_CONFIG_PATH = PROJECT_ROOT / "config" / "sim_control_config.json"


class SimAcquisitionAppCliTests(unittest.TestCase):
    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.temp_root = Path(temp_dir.name)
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

    def test_existing_file_at_retired_location_keeps_original_startup(self):
        retired = self.temp_root / "config" / "sim_control_config.json"
        retired.parent.mkdir(parents=True)
        retired.write_text("{}", encoding="utf-8")

        with mock.patch.object(sim_acquisition_app, "RETIRED_CONFIG_PATH", retired):
            result, stderr = self._run_main("--config", str(retired))

        self.assertEqual(result, 0)
        self.assertEqual(stderr, "")
        self.window_cls.assert_called_once_with(config_path=str(retired))

    def test_missing_config_returns_2_without_creating_anything(self):
        # 例如 FLM 那台还没运行过 start_flm.cmd：不能让窗口在 FLM 路径新建一份微流控身份的默认配置。
        config_path = self.temp_root / "systems" / "flm" / "config" / "sim_control_config.json"

        result, stderr = self._run_main("--config", str(config_path))

        self.assertEqual(result, 2)
        self.assertIn(str(config_path), stderr)
        self.assertIn("不新建配置", stderr)
        self.assertIn("start_flm.cmd", stderr)
        self.assertNotIn("该路径已不再使用", stderr)
        self.assertFalse(config_path.exists())
        self.assertFalse(config_path.parent.exists())
        self._assert_no_qt_objects_created()

    def test_directory_is_not_accepted_as_config(self):
        result, stderr = self._run_main("--config", str(self.temp_root))

        self.assertEqual(result, 2)
        self.assertIn("配置文件不存在", stderr)
        self._assert_no_qt_objects_created()

    def test_other_config_paths_start_window_as_before(self):
        config_path = self.temp_root / "flm" / "sim_control_config.json"
        config_path.parent.mkdir(parents=True)
        config_path.write_text("{}", encoding="utf-8")

        result, stderr = self._run_main("--config", str(config_path))

        self.assertEqual(result, 0)
        self.assertEqual(stderr, "")
        self.qapp.assert_called_once()
        self.window_cls.assert_called_once_with(config_path=str(config_path))
        self.window_cls.return_value.show.assert_called_once_with()
        self.qapp.return_value.exec_.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
