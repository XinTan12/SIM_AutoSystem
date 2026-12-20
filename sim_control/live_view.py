"""集成主界面的非模态 SIM Live 图像观察窗口。"""

from __future__ import annotations

import math
from time import monotonic

import numpy as np
from PyQt5 import QtCore, QtGui, QtWidgets

from .button_style import set_confirmed_button_style
from .live_histogram import GrayHistogram, calculate_gray_histogram, histogram_plot_bins
from .preview_contrast import (
    AutoContrastState,
    _resize_uint16_for_preview,
    _window_lut,
    update_auto_contrast_window,
)
from .ui_sim_live_view import Ui_SimLiveViewDialog


_MAX_RAW = 65535
_FULL_GRAY_RANGE = (0, _MAX_RAW)
_DEFAULT_CANVAS_PIXELS = 1024
_HISTOGRAM_PERIOD_S = 0.2
_SAMPLE_PIXELS = 65_536


class SimLiveViewWindow(QtWidgets.QDialog):
    """显示主界面送入的最新原始帧，缩放和灰度映射仅作用于显示。"""

    close_requested = QtCore.pyqtSignal()
    live_power_changed = QtCore.pyqtSignal(int)
    record_power_changed = QtCore.pyqtSignal(int)
    live_laser_requested = QtCore.pyqtSignal(bool)
    laser_panel_visible = QtCore.pyqtSignal(bool)

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self.ui = Ui_SimLiveViewDialog()
        self.ui.setupUi(self)
        self.setModal(False)
        self.setWindowFlag(QtCore.Qt.WindowMinMaxButtonsHint, True)

        self._initial_size_applied = False
        self._frame: np.ndarray | None = None
        self._fps = 0
        self._frame_dirty = False
        self._auto_state = AutoContrastState(max_sample_pixels=_SAMPLE_PIXELS, protect_highlights=True)
        self._contrast_window: tuple[float, float] | None = _FULL_GRAY_RANGE
        self._lut = _window_lut(*_FULL_GRAY_RANGE)
        self._zoom: float | None = None  # None 表示始终适配视口。
        self._center = QtCore.QPointF()
        self._cursor_pos: QtCore.QPointF | None = None
        self._pan_pos: QtCore.QPointF | None = None
        self._navigator_dragging = False
        self._histogram: GrayHistogram | None = None
        self._histogram_plot: tuple[int, int, np.ndarray] | None = None
        self._histogram_dirty = False
        self._histogram_at = -math.inf
        self._histogram_timer = QtCore.QTimer(self)
        self._histogram_timer.setSingleShot(True)
        self._histogram_timer.setTimerType(QtCore.Qt.PreciseTimer)
        self._histogram_timer.timeout.connect(self._maybe_update_histogram)
        self._navigator_image: QtGui.QImage | None = None

        ui = self.ui
        for widget in (ui.image_view, ui.navigator_view, ui.histogram_view):
            widget.setAttribute(QtCore.Qt.WA_OpaquePaintEvent)
            widget.installEventFilter(self)
        ui.button_fit.clicked.connect(self._fit)
        ui.button_one_to_one.clicked.connect(self._one_to_one)
        ui.button_fit.setEnabled(False)
        ui.button_one_to_one.setEnabled(False)
        ui.check_auto.toggled.connect(self._toggle_auto)
        ui.check_histogram_full_range.toggled.connect(self._update_histogram_plot)
        ui.check_histogram_log.toggled.connect(ui.histogram_view.update)

        self._aotf_controls_visible = False
        ui.group_aotf_power.hide()
        ui.sidebar_layout.setStretch(3, 20)
        ui.button_live_laser.setEnabled(False)
        self.set_live_laser_output_confirmed(False)
        ui.button_live_laser.clicked.connect(self.live_laser_requested.emit)
        for slider, spin, changed in (
            (ui.slider_live_power, ui.spin_live_power, self.live_power_changed),
            (ui.slider_record_power, ui.spin_record_power, self.record_power_changed),
        ):
            slider.valueChanged.connect(spin.setValue)
            spin.valueChanged.connect(slider.setValue)
            spin.valueChanged.connect(changed.emit)

    def set_aotf_controls(
        self, *, visible: bool, live: int = 0, record: int = 0,
        armed: bool = False, toggle_enabled: bool = False, editable: bool = False,
        fault: bool = False, pending: bool = False, reason: str = "",
    ) -> None:
        ui = self.ui
        if visible != self._aotf_controls_visible:
            self._aotf_controls_visible = visible
            ui.group_aotf_power.setVisible(visible)
            ui.sidebar_layout.setStretch(3, 15 if visible else 20)
        if not visible:
            self.set_live_laser_output_confirmed(False)
            return
        values = (
            (ui.slider_live_power, live), (ui.spin_live_power, live),
            (ui.slider_record_power, record), (ui.spin_record_power, record),
        )
        for widget, value in values:
            with QtCore.QSignalBlocker(widget):
                widget.setValue(value)
            widget.setEnabled(editable)
        with QtCore.QSignalBlocker(ui.button_live_laser):
            ui.button_live_laser.setChecked(armed and not fault)
        ui.button_live_laser.setEnabled(toggle_enabled)
        ui.button_live_laser.setText(
            "Retry Laser Off" if fault else
            "Live Laser: Applying…" if pending else
            "Live Laser: On (0%)" if armed and live == 0 else
            "Live Laser: On" if armed else "Live Laser: Off"
        )
        ui.button_live_laser.setToolTip(reason)

    def set_live_laser_output_confirmed(self, active: bool) -> None:
        set_confirmed_button_style(self.ui.button_live_laser, active)

    def set_frame(self, frame: np.ndarray, fps: int) -> None:
        """接收调用方已拥有的 uint16 快照，保留引用供本窗口只读使用。"""
        if frame.ndim != 2 or frame.size == 0 or frame.dtype != np.uint16:
            self.clear_frame()
            return
        if frame is not self._frame:
            shape_changed = self._frame is None or frame.shape != self._frame.shape
            self._frame = frame
            if shape_changed:
                self._reset_view()
                self._navigator_image = None
                self._update_navigator_height()
                self._set_histogram(None)
            self._frame_dirty = self._histogram_dirty = True
        self._fps = fps
        self._refresh_visible_frame()

    def clear_frame(self) -> None:
        """释放图像和对应读数，保留用户的显示设置。"""
        self._frame = None
        self._frame_dirty = False
        self._fps = 0
        self._zoom = None
        self._auto_state.reset()
        self._navigator_image = None
        self._histogram_dirty = False
        self._histogram_at = -math.inf
        self._histogram_timer.stop()
        self._reset_interaction()
        self._set_contrast(_FULL_GRAY_RANGE)
        self._set_histogram(None)
        self._update_navigator_height()
        self.ui.label_fps.setText("FPS —")
        self._update_raw_indicator(None)
        self.ui.button_fit.setEnabled(False)
        self.ui.button_one_to_one.setEnabled(False)
        self._update_geometry_readouts()

    def set_status(self, text: str) -> None:
        self.ui.label_status.setText(text)
        self.ui.label_status.setToolTip(text)

    def set_stage_position(self, text: str, tooltip: str = "") -> None:
        stage = self.ui.label_stage
        stage.setText(f"Z {text or '—'}")
        stage.setToolTip(tooltip or stage.text())

    def showEvent(self, event: QtGui.QShowEvent) -> None:
        super().showEvent(event)
        self.laser_panel_visible.emit(not self.isMinimized())
        if not self._initial_size_applied:
            self._initial_size_applied = True
            screen = self.screen()
            if screen is not None:
                self._size_initial_viewport(screen)
            if self._frame is not None:
                self._reset_view()
        self._update_navigator_height()
        self._refresh_visible_frame()

    def _size_initial_viewport(self, screen: QtGui.QScreen) -> None:
        self.ui.window_layout.activate()
        chrome = self.size() - self.ui.image_view.size()
        frame_margins = self.windowHandle().frameMargins()
        available = screen.availableGeometry()
        target = math.ceil(_DEFAULT_CANVAS_PIXELS / screen.devicePixelRatio())
        edge = max(1, min(
            target,
            available.width() - frame_margins.left() - frame_margins.right() - chrome.width(),
            available.height() - frame_margins.top() - frame_margins.bottom() - chrome.height(),
        ))
        self.resize(QtCore.QSize(edge, edge) + chrome)
        self.ui.window_layout.activate()
        outer = self.frameGeometry()
        if not available.contains(outer):
            self.move(available.topLeft() + QtCore.QPoint(
                max(0, (available.width() - outer.width()) // 2),
                max(0, (available.height() - outer.height()) // 2),
            ))

    def _reset_view(self) -> None:
        height, width = self._frame.shape
        self._center = QtCore.QPointF(width / 2, height / 2)
        view = self.ui.image_view
        physical_edge = min(view.width(), view.height()) * view.devicePixelRatioF()
        default_roi = (_DEFAULT_CANVAS_PIXELS, _DEFAULT_CANVAS_PIXELS)
        self._zoom = 1.0 if (height, width) == default_roi and physical_edge >= width else None

    def hideEvent(self, event: QtGui.QHideEvent) -> None:
        self.laser_panel_visible.emit(False)
        self._histogram_timer.stop()
        self._reset_interaction()
        super().hideEvent(event)

    def changeEvent(self, event: QtCore.QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QtCore.QEvent.WindowStateChange:
            self.laser_panel_visible.emit(not self.isMinimized())
            if self.isMinimized():
                self._histogram_timer.stop()
            else:
                self._refresh_visible_frame()

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:
        event.accept()
        self.close_requested.emit()

    def reject(self) -> None:
        self.close()

    def _update_raw_indicator(self, frame: np.ndarray | None) -> None:
        label = self.ui.label_max_raw
        peak = int(frame.max()) if frame is not None else None
        label.setText(f"Max Raw {peak}" if peak is not None else "Max Raw —")
        at_limit = peak == _MAX_RAW
        if at_limit != bool(label.property("atRawLimit")):
            label.setProperty("atRawLimit", at_limit)
            label.setStyleSheet("color: #bd3c0d; font-weight: bold;" if at_limit else "")
        if at_limit:
            count = int(np.count_nonzero(frame == _MAX_RAW))
            label.setToolTip(
                f"{count:,} / {frame.size:,} pixels at 65535 (16-bit maximum). "
                "Check for isolated hot pixels. If a region is clipped, reduce "
                "exposure or Live power. Auto Contrast only adjusts the display."
            )
        else:
            label.setToolTip("")

    def _refresh_visible_frame(self) -> None:
        if self._frame is None or not self.isVisible() or self.isMinimized():
            return
        self.ui.label_fps.setText(f"FPS {self._fps}")
        if self._frame_dirty:
            self._frame_dirty = False
            self._update_raw_indicator(self._frame)
            self.ui.button_fit.setEnabled(True)
            self.ui.button_one_to_one.setEnabled(True)
            if self.ui.check_auto.isChecked():
                self._update_auto_levels()
            self._update_geometry_readouts()
        self._maybe_update_histogram()

    def _toggle_auto(self, enabled: bool) -> None:
        self._auto_state.reset()
        if enabled and self._frame is not None:
            self._update_auto_levels(refresh_navigator=True)
        else:
            self._set_contrast(_FULL_GRAY_RANGE)

    def _update_auto_levels(self, *, refresh_navigator: bool = False) -> None:
        if self._frame is None:
            return
        window = update_auto_contrast_window(self._frame, self._auto_state)
        self._set_contrast(window, refresh_navigator=refresh_navigator)

    def _set_contrast(self, window: tuple[float, float] | None, *, refresh_navigator: bool = True) -> None:
        if window == self._contrast_window:
            return
        self._contrast_window = window
        self._lut = np.zeros(_MAX_RAW + 1, dtype=np.uint8) if window is None else _window_lut(*window)
        self.ui.image_view.update()
        if refresh_navigator:
            self._navigator_image = None
            self.ui.navigator_view.update()

    def _maybe_update_histogram(self) -> None:
        if (
            self._frame is None
            or not self._histogram_dirty
            or not self.ui.histogram_view.isVisible()
            or self.isMinimized()
        ):
            return
        now = monotonic()
        remaining = _HISTOGRAM_PERIOD_S - (now - self._histogram_at)
        if remaining > 0:
            if not self._histogram_timer.isActive():
                self._histogram_timer.start(math.ceil(remaining * 1000))
            return
        self._histogram_timer.stop()
        self._histogram_at = now
        self._histogram_dirty = False
        self._set_histogram(calculate_gray_histogram(self._frame))
        self._navigator_image = None
        self.ui.navigator_view.update()

    def _set_histogram(self, histogram: GrayHistogram | None) -> None:
        self._histogram = histogram
        ui = self.ui
        if histogram is None:
            ui.label_histogram_range.setText("Min —   Max —")
            ui.label_histogram_stats.setText("Mean —   SD —")
            ui.label_histogram_stats.setToolTip("")
        else:
            ui.label_histogram_range.setText(f"Min {histogram.minimum}   Max {histogram.maximum}")
            ui.label_histogram_stats.setText(f"Mean {histogram.mean:.2f}   SD {histogram.standard_deviation:.2f}")
            ui.label_histogram_stats.setToolTip(f"Mean {histogram.mean:.6f}\nSD {histogram.standard_deviation:.6f}")
        self._update_histogram_plot()

    def _update_histogram_plot(self) -> None:
        ui = self.ui
        if self._histogram is None:
            self._histogram_plot = None
            ui.label_histogram_min.setText("—")
            ui.label_histogram_max.setText("—")
        else:
            self._histogram_plot = histogram_plot_bins(
                self._histogram, full_range=ui.check_histogram_full_range.isChecked(),
            )
            lower, upper, _counts = self._histogram_plot
            ui.label_histogram_min.setText(str(lower))
            ui.label_histogram_max.setText(str(upper))
        ui.histogram_view.update()

    def _update_navigator_height(self) -> None:
        ui = self.ui
        height, width = self._frame.shape if self._frame is not None else (1, 1)
        view_width = ui.navigator_view.width()
        # Cap the preview at a square so an unusually tall ROI cannot crowd out the chart.
        desired = round(view_width * min(1.0, height / width))
        margins = ui.group_navigator.minimumSizeHint().height() - ui.navigator_view.minimumHeight()
        maximum = max(desired, ui.navigator_view.minimumHeight()) + margins
        if ui.group_navigator.maximumHeight() != maximum:
            ui.group_navigator.setMaximumHeight(maximum)

    def _fit(self) -> None:
        self._zoom = None
        self._update_geometry_readouts()

    def _one_to_one(self) -> None:
        if self._frame is not None:
            self._center = self._view_center(self._view_scale())
            self._zoom = 1.0
            self._update_geometry_readouts()

    def _fit_scale(self, canvas: QtWidgets.QWidget) -> float:
        if self._frame is None:
            return 1.0
        height, width = self._frame.shape
        return min(max(1, canvas.width()) / width, max(1, canvas.height()) / height)

    def _view_scale(self) -> float:
        canvas = self.ui.image_view
        return self._fit_scale(canvas) if self._zoom is None else self._zoom / canvas.devicePixelRatioF()

    def _view_center(self, scale: float) -> QtCore.QPointF:
        height, width = self._frame.shape
        canvas = self.ui.image_view
        if self._zoom is None:
            return QtCore.QPointF(width / 2, height / 2)
        half_w = min(width / 2, canvas.width() / (2 * scale))
        half_h = min(height / 2, canvas.height() / (2 * scale))
        return QtCore.QPointF(
            min(width - half_w, max(half_w, self._center.x())),
            min(height - half_h, max(half_h, self._center.y())),
        )

    def _image_rect(self, canvas: QtWidgets.QWidget) -> QtCore.QRectF:
        if self._frame is None:
            return QtCore.QRectF()
        height, width = self._frame.shape
        if canvas is self.ui.image_view and self._zoom is not None:
            scale = self._view_scale()
            center = self._view_center(scale)
            origin = QtCore.QRectF(canvas.rect()).center() - center * scale
            if self._zoom == 1.0:
                dpr = canvas.devicePixelRatioF()
                origin = QtCore.QPointF(round(origin.x() * dpr) / dpr, round(origin.y() * dpr) / dpr)
            return QtCore.QRectF(origin, QtCore.QSizeF(width * scale, height * scale))

        scale = self._fit_scale(canvas)
        fit_width = min(float(canvas.width()), width * scale)
        fit_height = min(float(canvas.height()), height * scale)
        x = (canvas.width() - fit_width) / 2
        y = (canvas.height() - fit_height) / 2
        return QtCore.QRectF(x, y, fit_width, fit_height)

    def _frame_point(self, point: QtCore.QPointF, rect: QtCore.QRectF) -> QtCore.QPointF:
        height, width = self._frame.shape
        return QtCore.QPointF(
            (point.x() - rect.left()) * width / rect.width(),
            (point.y() - rect.top()) * height / rect.height(),
        )

    def _update_geometry_readouts(self) -> None:
        if self._frame is None:
            self.ui.label_zoom.setText("Zoom —")
        else:
            zoom = 100 * self._view_scale() * self.ui.image_view.devicePixelRatioF()
            mode = "Fit " if self._zoom is None else ""
            self.ui.label_zoom.setText(f"{mode}{zoom:.3g}%")
        self._update_cursor_readout()
        self.ui.image_view.update()
        self.ui.navigator_view.update()

    def _update_cursor_readout(self) -> None:
        text = "X —   Y —   Raw —"
        canvas = self.ui.image_view
        rect = self._image_rect(canvas)
        point = self._cursor_pos
        if point is not None and rect.intersected(QtCore.QRectF(canvas.rect())).contains(point):
            source = self._frame_point(point, rect)
            x, y = int(source.x()), int(source.y())
            if 0 <= x < self._frame.shape[1] and 0 <= y < self._frame.shape[0]:
                text = f"X {x}   Y {y}   Raw {int(self._frame[y, x])}"
        self.ui.label_cursor.setText(text)
        self.ui.label_cursor.setToolTip(text)

    def _zoom_at(self, position: QtCore.QPointF, steps: float) -> None:
        canvas = self.ui.image_view
        scale = self._view_scale()
        dpr = canvas.devicePixelRatioF()
        fit_zoom = self._fit_scale(canvas) * dpr
        minimum, maximum = min(fit_zoom, 1.0), max(fit_zoom, 32.0)
        zoom = min(maximum, max(minimum, scale * dpr * 1.2 ** max(-16.0, min(16.0, steps))))
        if math.isclose(zoom, scale * dpr):
            return
        area = QtCore.QRectF(canvas.rect())
        image = self._image_rect(canvas)
        anchor = position if image.contains(position) else image.intersected(area).center()
        self._center = self._frame_point(anchor, image) - (anchor - area.center()) * (dpr / zoom)
        self._zoom = zoom
        self._center = self._view_center(self._view_scale())
        self._update_geometry_readouts()

    def _reset_interaction(self) -> None:
        self._pan_pos = self._cursor_pos = None
        self._navigator_dragging = False
        self.ui.image_view.unsetCursor()

    def eventFilter(self, watched: QtCore.QObject, event: QtCore.QEvent) -> bool:
        ui = self.ui
        kind = event.type()
        if kind == QtCore.QEvent.Paint:
            if watched in (ui.image_view, ui.navigator_view):
                self._paint_image(watched)
                return True
            if watched is ui.histogram_view:
                self._paint_histogram()
                return True
        if watched is ui.image_view:
            if kind == QtCore.QEvent.Resize:
                self._update_geometry_readouts()
            elif kind == QtCore.QEvent.Leave:
                self._cursor_pos = None
                self._update_cursor_readout()
            elif self._frame is not None and self._viewport_event(event):
                return True
        elif watched is ui.navigator_view:
            if kind == QtCore.QEvent.Resize and event.oldSize().width() != event.size().width():
                self._update_navigator_height()
            elif self._frame is not None and self._navigator_event(event):
                return True
        return super().eventFilter(watched, event)

    def _viewport_event(self, event: QtCore.QEvent) -> bool:
        kind = event.type()
        if kind == QtCore.QEvent.Wheel:
            delta = event.angleDelta().y() or 8 * event.pixelDelta().y()
            self._cursor_pos = event.posF()
            self._zoom_at(self._cursor_pos, delta / 120)
            self._update_cursor_readout()
        elif kind == QtCore.QEvent.MouseButtonPress and event.button() == QtCore.Qt.LeftButton:
            self._cursor_pos = event.localPos()
            self._pan_pos = self._cursor_pos
            self.ui.image_view.setCursor(QtCore.Qt.ClosedHandCursor)
            self._update_cursor_readout()
        elif kind == QtCore.QEvent.MouseMove:
            self._cursor_pos = event.localPos()
            if self._pan_pos is not None and event.buttons() & QtCore.Qt.LeftButton:
                scale = self._view_scale()
                delta = self._cursor_pos - self._pan_pos
                self._center = self._view_center(scale) - delta * (1 / scale)
                self._center = self._view_center(scale)
                self._pan_pos = self._cursor_pos
                self._update_geometry_readouts()
            else:
                self._update_cursor_readout()
        elif kind == QtCore.QEvent.MouseButtonRelease and event.button() == QtCore.Qt.LeftButton:
            self._pan_pos = None
            self.ui.image_view.unsetCursor()
        else:
            return False
        return True

    def _navigator_event(self, event: QtCore.QEvent) -> bool:
        kind = event.type()
        if kind == QtCore.QEvent.MouseButtonPress and event.button() == QtCore.Qt.LeftButton:
            self._navigator_dragging = True
        elif kind == QtCore.QEvent.MouseButtonRelease and event.button() == QtCore.Qt.LeftButton:
            self._navigator_dragging = False
            return True
        elif kind != QtCore.QEvent.MouseMove or not self._navigator_dragging:
            return False
        navigator = self._image_rect(self.ui.navigator_view)
        self._center = self._frame_point(event.localPos(), navigator)
        self._center = self._view_center(self._view_scale())
        self._update_geometry_readouts()
        return True

    def _paint_image(self, canvas: QtWidgets.QWidget) -> None:
        painter = QtGui.QPainter(canvas)
        try:
            area = QtCore.QRectF(canvas.rect())
            painter.fillRect(area, QtGui.QColor("#080e13"))
            if self._frame is None:
                if canvas is self.ui.image_view:
                    painter.setPen(QtGui.QColor("#92a7b2"))
                    painter.drawText(area, QtCore.Qt.AlignCenter, "No live frame")
                return
            rect = self._image_rect(canvas)
            visible = area.intersected(rect)
            if visible.isEmpty():
                return
            dpr = canvas.devicePixelRatioF()
            painter.setClipRect(visible)
            if canvas is self.ui.navigator_view:
                self._draw_navigator(painter, rect, dpr)
            elif area.contains(rect):
                size = max(1, round(rect.width() * dpr)), max(1, round(rect.height() * dpr))
                pixels = _resize_uint16_for_preview(self._frame, size)
                gray = self._lut[pixels]
                painter.drawImage(rect, self._gray_image(gray))
            else:
                pixels, destination = self._sample_viewport(rect, visible, dpr)
                gray = self._lut[pixels]
                painter.drawImage(destination, self._gray_image(gray))
        finally:
            painter.end()

    @staticmethod
    def _gray_image(gray: np.ndarray) -> QtGui.QImage:
        height, width = gray.shape
        return QtGui.QImage(gray.data, width, height, gray.strides[0], QtGui.QImage.Format_Grayscale8)

    def _draw_navigator(self, painter: QtGui.QPainter, rect: QtCore.QRectF, dpr: float) -> None:
        size = max(1, round(rect.width() * dpr)), max(1, round(rect.height() * dpr))
        image = self._navigator_image
        if image is None or (image.width(), image.height()) != size:
            pixels = _resize_uint16_for_preview(self._frame, size)
            gray = self._lut[pixels]
            self._navigator_image = image = self._gray_image(gray).copy()
        painter.drawImage(rect, image)
        self._paint_navigator_outline(painter, rect)

    def _sample_viewport(
        self, image: QtCore.QRectF, visible: QtCore.QRectF, dpr: float,
    ) -> tuple[np.ndarray, QtCore.QRectF]:
        import cv2

        # 配准到视口设备像素，同一变换用于锚点、取样和读数。
        x0 = math.floor(visible.left() * dpr)
        y0 = math.floor(visible.top() * dpr)
        x1 = math.ceil(visible.right() * dpr)
        y1 = math.ceil(visible.bottom() * dpr)
        origin = QtCore.QPointF(x0 / dpr, y0 / dpr)
        source = self._frame_point(origin, image)
        source_end = self._frame_point(QtCore.QPointF(x1 / dpr, y1 / dpr), image)
        height, width = self._frame.shape
        left = max(0, math.floor(source.x()) - 1)
        top = max(0, math.floor(source.y()) - 1)
        right = min(width, math.ceil(source_end.x()) + 1)
        bottom = min(height, math.ceil(source_end.y()) + 1)
        cropped = self._frame[top:bottom, left:right]
        ratio = 1 / (dpr * self._view_scale())
        offset = (ratio - 1) / 2
        transform = np.array([
            [ratio, 0, source.x() - left + offset],
            [0, ratio, source.y() - top + offset],
        ])
        interpolation = cv2.INTER_NEAREST if ratio <= 1 else cv2.INTER_LINEAR
        pixels = cv2.warpAffine(
            cropped, transform, (x1 - x0, y1 - y0), flags=cv2.WARP_INVERSE_MAP | interpolation,
            borderMode=cv2.BORDER_REPLICATE,
        )
        destination = QtCore.QRectF(origin, QtCore.QSizeF((x1 - x0) / dpr, (y1 - y0) / dpr))
        return pixels, destination

    def _paint_navigator_outline(self, painter: QtGui.QPainter, navigator: QtCore.QRectF) -> None:
        viewport = self.ui.image_view
        image = self._image_rect(viewport)
        visible = image.intersected(QtCore.QRectF(viewport.rect()))
        scale = navigator.width() / image.width()
        origin = navigator.topLeft() + (visible.topLeft() - image.topLeft()) * scale
        outline = QtCore.QRectF(origin, visible.size() * scale)
        painter.setPen(QtGui.QPen(QtGui.QColor("#67dfc8"), 1.5))
        inset = min(0.75, outline.width() / 4, outline.height() / 4)
        painter.drawRect(outline.adjusted(inset, inset, -inset, -inset))

    def _paint_histogram(self) -> None:
        canvas = self.ui.histogram_view
        painter = QtGui.QPainter(canvas)
        try:
            rect = QtCore.QRectF(canvas.rect())
            painter.fillRect(rect, QtGui.QColor("#101920"))
            painter.setPen(QtGui.QColor("#b3c9d0"))
            if self._histogram_plot is None:
                painter.drawText(rect, QtCore.Qt.AlignCenter, "No histogram data")
                return

            font = painter.font()
            font.setPixelSize(11)
            painter.setFont(font)
            line_height = painter.fontMetrics().height()
            margins = self.ui.histogram_scale_layout.contentsMargins()
            plot = rect.adjusted(margins.left(), line_height + 10, -margins.right(), -9)
            if plot.isEmpty():
                return

            _lower, _upper, counts = self._histogram_plot
            logarithmic = self.ui.check_histogram_log.isChecked()
            scale_count = math.log1p if logarithmic else float
            peak = int(counts.max())
            scaled_peak = scale_count(peak)
            scale = plot.height() / scaled_peak
            tick_intervals = min(peak, 4, max(1, int(plot.height() / (line_height + 4))))
            painter.drawText(
                QtCore.QRectF(5, 2, rect.width() - 5, line_height), QtCore.Qt.AlignLeft, "Pixels",
            )
            tick_values = np.linspace(0, scaled_peak, tick_intervals + 1)
            if logarithmic:
                tick_values = np.expm1(tick_values)
            for count in sorted({round(value) for value in tick_values}):
                y = plot.bottom() - scale_count(count) * scale
                painter.setPen(QtGui.QColor("#30414b"))
                painter.drawLine(QtCore.QLineF(plot.left(), y, plot.right(), y))
                painter.setPen(QtGui.QColor("#b3c9d0"))
                painter.drawText(
                    QtCore.QRectF(0, y - line_height / 2, plot.left() - 5, line_height),
                    QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter, self._histogram_tick_label(count),
                )

            bar_color = QtGui.QColor("#67c6b9")
            bin_width = plot.width() / counts.size
            for index in np.flatnonzero(counts):
                height = max(1.0, scale_count(int(counts[index])) * scale)
                bar = QtCore.QRectF(
                    plot.left() + int(index) * bin_width, plot.bottom() - height, bin_width, height,
                )
                painter.fillRect(bar, bar_color)
        finally:
            painter.end()

    @staticmethod
    def _histogram_tick_label(count: int) -> str:
        if count >= 1_000_000:
            return f"{count / 1_000_000:.3g}M"
        if count >= 1_000:
            return f"{count / 1_000:.3g}k"
        return str(count)
