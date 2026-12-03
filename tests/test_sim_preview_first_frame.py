"""SIM preview first-frame acknowledgement and cancellation regressions."""

from __future__ import annotations

from threading import Event
from time import monotonic
import unittest

import numpy as np
from PyQt5 import QtCore, QtTest, QtWidgets

from sim_control.adapters import HardwareError
from sim_control.models import CameraConfig
from sim_control.preview import SimPreviewController


class _PendingRead:
    def __init__(self, result):
        self.result = result
        self.entered = Event()
        self.release = Event()


class _PreviewCamera:
    def __init__(self, *results):
        self.reads = tuple(_PendingRead(result) for result in results)
        self._next_read = iter(self.reads)
        self.preview_active = False

    def start_preview(self, _config):
        self.preview_active = True

    def read_preview_frame(self, _timeout_ms):
        read = next(self._next_read)
        read.entered.set()
        if not read.release.wait(5):
            raise TimeoutError("The simulated camera read was not released")
        if isinstance(read.result, Exception):
            raise read.result
        return read.result

    def stop_preview(self):
        self.preview_active = False


class SimPreviewFirstFrameTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def _wait_for(self, predicate):
        deadline = monotonic() + 3
        while not predicate() and monotonic() < deadline:
            QtTest.QTest.qWait(10)
        self.assertTrue(predicate())

    def _controller(self, camera):
        controller = SimPreviewController(camera)
        statuses = []
        errors = []
        controller.signal_status_changed.connect(lambda status, payload: statuses.append((status, payload)))
        controller.signal_error.connect(errors.append)

        def cleanup():
            controller.stop(wait=False)
            for read in camera.reads:
                read.release.set()
            self.assertTrue(controller.shutdown(wait=True, timeout_ms=3000))

        self.addCleanup(cleanup)
        return controller, statuses, errors

    def test_started_waits_for_published_black_frame_and_is_sent_once(self):
        first = np.zeros((2, 3), dtype=np.uint16)
        second = np.ones((2, 3), dtype=np.uint16)
        camera = _PreviewCamera(first, second, second)
        controller, statuses, errors = self._controller(camera)
        frames_at_start = []

        def take_first_frame(status, _payload):
            if status == "preview_started":
                frames_at_start.append(controller.take_latest_frame())

        controller.signal_status_changed.connect(take_first_frame)
        config = CameraConfig()
        controller.start(config)
        self._wait_for(camera.reads[0].entered.is_set)
        self.app.processEvents()
        self.assertIsNone(controller.take_latest_frame())
        self.assertEqual(statuses, [])

        camera.reads[0].release.set()
        self._wait_for(lambda: bool(frames_at_start))
        self.assertEqual(statuses, [("preview_started", {"camera_config": vars(config)})])
        self.assertEqual(frames_at_start[0].sequence, 1)
        np.testing.assert_array_equal(frames_at_start[0].frame, first)

        camera.reads[1].release.set()
        self._wait_for(camera.reads[2].entered.is_set)
        snapshot = controller.take_latest_frame()
        self.assertEqual(snapshot.sequence, 2)
        np.testing.assert_array_equal(snapshot.frame, second)

        controller.stop(wait=False)
        camera.reads[2].release.set()
        self._wait_for(lambda: statuses[-1][0] == "preview_stopped")
        self.assertEqual([status for status, _payload in statuses], ["preview_started", "preview_stopped"])
        self.assertFalse(errors)

    def test_missing_invalid_or_failed_first_frame_reports_error_and_stopped(self):
        bad_reads = (
            ("no frame", None),
            ("empty", np.empty((0, 3), dtype=np.uint16)),
            ("wrong shape", np.zeros((2, 3, 1), dtype=np.uint16)),
            ("wrong dtype", np.zeros((2, 3), dtype=np.uint8)),
            ("camera error", HardwareError("First read failed")),
        )
        for name, result in bad_reads:
            with self.subTest(name=name):
                camera = _PreviewCamera(result)
                controller, statuses, errors = self._controller(camera)
                controller.start(CameraConfig())
                camera.reads[0].release.set()
                self._wait_for(lambda: bool(statuses) and statuses[-1][0] == "preview_stopped")
                self.assertEqual(statuses, [("preview_stopped", {})])
                self.assertEqual(len(errors), 1)
                expected = "First read failed" if isinstance(result, HardwareError) else "non-empty 2D uint16"
                self.assertIn(expected, errors[0])
                self.assertIsNone(controller.take_latest_frame())

    def test_stop_while_first_read_is_pending_discards_its_frame(self):
        camera = _PreviewCamera(np.zeros((2, 3), dtype=np.uint16))
        controller, statuses, errors = self._controller(camera)
        controller.start(CameraConfig())
        self._wait_for(camera.reads[0].entered.is_set)
        controller.stop(wait=False)
        camera.reads[0].release.set()

        self._wait_for(lambda: bool(statuses) and statuses[-1][0] == "preview_stopped")
        self.assertEqual(statuses, [("preview_stopped", {})])
        self.assertIsNone(controller.take_latest_frame())
        self.assertFalse(errors)

    def test_queued_started_does_not_revive_preview_after_stop_or_shutdown(self):
        frame = np.zeros((2, 3), dtype=np.uint16)
        for action in ("stop", "shutdown"):
            with self.subTest(action=action):
                camera = _PreviewCamera(frame, frame)
                controller, statuses, _errors = self._controller(camera)
                acknowledgement_queued = Event()

                def note_started(status, _payload):
                    if status == "preview_started":
                        acknowledgement_queued.set()

                controller._worker.signal_status_changed.connect(note_started, QtCore.Qt.DirectConnection)
                controller.start(CameraConfig())
                camera.reads[0].release.set()
                # Hold the GUI event loop so cancellation precedes delivery of the acknowledgement.
                self.assertTrue(acknowledgement_queued.wait(3))
                self.assertTrue(camera.reads[1].entered.wait(3))
                getattr(controller, action)(wait=False)
                self.app.processEvents()
                self.assertFalse(controller.active)
                self.assertTrue(controller.stopping)
                self.assertEqual(statuses, [])

                camera.reads[1].release.set()
                self._wait_for(lambda: bool(statuses))
                self.assertEqual(statuses, [("preview_stopped", {})])
                controller._handle_worker_status("preview_started", {"generation": controller._generation})
                self.assertFalse(controller.active)
                self.assertEqual(statuses, [("preview_stopped", {})])

    def test_previous_generation_cannot_confirm_restarted_preview(self):
        frame = np.zeros((2, 3), dtype=np.uint16)
        camera = _PreviewCamera(frame, frame, frame)
        controller, statuses, _errors = self._controller(camera)
        controller.start(CameraConfig())
        self._wait_for(camera.reads[0].entered.is_set)
        old_generation = controller._generation
        controller.stop(wait=False)
        camera.reads[0].release.set()
        self._wait_for(lambda: bool(statuses) and statuses[-1][0] == "preview_stopped")
        self.assertEqual(statuses, [("preview_stopped", {})])
        statuses.clear()

        controller.start(CameraConfig())
        self._wait_for(camera.reads[1].entered.is_set)
        self.app.processEvents()
        controller._handle_worker_status("preview_started", {"generation": old_generation})
        controller._handle_worker_status("preview_stopped", {"generation": old_generation})
        self.assertTrue(controller.active)
        self.assertEqual(statuses, [])

        camera.reads[1].release.set()
        self._wait_for(lambda: bool(statuses))
        self.assertEqual([status for status, _payload in statuses], ["preview_started"])
