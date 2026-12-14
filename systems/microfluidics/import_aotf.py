"""Preview or install a locked AOTF configuration or measured SIM-Microfluidics calibration."""

from __future__ import annotations

import argparse
import copy
import csv
import json
import os
from pathlib import Path
import sys

from sim_control.aotf import AOTF_WAVELENGTHS, AotfConfig, read_aotf_csv
from sim_control.config_lock import ConfigLockError, acquire_config_lock
from sim_control.config_store import (
    AOTF_CONFIG_VERSION,
    CURRENT_CONFIG_VERSION,
    app_config_to_dict,
    default_config_path,
    load_app_config_strict,
    parse_v25_payload,
    read_pinned_bytes,
    save_app_config,
)
from sim_control.models import AppConfig
from systems.microfluidics.settings_schema import parse_microfluidics_settings


def _check_system_settings(raw: dict) -> list[str]:
    return parse_microfluidics_settings(raw)[1]


def _parse_snapshot(snapshot: bytes) -> AppConfig:
    return parse_v25_payload(
        json.loads(snapshot.decode("utf-8")), system="microfluidics",
        check_system_settings=_check_system_settings,
    )


def _same_file(left: Path, right: Path) -> bool:
    return left.samefile(right)


def _run(args: argparse.Namespace) -> None:
    target = args.config.resolve(strict=True)
    if args.csv is not None and _same_file(args.csv, target):
        raise ValueError("CSV 与目标配置不能是同一个文件")
    snapshot = read_pinned_bytes(target)
    config = _parse_snapshot(snapshot)
    if args.init_locked:
        if config.config_version != CURRENT_CONFIG_VERSION or config.aotf is not None:
            raise ValueError("--init-locked 仅用于从 v25 初始化；不会覆盖现有 v26 标定")
        curves = {}
        aotf = AotfConfig()
    else:
        with args.csv.open("r", encoding="utf-8-sig", newline="") as handle:
            curves = read_aotf_csv(handle)
        aotf = copy.deepcopy(config.aotf) if config.aotf is not None else AotfConfig()
    changed_commissioning = False
    if args.gate_polarities is not None:
        gates = dict(zip(AOTF_WAVELENGTHS, (value == "high" for value in args.gate_polarities), strict=True))
        changed_commissioning |= any(
            previous is not None and previous != gates[nm]
            for nm, previous in aotf.gate_polarities.items()
        )
        aotf.gate_polarities = gates
    if args.blk_off_voltage is not None:
        changed_commissioning |= (
            aotf.blk_off_voltage is not None and aotf.blk_off_voltage != args.blk_off_voltage
        )
        aotf.blk_off_voltage = args.blk_off_voltage
    if changed_commissioning:
        # Earlier curves/presets may describe a different verified hardware setup.
        aotf.curves.clear()
        aotf.live_percent = dict.fromkeys(AOTF_WAVELENGTHS, 0)
        aotf.record_percent = dict.fromkeys(AOTF_WAVELENGTHS, 0)
    aotf.curves.update(curves)
    for nm in curves:
        aotf.live_percent[nm] = 0
        aotf.record_percent[nm] = 0
    config.aotf = aotf
    config.config_version = AOTF_CONFIG_VERSION
    payload = app_config_to_dict(config)
    parse_v25_payload(payload, system="microfluidics", check_system_settings=_check_system_settings)

    print(f"目标：{target}（AOTF v26，AO0 → BLK，0–5 V）")
    if args.init_locked:
        print("仅初始化真机锁光的 v26；不填入未经验证的关光电压或门控极性。")
    if changed_commissioning:
        print("门控或关光电压发生变化，仅保留本次导入的曲线，旧功率预设清零。")
    for index, nm in enumerate(AOTF_WAVELENGTHS, start=1):
        gate = aotf.gate_polarities.get(nm)
        gate_text = "未验证" if gate is None else ("高有效" if gate else "低有效")
        curve = aotf.curves.get(nm)
        state = "配置已具备启用条件" if aotf.available(nm, simulation=False) else "真机出光锁定"
        measured = (
            f"{len(curve.points)} 点，实测安全上限 {curve.points[-1][1]:g} mW"
            if curve is not None else "无有效曲线"
        )
        print(f"DIO{index + 8} → CH{index}：{nm} nm，{gate_text}，{measured}，{state}")
    print("BLK 关光电压：" + ("未验证" if aotf.blk_off_voltage is None else f"{aotf.blk_off_voltage:g} V"))
    if not args.write:
        print("仅预览；未写入任何文件。核对后加 --write（先退出 SIM）。")
        return

    with acquire_config_lock(args.config) as lock:
        if os.path.normcase(os.fspath(lock.path)) != os.path.normcase(os.fspath(target)):
            raise ValueError("目标路径已变更，拒绝写入")
        if ((args.csv is not None and _same_file(args.csv, lock.path))
                or read_pinned_bytes(lock.path) != snapshot):
            raise ValueError("目标文件已变更，拒绝覆盖；请重新预览")
        save_app_config(config, lock.path)
        loaded = load_app_config_strict(
            lock.path, system="microfluidics", check_system_settings=_check_system_settings, pinned=True,
        )
        if app_config_to_dict(loaded) != payload:
            raise ValueError("配置写入后读回内容不一致；请勿启用真机，先检查配置")
        print("已原子写入配置并严格读回核对；本命令没有访问硬件。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=(
            "CSV 列：wavelength_nm,ao0_voltage_v,first_order_power_mw；"
            "每个波长只填写经实测确认安全、包含零点的单调区段，以最高实测安全功率作为 100%。"
        ),
    )
    operation = parser.add_mutually_exclusive_group(required=True)
    operation.add_argument("--csv", type=Path, help="一级光功率计测量 CSV")
    operation.add_argument("--init-locked", action="store_true",
                           help="从 v25 初始化全波长锁光并清零预设的 v26，不推测门控极性或 BLK 电压")
    parser.add_argument("--config", type=Path, default=default_config_path(), help="现有微流控本机配置")
    parser.add_argument("--gate-polarities", nargs=4, choices=("high", "low"),
                        help="仅现场确认通道、波长与极性后填写，顺序是 CH1–4（405/488/561/638 nm）")
    parser.add_argument("--blk-off-voltage", type=float, help="仅填写现场确认的 BLK 关光电压，0–5 V")
    parser.add_argument("--write", action="store_true", help="按现有配置锁和原子写入保存（默认仅预览）")
    args = parser.parse_args(argv)
    if args.init_locked and (args.gate_polarities is not None or args.blk_off_voltage is not None):
        parser.error("--init-locked 不能与 --gate-polarities 或 --blk-off-voltage 一起使用")
    try:
        _run(args)
    except (OSError, ValueError, csv.Error, ConfigLockError) as exc:
        print(f"AOTF 导入失败：{exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
