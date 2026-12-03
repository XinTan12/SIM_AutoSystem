from __future__ import annotations

import numpy as np
import pytest

from sim_control.live_histogram import calculate_gray_histogram, histogram_plot_bins


def test_raw_counts_and_population_statistics_for_strided_frame():
    source = np.array(
        [
            [0, 8, 1400, 8, 1400, 8, 65535, 8],
            [1401, 8, 4095, 8, 65535, 8, 0, 8],
        ],
        dtype=np.uint16,
    )
    original = source.copy()
    frame = source[:, ::2]

    histogram = calculate_gray_histogram(frame)

    np.testing.assert_array_equal(histogram.counts, np.bincount(frame.ravel(), minlength=65536))
    assert np.issubdtype(histogram.counts.dtype, np.integer)
    assert (histogram.minimum, histogram.maximum) == (0, 65535)
    assert histogram.mean == pytest.approx(frame.mean())
    assert histogram.standard_deviation == pytest.approx(frame.std())
    np.testing.assert_array_equal(source, original)


def test_auto_scale_resolves_each_gray_level_in_a_narrow_gradient():
    frame = np.arange(1400, 1481, dtype=np.uint16).reshape(9, 9)

    lower, upper, counts = histogram_plot_bins(calculate_gray_histogram(frame), full_range=False)

    assert (lower, upper) == (1400, 1480)
    np.testing.assert_array_equal(counts, np.ones(81, dtype=np.int64))


def test_auto_and_full_scales_bin_a_12_bit_ramp():
    frame = np.arange(4096, dtype=np.uint16).reshape(64, 64)
    histogram = calculate_gray_histogram(frame)

    lower, upper, auto_counts = histogram_plot_bins(histogram, full_range=False)
    assert (lower, upper) == (4, 4091)
    expected, _ = np.histogram(frame, bins=128, range=(lower - 0.5, upper + 0.5))
    np.testing.assert_array_equal(auto_counts, expected)
    assert int(auto_counts.sum()) == 4088

    lower, upper, full_counts = histogram_plot_bins(histogram, full_range=True)
    assert (lower, upper) == (0, 65535)
    np.testing.assert_array_equal(full_counts[:8], np.full(8, 512))
    np.testing.assert_array_equal(full_counts[8:], np.zeros(120))


@pytest.mark.parametrize("level", [0, 32000, 65535])
def test_constant_frame_has_one_peak_on_a_padded_bounded_axis(level):
    frame = np.full((32, 32), level, dtype=np.uint16)
    histogram = calculate_gray_histogram(frame)

    lower, upper, counts = histogram_plot_bins(histogram, full_range=False)

    assert 0 <= lower <= level <= upper <= 65535
    assert upper - lower >= 16
    np.testing.assert_array_equal(np.flatnonzero(counts), [level - lower])
    assert counts[level - lower] == frame.size
    assert (histogram.minimum, histogram.maximum, histogram.mean) == (level, level, level)
    assert histogram.standard_deviation == 0.0


def test_full_frame_histogram_preserves_both_phases_of_alternating_stripes():
    frame = np.tile(np.array([0, 4095], dtype=np.uint16), (512, 256))

    histogram = calculate_gray_histogram(frame)
    lower, upper, counts = histogram_plot_bins(histogram, full_range=False)

    assert (lower, upper) == (0, 4095)
    np.testing.assert_array_equal(histogram.counts[[0, 4095]], [frame.size // 2] * 2)
    np.testing.assert_array_equal(np.flatnonzero(counts), [0, 127])
    np.testing.assert_array_equal(counts[[0, 127]], [frame.size // 2] * 2)


def test_auto_scale_omits_sparse_outliers_but_full_counts_and_statistics_include_them():
    frame = np.tile(np.arange(1400, 1481, dtype=np.uint16), (64, 1))
    frame[0, :2] = [0, 65535]
    histogram = calculate_gray_histogram(frame)

    lower, upper, auto_counts = histogram_plot_bins(histogram, full_range=False)
    _, _, full_counts = histogram_plot_bins(histogram, full_range=True)

    assert (lower, upper) == (1400, 1480)
    assert int(auto_counts.sum()) == frame.size - 2
    assert int(full_counts.sum()) == frame.size
    np.testing.assert_array_equal(histogram.counts[[0, 65535]], [1, 1])
    np.testing.assert_array_equal(full_counts[[0, 127]], [1, 1])
    assert (histogram.minimum, histogram.maximum) == (0, 65535)
    assert histogram.mean == pytest.approx(frame.mean())
    assert histogram.standard_deviation == pytest.approx(frame.std())
