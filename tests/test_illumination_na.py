"""Physical NA stays constant when mask names switch from diameter to radius."""

from __future__ import annotations

import unittest

from sim_control.illumination_na import illumination_na_from_running_order_name


class IlluminationNATests(unittest.TestCase):
    def test_radius_names_preserve_physical_na_and_filename_precision(self):
        for wavelength in (405, 488, 561, 638, 647):
            for suffix in ("10ms", "zscan3p_8ms", "imm_f1", "imm_3dir"):
                with self.subTest(wavelength=wavelength, suffix=suffix):
                    value = illumination_na_from_running_order_name(
                        f"{wavelength}_1.75_2d_{suffix}"
                    )
                    self.assertEqual(value, 1.3125)
                    self.assertEqual(f"{value:.2f}", "1.31")

    def test_huairou_first_floor_objectives_match_workbook(self):
        for objective_id, radius, expected in (
            ("oil_100x", 1.7, 1.275),
            ("sil_100x", 1.1, 0.825),
            ("wi_60x", 1.75, 0.7875),
        ):
            with self.subTest(objective_id=objective_id):
                self.assertAlmostEqual(
                    illumination_na_from_running_order_name(f"488_{radius}_2d_10ms", objective_id),
                    expected,
                )

    def test_old_diameter_names_are_unavailable(self):
        for wavelength in (405, 488, 561, 638, 647):
            for token in ("3.5", "3.50", "03.5"):
                with self.subTest(wavelength=wavelength, token=token):
                    self.assertIsNone(
                        illumination_na_from_running_order_name(
                            f"{wavelength}_{token}_2d_10ms"
                        )
                    )

    def test_missing_invalid_and_nonpositive_radius_are_unavailable(self):
        for name in (
            None, "", "invalid", "bad_1.75_2d_10ms", "488_0_2d_10ms",
            "488_-1.75_2d_10ms", "488_nan_2d_10ms", "488_inf_2d_10ms",
        ):
            with self.subTest(name=name):
                self.assertIsNone(illumination_na_from_running_order_name(name))


if __name__ == "__main__":
    unittest.main()
