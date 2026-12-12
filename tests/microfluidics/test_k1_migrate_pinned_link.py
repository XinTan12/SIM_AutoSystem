"""迁移命令 ``--write`` 拿锁之后固定路径变成符号链接的回归测试（第二步 codex 第 4 轮 blocking 第 2 条）。

作用：
    拿锁之后的两次快照核对和写后读回都读固定路径，不跟随末级链接：固定路径在拿锁之后、提问之后或写入之后
    变成链接时，核对的快照与预览时不同（或读回被拒），命令拒绝，任何文件都不写（写后读回的情形文件已写成，
    原样报告）。预览时读的目标是登记表路径，允许是链接，不在这里测。

    本机建不了符号链接：``os.lstat`` 替身在开关打开后，对锁住的固定路径返回带 ``S_IFLNK`` 的结果。

协作关系：
    下游：``systems.migrate_settings``、``sim_control.config_store``。
    复用 ``tests/microfluidics/test_migrate_settings.py`` 的样例和运行辅助。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from systems import migrate_settings
from tests.microfluidics.test_migrate_settings import (  # noqa: F401  # fixture 随导入一起可用
    Answers,
    backups,
    run,
    target_of,
)

OLD_BYTES = b'{"old": "content"}'


class LinkSwitch:
    """``os.lstat`` 替身：``on`` 打开后，``path`` 报成符号链接，其余路径照旧。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
        self.on = False
        self.path = os.path.normcase(os.path.realpath(path))
        real_lstat = os.lstat

        def fake(p, *args, **kwargs):
            if self.on and os.path.normcase(os.path.realpath(p)) == self.path:
                return os.stat_result((stat.S_IFLNK | 0o777, 1, 1, 1, 0, 0, 0, 0, 0, 0))
            return real_lstat(p, *args, **kwargs)

        monkeypatch.setattr(os, "lstat", fake)


@pytest.fixture
def prepared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """目标已存在（旧内容）；save 替身只记调用、不真写，开关由各用例打开。"""
    repo = tmp_path / "repo"
    target = target_of(repo)
    target.parent.mkdir(parents=True)
    target.write_bytes(OLD_BYTES)
    switch = LinkSwitch(monkeypatch, target)
    saves: list[Path] = []
    real_save = migrate_settings.save_app_config

    def save(config, path, *args, **kwargs):
        saves.append(Path(path))
        return real_save(config, path, *args, **kwargs)

    monkeypatch.setattr(migrate_settings, "save_app_config", save)
    return repo, target, switch, saves


def test_link_right_after_the_lock_is_refused_without_writing(backups, prepared, monkeypatch) -> None:
    config, last = backups
    repo, target, switch, saves = prepared
    real_acquire = migrate_settings.acquire_config_lock

    def acquire(path):
        lock = real_acquire(path)
        switch.on = True  # 拿到锁之后，固定路径变成了链接
        return lock

    monkeypatch.setattr(migrate_settings, "acquire_config_lock", acquire)

    outcome = run(repo, config, last, "--overwrite", "--write", answers=())  # 提问前就该拒绝

    assert outcome.code == 2, outcome.out + outcome.err
    assert "与预览时不同" in outcome.err
    assert saves == []
    assert target.read_bytes() == OLD_BYTES
    assert "已写入" not in outcome.out


def test_link_while_waiting_for_the_answer_is_refused_without_writing(backups, prepared) -> None:
    config, last = backups
    repo, target, switch, saves = prepared
    ask = Answers("y", hook=lambda: setattr(switch, "on", True))  # 用户确认之前，固定路径变成了链接

    outcome = run(repo, config, last, "--overwrite", "--write", answers=ask)

    assert outcome.code == 2, outcome.out + outcome.err
    assert "与预览时不同" in outcome.err
    assert saves == []
    assert target.read_bytes() == OLD_BYTES
    assert "已写入" not in outcome.out


def test_readback_refuses_a_link_that_appeared_after_the_write(backups, prepared, monkeypatch) -> None:
    config, last = backups
    repo, target, switch, saves = prepared
    real_save = migrate_settings.save_app_config

    def save_then_link(cfg, path, *args, **kwargs):
        result = real_save(cfg, path, *args, **kwargs)
        switch.on = True  # 写完之后读回之前，固定路径变成了链接
        return result

    monkeypatch.setattr(migrate_settings, "save_app_config", save_then_link)

    outcome = run(repo, config, last, "--overwrite", "--write", answers=("y",))

    assert outcome.code == 2, outcome.out + outcome.err
    assert "读回" in outcome.err
    assert "符号链接" in outcome.err
    assert "已写入" not in outcome.out
