"""独立 SIM Live 窗口用合成帧验证显示和交互。"""

from __future__ import annotations

import math

import numpy as np
import pytest
from PyQt5 import QtCore, QtGui, QtTest, QtWidgets


class WorkArea:
    def __init__(self, width, height, dpr):
        self.geometry = QtCore.QRect(0, 0, width, height)
        self.dpr = dpr

    def availableGeometry(self):
        return self.geometry

    def devicePixelRatio(self):
        return self.dpr


@pytest.fixture
def live():
    from sim_control.live_view import SimLiveViewWindow

    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    parent = QtWidgets.QWidget()
    window = SimLiveViewWindow(parent)
    yield app, window
    window.hide()
    parent.close()
    window.deleteLater()
    parent.deleteLater()
    app.processEvents()


def test_live_window_is_hidden_by_default_and_close_requests_are_reusable(live):
    app, window = live
    closed = QtTest.QSignalSpy(window.close_requested)
    assert not window.isVisible()
    assert not window.isModal()
    assert not window.testAttribute(QtCore.Qt.WA_DeleteOnClose)
    assert not window.windowFlags() & QtCore.Qt.WindowStaysOnTopHint
    window.show()
    app.processEvents()
    window.hide()
    assert len(closed) == 0
    window.show()
    window.close()
    assert len(closed) == 1
    assert not window.isVisible()
    window.show()
    QtTest.QTest.keyClick(window, QtCore.Qt.Key_Escape)
    assert len(closed) == 2
    assert not window.isVisible()


def test_camera_settings_are_between_navigator_and_histogram(live):
    from sim_control.exposure_spinbox import SnappingExposureSpinBox

    app, window = live
    ui = window.ui
    window.show()
    window.resize(900, 820)
    app.processEvents()

    panel = ui.group_camera_settings
    assert ui.group_navigator.geometry().bottom() < panel.geometry().top()
    assert panel.geometry().bottom() < ui.group_histogram.geometry().top()
    fields = (
        (ui.cmb_sCMOS_imageSize, ui.cmb_sCMOS_bitDepth),
        (ui.spb_sCMOS_ROI_X, ui.spb_sCMOS_ROI_Y),
        (ui.spb_sCMOS_exposureTime, ui.cmb_sCMOS_laser),
    )
    for row, pair in enumerate(fields):
        for column, widget in enumerate(pair):
            assert ui.camera_settings_layout.itemAtPosition(2 * row + 1, column).widget() is widget
            assert widget.isVisible()
            assert panel.rect().contains(widget.geometry())

    exposure = ui.spb_sCMOS_exposureTime
    assert isinstance(exposure, SnappingExposureSpinBox)
    assert (exposure.minimum(), exposure.maximum(), exposure.value()) == (1, 10000, 10)
    assert not exposure.keyboardTracking()
    exposure.stepUp()
    assert exposure.value() == 20
    exposure.setValue(50)
    exposure.stepUp()
    assert exposure.value() == 100
    exposure.stepDown()
    assert exposure.value() == 50


def test_new_frames_display_native_readouts_without_manual_tools(live):
    app, window = live
    ui = window.ui
    assert not ui.check_auto.isChecked()
    window.show()
    app.processEvents()
    for name in ("button_tools", "group_display_range", "spin_black", "spin_white", "button_hi_lo"):
        assert window.findChild(QtWidgets.QWidget, name) is None
    assert ui.group_navigator.isVisible()
    assert ui.group_histogram.isVisible()
    frame = np.arange(10_000, dtype=np.uint16).reshape(100, 100) + 3000
    frame.flags.writeable = False
    window.set_frame(frame, 17)
    window.set_status("Paused")
    window.set_stage_position("24.57 µm", "stage source")
    assert ui.label_fps.text() == "FPS 17"
    assert ui.label_max_raw.text() == "Max Raw 12999"
    assert ui.label_status.text() == "Paused"
    assert ui.label_stage.text() == "Z 24.57 µm"
    assert ui.label_stage.toolTip() == "stage source"
    assert ui.label_histogram_range.text() == "Min 3000   Max 12999"
    assert frame[99, 99] == 12999
    window.clear_frame()
    assert ui.label_fps.text() == "FPS —"
    assert ui.label_max_raw.text() == "Max Raw —"
    assert ui.label_stage.text() == "Z 24.57 µm"
    assert not ui.button_one_to_one.isEnabled()
    assert ui.label_histogram_range.text() == "Min —   Max —"


def test_fit_preserves_image_aspect_and_one_to_one_reports_device_pixels(live):
    app, window = live
    ui = window.ui
    window.show()
    app.processEvents()
    frame = np.full((100, 200), 65535, dtype=np.uint16)
    window.set_frame(frame, 5)
    app.processEvents()
    fitted = window._image_rect(ui.image_view)
    assert fitted.width() / fitted.height() == pytest.approx(2)
    assert ui.image_view.rect().contains(fitted.toAlignedRect())
    assert "Fit" in ui.label_zoom.text()
    ui.button_one_to_one.click()
    assert window._image_rect(ui.image_view).width() * ui.image_view.devicePixelRatioF() == pytest.approx(200)
    assert "100%" in ui.label_zoom.text()
    image = ui.image_view.grab().toImage()
    assert image.pixelColor(image.width() // 2, image.height() // 2) == QtGui.QColor("white")


def test_wheel_anchors_camera_pixel_drag_and_navigator_move_the_same_view(live):
    app, window = live
    window.show()
    window.resize(900, 730)
    app.processEvents()
    frame = np.arange(768 * 1024, dtype=np.uint16).reshape(768, 1024)
    window.set_frame(frame, 43)
    view = window.ui.image_view
    anchor = QtCore.QPointF(view.rect().center() + QtCore.QPoint(28, 18))
    previous = window._frame_point(anchor, window._image_rect(view))
    wheel = QtGui.QWheelEvent(
        anchor, QtCore.QPointF(view.mapToGlobal(anchor.toPoint())),
        # Leave room to hold the anchor on both axes after the Fit letterbox disappears.
        QtCore.QPoint(), QtCore.QPoint(0, 360), QtCore.Qt.NoButton, QtCore.Qt.NoModifier,
        QtCore.Qt.NoScrollPhase, False,
    )
    app.sendEvent(view, wheel)
    after_zoom = window._frame_point(anchor, window._image_rect(view))
    assert after_zoom.x() == pytest.approx(previous.x())
    assert after_zoom.y() == pytest.approx(previous.y())
    assert "Fit" not in window.ui.label_zoom.text()

    QtTest.QTest.mousePress(view, QtCore.Qt.LeftButton, pos=anchor.toPoint())
    target = anchor + QtCore.QPointF(36, 16)
    drag = QtGui.QMouseEvent(
        QtCore.QEvent.MouseMove, target, QtCore.Qt.NoButton, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier,
    )
    app.sendEvent(view, drag)
    QtTest.QTest.mouseRelease(view, QtCore.Qt.LeftButton, pos=target.toPoint())
    source = window._frame_point(anchor, window._image_rect(view))
    assert source.x() < previous.x()
    assert source.y() < previous.y()
    x, y = int(after_zoom.x()), int(after_zoom.y())
    assert window.ui.label_cursor.text() == f"X {x}   Y {y}   Raw {int(frame[y, x])}"

    navigator = window.ui.navigator_view
    mini = window._image_rect(navigator)
    QtTest.QTest.mouseClick(navigator, QtCore.Qt.LeftButton, pos=(mini.bottomRight() - QtCore.QPointF(2, 2)).toPoint())
    viewport = window._image_rect(view)
    assert window._frame_point(anchor, viewport).x() > previous.x()
    pixels, _destination = window._sample_viewport(
        viewport, viewport.intersected(QtCore.QRectF(view.rect())), view.devicePixelRatioF(),
    )
    assert pixels.shape[0] <= math.ceil(view.height() * view.devicePixelRatioF())
    assert pixels.shape[1] <= math.ceil(view.width() * view.devicePixelRatioF())


def test_auto_smooths_each_new_frame_once_and_restores_full_gray_range(live):
    app, window = live
    window.show()
    app.processEvents()
    frame = np.arange(4096, dtype=np.uint16).reshape(64, 64) + 1000
    window.set_frame(frame, 30)
    ui = window.ui
    histogram = window._histogram
    ui.check_auto.setChecked(True)
    first = window._contrast_window
    assert first[0] == pytest.approx(1020.475)
    assert first[1] == pytest.approx(5095 + 0.05 * (5095 - first[0]))
    assert window._histogram is histogram

    second = frame + 4000
    window.set_frame(second, 30)
    smoothed = window._contrast_window
    # Upper limit expands fully on the first bright frame, no white clipping.
    assert smoothed == pytest.approx((first[0] + 1000, first[1] + 4000))
    assert window._lut[second.max()] < 255
    window.set_frame(second, 29)
    window.resize(900, 640)
    ui.button_fit.click()
    ui.image_view.grab()
    assert window._contrast_window == smoothed
    assert ui.label_fps.text() == "FPS 29"

    ui.check_auto.setChecked(False)
    assert window._contrast_window == (0, 65535)


def test_histogram_and_overview_refresh_visible_latest_frame_at_five_hz(live, monkeypatch):
    import sim_control.live_view as live_view

    app, window = live
    now = 10.0
    monkeypatch.setattr(live_view, "monotonic", lambda: now)
    window.show()
    app.processEvents()
    window.hide()
    dark = np.zeros((512, 512), dtype=np.uint16)
    bright = np.full_like(dark, 65535)
    window.set_frame(dark, 1)
    assert window._histogram is None

    window.show()
    assert window._histogram.counts[0] == dark.size
    app.processEvents()
    window.ui.navigator_view.grab()
    initial_overview = window._navigator_image
    assert initial_overview is not None
    now += 0.10
    window.set_frame(bright, 2)
    window.ui.navigator_view.grab()
    assert window._histogram.counts[0] == dark.size
    assert window._navigator_image is initial_overview
    now += 0.12
    window.set_frame(bright, 3)
    window.ui.navigator_view.grab()
    assert window._histogram.counts[-1] == bright.size
    assert window._navigator_image is not initial_overview
    image = window._navigator_image
    assert image.pixelColor(image.width() // 2, image.height() // 2) == QtGui.QColor("white")
    window.clear_frame()
    assert window._histogram is None


@pytest.mark.parametrize("work_area", ["native", "fit", "compact"])
def test_default_canvas_fits_available_screen_and_reopen_keeps_size(live, monkeypatch, work_area):
    app, window = live
    dpr = window.devicePixelRatioF()
    target = math.ceil(1024 / dpr)
    if work_area == "compact":
        minimum = window.minimumSizeHint()
        screen = WorkArea(max(400, minimum.width() + 8), max(300, minimum.height() + 8), dpr)
    else:
        screen = WorkArea(target + 400, target + (300 if work_area == "native" else 0), dpr)
    size_on_show = window._size_initial_viewport
    monkeypatch.setattr(window, "_size_initial_viewport", lambda _: size_on_show(screen))
    # A pending frame should also use the viewport chosen when the window first opens.
    window.set_frame(np.zeros((1024, 1024), dtype=np.uint16), 15)
    window.show()
    app.processEvents()
    view = window.ui.image_view
    displayed = window._image_rect(view)
    assert QtCore.QRectF(view.rect()).contains(displayed)
    assert screen.geometry.contains(window.frameGeometry())
    if work_area == "native":
        assert view.size() == QtCore.QSize(target, target)
        assert displayed.width() * view.devicePixelRatioF() == pytest.approx(1024)
        assert window.ui.label_zoom.text() == "100%"
    else:
        assert min(view.width(), view.height()) < target
        assert window.ui.label_zoom.text().startswith("Fit ")

    window.resize(window.width() + 55, window.height() + 34)
    app.processEvents()
    resized = window.size()
    window.hide()
    window.show()
    assert window.size() == resized


def test_navigator_height_matches_square_or_wide_overview_and_can_shrink(live):
    app, window = live
    window.show()
    window.resize(900, 820)
    app.processEvents()
    ui = window.ui
    window.set_frame(np.zeros((512, 512), dtype=np.uint16), 8)
    app.processEvents()
    assert ui.navigator_view.height() == ui.navigator_view.width()
    window.set_frame(np.zeros((256, 512), dtype=np.uint16), 8)
    app.processEvents()
    assert ui.navigator_view.height() == ui.navigator_view.width() // 2
    assert ui.group_histogram.height() > ui.group_navigator.height()

    window.set_frame(np.zeros((512, 512), dtype=np.uint16), 8)
    compact_size = QtCore.QSize(500, 420).expandedTo(window.minimumSizeHint())
    window.resize(compact_size)
    app.processEvents()
    assert window.size() == compact_size
    assert ui.navigator_view.height() < ui.navigator_view.width()
    assert ui.histogram_view.height() >= ui.histogram_view.minimumHeight()


def test_short_window_scrolls_the_sidebar_without_moving_the_image(live):
    app, window = live
    ui = window.ui
    window.show()
    window.resize(600, 680)
    app.processEvents()

    sidebar = ui.sidebar_scroll
    scrollbar = sidebar.verticalScrollBar()
    assert scrollbar.maximum() == 0
    window.resize(500, 320)
    app.processEvents()
    assert scrollbar.maximum() > 0
    assert sidebar.horizontalScrollBar().maximum() == 0
    canvas_geometry = ui.image_view.geometry()

    sidebar.ensureWidgetVisible(ui.group_histogram, 0, 0)
    app.processEvents()
    histogram_geometry = QtCore.QRect(
        ui.group_histogram.mapTo(sidebar.viewport(), QtCore.QPoint()),
        ui.group_histogram.size(),
    )
    assert sidebar.viewport().rect().contains(histogram_geometry)
    assert ui.image_view.geometry() == canvas_geometry

    sidebar.ensureWidgetVisible(ui.cmb_sCMOS_imageSize)
    app.processEvents()
    size_selector = ui.cmb_sCMOS_imageSize
    assert sidebar.viewport().rect().contains(
        QtCore.QRect(size_selector.mapTo(sidebar.viewport(), QtCore.QPoint()), size_selector.size())
    )


def test_histogram_plots_distinct_raw_peaks_and_updates_modes_from_cache(live):
    app, window = live
    window.show()
    window.resize(900, 730)
    app.processEvents()
    ui = window.ui
    frame = np.full((512, 512), 142, dtype=np.uint16)
    frame[:, 1::2] = 384
    frame[0, 0] = 65535
    window.set_frame(frame, 20)
    histogram = window._histogram
    assert histogram.counts[142] == frame.size // 2 - 1
    assert histogram.counts[384] == frame.size // 2
    assert histogram.mean == pytest.approx(frame.mean())
    assert histogram.standard_deviation == pytest.approx(frame.std())
    assert ui.label_histogram_min.text() == "142"
    assert ui.label_histogram_max.text() == "384"
    assert ui.label_histogram_range.text() == "Min 142   Max 65535"
    assert ui.label_histogram_stats.text() == f"Mean {frame.mean():.2f}   SD {frame.std():.2f}"
    image = ui.histogram_view.grab().toImage()
    # At mid height the alternating raw values must appear as well-separated columns.
    bars = [x for x in range(image.width()) if image.pixelColor(x, image.height() // 2) == QtGui.QColor("#67c6b9")]
    assert bars and max(bars) - min(bars) > image.width() / 2

    ui.check_histogram_full_range.click()
    assert ui.label_histogram_min.text() == "0"
    assert ui.label_histogram_max.text() == "65535"
    canvas = ui.histogram_view
    linear = canvas.grab().toImage()
    ui.check_histogram_log.click()
    assert canvas.grab().toImage() != linear
    assert window._histogram is histogram
    assert window._contrast_window == (0, 65535)


def test_histogram_draws_a_single_peak_for_a_zero_frame(live):
    app, window = live
    window.show()
    app.processEvents()
    frame = np.zeros((64, 64), dtype=np.uint16)
    window.set_frame(frame, 10)
    assert window.ui.label_histogram_range.text() == "Min 0   Max 0"
    assert window.ui.label_histogram_stats.text() == "Mean 0.00   SD 0.00"
    _lower, _upper, bars = window._histogram_plot
    assert np.flatnonzero(bars).tolist() == [0]
    assert bars[0] == frame.size
    image = window.ui.histogram_view.grab().toImage()
    peak_color = QtGui.QColor("#67c6b9")
    # 紧凑视口中，标题和刻度上缘可能占到画布中线。
    sample_y = 2 * image.height() // 3
    visible = [x for x in range(image.width()) if image.pixelColor(x, sample_y) == peak_color]
    assert visible and max(visible) - min(visible) < image.width() / 8


def test_histogram_updates_last_changed_shape_without_another_frame(live, monkeypatch):
    import sim_control.live_view as live_view

    app, window = live
    monkeypatch.setattr(live_view, "_HISTOGRAM_PERIOD_S", 0.08)
    window.show()
    app.processEvents()
    window.set_frame(np.zeros((32, 32), dtype=np.uint16), 10)
    window.set_frame(np.ones((64, 64), dtype=np.uint16), 10)
    assert window._histogram_timer.isActive()
    QtTest.QTest.qWait(125)
    assert window._histogram.counts[1] == 64 * 64
    assert window.ui.label_histogram_range.text() == "Min 1   Max 1"

    window.set_frame(np.zeros((64, 64), dtype=np.uint16), 10)
    window.clear_frame()
    assert not window._histogram_timer.isActive()
    assert window._histogram is None


def test_sparse_highlights_missed_by_sample_and_percentile(live):
    _, window = live
    window.show()
    window.ui.check_auto.setChecked(True)
    # The stride-4 sample only sees columns divisible by four.
    frame = np.full((512, 512), 100, np.uint16)
    frame[16:24, 9] = 1200
    frame[24:32, 9] = 2400
    frame[32:40, 9] = 3600
    raw = frame.copy()
    window.set_frame(frame, 30)
    lut = window._lut
    assert 0 < lut[1200] < lut[2400] < lut[3600] < 255
    window.ui.check_auto.setChecked(False)
    assert int(window._lut[3600]) == int(3600 * 255 / 65535)
    np.testing.assert_array_equal(frame, raw)


def test_first_brighter_frame_preserves_gradient_and_rejects_hot_pixel(live):
    _, window = live
    window.show()
    window.ui.check_auto.setChecked(True)
    dim = np.tile(np.arange(100, 356, dtype=np.uint16), (256, 1))
    window.set_frame(dim, 30)
    bright = dim.copy()
    bright[2:8, 10:16] = 8000
    bright[8:14, 10:16] = 12000
    bright[200, 11] = 65535
    window.set_frame(bright, 30)
    lut = window._lut
    assert 0 < lut[8000] < lut[12000] < 255
    assert lut[12000] > 220
    indicator = window.ui.label_max_raw
    assert "1 / 65,536" in indicator.toolTip()
    assert indicator.property("atRawLimit")
    upper = window._contrast_window[1]
    window.set_frame(dim, 30)
    assert dim.max() < window._contrast_window[1] < upper
    assert 150 < window._lut[dim.max()] < 240
    assert not indicator.property("atRawLimit")
    assert not indicator.toolTip()


def test_full_scale_frame_is_not_black_and_clear_removes_warning(live):
    _, window = live
    window.show()
    window.ui.check_auto.setChecked(True)
    window.set_frame(np.full((32, 32), 65535, np.uint16), 20)
    assert window._lut[65535] > 240
    assert "1,024 / 1,024" in window.ui.label_max_raw.toolTip()
    window.clear_frame()
    assert not window.ui.label_max_raw.toolTip()
    assert not window.ui.label_max_raw.property("atRawLimit")
