"""微流控主窗口配置 helper 的回归测试。

作用：
    2026-12-03 两套系统按目录拆分时从 ``tests/test_legacy_sim_config_migration.py`` 挪来，
    因为被测的两个 helper 在微流控主窗口 ``systems/microfluidics/control_wangbo/main.py`` 里：
        1. ``merge_legacy_sim_control_payload`` 合并旧 SIM 段时保留新配置的 backend，丢弃已删除的
           ``deprecated_*`` 字段，camera 字段按旧段覆盖；
        2. ``apply_real_hardware_preference`` 检测到真机时用真实设备标签替换占位标签，
           没有设备时保留旧标签。
    根目录的核心迁移测试因此不再 import 主窗口模块。

协作关系：
    上游：``unittest``；``sys.path`` 由 ``tests/microfluidics/__init__.py`` 统一设置。
    下游：``control_wangbo.main``、``sim_control.models``。

维护要点：
    - ``control_wangbo`` 默认只读，本测试只读取其 helper 行为。
"""

from __future__ import annotations

import unittest


class MainConfigHelperTests(unittest.TestCase):
    """锁定 ``control_wangbo.main`` 中两个配置 helper 的行为。"""

    def test_legacy_backend_payload_ignores_removed_deprecated_flags(self):
        """``merge_legacy_sim_control_payload`` 应保留新 base_config 的值并丢弃旧字段。"""
        from sim_control.models import AppConfig, BackendConfig, CameraConfig

        # 注意：``control_wangbo`` 默认只读，但本测试只 *读* 其 helper 行为。
        from control_wangbo.main import merge_legacy_sim_control_payload

        # 1) base_config：表示"用户已在新 schema 下设置好的当前真相"。
        base_config = AppConfig(
            backend=BackendConfig(
                fusion_bt_sdk_path="E:/sdk/dcam",
                slm_sdk_path="E:/sdk/r11",
            ),
            camera=CameraConfig(
                device_index=1,
                device_label="1: C15440-20UP [S/N: 501680]",
                roi_width=512,
                roi_height=256,
                exposure_us=1200,
            ),
        )
        # 2) legacy_payload：模拟"旧 JSON 还残留 deprecated_* 字段"。
        legacy_payload = {
            "backend": {
                "deprecated_camera_mode": True,
                "deprecated_slm_mode": True,
                "deprecated_daq_mode": True,
                "fusion_bt_sdk_path": "",
                "slm_sdk_path": "",
            },
            "camera": {
                "device_index": 0,
                "device_label": "legacy camera placeholder",
                "roi_width": 608,
                "roi_height": 304,
                "exposure_us": 25,
            },
        }

        merged = merge_legacy_sim_control_payload(base_config, legacy_payload)

        # 3) backend：保留 base_config 设置；旧 deprecated_* 字段不应出现。
        self.assertEqual(merged.backend.fusion_bt_sdk_path, "E:/sdk/dcam")
        self.assertEqual(merged.backend.slm_sdk_path, "E:/sdk/r11")
        self.assertFalse(merged.backend.simulation_mode)
        self.assertEqual(
            set(vars(merged.backend).keys()),
            {"fusion_bt_sdk_path", "slm_sdk_path", "ti2_dll_path", "ti2_sdk_module_path", "simulation_mode"},
        )
        # 4) camera：legacy_payload 的字段覆盖 base_config（这是 ``merge_legacy_*`` 的设计）。
        self.assertEqual(merged.camera.roi_width, 608)
        self.assertEqual(merged.camera.roi_height, 304)
        self.assertEqual(merged.camera.exposure_us, 25)

    def test_real_device_detection_replaces_stale_camera_identity(self):
        """``apply_real_hardware_preference`` 在真机存在时应替换 placeholder 标签。"""
        from sim_control.models import AppConfig, CameraConfig

        from control_wangbo.main import apply_real_hardware_preference

        # 1) 旧 placeholder 配置；真实设备列表给出真实 Hamamatsu 信息。
        config = AppConfig(
            camera=CameraConfig(
                device_index=0,
                device_label="legacy camera placeholder",
            ),
        )
        camera_devices = [
            {
                "index": 0,
                "display": "0: C15440-20UP [S/N: 501679]",
                "camera_id": "S/N: 501679",
            }
        ]
        slm_devices = [
            {
                "path": r"\\?\usb#vid_19ec&pid_0503#0175000845#{54ed7ac9-cc23-4165-be32-79016bafb950}",
                "display": "0175000845",
            }
        ]
        daq_devices = ["Dev2"]

        updated = apply_real_hardware_preference(
            config,
            camera_devices=camera_devices,
            slm_devices=slm_devices,
            daq_devices=daq_devices,
        )

        # 2) 替换后 device_label 应来自真实设备 display 字符串。
        self.assertEqual(updated.camera.device_index, 0)
        self.assertEqual(updated.camera.device_label, "0: C15440-20UP [S/N: 501679]")

    def test_hardware_preference_preserves_camera_identity_when_no_devices_detected(self):
        """无真实设备时 ``apply_real_hardware_preference`` 必须**保留**旧标签，不清空。"""
        from sim_control.models import AppConfig, CameraConfig

        from control_wangbo.main import apply_real_hardware_preference

        config = AppConfig(
            camera=CameraConfig(
                device_index=0,
                device_label="legacy camera placeholder",
            ),
        )

        updated = apply_real_hardware_preference(
            config,
            camera_devices=[],
            slm_devices=[],
            daq_devices=[],
        )

        # 真机列表为空时不能丢失用户记忆的"上次连接的相机标签"。
        self.assertEqual(updated.camera.device_label, "legacy camera placeholder")

    def test_loading_settings_of_another_system_keeps_the_current_system(self):
        """Load 别的系统的参数文件时，合并结果保留当前配置的 ``system``（基底用非默认值 flm）。"""
        from sim_control.config_store import app_config_to_dict
        from sim_control.models import AppConfig

        from control_wangbo.main import merge_legacy_sim_control_payload

        base_config = AppConfig(system="flm", red_laser_nm=647, config_path="E:/flm/sim_control_config.json")
        other_payload = app_config_to_dict(AppConfig(system="microfluidics", red_laser_nm=638))

        merged = merge_legacy_sim_control_payload(base_config, other_payload)

        # ``system`` 决定配置归属，Load 不能把它换成参数文件里的系统；保存位置也保持不变。
        self.assertEqual(merged.system, "flm")
        self.assertEqual(merged.config_path, "E:/flm/sim_control_config.json")


if __name__ == "__main__":
    unittest.main()
