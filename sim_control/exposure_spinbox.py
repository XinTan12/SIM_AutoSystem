from __future__ import annotations

from PyQt5.QtWidgets import QSpinBox


class SnappingExposureSpinBox(QSpinBox):
    """Use finer exposure steps below 10 ms and coarser steps at higher exposures."""

    def stepBy(self, steps: int) -> None:
        if steps == 0:
            return
        current = self.value()
        if steps > 0:
            target = self._step_up(current, steps)
        else:
            target = self._step_down(current, -steps)
        self.setValue(max(self.minimum(), min(self.maximum(), target)))

    def _next_up(self, value: int) -> int:
        if value < 10:
            return value + 1
        if value < 50:
            return value + 10 if value % 10 == 0 else ((value // 10) + 1) * 10
        return value + 50 if value % 50 == 0 else ((value // 50) + 1) * 50

    def _next_down(self, value: int) -> int:
        if value <= 10:
            return value - 1
        if value <= 50:
            return value - 10 if value % 10 == 0 else (value // 10) * 10
        return value - 50 if value % 50 == 0 else (value // 50) * 50

    def _step_up(self, current: int, count: int) -> int:
        value = current
        for _ in range(count):
            value = self._next_up(value)
        return value

    def _step_down(self, current: int, count: int) -> int:
        value = current
        for _ in range(count):
            value = self._next_down(value)
        return value
