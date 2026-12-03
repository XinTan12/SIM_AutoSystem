"""Full-frame uint16 gray-level statistics for the SIM live display."""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np


_GRAY_LEVEL_COUNT = 65536
_MAX_GRAY = _GRAY_LEVEL_COUNT - 1
_MAX_PLOT_BINS = 128
_MIN_AUTO_SPAN = 16
_AUTO_TAIL_DIVISOR = 1000
_OPENCV_EXACT_COUNT_LIMIT = 2**24


@dataclass(frozen=True)
class GrayHistogram:
    counts: np.ndarray
    minimum: int
    maximum: int
    mean: float
    standard_deviation: float


def calculate_gray_histogram(frame: np.ndarray) -> GrayHistogram:
    """Count every pixel of a nonempty, two-dimensional uint16 frame."""
    if frame.size <= _OPENCV_EXACT_COUNT_LIMIT:
        counts = cv2.calcHist([frame], [0], None, [_GRAY_LEVEL_COUNT], [0, _GRAY_LEVEL_COUNT]).ravel()
    else:
        # OpenCV returns float32 counts, which cannot represent every larger integer exactly.
        counts = np.bincount(frame.ravel(), minlength=_GRAY_LEVEL_COUNT)
    counts = counts.astype(np.int64, copy=False)
    counts.setflags(write=False)

    levels = np.flatnonzero(counts)
    weights = counts[levels]
    mean = float(np.sum(levels * weights, dtype=np.float64) / frame.size)
    variance = np.sum((levels - mean) ** 2 * weights) / frame.size
    return GrayHistogram(counts, int(levels[0]), int(levels[-1]), mean, float(np.sqrt(variance)))


def histogram_plot_bins(histogram: GrayHistogram, *, full_range: bool) -> tuple[int, int, np.ndarray]:
    """Return inclusive gray limits and the counts in equally spaced display bins."""
    lower, upper = 0, _MAX_GRAY
    if not full_range:
        cumulative_counts = np.cumsum(histogram.counts)
        total = int(cumulative_counts[-1])
        trim = total // _AUTO_TAIL_DIVISOR
        percentiles = np.searchsorted(cumulative_counts, (trim, total - trim - 1), side="right")
        lower, upper = map(int, percentiles)
        if upper - lower < _MIN_AUTO_SPAN:
            padding = _MIN_AUTO_SPAN - (upper - lower)
            lower = min(max(0, lower - padding // 2), _MAX_GRAY - _MIN_AUTO_SPAN)
            upper = lower + _MIN_AUTO_SPAN

    gray_level_count = upper - lower + 1
    bin_count = min(_MAX_PLOT_BINS, gray_level_count)
    edges = np.linspace(-0.5, gray_level_count - 0.5, bin_count, endpoint=False)
    starts = np.ceil(edges).astype(np.intp)
    plot_counts = np.add.reduceat(histogram.counts[lower : upper + 1], starts)
    return lower, upper, plot_counts
