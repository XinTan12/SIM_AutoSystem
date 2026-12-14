"""启动前检查：创建主窗口、枚举硬件之前，确认这次启动要用的本机配置合格。

作用：
    每套系统（见 ``systems/__init__.py``）只有一个本机配置 ``systems/<key>/config/sim_control_config.json``
    （git 不跟踪）。本模块只看这一份文件，另一套系统的文件存在、损坏或红光不同都不影响结果，
    把结论分成三类：

        - 拒绝：文件存在但没通过严格读取（``load_app_config_strict``：版本不受支持、开头有 BOM、
          不是合法 JSON、缺 ``system``、身份或红光不符、字段缺失或类型不对、DAQ 线位不合法、系统专用参数不合格）。
          拒绝文字里有严格读取给出的逐条原因和怎么办；入口弹窗说明并以退出码 2 退出，不写任何文件，
          也不 import 主窗口。
        - 确认：文件不存在（问是否新建；原来有设置的话应选“否”、先运行迁移命令导入）。
          选“否”以退出码 1 退出，同样不写任何文件。
        - 通过：文件通过严格读取，红光也相符，直接用。

    新建时微流控用受 git 跟踪的默认模板（先严格读取模板，通过才复制），FLM 用代码默认值。不再有旧位置的
    迁移、``lastConfiguration.json`` 的检查，也不接管另一套系统路径上的文件。

协作关系：
    上游：``systems/launcher.py``（Qt 启动流程）、测试。
    下游：``sim_control.config_store``（严格读取与原子写）、``systems``（登记表）。

维护要点：
    - ``plan_startup`` 只读文件、不写盘、不新建文件夹，结果全部放在 ``StartupPlan`` 里；写盘只在
      ``apply_startup_plan``，并且目标已存在就不覆盖（抛 ``FileExistsError``）。
    - 系统专用参数的检查函数（微流控的 51 项）由系统入口传进来，本模块不 import 系统专用代码。
    - 不依赖 Qt，便于在测试里直接构造临时目录验证各分支。
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from sim_control.config_store import StrictConfigError, load_app_config_strict, save_app_config
from sim_control.models import AppConfig

from . import REPO_ROOT, SystemInfo

# 迁移命令（照抄到 PowerShell 里执行；README 的更新步骤有同样的写法）。
_MIGRATION_COMMAND = (
    r".\.venv\Scripts\python.exe -m systems.migrate_settings --system {key} "
    "--config <备份的配置> --last <备份的 lastConfiguration.json>"
)


@dataclass(frozen=True)
class StartupPlan:
    """启动前检查的结论：拒绝原因，或要问的确认与是否要新建配置。"""

    system: SystemInfo
    config_path: Path
    config: AppConfig | None = None  # 文件存在且通过严格读取时的结果
    create_from_template: Path | None = None  # 要新建时用的模板；FLM 为 None（用代码默认值）
    needs_create: bool = False
    confirmations: tuple[str, ...] = ()
    refusal: str | None = None


def plan_startup(
    system: SystemInfo,
    *,
    repo_root: Path | None = None,
    check_system_settings: Callable[[dict], list[str]] | None = None,
    config_path: Path | None = None,
) -> StartupPlan:
    """检查本次启动要用的本机配置，返回结论；只读，不写、不建任何文件或目录。

    ``config_path`` 是启动流程拿锁之后固定下来的真实路径（``ConfigLock.path``）：给了就读它、
    新建也建在它那里，``StartupPlan.config_path`` 也是它，免得符号链接在弹窗期间被改指而锁住 A、读写 B；
    不给就按登记表的路径（默认行为不变）。给用户看的提示仍写登记表里的相对路径；拒绝文字里的配置路径
    也写登记表路径（用户知道的那个，不是链接解析后的真实路径）。
    """
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    registered_path = system.config_path_in(root)
    # 只有拿锁时固定下来的路径才不跟随末级链接；不给时按登记表路径读，照旧跟随链接（默认行为不变）。
    pinned = config_path is not None
    if config_path is None:
        config_path = registered_path
    config_relpath = system.config_relpath.as_posix()

    try:
        # 给了锁路径时读的是拿锁时固定下来的路径：不跟随末级符号链接（``pinned=True``），现在是链接就拒绝。
        config = load_app_config_strict(
            config_path, system=system.key, check_system_settings=check_system_settings, pinned=pinned
        )
    except StrictConfigError as exc:
        # 新建要求两处都没有东西：锁记下的路径，和登记表路径（后者上有断开的符号链接等也算有，照旧拒绝）。
        if exc.kind == "missing" and not _path_exists(config_path) and not _path_exists(registered_path):
            return _plan_create(system, root, config_path, config_relpath)
        _show_registered_path(exc, config_path, registered_path)
        return StartupPlan(system=system, config_path=config_path, refusal=_refusal_text(system, exc))

    try:
        _check_red_laser(system, config, config_path)
    except StrictConfigError as exc:
        return StartupPlan(system=system, config_path=config_path, refusal=str(exc))
    return StartupPlan(system=system, config_path=config_path, config=config)


def _check_red_laser(system: SystemInfo, config: AppConfig, path: Path) -> None:
    if config.red_laser_nm != system.red_laser_nm:
        raise StrictConfigError(
            "bad_fields",
            [
                f"red_laser_nm: {system.display_name} 的第四路红光固定为 {system.red_laser_nm} nm，"
                f"但此配置记录为 {config.red_laser_nm} nm。"
                "请使用与本机光路和 DAQ 接线一致的配置。"
            ],
            os.fspath(path),
        )


def apply_startup_plan(
    plan: StartupPlan,
    *,
    check_system_settings: Callable[[dict], list[str]] | None = None,
) -> AppConfig:
    """执行检查给出的文件动作，返回本次启动用的配置。

    不新建时直接返回 ``plan.config``。新建时先确认目标仍不存在（存在就抛 ``FileExistsError``，不覆盖）；
    微流控先严格读取模板（不合格抛 ``StrictConfigError``，不写任何文件），FLM 用代码默认值；原子写到
    目标后再严格读取新文件并返回。
    """
    if plan.refusal is not None:
        raise ValueError(f"启动检查已拒绝，不能继续启动：{plan.refusal}")
    if not plan.needs_create:
        if plan.config is None:
            raise ValueError("启动检查没有给出可用的配置")
        return plan.config

    system = plan.system
    target = plan.config_path
    if _path_exists(target):
        raise FileExistsError(f"配置文件已存在，不覆盖：{target}")
    if plan.create_from_template is not None:
        new_config = load_app_config_strict(
            plan.create_from_template, system=system.key, check_system_settings=check_system_settings
        )
    else:
        new_config = AppConfig(system=system.key, red_laser_nm=system.red_laser_nm)
    _check_red_laser(system, new_config, plan.create_from_template or target)
    save_app_config(new_config, target)
    # 刚写出的是普通文件，读回时是链接（或被换成了别的文件）一定不对：固定路径读取，不跟随链接。
    loaded = load_app_config_strict(
        target, system=system.key, check_system_settings=check_system_settings, pinned=True
    )
    _check_red_laser(system, loaded, target)
    return loaded


def _show_registered_path(exc: StrictConfigError, config_path: Path, registered_path: Path) -> None:
    """把拒绝原因里的路径改成登记表路径：用户知道的是它，不是链接解析后的真实路径（与独立采集 GUI 一致）。

    登记表路径上有东西（例如断开的符号链接）、锁记下的目标却不存在时，严格读取只会说“找不到配置文件：<解析后的
    路径>”；这里换成一句说清两者关系的话。其余原因里若带着固定路径，也换成登记表路径。
    """
    shown = os.fspath(registered_path)
    pinned_text = os.fspath(config_path)
    if exc.kind == "missing" and not _path_exists(config_path):
        exc.reasons = [
            f"登记表路径 {shown} 上有东西（例如断开的符号链接），但它指向的文件不存在；"
            "没有新建配置，请修好这个链接或删掉它之后再启动。"
        ]
    elif pinned_text != shown:
        exc.reasons = [reason.replace(pinned_text, shown) for reason in exc.reasons]
    exc.path = shown


def _plan_create(system: SystemInfo, root: Path, config_path: Path, config_relpath: str) -> StartupPlan:
    """配置文件不存在：问一次是否新建（微流控用模板、FLM 用代码默认值）。"""
    template = system.default_template_path_in(root)
    if template is not None and system.default_template_relpath is not None:
        source = f"模板 {system.default_template_relpath.as_posix()}"
    else:
        source = "代码默认值"
    question = (
        f"没有找到 {system.display_name} 的配置文件 {config_relpath}。\n\n"
        "这台机器原来有设置的话，请选“否”，按 README 的更新步骤运行迁移命令导入原来的设置"
        f"（{_MIGRATION_COMMAND.format(key=system.key)}）；\n"
        f"选“是”则用{source}新建一份。"
    )
    return StartupPlan(
        system=system,
        config_path=config_path,
        create_from_template=template,
        needs_create=True,
        confirmations=(question,),
    )


def _refusal_text(system: SystemInfo, error: StrictConfigError) -> str:
    """把严格读取的拒绝原因拼成给用户看的文字（``str(error)`` 已有标题和逐条原因，再加怎么办）。"""
    head = str(error)
    if error.kind == "too_old":
        return (
            f"{head}\n\n"
            "这是旧版本的配置。先把这份配置和对应的 lastConfiguration.json 复制到仓库外备份，"
            "再按 README 的更新步骤运行迁移命令（先预览，确认后加 --write；目标已存在时再加 --overwrite）：\n"
            f"    {_MIGRATION_COMMAND.format(key=system.key)}"
        )
    if error.kind == "too_new":
        return f"{head}\n\n请先更新代码（git pull）后再启动，不要用旧程序改写这份配置。"
    if error.kind == "link":
        return (
            f"{head}\n\n启动过程中这份配置的路径变成了符号链接。为避免读写到别处，已拒绝启动；"
            "请确认它没有被移动或替换，再重新启动。"
        )
    if error.kind == "system_mismatch":
        return (
            f"{head}\n\n"
            f"这份文件属于另一套系统。如果它确实是这台机器的配置，请把文件里的 \"system\" 改成 \"{system.key}\"；"
            f"否则换回 {system.display_name} 自己的配置（例如从备份恢复）。"
        )
    return f"{head}\n\n请照上面的原因改好这份文件后再启动。"


def _path_exists(path: Path) -> bool:
    """路径上有没有东西（含断开的符号链接）；连文件信息都查不了时按“有”处理，不当作不存在。

    ``plan_startup`` 判断“可以新建”时对锁记下的路径和登记表路径各查一次：链接断开时锁记下的是链接目标
    （不存在），登记表路径本身却是个链接，不能因此当作“没有配置”而新建。
    """
    try:
        return path.exists() or path.is_symlink()
    except OSError:
        return True
