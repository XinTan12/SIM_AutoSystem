"""无真实硬件时使用的仿真 adapter 三件套。

作用：
    本文件实现与真实 ``adapters.py`` 完全相同接口的仿真版本：
        - ``SimulatedCameraAdapter``：生成可重复的 ``uint16`` 9 帧 stack 与预览帧。
        - ``SimulatedSlmAdapter``：列出虚构的 Running Order，并支持普通
          pattern 编程，让正式 SIM 采集流程在无 R11 硬件时仍可端到端跑通。
        - ``SimulatedDaqAdapter``：记录 ``play_waveform`` / ``pulse_line``
          调用，但不向真实 USB-6423 输出。
    所有方法签名与 ``protocols.py`` 中的 Protocol 一致；调用方注入哪个版本
    取决于 ``BackendConfig.simulation_mode``。

协作关系：
    上游：``controller.SimAcquisitionController._create_adapters`` 在
          ``backend.simulation_mode=True`` 时构造这三个类。
    下游：``models``、``waveform.parse_line_name``、``waveform.WaveformPlan``。
    相关：``tests/`` 中绝大多数测试都使用本文件的仿真 adapter。

关键概念：
    - ``np.random.default_rng(12345)``：固定随机数种子保证 ``_generate_frame``
      在同一进程内可重复（便于 visual diff 与回归测试）。
    - ``SIMULATED_RUNNING_ORDERS``：覆盖默认机器（638）4 波长 × 3 曝光 ×
      {normal, _ang0} 的 24 个正式名字（注意 ``638/1.75/2d/1ms`` 这类），再追加
      z-scan、immediate 找样品 RO，并在列表最末尾追加 647 红光机器的 6 个正式 RO
      （3 曝光 × {normal, _ang0}）和 405/561/647 共 12 个多波长 z-scan RO；新增块只追加，
      使原有正式/z-scan/immediate 索引保持不变。
      它们的命名格式与真实 R11 repertoire 保持一致，因此
      ``adapters.find_best_running_order`` 在仿真路径下也能正常工作。

维护要点：
    - 仿真生成的帧 dtype 必须保持 ``uint16``，否则 ``acquisition_core``
      校验会失败。
    - ``SimulatedDaqAdapter.play_waveform`` 故意短暂阻塞（最多 100 ms），
      模拟真实 DAQ 播放期间 GUI 不可立即返回的体验，便于 stop_event 测试。
"""

from __future__ import annotations

import time
from copy import deepcopy
from dataclasses import asdict
from threading import Event
from typing import Any

import numpy as np

from .camera_timing import calculate_camera_trigger_gap
from .errors import HardwareError
from .models import CameraConfig, LedPowerConfig, PatternPreparationResult, normalize_mask_radius_mm
from .waveform import WaveformPlan, parse_line_name


# 仿真用 Running Order 名称：覆盖第四路红光默认机器（638）的 4 波长 × 3 曝光 ×
# {normal, _ang0}，再追加 z-scan、immediate 找样品，以及 647 红光机器的正式 RO 块。
# 405/561/647 的 z-scan 块在所有旧块之后追加。
# 顺序刻意先按波长聚类，再按曝光、再按 angle，便于在 GUI 下拉中分组浏览。
#
# 索引契约（务必遵守）：正式 SIM 段占 0..23、z-scan 段占 24..27、immediate 段从
# index 28 起。``tests/microfluidics/test_immediate_live.py`` 与 ``tests/test_simulation_mode.py``
# 对 immediate 段起始 index 28 和各 RO 绝对位置有硬断言；647 红光机器的正式 RO 块
# **必须追加到整个列表的最末尾（immediate 段之后）**，绝不能插在 immediate 段之前，
# 否则会整体平移 immediate RO 的索引、破坏 0..27 与 28.. 的既有断言。
SIMULATED_RUNNING_ORDERS = [
    f"{wavelength}_1.75_2d_{exposure}{suffix}"
    for wavelength in (405, 488, 561, 638)
    for exposure in ("10ms", "1ms", "50ms")
    for suffix in ("", "_ang0")
] + [
    f"488_1.75_2d_zscan3p_{preset}ms"
    for preset in (5, 8, 14, 20)
] + [
    # immediate 段保持 488 既有 f1..f9/3dir 顺序，再追加新增波长块；0..27 索引不变。
    name
    for wavelength in (488, 405, 561, 647)
    for name in [
        *(f"{wavelength}_1.75_2d_imm_f{i}" for i in range(1, 10)),
        f"{wavelength}_1.75_2d_imm_3dir",
    ]
] + [
    # 647 红光机器的正式 SIM RO：与上方 638 正式段同样的 pitch/mode/曝光桶 × {normal,
    # _ang0}，仅波长换成旧命名 647，使 647 机器也能端到端跑通正式采集并覆盖 638↔647
    # 双向 fallback。**刻意追加在整个列表最末尾（immediate 段之后）**，保证正式段
    # 0..23、z-scan 24..27、immediate 28.. 的既有索引契约不被打乱。
    f"647_1.75_2d_{exposure}{suffix}"
    for exposure in ("10ms", "1ms", "50ms")
    for suffix in ("", "_ang0")
] + [
    # 多波长 z-scan RO 只能追加到末尾，保证原有正式、z-scan 与
    # immediate 的绝对索引不变。488 四档仍保留在 24..27，不在此重复。
    f"{wavelength}_1.75_2d_zscan3p_{preset}ms"
    for wavelength in (405, 561, 647)
    for preset in (5, 8, 14, 20)
]
# A simulated board exposes one repertoire while retaining the original indices.
_DEFAULT_RADIUS_RUNNING_ORDERS = tuple(SIMULATED_RUNNING_ORDERS)

# 仿真相机支持的 bit depth；与真实 Hamamatsu Fusion BT 的常用集合保持一致。
SIMULATED_CAMERA_BIT_DEPTHS = [8, 12, 16]


class SimulatedLedPowerAdapter:
    """LED 输出仿真，不导入 QtSerialPort 或打开任何真实串口。"""

    def __init__(self) -> None:
        self._connected = False
        self._output = False
        self._config = LedPowerConfig()
        self._voltage_v: float | None = None
        self._current_a: float | None = None
        self._ovp_enabled = False
        self._ocp_enabled = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    def connect(self, config: LedPowerConfig) -> None:
        from .config_store import validate_led_power_config

        try:
            validate_led_power_config(config)
        except Exception as exc:
            self._connected = False
            raise HardwareError(f"LED 电源配置无效：{exc}") from exc
        self._config = deepcopy(config)
        self._connected = True

    def read_output(self) -> bool:
        if not self._connected:
            raise HardwareError("LED 电源未连接，请重新连接并确认关闭状态。")
        return self._output

    @staticmethod
    def _check_cancel(cancel_event: Event | None) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise HardwareError("LED 电源准备已取消，输出保持关闭。")

    def prepare_output(self, cancel_event: Event | None = None) -> bool:
        from .config_store import validate_led_power_output_config

        try:
            # OFF is always attempted before rejecting working parameters or cancellation.
            self.set_output(False)
            validate_led_power_output_config(self._config)
            self._check_cancel(cancel_event)
            self._voltage_v = self._config.voltage_v
            self._check_cancel(cancel_event)
            self._current_a = self._config.current_a
            self._check_cancel(cancel_event)
            self._ovp_enabled = self._config.ovp_enabled
            self._check_cancel(cancel_event)
            self._ocp_enabled = self._config.ocp_enabled
            self._check_cancel(cancel_event)
            return self.read_output()
        except Exception as exc:
            self.disconnect()
            raise HardwareError(f"LED 电源准备失败：{exc}") from exc

    def set_output(self, enabled: bool, cancel_event: Event | None = None) -> bool:
        self.read_output()
        if type(enabled) is not bool:
            raise HardwareError("LED 电源输出状态必须为布尔值。")
        if enabled:
            try:
                self.prepare_output(cancel_event)
                self._check_cancel(cancel_event)
            except Exception:
                if self._connected:
                    self._output = False
                self.disconnect()
                raise
        self._output = enabled
        return self.read_output()

    def disconnect(self) -> None:
        self._connected = False


# 仿真相机提供稳定可重复的帧数据，让测试不依赖 Hamamatsu 真机。
class SimulatedCameraAdapter:
    """离线相机仿真，生成预览帧和 9 帧 ``uint16`` stack。

    职责：
        - 维护连接/arm/preview 三个状态。
        - 用固定种子的 ``np.random.default_rng`` 生成可重复随机噪声帧。
        - 在 ``apply_config`` 中报告 ``recommended_inter_frame_gap_us``，让
          上层走与真机一致的"有效帧间隔"路径。

    协作：
        被 ``SimAcquisitionController`` 通过 ``protocols.CameraAdapter`` 注入；
        测试夹具中也通过此类直接构造。
    """
    def __init__(self, strict_connection: bool = False):
        # 内部状态字段：连接、arm、preview 三态分别独立，避免互相干扰。
        self._initialized = False
        self._connected = False
        # strict_connection=True 时 read 系列在未连接时抛 HardwareError；默认 False
        # 保持仿真测试便利。用于让"未连接被拒"回归在仿真模式下也能被测出。
        self._strict_connection = bool(strict_connection)
        self._armed = False
        self._frame_count = 0
        self._camera_config = CameraConfig()
        self._connection_info: dict[str, Any] = {}
        self._preview_active = False
        # 固定种子的 RNG：保证仿真帧在不同会话间也可重复。
        self._rng = np.random.default_rng(12345)

    def initialize(self) -> None:
        # 仿真模式下 ``initialize`` 仅置位 flag；真实 adapter 在这里会加载 DCAM 模块。
        self._initialized = True

    def list_devices(self) -> list[dict[str, Any]]:
        # 始终返回一台虚构相机；GUI 下拉据此显示「Simulated ORCA-Fusion BT」。
        self.initialize()
        return [
            {
                "index": 0,
                "model": "Simulated ORCA-Fusion BT",
                "camera_id": "SIM-CAMERA-001",
                "driver_version": "simulation",
                "display": "0: Simulated ORCA-Fusion BT [SIM-CAMERA-001]",
            }
        ]

    def is_connected(self) -> bool:
        return self._connected

    def connection_info(self) -> dict[str, Any]:
        # 返回浅拷贝，避免上层修改 dict 影响仿真状态。
        return dict(self._connection_info)

    def connect(self, device_index: int | None = None, device_label: str = "") -> dict[str, Any]:
        # 1) 确保 initialize 已执行；显式做幂等。
        self.initialize()
        selected_index = 0 if device_index is None else int(device_index)
        display = device_label or f"{selected_index}: Simulated ORCA-Fusion BT [SIM-CAMERA-001]"
        # 2) 标记已连接并写入 connection_info；后续 ``connection_info()`` 返回浅拷贝。
        self._connected = True
        self._connection_info = {
            "index": selected_index,
            "model": "Simulated ORCA-Fusion BT",
            "camera_id": "SIM-CAMERA-001",
            "driver_version": "simulation",
            "display": display,
            "supported_bit_depths": list(SIMULATED_CAMERA_BIT_DEPTHS),
            "simulation": True,
        }
        return dict(self._connection_info)

    def disconnect(self) -> None:
        # 清空所有三态，模拟相机彻底掉电后的状态。
        self._connected = False
        self._preview_active = False
        self._armed = False
        self._connection_info = {}

    def apply_config(self, config: CameraConfig) -> dict[str, Any]:
        # 1) 未连接时自动连接：方便单测一行 ``apply_config(...)`` 跑通。
        self.initialize()
        if not self._connected:
            self.connect(device_index=config.device_index, device_label=config.device_label)
        # 2) 保存配置；非法 bit_depth 回落到 16，避免下游 ``_generate_frame`` 算出非法 max_value。
        self._camera_config = config
        if int(config.bit_depth) not in SIMULATED_CAMERA_BIT_DEPTHS:
            config.bit_depth = 16
        # 3) 用 ROI 高度生成稳定、可重复的仿真 timing；字段和真机 DCAM 路径一致，
        #    让公式、fallback、Summary 和 controller 能在无硬件时端到端验证。
        readout_s = max(0.00025, (int(config.roi_height) / 2048.0) * 0.010)
        cyclic_s = readout_s + 0.001
        min_tb_s = 0.00025
        min_trigger_interval_s = cyclic_s
        timing_result = calculate_camera_trigger_gap(
            exposure_us=config.exposure_us,
            readout_s=readout_s,
            cyclic_s=cyclic_s,
            min_tb_s=min_tb_s,
            min_trigger_interval_s=min_trigger_interval_s,
            trigger_active="level",
        )
        return {
            "camera_model": "Simulated ORCA-Fusion BT",
            "camera_id": "SIM-CAMERA-001",
            "supported_bit_depths": list(SIMULATED_CAMERA_BIT_DEPTHS),
            "applied_bit_depth": int(config.bit_depth),
            "timing_readout_time_s": readout_s,
            "timing_cyclic_trigger_period_s": cyclic_s,
            "timing_min_trigger_blanking_s": min_tb_s,
            "timing_min_trigger_interval_s": min_trigger_interval_s,
            "timing_trigger_active": "level",
            **timing_result,
            "simulation": True,
        }

    def get_supported_bit_depths(self) -> list[int]:
        return list(SIMULATED_CAMERA_BIT_DEPTHS)

    @property
    def preview_active(self) -> bool:
        return self._preview_active

    def start_preview(self, config: CameraConfig, frame_buffer_count: int = 3) -> None:
        # 依赖 ``apply_config`` 把传入的 CameraConfig 锁定到内部状态，再切预览 flag。
        self.apply_config(config)
        self._preview_active = True

    def read_preview_frame(self, timeout_ms: int = 100) -> np.ndarray:
        # 1) preview 未启动直接抛错，避免上层把 stale 数据当作真实预览帧。
        if self._strict_connection and not self._connected:
            raise HardwareError("Simulated camera is not connected.")
        if not self._preview_active:
            raise HardwareError("Simulated preview is not active.")
        # 2) 模拟读出延迟：把 timeout_ms 限制在 [1, 10] ms，避免 CPU 空转。
        time.sleep(min(max(timeout_ms, 1) / 1000.0, 0.01))
        # 3) 生成一帧仿真图像并返回；调用方一般立即送 LUT 显示。
        return self._generate_frame()

    def stop_preview(self) -> None:
        self._preview_active = False

    def capture_single_frame(self, config: CameraConfig, *, stop_event: Event) -> tuple[np.ndarray, int]:
        if not self.is_connected():
            raise HardwareError("Connect the SIM camera before taking a single frame.")
        if config.device_index != self._connection_info["index"]:
            raise HardwareError("Single-frame capture must use the connected camera.")
        if stop_event.is_set():
            raise HardwareError("Single-frame capture cancelled.")
        self.stop_preview()
        self.disarm()
        self.apply_config(config)
        if stop_event.wait(config.exposure_us / 1_000_000.0):
            raise HardwareError("Single-frame capture cancelled.")
        return self._generate_frame(), config.exposure_us

    def arm(self, frame_count: int) -> None:
        # 记录帧数并切到 armed；read_frame_sequence 严格检查这个状态。
        self._frame_count = int(frame_count)
        self._armed = True

    def disarm(self) -> None:
        self._armed = False

    def read_frame_sequence(
        self,
        frame_count: int,
        pattern_files: list[str],
        laser_wavelength_nm: int,
        frame_callback: Any | None = None,
        stop_event: Any | None = None,
    ) -> tuple[np.ndarray, list[float]]:
        # 1) 未 arm 直接抛错；与真实 DCAM 行为一致：必须先 ``arm`` 才能拿到帧。
        if self._strict_connection and not self._connected:
            raise HardwareError("Simulated camera is not connected.")
        if not self._armed:
            raise HardwareError("Simulated camera must be armed before reading frames.")
        # 2) 预分配 stack 数组：ROI 大小 + 帧数 → ``(frame_count, H, W)`` uint16。
        height = int(self._camera_config.roi_height)
        width = int(self._camera_config.roi_width)
        frames = np.empty((int(frame_count), height, width), dtype=np.uint16)
        timestamps: list[float] = []
        # 3) 逐帧生成 + 回调；遇到 stop_event 立即抛错让上层走 AcquisitionCancelled 路径。
        for index in range(1, int(frame_count) + 1):
            if stop_event is not None and stop_event.is_set():
                raise RuntimeError("Acquisition cancelled.")
            frame = self._generate_frame()
            frames[index - 1] = frame
            timestamp = time.time()
            timestamps.append(timestamp)
            if frame_callback is not None:
                frame_callback(index, timestamp)
        return frames, timestamps

    def get_last_hardware_timestamps(self) -> list[float] | None:
        """与 ``FusionBtCameraAdapter`` 对齐的扩展点；仿真路径没有硬件时间戳，恒返回 None。"""
        return None

    def _generate_frame(self) -> np.ndarray:
        # 1) 取当前配置 ROI 尺寸；不允许负数（防御调用方 bug）。
        height = int(self._camera_config.roi_height)
        width = int(self._camera_config.roi_width)
        # 2) 根据 bit_depth 计算 max_value，再夹到 uint16 极值，保证生成值合法。
        max_value = min((1 << int(self._camera_config.bit_depth)) - 1, np.iinfo(np.uint16).max)
        # 3) 设定随机区间 [low, high)：在低位深下避免 high<=low，否则 randint 抛错。
        low = min(500, max_value // 8)
        high = min(4000, max_value + 1)
        if high <= low:
            low = 0
            high = max(1, max_value + 1)
        # 4) 用固定 RNG 生成 uint16 随机噪声帧；可被 visual 与统计断言重复检查。
        signal = self._rng.integers(low, high, size=(height, width), dtype=np.uint16)
        return signal


# 仿真 SLM 模拟 Running Order 和 pattern 准备，保持正式流程可离线跑通。
class SimulatedSlmAdapter:
    """离线 SLM 仿真，模拟连接、Running Order 列举 / 选择和普通 pattern 编程。

    协作：
        与 ``SimulatedCameraAdapter`` 一道支撑 ``simulation_mode=True`` 下的端到端
        SIM 采集；正式采集走 ``select_running_order``，旧调试路径走 ``program_patterns``。
    """
    def __init__(self, strict_connection: bool = False, *, mask_radius_mm: float = 1.75):
        self._initialized = False
        self._connected = False
        # strict_connection=True 时 select/activate 等在未连接时抛 HardwareError，
        # 不再自动 connect；默认 False 保持仿真测试便利。对齐真实 adapter 的
        # "SLM 未连接应阻止采集"语义（AGENTS.md）。
        self._strict_connection = bool(strict_connection)
        # 默认空 pattern 准备结果：``activate_prepared_patterns`` 会拒绝它。
        self._prepared = PatternPreparationResult()
        self._connection_info: dict[str, Any] = {}
        # 仿真激活状态：False 时报告 MHW（硬件未激活），True 时报告 ACT。
        self._activated = False
        self.white_test_pattern_enabled = False
        self.load_repertoire(mask_radius_mm)

    def load_repertoire(self, mask_radius_mm: float, repertoire_name: str | None = None) -> None:
        """Replace the virtual board package for offline reload/refresh scenarios."""
        radius = normalize_mask_radius_mm(mask_radius_mm)
        self._repertoire_name = repertoire_name or f"2d_{radius}.repz11"
        self._running_orders = [
            name.replace("_1.75_", f"_{radius}_") for name in _DEFAULT_RADIUS_RUNNING_ORDERS
        ]
        self._prepared = PatternPreparationResult()
        self._activated = False

    def initialize(self) -> None:
        self._initialized = True

    def list_devices(self) -> list[dict[str, str]]:
        # 返回固定一台虚构 SLM；display/path/id 字段保持与真实 adapter 风格一致。
        self.initialize()
        return [{"display": "Simulated Kopin QXGA-R11", "path": "simulated-r11", "id": "SIM-SLM-001", "serial": "SIM-SLM-001"}]

    def is_connected(self) -> bool:
        return self._connected

    def connection_info(self) -> dict[str, Any]:
        return dict(self._connection_info)

    def read_repertoire_name(self) -> str:
        if not self._connected:
            raise HardwareError("Connect to the simulated SLM before reading its repertoire name.")
        self._connection_info["repertoire_name"] = self._repertoire_name
        return self._repertoire_name

    def set_white_test_pattern(self, enabled: bool) -> None:
        if not self._connected:
            raise HardwareError("Connect to the simulated SLM before changing its test pattern.")
        self.white_test_pattern_enabled = bool(enabled)

    def connect(self, device_path: str | None = None) -> dict[str, Any]:
        # 1) 标记 connected 并填入 connection_info；接受任意 device_path 字符串。
        self.initialize()
        self._connected = True
        self._connection_info = {
            "device_id": "SIM-SLM-001",
            "device_path": device_path or "simulated-r11",
            "device_serial_hint": "SIM-SLM-001",
            "serial_number": "SIM-SLM-001",
            "repertoire_name": self._repertoire_name,
            "simulation": True,
        }
        return dict(self._connection_info)

    def disconnect(self) -> None:
        self._connected = False
        self._connection_info = {}
        self._activated = False
        self.white_test_pattern_enabled = False

    def list_running_orders(self) -> list[tuple[int, str]]:
        # 返回 (index, name) 元组列表；命名与真实 R11 repertoire 同模式，可被 find_best_running_order 解析。
        self.initialize()
        return list(enumerate(self._running_orders))

    def list_running_orders_with_activation(self) -> list[dict]:
        # 合成激活方式：找样品 ``_imm_f*`` / ``_imm_3dir`` 报 ACT_IMMEDIATE(0x01)，其余报 ACT_HARDWARE(0x04)。
        # 与 list_running_orders 一致只要求 initialize（不强制 connect），便于离线扫描测试。
        self.initialize()
        results: list[dict] = []
        for index, name in enumerate(self._running_orders):
            activation_type = 0x01 if "_2d_imm_" in name else 0x04
            results.append(
                {
                    "index": index,
                    "name": name,
                    "activation_type": activation_type,
                    "is_immediate": activation_type == 0x01,
                }
            )
        return results

    def select_running_order(self, ro_index: int) -> dict[str, Any]:
        # 1) 未连接时：strict 模式拒绝（对齐真实 adapter 显式 connect 要求），
        #    否则自动连接省测试样板。
        self.initialize()
        if not self._connected:
            if self._strict_connection:
                raise HardwareError("Simulated SLM is not connected; select running order rejected.")
            self.connect()
        ro_index = int(ro_index)
        # 2) 越界直接抛错；上层 GUI 会把异常翻译成对话框文本。
        try:
            ro_name = self._running_orders[ro_index]
        except IndexError as exc:
            raise HardwareError(f"Simulated running order index out of range: {ro_index}") from exc
        # 3) 把"RO 已选中"打包成 PatternPreparationResult，统一接口给 acquisition_core。
        self._prepared = PatternPreparationResult(
            pattern_files=[ro_name] * 9,
            handles=[-1],
            prepared_at=time.time(),
            metadata={
                "mode": "running_order",
                "running_order_index": ro_index,
                "running_order_name": ro_name,
                "simulation": True,
                **self._connection_info,
            },
        )
        return {
            "running_order_index": ro_index,
            "running_order_name": ro_name,
            "activation_type": 0x01 if "_2d_imm_" in ro_name else 0x04,
            "pattern_result": self._prepared,
            "simulation": True,
        }

    def program_patterns(self, pattern_files: list[str], device_path: str | None = None) -> PatternPreparationResult:
        # 1) 必须传入 9 帧 pattern；任何长度不等于 9 都拒绝。
        if len(pattern_files) != 9:
            raise HardwareError("Exactly 9 pattern files are required.")
        # 2) 未连接时：strict 拒绝，否则按需连接方便测试一行写完。
        if not self._connected:
            if self._strict_connection:
                raise HardwareError("Simulated SLM is not connected; program patterns rejected.")
            self.connect(device_path=device_path)
        # 3) handles 用 0..8 顺序号代替真实 SDK 句柄；元数据标记仿真模式。
        self._prepared = PatternPreparationResult(
            pattern_files=list(pattern_files),
            handles=list(range(len(pattern_files))),
            prepared_at=time.time(),
            metadata={"mode": "simulation", **self._connection_info},
        )
        return self._prepared

    def activate_prepared_patterns(self) -> None:
        # 1) handles 为空表示从未准备过 patterns / RO，拒绝激活。
        if not self._prepared.handles:
            raise HardwareError("No simulated patterns or running order prepared on SLM.")
        # 2) 未连接时：strict 拒绝（真实 adapter 不自动连接），否则自动连接减少样板。
        if not self._connected:
            if self._strict_connection:
                raise HardwareError("Simulated SLM is not connected; activation rejected.")
            self.connect()
        # 3) 仿真路径把软件激活直接视为 ACT；真实 [HWA h] RO 还需 EXT_RUN 拉高。
        self._activated = True

    def get_running_order_activation_state(self) -> dict[str, Any]:
        """仿真激活状态：未激活报告 0x54 MHW，激活后报告 0x56 ACT。

        与真实 ``KopinSlmAdapter`` 的差异：真实 [HWA h] RO 在软件 activate 后
        仍是 MHW，需要 EXT_RUN（slm_enable）拉高才会变 ACT；仿真 SLM 看不到
        DAQ 线电平，因此把软件激活直接等价为 ACT，让诊断流程可离线跑通。
        """
        if not self._connected:
            raise HardwareError("Connect to the simulated SLM before querying activation state.")
        if self._activated:
            return {"code": 0x56, "name": "ACT(active)"}
        return {"code": 0x54, "name": "MHW(maintenance, hardware deactivated)"}

    def prepared_summary(self) -> dict[str, Any]:
        # ``asdict`` 把 dataclass 展平，让 GUI 摘要可以直接 json.dumps 查看。
        return asdict(self._prepared)


# 仿真 DAQ 只记录调用和短暂停顿，不向真实 USB-6423 输出信号。
class SimulatedDaqAdapter:
    """离线 DAQ 仿真，记录波形播放和脉冲调用但不触发硬件。

    维护要点：
        - ``play_waveform`` 故意短暂阻塞，模拟真实 DAQ 播放无法立即返回，方便
          stop_event 测试观察取消语义。
        - ``pulse_line`` / ``set_line`` 仍调 ``parse_line_name``，以便在仿真路径下
          也能尽早发现非法线名；``set_line_calls`` 记录调用供测试断言。
    """
    def __init__(self, realtime: bool = False):
        # 记录 set_line 调用 (device, line_index, high)，供 GUI/诊断测试断言时序。
        self.set_line_calls: list[tuple[str, int, bool]] = []
        # 记录 set_all_low 调用次数，供清理路径断言。
        self.set_all_low_calls = 0
        self.aotf_calls: list[tuple] = []
        self._aotf_static_mask: int | None = None
        self._aotf_static_voltage: float | None = None
        # realtime=True 时按真实 duration 模拟播放；默认 False 截断到 100ms 保测试速度。
        self._realtime = bool(realtime)

    def list_devices(self, default_device: str = "Dev1") -> list[str]:
        # 仿真模式下永远返回一个默认设备名，GUI 下拉据此渲染。
        return [default_device or "Dev1"]

    def list_port0_lines(self, device_name: str | None = None, default_device: str | None = None) -> list[str]:
        # 1) 解析最终设备名（参数 → 默认参数 → ``"Dev1"``）。
        selected_device = device_name or default_device or "Dev1"
        # 2) 生成 16 条 port0 line 名；GUI 下拉据此构建。
        return [f"{selected_device}/port0/line{index}" for index in range(16)]

    def play_waveform(self, device_name: str, plan: WaveformPlan, stop_event: Any | None = None) -> None:
        """模拟 DAQ 波形播放。

        默认把播放时长**截断到 100 ms** 以保持测试速度——这与真实 DAQ 可达数秒的
        播放有意不同，因此默认仿真模式下无法复现 GUI 冻结 / 超时窗口 / 取消的真实
        时序（审查报告 #16）。构造 ``SimulatedDaqAdapter(realtime=True)`` 可按
        ``plan.duration_s`` 全时长模拟，仅供少数 GUI 冻结/取消类测试显式启用；
        **不要改默认值**，否则整个测试套件会随真实波形时长显著变慢。
        """
        # 1) 计算等待 deadline：realtime 模式按真实 duration，否则截断到 100 ms。
        max_wait_s = plan.duration_s if self._realtime else min(max(plan.duration_s, 0.0), 0.1)
        deadline = time.monotonic() + max(max_wait_s, 0.0)
        # 2) 循环短睡眠（10 ms 一片），让 stop_event 设置后能尽快响应。
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                return
            time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))

    def write_aotf_static(
        self, device_name: str, *, off_mask: int, mask: int, off_voltage: float, voltage: float,
        cancel_event: Any | None = None, gates_only: bool = False,
    ) -> bool:
        if cancel_event is not None and cancel_event.is_set():
            return False
        if self._aotf_static_mask != mask or mask == off_mask:
            self.aotf_calls.append(("gate", device_name, off_mask))
        if self._aotf_static_voltage != voltage or mask == off_mask:
            self.aotf_calls.append(("ao0", device_name, voltage))
        if mask != off_mask and self._aotf_static_mask != mask:
            self.aotf_calls.append(("gate", device_name, mask))
        self._aotf_static_mask, self._aotf_static_voltage = mask, voltage
        return True

    def close_aotf_static(self) -> None:
        self.aotf_calls.append(("close",))
        self._aotf_static_mask = self._aotf_static_voltage = None

    def play_aotf_waveform(
        self, device_name: str, plan: WaveformPlan, *, off_mask: int, off_voltage: float,
        voltage: float, stop_event: Any | None = None,
    ) -> None:
        if stop_event is not None and stop_event.is_set():
            return
        self.aotf_calls.extend((("gate", device_name, off_mask), ("ao0", device_name, voltage)))
        try:
            self.aotf_calls.append(("waveform", device_name, plan))
            self.play_waveform(device_name, plan, stop_event=stop_event)
        finally:
            self.aotf_calls.extend((("gate", device_name, off_mask), ("ao0", device_name, off_voltage)))

    def write_aotf_gate_only(self, device_name: str, mask: int) -> None:
        self.aotf_calls.append(("gate", device_name, mask))

    def set_all_low(self, device_name: str) -> None:
        # 仿真路径无硬件副作用；记录调用次数供清理路径断言。
        self.set_all_low_calls += 1
        return None

    def set_line(self, device_name: str, line_index: int, high: bool) -> None:
        # 1) 复用真实解析器尽早发现非法线名；2) 记录调用供测试断言。
        parse_line_name(f"{device_name}/port0/line{int(line_index)}")
        self.set_line_calls.append((device_name, int(line_index), bool(high)))

    def pulse_line(
        self,
        device_name: str,
        line_index: int,
        duration_s: float,
        stop_event: Any | None = None,
    ) -> None:
        # 1) 把虚构线名喂给真实解析器，让上层在仿真路径下也能发现非法 line index。
        parse_line_name(f"{device_name}/port0/line{int(line_index)}")
        # 2) 模拟脉冲长度（最长 100 ms），避免 UI 测试中按下"测试"按钮即时返回造成误以为成功。
        #    stop_event 置位时提前返回，与真实 NIDaqAdapter 的取消语义一致（算术倒计时分片）。
        remaining = min(max(float(duration_s), 0.0), 0.1)
        if stop_event is None:
            time.sleep(remaining)
            return
        while remaining > 0:
            if stop_event.is_set():
                return
            step = min(remaining, 0.02)
            time.sleep(step)
            remaining -= step
