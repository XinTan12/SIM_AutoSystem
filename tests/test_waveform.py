"""NI USB-6423 SIM9 波形生成测试。

作用：
    覆盖 ``NIDaqWaveformBuilder.build`` 的边界与正确性：
        1. 短曝光 + 零帧间隔 → 报告告警（不致命，但提示用户检查）。
        2. SLM finish 脉冲超出帧间隔 → 报告告警。
        3. SIM9 与三相位 Z-Scan 的相机和激光同步晚于 SLM trigger，
           曝光门宽、SIM9 帧间保护和 SLM 脉冲均可由采样点验证。
        4. ``include_role_matrix=False`` 生产路径与默认全矩阵路径产生**等价**的
           packed port 波形（用于性能优化路径校验）。

协作关系：
    上游：``unittest``、``numpy``。
    下游：``sim_control.models.DaqLineConfig`` / ``TimingConfig``、
          ``sim_control.waveform.NIDaqWaveformBuilder``。

维护要点：
    - 时序换算用 ``math.ceil``；测试中对单帧间隔 50_000 sample 的精确等价依赖这一点。
    - ``role_matrix`` 在 ``include_role_matrix=False`` 时为空 dict；如果改成 None 需同步测试。
"""

import sys
import unittest
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class WaveformValidationTests(unittest.TestCase):
    """覆盖 SIM9 DAQ 波形生成、告警与 packed-only 输出一致性。"""

    def test_waveform_plan_exposes_warnings_for_short_exposure_and_gap(self):
        """1 µs 曝光 + 0 µs 帧间隔 应在 warnings 中提示。"""
        from sim_control.models import DaqLineConfig, TimingConfig
        from sim_control.waveform import NIDaqWaveformBuilder

        # 1) 故意构造一组"过小"的时序参数；波形仍能 build，但应有 2 条 warning。
        plan = NIDaqWaveformBuilder().build(
            daq_config=DaqLineConfig(),
            timing=TimingConfig(
                sample_rate_hz=1_000,
                edge_pulse_us=50,
                inter_frame_gap_us=0,
                slm_enable_guard_us=50,
            ),
            laser_wavelength_nm=488,
            exposure_us=1,
            frame_count=9,
        )

        # 2) 用单串多行字符串包住所有告警，便于子串匹配。
        joined = "\n".join(plan.warnings)
        self.assertIn("exposure", joined)
        self.assertIn("inter_frame_gap_us", joined)

    def test_waveform_warns_when_slm_finish_pulse_extends_beyond_frame_gap(self):
        """SLM finish 脉冲 > inter_frame_gap 应触发"finish 延伸超 gap"警告。"""
        from sim_control.models import DaqLineConfig, TimingConfig
        from sim_control.waveform import NIDaqWaveformBuilder

        # finish 脉冲 100 µs > gap 50 µs；按规则应有 warning（无 50 µs 帧间隔时的 ``slm_finish`` 越界）。
        plan = NIDaqWaveformBuilder().build(
            daq_config=DaqLineConfig(),
            timing=TimingConfig(
                sample_rate_hz=1_000_000,
                edge_pulse_us=100,
                inter_frame_gap_us=50,
                slm_enable_guard_us=50,
            ),
            laser_wavelength_nm=488,
            exposure_us=1_000,
            frame_count=9,
        )

        self.assertTrue(any("slm_finish" in warning for warning in plan.warnings))

    def test_sim9_starts_each_exposure_300_us_after_slm_trigger(self):
        import numpy as np

        from sim_control.models import DaqLineConfig, TimingConfig
        from sim_control.waveform import NIDaqWaveformBuilder

        plan = NIDaqWaveformBuilder().build(
            daq_config=DaqLineConfig(),
            timing=TimingConfig(
                sample_rate_hz=1_000_000,
                edge_pulse_us=50,
                inter_frame_gap_us=50_000,
                slm_enable_guard_us=1_000,
            ),
            laser_wavelength_nm=488,
            exposure_us=10_000,
            frame_count=9,
        )

        frame_starts = plan.metadata["frame_start_samples"]
        frame_ends = plan.metadata["frame_end_samples"]
        slm_trigger = plan.role_matrix["slm_trigger_line"]
        slm_finish = plan.role_matrix["slm_finish_line"]
        camera = plan.role_matrix["camera_trigger_line"]
        trigger_starts = (np.flatnonzero(slm_trigger[1:] > slm_trigger[:-1]) + 1).tolist()

        self.assertEqual(trigger_starts, [start - 300 for start in frame_starts])
        self.assertEqual(len(trigger_starts), 9)
        self.assertEqual(trigger_starts[0], 1_000)
        self.assertEqual(plan.metadata["slm_trigger_start_samples"], trigger_starts)
        self.assertEqual(plan.metadata["slm_trigger_to_exposure_delay_samples"], 300)
        self.assertEqual(plan.sample_count, 544_700)
        self.assertEqual(int(slm_trigger.sum()), 9 * 50)
        self.assertEqual(int(slm_finish.sum()), 9 * 50)
        self.assertEqual(int(camera.sum()), 9 * 10_000)
        np.testing.assert_array_equal(camera, plan.role_matrix["laser_488_line"])

        for start, end in zip(frame_starts, frame_ends, strict=True):
            self.assertEqual(end - start, 10_000)
            self.assertEqual(camera[start - 1:start + 1].tolist(), [0, 1])
            self.assertEqual(camera[end - 1:end + 1].tolist(), [1, 0])
            self.assertEqual(slm_finish[end - 1:end + 1].tolist(), [0, 1])
        for slot in range(8):
            self.assertEqual(trigger_starts[slot + 1] - frame_ends[slot], 50_000)
            self.assertEqual(frame_starts[slot + 1] - frame_ends[slot], 50_300)

    def test_slm_to_exposure_delay_rounds_up_to_whole_samples(self):
        import numpy as np

        from sim_control.models import DaqLineConfig, TimingConfig
        from sim_control.waveform import NIDaqWaveformBuilder

        builder = NIDaqWaveformBuilder()
        for build in (builder.build, builder.build_z_scan):
            with self.subTest(builder=build.__name__):
                plan = build(
                    daq_config=DaqLineConfig(),
                    timing=TimingConfig(sample_rate_hz=44_100),
                    exposure_us=4_884,
                    laser_wavelength_nm=488,
                )
                trigger_start = int(np.flatnonzero(plan.role_matrix["slm_trigger_line"])[0])
                camera_start = int(np.flatnonzero(plan.role_matrix["camera_trigger_line"])[0])
                self.assertEqual(camera_start - trigger_start, 14)

    def test_packed_only_waveform_matches_full_matrix_plan_without_role_matrix(self):
        """``include_role_matrix=False`` 路径与默认完整路径产出相同 packed 波形。"""
        import numpy as np

        from sim_control.models import DaqLineConfig, TimingConfig
        from sim_control.waveform import NIDaqWaveformBuilder

        builder = NIDaqWaveformBuilder()
        daq_config = DaqLineConfig()
        timing = TimingConfig(
            sample_rate_hz=1_000_000,
            edge_pulse_us=50,
            inter_frame_gap_us=50_000,
            slm_enable_guard_us=50,
        )

        # 1) 两条路径分别构建；packed 波形应严格相等，metadata 和 warnings 一致。
        full_plan = builder.build(
            daq_config=daq_config,
            timing=timing,
            laser_wavelength_nm=488,
            exposure_us=500_000,
            frame_count=9,
        )
        packed_only_plan = builder.build(
            daq_config=daq_config,
            timing=timing,
            laser_wavelength_nm=488,
            exposure_us=500_000,
            frame_count=9,
            include_role_matrix=False,
        )

        # 2) packed 数组逐元素相等。
        np.testing.assert_array_equal(packed_only_plan.packed_port_values, full_plan.packed_port_values)
        # 3) packed-only 路径不应分配 role_matrix（生产路径省内存）。
        self.assertEqual(packed_only_plan.role_matrix, {})
        # 4) metadata 与 warnings 与默认路径相同，避免 GUI 显示差异。
        self.assertEqual(packed_only_plan.metadata, full_plan.metadata)
        self.assertEqual(packed_only_plan.warnings, full_plan.warnings)

    def test_z_scan_waveform_guards_slm_enable_uses_requested_laser_and_omits_finish(self):
        """Z-scan 单次触发后延迟开光，保留四档曝光门宽和低电平尾段。"""
        from sim_control.models import DaqLineConfig, TimingConfig
        from sim_control.waveform import NIDaqWaveformBuilder

        daq_config = DaqLineConfig()
        timing = TimingConfig(
            sample_rate_hz=1_000_000,
            edge_pulse_us=50,
            inter_frame_gap_us=50_000,
            slm_enable_guard_us=50,
        )

        cases = (
            (405, "laser_405_line", 4_884),
            (488, "laser_488_line", 7_884),
            (561, "laser_561_line", 13_884),
            (638, "laser_red_line", 19_884),
            (647, "laser_red_line", 19_884),
        )
        for wavelength, laser_role, exposure_us in cases:
            with self.subTest(wavelength=wavelength, exposure_us=exposure_us):
                plan = NIDaqWaveformBuilder().build_z_scan(
                    daq_config=daq_config,
                    timing=timing,
                    exposure_us=exposure_us,
                    laser_wavelength_nm=wavelength,
                    include_role_matrix=True,
                )

                frame_start = plan.metadata["frame_start_samples"][0]
                frame_end = plan.metadata["frame_end_samples"][0]
                self.assertEqual(frame_start, 350)
                self.assertEqual(frame_end - frame_start, exposure_us)
                self.assertEqual(plan.sample_count, frame_end + 50)
                self.assertEqual(plan.metadata["slm_trigger_start_samples"], [50])
                self.assertEqual(plan.metadata["slm_trigger_to_exposure_delay_samples"], 300)
                self.assertEqual(int(plan.role_matrix["slm_enable_line"][0]), 1)
                self.assertEqual(int(plan.role_matrix["slm_trigger_line"][0]), 0)
                self.assertEqual(int(plan.role_matrix["camera_trigger_line"][0]), 0)
                self.assertEqual(int(plan.role_matrix[laser_role][0]), 0)
                self.assertEqual(int(plan.role_matrix["slm_trigger_line"].sum()), 50)
                self.assertEqual(plan.role_matrix["slm_trigger_line"][49:51].tolist(), [0, 1])
                for role in ("camera_trigger_line", laser_role):
                    line = plan.role_matrix[role]
                    self.assertEqual(int(line.sum()), exposure_us)
                    self.assertEqual(line[frame_start - 1:frame_start + 1].tolist(), [0, 1])
                    self.assertEqual(line[frame_end - 1:frame_end + 1].tolist(), [1, 0])
                self.assertEqual(int(plan.role_matrix["slm_enable_line"][frame_end]), 0)
                self.assertEqual(int(plan.role_matrix["slm_finish_line"].sum()), 0)
                self.assertEqual(int(sum(role[-1] for role in plan.role_matrix.values())), 0)
                self.assertEqual(plan.metadata["laser_wavelength_nm"], wavelength)
                self.assertEqual(plan.metadata["active_laser_role"], laser_role)

    def test_z_scan_waveform_rejects_unsupported_laser_wavelength(self):
        from sim_control.models import DaqLineConfig, TimingConfig
        from sim_control.waveform import NIDaqWaveformBuilder

        with self.assertRaisesRegex(ValueError, "wavelength"):
            NIDaqWaveformBuilder().build_z_scan(
                daq_config=DaqLineConfig(),
                timing=TimingConfig(),
                exposure_us=7_884,
                laser_wavelength_nm=532,
            )

    def test_z_scan_packed_only_matches_full_role_matrix_for_all_supported_wavelengths(self):
        import numpy as np

        from sim_control.models import DaqLineConfig, TimingConfig
        from sim_control.waveform import NIDaqWaveformBuilder

        builder = NIDaqWaveformBuilder()
        daq = DaqLineConfig()
        timing = TimingConfig(sample_rate_hz=1_000_000, slm_enable_guard_us=750)
        for wavelength in (405, 488, 561, 638, 647):
            with self.subTest(wavelength=wavelength):
                full = builder.build_z_scan(
                    daq_config=daq,
                    timing=timing,
                    exposure_us=13_884,
                    laser_wavelength_nm=wavelength,
                    include_role_matrix=True,
                )
                packed_only = builder.build_z_scan(
                    daq_config=daq,
                    timing=timing,
                    exposure_us=13_884,
                    laser_wavelength_nm=wavelength,
                    include_role_matrix=False,
                )
                np.testing.assert_array_equal(packed_only.packed_port_values, full.packed_port_values)
                self.assertEqual(packed_only.role_matrix, {})
                self.assertEqual(packed_only.metadata, full.metadata)
                self.assertEqual(packed_only.warnings, full.warnings)

    def test_waveform_warns_when_guard_at_or_below_r11_activation_max(self):
        """guard <= 500 µs（R11 tHWAT 上限）时 build / build_z_scan 都应告警。"""
        from sim_control.models import DaqLineConfig, TimingConfig
        from sim_control.waveform import NIDaqWaveformBuilder

        builder = NIDaqWaveformBuilder()
        timing = TimingConfig(
            sample_rate_hz=1_000_000,
            edge_pulse_us=50,
            inter_frame_gap_us=50_000,
            slm_enable_guard_us=500,
        )

        plan = builder.build(
            daq_config=DaqLineConfig(),
            timing=timing,
            laser_wavelength_nm=488,
            exposure_us=10_000,
            frame_count=9,
        )
        z_plan = builder.build_z_scan(
            daq_config=DaqLineConfig(),
            timing=timing,
            exposure_us=7_884,
        )

        # 两条构建路径都必须出现同一措辞的 tHWAT 告警，提示首 trigger 可能丢失。
        for current_plan in (plan, z_plan):
            joined = "\n".join(current_plan.warnings)
            self.assertIn("slm_enable_guard_us=500", joined)
            self.assertIn("tHWAT", joined)
            self.assertIn("first SLM trigger may be lost", joined)

    def test_waveform_default_guard_emits_no_activation_warning(self):
        """默认 TimingConfig（guard=1000 µs）不应触发 tHWAT 告警。"""
        from sim_control.models import DaqLineConfig, TimingConfig
        from sim_control.waveform import NIDaqWaveformBuilder

        plan = NIDaqWaveformBuilder().build(
            daq_config=DaqLineConfig(),
            timing=TimingConfig(),
            laser_wavelength_nm=488,
            exposure_us=10_000,
            frame_count=9,
        )

        self.assertFalse(any("tHWAT" in warning for warning in plan.warnings))


if __name__ == "__main__":
    unittest.main()


def test_continuous_sim9_waveform_uniform_and_dark():
    import numpy as np

    from sim_control.models import DaqLineConfig, TimingConfig
    from sim_control.waveform import NIDaqWaveformBuilder, build_formal_sim9_waveform, parse_line_name

    daq = DaqLineConfig()
    plan = build_formal_sim9_waveform(
        NIDaqWaveformBuilder(), daq_config=daq, timing=TimingConfig(inter_frame_gap_us=500),
        laser_wavelength_nm=561, exposure_us=1000, group_count=5, slm_wrap_guard_us=1900,
    )
    packed = plan.packed_port_values
    assert packed[0] == packed[-1] == 0

    def edges(role):
        mask = 1 << parse_line_name(getattr(daq, role))[2]
        state = ((packed & mask) != 0).astype(np.int8)
        delta = np.diff(state)
        return np.flatnonzero(delta == 1) + 1, np.flatnonzero(delta == -1) + 1

    assert [edge.tolist() for edge in edges("slm_enable_line")] == [[1], [len(packed) - 1]]
    cam_start, cam_end = edges("camera_trigger_line")
    trigger, trigger_end = edges("slm_trigger_line")
    finish, finish_end = edges("slm_finish_line")
    assert len(cam_start) == len(cam_end) == len(trigger) == len(finish) == 45
    np.testing.assert_array_equal(np.diff(cam_start), [3200] * 44)
    np.testing.assert_array_equal(cam_end - cam_start, [1000] * 45)
    np.testing.assert_array_equal(cam_start - trigger, [300] * 45)
    np.testing.assert_array_equal(finish, cam_end)
    np.testing.assert_array_equal(finish_end - finish, [50] * 45)
    np.testing.assert_array_equal(trigger_end - trigger, [50] * 45)
    for actual, expected in zip(edges("laser_561_line"), (cam_start, cam_end)):
        np.testing.assert_array_equal(actual, expected)


def test_continuous_sim9_rejects_missing_guard_and_oversized_waveform():
    import pytest

    from sim_control.models import DaqLineConfig, TimingConfig
    from sim_control.waveform import NIDaqWaveformBuilder, build_formal_sim9_waveform

    kwargs = dict(daq_config=DaqLineConfig(), timing=TimingConfig(), laser_wavelength_nm=561,
                  exposure_us=10_000_000, group_count=5)
    with pytest.raises(ValueError, match="wrap guard"):
        build_formal_sim9_waveform(NIDaqWaveformBuilder(), **kwargs)
    with pytest.raises(ValueError, match="budget"):
        build_formal_sim9_waveform(NIDaqWaveformBuilder(), slm_wrap_guard_us=2000, **kwargs)


def test_continuous_sim9_certified_guard_does_not_round_down():
    from sim_control.models import DaqLineConfig, TimingConfig
    from sim_control.waveform import NIDaqWaveformBuilder, build_formal_sim9_waveform

    plan = build_formal_sim9_waveform(
        NIDaqWaveformBuilder(), daq_config=DaqLineConfig(),
        timing=TimingConfig(sample_rate_hz=400_000, inter_frame_gap_us=1000),
        laser_wavelength_nm=561, exposure_us=1000, group_count=2, slm_wrap_guard_us=1901,
    )
    assert plan.metadata["inter_frame_gap_samples"] == 761
    assert plan.metadata["inter_frame_gap_samples"] * 1_000_000 >= 1901 * plan.sample_rate_hz
