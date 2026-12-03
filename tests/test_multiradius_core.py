from __future__ import annotations

import copy
import unittest
from unittest import mock

from sim_control.models import (
    AppConfig, BackendConfig, ReconstructionConfig, SimTaskConfig, SUPPORTED_MASK_RADII_MM,
)


class MultiRadiusTests(unittest.TestCase):
    def test_schema_migrates_without_replacing_calibration(self):
        from sim_control.config_store import app_config_from_dict, app_config_to_dict
        config = AppConfig()
        payload = app_config_to_dict(config)
        payload["config_version"] = 20
        payload.pop("mask_radius_mm", None)
        payload["reconstruction"].pop("objective_id")
        payload["reconstruction"]["excitation_na"] = 1.47
        payload["reconstruction"]["estimated_params_488_path"] = "original.mat"
        restored = app_config_from_dict(payload)
        self.assertFalse(hasattr(restored, "mask_radius_mm"))
        self.assertEqual(restored.config_version, 23)
        self.assertEqual(restored.reconstruction.excitation_na, 1.47)
        self.assertEqual(restored.reconstruction.objective_id, "oil_100x")
        self.assertEqual(restored.reconstruction.estimated_params_488_path, "original.mat")
        self.assertNotIn("mask_radius_mm", app_config_to_dict(restored))
        restored.reconstruction.objective_id = "wi_60x"
        roundtripped = app_config_from_dict(app_config_to_dict(restored))
        self.assertEqual(roundtripped.reconstruction.objective_id, "wi_60x")

    def test_selectors_never_fall_back_across_radius(self):
        from sim_control.adapters import find_best_running_order, find_z_scan_running_order
        for radius in SUPPORTED_MASK_RADII_MM:
            with self.subTest(radius=radius):
                name = f"488_{radius}_2d_10ms"
                self.assertEqual(find_best_running_order([(1, "488_1.75_2d_10ms"), (3, name)], 488, 10_000, mask_radius_mm=radius)[:2], (1 if radius == 1.75 else 3, name))
                zname = f"647_{radius}_2d_zscan3p_8ms"
                self.assertEqual(find_z_scan_running_order([(4, zname)], 638, 8, mask_radius_mm=radius)[:2], (4, zname))
        self.assertIsNone(find_best_running_order([(1, "488_1.75_2d_10ms")], 488, 10_000, mask_radius_mm=1.2)[0])
        self.assertIsNone(find_z_scan_running_order([(1, "488_1.75_2d_zscan3p_8ms")], 488, 8, mask_radius_mm=1.2)[0])
        self.assertIsNone(find_best_running_order([(1, "488_3.5_2d_10ms")], 488, 10_000, mask_radius_mm=3.5)[0])

    def test_two_mm_numeric_tokens_match_all_exposure_buckets_and_red_zscan(self):
        from sim_control.adapters import find_best_running_order, find_z_scan_running_order
        for token in ("2", "2.0", "2.00"):
            with self.subTest(token=token):
                for exposure_us, bucket_ms in ((9_999, 1), (10_000, 10), (50_000, 50)):
                    name = f"488_{token}_2d_{bucket_ms}ms"
                    orders = [(0, f"488_1.75_2d_{bucket_ms}ms"), (1, name), (2, f"{name}_ang0")]
                    self.assertEqual(
                        find_best_running_order(orders, 488, exposure_us, mask_radius_mm=2.0)[:2],
                        (1, name),
                    )
                zname = f"647_{token}_2d_zscan3p_8ms"
                self.assertEqual(
                    find_z_scan_running_order([(4, zname)], 638, 8, mask_radius_mm=2.0)[:2],
                    (4, zname),
                )

    def test_effective_reconstruction_is_task_copy(self):
        from sim_control.illumination_na import effective_reconstruction_config
        cfg = ReconstructionConfig(use_saved_params=True, excitation_na=1.49, estimated_params_488_path="original.mat")
        before = copy.deepcopy(cfg)
        for radius in SUPPORTED_MASK_RADII_MM:
            effective = effective_reconstruction_config(cfg, radius)
            self.assertIsNot(effective, cfg)
            self.assertFalse(effective.use_saved_params)
            self.assertAlmostEqual(effective.excitation_na, radius * 0.75)
            self.assertEqual(effective.estimated_params_488_path, "original.mat")
        self.assertEqual(cfg, before)

    def test_controller_validates_effective_estimation_before_missing_saved_params(self):
        from sim_control.config_store import validate_app_config
        from sim_control.controller import SimAcquisitionController

        controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
        base = ReconstructionConfig(
            enabled=True, use_saved_params=True, saved_params_fallback="fail",
            otf_488_path=__file__, estimated_params_488_path="missing-original.mat",
            objective_id="wi_60x",
        )
        before = base.snapshot()
        controller.reconstruction_config = base
        try:
            controller.connect_slm()
            controller.signal_start_worker.disconnect()
            payloads = []
            controller.signal_start_worker.connect(payloads.append)
            with mock.patch("sim_control.controller.validate_app_config", wraps=validate_app_config) as validate:
                controller.start_single_acquisition(
                    SimTaskConfig(running_order_name="488_1.75_2d_10ms"),
                    prepare_running_order=True,
                )
            effective = validate.call_args.args[0].reconstruction
            self.assertFalse(effective.use_saved_params)
            self.assertAlmostEqual(effective.excitation_na, 0.7875)
            self.assertIsNot(effective, base)
            self.assertEqual(base, before)
            self.assertEqual(len(payloads), 1)
            self.assertEqual(payloads[0]["objective_id"], "wi_60x")
        finally:
            controller.shutdown()

    def test_controller_filters_and_rechecks_immediate_radius(self):
        from sim_control.controller import SimAcquisitionController
        from sim_control.errors import HardwareError
        controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
        try:
            controller.connect_slm()
            scan = controller.refresh_immediate_running_orders()
            controller.slm_adapter.load_repertoire(1.2)
            with self.assertRaises(HardwareError):
                controller.validate_slm_repertoire()
            controller.refresh_slm_repertoire()
            controller.refresh_immediate_running_orders()
            current = controller.list_immediate_running_orders(488)
            self.assertTrue(current)
            self.assertTrue(all("_1.2_" in item["name"] for item in current))
            with mock.patch.object(controller.daq_adapter, "set_line") as line:
                with self.assertRaises(HardwareError):
                    controller.activate_immediate_running_order(999, 488)
                line.assert_not_called()
            selected = controller.select_running_order_for_task(488, 10_000)
            self.assertEqual(selected["running_order_name"], "488_1.2_2d_10ms")
        finally:
            controller.shutdown()

    def test_invalid_radius_is_rejected(self):
        from sim_control.models import normalize_mask_radius_mm
        for bad in (0, 1.15, 3.5, True, "nan", None):
            with self.subTest(value=bad):
                with self.assertRaises(ValueError):
                    normalize_mask_radius_mm(bad)

    def test_worker_reconstruction_uses_actual_batch_radius_without_changing_saved_config(self):
        import numpy as np
        from sim_control.models import AcquisitionBatch
        from sim_control.pipeline import ReconstructionWorker

        base = ReconstructionConfig(use_saved_params=True, excitation_na=1.49,
                                    save_reconstruction_output=False)
        stack = np.zeros((9, 4, 4), dtype=np.uint16)
        warm = mock.Mock()
        warm.reconstruct.return_value = {"reconstruction": np.ones((8, 8), dtype=np.float32)}
        worker = ReconstructionWorker(base)
        with mock.patch.object(worker, "_get_warm_reconstructor", return_value=warm):
            for radius in (*SUPPORTED_MASK_RADII_MM, 1.75):
                batch = AcquisitionBatch("test", stack, [], 488, 10_000, [], {
                    "running_order_name": f"488_{radius}_2d_10ms",
                    "mask_radius_mm": radius,
                    "objective_id": "wi_60x",
                })
                result, _job = worker._run_gpu_wiener_reconstruction(batch, stack, base)
                kwargs = warm.reconstruct.call_args.kwargs
                self.assertFalse(kwargs["use_saved_params"])
                self.assertAlmostEqual(kwargs["excitation_na"], radius * 0.45)
                self.assertEqual(result.metadata["mask_radius_mm"], radius)
                self.assertEqual(result.metadata["objective_id"], "wi_60x")
            bad = AcquisitionBatch("bad", stack, [], 488, 10_000, [], {
                "running_order_name": "488_1.2_2d_10ms", "mask_radius_mm": 1.8,
            })
            with self.assertRaisesRegex(ValueError, "disagrees"):
                worker._run_gpu_wiener_reconstruction(bad, stack, base)
        self.assertTrue(base.use_saved_params)
        self.assertEqual(base.excitation_na, 1.49)

    def test_radius_refresh_requires_idle_without_touching_hardware(self):
        import threading
        from sim_control.controller import SimAcquisitionController
        from sim_control.errors import HardwareError

        controller = SimAcquisitionController(BackendConfig(simulation_mode=True))
        try:
            controller.connect_slm()
            controller._active_stop_events["active"] = threading.Event()
            with mock.patch.object(controller.daq_adapter, "set_all_low") as reset:
                with self.assertRaises(HardwareError):
                    controller.refresh_slm_repertoire()
            reset.assert_not_called()
            self.assertEqual(controller.mask_radius_mm, 1.75)
            controller._active_stop_events.clear()
            controller._immediate_live_active = True
            with self.assertRaises(HardwareError):
                controller.refresh_slm_repertoire()
        finally:
            controller.shutdown()

    def test_core_rejects_prepared_radius_before_hardware_or_motion(self):
        from sim_control.acquisition_core import run_single_acquisition
        from sim_control.errors import HardwareError
        from sim_control.models import DaqLineConfig, PatternPreparationResult, ZScanConfig

        cases = (
            ("488_1.2_2d_10ms", "488_1.75_2d_10ms", None),
            ("488_1.75_2d_10ms", "488_1.2_2d_10ms", None),
            ("488_1.2_2d_10ms", "488_1.2_2d_10ms", "488_1.8_2d_zscan3p_8ms"),
            ("488_1.2_2d_10ms", "488_1.2_2d_50ms", None),
        )
        for task_ro, prepared_ro, zscan_ro in cases:
            with self.subTest(task_ro=task_ro, prepared_ro=prepared_ro, zscan_ro=zscan_ro):
                camera, slm, daq, stage = (mock.Mock() for _ in range(4))
                zscan_pattern = (PatternPreparationResult(metadata={"running_order_name": zscan_ro})
                                 if zscan_ro else None)
                with self.assertRaises(HardwareError):
                    run_single_acquisition(
                        SimTaskConfig(mask_radius_mm=1.2, running_order_name=task_ro),
                        DaqLineConfig(),
                        PatternPreparationResult(metadata={"running_order_name": prepared_ro}),
                        camera, slm, daq, stage_adapter=stage,
                        z_scan_config=ZScanConfig(enabled=bool(zscan_ro)),
                        z_scan_pattern_result=zscan_pattern,
                    )
                for adapter in (camera, slm, daq, stage):
                    self.assertEqual(adapter.mock_calls, [])


if __name__ == "__main__":
    unittest.main()
