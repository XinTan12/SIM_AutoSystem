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

    def snapshot(path, **kwargs):
        events.append(("snapshot", Path(path)))
        return real_snapshot(path, **kwargs)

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


# ---------------------------------------------------------------------------
# 第 3 轮 blocking 第 1 条：拿锁后确认目标仍是预览时那个文件、复查两份备份
# ---------------------------------------------------------------------------


def _assert_nothing_written(outcome, config: Path, bytes_config: bytes) -> None:
    assert outcome.code == 2, outcome.out + outcome.err
    assert config.read_bytes() == bytes_config, "备份被改了"
    assert "已写入" not in outcome.out
    assert "备份文件没有被改动" not in outcome.out


def test_target_repointed_to_the_config_backup_before_the_lock_is_refused(
    backups, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预览时目标是 A（字节与备份 B 相同）；拿锁时链接改指 B：路径身份变了，必须拒绝。"""
    config, last = backups
    repo = tmp_path / "repo"
    link = target_of(repo)
    target_a = tmp_path / "real_a" / "cfg.json"
    bytes_b = config.read_bytes()
    target_a.parent.mkdir(parents=True)
    target_a.write_bytes(bytes_b)
    link.parent.mkdir(parents=True)
    link.write_bytes(bytes_b)  # 预览读的是链接路径本身，内容与 A、B 一致
    realpath = FlippingRealpath(link, target_a, config)
    real_acquire = migrate_settings.acquire_config_lock
    saves: list[Path] = []

    def acquire(path):
        realpath.flipped = True  # 预览之后、拿锁之前，链接改指 B
        return real_acquire(path)

    def save(*args, **kwargs):
        saves.append(Path(args[1]))
        raise AssertionError("不该写任何文件")

    monkeypatch.setattr(os.path, "realpath", realpath)
    monkeypatch.setattr(migrate_settings, "acquire_config_lock", acquire)
    monkeypatch.setattr(migrate_settings, "save_app_config", save)

    outcome = run(repo, config, last, "--overwrite", "--write", answers=())  # 提问前就该拒绝

    _assert_nothing_written(outcome, config, bytes_b)
    assert target_a.read_bytes() == bytes_b
    assert saves == []
    assert "预览之后" in outcome.err and "重新运行" in outcome.err


def _hardlink_target_to_backup(target: Path, backup: Path) -> None:
    try:
        target.unlink()
        os.link(backup, target)
    except (OSError, NotImplementedError, AttributeError) as exc:
        pytest.skip(f"这里建不了硬链接：{exc}")


def test_hardlink_to_the_config_backup_made_before_the_lock_is_refused(
    backups, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """路径身份和字节都没变，只有 ``_same_file``（samefile）能发现目标已是备份的硬链接。"""
    config, last = backups
    repo = tmp_path / "repo"
    target = target_of(repo)
    bytes_b = config.read_bytes()
    target.parent.mkdir(parents=True)
    target.write_bytes(bytes_b)
    real_acquire = migrate_settings.acquire_config_lock

    def acquire(path):
        _hardlink_target_to_backup(Path(path), config)  # 预览之后、拿锁之前
        return real_acquire(path)

    monkeypatch.setattr(migrate_settings, "acquire_config_lock", acquire)

    outcome = run(repo, config, last, "--overwrite", "--write", answers=())

    _assert_nothing_written(outcome, config, bytes_b)
    assert "备份" in outcome.err


def test_hardlink_to_the_last_backup_made_before_the_lock_is_refused(
    backups, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, last = backups
    repo = tmp_path / "repo"
    target = target_of(repo)
    bytes_last = last.read_bytes()
    target.parent.mkdir(parents=True)
    target.write_bytes(bytes_last)
    real_acquire = migrate_settings.acquire_config_lock

    def acquire(path):
        _hardlink_target_to_backup(Path(path), last)
        return real_acquire(path)

    monkeypatch.setattr(migrate_settings, "acquire_config_lock", acquire)

    outcome = run(repo, config, last, "--overwrite", "--write", answers=())

    _assert_nothing_written(outcome, last, bytes_last)


def test_hardlink_to_a_backup_made_while_waiting_for_the_answer_is_refused(backups, tmp_path: Path) -> None:
    """提问期间目标被换成备份的硬链接：写之前再复查一次备份。"""
    config, last = backups
    repo = tmp_path / "repo"
    target = target_of(repo)
    bytes_b = config.read_bytes()
    target.parent.mkdir(parents=True)
    target.write_bytes(bytes_b)
    ask = Answers("y", hook=lambda: _hardlink_target_to_backup(target, config))

    outcome = run(repo, config, last, "--overwrite", "--write", answers=ask)

    _assert_nothing_written(outcome, config, bytes_b)
