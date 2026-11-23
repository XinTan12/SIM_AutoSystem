from __future__ import annotations

import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


class SimulatedZStageAdapterTests(unittest.TestCase):
    def test_simulated_stage_connects_moves_and_reports_range(self):
        from sim_control.stage_adapter import SimulatedZStageAdapter

        stage = SimulatedZStageAdapter(start_um=10.0, min_um=0.0, max_um=20.0)

        self.assertFalse(stage.is_connected)
        stage.connect()
        self.assertTrue(stage.is_connected)
        self.assertEqual(stage.get_z_ranges_um(), (0.0, 20.0))

        stage.move_z_um(12.5)

        self.assertEqual(stage.get_position_um(), 12.5)
        self.assertEqual(stage.latest_position_um, 12.5)
        stage.disconnect()
        self.assertIsNone(stage.latest_position_um)
        self.assertEqual(stage.connect()["position_um"], 12.5)
        self.assertEqual(stage.latest_position_um, 12.5)

    def test_simulated_stage_rejects_nonfinite_readbacks_without_caching_them(self):
        from sim_control.stage_adapter import SimulatedZStageAdapter

        stage = SimulatedZStageAdapter(start_um=10.0)
        stage.connect()
        for position in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(position=position):
                stage._position_um = position
                with self.assertRaisesRegex(RuntimeError, "invalid position"):
                    stage.get_position_um()
                self.assertEqual(stage.latest_position_um, 10.0)

    def test_simulated_stage_rejects_out_of_range_moves(self):
        from sim_control.stage_adapter import SimulatedZStageAdapter

        stage = SimulatedZStageAdapter(start_um=10.0, min_um=0.0, max_um=20.0)
        stage.connect()

        with self.assertRaisesRegex(ValueError, "outside"):
            stage.move_z_um(25.0)

        self.assertEqual(stage.get_position_um(), 10.0)


class Ti2ZStageAdapterTests(unittest.TestCase):
    def test_ti2_connect_is_idempotent_but_refreshes_position_and_reopens_after_disconnect(self):
        from sim_control.stage_adapter import Ti2ZStageAdapter

        adapter = Ti2ZStageAdapter(device_index=2)
        sdk = SimpleNamespace(
            open=Mock(),
            close=Mock(),
            read_z_position_um=Mock(side_effect=[10.0, 12.5, 13.0]),
            get_z_ranges_um=lambda: {"physical": SimpleNamespace(lower_um=0.0, upper_um=100.0)},
        )
        adapter._stage = sdk

        self.assertEqual(adapter.connect()["position_um"], 10.0)
        self.assertEqual(adapter.connect()["position_um"], 12.5)
        sdk.open.assert_called_once_with(device_index=2)
        self.assertEqual(adapter.latest_position_um, 12.5)

        adapter.disconnect()
        sdk.close.assert_called_once_with()
        self.assertFalse(adapter.is_connected)
        self.assertIsNone(adapter.latest_position_um)
        self.assertEqual(adapter.connect()["position_um"], 13.0)
        self.assertEqual(sdk.open.call_count, 2)
        self.assertEqual(adapter.latest_position_um, 13.0)

    def test_concurrent_ti2_connect_attempts_open_the_shared_device_once(self):
        from sim_control.stage_adapter import Ti2ZStageAdapter

        adapter = Ti2ZStageAdapter()
        sdk = SimpleNamespace(
            open=Mock(),
            read_z_position_um=lambda: 12.5,
            get_z_ranges_um=lambda: {"physical": SimpleNamespace(lower_um=0.0, upper_um=100.0)},
        )
        adapter._stage = sdk
        ready = threading.Barrier(2)

        def connect_from_worker():
            ready.wait(timeout=2.0)
            return adapter.connect()

        with ThreadPoolExecutor(max_workers=2) as executor:
            pending = [executor.submit(connect_from_worker) for _ in range(2)]
            results = [future.result(timeout=2.0) for future in pending]

        sdk.open.assert_called_once_with(device_index=0)
        self.assertEqual([result["position_um"] for result in results], [12.5, 12.5])

    def test_ti2_readback_refreshes_cache_and_rejects_nonfinite_values(self):
        from sim_control.stage_adapter import Ti2ZStageAdapter

        adapter = Ti2ZStageAdapter()
        sdk = SimpleNamespace(read_z_position_um=Mock(return_value=10.0))
        adapter._stage = sdk
        adapter.is_connected = True
        self.assertEqual(adapter.get_position_um(), 10.0)
        self.assertEqual(adapter.latest_position_um, 10.0)
        sdk.read_z_position_um.return_value = 12.5
        self.assertEqual(adapter.get_position_um(), 12.5)
        self.assertEqual(adapter.latest_position_um, 12.5)

        for position in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(position=position):
                sdk.read_z_position_um.return_value = position
                with self.assertRaisesRegex(RuntimeError, "invalid Z position"):
                    adapter.get_position_um()
                self.assertEqual(adapter.latest_position_um, 12.5)

    def test_ti2_disconnect_failure_invalidates_cache_and_allows_reconnect(self):
        from sim_control.stage_adapter import Ti2ZStageAdapter

        adapter = Ti2ZStageAdapter()
        sdk = SimpleNamespace(
            open=Mock(),
            close=Mock(side_effect=RuntimeError("close failed")),
            read_z_position_um=Mock(side_effect=[12.5, 13.0]),
            get_z_ranges_um=lambda: {"physical": SimpleNamespace(lower_um=0.0, upper_um=100.0)},
        )
        adapter._stage = sdk
        adapter.connect()

        with self.assertRaisesRegex(RuntimeError, "close failed"):
            adapter.disconnect()

        self.assertFalse(adapter.is_connected)
        self.assertIsNone(adapter.latest_position_um)
        self.assertEqual(adapter.connect()["position_um"], 13.0)
        self.assertEqual(sdk.open.call_count, 2)
        self.assertTrue(adapter.is_connected)
        self.assertEqual(adapter.latest_position_um, 13.0)

    def test_ti2_stage_adapter_accepts_ti2_sdk_range_field_names(self):
        from sim_control.stage_adapter import Ti2ZStageAdapter

        adapter = Ti2ZStageAdapter()
        adapter._stage = SimpleNamespace(
            get_z_ranges_um=lambda: {
                "physical": SimpleNamespace(lower_um=0.0, upper_um=10000.0),
                "logical": SimpleNamespace(lower_um=0.0, upper_um=10000.0),
            }
        )
        adapter.is_connected = True

        self.assertEqual(adapter.get_z_ranges_um(), (0.0, 10000.0))

    def test_ti2_stage_adapter_keeps_min_max_range_fallback(self):
        from sim_control.stage_adapter import Ti2ZStageAdapter

        adapter = Ti2ZStageAdapter()
        adapter._stage = SimpleNamespace(
            get_z_ranges_um=lambda: {
                "physical": SimpleNamespace(min_um=-5.0, max_um=5.0),
            }
        )
        adapter.is_connected = True

        self.assertEqual(adapter.get_z_ranges_um(), (-5.0, 5.0))


if __name__ == "__main__":
    unittest.main()
