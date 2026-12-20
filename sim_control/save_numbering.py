"""存图编号：按保存文件夹里的实际文件恢复“下一个号”。

作用：
    SIM9、宽场、单帧、Z-stack 和 zfocus 写出的图都以“编号_”开头、扩展名 ``.tif``。程序重启、
    Load 旧设置或切回以前用过的文件夹时，配置里记的“下一个号”可能落后于文件夹里已有的文件。
    主界面在后台线程用 ``scan_folder_max_number`` 列出保存文件夹，取已有文件的最大编号，再用
    ``next_number_after_scan`` 把“下一个号”往后调，避免重用编号。

    本模块只有纯函数，不导入 Qt，也不改动任何文件；在哪个线程扫描、结果怎么用由主界面决定。

读不了的情况：
    文件夹存在但列不出（权限不够、网络断开等）、路径不是文件夹、文件夹和它的上级一路到根都不存在
    （盘符或网络共享不在）时，结果是 ``unreadable``，并附中文原因；不当成空文件夹。文件夹不存在、
    但最近一级存在的上级目录能正常列出时，是还没建的新文件夹，结果是 ``ok`` 且没有编号。
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

# 文件名以“数字_”开头、扩展名 .tif（大小写不敏感）。数字只认 ASCII 0-9；
# 模式自带首尾锚定，用 match、search 还是 fullmatch 结论都一样（``37_x.tiff`` 不算）。
NUMBERED_OUTPUT_PATTERN: re.Pattern[str] = re.compile(
    r"^(?P<number>[0-9]+)_.*\.tif\Z", re.IGNORECASE | re.ASCII | re.DOTALL,
)


PARTIAL_Z_OUTPUT_PATTERN: re.Pattern[str] = re.compile(r"\.partial-z[0-9]+of[0-9]+\.tif\Z", re.IGNORECASE)


@dataclass(frozen=True)
class ScanResult:
    """一次文件夹扫描的结果。"""

    status: str  # "ok" | "unreadable"
    max_number: int | None  # status 为 ok 时：文件里的最大编号，没有为 None
    reason: str = ""  # status 为 unreadable 时：中文原因


def leading_number(name: str) -> int | None:
    """文件名（不含目录）符合 ``NUMBERED_OUTPUT_PATTERN`` 时返回开头的编号，否则返回 None。"""
    match = NUMBERED_OUTPUT_PATTERN.match(name)
    return int(match.group("number")) if match else None


def _error_text(exc: OSError) -> str:
    return str(exc) or type(exc).__name__


def _max_number_in(entries: Iterable[os.DirEntry[str]]) -> int | None:
    """从 ``os.scandir`` 的条目里取编号文件的最大编号；列目录中途出错时抛 OSError。"""
    max_number: int | None = None
    for entry in entries:
        if PARTIAL_Z_OUTPUT_PATTERN.search(entry.name):
            continue  # Preserve partial data without treating it as a completed TIFF.
        number = leading_number(entry.name)
        # 先看名字再问类型：只有名字匹配的条目才可能多一次文件系统查询。目录不算。
        if number is None or not entry.is_file():
            continue
        if max_number is None or number > max_number:
            max_number = number
    return max_number


def _scan_missing_folder(folder: Path) -> ScanResult:
    """folder 不存在：往上找最近一级存在的上级目录，看它能不能正常列出。"""
    current = folder
    while True:
        parent = current.parent
        if parent == current:
            return ScanResult(
                "unreadable", None, f"保存文件夹不存在，所在的盘符或网络位置也找不到：{folder}",
            )
        current = parent
        try:
            with os.scandir(current):
                pass
        except FileNotFoundError:
            continue
        except OSError as exc:
            return ScanResult(
                "unreadable",
                None,
                f"保存文件夹 {folder} 还不存在，上级文件夹 {current} 也读不了：{_error_text(exc)}",
            )
        # 还没建的新文件夹：里面没有编号文件。
        return ScanResult("ok", None)


def scan_folder_max_number(folder: str | os.PathLike[str]) -> ScanResult:
    """列出保存文件夹（只看这一层），返回以“数字_”开头的 ``.tif`` 文件里的最大编号。

    - 文件夹存在且能列出：``ok``，``max_number`` 是最大编号，没有编号文件时为 None；
    - 文件夹不存在：往上找最近一级存在的上级目录，能正常列出就是 ``ok``、``max_number`` 为 None；
      列不出、或一直找到根都不存在（盘符或网络共享不在）就是 ``unreadable``；
    - 路径存在但不是文件夹、列目录出错（权限、网络断开等 ``OSError``）：``unreadable``。
    """
    text = os.fspath(folder)
    if not text.strip():
        # 空路径会被当成当前工作目录；那不是用户选的保存文件夹。
        return ScanResult("unreadable", None, "没有指定保存文件夹。")
    path = Path(text)
    try:
        listing = os.scandir(path)
    except FileNotFoundError:
        return _scan_missing_folder(path)
    except NotADirectoryError as exc:
        return ScanResult("unreadable", None, f"保存路径不是文件夹：{path}（{_error_text(exc)}）")
    except OSError as exc:
        return ScanResult("unreadable", None, f"读不了保存文件夹 {path}：{_error_text(exc)}")
    try:
        with listing as entries:
            max_number = _max_number_in(entries)
    except OSError as exc:
        return ScanResult("unreadable", None, f"列保存文件夹 {path} 时出错：{_error_text(exc)}")
    return ScanResult("ok", max_number)


def next_number_after_scan(current_next: int, max_in_files: int | None, reserved_max: int | None) -> int:
    """扫描后的“下一个号”：max(当前下一个号, 文件里的最大号 + 1, 本次已预留的最大号 + 1)。

    为 None 的项不参加，所以结果只会往后调、不会小于 ``current_next``。
    """
    candidates = [current_next]
    if max_in_files is not None:
        candidates.append(max_in_files + 1)
    if reserved_max is not None:
        candidates.append(reserved_max + 1)
    return max(candidates)
