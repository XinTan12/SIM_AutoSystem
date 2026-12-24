"""Sort keyframes: the recognizer and real Qt GUI, with simulated hardware only."""

from __future__ import annotations

import threading

import cv2
import numpy as np
import pytest
from PyQt5.QtCore import Qt

from . import test_main_window_hooks_integration as gui_support
from .test_auto_roi_processing_sessions import frame, processor  # noqa: F401
from .test_main_window_hooks_integration import app, harness, legacy_main  # noqa: F401
from .test_mcu_capture_ownership import CAPTURE, RELEASE, SORT, serial_window  # noqa: F401
from tests.sim_main_window_support import wait_for_qt_condition


def _images(event):
    return tuple(event[name] for name in ("roi_frame", "processed_frame", "target_frame"))


def test_sort_success_keyframe_has_three_matched_views_and_session(processor):
    observations = []
    processor.signal_processedROIImage_for_view.connect(observations.append, Qt.DirectConnection)
    processor.slot_set_auto_processing_way(51, 3)
    image = frame(True)
    processor.actual_basic_image_processing(0, 11, image)
    assert len(observations) == 1
    result = observations[0]
    assert result["session_id"] == 51 and result["processing_state"] == 1
    original, processed, target = _images(result)
    expected = processor.convert_16bit_to_8bit(image, processor.maxGray)
    np.testing.assert_array_equal(original, expected)
    assert set(np.unique(processed)) == {0, 255}
    assert np.any(target != original)
    assert np.all(target[target != original] == 255)
    assert original[16, 16] == target[16, 16] < 255


def test_sort_miss_displays_last_valid_frame_without_selecting_either_cell(processor):
    observations, completions = [], []
    processor.signal_processedROIImage_for_view.connect(observations.append, Qt.DirectConnection)
    processor.signal_finish_auto_ROI_processing.connect(lambda *args: completions.append(args), Qt.DirectConnection)
    processor.max_sortScan_number = 2
    processor.slot_set_auto_processing_way(52, 3)
    processor.actual_basic_image_processing(0, 11, frame(False))
    assert not observations and not completions
    image = np.zeros((32, 32), dtype=np.uint16)
    cv2.circle(image, (8, 16), 5, 2000, -1)
    cv2.circle(image, (24, 16), 5, 3000, -1)
    processor.actual_basic_image_processing(1, 12, image)
    assert len(observations) == 1 and completions == [(52, 3, 0)]
    result = observations[0]
    assert result["session_id"] == 52 and result["processing_state"] == 0
    original, processed, target = _images(result)
    np.testing.assert_array_equal(original, processor.convert_16bit_to_8bit(image, processor.maxGray))
    assert set(np.unique(processed)) == {0, 255}
    np.testing.assert_array_equal(target, original)


def test_sort_miss_after_invalid_final_frame_keeps_the_last_valid_keyframe(processor):
    observations = []
    processor.signal_processedROIImage_for_view.connect(observations.append, Qt.DirectConnection)
    processor.max_sortScan_number = 2
    processor.slot_set_auto_processing_way(54, 3)
    image = np.zeros((32, 32), dtype=np.uint16)
    cv2.rectangle(image, (4, 13), (28, 17), 3000, -1)  # rejected by aspect ratio
    processor.actual_basic_image_processing(0, 11, image)
    assert not observations
    # Wrong camera size for the background/ROI, but same scan epoch.
    processor.actual_basic_image_processing(1, 12, np.zeros((31, 31), dtype=np.uint16))
    assert len(observations) == 1
    result = observations[0]
    assert result["session_id"] == 54 and result["processing_state"] == 0
    original, processed, target = _images(result)
    np.testing.assert_array_equal(original, processor.convert_16bit_to_8bit(image, processor.maxGray))
    assert set(np.unique(processed)) == {0, 255}
    np.testing.assert_array_equal(target, original)


def test_sort_miss_without_valid_image_does_not_fabricate_camera_pixels(processor):
    observations = []
    processor.signal_processedROIImage_for_view.connect(observations.append, Qt.DirectConnection)
    processor.slot_updateBackgroundFrame(None)
    processor.slot_set_auto_processing_way(53, 3)
    processor.actual_basic_image_processing(0, 11, frame(False))
    assert len(observations) == 1
    result = observations[0]
    assert result["session_id"] == 53 and result["processing_state"] == 0
    assert all(image is None for image in _images(result))
    assert result["keyframe_note"]


@pytest.fixture
def sort_gui(harness, processor, monkeypatch, request):
    # The existing fixture uses real Qt MainWindow and MCU with a fake serial
    # port. Substitute the real recognition worker before camera connection.
    monkeypatch.setattr(gui_support, "FakeImageProcessor", lambda _parent: processor)
    window, port = request.getfixturevalue("serial_window")
    ui = window.ui
    assert window.FastCameraThread.image_processor is processor
    ui.btn_enterImageProcessingModel.click()
    ui.spb_minArea.setValue(50)
    ui.spb_maxArea.setValue(300)
    ui.spb_threshold_Bi.setValue(100)
    ui.spb_fastCamera_displayGray_max.setValue(5000)
    ui.spb_sortFrames.setValue(2)
    ui.spb_collectFrames.setValue(2)
    for prefix in ("cellFlowThroughROI", "sortROI", "collectedROI"):
        for suffix, value in (("X", 0), ("Y", 0), ("width", 32), ("height", 32)):
            getattr(ui, f"spb_{prefix}_{suffix}").setValue(value)
    window.update_image_processing_para()
    assert processor.roi_params[3] == (0, 0, 32, 32)
    assert processor.roi_params[2] == (0, 0, 32, 32)
    assert processor.roi_params[4] == (0, 0, 32, 32)
    assert processor.max_sortScan_number == 2
    window.signal_sendBackgroundFrame.emit(np.zeros((32, 32), dtype=np.uint16))
    return window, port, processor


def _labels(window):
    u = window.ui
    return u.lb_sortROIView_original, u.lb_sortROIView_processed, u.lb_sortROIView_target


def _pixmap_exists(label):
    pixmap = label.pixmap()
    return pixmap is not None and not pixmap.isNull()


def _views_ready(window):
    return all(_pixmap_exists(label) for label in _labels(window))


def _pixmap_images(window):
    assert _views_ready(window)
    return tuple(label.pixmap().toImage().copy() for label in _labels(window))


def _assert_preview_pixels_match_payload(window, payload):
    # Native pixels must be kept so AspectFitImageLabel scales only to paint,
    # not by repeatedly resizing/cropping/padding the stored pixmap itself.
    for rendered, expected in zip(_pixmap_images(window), _images(payload)):
        height, width = expected.shape
        assert rendered.width() == width and rendered.height() == height
        actual = np.array(
            [[rendered.pixelColor(x, y).red() for x in range(width)] for y in range(height)],
            dtype=np.uint8,
        )
        np.testing.assert_array_equal(actual, expected)


def _start_sort(window, port, processor, expected_before=b""):
    window.ui.btn_triggerCapture.click()
    assert wait_for_qt_condition(lambda: bytes(port.transmitted) == expected_before + CAPTURE, 3)
    assert wait_for_qt_condition(window.ui.btn_autoSort.isEnabled, 2)
    window.ui.btn_autoSort.click()
    assert wait_for_qt_condition(lambda: processor.get_image_processing_way() == 2, 2)
    assert not any(_pixmap_exists(label) for label in _labels(window))
    return window._mf_auto_run_id


def _release_into_sort(window, port, processor, before):
    # Fake camera producer hands the real worker an owned frame snapshot.
    processor._accept_camera_snapshot(0, frame(False), 11)
    assert wait_for_qt_condition(lambda: bytes(port.transmitted) == before + RELEASE, 3)
    assert wait_for_qt_condition(lambda: processor.get_image_processing_way() == 3, 2)


def _emit_old_queued_result(processor, event):
    # Real Qt queued delivery from a different thread, after admission advanced.
    thread = threading.Thread(target=lambda: processor.signal_processedROIImage_for_view.emit(event))
    thread.start()
    thread.join(timeout=2)
    assert not thread.is_alive()
    from PyQt5.QtWidgets import QApplication
    QApplication.processEvents()


def test_real_gui_auto_sort_success_miss_cancel_and_stale_keyframes(sort_gui):
    window, port, processor = sort_gui
    ui = window.ui
    observations = []
    processor.signal_processedROIImage_for_view.connect(observations.append, Qt.DirectConnection)

    session = _start_sort(window, port, processor)
    _release_into_sort(window, port, processor, CAPTURE)
    processor._accept_camera_snapshot(1, frame(True), 12)
    assert wait_for_qt_condition(lambda: processor.get_image_processing_way() == 4, 2)
    assert wait_for_qt_condition(lambda: _views_ready(window), 2)
    assert ui.lb_sortCell_total.text() == "1" and ui.lb_sortCell_miss.text() == "0"
    assert ui.lb_sortROI_state.text() == "1"
    original, processed, target = _pixmap_images(window)
    # The three labels must represent different image data (not three copies).
    assert original != processed and original != target and processed != target
    success_views = _pixmap_images(window)
    success = next(result for result in observations if result["imageProcessing_way"] == 3)
    assert success["session_id"] == session
    _assert_preview_pixels_match_payload(window, success)
    processor._accept_camera_snapshot(2, frame(True), 13)
    assert wait_for_qt_condition(lambda: window._mf_sort_state == "idle", 2)
    assert bytes(port.transmitted) == CAPTURE + RELEASE + SORT
    assert _pixmap_images(window) == success_views

    # New run clears old previews. An already queued/result-emitting old frame
    # cannot update the current preview, counters, or data records.
    before = bytes(port.transmitted)
    second = _start_sort(window, port, processor, before)
    assert second > session
    old_count = len(window.roi_data_queue)
    _emit_old_queued_result(processor, success)
    assert not any(_pixmap_exists(label) for label in _labels(window))
    assert len(window.roi_data_queue) == old_count
    assert ui.lb_sortCell_total.text() == "1"
    _release_into_sort(window, port, processor, before + CAPTURE)
    processor._accept_camera_snapshot(3, frame(False), 14)
    assert wait_for_qt_condition(lambda: processor.sortScan_number == 1, 2)
    assert not _views_ready(window)
    miss_frame = np.zeros((32, 32), dtype=np.uint16)
    cv2.circle(miss_frame, (8, 16), 5, 2000, -1)
    cv2.circle(miss_frame, (24, 16), 5, 3000, -1)
    processor._accept_camera_snapshot(4, miss_frame, 15)
    assert wait_for_qt_condition(lambda: window._mf_sort_state == "idle" and _views_ready(window), 2)
    assert bytes(port.transmitted) == before + CAPTURE + RELEASE  # no Sort pulse
    assert ui.lb_sortCell_total.text() == "2" and ui.lb_sortCell_miss.text() == "1"
    assert ui.lb_sortROI_state.text() == "0"
    misses = _pixmap_images(window)
    assert misses[0] == misses[2] and misses[0] != misses[1]
    assert misses != success_views
    last_miss = next(
        result for result in observations
        if result["imageProcessing_way"] == 3 and result["session_id"] == second
    )
    _assert_preview_pixels_match_payload(window, last_miss)

    # Cancellation before the release observation: no old keyframe nor valve
    # command may enter the now-current session.
    before = bytes(port.transmitted)
    third = _start_sort(window, port, processor, before)
    assert third > second
    ui.btn_autoSort.click()
    assert wait_for_qt_condition(lambda: window._mf_sort_state == "idle", 2)
    old_count = len(window.roi_data_queue)
    _emit_old_queued_result(processor, success)
    assert not any(_pixmap_exists(label) for label in _labels(window))
    assert len(window.roi_data_queue) == old_count
    assert bytes(port.transmitted) == before + CAPTURE


def test_real_gui_auto_sort_invalid_background_reports_no_keyframe(sort_gui):
    window, port, processor = sort_gui
    _start_sort(window, port, processor)
    _release_into_sort(window, port, processor, CAPTURE)
    window.signal_sendBackgroundFrame.emit(None)
    processor._accept_camera_snapshot(1, frame(False), 12)
    assert wait_for_qt_condition(lambda: processor.sortScan_number == 1, 2)
    processor._accept_camera_snapshot(2, frame(True), 13)
    assert wait_for_qt_condition(lambda: window._mf_sort_state == "idle", 2)
    assert not any(_pixmap_exists(label) for label in _labels(window))
    assert all(label.text().strip() for label in _labels(window))
    assert window.ui.lb_sortCell_miss.text() == "1"
    assert bytes(port.transmitted) == CAPTURE + RELEASE


def test_sort_gui_keeps_native_long_narrow_keyframe_when_label_is_resized(harness):
    window = harness.build_window()
    # The long ROI would previously be fitted and padded into a label-sized
    # pixmap before the aspect-fit widget scaled again.
    frame = np.arange(400, dtype=np.uint16).reshape(5, 80).astype(np.uint8)
    label = _labels(window)[0]
    window.display_ROI_image(frame, label)
    pixmap = label.pixmap()
    assert (pixmap.width(), pixmap.height()) == (80, 5)
    before = pixmap.toImage().copy()
    label.resize(label.width() + 50, label.height() + 20)
    assert label.pixmap().toImage() == before
    image = label.pixmap().toImage()
    assert image.pixelColor(79, 4).red() == int(frame[4, 79])
