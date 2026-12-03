"""启动前检查：创建主窗口、枚举硬件之前，确认这次启动要用的配置属于本系统。

作用：
    两套系统（见 ``systems/__init__.py``）共用一份代码。2026-12-03 起配置从仓库根 ``config/`` 挪到
    ``systems/<key>/config/``，主界面的 ``lastConfiguration.json`` 从 ``control_wangbo/`` 挪到
    ``systems/microfluidics/control_wangbo/``。真机更新时旧位置可能还留着文件（GUI 开着时更新会写回），
    另一套系统的配置也可能因为 ``git stash pop`` 落到本系统的路径上。本模块在启动前把这些情况分成三类：

        - 拒绝：内容冲突、文件读不了、配置或 lastConfiguration 的 SIM 段属于另一套系统。
          入口弹窗说明并以退出码 2 退出，不写任何文件，也不 import 主窗口。
        - 确认：要新建默认配置，或实际生效的第四路红光与本系统不符。逐个问“是/否”，
          选“否”以退出码 1 退出，同样不写任何文件。
        - 动作：能确定的就整理文件（旧位置迁到新位置、内容相同的旧文件改名 ``*.pre-split.bak``、
          接管另一套系统路径上属于本系统的配置、新建默认配置），执行后弹一次提示。

    “身份”指在内存里用 ``app_config_from_dict`` 解析后的 ``system`` 字段（旧配置按红光推断：
    647 → flm，其余 → microfluidics）；``lastConfiguration.json`` 看它的 ``sim_control`` 段，
    没有这一段就不约束。主界面启动时会把这一段合并进配置并保存，所以它的红光才是“实际生效”的红光。

协作关系：
    上游：``systems/launcher.py``（Qt 启动流程）、测试。
    下游：``sim_control.config_store``（解析与新建配置）、``systems``（登记表）。

维护要点：
    - ``plan_startup`` 只读文件、不写盘，结果全部放在 ``StartupPlan`` 里；写盘只在 ``apply_startup_plan``。
    - 所有确认都在执行任何动作之前问完。
    - 不依赖 Qt，便于在测试里直接构造临时目录验证各分支。
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from sim_control.config_store import app_config_from_dict, save_app_config
from sim_control.models import AppConfig

from . import REPO_ROOT, SYSTEMS, SystemInfo

# 拆分前的旧位置（相对仓库根）。
LEGACY_CONFIG_RELPATH = PurePosixPath("config/sim_control_config.json")
LEGACY_LAST_CONFIGURATION_RELPATH = PurePosixPath("control_wangbo/lastConfiguration.json")
# 与新位置内容相同的旧文件改名为“原文件名 + 此后缀”保留备查。
BACKUP_SUFFIX = ".pre-split.bak"

ACTION_MOVE = "move"
ACTION_RENAME = "rename"
ACTION_COPY = "copy"
ACTION_CREATE_DEFAULT = "create_default"


@dataclass(frozen=True)
class StartupAction:
    """一个待执行的文件动作。``source`` 在新建默认配置时为 ``None``。"""

    kind: str
    target: Path
    source: Path | None = None
    notice: str = ""


@dataclass(frozen=True)
class StartupPlan:
    """启动前检查的结论：拒绝原因，或要问的确认与要执行的动作。"""

    system: SystemInfo
    config_path: Path
    actions: tuple[StartupAction, ...] = ()
    confirmations: tuple[str, ...] = ()
    refusal: str | None = None


@dataclass(frozen=True)
class _Identity:
    system: str
    red_laser_nm: int


class _Refusal(Exception):
    """检查过程中遇到必须拒绝启动的情况；消息直接给用户看。"""


def plan_startup(
    system: SystemInfo,
    *,
    repo_root: Path | None = None,
    systems: Mapping[str, SystemInfo] | None = None,
) -> StartupPlan:
    """检查本次启动要用的文件，返回结论；不写任何文件。"""
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    registry = dict(systems) if systems is not None else dict(SYSTEMS)
    config_path = system.config_path_in(root)
    try:
        actions, confirmations = _plan(system, root, registry, config_path)
    except _Refusal as refusal:
        return StartupPlan(system=system, config_path=config_path, refusal=str(refusal))
    return StartupPlan(
        system=system,
        config_path=config_path,
        actions=tuple(actions),
        confirmations=tuple(confirmations),
    )


def apply_startup_plan(plan: StartupPlan) -> list[str]:
    """按顺序执行计划里的文件动作，返回给用户看的提示。

    目标文件已存在时抛 ``FileExistsError``（检查之后又有人动过文件），不覆盖任何文件。
    """
    if plan.refusal is not None:
        raise ValueError("拒绝启动的计划不能执行。")
    notices: list[str] = []
    for action in plan.actions:
        if action.target.exists():
            raise FileExistsError(f"目标文件已存在，未覆盖：{action.target}")
        action.target.parent.mkdir(parents=True, exist_ok=True)
        if action.kind in (ACTION_MOVE, ACTION_RENAME):
            assert action.source is not None
            # 同一仓库内改名；Windows 上目标已存在时 rename 会报错，不会静默覆盖。
            action.source.rename(action.target)
        elif action.kind == ACTION_COPY:
            assert action.source is not None
            shutil.copy2(action.source, action.target)
        elif action.kind == ACTION_CREATE_DEFAULT:
            default_config = AppConfig(system=plan.system.key, red_laser_nm=plan.system.red_laser_nm)
            save_app_config(default_config, action.target)
        else:
            raise ValueError(f"未知的启动动作：{action.kind}")
        if action.notice:
            notices.append(action.notice)
    return notices


def _plan(
    system: SystemInfo,
    root: Path,
    registry: dict[str, SystemInfo],
    config_path: Path,
) -> tuple[list[StartupAction], list[str]]:
    actions: list[StartupAction] = []
    confirmations: list[str] = []
    legacy_config = Path(root, *LEGACY_CONFIG_RELPATH.parts)
    legacy_last = Path(root, *LEGACY_LAST_CONFIGURATION_RELPATH.parts)
    last_configuration = system.last_configuration_path_in(root)

    def rel(path: Path) -> str:
        try:
            return path.relative_to(root).as_posix()
        except ValueError:
            return str(path)

    # 本次实际要用的配置的身份，以及它来自哪个文件（用于红光提示）。
    config_identity: _Identity | None = None
    config_source = config_path

    # 1) 旧位置的配置。
    if legacy_config.exists():
        legacy_identity = _config_identity(legacy_config, rel(legacy_config))
        if legacy_identity.system != system.key:
            raise _Refusal(
                f"旧位置的配置文件 {rel(legacy_config)} 属于 "
                f"{_describe(legacy_identity, registry)}，不是 {system.display_name}。\n\n"
                f"{_use_other_entry_hint(legacy_identity, registry, system)}"
                f"如果这台机器就是 {system.display_name}，请先把该文件移走或改名，再启动。"
            )
        if not config_path.exists():
            actions.append(
                StartupAction(
                    ACTION_MOVE,
                    target=config_path,
                    source=legacy_config,
                    notice=f"已把旧位置的配置 {rel(legacy_config)} 移到 {rel(config_path)}。",
                )
            )
            config_identity = legacy_identity
            config_source = legacy_config
        elif _same_content(legacy_config, config_path):
            backup = _backup_path(legacy_config)
            actions.append(
                StartupAction(
                    ACTION_RENAME,
                    target=backup,
                    source=legacy_config,
                    notice=(
                        f"旧位置的配置 {rel(legacy_config)} 与 {rel(config_path)} 内容相同，"
                        f"已改名为 {backup.name} 备查。"
                    ),
                )
            )
        else:
            raise _Refusal(_conflict_message(rel(legacy_config), rel(config_path), "配置"))

    # 2) 旧位置的 lastConfiguration.json；迁移时新位置还不存在，身份按旧文件判断。
    effective_last: Path | None = last_configuration if last_configuration.exists() else None
    if legacy_last.exists():
        if not last_configuration.exists():
            actions.append(
                StartupAction(
                    ACTION_MOVE,
                    target=last_configuration,
                    source=legacy_last,
                    notice=f"已把旧位置的 {rel(legacy_last)} 移到 {rel(last_configuration)}。",
                )
            )
            effective_last = legacy_last
        elif _same_content(legacy_last, last_configuration):
            backup = _backup_path(legacy_last)
            actions.append(
                StartupAction(
                    ACTION_RENAME,
                    target=backup,
                    source=legacy_last,
                    notice=(
                        f"旧位置的 {rel(legacy_last)} 与 {rel(last_configuration)} 内容相同，"
                        f"已改名为 {backup.name} 备查。"
                    ),
                )
            )
        else:
            raise _Refusal(
                _conflict_message(rel(legacy_last), rel(last_configuration), "lastConfiguration.json")
            )

    # 3) lastConfiguration.json 的 SIM 段必须属于本系统：主界面启动时会把它合并进配置并保存。
    last_identity: _Identity | None = None
    if effective_last is not None:
        last_identity = _last_configuration_identity(effective_last, rel(effective_last))
        if last_identity is not None and last_identity.system != system.key:
            raise _Refusal(
                f"主界面参数文件 {rel(effective_last)} 里的 SIM 设置属于 "
                f"{_describe(last_identity, registry)}（第四路红光 {last_identity.red_laser_nm} nm），"
                f"不是 {system.display_name}。主界面启动时会用它覆盖 {system.display_name} 的配置，"
                "所以不能直接启动。\n\n"
                "请从本机备份还原这台机器自己的 lastConfiguration.json；或者删除它——删除后主界面上次保存的"
                "参数（阈值、保存路径与编号等）都会回到默认值，启动后按当前配置重新生成，"
                "git 里显示为删除属正常。"
                f"如果这份设置确实属于 {system.display_name}（例如红光下拉曾切到另一种波长后保存），"
                f"也可以在该文件的 \"sim_control\" 段里加上 \"system\": \"{system.key}\"。"
            )

    if config_identity is None and not config_path.exists():
        # 4) 本系统还没有配置：接管另一套系统路径上属于本系统的配置（例如 FLM 那台
        #    git stash pop 后，它的 647 配置落在微流控路径），否则新建默认配置。
        for other in registry.values():
            other_path = other.config_path_in(root)
            if other.key == system.key or other_path == config_path or not other_path.exists():
                continue
            other_identity = _config_identity(other_path, rel(other_path))
            if other_identity.system == system.key:
                actions.append(
                    StartupAction(
                        ACTION_COPY,
                        target=config_path,
                        source=other_path,
                        notice=(
                            f"已把 {rel(other_path)} 里属于 {system.display_name} 的配置复制到 "
                            f"{rel(config_path)}。{rel(other_path)} 是 {other.display_name} 的配置位置，"
                            f"确认无误后可以用 git checkout -- {rel(other_path)} 把它还原成仓库里的版本。"
                        ),
                    )
                )
                config_identity = other_identity
                config_source = other_path
                break
        else:
            confirmations.append(
                f"没有找到 {system.display_name} 的配置文件 {rel(config_path)}，将新建一份默认配置。\n\n"
                "默认配置里的相机、DAQ、重建标定等参数都要重新设置。如果这台机器原来有配置，"
                f"请选“否”，先从备份还原到 {rel(config_path)} 再启动。\n\n"
                "要新建默认配置并继续吗？"
            )
            actions.append(
                StartupAction(
                    ACTION_CREATE_DEFAULT,
                    target=config_path,
                    notice=f"已新建默认配置 {rel(config_path)}，请在界面里重新设置相机、DAQ 和重建标定参数。",
                )
            )
            config_identity = _Identity(system=system.key, red_laser_nm=system.red_laser_nm)
    elif config_identity is None:
        # 5) 本系统配置已存在：它必须属于本系统。
        config_identity = _config_identity(config_path, rel(config_path))
        if config_identity.system != system.key:
            raise _Refusal(
                f"配置文件 {rel(config_path)} 属于 {_describe(config_identity, registry)}，"
                f"与本入口 {system.display_name} 不符。\n\n"
                f"{_use_other_entry_hint(config_identity, registry, system)}"
                f"如果这台机器确实是 {system.display_name}，请把该文件里的 \"system\" 改为 \"{system.key}\"。"
            )

    # 6) 实际生效的红光：有 lastConfiguration 的 SIM 段就以它为准，否则看配置本身。
    if last_identity is not None and effective_last is not None:
        effective_red, red_source = last_identity.red_laser_nm, effective_last
    else:
        effective_red, red_source = config_identity.red_laser_nm, config_source
    if effective_red != system.red_laser_nm:
        confirmations.append(
            f"实际生效的第四路红光是 {effective_red} nm（来自 {rel(red_source)}），"
            f"而 {system.display_name} 的红光是 {system.red_laser_nm} nm。\n\n"
            f"选“是”按 {effective_red} nm 继续启动（之后可在主界面的红光下拉里改回 {system.red_laser_nm} nm）；"
            "选“否”退出，不改动任何文件。"
        )

    return actions, confirmations


def _read_json(path: Path, label: str) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _Refusal(f"无法读取 {label}：{exc}\n\n请修好或从备份还原该文件后再启动。") from exc


def _identity_from_payload(payload: Any, label: str) -> _Identity:
    if not isinstance(payload, dict):
        raise _Refusal(f"{label} 不是有效的配置（顶层应为 JSON 对象）。\n\n请修好或从备份还原该文件后再启动。")
    try:
        config = app_config_from_dict(payload)
    except Exception as exc:  # 解析失败一律拒绝启动，交给用户处理。
        raise _Refusal(f"无法解析 {label}：{exc}\n\n请修好或从备份还原该文件后再启动。") from exc
    return _Identity(system=str(config.system), red_laser_nm=int(config.red_laser_nm))


def _config_identity(path: Path, label: str) -> _Identity:
    return _identity_from_payload(_read_json(path, label), label)


def _last_configuration_identity(path: Path, label: str) -> _Identity | None:
    payload = _read_json(path, label)
    if not isinstance(payload, dict):
        raise _Refusal(f"{label} 不是有效的参数文件（顶层应为 JSON 对象）。\n\n请修好或从备份还原该文件后再启动。")
    section = payload.get("sim_control")
    if not section:
        return None
    return _identity_from_payload(section, f"{label} 的 sim_control 段")


def _same_content(first: Path, second: Path) -> bool:
    """两份文件内容相同（逐字节相同，或解析成 JSON 后相等）。"""
    try:
        first_bytes = first.read_bytes()
        second_bytes = second.read_bytes()
    except OSError as exc:
        raise _Refusal(f"无法读取 {first} 或 {second}：{exc}") from exc
    if first_bytes == second_bytes:
        return True
    try:
        return json.loads(first_bytes.decode("utf-8-sig")) == json.loads(second_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False


def _backup_path(path: Path) -> Path:
    candidate = path.with_name(path.name + BACKUP_SUFFIX)
    index = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.pre-split.{index}.bak")
        index += 1
    return candidate


def _describe(identity: _Identity, registry: Mapping[str, SystemInfo]) -> str:
    info = registry.get(identity.system)
    if info is not None:
        return info.display_name
    return f"system=\"{identity.system}\"（未登记的系统）"


def _use_other_entry_hint(identity: _Identity, registry: Mapping[str, SystemInfo], system: SystemInfo) -> str:
    info = registry.get(identity.system)
    if info is None or info.key == system.key:
        return ""
    return f"{info.display_name} 请用 {info.start_script} 启动。"


def _conflict_message(old: str, new: str, what: str) -> str:
    return (
        f"旧位置 {old} 和新位置 {new} 都有{what}，但内容不同，无法判断该用哪一份。\n\n"
        f"- 要保留旧位置那份：用它覆盖 {new}，再删除或改名 {old}；\n"
        f"- 要用新位置那份：删除或改名 {old}。\n\n"
        "处理后重新启动。"
    )
