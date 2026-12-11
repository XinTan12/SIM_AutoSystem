"""固定路径的读取与替换前复查的回归测试（第二步 codex 第 4 轮 blocking 第 2 条）。

作用：
    1. ``read_pinned_bytes``：普通文件能读；``lstat`` 是符号链接时拒绝；打开后文件身份
       ``(st_dev, st_ino)`` 与打开前不一致时拒绝；不存在时照常抛 ``FileNotFoundError``。
    2. ``read_config_json`` / ``load_app_config_strict`` 的 ``pinned=True``：链接抛 ``StrictConfigError``，
       ``kind == "link"``（不能是 ``missing``：调用方遇到 ``missing`` 可能提议新建）；默认 ``False`` 行为不变。
    3. 写入端：开头检查通过、``os.replace`` 之前路径变成链接时，抛 ``ConfigTargetLinkError``，
       ``os.replace`` 没被调用，临时文件已删，目标不变。

    本机建不了符号链接，用替身：``os.lstat`` 返回带 ``S_IFLNK`` 的 ``os.stat_result``，``os.fstat`` 返回
    不同的 ``st_ino``，``os.path.islink`` 第一次 False、第二次 True。

协作关系：
    下游：``sim_control.config_store``。tests 根目录的测试，不 import 系统专用代码。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path
from unittest import mock

import pytest

from sim_control import config_store
from sim_control.config_store import (
    ConfigTargetLinkError,
    StrictConfigError,
    load_app_config_strict,
    read_config_json,
    read_pinned_bytes,
    save_app_config,
)
from sim_control.models import AppConfig


def _same(path, target) -> bool:
    return os.path.normcase(os.fspath(path)) == os.path.normcase(os.fspath(target))


def _as_link(result: os.stat_result) -> os.stat_result:
    """把一份真实的 ``lstat`` 结果改成“符号链接”的样子。"""
    return os.stat_result(
        (
            stat.S_IFLNK | 0o777,
            result.st_ino,
            result.st_dev,
            result.st_nlink,
            result.st_uid,
            result.st_gid,
            result.st_size,
            int(result.st_atime),
            int(result.st_mtime),
            int(result.st_ctime),
        )
    )


def _other_inode(result: os.stat_result) -> os.stat_result:
    """同一份结果，只把 ``st_ino`` 换成另一个文件的。"""
    return os.stat_result(
        (
            result.st_mode,
            result.st_ino + 1,
            result.st_dev,
            result.st_nlink,
            result.st_uid,
            result.st_gid,
            result.st_size,
            int(result.st_atime),
            int(result.st_mtime),
            int(result.st_ctime),
        )
    )


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "sim_control_config.json"
    save_app_config(AppConfig(), path)
    return path


@pytest.fixture
def lstat_says_link(monkeypatch: pytest.MonkeyPatch):
    """让指定路径的 ``os.lstat`` 返回“符号链接”，其余路径照旧。"""

    def install(target: Path) -> None:
        real_lstat = os.lstat

        def fake_lstat(path, *args, **kwargs):
            result = real_lstat(path, *args, **kwargs)
            return _as_link(result) if _same(path, target) else result

        monkeypatch.setattr(os, "lstat", fake_lstat)

    return install


def test_lstat_and_fstat_identities_agree_for_a_plain_file(config_file: Path) -> None:
    # 前提：普通文件上 lstat 与 fstat 的 (st_dev, st_ino) 必须相等，否则 read_pinned_bytes 会误拒。
    before = os.lstat(config_file)
    with open(config_file, "rb") as handle:
        opened = os.fstat(handle.fileno())
    assert (before.st_dev, before.st_ino) == (opened.st_dev, opened.st_ino)


def test_read_pinned_bytes_reads_a_plain_file(config_file: Path) -> None:
    assert read_pinned_bytes(config_file) == config_file.read_bytes()
    assert read_pinned_bytes(os.fspath(config_file)) == config_file.read_bytes()


def test_read_pinned_bytes_refuses_a_symlink_without_reading(config_file: Path, lstat_says_link) -> None:
    lstat_says_link(config_file)
    with mock.patch("builtins.open", side_effect=AssertionError("不该打开链接")):
        with pytest.raises(ConfigTargetLinkError) as caught:
            read_pinned_bytes(config_file)
    assert "符号链接" in str(caught.value)
    assert "只读" in str(caught.value)


def test_read_pinned_bytes_refuses_when_the_opened_file_is_not_the_one_checked(config_file: Path) -> None:
    # 打开前一刻路径被换了（例如换成链接、打开时跟了过去）：fstat 看到的文件与 lstat 不是同一个。
    real_fstat = os.fstat
    with mock.patch.object(os, "fstat", lambda fd: _other_inode(real_fstat(fd))):
        with pytest.raises(ConfigTargetLinkError):
            read_pinned_bytes(config_file)


def test_read_pinned_bytes_missing_file_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_pinned_bytes(tmp_path / "absent.json")


def test_read_config_json_pinned_refuses_a_link_as_kind_link_not_missing(config_file: Path, lstat_says_link) -> None:
    lstat_says_link(config_file)
    with pytest.raises(StrictConfigError) as caught:
        read_config_json(config_file, pinned=True)
    assert caught.value.kind == "link"
    assert caught.value.path == str(config_file)
    assert any("符号链接" in reason for reason in caught.value.reasons)


def test_read_config_json_pinned_dangling_link_is_link_not_missing(tmp_path: Path, monkeypatch) -> None:
    # 断开的链接：is_file / exists 都是 False，不能被当成 missing（调用方可能因此提议新建）。
    path = tmp_path / "dangling.json"
    real_lstat = os.lstat

    def fake_lstat(p, *args, **kwargs):
        if _same(p, path):
            return os.stat_result((stat.S_IFLNK | 0o777, 1, 1, 1, 0, 0, 0, 0, 0, 0))
        return real_lstat(p, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", fake_lstat)
    with pytest.raises(StrictConfigError) as caught:
        read_config_json(path, pinned=True)
    assert caught.value.kind == "link"


def test_load_app_config_strict_pinned_refuses_a_link(config_file: Path, lstat_says_link) -> None:
    lstat_says_link(config_file)
    with pytest.raises(StrictConfigError) as caught:
        load_app_config_strict(config_file, pinned=True)
    assert caught.value.kind == "link"
    assert caught.value.path == str(config_file)
    assert "符号链接" in str(caught.value)


def test_load_app_config_strict_pinned_reads_a_plain_file(config_file: Path) -> None:
    config = load_app_config_strict(config_file, pinned=True)
    assert config.config_path == str(config_file)


def test_load_app_config_strict_default_still_follows_links(config_file: Path, lstat_says_link) -> None:
    # 默认 pinned=False：Load 等读用户选的文件，照旧允许链接，不查 lstat。
    lstat_says_link(config_file)
    assert load_app_config_strict(config_file).config_path == str(config_file)
    assert read_config_json(config_file)["config_version"] == 25


def test_pinned_missing_file_stays_missing(tmp_path: Path) -> None:
    with pytest.raises(StrictConfigError) as caught:
        load_app_config_strict(tmp_path / "absent.json", pinned=True)
    assert caught.value.kind == "missing"


def test_strict_error_has_a_title_for_kind_link() -> None:
    error = StrictConfigError("link", ["路径现在是符号链接"], "x.json")
    assert "link" not in str(error).split("\n")[0]  # 有中文标题，不是裸 kind


def test_write_rechecks_the_link_right_before_replace(config_file: Path, monkeypatch) -> None:
    # 开头的 islink 检查通过，临时文件落盘之后、os.replace 之前路径变成了链接：必须拒绝，不替换。
    before = config_file.read_bytes()
    real_islink = os.path.islink
    calls = {"count": 0}

    def flipping_islink(path):
        if _same(path, config_file):
            calls["count"] += 1
            return calls["count"] >= 2
        return real_islink(path)

    replace_calls: list[tuple] = []

    def forbidden_replace(source, target):
        replace_calls.append((source, target))
        raise AssertionError("os.replace 不该被调用")

    monkeypatch.setattr(config_store.os.path, "islink", flipping_islink)
    monkeypatch.setattr(config_store.os, "replace", forbidden_replace)

    with pytest.raises(ConfigTargetLinkError):
        save_app_config(AppConfig(), config_file)

    assert calls["count"] == 2
    assert replace_calls == []
    assert config_file.read_bytes() == before, "目标被改了"
    assert [p.name for p in config_file.parent.iterdir()] == [config_file.name], "临时文件没删"


def test_write_rechecks_the_link_before_every_retry(config_file: Path, monkeypatch) -> None:
    # 第一次 os.replace 碰上 WinError 32 要重试；重试之前路径变成了链接：第二次替换之前也要复查。
    before = config_file.read_bytes()
    real_islink = os.path.islink
    state = {"islink_calls": 0, "replace_calls": 0}

    def flipping_islink(path):
        if _same(path, config_file):
            state["islink_calls"] += 1
            return state["islink_calls"] >= 3  # 开头、第一次替换前为假，重试那次为真
        return real_islink(path)

    def busy_replace(source, target):
        state["replace_calls"] += 1
        error = PermissionError(13, "busy")
        error.winerror = 32
        raise error

    monkeypatch.setattr(config_store.os.path, "islink", flipping_islink)
    monkeypatch.setattr(config_store.os, "replace", busy_replace)
    monkeypatch.setattr(config_store.time, "sleep", lambda _s: None)

    with pytest.raises(ConfigTargetLinkError):
        save_app_config(AppConfig(), config_file)

    assert state["replace_calls"] == 1, "重试那次不该再调 os.replace"
    assert config_file.read_bytes() == before
    assert [p.name for p in config_file.parent.iterdir()] == [config_file.name]
