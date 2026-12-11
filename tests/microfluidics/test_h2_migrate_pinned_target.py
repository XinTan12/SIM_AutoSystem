"""迁移命令 ``--write`` 在拿锁之后用同一个固定目标的回归测试（第二步 codex 第 2 轮第 2 条）。

作用：
    目标配置是符号链接时，拿锁按真实路径 A 命名互斥量；拿到锁之后的核对、提问之后的再核对、写入和写后严格读回
    都必须用 ``ConfigLock.path``（A），不能再按原路径解析第二次（链接在等用户输入期间被改指 B 的话，
    会锁住 A、写入 B）。不依赖建符号链接的特权：替身 ``os.path.realpath`` 在拿锁之前把链接路径映射到 A，
    拿到锁之后映射到 B（照 ``tests/test_config_v25.py`` 的做法）。断言拿锁之后的快照核对、写入、读回都是 A，
    B 既不被读也不被写，给用户看的路径照旧是原路径。

协作关系：
    下游：``systems.migrate_settings``、``sim_control.config_lock``、``sim_control.config_store``。
    复用 ``tests/microfluidics/test_migrate_settings.py`` 的样例和运行辅助。

维护要点：
    - 放在 ``tests/microfluidics/``：用到微流控参数表和同目录的迁移测试样例。
    - 每个用例用自己的 ``tmp_path``（同一进程对同一路径第二次拿锁也被拒）。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from sim_control.config_store import load_app_config_strict
from systems import migrate_settings
from tests.microfluidics.test_migrate_settings import (  # noqa: F401  # fixture 随导入一起可用
    Answers,
    backups,
    check_microfluidics_settings,
    run,
    target_of,
    write_json,
)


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


@pytest.fixture
def swapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """装好替身：返回 (link, A, B, events, realpath)。拿到锁之后链接改指 B；events 记锁和快照核对用到的路径。"""
    repo = tmp_path / "repo"
    link = target_of(repo)
    target_a = tmp_path / "real_a" / "cfg.json"
    target_b = tmp_path / "real_b" / "cfg.json"
    realpath = FlippingRealpath(link, target_a, target_b)
    events: list[tuple[str, Path]] = []

    real_acquire = migrate_settings.acquire_config_lock
    real_snapshot = migrate_settings._snapshot
    real_load = migrate_settings.load_app_config_strict
    real_save = migrate_settings.save_app_config

    def acquire(path):
        lock = real_acquire(path)
        realpath.flipped = True  # 等用户输入时，链接被改指
        events.append(("lock", Path(path)))
        return lock

    def snapshot(path):
        events.append(("snapshot", Path(path)))
        return real_snapshot(path)

    def load(path, *args, **kwargs):
        events.append(("load", Path(path)))
        return real_load(path, *args, **kwargs)

    def save(config, path, *args, **kwargs):
        events.append(("save", Path(path)))
        return real_save(config, path, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", realpath)
    monkeypatch.setattr(migrate_settings, "acquire_config_lock", acquire)
    monkeypatch.setattr(migrate_settings, "_snapshot", snapshot)
    monkeypatch.setattr(migrate_settings, "load_app_config_strict", load)
    monkeypatch.setattr(migrate_settings, "save_app_config", save)
    return repo, link, target_a, target_b, events


def after_lock(events: list[tuple[str, Path]]) -> list[tuple[str, Path]]:
    index = next(i for i, (kind, _) in enumerate(events) if kind == "lock")
    return events[index + 1 :]


def test_write_checks_writes_and_reads_back_the_locked_target_not_the_swapped_one(backups, swapped) -> None:
    config, last = backups
    repo, link, target_a, target_b, events = swapped
    # B 是链接被改指之后的另一份配置（可能正被别的程序锁着）；A 还不存在，要新建
    target_b.parent.mkdir(parents=True)
    target_b.write_text('{"other": "program owns this"}', encoding="utf-8")
    bytes_b = target_b.read_bytes()

    ask = Answers("y")
    outcome = run(repo, config, last, "--write", answers=ask)

    assert outcome.code == 0, outcome.err
    later = after_lock(events)
    kinds = [kind for kind, _ in later]
    assert kinds == ["snapshot", "snapshot", "save", "load"], kinds  # 拿锁后核对、提问后再核对、写入、读回
    assert {path for _, path in later} == {target_a}, "拿锁之后用了锁住的那份以外的路径"
    assert target_a.is_file()
    loaded = load_app_config_strict(target_a, system="microfluidics", check_system_settings=check_microfluidics_settings)
    assert loaded.system == "microfluidics"
    assert target_b.read_bytes() == bytes_b, "B 被写了"
    # 给用户看的路径照旧是原路径（链接路径），不是真实路径
    assert str(link) in ask.prompts[0]
    assert f"已写入：{link}" in outcome.out


def test_overwrite_replaces_the_locked_target_and_leaves_the_swapped_one(backups, swapped) -> None:
    config, last = backups
    repo, link, target_a, target_b, events = swapped
    for path in (target_a, target_b):
        path.parent.mkdir(parents=True)
        path.write_text('{"old": "content"}', encoding="utf-8")
    bytes_b = target_b.read_bytes()
    # 预览读的是原路径（链接路径本身这里是个空位）：让它和 A 的内容一致，核对才能通过
    link.parent.mkdir(parents=True)
    link.write_bytes(target_a.read_bytes())
    link_bytes = link.read_bytes()

    outcome = run(repo, config, last, "--overwrite", "--write", answers=("y",))

    assert outcome.code == 0, outcome.err
    assert {path for _, path in after_lock(events)} == {target_a}
    assert target_a.read_bytes() != b'{"old": "content"}'
    assert target_b.read_bytes() == bytes_b, "B 被写了"
    assert link.read_bytes() == link_bytes, "链接路径本身被当成了写入目标"

