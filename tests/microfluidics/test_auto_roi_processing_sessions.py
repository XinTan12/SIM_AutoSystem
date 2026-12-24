"""Automatic ROI completions must carry the originating frame's session."""

import importlib.util
import sys
import threading
import time
import types
from pathlib import Path

import cv2
import numpy as np
import pytest
from PyQt5.QtCore import Qt


@pytest.fixture
def processor(monkeypatch):
    # Avoid loading any real camera driver (even during module import).
    module_dir = Path(__file__).resolve().parents[2] / "systems/microfluidics/control_wangbo"
    monkeypatch.syspath_prepend(str(module_dir))
    monkeypatch.setitem(sys.modules, "mvsdk", types.ModuleType("mvsdk"))
    spec = importlib.util.spec_from_file_location("roi_token_test_module", module_dir / "FastCameraThread.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    p = module.ImageProcessor(None)
    p.Bg_frame = np.zeros((32, 32), dtype=np.uint16)
    p.roi_params = {way: (0, 0, 32, 32) for way in range(5)}
    p.kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    p.threshold_Bi = 100
    p.minArea = 40
    p.maxArea = 300
    p.maxGray = 5000
    p.captureROI_X = 5
    p.captureROI_width = 25
    p.max_trappedScan_number = 1
    p.max_collectedScan_number = 1
    p.max_sortScan_number = 1
    p.missEventVideoSaveModel = False
    p.trappedROI_noneImage = p.collectedROI_noneImage = p.sortROI_noneImage = np.full((32, 32), 125, np.uint8)
    try:
        yield p
    finally:
        p.shutdown_executor()


def frame(has_cell, *, center=(16, 16)):
    image = np.zeros((32, 32), dtype=np.uint16)
    if has_cell:
        cv2.circle(image, center, 5, 4000, -1)
    return image


@pytest.mark.parametrize(
    "way,has_cell,state", [(0, True, 0), (1, True, 1), (1, False, 0),
                            (2, False, 0), (3, True, 1), (3, False, 0),
                            (4, True, 1), (4, False, 0)])
def test_all_recognition_completions_are_tagged(processor, way, has_cell, state):
    events, legacy = [], []
    processor.signal_finish_auto_ROI_processing.connect(lambda *args: events.append(args), Qt.DirectConnection)
    processor.signal_finishROIProcessing.connect(lambda *args: legacy.append(args), Qt.DirectConnection)
    processor.slot_set_auto_processing_way(51, way)
    center = (16, 28) if way == 1 else (16, 16)
    processor.actual_basic_image_processing(0, 11, frame(has_cell, center=center))
    assert events == [(51, way, state)]
    assert legacy == []
    assert processor.get_image_processing_way() == -1


def test_inflight_frame_and_queued_old_frame_cannot_complete_after_restart(processor, monkeypatch):
    started, unblock, new_done = threading.Event(), threading.Event(), threading.Event()
    old_discarded = threading.Event()
    events, frames_started = [], []
    original = processor._process_frame
    prepare = processor._prepare_frame_context

    def observe_prepare(token):
        accepted = prepare(token)
        if token[0] == 10 and not accepted:
            old_discarded.set()
        return accepted

    monkeypatch.setattr(processor, "_prepare_frame_context", observe_prepare)

    def delayed(index, timestamp, snapshot):
        frames_started.append(index)
        if index == 0:
            started.set()
            assert unblock.wait(2)
        original(index, timestamp, snapshot)
        if index == 2:
            new_done.set()

    monkeypatch.setattr(processor, "_process_frame", delayed)
    processor.signal_finish_auto_ROI_processing.connect(lambda *args: events.append(args), Qt.DirectConnection)
    try:
        processor.slot_set_auto_processing_way(10, 1)
        processor._accept_camera_snapshot(0, frame(True, center=(16, 28)), 11)
        assert started.wait(2)
        processor._accept_camera_snapshot(1, frame(True, center=(16, 28)), 12)
        processor.slot_set_auto_processing_way(11, -1)
        processor.slot_set_auto_processing_way(12, 1)
        processor.slot_set_auto_processing_way(10, 2)  # delayed older command
        assert processor.get_image_processing_way() == 1
        unblock.set()
        # Let the dispatcher reject the waiting old frame. A new frame
        # must be able to complete normally with the new session.
        assert old_discarded.wait(2)
        processor._accept_camera_snapshot(2, frame(False), 13)
        assert new_done.wait(2)
        assert events == [(12, 1, 0)]
        assert frames_started == [0, 2]
    finally:
        unblock.set()


def test_commit_guard_rejects_frame_if_mode_changes_after_mode_check(processor, monkeypatch):
    original = processor._finish_roi_processing
    events = []
    processor.signal_finish_auto_ROI_processing.connect(lambda *args: events.append(args), Qt.DirectConnection)

    def finish_after_restart(way, state):
        processor.slot_set_auto_processing_way(71, way)
        return original(way, state)

    monkeypatch.setattr(processor, "_finish_roi_processing", finish_after_restart)
    processor.slot_set_auto_processing_way(70, 1)
    processor.actual_basic_image_processing(0, 11, frame(True, center=(16, 28)))
    assert events == []
    assert processor.get_image_processing_way() == 1


def test_legacy_recognition_still_completes_unless_tagged_mode_started(processor):
    events = []
    processor.signal_finishROIProcessing.connect(lambda *args: events.append(args), Qt.DirectConnection)
    processor.slot_set_image_processing_way(2)
    processor.actual_basic_image_processing(0, 11, frame(False))
    assert events == [(2, 0)]
    processor.slot_set_auto_processing_way(72, 0)
    processor.slot_set_image_processing_way(-1)
    assert processor.get_image_processing_way() == 0


def test_facade_stop_invalidation_rejects_late_mode_commands(processor):
    processor.slot_set_auto_processing_way(80, 0)
    processor._invalidate_processing()
    processor.slot_set_auto_processing_way(80, 1)
    processor.slot_set_auto_processing_way(81, 0)
    assert processor.get_image_processing_way() == -1


def _binary_mask(rectangles):
    image = np.zeros((32, 32), dtype=np.uint8)
    for left, top, right, bottom in rectangles:
        cv2.rectangle(image, (left, top), (right, bottom), 255, -1)
    return image


def _trapped_scan(processor, mask, timestamp=11):
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    # Put any small rejected foreground after the valid cell to check the recorded area.
    contours = sorted(contours, key=cv2.contourArea, reverse=True)
    processor.start_time = time.perf_counter()
    processor.particle_detection_for_trapped(mask.astype(np.uint16), mask, contours, 32, timestamp)


@pytest.mark.parametrize("rectangles,state", [
    ([(10, 23, 17, 31)], 1),
    ([(10, 22, 17, 30)], 0),  # one pixel short of the bottom
    ([(10, 0, 17, 8)], 0),
    ([(0, 10, 7, 18)], 0),
    ([(24, 10, 31, 18)], 0),
    ([(10, 11, 17, 19), (29, 31, 30, 31)], 0),  # unrelated tiny bottom noise
    ([(10, 23, 17, 31), (24, 5, 30, 12)], 0),  # two valid cells
    ([(10, 23, 17, 31), (28, 5, 29, 5)], 1),  # one valid cell plus rejected noise
])
def test_trapped_requires_the_unique_valid_binary_cell_on_bottom(processor, rectangles, state):
    events, observations = [], []
    processor.signal_finishROIProcessing.connect(lambda *args: events.append(args))
    processor.signal_processedROIImage_for_view.connect(observations.append)
    processor.slot_set_image_processing_way(1)
    _trapped_scan(processor, _binary_mask(rectangles))
    assert events == [(1, state)]
    assert observations[0]["miss_add"] == 1 - state
    if state:
        assert observations[0]["cell_area"] == 56.0


def test_trapped_waits_for_bottom_until_last_allowed_frame(processor):
    processor.max_trappedScan_number = 2
    events = []
    processor.signal_finishROIProcessing.connect(lambda *args: events.append(args))
    processor.slot_set_image_processing_way(1)
    _trapped_scan(processor, _binary_mask([(10, 22, 17, 30)]))
    assert events == []
    assert processor.get_image_processing_way() == 1
    _trapped_scan(processor, _binary_mask([(10, 23, 17, 31)]), 12)
    assert events == [(1, 1)]
    assert processor.get_image_processing_way() == -1


@pytest.mark.parametrize("way", [1, 3, 4])
def test_truncated_roi_finishes_as_miss(processor, way):
    processor.roi_params[way] = (0, 8, 32, 32)
    results = []
    processor.signal_finish_auto_ROI_processing.connect(lambda *args: results.append(args))
    processor.slot_set_auto_processing_way(81, way)
    processor.actual_basic_image_processing(0, 11, frame(True, center=(16, 28)))
    assert results == [(81, way, 0)]


def test_sort_waits_within_its_own_budget_and_hits_on_last_frame(processor):
    processor.max_sortScan_number = 2
    processor.max_collectedScan_number = 9
    results = []
    processor.signal_finish_auto_ROI_processing.connect(lambda *args: results.append(args))
    processor.slot_set_auto_processing_way(91, 3)
    processor.actual_basic_image_processing(0, 11, frame(False))
    assert results == []
    processor.actual_basic_image_processing(1, 12, frame(True))
    assert results == [(91, 3, 1)]
    processor.slot_set_auto_processing_way(92, 3)
    processor.actual_basic_image_processing(2, 13, frame(False))
    processor.actual_basic_image_processing(3, 14, frame(False))
    assert results[-1] == (92, 3, 0)
    assert len(results) == 2


def test_snapshot_taken_before_new_roi_stage_cannot_trigger_that_stage(processor):
    events = []
    done = threading.Event()

    def record(*args):
        events.append(args)
        done.set()

    processor.signal_finish_auto_ROI_processing.connect(record, Qt.DirectConnection)
    processor.slot_set_auto_processing_way(101, 2)
    capture_token = processor._processing_token()
    processor.slot_set_auto_processing_way(101, 3)
    # Simulate a frame whose SDK acquisition began before the Release -> Sort transition.
    processor._accept_camera_snapshot(0, frame(True), 11, capture_token)
    assert processor._frame_queue.empty()
    assert not events
    processor._accept_camera_snapshot(1, frame(True), 12, processor._processing_token())
    assert done.wait(2)
    assert events == [(101, 3, 1)]


@pytest.mark.parametrize("shape,expected", [
    ("circle", 1), ("small", 0), ("large", 0), ("ellipse", 0),
    ("cross", 0), ("two_cells", 0), ("cell_and_noise", 1),
])
def test_sort_filters_area_shape_and_number_of_candidates(processor, shape, expected):
    mask = np.zeros((32, 32), dtype=np.uint8)
    if shape in ("circle", "cell_and_noise"):
        cv2.circle(mask, (16, 16), 5, 255, -1)
        if shape == "cell_and_noise":
            mask[1, 1] = 255
    elif shape == "small":
        cv2.circle(mask, (16, 16), 2, 255, -1)
    elif shape == "large":
        cv2.circle(mask, (16, 16), 12, 255, -1)
    elif shape == "ellipse":
        cv2.ellipse(mask, (16, 16), (8, 5), 0, 0, 360, 255, -1)
    elif shape == "cross":
        cv2.rectangle(mask, (5, 13), (27, 19), 255, -1)
        cv2.rectangle(mask, (13, 5), (19, 27), 255, -1)
    else:
        cv2.circle(mask, (9, 16), 5, 255, -1)
        cv2.circle(mask, (23, 16), 5, 255, -1)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    contours = sorted(contours, key=cv2.contourArea, reverse=True)
    events, observations = [], []
    processor.signal_finishROIProcessing.connect(lambda *args: events.append(args))
    processor.signal_processedROIImage_for_view.connect(observations.append)
    processor.slot_set_image_processing_way(3)
    processor.start_time = time.perf_counter()
    processor.particle_detection_for_sort(mask.astype(np.uint16), mask, contours, 11)
    assert events == [(3, expected)]
    if expected:
        assert observations[0]["cell_area"] == cv2.contourArea(contours[0])


def _recognition_parameters(maximum_area):
    return {
        "threshold_Bi": 100, "minArea": 40, "maxArea": maximum_area,
        "displayGray_max": 5000, "collectFrames": 9, "sortFrames": 1, "trapFrames": 2,
        "missEventVideoSaveModel": False, "missEventSavePreFrames": 0,
        "cellFlowThroughROI_X": 0, "cellFlowThroughROI_Y": 0,
        "cellFlowThroughROI_width": 32, "cellFlowThroughROI_height": 32,
        "captureROI_X": 5, "captureROI_width": 25,
        "trappedROI_X": 0, "trappedROI_Y": 0, "trappedROI_width": 32, "trappedROI_height": 32,
        "sortROI_X": 0, "sortROI_Y": 0, "sortROI_width": 32, "sortROI_height": 32,
        "collectedROI_X": 0, "collectedROI_Y": 0, "collectedROI_width": 32, "collectedROI_height": 32,
    }


def test_roi_parameter_edit_invalidates_inflight_frame(processor, monkeypatch):
    processor.slot_image_processing_parameters(_recognition_parameters(50))
    processor.slot_set_auto_processing_way(102, 3)
    previous = processor._processing_token()
    processor.slot_image_processing_parameters(_recognition_parameters(50))
    assert processor._processing_token() == previous
    image = np.zeros((32, 32), dtype=np.uint16)
    cv2.circle(image, (8, 8), 5, 4000, -1)
    cv2.circle(image, (24, 24), 5, 4000, -1)
    original_area = cv2.contourArea
    calls = []

    def area_during_parameter_edit(contour):
        calls.append(1)
        if len(calls) == 2:
            processor.slot_image_processing_parameters(_recognition_parameters(200))
        return original_area(contour)

    monkeypatch.setattr(cv2, "contourArea", area_during_parameter_edit)
    events = []
    processor.signal_finish_auto_ROI_processing.connect(lambda *args: events.append(args))
    processor.actual_basic_image_processing(0, 11, image)
    assert len(calls) >= 2
    assert processor._processing_token() != previous
    assert processor.get_image_processing_way() == 3 and not events
    processor.actual_basic_image_processing(1, 12, frame(True))
    assert events == [(102, 3, 1)]


def test_sort_uses_consistent_area_threshold_for_all_contours(processor, monkeypatch):
    processor.minArea = 20
    processor.maxArea = 50
    mask = np.zeros((32, 32), dtype=np.uint8)
    cv2.circle(mask, (8, 16), 6, 255, -1)
    cv2.circle(mask, (24, 16), 6, 255, -1)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    original_area = cv2.contourArea
    calls = []

    def area_during_edit(contour):
        calls.append(1)
        if len(calls) == 2:
            processor.maxArea = 200
        return original_area(contour)

    monkeypatch.setattr(cv2, "contourArea", area_during_edit)
    events = []
    processor.signal_finishROIProcessing.connect(lambda *args: events.append(args))
    processor.slot_set_image_processing_way(3)
    processor.start_time = time.perf_counter()
    processor.particle_detection_for_sort(mask.astype(np.uint16), mask, contours, 11)
    assert events == [(3, 0)]
