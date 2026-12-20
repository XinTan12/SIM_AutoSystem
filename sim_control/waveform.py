"""NI USB-6423 SIM9 同步 TTL 波形生成。

作用：
    本文件实现 SIM9 采集的"软件级 DAQ 时序设计"：
        1. 解析配置里的 ``DevX/port0/lineN`` 文本线名为结构化 ``(device, port, line_index)``。
        2. 校验 8 个 DAQ 角色之间没有线号冲突、都在 port0、都在同一设备、line_index 在 0..15 范围。
        3. 按相机曝光、SLM enable / trigger / finish、激光 TTL 和帧间隔生成一段
           ``packed_port_values``（``uint32`` 端口字节级波形），让
           ``NIDaqAdapter.play_waveform()`` 直接写到 USB-6423 port0。
    波形 builder **只生成数据计划，不直接持有 NI 任务**，因此可以在主线程或测试里调
    用而不引起硬件副作用。

协作关系：
    上游：``controller.py`` / ``acquisition_core.py`` / ``adapters.py``
          （触发波形构建与播放）、``tests/test_waveform.py``。
    下游：``models.DAQ_ROLE_ORDER``、``models.DaqLineConfig``、
          ``models.LASER_ROLE_MAP``、``models.TimingConfig``。

关键概念：
    - ``LINE_PATTERN``：解析 ``"Dev1/port0/line5"`` 为正则命名捕获。
    - ``role_matrix``：诊断模式下生成的"每个 role 一个 uint8 数组"，便于打印/可视化。
    - ``packed_port_values``：实际写到 NI port0 的 ``uint32`` 波形（位 N=1 表示
      line N 在该采样点为高）。
    - 一次 SIM9 采集波形结构：
        ``guard | (settle + exposure + gap) × 9 | guard``
      每帧先拉高 ``slm_trigger``，等待图案稳定后同步拉高 ``camera_trigger`` 与
      当前激光线。曝光终点同步拉低两路并拉高 ``slm_finish``。

维护要点：
    - 校验函数中的所有异常都用 ``ValueError`` 抛出，调用方在 GUI 里把它转成可读的对话框。
    - 修改任一时序参数前请同步更新 ``summary.py`` 的总时长估算公式，否则界面预估会失真。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction
import math
import re
from typing import Any

import numpy as np

from .models import (
    DAQ_ROLE_ORDER,
    DaqLineConfig,
    LASER_ROLE_MAP,
    R11_HARDWARE_ACTIVATION_MAX_US,
    TimingConfig,
)


# 正则解析 ``Dev1/port0/line5`` 形式的 NI 线名；命名组让调用方按名取值。
LINE_PATTERN = re.compile(r"^(?P<device>[^/]+)/port(?P<port>\d+)/line(?P<line>\d+)$")

# FDD Lit Pair 时序报告的 illumStart 约为 270 µs，预留图案稳定余量。
SLM_TRIGGER_TO_EXPOSURE_DELAY_US = 300


def slm_trigger_to_exposure_delay_samples(sample_rate_hz: int) -> int:
    """将图案稳定等待时间向上取整到 DAQ 采样点。"""
    return math.ceil(SLM_TRIGGER_TO_EXPOSURE_DELAY_US * sample_rate_hz / 1_000_000)


@dataclass
class WaveformPlan:
    """``NIDaqWaveformBuilder.build()`` 的返回结构。

    职责：
        - ``packed_port_values``：写到 NI port0 的 ``uint32`` 波形数组（位 N = line N）。
        - ``role_matrix``：仅诊断模式下生成的逐角色 uint8 数组，便于绘图/测试断言。
        - ``sample_rate_hz``/``sample_count``/``duration_s``：播放时使用的核心元数据。
        - ``metadata``：帧起止 sample index、激光角色、各时序换算结果。
        - ``warnings``：构建期检测到但未致命的隐患（脉冲被截断、曝光太短等）。

    维护要点：
        ``role_matrix`` 在 ``include_role_matrix=False`` 时为空 dict，避免为
        生产路径占用 ``sample_count × 8 × uint8`` 的内存。
    """
    line_order: list[str]
    packed_port_values: np.ndarray
    role_matrix: dict[str, np.ndarray]
    sample_rate_hz: int
    sample_count: int
    duration_s: float
    metadata: dict[str, Any]
    warnings: list[str]


def build_formal_sim9_waveform(
    builder, *, daq_config, timing, laser_wavelength_nm, exposure_us,
    lit_pair=None, running_order_name="", running_order_index=None, repertoire_name="",
    group_count=1, slm_wrap_guard_us=None,
):
    """Apply a local, identity-matched R11 FINISH-loop floor to the camera gap."""
    if type(group_count) is not int or not 1 <= group_count <= 10:
        raise ValueError("Invalid continuous SIM9 group count.")
    if group_count > 1 and (type(slm_wrap_guard_us) is not int or slm_wrap_guard_us <= 0):
        raise ValueError("Continuous SIM9 requires an explicit SLM wrap guard.")
    model = None
    base_gap_us = int(timing.inter_frame_gap_us)
    rate = int(timing.sample_rate_hz)
    if (lit_pair is not None and lit_pair.running_order_name == running_order_name
            and rate > 0 and exposure_us > 0):
        sample_us = Fraction(1_000_000, rate)
        finish_sample = slm_trigger_to_exposure_delay_samples(rate) + NIDaqWaveformBuilder._us_to_samples(
            exposure_us, rate,
        )
        # An engineering allowance of one existing command-pulse width.
        # Not an R11 rearm specification. Allow FINISH recognition near the
        # cycle boundary, and leave the same space after the modeled endpoint.
        margin_samples = NIDaqWaveformBuilder._us_to_samples(timing.edge_pulse_us, rate)
        finish_us = finish_sample * sample_us
        margin_us = margin_samples * sample_us
        period, wait = Fraction(lit_pair.loop_period_us), Fraction(lit_pair.preloop_us)

        def iteration_end(finish_at):
            # Strictly after FINISH; equality cannot safely assume that
            # an asynchronous FINISH was recognized in the ending iteration.
            passes = (finish_at - wait) // period + 1
            return wait + max(1, passes) * period

        nominal_ready_us = iteration_end(finish_us)
        modeled_trigger_us = iteration_end(finish_us + margin_us) + margin_us
        floor_samples = max(0, math.ceil(modeled_trigger_us / sample_us) - finish_sample)
        base_gap_samples = NIDaqWaveformBuilder._us_to_samples(base_gap_us, rate)
        if floor_samples > base_gap_samples:
            # The existing builder accepts whole microseconds and rounds
            # upward to samples. Keep the integer conversion conservative.
            gap_us = math.ceil(floor_samples * sample_us)
            timing = replace(timing, inter_frame_gap_us=max(base_gap_us, gap_us))
        model = {
            "source": lit_pair.source,
            "repertoire_name": lit_pair.repertoire_name,
            "running_order_name": running_order_name,
            "preloop_us": float(wait),
            "loop_period_us": float(period),
            "nominal_ready_us_after_trigger": float(nominal_ready_us),
            "modeled_min_next_trigger_us": float(modeled_trigger_us),
            "engineering_margin_us": float(margin_us),
            "required_finish_to_trigger_samples": floor_samples,
            "slm_floor_applied": floor_samples > base_gap_samples,
            "camera_based_gap_samples": base_gap_samples,
            "hardware_verified": False,
        }
    elif running_order_name:
        model = {"source": "unavailable", "running_order_name": running_order_name,
                 "slm_floor_applied": False, "hardware_verified": False}

    if model is not None:
        if type(running_order_index) is int:
            model["running_order_index"] = running_order_index
        if repertoire_name and "repertoire_name" not in model:
            model["repertoire_name"] = repertoire_name

    continuous = {}
    if group_count > 1:
        # One uniform period must be safe even at the last-to-first RO transition.
        timing = replace(timing, inter_frame_gap_us=max(
            timing.inter_frame_gap_us, timing.edge_pulse_us, slm_wrap_guard_us,
        ))
        continuous = {"continuous_group_count": group_count}
    plan = builder.build(
        daq_config=daq_config, timing=timing, laser_wavelength_nm=laser_wavelength_nm,
        exposure_us=exposure_us, frame_count=9 * group_count, include_role_matrix=False,
        **continuous,
    )
    if continuous:
        plan.metadata["slm_wrap_guard_us"] = slm_wrap_guard_us
    if model is not None:
        metadata = getattr(plan, "metadata", None)
        selected_gap = metadata.get("inter_frame_gap_samples") if isinstance(metadata, dict) else None
        if model["source"] != "unavailable" and (
                selected_gap is None or selected_gap < model["required_finish_to_trigger_samples"]):
            raise ValueError("The generated waveform does not meet the modeled SLM recovery interval.")
        if isinstance(metadata, dict):
            model["selected_finish_to_trigger_samples"] = int(selected_gap) if selected_gap is not None else None
            metadata["slm_lit_pair_timing"] = model
        if model["slm_floor_applied"]:
            gap_ms = model["selected_finish_to_trigger_samples"] * 1000 / plan.sample_rate_hz
            plan.warnings.append(f"已按匹配 RO 的 SLM 源码时序将帧间低电平延长到 {gap_ms:.3f} ms（非板卡实测）。")
        elif model["source"] == "unavailable" and hasattr(plan, "warnings"):
            plan.warnings.append("未匹配此 SLM Running Order 的循环时序；帧间隔仅按相机与现有设置，未验证 SLM 就绪。")
    return plan


def parse_line_name(line_name: str) -> tuple[str, int, int]:
    """把 ``"Dev1/port0/line5"`` 文本解析为 ``(device, port, line_index)``。

    抛出：
        ``ValueError``：当输入不符合正则模式（缺少 port、缺少 line 或格式不对）。
    """
    # 1) 用预编译正则匹配；不匹配立即抛错避免无声继续。
    match = LINE_PATTERN.match(line_name)
    if not match:
        raise ValueError(f"Invalid NI line name: {line_name}")
    # 2) 命名组拆解；device 保留字符串，port/line 强转为 int 便于后续位运算。
    return match.group("device"), int(match.group("port")), int(match.group("line"))


def validate_daq_line_config(config: DaqLineConfig) -> None:
    """集中校验 DAQ 8 角色配置：同设备、同 port0、line 不重叠、line 在 0..15。

    抛出：
        ``ValueError``：校验未通过时立即抛出，错误消息可直接展示给用户。
    """
    # 1) 累计扫描得到的设备名、port、已用 line 集合，便于后续断言。
    devices = set()
    ports = set()
    seen_lines = set()
    # 2) 遍历 8 个角色，逐条解析并校验：line 索引必须 0..15、不能重复出现。
    for role in DAQ_ROLE_ORDER:
        line_name = getattr(config, role)
        device, port, line_index = parse_line_name(line_name)
        devices.add(device)
        ports.add(port)
        if line_name in seen_lines:
            raise ValueError(f"DAQ line reused: {line_name}")
        seen_lines.add(line_name)
        if not 0 <= line_index <= 15:
            raise ValueError(f"Line index must be between 0 and 15: {line_name}")
    # 3) 所有 8 条线必须落到同一个 USB-6423 设备上。
    if len(devices) != 1:
        raise ValueError("All DAQ lines must belong to the same device.")
    # 4) 项目固定使用 port0；其它端口需要 NI 任务额外通道，违反约定立即拦截。
    if ports != {0}:
        raise ValueError("All DAQ lines must belong to port0.")
    # 5) 配置中的设备名必须与解析出的设备一致，避免拼写错误造成日后调试痛苦。
    if config.device_name not in devices:
        raise ValueError("DAQ device_name does not match selected lines.")


# 波形 builder 只生成数据计划，不直接操作 NI 任务；真实播放在 NIDaqAdapter。
class NIDaqWaveformBuilder:
    """根据 SIM9 时序和线位配置生成 USB-6423 可播放的 ``port0`` 数字波形。

    职责：
        - 校验输入（线位/波长/采样率/曝光）。
        - 把微秒级时序参数折算成采样点数。
        - SLM trigger 后等待图案稳定，再同步打开相机和激光，曝光结束时发 SLM finish。
        - 返回 ``WaveformPlan`` 给真实/仿真 DAQ adapter 播放。

    协作：
        被 ``controller.py`` 与 ``acquisition_core.run_single_acquisition`` 直接
        调用；测试中由 ``tests/test_waveform.py`` 全面覆盖。
    """
    def build(
        self,
        daq_config: DaqLineConfig,
        timing: TimingConfig,
        laser_wavelength_nm: int,
        exposure_us: int,
        frame_count: int = 9,
        include_role_matrix: bool = True,
        *,
        continuous_group_count: int = 1,
    ) -> WaveformPlan:
        """生成一轮 SIM9 采集的 packed port 波形和诊断元数据。

        参数：
            daq_config: DAQ 线位配置，必须先经 ``validate_daq_line_config`` 通过。
            timing: 采样率、脉冲宽度、帧间隔、保护时间。
            laser_wavelength_nm: 必须在 ``LASER_ROLE_MAP`` 中，否则抛 ValueError。
                第四路红光可为 638 或 647（各机器红光身份不同），两者都映射到中性的
                ``laser_red_line``（line 12）；其余三档固定为 405/488/561。
            exposure_us: 单帧曝光，必须为正。
            frame_count: 默认 9，SIM9 项目固定值。
            include_role_matrix: True 时额外生成每条 line 的 uint8 数组，方便测试和诊断；
                生产路径设 False 以省内存。

        抛出：
            ``ValueError``：DAQ 校验、波长不支持、参数为非正、曝光折算样本为 0。
        """
        # 1) 校验 DAQ 线位、波长、frame_count、曝光、采样率四类输入；任意失败即报错。
        validate_daq_line_config(daq_config)
        if laser_wavelength_nm not in LASER_ROLE_MAP:
            raise ValueError(f"Unsupported laser wavelength: {laser_wavelength_nm}")
        if frame_count <= 0:
            raise ValueError("frame_count must be positive.")
        if exposure_us <= 0:
            raise ValueError("exposure_us must be positive.")
        if timing.sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be positive.")

        # 2) 将波形时长折算成采样点数。
        edge_pulse_samples = self._us_to_samples(timing.edge_pulse_us, timing.sample_rate_hz)
        gap_samples = self._us_to_samples(timing.inter_frame_gap_us, timing.sample_rate_hz)
        exposure_samples = self._us_to_samples(exposure_us, timing.sample_rate_hz)
        guard_samples = self._us_to_samples(timing.slm_enable_guard_us, timing.sample_rate_hz)
        delay_samples = slm_trigger_to_exposure_delay_samples(timing.sample_rate_hz)
        if continuous_group_count > 1:
            # Unlike a requested exposure, a minimum wait/pulse may never
            # round down to less than its certified duration.
            def ceil_samples(us):
                return -(-(us * timing.sample_rate_hz) // 1_000_000)

            edge_pulse_samples = ceil_samples(timing.edge_pulse_us)
            guard_samples = ceil_samples(timing.slm_enable_guard_us)
            gap_samples = max(ceil_samples(timing.inter_frame_gap_us), edge_pulse_samples)
        warnings: list[str] = []

        # 3) 曝光折算后必须 >0；过短样本（<10）发警告但仍继续，让真机给出最终判断。
        if exposure_samples <= 0:
            raise ValueError("Exposure converts to zero samples. Increase exposure or sample rate.")
        if exposure_samples < 10:
            warnings.append(
                f"exposure_us={exposure_us} converts to only {exposure_samples} samples at {timing.sample_rate_hz} Hz."
            )
        # 4) 帧间隔小于 1 ms 是保守阈值，提醒用户检查相机读出余量。
        if timing.inter_frame_gap_us < 1000:
            warnings.append(
                f"inter_frame_gap_us={timing.inter_frame_gap_us} is below the conservative 1000 us readout margin."
            )
        # 4b) guard 不超过 R11 tHWAT 上限（500 µs，PD0011CA Table 7-1）时，
        #     [HWA h] RO 可能尚未激活完成，首个 slm_trigger 会被丢弃。
        if timing.slm_enable_guard_us <= R11_HARDWARE_ACTIVATION_MAX_US:
            warnings.append(
                f"slm_enable_guard_us={timing.slm_enable_guard_us} is at or below the R11 hardware "
                f"activation worst case ({R11_HARDWARE_ACTIVATION_MAX_US} us tHWAT); the first SLM "
                "trigger may be lost before the running order becomes active."
            )

        # 保留 FINISH 到下一 SLM trigger 的完整 gap，额外等待图案稳定后再曝光。
        per_frame_span = delay_samples + exposure_samples + gap_samples
        sample_count = (guard_samples * 2) + (frame_count * per_frame_span)
        if type(continuous_group_count) is not int or not 1 <= continuous_group_count <= 10:
            raise ValueError("Invalid continuous SIM9 group count.")
        dark_padding = int(continuous_group_count > 1)
        if dark_padding:
            if frame_count != 9 * continuous_group_count:
                raise ValueError("Continuous SIM9 requires nine frames per group.")
            if (timing.slm_enable_guard_us <= R11_HARDWARE_ACTIVATION_MAX_US
                    or edge_pulse_samples <= 0 or gap_samples < edge_pulse_samples
                    or edge_pulse_samples >= delay_samples + exposure_samples):
                raise ValueError("Continuous SIM9 requires complete SLM activation and FINISH guards.")
            # Extra samples ensure explicitly dark output at both endpoints,
            # without shortening the activation or trailing SLM guard.
            sample_count += 2
            bytes_per_sample = 4 + len(DAQ_ROLE_ORDER) * int(include_role_matrix)
            if (timing.sample_rate_hz > 100_000_000 or sample_count > 100_000_000
                    or sample_count * bytes_per_sample > 512 * 1024 * 1024):
                raise ValueError("Continuous SIM9 waveform exceeds the NI sample or memory budget.")
        # 6) ``role_matrix`` 仅在诊断模式下分配；生产路径直接累加到 packed 数组。
        matrix = (
            {role: np.zeros(sample_count, dtype=np.uint8) for role in DAQ_ROLE_ORDER}
            if include_role_matrix
            else {}
        )
        # 7) packed 数组：每个 sample 用 uint32 表达 port0 所有 16 line 状态，初始全 0。
        packed = np.zeros(sample_count, dtype=np.uint32)
        # 8) 把每个 role 对应的"位掩码"提前算好（``1 << line_index``），减少循环内重复解析。
        line_bits = {
            role: np.uint32(1 << parse_line_name(getattr(daq_config, role))[2])
            for role in DAQ_ROLE_ORDER
        }

        # 9) 选择当前波长对应的激光 role；SLM enable 在整段波形里都保持高电平。
        #    红光 638/647 都经 LASER_ROLE_MAP 落到中性 ``laser_red_line``（line 12）。
        active_laser_role = LASER_ROLE_MAP[laser_wavelength_nm]
        enable = slice(dark_padding, sample_count - dark_padding)
        if include_role_matrix:
            matrix["slm_enable_line"][enable] = 1
        else:
            packed[enable] |= line_bits["slm_enable_line"]

        # 10) 记录 SLM trigger 与相机曝光的采样点，便于对照硬件时序。
        slm_trigger_starts = []
        frame_starts = []
        frame_ends = []

        # 11) 主循环：对每一帧分别填充曝光段（cam+laser）与 trigger/finish 单脉冲。
        for frame_index in range(frame_count):
            trigger_start = dark_padding + guard_samples + (frame_index * per_frame_span)
            frame_start = trigger_start + delay_samples
            frame_end = frame_start + exposure_samples
            slm_trigger_starts.append(trigger_start)
            frame_starts.append(frame_start)
            frame_ends.append(frame_end)

            # 11a) 曝光窗口内同时拉高 camera trigger 与当前激光线。
            if include_role_matrix:
                matrix["camera_trigger_line"][frame_start:frame_end] = 1
                matrix[active_laser_role][frame_start:frame_end] = 1
            else:
                packed[frame_start:frame_end] |= (
                    line_bits["camera_trigger_line"] | line_bits[active_laser_role]
                )

            # 11b) SLM trigger / finish 单脉冲；``min`` 防止脉冲超过 sample_count 边界。
            trigger_end = min(trigger_start + edge_pulse_samples, sample_count)
            finish_end = min(frame_end + edge_pulse_samples, sample_count)
            # 11c) 当 finish 脉冲长度超过帧间间隔，下一帧的 trigger 会和上一帧 finish 重叠 → 警告。
            if frame_index < frame_count - 1 and edge_pulse_samples > gap_samples:
                warnings.append(
                    "slm_finish pulse extends beyond the inter-frame gap before the next frame."
                )
            # 11d) 末帧 finish 脉冲若超过总样本数会被截断 → 警告，便于排查时序异常。
            if frame_end + edge_pulse_samples > sample_count:
                warnings.append("slm_finish pulse is clipped at the end of the waveform.")
            # 11e) 把 trigger / finish 高电平写入对应数组（诊断或生产路径分别处理）。
            if include_role_matrix:
                matrix["slm_trigger_line"][trigger_start:trigger_end] = 1
                matrix["slm_finish_line"][frame_end:finish_end] = 1
            else:
                packed[trigger_start:trigger_end] |= line_bits["slm_trigger_line"]
                packed[frame_end:finish_end] |= line_bits["slm_finish_line"]

        # 12) 诊断模式下用 role_matrix 重新打包 packed 数组，保证两路语义一致。
        if include_role_matrix:
            packed = self._pack_port_values(daq_config, matrix, sample_count)
        # 13) 计算播放总时长（秒）并把构建期上下文打包到 metadata。
        duration_s = sample_count / float(timing.sample_rate_hz)
        metadata = {
            "frame_count": frame_count,
            "exposure_us": exposure_us,
            "sample_rate_hz": timing.sample_rate_hz,
            "edge_pulse_samples": edge_pulse_samples,
            "inter_frame_gap_samples": gap_samples,
            "slm_enable_guard_samples": guard_samples,
            "slm_trigger_start_samples": slm_trigger_starts,
            "slm_trigger_to_exposure_delay_samples": delay_samples,
            "frame_start_samples": frame_starts,
            "frame_end_samples": frame_ends,
            "active_laser_role": active_laser_role,
        }
        if dark_padding:
            metadata.update(
                continuous_group_count=continuous_group_count,
                frames_per_group=9,
                uniform_trigger_period_samples=per_frame_span,
            )
        # 14) 警告列表去重 + 排序，使后续 ``on_status("waveform_warning", ...)`` 顺序稳定。
        return WaveformPlan(
            line_order=list(DAQ_ROLE_ORDER),
            packed_port_values=packed,
            role_matrix=matrix,
            sample_rate_hz=timing.sample_rate_hz,
            sample_count=sample_count,
            duration_s=duration_s,
            metadata=metadata,
            warnings=sorted(set(warnings)),
        )

    def build_z_scan(
        self,
        daq_config: DaqLineConfig,
        timing: TimingConfig,
        exposure_us: int,
        laser_wavelength_nm: int = 488,
        include_role_matrix: bool = True,
    ) -> WaveformPlan:
        """Generate the single-frame z-scan TTL waveform.

        ``slm_enable`` leads the SLM trigger by the activation guard. The camera
        and laser share a full exposure window after the pattern settling delay.
        The fixed three-phase RO runs once with ``slm_finish`` low.
        """
        validate_daq_line_config(daq_config)
        if exposure_us <= 0:
            raise ValueError("exposure_us must be positive.")
        if timing.sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be positive.")
        laser_wavelength_nm = int(laser_wavelength_nm)
        if laser_wavelength_nm not in LASER_ROLE_MAP:
            raise ValueError(f"Unsupported laser wavelength: {laser_wavelength_nm} nm.")

        edge_pulse_samples = self._us_to_samples(timing.edge_pulse_us, timing.sample_rate_hz)
        exposure_samples = self._us_to_samples(exposure_us, timing.sample_rate_hz)
        guard_samples = self._us_to_samples(timing.slm_enable_guard_us, timing.sample_rate_hz)
        delay_samples = slm_trigger_to_exposure_delay_samples(timing.sample_rate_hz)
        trigger_start = guard_samples
        frame_start = trigger_start + delay_samples
        frame_end = frame_start + exposure_samples
        sample_count = frame_end + guard_samples
        trigger_end = min(trigger_start + edge_pulse_samples, sample_count)
        warnings: list[str] = []
        if exposure_samples < edge_pulse_samples:
            warnings.append("z-scan exposure is shorter than the trigger pulse width.")
        # guard 不超过 R11 tHWAT 上限（500 µs）时，z-scan 单帧 trigger 同样可能在
        # RO 硬件激活完成前被丢弃；与 ``build()`` 的告警保持一致措辞。
        if timing.slm_enable_guard_us <= R11_HARDWARE_ACTIVATION_MAX_US:
            warnings.append(
                f"slm_enable_guard_us={timing.slm_enable_guard_us} is at or below the R11 hardware "
                f"activation worst case ({R11_HARDWARE_ACTIVATION_MAX_US} us tHWAT); the first SLM "
                "trigger may be lost before the running order becomes active."
            )

        matrix = (
            {role: np.zeros(sample_count, dtype=np.uint8) for role in DAQ_ROLE_ORDER}
            if include_role_matrix
            else {}
        )
        packed = np.zeros(sample_count, dtype=np.uint32)
        line_bits = {
            role: np.uint32(1 << parse_line_name(getattr(daq_config, role))[2])
            for role in DAQ_ROLE_ORDER
        }
        active_laser_role = LASER_ROLE_MAP[laser_wavelength_nm]

        if include_role_matrix:
            matrix["slm_enable_line"][:frame_end] = 1
            matrix["slm_trigger_line"][trigger_start:trigger_end] = 1
            matrix["camera_trigger_line"][frame_start:frame_end] = 1
            matrix[active_laser_role][frame_start:frame_end] = 1
            packed = self._pack_port_values(daq_config, matrix, sample_count)
        else:
            packed[:frame_end] |= line_bits["slm_enable_line"]
            packed[trigger_start:trigger_end] |= line_bits["slm_trigger_line"]
            packed[frame_start:frame_end] |= line_bits["camera_trigger_line"] | line_bits[active_laser_role]

        duration_s = sample_count / float(timing.sample_rate_hz)
        metadata = {
            "z_scan": True,
            "frame_count": 1,
            "exposure_us": exposure_us,
            "sample_rate_hz": timing.sample_rate_hz,
            "edge_pulse_samples": edge_pulse_samples,
            "slm_enable_guard_samples": guard_samples,
            "slm_trigger_start_samples": [trigger_start],
            "slm_trigger_to_exposure_delay_samples": delay_samples,
            "frame_start_samples": [frame_start],
            "frame_end_samples": [frame_end],
            "laser_wavelength_nm": laser_wavelength_nm,
            "active_laser_role": active_laser_role,
        }
        return WaveformPlan(
            line_order=list(DAQ_ROLE_ORDER),
            packed_port_values=packed,
            role_matrix=matrix,
            sample_rate_hz=timing.sample_rate_hz,
            sample_count=sample_count,
            duration_s=duration_s,
            metadata=metadata,
            warnings=sorted(set(warnings)),
        )

    def build_widefield(
        self,
        daq_config: DaqLineConfig,
        timing: TimingConfig,
        exposure_us: int,
        laser_wavelength_nm: int,
        include_role_matrix: bool = True,
    ) -> WaveformPlan:
        """Generate one camera/laser exposure pulse while every SLM TTL stays low."""
        validate_daq_line_config(daq_config)
        if exposure_us <= 0:
            raise ValueError("exposure_us must be positive.")
        if timing.sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be positive.")
        active_laser_role = LASER_ROLE_MAP.get(laser_wavelength_nm)
        if active_laser_role is None:
            raise ValueError(f"Unsupported laser wavelength: {laser_wavelength_nm} nm.")

        exposure_samples = self._us_to_samples(exposure_us, timing.sample_rate_hz)
        frame_start = 1
        frame_end = frame_start + exposure_samples
        sample_count = frame_end + 1
        active_roles = ("camera_trigger_line", active_laser_role)
        matrix = {}
        if include_role_matrix:
            matrix = {role: np.zeros(sample_count, dtype=np.uint8) for role in DAQ_ROLE_ORDER}
            for role in active_roles:
                matrix[role][frame_start:frame_end] = 1

        packed = np.zeros(sample_count, dtype=np.uint32)
        for role in active_roles:
            line = parse_line_name(getattr(daq_config, role))[2]
            packed[frame_start:frame_end] |= np.uint32(1 << line)
        return WaveformPlan(
            line_order=list(DAQ_ROLE_ORDER),
            packed_port_values=packed,
            role_matrix=matrix,
            sample_rate_hz=timing.sample_rate_hz,
            sample_count=sample_count,
            duration_s=sample_count / timing.sample_rate_hz,
            metadata={
                "widefield": True,
                "frame_count": 1,
                "exposure_us": exposure_us,
                "sample_rate_hz": timing.sample_rate_hz,
                "frame_start_samples": [frame_start],
                "frame_end_samples": [frame_end],
                "laser_wavelength_nm": laser_wavelength_nm,
                "active_laser_role": active_laser_role,
            },
            warnings=[],
        )

    @staticmethod
    def _us_to_samples(microseconds: int, sample_rate_hz: int) -> int:
        """把微秒时长换算成 DAQ 采样点数，并保证非零脉冲至少占一个点。

        与 ``summary.py`` 的同名换算函数必须保持一致，否则界面预估总时长会失真。
        """
        # ``math.ceil`` 保证亚采样的时长仍能产生 ≥1 个样本点。
        return max(1, int(math.ceil((microseconds / 1_000_000.0) * sample_rate_hz)))

    @staticmethod
    def _pack_port_values(
        daq_config: DaqLineConfig,
        matrix: dict[str, np.ndarray],
        sample_count: int,
    ) -> np.ndarray:
        """把每个时间片的 role 高低电平打包成 USB-6423 port0 的 uint32 值。"""
        # 1) 初始化 uint32 数组：每个 sample 一位代表一条 line 的电平。
        packed = np.zeros(sample_count, dtype=np.uint32)
        # 2) 依次把每个 role 的高电平段 OR 到对应 bit 位上。
        for role in DAQ_ROLE_ORDER:
            _, _, line_index = parse_line_name(getattr(daq_config, role))
            packed[matrix[role] != 0] |= np.uint32(1 << line_index)
        return packed
