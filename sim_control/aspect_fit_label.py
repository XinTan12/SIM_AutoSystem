"""保持相机与 ROI 画面比例的 Qt Designer 显示控件。"""

from __future__ import annotations

from PyQt5.QtCore import QSize, Qt
from PyQt5.QtGui import QPaintEvent, QPainter
from PyQt5.QtWidgets import QFrame, QLabel, QStyle


class AspectFitImageLabel(QLabel):
    """按可用区域绘制原始 pixmap，包括已经绘制的 ROI 标记。"""

    def paintEvent(self, event: QPaintEvent) -> None:
        pixmap = self.pixmap()
        if pixmap is None or pixmap.isNull():
            super().paintEvent(event)
            return

        QFrame.paintEvent(self, event)
        margin = self.margin()
        area = self.contentsRect().adjusted(margin, margin, -margin, -margin)
        if area.isEmpty():
            return
        size = pixmap.size().scaled(area.size(), Qt.KeepAspectRatio).expandedTo(QSize(1, 1))
        target = QStyle.alignedRect(self.layoutDirection(), Qt.AlignCenter, size, area)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.drawPixmap(target, pixmap, pixmap.rect())
