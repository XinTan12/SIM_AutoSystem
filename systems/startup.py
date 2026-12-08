"""启动前检查：创建主窗口、枚举硬件之前，确认这次启动要用的配置属于本系统。

作用：
    两套系统（见 ``systems/__init__.py``）共用一份代码。2026-12-03 起配置从仓库根 ``config/`` 挪到
    ``systems/<key>/config/``，主界面的 ``lastConfiguration.json`` 从 ``control_wangbo/`` 挪到
    ``systems/microfluidics/control_wangbo/``。真机更新时旧位置可能还留着文件（GUI 开着时更新会写回），
    另一套系统的配置也可能因为 ``git stash pop`` 落到本系统的路径上。本模块在启动前把这些情况分成三类：

        - 拒绝：内容冲突、文件读不了（包括开头带 BOM 的 JSON，主界面读不了这种文件）、
          配置或 lastConfiguration 的 SIM 段属于另一套系统。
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
    - 身份按红光推断、与本系统不符而拒绝时，弹窗用一张清单列出下次启动会用到、同样被推断错的文件
      （``_inferred_identity_fixes``）。照清单改完，下一次启动不会再因为按红光推断的身份被拒绝。新旧位置
      内容不同时新位置那份不列（lastConfiguration 两份都不列），之后的启动会请用户选定用哪一份，选的若是
      没改过、同样被推断错的那份，会再被拒一次、再照清单改。
    - 不依赖 Qt，便于在测试里直接构造临时目录验证各分支。
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Mapping, Sequence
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


@dataclass(frozen=True)
class _Place:
    """教用户写明身份时，``system`` 所在的位置怎么说。

    两种文件都是一个键一行：配置文件第一行是“{”，lastConfiguration.json 的 SIM 段从“"sim_control": {”
    那一行开始。``in_list``、``anchor`` 以引号开头的，前面留一个空格，拼进句子后引号两边都有空格。
    """

    in_file: str  # 只说一个文件时改值的范围：“把{in_file}的 "system" 改成 …”
    in_list: str  # 清单里（行首已写出文件名）改值的范围：“把{in_list}的 "system" 改成 …”
    anchor: str  # 加一行时紧跟的那一行：“在{anchor} 后面加一行”


_TOP_LEVEL = _Place(in_file="该文件顶层", in_list="顶层", anchor="开头的 {")
_SIM_SECTION = _Place(
    in_file='该文件的 "sim_control" 段里', in_list=' "sim_control" 段里', anchor=' "sim_control": {'
)
# 清单里与上一项内容相同的那份：两份同样改、改完仍相同，启动时才会把旧位置那份改名备查。
_SAME_EDIT = "同样修改，两份改完后内容要一致"
# 要加的那一行单独成行显示在这句话下面，前后不跟别的字，免得连着说明一起抄进 JSON。
_ADD_LINE_HEADER = "要加的这一行（照抄整行，末尾的逗号也要）："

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
    # 文件里没有可用的 ``system``（缺失或为空白），身份是按红光推断的；提示里要说明，
    # 免得用户以为文件写明了属于另一套系统。
    inferred: bool = False
    # 文件里有没有 ``system`` 这个键（含空值）：有就提示“改值”，没有才提示“加上”，免得写出重复的键。
    field_present: bool = True


@dataclass(frozen=True)
class _Fix:
    """身份清单里的一项：要改的文件（可带括注）和改法；``adds_line`` 表示要加那一行。"""

    label: str
    action: str
    adds_line: bool = False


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
            name = system.display_name
            if legacy_identity.inferred:
                # 身份是按红光推断的：这份很可能就是本机的旧配置（红光下拉切过后保存），写明 system 后照常迁移。
                # 同一次保存往往让新位置相同的那份、lastConfiguration 也被推断错，清单一起列出，免得改完这份
                # 又因为下一份被拒绝。新位置是另一份不同的配置时不列它：下次启动本来就要用户选定用哪一份。
                config_fixes, last_fixes = _inferred_identity_fixes(
                    system, registry, root, rel, include_last_duplicate=True
                )
                note = ""
                if config_path.exists() and not _same_content(legacy_config, config_path):
                    note = f"\n\n新位置已有另一份不同的配置 {rel(config_path)}，改完再启动时会请你选定用哪一份。"
                own = (
                    f"如果这台机器就是 {name}、这份配置却不是本机的：先把该文件移走或改名，再启动。\n"
                    f"如果这台机器就是 {name}、这份配置也是本机自己的（例如红光下拉曾切到另一种波长后保存），"
                    f"按下面的清单逐个改好，再启动：\n{_render_fixes(config_fixes + last_fixes, system.key)}{note}"
                )
            else:
                own = f"如果这台机器就是 {name}，请先把该文件移走或改名，再启动。"
            raise _Refusal(
                f"旧位置的配置文件 {rel(legacy_config)} 属于 "
                f"{_describe_with_basis(legacy_identity, registry)}，不是 {name}。\n\n"
                f"{_use_other_entry_hint(legacy_identity, registry, system)}"
                f"{own}"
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
    # 旧位置还有一份与新位置内容相同的 lastConfiguration.json（计划改名备查）。
    legacy_last_duplicate = False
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
            legacy_last_duplicate = True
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
                _conflict_message(rel(legacy_last), rel(last_configuration), " lastConfiguration.json")
            )

    # 3) lastConfiguration.json 的 SIM 段必须属于本系统：主界面启动时会把它合并进配置并保存。
    last_identity: _Identity | None = None
    if effective_last is not None:
        last_identity = _last_configuration_identity(effective_last, rel(effective_last))
        if last_identity is not None and last_identity.system != system.key:
            name = system.display_name
            # 旧位置还有一份相同的：不先处理掉它，下次启动会在第 2 步被拦下（两份不同），或者被迁回新位置再次拒绝。
            duplicate = (
                f"先把旧位置那份内容相同的 {rel(legacy_last)} 删除或改名"
                "（否则下次启动会再被拒绝），再"
                if legacy_last_duplicate
                else ""
            )
            # 新位置那份受 git 跟踪；旧位置那份这一版已不入库，删除它 git 里不会显示，也不会是仓库自带的。
            # 这里按路径判断，因为两套系统现在都用受跟踪的那一份；FLM 有了自己的 lastConfiguration 后，
            # 要像 config_tracked 那样在登记表里标明它是否入库。
            tracked = effective_last == last_configuration
            # FLM 暂时借用微流控目录下的 lastConfiguration.json。仓库新克隆或重置过时，那是仓库自带的微流控设置，
            # 照第三种做法改成本系统，会把微流控的参数（连同清单里要接管的微流控默认配置）当成本机的用。
            # 只在它可能就是仓库自带的那份时提醒：被跟踪，身份也是目录所属的那套系统（写明别的系统或未登记的
            # 系统，就不是仓库自带的）。检查看不出文件的来历：重置后又用本机备份覆盖过的，也可能是这个样子，
            # 所以提醒里写明前提。
            owner = _last_configuration_owner(system, registry)
            caution = (
                "仓库要是新克隆或重置过、之后也没有用本机备份覆盖过这份文件，它就是仓库自带的 "
                f"{owner.display_name} 设置（这时 git status 里它不显示为已修改），不属于这台机器，请用前两种做法。"
                if tracked
                and owner is not None
                and owner.key != system.key
                and last_identity.system == owner.key
                else ""
            )
            if last_identity.inferred:
                # “红光下拉切过”这个例子只在身份按红光推断时成立。这时配置多半也被推断错了：只改这一份的话，
                # 下次会因为配置再被拒绝（FLM 那台则是微流控路径上自己的配置不被接管），所以清单一起列出。
                config_fixes, last_fixes = _inferred_identity_fixes(
                    system, registry, root, rel, include_last_duplicate=False
                )
                third = (
                    f"3. 这份设置确实属于 {name}（例如红光下拉曾切到另一种波长后保存）：按下面的清单逐个改好，"
                    f"再启动。{caution}\n\n第三种做法要改的文件：\n"
                    f"{_render_fixes(last_fixes + config_fixes, system.key)}"
                )
            else:
                third = f"3. 这份设置确实属于 {name}：{_change_system_value(system.key, _SIM_SECTION)}。{caution}"
            raise _Refusal(
                f"主界面参数文件 {rel(effective_last)} 里的 SIM 设置属于 "
                f"{_describe_with_basis(last_identity, registry, show_red=True)}，不是 {name}。"
                f"主界面启动时会用它覆盖 {name} 的配置，所以不能直接启动。\n\n"
                f"{_use_other_entry_hint(last_identity, registry, system)}"
                f"如果这台机器就是 {name}，{duplicate}任选一种做法：\n"
                f"1. 用这台机器自己的 lastConfiguration.json 备份覆盖 {rel(effective_last)}；\n"
                f"2. 删除 {rel(effective_last)}：主界面上次保存的参数（阈值、保存路径与编号等）会回到默认值，"
                f"启动后按当前配置重新生成{'，git 里显示为删除属正常' if tracked else ''}；\n"
                f"{third}"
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
                # 只有受 git 跟踪的配置才能用 git checkout 还原；不入库的（FLM 的）只能删除或改名。
                restore = (
                    f"确认无误后可以用 git checkout -- {rel(other_path)} 把它还原成仓库里的版本。"
                    if other.config_tracked
                    else "确认无误后可以把它删除或改名。"
                )
                actions.append(
                    StartupAction(
                        ACTION_COPY,
                        target=config_path,
                        source=other_path,
                        notice=(
                            f"已把 {rel(other_path)} 里属于 {system.display_name} 的配置复制到 "
                            f"{rel(config_path)}。{rel(other_path)} 是 {other.display_name} 的配置位置，{restore}"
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
            if config_identity.inferred:
                config_fixes, last_fixes = _inferred_identity_fixes(
                    system, registry, root, rel, include_last_duplicate=True
                )
                how = f"按下面的清单逐个改好，再启动：\n{_render_fixes(config_fixes + last_fixes, system.key)}"
            else:
                how = f"请{_change_system_value(system.key, _TOP_LEVEL)}。"
            raise _Refusal(
                f"配置文件 {rel(config_path)} 属于 {_describe_with_basis(config_identity, registry)}，"
                f"与本入口 {system.display_name} 不符。\n\n"
                f"{_use_other_entry_hint(config_identity, registry, system)}"
                f"如果这台机器确实是 {system.display_name}，{how}"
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
    """按 UTF-8 读 JSON；开头带 BOM 或读不了就拒绝启动。

    带 BOM 的文件主界面读不了，所以在这里就拒绝：``load_app_config`` 按 UTF-8 读配置，读到 BOM 会报错，
    主窗口启动时直接退出；主界面读 lastConfiguration.json 用系统默认编码，同样不认 BOM。
    用户按弹窗提示手改文件时，旧版记事本可能存成带 BOM 的格式。
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise _Refusal(f"无法读取 {label}：{exc}\n\n请修好或从备份还原该文件后再启动。") from exc
    if text.startswith("\ufeff"):
        raise _Refusal(
            f"{label} 开头带 BOM 标记（编码是“带有 BOM 的 UTF-8”），主界面读不了这种文件。\n\n"
            "请用记事本打开它，“另存为”时编码选“UTF-8”（不要选“带有 BOM 的 UTF-8”），保存后再启动。"
            "Windows 10 1809 及更早的记事本选“UTF-8”也会带 BOM，这时改用 README"
            "「真机更新到这一版的步骤」里的 PowerShell 命令去掉 BOM。"
        )
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise _Refusal(f"无法读取 {label}：{exc}\n\n请修好或从备份还原该文件后再启动。") from exc


def _identity_from_payload(payload: Any, label: str) -> _Identity:
    if not isinstance(payload, dict):
        raise _Refusal(f"{label} 不是有效的配置（顶层应为 JSON 对象）。\n\n请修好或从备份还原该文件后再启动。")
    try:
        config = app_config_from_dict(payload)
    except Exception as exc:  # 解析失败一律拒绝启动，交给用户处理。
        raise _Refusal(f"无法解析 {label}：{exc}\n\n请修好或从备份还原该文件后再启动。") from exc
    # 与 config_store._parse_system_field 同一判断：没有 system 键，或值转成字符串、去掉首尾空白后为空，
    # 才是按红光推断的。null 等不合格式的值在上面的 app_config_from_dict 里就报错了；
    # JSON 的 NaN 会变成合格式的 "nan"，按未登记的系统处理，不算推断。
    inferred = "system" not in payload or not str(payload["system"]).strip()
    return _Identity(
        system=str(config.system),
        red_laser_nm=int(config.red_laser_nm),
        inferred=inferred,
        field_present="system" in payload,
    )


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
    """两份文件内容相同：逐字节相同，或解析成 JSON 后相同。

    键的顺序、缩进和开头的 BOM 不算差别；值的类型要一致，``true``、``1``、``1.0`` 互不相同。
    """
    try:
        first_bytes = first.read_bytes()
        second_bytes = second.read_bytes()
    except OSError as exc:
        raise _Refusal(f"无法读取 {first} 或 {second}：{exc}") from exc
    if first_bytes == second_bytes:
        return True
    try:
        first_value = json.loads(first_bytes.decode("utf-8-sig"))
        second_value = json.loads(second_bytes.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    # 不能直接用 ==：Python 里 True == 1 == 1.0，手改过值类型的一份（解析时可能不认）会被当成相同。
    # 转成键排序的 JSON 文本再比，类型不同写出来就不同。
    return _canonical_json(first_value) == _canonical_json(second_value)


def _canonical_json(value: Any) -> str:
    """用于比较内容的 JSON 文本：键排序，值的类型照原样（true、1、1.0 写出来各不相同）。"""
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def _backup_path(path: Path) -> Path:
    candidate = path.with_name(path.name + BACKUP_SUFFIX)
    index = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.pre-split.{index}.bak")
        index += 1
    return candidate


def _describe_with_basis(
    identity: _Identity, registry: Mapping[str, SystemInfo], *, show_red: bool = False
) -> str:
    """系统名加上身份依据，合在一个括号里：未登记的系统、按红光推断（文件没写 ``system``）或红光值。"""
    info = registry.get(identity.system)
    notes: list[str] = []
    if info is None:
        name = f"system=\"{identity.system}\""
        notes.append("未登记的系统")
    else:
        name = info.display_name
    if identity.inferred:
        basis = "文件里的 \"system\" 为空" if identity.field_present else "文件里没有 \"system\" 字段"
        notes.append(f"{basis}，按第四路红光 {identity.red_laser_nm} nm 推断")
    elif show_red:
        notes.append(f"第四路红光 {identity.red_laser_nm} nm")
    return f"{name}（{'，'.join(notes)}）" if notes else name


def _change_system_value(key: str, place: _Place) -> str:
    """文件写明了另一套（或未登记的）系统：教用户改值。写明了就一定有 ``system`` 键，不会要加一行。"""
    return f"把{place.in_file}的 \"system\" 改成 \"{key}\""


def _fix_for(label: str, identity: _Identity, key: str, place: _Place) -> _Fix:
    """清单里的一项：已有 ``system`` 键（值为空）就改值，没有才加一行，免得写出重复的键。"""
    if identity.field_present:
        return _Fix(label, f"把{place.in_list}的 \"system\" 改成 \"{key}\"")
    return _Fix(label, f"在{place.anchor} 后面加一行", adds_line=True)


def _render_fixes(fixes: Sequence[_Fix], key: str) -> str:
    """每个文件一行。要加的那一行单独放在最后、前后不跟别的字，照抄整行（连同逗号）就是合法的 JSON。"""
    text = "\n".join(f"- {fix.label}：{fix.action}" for fix in fixes)
    if any(fix.adds_line for fix in fixes):
        text += f'\n\n{_ADD_LINE_HEADER}\n    "system": "{key}",'
    return text


def _inferred_as_other(identity: _Identity, key: str) -> bool:
    return identity.inferred and identity.system != key


def _inferred_identity_fixes(
    system: SystemInfo,
    registry: Mapping[str, SystemInfo],
    root: Path,
    rel: Callable[[Path], str],
    *,
    include_last_duplicate: bool,
) -> tuple[list[_Fix], list[_Fix]]:
    """身份按红光推断、与本系统不符而拒绝时，列出要一起写明身份的文件：（配置这边，lastConfiguration 这边）。

    红光下拉切过再保存，配置和 lastConfiguration 往往一起被推断成另一套系统；只改被拒绝的那一份，下次启动
    又会因为下一份被拒绝。所以把下次启动会用到、同样“按红光推断成别的系统”的文件都列出来，照清单改完，下一次
    启动不会再因为按红光推断的身份被拒绝。不列的三种，由之后的启动读到它时在那一步处理：写明了别的系统的文件（是不是
    本机的要用户判断）、读不了的文件、新旧位置内容不同时的新位置那份（lastConfiguration 新旧两份都不列）。新旧
    两份不同，之后的启动会请用户选定用哪一份；选的若是没改过、同样被推断错的那份，会再被拒一次、再照清单改。

    与上一项内容相同的那份（新旧位置各一份）同样修改；它只是开头多了 BOM 时也照样列出，并提醒另存为时去掉 BOM。
    ``include_last_duplicate``：旧位置还有一份与新位置相同的 lastConfiguration.json 时，也把它列进来（同样
    修改，启动时改名备查）。第 3 步不列：那里在几种做法之前，先请用户把它删除或改名。
    """
    key = system.key
    legacy_config = Path(root, *LEGACY_CONFIG_RELPATH.parts)
    legacy_last = Path(root, *LEGACY_LAST_CONFIGURATION_RELPATH.parts)
    config_path = system.config_path_in(root)
    last_configuration = system.last_configuration_path_in(root)

    config_fixes: list[_Fix] = []
    if legacy_config.exists():
        # 旧位置的配置启动时迁到新位置，或在与新位置相同时改名备查；新位置那份与它不同时不列（见上）。
        identity = _peek_identity(_config_identity, legacy_config)
        if identity is not None and _inferred_as_other(identity, key):
            first = _fix_for(rel(legacy_config), identity, key, _TOP_LEVEL)
            config_fixes.append(first)
            if config_path.exists() and _same_content_quietly(legacy_config, config_path):
                config_fixes.append(_twin_fix(rel(config_path), config_path, _config_identity, first))
    elif config_path.exists():
        identity = _peek_identity(_config_identity, config_path)
        if identity is not None and _inferred_as_other(identity, key):
            config_fixes.append(_fix_for(rel(config_path), identity, key, _TOP_LEVEL))
    else:
        # 本系统还没有配置：第 4 步按登记顺序接管另一套系统路径上第一份属于本系统的配置。已经有这样一份就不用改；
        # 否则列出第一份按红光推断成别的系统的（两套系统时最多一份）。微流控入口只在受跟踪的微流控配置被删除后
        # 才走到这里，列出 FLM 路径上的配置也与第 4 步一致。
        candidates: list[tuple[Path, _Identity | None]] = []
        for other in registry.values():
            other_path = other.config_path_in(root)
            if other.key != key and other_path != config_path and other_path.exists():
                candidates.append((other_path, _peek_identity(_config_identity, other_path)))
        if not any(identity is not None and identity.system == key for _, identity in candidates):
            for other_path, identity in candidates:
                if identity is not None and _inferred_as_other(identity, key):
                    label = f"{rel(other_path)}（{system.display_name} 第一次启动时从这里接管）"
                    config_fixes.append(_fix_for(label, identity, key, _TOP_LEVEL))
                    break

    last_fixes: list[_Fix] = []
    twin: Path | None = None  # 旧位置与新位置内容相同的那份 lastConfiguration.json
    if last_configuration.exists():
        effective = last_configuration
        if legacy_last.exists():
            if not _same_content_quietly(legacy_last, last_configuration):
                return config_fixes, last_fixes  # 新旧两份不同：之后的启动会请用户选定用哪一份。
            twin = legacy_last
    elif legacy_last.exists():
        effective = legacy_last  # 启动时迁到新位置。
    else:
        return config_fixes, last_fixes
    identity = _peek_identity(_last_configuration_identity, effective)
    if identity is not None and _inferred_as_other(identity, key):
        first = _fix_for(rel(effective), identity, key, _SIM_SECTION)
        last_fixes.append(first)
        if include_last_duplicate and twin is not None:
            last_fixes.append(_twin_fix(rel(twin), twin, _last_configuration_identity, first))
    return config_fixes, last_fixes


def _twin_fix(label: str, path: Path, read: Callable[[Path, str], _Identity | None], first: _Fix) -> _Fix:
    """与上一项内容相同的那份：同样修改。

    上一项读得了，这份内容又与它相同（逐字节相同，或去掉开头的 BOM 后 JSON 相同、值的类型也一致，见
    ``_same_content``），却读不了，只可能是开头多了 BOM：一并提醒去掉，免得改完下次启动又因为 BOM 被拒绝。
    记事本直接保存会沿用原来的编码，所以要“另存为”。
    """
    action = _SAME_EDIT
    if _peek_identity(read, path) is None:
        action += "；这份开头带 BOM，要用“另存为”保存，编码选“UTF-8”（不要选“带有 BOM 的 UTF-8”）"
    return _Fix(f"{label}（与上一份内容相同）", action, first.adds_line)


def _peek_identity(read: Callable[[Path, str], _Identity | None], path: Path) -> _Identity | None:
    """为列清单先看一眼文件的身份；读不了、或 lastConfiguration 没有 SIM 段时返回 None。

    读不了的一般不列（与上一项内容相同、只多 BOM 的副本例外，见 ``_twin_fix``），之后的启动读到它时在那一步
    拒绝并说明。
    """
    try:
        return read(path, str(path))
    except _Refusal:
        return None


def _same_content_quietly(first: Path, second: Path) -> bool:
    """同 ``_same_content``，读不了时当作不同（只用于列清单）。"""
    try:
        return _same_content(first, second)
    except _Refusal:
        return False


def _last_configuration_owner(system: SystemInfo, registry: Mapping[str, SystemInfo]) -> SystemInfo | None:
    """本系统主界面用的 lastConfiguration.json 放在哪套系统的目录下（FLM 暂时借用微流控的）。"""
    for info in registry.values():
        if PurePosixPath("systems", info.key) in system.last_configuration_relpath.parents:
            return info
    return None


def _use_other_entry_hint(identity: _Identity, registry: Mapping[str, SystemInfo], system: SystemInfo) -> str:
    info = registry.get(identity.system)
    if info is None or info.key == system.key:
        return ""
    return f"如果这台机器是 {info.display_name}，请改用 {info.start_script} 启动。\n"


def _conflict_message(old: str, new: str, what: str) -> str:
    return (
        f"旧位置 {old} 和新位置 {new} 都有{what}，但内容不同，无法判断该用哪一份。\n\n"
        f"- 要保留旧位置那份：用它覆盖 {new}，再删除或改名 {old}；\n"
        f"- 要用新位置那份：删除或改名 {old}。\n\n"
        "处理后重新启动。"
    )
