"""immediate-live（找样品）链路测试。

覆盖范围：
    1. 控制器层（``SimAcquisitionController`` + 仿真适配器，无 GUI）：
       - 仅 ``ACT_IMMEDIATE``(0x01) RO 进 immediate 列表（0x02/0x04 不进）。
       - 正式 RO 选择经 ``exclude_indices`` 排除 immediate（含 ``find_best_running_order`` 直连路径）。
       - ``activate_immediate_running_order`` 拉高对应波长激光线（``SimulatedDaqAdapter.set_line_calls``）。
       - 波长错配 / 非 immediate index 被拒，且不开激光。
       - 激活失败 best-effort 拉低并清状态。
       - ``stop_immediate_live`` 未激活时严格 no-op（不写 port）。
    2. GUI 层（``MainWindow`` 方法 + ``SimpleNamespace`` 假 self + 真 QComboBox）：
       - 无相机对光时选 immediate RO、切图先关光、选 (none) 停止，以及关光失败重试。
       - 下拉按当前波长和 ACT_IMMEDIATE 过滤，非 immediate 诊断项 disable。

维护要点：
    - 控制器测试用 ``BackendConfig(simulation_mode=True)``，仿真 DAQ 记录 set_line 调用。
    - 仿真 immediate RO 为末尾追加的 ``488_1.75_2d_imm_f1``..``f9`` 和 ``3dir``。
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import FunctionType, SimpleNamespace
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from sim_control.adapters import (
    KopinSlmAdapter,
    R11_ACTIVATION_TYPE_HARDWARE,
    R11_ACTIVATION_TYPE_IMMEDIATE,
    R11_ACTIVATION_TYPE_SOFTWARE,
    find_best_running_order,
    is_immediate_activation_type,
    parse_leading_wavelength_nm,
)
from sim_control.controller import WHITE_TEST_PATTERN, SimAcquisitionController, immediate_live_wavelength_matches
from sim_control.errors import HardwareError
from sim_control.models import BackendConfig


def _make_sim_controller() -> SimAcquisitionController:
    controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
    controller.connect_slm()
    return controller


class ImmediateActivationTypeHelperTests(unittest.TestCase):
    def test_only_immediate_constant_is_immediate(self):
        self.assertTrue(is_immediate_activation_type(R11_ACTIVATION_TYPE_IMMEDIATE))
        self.assertFalse(is_immediate_activation_type(R11_ACTIVATION_TYPE_SOFTWARE))
        self.assertFalse(is_immediate_activation_type(R11_ACTIVATION_TYPE_HARDWARE))
        self.assertFalse(is_immediate_activation_type(None))

    def test_constants_match_r11_header(self):
        # rpc.h: ACT_IMMEDIATE=0x01, ACT_SOFTWARE=0x02, ACT_HARDWARE=0x04
        self.assertEqual(R11_ACTIVATION_TYPE_IMMEDIATE, 0x01)
        self.assertEqual(R11_ACTIVATION_TYPE_SOFTWARE, 0x02)
        self.assertEqual(R11_ACTIVATION_TYPE_HARDWARE, 0x04)

    def test_parse_leading_wavelength(self):
        self.assertEqual(parse_leading_wavelength_nm("488_1.75_2d_imm_f1"), 488)
        self.assertEqual(parse_leading_wavelength_nm("561_1.75_2d_imm_f1"), 561)
        self.assertIsNone(parse_leading_wavelength_nm("live_imm_no_wavelength"))

    def test_controller_immediate_wavelength_match_allows_red_both_directions(self):
        # 638↔647 互认（双向红光等价）；非红光与 None 仍严格不匹配。
        self.assertTrue(immediate_live_wavelength_matches(405, 405))
        self.assertTrue(immediate_live_wavelength_matches(561, 561))
        self.assertTrue(immediate_live_wavelength_matches(647, 638))
        self.assertTrue(immediate_live_wavelength_matches(638, 647))
        self.assertFalse(immediate_live_wavelength_matches(647, 561))
        self.assertFalse(immediate_live_wavelength_matches(None, 638))


class KopinSlmImmediateScanTimingTests(unittest.TestCase):
    def test_scan_waits_after_select_before_reading_activation_type(self):
        class LaggingActivationSdk:
            def __init__(self):
                self.selected = 0
                self.settled = False
                self.activation = {
                    0: R11_ACTIVATION_TYPE_HARDWARE,
                    1: R11_ACTIVATION_TYPE_IMMEDIATE,
                }

            def get_running_order_count(self):
                return 2

            def get_running_order_name(self, index):
                return ["488_1.75_2d_10ms", "488_1.75_2d_imm_f1"][index]

            def get_selected_running_order(self):
                return self.selected

            def set_selected_running_order_blind(self, index):
                self.selected = index
                self.settled = False
                return True

            def set_selected_running_order(self, index):
                self.selected = index
                self.settled = False

            def get_running_order_activation_type(self):
                if not self.settled:
                    return R11_ACTIVATION_TYPE_HARDWARE
                return self.activation[self.selected]

        sdk = LaggingActivationSdk()
        adapter = KopinSlmAdapter()
        adapter._initialized = True
        adapter._device_open = True
        adapter._sdk = sdk

        def mark_settled(_duration):
            sdk.settled = True

        with mock.patch("sim_control.adapters.time.sleep", side_effect=mark_settled) as sleep:
            scan = adapter.list_running_orders_with_activation()

        by_name = {item["name"]: item for item in scan}
        self.assertFalse(by_name["488_1.75_2d_10ms"]["is_immediate"])
        self.assertTrue(by_name["488_1.75_2d_imm_f1"]["is_immediate"])
        self.assertGreaterEqual(sleep.call_count, 2)

    def test_select_running_order_waits_before_returning_activation_type(self):
        class LaggingSelectSdk:
            def __init__(self):
                self.selected = 0
                self.settled = False

            def set_selected_running_order(self, index):
                self.selected = index
                self.settled = False

            def get_running_order_name(self, index):
                self.assert_selected = index
                return "488_1.75_2d_imm_f1"

            def get_running_order_activation_type(self):
                if not self.settled:
                    return R11_ACTIVATION_TYPE_HARDWARE
                return R11_ACTIVATION_TYPE_IMMEDIATE

        sdk = LaggingSelectSdk()
        adapter = KopinSlmAdapter()
        adapter._initialized = True
        adapter._device_open = True
        adapter._sdk = sdk

        def mark_settled(_duration):
            sdk.settled = True

        with mock.patch("sim_control.adapters.time.sleep", side_effect=mark_settled) as sleep:
            result = adapter.select_running_order(28)

        self.assertEqual(result["running_order_name"], "488_1.75_2d_imm_f1")
        self.assertEqual(result["activation_type"], R11_ACTIVATION_TYPE_IMMEDIATE)
        self.assertEqual(result["pattern_result"].metadata["activation_type"], R11_ACTIVATION_TYPE_IMMEDIATE)
        sleep.assert_called_once()


class ImmediateRunningOrderScanTests(unittest.TestCase):
    def setUp(self):
        self.controller = _make_sim_controller()

    def tearDown(self):
        self.controller.shutdown()

    def test_legacy_diameter_ro_cannot_enter_dropdown_or_drive_laser(self):
        scan = [{
            "index": 101,
            "name": "488_3.5_2d_imm_f1",
            "activation_type": R11_ACTIVATION_TYPE_IMMEDIATE,
            "is_immediate": True,
        }]
        with mock.patch.object(
            self.controller.slm_adapter, "list_running_orders", return_value=[(101, scan[0]["name"])]
        ):
            with self.assertRaisesRegex(HardwareError, "Unsupported mask radius"):
                self.controller.refresh_slm_repertoire()
        self.assertEqual(self.controller.list_immediate_dropdown_running_orders(), [])
        self.assertEqual(self.controller._immediate_ro_indices, set())
        self.assertIsNone(self.controller.mask_radius_mm)
        with mock.patch.object(self.controller.daq_adapter, "set_line") as set_line:
            with self.assertRaises(HardwareError):
                self.controller.activate_immediate_running_order(101, 488)
        set_line.assert_not_called()

    def test_scan_classifies_only_immediate(self):
        immediate = self.controller.refresh_immediate_running_orders()
        names = {item["name"] for item in immediate}
        expected = {
            name
            for wavelength in (488, 405, 561, 647)
            for name in [*(f"{wavelength}_1.75_2d_imm_f{i}" for i in range(1, 10)), f"{wavelength}_1.75_2d_imm_3dir"]
        }
        self.assertEqual(names, expected)
        # 全部 immediate 项的 activation_type 必须是 0x01。
        self.assertTrue(all(item["activation_type"] == 0x01 for item in immediate))
        # 普通 / z-scan RO 不得进 immediate 集合。
        self.assertNotIn("488_1.75_2d_10ms", names)
        self.assertNotIn("488_1.75_2d_zscan3p_8ms", names)

    def test_list_immediate_filters_by_wavelength(self):
        self.controller.refresh_immediate_running_orders()
        items_488 = self.controller.list_immediate_running_orders(488)
        by_name = {item["name"]: item for item in items_488}
        self.assertTrue(by_name["488_1.75_2d_imm_f1"]["selectable"])
        self.assertFalse(by_name["561_1.75_2d_imm_f1"]["selectable"])
        items_561 = self.controller.list_immediate_running_orders(561)
        by_name_561 = {item["name"]: item for item in items_561}
        self.assertTrue(by_name_561["561_1.75_2d_imm_f1"]["selectable"])
        self.assertFalse(by_name_561["647_1.75_2d_imm_f1"]["selectable"])
        items_638 = self.controller.list_immediate_running_orders(638)
        by_name_638 = {item["name"]: item for item in items_638}
        self.assertTrue(by_name_638["647_1.75_2d_imm_f1"]["selectable"])

    def test_preview_dropdown_includes_non_immediate_diagnostics_but_live_list_does_not(self):
        custom_scan = [
            {
                "index": 28,
                "name": "488_1.75_2d_imm_f1",
                "activation_type": R11_ACTIVATION_TYPE_HARDWARE,
                "is_immediate": False,
            },
            {
                "index": 29,
                "name": "488_1.75_2d_imm_f2",
                "activation_type": R11_ACTIVATION_TYPE_IMMEDIATE,
                "is_immediate": True,
            },
            {
                "index": 30,
                "name": "488_1.75_2d_live_imm",
                "activation_type": R11_ACTIVATION_TYPE_IMMEDIATE,
                "is_immediate": True,
            },
        ]
        with mock.patch.object(
            self.controller.slm_adapter, "list_running_orders",
            return_value=[(item["index"], item["name"]) for item in custom_scan],
        ), mock.patch.object(self.controller.slm_adapter, "list_running_orders_with_activation", return_value=custom_scan):
            self.controller.refresh_slm_repertoire()
            immediate = self.controller.refresh_immediate_running_orders()

        self.assertEqual([item["name"] for item in immediate], ["488_1.75_2d_imm_f2"])
        dropdown_items = self.controller.list_immediate_dropdown_running_orders()
        self.assertEqual([item["name"] for item in dropdown_items], ["488_1.75_2d_imm_f1", "488_1.75_2d_imm_f2"])
        self.assertFalse(dropdown_items[0]["selectable"])
        self.assertIn("488_1.75_2d_imm_f1", self.controller.immediate_running_order_warnings(488)[0])
        # 全部 ACT_IMMEDIATE 索引仍用于正式采集排除；找样品激活只允许新命名组。
        self.assertEqual(self.controller._immediate_ro_indices, {29, 30})
        self.assertEqual(self.controller._immediate_live_ro_indices, {29})

    def test_legacy_red_non_immediate_warning_is_filtered_as_638_only(self):
        custom_scan = [
            {
                "index": 31,
                "name": "647_1.75_2d_imm_f1",
                "activation_type": R11_ACTIVATION_TYPE_HARDWARE,
                "is_immediate": False,
            },
        ]
        with mock.patch.object(
            self.controller.slm_adapter, "list_running_orders",
            return_value=[(item["index"], item["name"]) for item in custom_scan],
        ), mock.patch.object(self.controller.slm_adapter, "list_running_orders_with_activation", return_value=custom_scan):
            self.controller.refresh_slm_repertoire()
            self.controller.refresh_immediate_running_orders()

        warnings_638 = self.controller.immediate_running_order_warnings(638)
        self.assertEqual(len(warnings_638), 1)
        self.assertIn("647_1.75_2d_imm_f1", warnings_638[0])
        self.assertEqual(self.controller.immediate_running_order_warnings(561), [])

    def test_formal_selection_excludes_immediate_indices(self):
        # 即便构造一个"会被正式正则匹配但落在 exclude 集合"的 index，也必须被跳过。
        running_orders = [
            (0, "488_1.75_2d_10ms"),
            (1, "488_1.75_2d_10ms"),  # 同名，模拟巧合命名的 immediate RO
        ]
        # 不排除：选到 index 0。
        idx, name, _ = find_best_running_order(running_orders, 488, 11_000)
        self.assertEqual(idx, 0)
        # 排除 0：退到 index 1。
        idx, name, _ = find_best_running_order(running_orders, 488, 11_000, exclude_indices={0})
        self.assertEqual(idx, 1)
        # 排除全部：无匹配。
        idx, name, warnings = find_best_running_order(running_orders, 488, 11_000, exclude_indices={0, 1})
        self.assertIsNone(idx)
        self.assertTrue(warnings)

    def test_select_running_order_for_task_skips_immediate(self):
        self.controller.refresh_immediate_running_orders()
        # immediate 名字（488_1.75_2d_imm_f1）本就不撞正式正则，正式选择应选到正式 RO。
        payload = self.controller.select_running_order_for_task(488, 11_000)
        self.assertEqual(payload["running_order_name"], "488_1.75_2d_10ms")

    def test_disconnect_clears_immediate_state(self):
        self.controller.refresh_immediate_running_orders()
        self.assertTrue(self.controller._immediate_ro_indices)
        self.controller.disconnect_slm()
        # 断开后 controller 自洽：immediate 缓存清空，不再喂 exclude_indices。
        self.assertEqual(self.controller._immediate_ro_indices, set())
        self.assertEqual(self.controller.list_immediate_running_orders(), [])
        self.assertFalse(self.controller.is_immediate_live_active)


class ImmediateLaserDriveTests(unittest.TestCase):
    def setUp(self):
        self.controller = _make_sim_controller()
        self.controller.refresh_immediate_running_orders()
        self.daq = self.controller.daq_adapter
        # 488 immediate RO 的 index。
        self.ro_488 = next(
            item["index"]
            for item in self.controller.list_immediate_running_orders()
            if item["name"] == "488_1.75_2d_imm_f1"
        )

    def tearDown(self):
        self.controller.shutdown()

    def _refresh_custom_immediate_scan(self, scan: list[dict[str, object]]) -> None:
        orders_patch = mock.patch.object(
            self.controller.slm_adapter, "list_running_orders",
            return_value=[(item["index"], item["name"]) for item in scan],
        )
        orders_patch.start()
        self.addCleanup(orders_patch.stop)
        self.controller.refresh_slm_repertoire()
        with mock.patch.object(self.controller.slm_adapter, "list_running_orders_with_activation", return_value=scan):
            self.controller.refresh_immediate_running_orders()

    def _activate_custom_ro(self, ro_index: int, ro_name: str, wavelength_nm: int) -> dict[str, object]:
        with mock.patch.object(
            self.controller.slm_adapter,
            "select_running_order",
            return_value={
                "running_order_index": ro_index,
                "running_order_name": ro_name,
                "activation_type": R11_ACTIVATION_TYPE_IMMEDIATE,
            },
        ):
            with mock.patch.object(self.controller.slm_adapter, "activate_prepared_patterns"):
                return self.controller.activate_immediate_running_order(ro_index, wavelength_nm)

    def test_activate_drives_correct_laser_line_high(self):
        self.controller.activate_immediate_running_order(self.ro_488, 488)
        self.assertTrue(self.controller.is_immediate_live_active)
        # 默认 laser_488_line = Dev1/port0/line10 → set_line(("Dev1", 10, True))。
        self.assertIn(("Dev1", 10, True), self.daq.set_line_calls)

    def test_405_and_561_immediate_drive_matching_laser_lines(self):
        custom_scan = [
            {
                "index": 101,
                "name": "405_1.75_2d_imm_f1",
                "activation_type": R11_ACTIVATION_TYPE_IMMEDIATE,
                "is_immediate": True,
            },
            {
                "index": 102,
                "name": "561_1.75_2d_imm_f1",
                "activation_type": R11_ACTIVATION_TYPE_IMMEDIATE,
                "is_immediate": True,
            },
        ]
        self._refresh_custom_immediate_scan(custom_scan)

        items_405 = {item["name"]: item for item in self.controller.list_immediate_running_orders(405)}
        items_561 = {item["name"]: item for item in self.controller.list_immediate_running_orders(561)}
        self.assertTrue(items_405["405_1.75_2d_imm_f1"]["selectable"])
        self.assertTrue(items_561["561_1.75_2d_imm_f1"]["selectable"])

        self._activate_custom_ro(101, "405_1.75_2d_imm_f1", 405)
        self.assertIn(("Dev1", 9, True), self.daq.set_line_calls)
        self.controller.stop_immediate_live()

        self._activate_custom_ro(102, "561_1.75_2d_imm_f1", 561)
        self.assertIn(("Dev1", 11, True), self.daq.set_line_calls)

    def test_647_named_immediate_selectable_for_638_and_drives_638_line(self):
        custom_scan = [
            {
                "index": 201,
                "name": "647_1.75_2d_imm_f1",
                "activation_type": R11_ACTIVATION_TYPE_IMMEDIATE,
                "is_immediate": True,
            },
        ]
        self._refresh_custom_immediate_scan(custom_scan)

        items_638 = {item["name"]: item for item in self.controller.list_immediate_running_orders(638)}
        self.assertTrue(items_638["647_1.75_2d_imm_f1"]["selectable"])

        payload = self._activate_custom_ro(201, "647_1.75_2d_imm_f1", 638)
        self.assertEqual(payload["wavelength_nm"], 638)
        self.assertEqual(payload["running_order_name"], "647_1.75_2d_imm_f1")
        self.assertIn(("Dev1", 12, True), self.daq.set_line_calls)

    def test_647_named_immediate_rejected_for_non_red_without_laser(self):
        custom_scan = [
            {
                "index": 202,
                "name": "647_1.75_2d_imm_f1",
                "activation_type": R11_ACTIVATION_TYPE_IMMEDIATE,
                "is_immediate": True,
            },
        ]
        self._refresh_custom_immediate_scan(custom_scan)

        items_561 = {item["name"]: item for item in self.controller.list_immediate_running_orders(561)}
        self.assertFalse(items_561["647_1.75_2d_imm_f1"]["selectable"])

        before = list(self.daq.set_line_calls)
        with self.assertRaises(HardwareError):
            self.controller.activate_immediate_running_order(202, 561)
        self.assertFalse(self.controller.is_immediate_live_active)
        self.assertEqual(self.daq.set_line_calls, before)

    def test_stop_after_activate_sets_low(self):
        self.controller.activate_immediate_running_order(self.ro_488, 488)
        before = self.daq.set_all_low_calls
        self.controller.stop_immediate_live()
        self.assertFalse(self.controller.is_immediate_live_active)
        self.assertEqual(self.daq.set_all_low_calls, before + 1)

    def test_stop_when_idle_is_noop(self):
        before_lines = list(self.daq.set_line_calls)
        before_low = self.daq.set_all_low_calls
        self.controller.stop_immediate_live()  # 未激活
        self.assertEqual(self.daq.set_line_calls, before_lines)
        self.assertEqual(self.daq.set_all_low_calls, before_low)

    def test_wavelength_mismatch_rejected_no_laser(self):
        before = list(self.daq.set_line_calls)
        with self.assertRaises(HardwareError):
            self.controller.activate_immediate_running_order(self.ro_488, 561)
        self.assertFalse(self.controller.is_immediate_live_active)
        # 没有任何把激光线写高的调用。
        self.assertEqual(self.daq.set_line_calls, before)

    def test_non_immediate_index_rejected(self):
        with self.assertRaises(HardwareError):
            self.controller.activate_immediate_running_order(7, 488)  # 7 是正式/_ang0 RO
        self.assertFalse(self.controller.is_immediate_live_active)

    def test_activation_rechecks_current_activation_type_before_laser(self):
        before = list(self.daq.set_line_calls)
        with mock.patch.object(
            self.controller.slm_adapter,
            "select_running_order",
            return_value={
                "running_order_index": self.ro_488,
                "running_order_name": "488_1.75_2d_imm_f1",
                "activation_type": R11_ACTIVATION_TYPE_HARDWARE,
            },
        ):
            with self.assertRaisesRegex(HardwareError, "no longer ACT_IMMEDIATE"):
                self.controller.activate_immediate_running_order(self.ro_488, 488)
        self.assertEqual(self.daq.set_line_calls, before)
        self.assertFalse(self.controller.is_immediate_live_active)
        self.assertNotIn(self.ro_488, self.controller._immediate_live_ro_indices)

    def test_activation_failure_pulls_low_and_clears(self):
        before_low = self.daq.set_all_low_calls
        with mock.patch.object(
            self.controller.slm_adapter, "activate_prepared_patterns", side_effect=HardwareError("boom")
        ):
            with self.assertRaises(HardwareError):
                self.controller.activate_immediate_running_order(self.ro_488, 488)
        self.assertFalse(self.controller.is_immediate_live_active)
        # 失败路径 best-effort 拉低。
        self.assertEqual(self.daq.set_all_low_calls, before_low + 1)

    def test_stop_raises_and_keeps_state_when_low_fails(self):
        # 硬件安全回归（codex blocking B1）：stop 拉低失败时必须保留状态并抛错，绝不静默清状态，
        # 否则后续 stop 撞 no-op、无法重试，激光可能卡在高电平。
        self.controller.activate_immediate_running_order(self.ro_488, 488)
        self.assertTrue(self.controller.is_immediate_live_active)
        with mock.patch.object(self.daq, "set_all_low", side_effect=RuntimeError("daq down")):
            with self.assertRaises(HardwareError):
                self.controller.stop_immediate_live()
        # 关光失败 → 状态保留，arming line 不丢。
        self.assertTrue(self.controller.is_immediate_live_active)
        self.assertIsNotNone(self.controller._immediate_live_line)
        # DAQ 恢复后再次 stop：成功拉低并清状态（证明可重试，no-op 不会提前拦截）。
        before = self.daq.set_all_low_calls
        self.controller.stop_immediate_live()
        self.assertFalse(self.controller.is_immediate_live_active)
        self.assertIsNone(self.controller._immediate_live_line)
        self.assertEqual(self.daq.set_all_low_calls, before + 1)

    def test_activate_cleanup_keeps_arming_line_when_low_fails(self):
        # 硬件安全回归（codex blocking B1）：激活中途失败且清理拉低也失败时，保留 arming line，
        # 使后续 stop 能据此重试拉低（不能丢失"激光线可能已写高"的信息）。
        with mock.patch.object(
            self.controller.slm_adapter, "activate_prepared_patterns", side_effect=HardwareError("boom")
        ):
            with mock.patch.object(self.daq, "set_all_low", side_effect=RuntimeError("daq down")):
                with self.assertRaises(HardwareError):
                    self.controller.activate_immediate_running_order(self.ro_488, 488)
        self.assertFalse(self.controller.is_immediate_live_active)
        self.assertIsNotNone(self.controller._immediate_live_line)
        # DAQ 恢复后 stop 据保留的 line 重试拉低并清状态。
        self.controller.stop_immediate_live()
        self.assertIsNone(self.controller._immediate_live_line)

    def test_engaged_reflects_residual_arming_line_after_failed_cleanup(self):
        # codex round-2 blocking 回归：激活失败 + 清理拉低也失败 → active 仍 False，但 engaged
        # 必须为 True（保留 arming line、激光可能仍高），供正式采集互锁 fail-safe 拦截。
        with mock.patch.object(
            self.controller.slm_adapter, "activate_prepared_patterns", side_effect=HardwareError("boom")
        ):
            with mock.patch.object(self.daq, "set_all_low", side_effect=RuntimeError("daq down")):
                with self.assertRaises(HardwareError):
                    self.controller.activate_immediate_running_order(self.ro_488, 488)
        self.assertFalse(self.controller.is_immediate_live_active)
        self.assertTrue(self.controller.is_immediate_live_engaged)
        # DAQ 恢复后 stop → 清状态 → engaged 归 False。
        self.controller.stop_immediate_live()
        self.assertFalse(self.controller.is_immediate_live_engaged)


class ImmediateLiveGuiGuardTests(unittest.TestCase):
    """GUI 方法用 SimpleNamespace 假 self 调用，验证关键激光安全护栏。"""

    @classmethod
    def setUpClass(cls):
        from PyQt5 import QtWidgets

        cls._app = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])

    def _import_main(self):
        import types as _types

        sys.modules.setdefault("MCUTriggerThread", _types.ModuleType("MCUTriggerThread"))
        sys.modules.setdefault("mvsdk", _types.ModuleType("mvsdk"))
        sys.modules.setdefault("FastCameraThread", _types.ModuleType("FastCameraThread"))
        control_root = PROJECT_ROOT / "systems" / "microfluidics" / "control_wangbo"
        if str(control_root) not in sys.path:
            sys.path.insert(0, str(control_root))
        import importlib

        return importlib.import_module("control_wangbo.main")

    def _make_combo(self):
        from PyQt5 import QtWidgets

        return QtWidgets.QComboBox()

    def test_reset_dropdown_keeps_test_pattern_and_selects_none(self):
        main = self._import_main()
        combo = self._make_combo()
        window = SimpleNamespace(ui=SimpleNamespace(cmb_SLM_immediateRO=combo))
        main.MainWindow._reset_immediate_ro_dropdown(window)
        self.assertEqual(combo.count(), 2)
        self.assertEqual(combo.currentText(), "(none)")
        self.assertIsNone(combo.currentData())
        self.assertEqual(combo.itemText(1), "Test Pattern")
        self.assertEqual(combo.itemData(1), WHITE_TEST_PATTERN)

    def test_refresh_dropdown_shows_only_usable_patterns(self):
        main = self._import_main()
        combo = self._make_combo()
        window = SimpleNamespace(
            ui=SimpleNamespace(cmb_SLM_immediateRO=combo),
            sim_app_config=SimpleNamespace(selected_laser_nm=488),
            sim_immediate_ro_items=[
                {
                    "index": 28,
                    "name": "488_1.75_2d_imm_f1",
                    "parsed_wavelength_nm": 488,
                    "activation_type": R11_ACTIVATION_TYPE_HARDWARE,
                    "is_immediate": False,
                },
                {
                    "index": 29,
                    "name": "488_1.75_2d_imm_f2",
                    "parsed_wavelength_nm": 488,
                    "activation_type": R11_ACTIVATION_TYPE_IMMEDIATE,
                    "is_immediate": True,
                },
                {
                    "index": 30,
                    "name": "561_1.75_2d_imm_f1",
                    "parsed_wavelength_nm": 561,
                    "activation_type": R11_ACTIVATION_TYPE_IMMEDIATE,
                    "is_immediate": True,
                },
                {
                    "index": 31,
                    "name": "647_1.75_2d_imm_f1",
                    "parsed_wavelength_nm": 647,
                    "is_immediate": True,
                },
                {
                    "index": 32,
                    "name": "638_1.75_2d_imm_f2",
                    "parsed_wavelength_nm": 638,
                    "is_immediate": True,
                },
                {
                    "index": 33,
                    "name": "unknown_1.75_2d_imm_f1",
                    "parsed_wavelength_nm": None,
                    "is_immediate": True,
                },
            ],
        )
        red_patterns = [("647_1.75_2d_imm_f1", 31), ("638_1.75_2d_imm_f2", 32)]
        for wavelength, expected in (
            (488, [("488_1.75_2d_imm_f2", 29)]),
            (561, [("561_1.75_2d_imm_f1", 30)]),
            (638, red_patterns),
            (647, red_patterns),
            (405, []),
        ):
            with self.subTest(wavelength=wavelength):
                window.sim_app_config.selected_laser_nm = wavelength
                main.MainWindow.refresh_immediate_ro_dropdown(window)
                self.assertEqual(
                    [(combo.itemText(i), combo.itemData(i)) for i in range(combo.count())],
                    [("(none)", None), ("Test Pattern", WHITE_TEST_PATTERN), *expected],
                )
                self.assertEqual(combo.currentIndex(), 0)
                self.assertTrue(all(combo.model().item(i).isEnabled() for i in range(combo.count())))

    def _alignment_window(self):
        main = self._import_main()
        controller = _make_sim_controller()
        self.addCleanup(controller.shutdown)
        controller.refresh_immediate_running_orders()
        combo = self._make_combo()

        class AlignmentWindow(SimpleNamespace):
            def __getattr__(self, name):
                method = getattr(main.MainWindow, name, None)
                if isinstance(method, FunctionType):
                    return method.__get__(self)
                raise AttributeError(name)

        window = AlignmentWindow(
            ui=SimpleNamespace(cmb_SLM_immediateRO=combo),
            sim_camera_connected=False,
            sim_slm_connected=True,
            sim_app_config=SimpleNamespace(
                selected_laser_nm=488, backend=BackendConfig(simulation_mode=True)
            ),
            sim_acquisition_controller=controller,
            sim_immediate_ro_items=controller.list_immediate_dropdown_running_orders(),
            sim_immediate_live_active=False,
            sim_immediate_active_ro_index=None,
            sim_immediate_active_wavelength=None,
            _immediate_pending=None,
            _immediate_pending_token=0,
            sim_preview_started_confirmed=False,
            sim_preview_active=False,
            sim_preview_stop_in_progress=False,
            start_sim_preview=mock.Mock(),
        )
        window.refresh_immediate_ro_dropdown()
        combo.activated.connect(window.on_immediate_ro_changed)
        self.addCleanup(combo.deleteLater)
        return main, window, combo, controller

    def _pick_alignment_ro(self, combo, pattern=None):
        index = 0 if pattern is None else combo.findText(pattern)
        self.assertGreaterEqual(index, 0)
        combo.setCurrentIndex(index)
        combo.activated.emit(index)

    def test_test_pattern_works_without_a_recognized_repertoire_or_camera(self):
        _main, window, combo, controller = self._alignment_window()
        window.refresh_sim_settings_summary = mock.Mock()
        window._refresh_sim_save_path_preview = mock.Mock()
        controller.invalidate_slm_repertoire("unknown mask")
        window._clear_sim_slm_repertoire_widgets()

        self._pick_alignment_ro(combo, "Test Pattern")

        self.assertIsNone(controller.repertoire_profile)
        self.assertTrue(controller.slm_adapter.white_test_pattern_enabled)
        self.assertEqual(combo.currentData(), WHITE_TEST_PATTERN)
        self.assertEqual(controller.daq_adapter.set_line_calls[-1][-2:], (10, True))
        window.start_sim_preview.assert_not_called()
        self._pick_alignment_ro(combo)
        self.assertFalse(controller.slm_adapter.white_test_pattern_enabled)
        self.assertFalse(controller.is_immediate_live_engaged)

    def test_test_pattern_with_camera_waits_for_first_preview_frame(self):
        _main, window, combo, controller = self._alignment_window()
        window.sim_camera_connected = True
        window.sim_preview_active = True
        window.sim_preview_requested = True
        window.sim_preview_controller = None
        window.update_sim_camera_action_buttons = mock.Mock()

        self._pick_alignment_ro(combo, "Test Pattern")

        self.assertEqual(window._immediate_pending["ro_index"], WHITE_TEST_PATTERN)
        self.assertFalse(controller.slm_adapter.white_test_pattern_enabled)
        self.assertFalse(controller.daq_adapter.set_line_calls)
        window.slot_handle_sim_preview_status("preview_started", {})
        self.assertTrue(controller.slm_adapter.white_test_pattern_enabled)
        self.assertEqual(window.sim_immediate_active_ro_index, WHITE_TEST_PATTERN)
        self._pick_alignment_ro(combo)
        self.assertFalse(controller.is_immediate_live_engaged)

    def test_preview_first_frame_before_camera_worker_cleanup_preserves_test_pattern_request(self):
        for canceled in (False, True):
            with self.subTest(canceled=canceled):
                _main, window, combo, controller = self._alignment_window()
                window.sim_camera_connected = True
                window.sim_preview_active = True
                window.sim_preview_requested = True
                window.sim_preview_controller = None
                window.update_sim_camera_action_buttons = mock.Mock()
                self._pick_alignment_ro(combo, "Test Pattern")
                camera_worker = mock.Mock()
                window._sim_camera_apply_thread = camera_worker

                window.slot_handle_sim_preview_status("preview_started", {})

                self.assertIsNotNone(window._immediate_pending)
                self.assertFalse(controller.daq_adapter.set_line_calls)
                if canceled:
                    self._pick_alignment_ro(combo)
                window._on_sim_camera_apply_finished(camera_worker)
                camera_worker.deleteLater.assert_called_once()
                self.assertIsNone(window._immediate_pending)
                self.assertEqual(controller.slm_adapter.white_test_pattern_enabled, not canceled)

    def test_switch_from_test_pattern_with_unconfirmed_preview_stops_before_new_selection(self):
        _main, window, combo, controller = self._alignment_window()
        window.sim_camera_connected = True
        window.sim_preview_active = True
        window.sim_preview_started_confirmed = True
        self._pick_alignment_ro(combo, "Test Pattern")
        window.sim_preview_started_confirmed = False

        self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")

        self.assertFalse(controller.is_immediate_live_engaged)
        self.assertFalse(controller.slm_adapter.white_test_pattern_enabled)
        self.assertIsNone(window._immediate_pending)
        self.assertIsNone(combo.currentData())
        self.assertGreater(combo.findText("488_1.75_2d_imm_f1"), 0)

    def test_confirmed_preview_cannot_start_test_pattern_while_closing(self):
        _main, window, combo, controller = self._alignment_window()
        window.sim_camera_connected = True
        window.sim_preview_active = True
        window.sim_preview_started_confirmed = True
        window._sim_stage_position_closing = True

        self._pick_alignment_ro(combo, "Test Pattern")

        self.assertIsNone(combo.currentData())
        self.assertFalse(controller.slm_adapter.white_test_pattern_enabled)
        self.assertFalse(controller.daq_adapter.set_line_calls)

    def test_test_pattern_stop_can_retry_while_none_remains_selected(self):
        from PyQt5 import QtCore, QtTest

        main, window, combo, controller = self._alignment_window()
        window.sim_camera_connected = True
        window.sim_preview_active = True
        window.sim_preview_started_confirmed = True
        self._pick_alignment_ro(combo, "Test Pattern")
        slm = controller.slm_adapter
        with (
            mock.patch.object(slm, "set_white_test_pattern", side_effect=HardwareError("USB failed")),
            mock.patch.object(main.qw.QMessageBox, "warning") as warning,
        ):
            self._pick_alignment_ro(combo)

        warning.assert_called_once()
        self.assertIsNone(combo.currentData())
        self.assertTrue(controller.is_immediate_live_engaged)
        self.assertTrue(slm.white_test_pattern_enabled)
        self.assertTrue(window._sim_preview_pattern_stop_failed)
        with mock.patch.object(controller, "activate_immediate_running_order") as activate:
            self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")
        activate.assert_not_called()
        self.assertIsNone(combo.currentData())

        combo.showPopup()
        self._app.processEvents()
        QtTest.QTest.keyClick(combo.view(), QtCore.Qt.Key_Return)
        self.assertFalse(controller.is_immediate_live_engaged)
        self.assertFalse(slm.white_test_pattern_enabled)
        self.assertFalse(window._sim_preview_pattern_stop_failed)

    def test_select_immediate_without_camera_uses_slm_and_daq_only(self):
        main, window, combo, controller = self._alignment_window()
        with (
            mock.patch.object(main.qw.QMessageBox, "information") as info,
            mock.patch.object(controller.camera_adapter, "connect") as connect_camera,
            mock.patch.object(
                controller.slm_adapter,
                "select_running_order",
                wraps=controller.slm_adapter.select_running_order,
            ) as select_ro,
        ):
            self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")
        window.start_sim_preview.assert_not_called()
        connect_camera.assert_not_called()
        info.assert_not_called()
        select_ro.assert_called_once_with(combo.currentData())
        self.assertIsNone(window._immediate_pending)
        self.assertTrue(controller.is_immediate_live_engaged)
        self.assertEqual(controller.daq_adapter.set_line_calls[-1][-2:], (10, True))

    def test_alignment_switch_turns_laser_off_before_selecting_next_ro(self):
        _main, _window, combo, controller = self._alignment_window()
        self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")
        daq = controller.daq_adapter
        slm = controller.slm_adapter
        commands = mock.Mock()
        with (
            mock.patch.object(daq, "set_all_low", wraps=daq.set_all_low) as laser_off,
            mock.patch.object(slm, "select_running_order", wraps=slm.select_running_order) as select_ro,
            mock.patch.object(daq, "set_line", wraps=daq.set_line) as laser_on,
        ):
            commands.attach_mock(laser_off, "laser_off")
            commands.attach_mock(select_ro, "select_ro")
            commands.attach_mock(laser_on, "laser_on")
            self._pick_alignment_ro(combo, "488_1.75_2d_imm_f2")
        self.assertEqual(
            [call[0] for call in commands.mock_calls], ["laser_off", "select_ro", "laser_on"]
        )
        select_ro.assert_called_once_with(combo.currentData())

    def test_alignment_none_turns_laser_off(self):
        _main, window, combo, controller = self._alignment_window()
        self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")
        daq = controller.daq_adapter
        before_low = daq.set_all_low_calls
        self._pick_alignment_ro(combo)
        self.assertEqual(daq.set_all_low_calls, before_low + 1)
        self.assertFalse(controller.is_immediate_live_engaged)
        self.assertFalse(window._immediate_live_active_or_pending())

    def test_alignment_failed_stop_blocks_switch_and_can_be_retried(self):
        main, window, combo, controller = self._alignment_window()
        self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")
        daq = controller.daq_adapter
        with (
            mock.patch.object(daq, "set_all_low", side_effect=RuntimeError("DAQ down")),
            mock.patch.object(main.qw.QMessageBox, "warning"),
            mock.patch.object(controller.slm_adapter, "select_running_order") as select_ro,
        ):
            self._pick_alignment_ro(combo, "488_1.75_2d_imm_f2")
        select_ro.assert_not_called()
        self.assertTrue(window._immediate_live_active_or_pending())
        self.assertTrue(window._sim_alignment_engaged())
        self.assertIn("出光状态未知", combo.toolTip())
        before_low = daq.set_all_low_calls
        self._pick_alignment_ro(combo)
        self.assertEqual(daq.set_all_low_calls, before_low + 1)
        self.assertFalse(window._immediate_live_active_or_pending())

    def _alignment_scheduler(self, window):
        window.sim_app_config.backend.simulation_mode = False
        window.update_sim_camera_action_buttons = mock.Mock()
        jobs = []

        def enqueue(owner, operation, success, error, title):
            self.assertIsNone(getattr(owner, "_sim_hardware_command_thread", None))
            owner._sim_hardware_command_thread = mock.Mock()
            jobs.append((title, operation, success, error))
            return True

        def complete_job():
            _title, operation, success, error = jobs.pop(0)
            thread = window._sim_hardware_command_thread
            try:
                result = operation()
            except HardwareError as exc:
                error(str(exc))
            else:
                success(result)
            window._on_sim_hardware_command_thread_finished(thread)

        return jobs, enqueue, complete_job

    def test_alignment_close_while_laser_command_is_in_flight_waits_for_off(self):
        main, window, combo, controller = self._alignment_window()
        jobs, enqueue, complete_job = self._alignment_scheduler(window)
        close_event = mock.Mock()

        daq = controller.daq_adapter
        set_line = daq.set_line

        def close_after_high(*args, **kwargs):
            set_line(*args, **kwargs)
            window.closeEvent(close_event)
            close_event.ignore.assert_called_once()
            self.assertTrue(window._sim_alignment_engaged())
            self.assertEqual(jobs, [])

        before_low = daq.set_all_low_calls
        with (
            mock.patch.object(main.MainWindow, "_async_sim_hardware_available", return_value=True),
            mock.patch.object(main.MainWindow, "_start_sim_hardware_command", side_effect=enqueue),
            mock.patch.object(main.MainWindow, "_schedule_close_retry"),
            mock.patch.object(daq, "set_line", side_effect=close_after_high),
        ):
            self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")
            complete_job()
        self.assertFalse(controller.is_immediate_live_engaged)
        self.assertFalse(window._sim_alignment_engaged())
        self.assertEqual(daq.set_all_low_calls, before_low + 1)

    def test_alignment_close_after_native_return_still_turns_laser_off_after_close_timeout(self):
        main, window, combo, controller = self._alignment_window()
        jobs, enqueue, complete_job = self._alignment_scheduler(window)
        close_event = mock.Mock()
        with (
            mock.patch.object(main.MainWindow, "_async_sim_hardware_available", return_value=True),
            mock.patch.object(main.MainWindow, "_start_sim_hardware_command", side_effect=enqueue),
            mock.patch.object(main.MainWindow, "_schedule_close_retry", return_value=False),
        ):
            self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")
            _title, operation, success, _error = jobs.pop()
            thread = window._sim_hardware_command_thread
            result = operation()
            self.assertTrue(controller.is_immediate_live_engaged)

            window.closeEvent(close_event)
            close_event.ignore.assert_called_once()
            window._close_retry_timeout_reported = True
            success(result)
            window._on_sim_hardware_command_thread_finished(thread)
            self.assertEqual([job[0] for job in jobs], ["SLM alignment"])
            complete_job()
        self.assertFalse(controller.is_immediate_live_engaged)
        self.assertFalse(window._sim_alignment_engaged())

    def test_alignment_disconnect_waits_for_successful_laser_off(self):
        for off_fails in (False, True):
            with self.subTest(off_fails=off_fails):
                main, window, combo, controller = self._alignment_window()
                jobs, enqueue, complete_job = self._alignment_scheduler(window)
                window.ui.btn_SLM_connection = mock.Mock()
                window.update_sim_slm_controls = mock.Mock()
                window.refresh_sim_settings_summary = mock.Mock()
                window.refresh_sim_slm_devices = mock.Mock()
                window.sim_app_config.config_path = None
                daq = controller.daq_adapter
                set_line = daq.set_line
                commands = mock.Mock()

                def disconnect_after_high(*args, **kwargs):
                    set_line(*args, **kwargs)
                    window.toggle_sim_slm_connection()
                    self.assertEqual(jobs, [])

                with (
                    mock.patch.object(main.MainWindow, "_async_sim_hardware_available", return_value=True),
                    mock.patch.object(main.MainWindow, "_start_sim_hardware_command", side_effect=enqueue),
                    mock.patch.object(main.MainWindow, "_sim_runtime_ready", return_value=True),
                    mock.patch.object(main, "save_app_config"),
                    mock.patch.object(main.qw.QMessageBox, "warning"),
                    mock.patch.object(daq, "set_line", side_effect=disconnect_after_high),
                    mock.patch.object(daq, "set_all_low", wraps=daq.set_all_low) as laser_off,
                    mock.patch.object(
                        controller.slm_adapter, "disconnect", wraps=controller.slm_adapter.disconnect
                    ) as disconnect,
                ):
                    commands.attach_mock(laser_off, "laser_off")
                    commands.attach_mock(disconnect, "disconnect")
                    if off_fails:
                        laser_off.side_effect = RuntimeError("DAQ down")
                    self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")
                    complete_job()
                    if not off_fails:
                        self.assertEqual([job[0] for job in jobs], ["SLM disconnect"])
                        complete_job()

                self.assertEqual(jobs, [])
                self.assertEqual(window.sim_slm_connected, off_fails)
                self.assertEqual(controller.slm_adapter.is_connected(), off_fails)
                self.assertEqual(controller.is_immediate_live_engaged, off_fails)
                expected = ["laser_off"] if off_fails else ["laser_off", "disconnect"]
                self.assertEqual([call[0] for call in commands.mock_calls], expected)

    def test_alignment_blocks_other_hardware_entries_without_turning_laser_off(self):
        main, window, combo, controller = self._alignment_window()
        self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")
        daq = controller.daq_adapter
        before_low = daq.set_all_low_calls
        with (
            mock.patch.object(main.qw.QMessageBox, "information") as info,
            mock.patch.object(main.MainWindow, "_sim_runtime_ready") as runtime_ready,
        ):
            window.btn_sCMOS_connection_function()
            self.assertFalse(window.refresh_sim_camera_devices())
            window.on_main_daq_test_clicked()
            self.assertFalse(window.trigger_sim_raw_9frame_acquisition())
        self.assertEqual(info.call_count, 4)
        runtime_ready.assert_not_called()
        self.assertTrue(controller.is_immediate_live_engaged)
        self.assertEqual(daq.set_all_low_calls, before_low)

    def test_preview_stop_cancels_queued_immediate_activation_before_laser_on(self):
        main, window, combo, controller = self._alignment_window()
        window.sim_camera_connected = True
        window.sim_preview_active = True
        window.sim_preview_started_confirmed = True
        window.sim_preview_restart_requested = False
        jobs, enqueue, complete_job = self._alignment_scheduler(window)
        with (
            mock.patch.object(main.MainWindow, "_async_sim_hardware_available", return_value=True),
            mock.patch.object(main.MainWindow, "_start_sim_hardware_command", side_effect=enqueue),
        ):
            self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")
            self.assertEqual([job[0] for job in jobs], ["immediate-live activation"])
            window.slot_handle_sim_preview_status("preview_stopped", {})
            complete_job()
        self.assertFalse(controller.is_immediate_live_engaged)
        self.assertFalse(controller.daq_adapter.set_line_calls)

    def _stop_mode_window(self, main, stop_side_effect):
        controller = SimpleNamespace(
            stop_immediate_live=mock.Mock(side_effect=stop_side_effect)
        )
        return SimpleNamespace(
            _cancel_immediate_pending=mock.Mock(),
            sim_preview_planned_restart=True,
            sim_acquisition_controller=controller,
            sim_immediate_live_active=True,
            sim_immediate_active_ro_index=28,
            sim_immediate_active_wavelength=488,
            _reset_immediate_ro_dropdown=mock.Mock(),
        )

    def test_live_window_close_defers_laser_off_until_the_current_hardware_command_finishes(self):
        main, window, combo, controller = self._alignment_window()
        window.sim_camera_connected = True
        window.sim_preview_requested = True
        window.sim_preview_active = True
        window.sim_preview_started_confirmed = True
        window.sim_preview_restart_timer = mock.Mock()
        window.sim_preview_controller = SimpleNamespace(active=True, stopping=False, stop=mock.Mock())
        jobs, enqueue, complete_job = self._alignment_scheduler(window)
        with (
            mock.patch.object(main.MainWindow, "_async_sim_hardware_available", return_value=True),
            mock.patch.object(main.MainWindow, "_start_sim_hardware_command", side_effect=enqueue),
        ):
            self._pick_alignment_ro(combo, "488_1.75_2d_imm_f1")
            complete_job()
            self.assertTrue(controller.is_immediate_live_engaged)
            enqueue(window, lambda: None, lambda _result: None, mock.Mock(), "DAQ configuration")

            window._abort_sim_live_view()
            window.slot_handle_sim_preview_status("preview_stopped", {})
            self.assertFalse(window.sim_preview_requested)
            self.assertTrue(window._sim_live_stop_pending)
            self.assertEqual([job[0] for job in jobs], ["DAQ configuration"])
            self.assertTrue(controller.is_immediate_live_engaged)

            complete_job()
            self.assertEqual([job[0] for job in jobs], ["immediate-live stop"])
            complete_job()

        self.assertFalse(window._sim_live_stop_pending)
        self.assertFalse(controller.is_immediate_live_engaged)
        self.assertEqual(jobs, [])
        window.start_sim_preview.assert_not_called()

    def test_stop_immediate_live_mode_keeps_state_when_controller_fails(self):
        # 激光安全状态机回归（codex blocking B3）：controller 关光失败时，GUI 必须保留状态、
        # 不复位下拉，留待后续入口（preview_stopped/error、采集前互锁）重试关光。
        main = self._import_main()
        window = self._stop_mode_window(main, RuntimeError("daq down"))
        main.MainWindow.stop_immediate_live_mode(window)
        self.assertTrue(window.sim_immediate_live_active)
        self.assertEqual(window.sim_immediate_active_ro_index, 28)
        self.assertEqual(window.sim_immediate_active_wavelength, 488)
        window._reset_immediate_ro_dropdown.assert_not_called()
        # 两阶段 pending（激光未开）仍先被取消。
        window._cancel_immediate_pending.assert_called_once()

    def test_stop_immediate_live_mode_clears_state_on_success(self):
        # 正常路径：关光成功则清状态并复位下拉（保证修复未误伤常规行为）。
        main = self._import_main()
        window = self._stop_mode_window(main, None)
        main.MainWindow.stop_immediate_live_mode(window)
        self.assertFalse(window.sim_immediate_live_active)
        self.assertIsNone(window.sim_immediate_active_ro_index)
        self.assertIsNone(window.sim_immediate_active_wavelength)
        window._reset_immediate_ro_dropdown.assert_called_once()

    def test_stop_immediate_live_mode_can_keep_dropdown_on_success(self):
        # SIM9 采集前只需要关找样品激光，不应清空已扫描出的 immediate RO 列表。
        main = self._import_main()
        window = self._stop_mode_window(main, None)
        main.MainWindow.stop_immediate_live_mode(window, reset_dropdown=False)
        self.assertFalse(window.sim_immediate_live_active)
        self.assertIsNone(window.sim_immediate_active_ro_index)
        self.assertIsNone(window.sim_immediate_active_wavelength)
        window._reset_immediate_ro_dropdown.assert_not_called()

    def test_active_or_pending_consults_controller_residual_state(self):
        # codex round-2 blocking 回归：GUI active/pending 都空，但 controller 仍 engaged
        #（激活失败保留 arming line、激光可能高）时，正式采集互锁必须返回 True（fail-safe 拦截）。
        main = self._import_main()
        window = SimpleNamespace(
            sim_immediate_live_active=False,
            _immediate_pending=None,
            sim_acquisition_controller=SimpleNamespace(is_immediate_live_engaged=True),
        )
        self.assertTrue(main.MainWindow._immediate_live_active_or_pending(window))
        # 对照：controller 未 engaged + GUI 也空 → False（正常空闲不误拦正式采集）。
        window.sim_acquisition_controller = SimpleNamespace(is_immediate_live_engaged=False)
        self.assertFalse(main.MainWindow._immediate_live_active_or_pending(window))


if __name__ == "__main__":
    unittest.main()
