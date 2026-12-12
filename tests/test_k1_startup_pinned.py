"""启动前检查读固定路径不跟随链接（第二步 codex 第 4 轮 blocking 第 2 条、non-blocking 第 2 条）。

作用：
    - ``plan_startup(config_path=...)`` 读固定路径：现在是符号链接就拒绝（``kind == "link"``），不走新建，
      拒绝文字写登记表路径、不带固定路径；
    - ``apply_startup_plan`` 新建后的读回也是固定路径读取：刚写出的是普通文件，读回时是链接一定不对，拒绝；
    - 登记表路径上有东西（如断开的符号链接）、固定路径的目标不存在：拒绝原因是说清两者关系的一句话，
      不再是通用的“找不到配置文件：<解析后的路径>”，也不带出解析后的路径。

    本机建不了符号链接：``os.lstat`` 对指定路径返回带 ``S_IFLNK`` 的结果。

协作关系：
    下游：``systems.startup``、``sim_control.config_store``。只用登记表和启动检查，不 import 系统专用代码。
"""

from __future__ import annotations

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sim_control.config_store import StrictConfigError, app_config_to_dict
from sim_control.models import AppConfig, BackendConfig
from systems import FLM
from systems.startup import apply_startup_plan, plan_startup

FLM_CONFIG = Path("systems/flm/config/sim_control_config.json")


def flm_payload() -> dict:
    config = AppConfig(system="flm", red_laser_nm=647, backend=BackendConfig(simulation_mode=True))
    return json.loads(json.dumps(app_config_to_dict(config)))


def lstat_says_link(target: Path):
    """``os.lstat`` 替身：``target`` 报成符号链接（文件不存在时照常抛 FileNotFoundError）。"""
    real_lstat = os.lstat

    def fake(path, *args, **kwargs):
        result = real_lstat(path, *args, **kwargs)  # 不存在时照常抛 FileNotFoundError
        if os.path.normcase(os.fspath(path)) != os.path.normcase(os.fspath(target)):
            return result
        return os.stat_result(
            (
                stat.S_IFLNK | 0o777, result.st_ino, result.st_dev, result.st_nlink, result.st_uid,
                result.st_gid, result.st_size, int(result.st_atime), int(result.st_mtime), int(result.st_ctime),
            )
        )

    return mock.patch.object(os, "lstat", fake)


class PinnedStartupReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(os.path.realpath(self._tmp.name))
        self.pinned = self.root / "elsewhere" / "pinned.json"
        self.pinned.parent.mkdir(parents=True)

    def snapshot(self) -> dict[str, bytes | None]:
        return {
            path.relative_to(self.root).as_posix(): (path.read_bytes() if path.is_file() else None)
            for path in sorted(self.root.rglob("*"))
        }

    def test_pinned_path_that_is_a_link_is_refused_not_recreated(self):
        self.pinned.write_text(json.dumps(flm_payload()), encoding="utf-8")  # 链接另一头是一份合法配置
        registered = self.root / FLM_CONFIG
        before = self.snapshot()

        with lstat_says_link(self.pinned):
            plan = plan_startup(FLM, repo_root=self.root, config_path=self.pinned)

        self.assertIsNotNone(plan.refusal, "跟随链接读到了别处的配置")
        self.assertFalse(plan.needs_create)
        self.assertIsNone(plan.config)
        self.assertIn("符号链接", plan.refusal)
        self.assertIn(str(registered), plan.refusal)
        self.assertNotIn("pinned.json", plan.refusal)
        self.assertEqual(self.snapshot(), before)
        with self.assertRaises(ValueError):
            apply_startup_plan(plan)

    def test_dangling_pinned_link_is_refused_with_kind_link_not_offered_for_creation(self):
        # 固定路径是断开的链接：exists() 为假，若按 missing 处理会提议新建，覆盖掉别人的链接。
        real_lstat = os.lstat
        pinned = self.pinned

        def fake(path, *args, **kwargs):
            if os.path.normcase(os.fspath(path)) == os.path.normcase(os.fspath(pinned)):
                return os.stat_result((stat.S_IFLNK | 0o777, 1, 1, 1, 0, 0, 0, 0, 0, 0))
            return real_lstat(path, *args, **kwargs)

        with mock.patch.object(os, "lstat", fake):
            plan = plan_startup(FLM, repo_root=self.root, config_path=self.pinned)

        self.assertIsNotNone(plan.refusal)
        self.assertFalse(plan.needs_create)
        self.assertIn("符号链接", plan.refusal)

    def test_readback_after_creation_refuses_a_link(self):
        plan = plan_startup(FLM, repo_root=self.root, config_path=self.pinned)
        self.assertTrue(plan.needs_create)

        with lstat_says_link(self.pinned):  # 写完之后读回时，路径成了链接
            with self.assertRaises(StrictConfigError) as caught:
                apply_startup_plan(plan)

        self.assertEqual(caught.exception.kind, "link")

    def test_missing_target_behind_a_registered_path_has_a_clear_reason(self):
        registered = self.root / FLM_CONFIG
        registered.parent.mkdir(parents=True)
        registered.write_text("{}", encoding="utf-8")  # 登记表路径上有东西（真机上是断开的符号链接）
        missing = self.root / "gone" / "resolved_target.json"
        before = self.snapshot()

        plan = plan_startup(FLM, repo_root=self.root, config_path=missing)

        self.assertIsNotNone(plan.refusal)
        self.assertFalse(plan.needs_create)
        self.assertIn(str(registered), plan.refusal)
        self.assertIn("指向的文件不存在", plan.refusal)
        self.assertNotIn("找不到配置文件", plan.refusal)
        self.assertNotIn("resolved_target.json", plan.refusal, "不能带出解析后的路径")
        self.assertEqual(self.snapshot(), before)
        self.assertFalse(missing.exists())

    def test_without_a_lock_path_the_registered_link_is_still_followed(self):
        """不给 ``config_path``（直接调用、没有拿锁）：按登记表路径读，照旧跟随链接，不按固定路径拒绝。"""
        registered = self.root / FLM_CONFIG
        registered.parent.mkdir(parents=True)
        registered.write_text(json.dumps(flm_payload()), encoding="utf-8")
        with lstat_says_link(registered):
            plan = plan_startup(FLM, repo_root=self.root)
        self.assertIsNone(plan.refusal)
        self.assertFalse(plan.needs_create)

    def test_plain_missing_config_still_asks_to_create(self):
        plan = plan_startup(FLM, repo_root=self.root, config_path=self.pinned)

        self.assertTrue(plan.needs_create)
        self.assertIsNone(plan.refusal)


if __name__ == "__main__":
    unittest.main()
