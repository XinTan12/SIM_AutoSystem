"""迁移命令：把拆分前的旧配置和 lastConfiguration 导入本系统的 v25 配置。

作用：
    用法::

        python -m systems.migrate_settings --system microfluidics|flm --config <旧配置备份> --last <旧 lastConfiguration 备份>
            [--prefer config] [--last-from-this-machine] [--overwrite] [--write]

    只读你指定的这两份备份，从不修改、移动或删除它们，也不去别的位置找文件。默认只预览（说明读到了什么、旧版实际
    在用什么设置、将写出什么），加 ``--write`` 才写。写入的目标是 ``SYSTEMS[--system].config_path_in(仓库根)``。

    步骤：
        1. 两份文件都用 ``legacy_settings.load_settings_candidate`` 读（微流控传 57 项参数键名加旧键名和
           ``parse_microfluidics_settings`` 的检查，FLM 都不传）。BOM、坏 JSON、不存在、版本比程序新（含
           ``sim_control`` 副本）、无关 JSON 都拒绝并说明是哪个文件、为什么；
        2. ``--config`` 必须是配置（v25 或旧版），``--last`` 必须是旧参数文件；放反了单独提示；
        3. 身份：``--config``、``--last`` 的 SIM 段都必须属于 ``--system``；``--last`` 没有 SIM 段时身份无法核对，
           要操作者确认（交互输入 y，或加 ``--last-from-this-machine``）；
        4. 旧版实际在用的 SIM 设置：默认 ``merge_sim_candidate(配置候选, 副本候选)``（旧版每次启动都这样合并并存回；
           副本里没有的字段取默认值，例如配置写 ``sil_100x``、副本没有 ``objective_id`` 时旧版实际用 ``oil_100x``）；
           ``--prefer config`` 不合并，用配置文件里的值；
        5. 列出被合并的那几段里两边不一致的字段和采用哪一边；
        6. 结果：``save`` 取 ``--last`` 的保存路径（没有就保留配置里的或默认值）；微流控的 ``system_settings`` 取
           ``--last`` 的微流控参数（旧键名原样），没有就保留配置里的；FLM 保留配置里的并列出被忽略的键；SIM 相机
           5 项界面值是 ``camera`` 段的镜像，不单独导入。结果先在内存里按严格读取检查，不通过就列出字段并拒绝；
        7. 目标已存在时列出与新结果的差异，要加 ``--overwrite`` 才覆盖；目标就是某份备份时拒绝；
        8. ``--write``：先拿配置锁（拿不到就拒绝），确认目标与预览时相同，问一次“确认写入？(y/N)”，原子写入，
           再用严格读取读回核对。

    退出码：0 = 预览完成或写入成功；1 = 操作者在确认时没有答 y；2 = 拒绝（参数、文件、身份、检查不过、目标冲突、
    锁被占用、写后核对不符）。输出全部是中文，写给在真机上操作的人看。

协作关系：
    上游：命令行（``README`` 里的真机更新步骤）、测试。
    下游：``sim_control.legacy_settings``（识别、候选、合并）、``sim_control.config_store``（严格读取、原子写）、
          ``sim_control.config_lock``（写入时的互斥量）、``systems``（登记表）、
          ``systems.microfluidics.settings_schema``（微流控参数检查，只在 ``--system microfluidics`` 时用）。

维护要点：
    - 不导入 PyQt5、``systems.launcher``、各系统的 ``app`` 或 ``control_wangbo``：迁移命令在没有图形环境的机器上也要能跑。
    - 微流控参数表只用全名 ``systems.microfluidics.settings_schema`` 导入。
    - 预览不建任何文件或目录；写入之前不动目标。
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from sim_control.config_lock import ConfigLockError, acquire_config_lock
from sim_control.config_store import (
    AOTF_CONFIG_VERSION,
    CURRENT_CONFIG_VERSION,
    StrictConfigError,
    app_config_to_dict,
    load_app_config_strict,
    parse_v25_payload,
    read_pinned_bytes,
    save_app_config,
)
from sim_control.legacy_settings import (
    KIND_LEGACY_CONFIG,
    KIND_LEGACY_PARAMS,
    KIND_V25_CONFIG,
    LEGACY_SIM_CAMERA_KEYS,
    SettingsCandidate,
    SettingsFileError,
    clone_sim_app_config,
    load_settings_candidate,
    merge_sim_candidate,
)
from sim_control.models import AppConfig

from . import REPO_ROOT, SYSTEMS, SystemInfo


# 旧版启动时被 lastConfiguration 的 sim_control 副本覆盖的那几段（``merge_sim_candidate`` 换掉的字段）。
MERGED_SECTIONS: tuple[str, ...] = (
    "daq",
    "camera",
    "timing",
    "z_scan",
    "reconstruction",
    "pattern_files",
    "selected_laser_nm",
    "red_laser_nm",
)

# 差异表、目标差异最多列这么多行，多出的只给个数。
_MAX_DIFF_LINES = 80

_KIND_TEXT = {
    KIND_V25_CONFIG: "v25 配置",
    KIND_LEGACY_CONFIG: "旧版配置（版本低于 25 或没有版本）",
    KIND_LEGACY_PARAMS: "旧参数文件（lastConfiguration）",
}
_CONFIG_KINDS = (KIND_V25_CONFIG, KIND_LEGACY_CONFIG)

_MISSING = object()


class _Refused(Exception):
    """拒绝：每个元素是一行中文说明；退出码 2。"""

    def __init__(self, *lines: str, written: bool = False) -> None:
        super().__init__("\n".join(lines))
        self.lines = list(lines)
        # 写入之后的核对没过：文件已经在目标位置，只是内容不可信。
        self.written = written


class _Declined(Exception):
    """操作者没有答 y：停下，不写任何文件；退出码 1。"""


class _Console:
    def __init__(self, out: TextIO, err: TextIO) -> None:
        self.out = out
        self.err = err

    def say(self, text: str = "") -> None:
        print(text, file=self.out)

    def refuse(self, lines: Sequence[str], *, written: bool = False) -> None:
        print("拒绝：" + lines[0], file=self.err)
        for line in lines[1:]:
            print(line, file=self.err)
        print("目标文件已被写入但内容不可信，请不要使用它。" if written else "没有写入任何文件。", file=self.err)


class _Parser(argparse.ArgumentParser):
    """用调用方给的输出流打印用法和错误（测试里不依赖全局的 ``sys.stdout`` / ``sys.stderr``）。"""

    def __init__(self, *args, out: TextIO, err: TextIO, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._out = out
        self._err = err

    def _print_message(self, message: str, file: TextIO | None = None) -> None:
        if message:
            (self._err if file is None or file is sys.stderr else self._out).write(message)


def _build_parser(out: TextIO, err: TextIO) -> argparse.ArgumentParser:
    parser = _Parser(
        prog="python -m systems.migrate_settings",
        description="把拆分前的旧配置和 lastConfiguration 备份导入本系统的 v25 配置；默认只预览，加 --write 才写。",
        out=out,
        err=err,
    )
    parser.add_argument("--system", required=True, choices=sorted(SYSTEMS), help="这份设置属于哪套系统")
    parser.add_argument("--config", required=True, help="旧配置的备份文件（sim_control_config.json）")
    parser.add_argument("--last", required=True, help="旧 lastConfiguration.json 的备份文件")
    parser.add_argument(
        "--prefer",
        choices=("config",),
        default=None,
        help="两份 SIM 设置不一致时采用旧配置文件里的值（默认采用 lastConfiguration 副本里的值，即旧版实际运行时的值）",
    )
    parser.add_argument(
        "--last-from-this-machine",
        action="store_true",
        help="lastConfiguration 没有 sim_control 段、无法核对身份时，确认这份文件来自这台机器（不再询问）",
    )
    parser.add_argument("--overwrite", action="store_true", help="目标配置已存在时允许覆盖")
    parser.add_argument("--write", action="store_true", help="真正写入；不加就只预览")
    return parser


# ============================================================================
# 小工具
# ============================================================================


def _system_parameters(info: SystemInfo) -> tuple[tuple[str, ...], Callable[[dict], list[str]] | None]:
    """该系统的系统参数键名（含旧键名）和检查函数；FLM 没有。"""
    if info.key != "microfluidics":
        return (), None
    from systems.microfluidics.settings_schema import MICROFLUIDICS_SETTINGS, parse_microfluidics_settings

    keys: list[str] = []
    for spec in MICROFLUIDICS_SETTINGS:
        keys.append(spec.key)
        keys.extend(spec.fallback_keys)

    def check(raw: dict) -> list[str]:
        return parse_microfluidics_settings(raw)[1]

    return tuple(dict.fromkeys(keys)), check


def _ask(input_func: Callable[[str], str], prompt: str) -> bool:
    """问一次；只有 y / yes（不分大小写）算同意，输入结束（EOF）算不同意。

    开头的 BOM 先去掉：Windows PowerShell 5.1 经管道送给 Python 的文字开头带 BOM（``"y" | python ...``）。
    """
    try:
        answer = input_func(prompt)
    except EOFError:
        return False
    return str(answer).lstrip("﻿").strip().lower() in ("y", "yes")


def _flatten(value: object, prefix: str) -> dict[str, object]:
    """把嵌套的字典、列表展开成“点路径 → 叶子值”；空的字典和列表本身算叶子。"""
    if isinstance(value, dict) and value:
        flat: dict[str, object] = {}
        for key, item in value.items():
            flat.update(_flatten(item, f"{prefix}.{key}" if prefix else str(key)))
        return flat
    if isinstance(value, (list, tuple)) and value:
        flat = {}
        for index, item in enumerate(value):
            flat.update(_flatten(item, f"{prefix}[{index}]"))
        return flat
    return {prefix: list(value) if isinstance(value, tuple) else value}


def _same(left: object, right: object) -> bool:
    if left is _MISSING or right is _MISSING:
        return left is right
    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    return left == right


def _show(value: object) -> str:
    if value is _MISSING:
        return "（无）"
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 70 else text[:67] + "..."


def _same_file(first: Path, second: Path) -> bool:
    """两个路径是不是同一个文件：规范化路径相同，或都存在且 ``os.path.samefile``。"""
    if os.path.normcase(os.path.realpath(first)) == os.path.normcase(os.path.realpath(second)):
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def _check_not_a_backup(actual: Path, shown: Path, backups: Sequence[tuple[str, Path]]) -> None:
    """``actual`` 不能与任何一份备份是同一个文件，否则写入会覆盖备份本身；``shown`` 是给用户看的目标路径。"""
    for option, backup in backups:
        if _same_file(actual, backup):
            raise _Refused(
                f"目标配置与 {option} 指定的备份是同一个文件：{backup}",
                "写入会覆盖备份本身；请先把备份复制到仓库外再运行。",
            )


def _snapshot(path: Path, *, pinned: bool = False) -> tuple:
    """目标文件当前的状态：``("absent",)``、``("bytes", 内容)`` 或 ``("error", 说明)``；用来前后比较。

    ``pinned=True`` 用于拿锁之后的核对：``path`` 是锁住的固定路径，用 ``read_pinned_bytes`` 读，不跟随末级符号链接；
    现在是链接就返回 ``("error", ...)``，与预览时的快照不等，走“与预览时不同”的拒绝。预览时读的是登记表路径，
    允许是链接，不传 ``pinned``。
    """
    try:
        if path.is_dir():
            return ("error", "路径是一个目录")
        if pinned:
            try:
                return ("bytes", read_pinned_bytes(path))
            except FileNotFoundError:
                return ("absent",)
        if not path.exists():
            return ("absent",)
        return ("bytes", path.read_bytes())
    except OSError as exc:
        return ("error", str(exc))


def _identity_text(candidate: SettingsCandidate, red_laser_nm: int | None) -> str:
    if candidate.identity_inferred:
        return f"{candidate.identity}（文件里没有 system，按第四路红光 {red_laser_nm} nm 推断）"
    return str(candidate.identity)


def _identity_fix_hint(key: str, candidate: SettingsCandidate, red_laser_nm: int | None, *, where: str) -> str:
    """身份不符时的第二行提示。

    文件里写明了 ``system`` 的只请核对备份；没写、按红光推断的，另给改法：这台机器存过另一种红光时会被
    推断错，在副本 ``where`` 后面加一行 ``"system": "<key>",`` 即可（备份本身不改，迁移命令只读它）。
    """
    if not candidate.identity_inferred:
        return "请确认拿的是这套系统的备份。"
    return (
        f"请确认拿的是这套系统的备份。确实是、只是这台机器曾把红光切到 {red_laser_nm} nm 并保存过时："
        f"另存一份副本，在副本{where}后面加一行 \"system\": \"{key}\",（连同逗号），再用副本运行迁移命令；"
        "备份本身不用改。"
    )


# ============================================================================
# 各步骤
# ============================================================================


def _load_candidate(
    path: Path,
    option: str,
    keys: tuple[str, ...],
    check: Callable[[dict], list[str]] | None,
    console: _Console,
) -> SettingsCandidate:
    console.say(f"读取 {option}：{path}")
    try:
        candidate = load_settings_candidate(path, system_param_keys=keys, check_system_settings=check)
    except SettingsFileError as exc:
        raise _Refused(f"{option} 指定的文件没有通过检查（迁移命令只读它，没有改动）：", str(exc)) from exc
    console.say(f"  识别为：{_KIND_TEXT[candidate.kind]}")
    return candidate


def _check_kinds(config: SettingsCandidate, last: SettingsCandidate) -> None:
    config_ok = config.kind in _CONFIG_KINDS
    last_ok = last.kind == KIND_LEGACY_PARAMS
    if not config_ok and not last_ok and last.kind in _CONFIG_KINDS:
        raise _Refused(
            "两个参数放反了：--config 读到的是旧参数文件（lastConfiguration），--last 读到的是配置。",
            "请交换这两个参数后重新运行。",
        )
    if not config_ok:
        raise _Refused(
            f"--config 必须是配置文件（sim_control_config.json），实际读到的是{_KIND_TEXT[config.kind]}。"
        )
    if not last_ok:
        raise _Refused(
            f"--last 必须是旧参数文件（lastConfiguration.json），实际读到的是{_KIND_TEXT[last.kind]}。"
        )


def _check_identity(
    info: SystemInfo,
    config_path: Path,
    last_path: Path,
    config: SettingsCandidate,
    last: SettingsCandidate,
    *,
    last_from_this_machine: bool,
    input_func: Callable[[str], str],
    console: _Console,
) -> None:
    assert config.sim_config is not None
    if config.identity != info.key:
        raise _Refused(
            f"--config 文件 {config_path} 属于系统 {_identity_text(config, config.sim_config.red_laser_nm)}，"
            f"不是 --system 指定的 {info.key}。",
            _identity_fix_hint(info.key, config, config.sim_config.red_laser_nm, where="开头的 { "),
        )
    console.say(f"  --config 属于 {info.key}，与 --system 一致")
    if last.has_sim_section:
        assert last.sim_config is not None
        if last.identity != info.key:
            raise _Refused(
                f"--last 文件 {last_path} 的 sim_control 段属于系统 "
                f"{_identity_text(last, last.sim_config.red_laser_nm)}，不是 --system 指定的 {info.key}。",
                _identity_fix_hint(
                    info.key, last, last.sim_config.red_laser_nm, where=' "sim_control": { 这一行'
                ),
            )
        console.say(f"  --last 的 sim_control 段属于 {info.key}，与 --system 一致")
        return
    console.say("  --last 没有 sim_control 段，无法从文件里核对它属于哪套系统。")
    if last_from_this_machine:
        console.say("  已加 --last-from-this-machine：按你的说明，这份 lastConfiguration 来自这台机器。")
        return
    if not _ask(input_func, "这份 lastConfiguration 确实来自这台机器吗？(y/N) "):
        console.say("没有确认来源，已停止；没有写入任何文件。")
        raise _Declined


def _build_result(
    info: SystemInfo, config: SettingsCandidate, last: SettingsCandidate, prefer_config: bool
) -> tuple[AppConfig, bool]:
    """算出迁移结果；返回 ``(结果, 是否合并了 --last 的 SIM 副本)``。"""
    base = config.sim_config
    assert base is not None
    merged = last.sim_config is not None and not prefer_config
    result = merge_sim_candidate(base, last.sim_config) if merged else clone_sim_app_config(base)
    result.system = info.key
    result.config_version = CURRENT_CONFIG_VERSION
    result.config_path = ""
    if last.save is not None:
        result.save = copy.deepcopy(last.save)
    if info.key == "microfluidics" and last.system_settings is not None:
        result.system_settings = copy.deepcopy(last.system_settings)
    return result, merged


def _print_sim_differences(
    config: SettingsCandidate,
    last: SettingsCandidate,
    payload: dict,
    merged: bool,
    console: _Console,
) -> None:
    assert config.sim_config is not None and last.sim_config is not None
    config_dict = app_config_to_dict(config.sim_config)
    last_dict = app_config_to_dict(last.sim_config)
    side = "副本" if merged else "配置文件"
    rows: list[str] = []
    for section in MERGED_SECTIONS:
        flat_config = _flatten(config_dict[section], section)
        flat_last = _flatten(last_dict[section], section)
        flat_result = _flatten(payload[section], section)
        paths = list(flat_config) + [path for path in flat_last if path not in flat_config]
        for path in paths:
            left = flat_config.get(path, _MISSING)
            right = flat_last.get(path, _MISSING)
            if _same(left, right):
                continue
            adopted = flat_result.get(path, _MISSING)
            rows.append(
                f"  {path}：配置文件 {_show(left)}，副本 {_show(right)} → 采用 {_show(adopted)}（{side}）"
            )
    if not rows:
        console.say("  配置文件与 lastConfiguration 的 sim_control 副本在被合并的几段里没有不一致的字段。")
    else:
        console.say(f"  两份 SIM 设置在被合并的几段里有 {len(rows)} 项不一致：")
        for row in rows[:_MAX_DIFF_LINES]:
            console.say(row)
        if len(rows) > _MAX_DIFF_LINES:
            console.say(f"  ……另有 {len(rows) - _MAX_DIFF_LINES} 项没有列出")
    if merged:
        console.say(
            "  说明：副本里没有的字段，旧版启动时会用默认值，上面“副本”一栏已经是这个值；"
            "如要改用配置文件里的值，加 --prefer config。"
        )
        if config.sim_config.selected_running_order:
            console.say(
                f"  selected_running_order：配置里是 {config.sim_config.selected_running_order!r}，"
                "旧版启动合并后清空，连上 SLM 后会按波长重新选择；结果里是空。"
            )
    else:
        console.say("  已加 --prefer config：不合并副本，SIM 设置用旧配置文件里的值。")


def _print_imports(
    info: SystemInfo, config: SettingsCandidate, last: SettingsCandidate, result: AppConfig, console: _Console
) -> None:
    save_source = "来自 --last 的 sim_save_*" if last.save is not None else "--last 里没有 sim_save_*，保留配置里的或默认值"
    console.say(
        f"  save：文件夹 {result.save.folder!r}，后缀 {result.save.suffix!r}，起始号 {result.save.start_number}，"
        f"下一个号 {result.save.next_number}（{save_source}）"
    )
    if info.key == "microfluidics":
        if last.system_settings is not None:
            console.say(
                f"  system_settings：采用 --last 里的微流控参数 {len(result.system_settings)} 项（旧键名原样保留）"
            )
        else:
            console.say(f"  system_settings：--last 里没有微流控参数，保留配置里的 {len(result.system_settings)} 项")
    else:
        console.say(
            f"  system_settings：{info.display_name} 只导入保存路径，保留配置里的 {len(result.system_settings)} 项"
        )
    if last.legacy_camera is not None:
        camera = last.legacy_camera
        console.say(
            f"  SIM 相机界面值（{camera.width}x{camera.height}，曝光 {camera.exposure_ms} ms，"
            f"ROI 起点 {camera.roi_x},{camera.roi_y}）不导入：它们是 camera 段的镜像，camera 段用配置文件里的值。"
        )
    else:
        console.say(
            f"  {len(LEGACY_SIM_CAMERA_KEYS)} 项 SIM 相机界面值（{'、'.join(LEGACY_SIM_CAMERA_KEYS)}）"
            "是 camera 段的镜像，被忽略。"
        )
    if last.ignored_keys:
        label = "被忽略的微流控参数等键" if info.key != "microfluidics" else "被忽略的键（已删除或不认识的）"
        console.say(f"  {label}共 {len(last.ignored_keys)} 项：{'、'.join(last.ignored_keys)}")
    if result.red_laser_nm != info.red_laser_nm:
        console.say(
            f"  注意：结果的第四路红光是 {result.red_laser_nm} nm，与 {info.display_name} 登记的 "
            f"{info.red_laser_nm} nm 不一致，不能写入。请使用与本机光路和 DAQ 接线一致的备份。"
        )


def _print_target_differences(
    target: Path, snapshot: tuple, payload: dict, console: _Console
) -> None:
    if snapshot[0] == "error":
        console.say(f"  目标读不了（{snapshot[1]}），将被整份替换。")
        return
    try:
        old = json.loads(snapshot[1].decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        console.say(f"  目标读不了（不是合法的 UTF-8 JSON：{exc}），将被整份替换。")
        return
    if not isinstance(old, dict):
        console.say("  目标不是 JSON 对象，将被整份替换。")
        return
    flat_old = _flatten(old, "")
    flat_new = _flatten(payload, "")
    paths = list(flat_old) + [path for path in flat_new if path not in flat_old]
    rows = [
        f"  {path}：{_show(flat_old.get(path, _MISSING))} → {_show(flat_new.get(path, _MISSING))}"
        for path in paths
        if not _same(flat_old.get(path, _MISSING), flat_new.get(path, _MISSING))
    ]
    if not rows:
        console.say("  目标与新结果完全相同。")
        return
    console.say(f"  目标与新结果有 {len(rows)} 项不同（旧值 → 新值）：")
    for row in rows[:_MAX_DIFF_LINES]:
        console.say(row)
    if len(rows) > _MAX_DIFF_LINES:
        console.say(f"  ……另有 {len(rows) - _MAX_DIFF_LINES} 项没有列出")


def _write_target(
    info: SystemInfo,
    target: Path,
    snapshot: tuple,
    result: AppConfig,
    payload: dict,
    check: Callable[[dict], list[str]] | None,
    input_func: Callable[[str], str],
    console: _Console,
    *,
    previewed_identity: str,
    backups: Sequence[tuple[str, Path]],
) -> int:
    """拿锁、核对、写入、读回。

    ``previewed_identity`` 是预览时目标的路径身份（``normcase(realpath)``），``backups`` 是两份备份（选项名, 路径）：
    拿锁之后先确认锁住的仍是预览时那个文件、也不是任何一份备份，提问之后写之前再复查备份。
    """
    try:
        lock = acquire_config_lock(target)
    except ConfigLockError as exc:
        raise _Refused(
            str(exc), "请先关掉主界面、独立 SIM 采集 GUI 或另一个迁移命令，再重新运行本命令。"
        ) from exc
    # 拿到锁之后的核对、写入、读回一律用锁记下的真实路径：符号链接在等用户输入期间被改指也不会锁住 A、写入 B。
    # 给用户看的仍是命令行里的原路径 ``target``。
    pinned = lock.path
    try:
        # 预览之后、拿锁之前，目标链接可能被改指别处（包括备份）：路径身份必须与预览时一致，两份备份也要用锁住的路径复查。
        if os.path.normcase(os.fspath(pinned)) != previewed_identity:
            raise _Refused(
                "目标在预览之后被改指或替换，为避免写到别的文件，已中止；请重新运行本命令。",
                f"预览时是 {previewed_identity}，现在锁住的是 {os.path.normcase(os.fspath(pinned))}。",
            )
        _check_not_a_backup(pinned, target, backups)
        changed = (
            "拿到锁之后重新读目标，发现它与预览时不同（有人改动了目标）。为避免覆盖别人的改动，已中止；请重新运行本命令。"
        )
        if _snapshot(pinned, pinned=True) != snapshot:
            raise _Refused(changed)
        if not _ask(input_func, f"确认写入 {target}？(y/N) "):
            console.say("没有确认，已停止；没有写入任何文件。")
            raise _Declined
        _check_not_a_backup(pinned, target, backups)  # 提问期间目标也可能被换成备份的链接
        # 提问期间目标也可能被改动：写之前再核对一次。
        if _snapshot(pinned, pinned=True) != snapshot:
            raise _Refused(changed.replace("拿到锁之后重新读目标，发现它", "确认之后重新读目标，发现它"))
        try:
            save_app_config(result, pinned)
        except Exception as exc:  # 写不进去（权限、占用重试用完等）：目标保持原样
            raise _Refused(f"写入 {target} 失败：{type(exc).__name__}: {exc}", "目标文件保持原样。") from exc
        try:
            loaded = load_app_config_strict(pinned, system=info.key, check_system_settings=check, pinned=True)
        except StrictConfigError as exc:
            raise _Refused(f"写入后读回核对没有通过，{target} 的内容不可信：", str(exc), written=True) from exc
        if json.loads(json.dumps(app_config_to_dict(loaded))) != payload:
            raise _Refused(
                f"写入后读回的内容与要写的结果不一致，{target} 的内容不可信；请把现象告诉维护者。", written=True
            )
        console.say(f"已写入：{target}")
        console.say("  已用严格读取读回核对，内容与预览的结果一致。")
        console.say(f"  备份文件没有被改动。现在可以用 {info.start_script} 启动 {info.display_name}。")
        return 0
    finally:
        lock.release()


def _migrate(
    args: argparse.Namespace, input_func: Callable[[str], str], console: _Console, repo_root: Path
) -> int:
    info = SYSTEMS[args.system]
    keys, check = _system_parameters(info)
    config_path, last_path = Path(args.config), Path(args.last)
    console.say(f"迁移到 {info.display_name}（{info.key}）。只读两份备份，不会改动它们。")

    config = _load_candidate(config_path, "--config", keys, check, console)
    last = _load_candidate(last_path, "--last", keys, check, console)
    _check_kinds(config, last)
    if any(item.sim_config is not None and item.sim_config.aotf is not None for item in (config, last)):
        raise _Refused("旧配置迁移不能导入 v26 本机 AOTF 设置；请使用微流控 AOTF 导入命令。")
    _check_identity(
        info, config_path, last_path, config, last,
        last_from_this_machine=args.last_from_this_machine, input_func=input_func, console=console,
    )

    result, merged = _build_result(info, config, last, args.prefer == "config")
    payload = json.loads(json.dumps(app_config_to_dict(result)))
    console.say("")
    console.say("旧版实际在用的 SIM 设置：")
    if last.sim_config is None:
        console.say("  --last 没有 sim_control 段：SIM 设置就是旧配置文件里的。")
    else:
        _print_sim_differences(config, last, payload, merged, console)
    console.say("")
    console.say("导入的其他内容：")
    _print_imports(info, config, last, result, console)
    if args.write and result.red_laser_nm != info.red_laser_nm:
        raise _Refused(
            f"迁移结果的红光为 {result.red_laser_nm} nm，"
            f"与 {info.display_name} 固定的 {info.red_laser_nm} nm 不一致，未写入。"
        )

    try:
        parse_v25_payload(copy.deepcopy(payload), system=info.key, check_system_settings=check)
    except StrictConfigError as exc:
        raise _Refused("迁移结果没有通过严格读取（不会写出启动时会被拒绝的文件）：", str(exc)) from exc
    console.say("  迁移结果已通过严格读取检查。")

    target = info.config_path_in(repo_root)
    console.say("")
    console.say(f"目标配置：{target}")
    backups = (("--config", config_path), ("--last", last_path))
    _check_not_a_backup(target, target, backups)
    previewed_identity = os.path.normcase(os.path.realpath(target))  # 拿锁之后要核对：锁住的仍是这个文件
    snapshot = _snapshot(target)
    if snapshot[0] == "error" and snapshot[1] == "路径是一个目录":
        raise _Refused(f"目标路径是一个目录，不是文件：{target}")
    target_exists = snapshot[0] != "absent"
    if target_exists and snapshot[0] == "bytes":
        try:
            existing_payload = json.loads(snapshot[1])
        except ValueError:
            existing_payload = None
        if isinstance(existing_payload, dict) and (
            "aotf" in existing_payload or existing_payload.get("config_version") == AOTF_CONFIG_VERSION
        ):
            raise _Refused("不能用旧设置覆盖 v26 本机 AOTF 配置；请保留接线和标定。")
    if not target_exists:
        console.say("  目标还不存在，将新建。")
    else:
        console.say("  目标已存在。")
        _print_target_differences(target, snapshot, payload, console)
        if not args.overwrite:
            console.say("  要覆盖它，请在命令后加 --overwrite。")
            if args.write:
                raise _Refused("目标配置已存在，没有加 --overwrite，不会覆盖。")

    if not args.write:
        console.say("")
        console.say("以上只是预览：没有写入、新建任何文件或目录。核对无误后，在同一命令后加 --write 写入。")
        return 0
    return _write_target(
        info, target, snapshot, result, payload, check, input_func, console,
        previewed_identity=previewed_identity, backups=backups,
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    input_func: Callable[[str], str] = input,
    out: TextIO | None = None,
    err: TextIO | None = None,
    repo_root: Path | None = None,
) -> int:
    """迁移命令入口；返回退出码（0 预览完成或写入成功，1 操作者没答 y，2 拒绝）。"""
    out_stream = out if out is not None else sys.stdout
    err_stream = err if err is not None else sys.stderr
    console = _Console(out_stream, err_stream)
    try:
        args = _build_parser(out_stream, err_stream).parse_args(argv)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 2
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    try:
        return _migrate(args, input_func, console, root)
    except _Refused as refusal:
        console.refuse(refusal.lines, written=refusal.written)
        return 2
    except _Declined:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
