from __future__ import annotations

import csv
import json
import threading
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

import numpy as np
import pytest
import tifffile

from sim_control.z_position_records import ZPositionAsyncWriter, ZPositionSaveError, position_summary


@pytest.fixture
def tmp_path():
    # Avoid pytest's Windows ACL changes to its shared numbered temp directory.
    with TemporaryDirectory() as directory:
        yield Path(directory)


def _record() -> dict:
    return {
        "record_id": "capture-1", "task_id": "task-1", "plane_index": 0,
        "capture_kind": "sim9", "target_z_um": 1.0, "status": "failed",
        "images_complete": True, "frame_count": 9,
        "move": {"duration_ms": 16}, "pre_check": {"status": "passed", "elapsed_ms": .02},
        "post_check": {"status": "timeout", "elapsed_ms": 2000},
        "capture_stats": {"sample_count": 1, "out_of_tolerance_count": 1, "max_abs_error_nm": 20},
        "samples": [{"phase": "capture", "position_um": 1.02, "error_nm": 20,
                     "read_started_monotonic_s": 10, "read_finished_monotonic_s": 10.00002}],
    }


def _batch():
    return SimpleNamespace(task_id="task-1", stack=np.arange(180, dtype=np.uint16).reshape(9, 4, 5),
                           metadata={"z_position": {"samples": [{"large": True}], "status": "timeout"}})


def test_writer_records_csv_json_and_images_on_its_thread(tmp_path):
    writer = ZPositionAsyncWriter(tmp_path / "report", {"task_id": "task-1"})
    threads = []
    original = writer._write_record
    writer._write_record = lambda *args: (threads.append(threading.get_ident()), original(*args))[-1]
    writer.start()
    writer.submit_record(_record())
    writer.save_completed_batch(_batch(), tmp_path / "complete.tif")
    report = writer.finalize({"status": "failed", "error": "post timeout"})
    assert report["save_status"] == "saved"
    assert report["records_written"] == 1
    assert report["sample_rows"] == 1
    assert report["unsaved_records"] == report["unsaved_images"] == 0
    assert threads == [writer.writer_thread_ident]
    assert threads[0] != threading.get_ident()
    run = json.loads((tmp_path / "report/run.json").read_text(encoding="utf-8"))
    assert run["result"]["status"] == "failed"
    with (tmp_path / "report/samples.csv").open(encoding="utf-8-sig", newline="") as stream:
        samples = list(csv.DictReader(stream))
    assert samples[0]["error_nm"] == "20"
    np.testing.assert_array_equal(tifffile.imread(tmp_path / "complete.tif"), _batch().stack)
    with tifffile.TiffFile(tmp_path / "complete.tif") as tif:
        assert "samples" not in tif.pages[0].description


def test_writer_preflight_refuses_existing_directory(tmp_path):
    writer = ZPositionAsyncWriter(tmp_path, {})
    with pytest.raises(ZPositionSaveError, match="initialization failed"):
        writer.start()
    report = writer.finalize({"status": "failed"})
    assert report["save_status"] == "failed"
    assert not (tmp_path / "run.json").exists()


def test_record_disk_failure_is_reported_and_complete_image_still_preserved(tmp_path):
    writer = ZPositionAsyncWriter(tmp_path / "report", {})
    writer._write_record = mock.Mock(side_effect=OSError("disk error"))
    writer.start()
    writer.submit_record(_record())
    writer.save_completed_batch(_batch())
    report = writer.finalize({"status": "failed"})
    assert report["save_status"] == "failed"
    assert report["unsaved_records"] == 1
    assert report["unsaved_images"] == 0
    assert len(report["saved_image_paths"]) == 1
    with pytest.raises(ZPositionSaveError, match="disk error"):
        writer.check_health()


def test_completed_image_recovery_after_report_thread_exited(tmp_path):
    writer = ZPositionAsyncWriter(tmp_path / "report", {})
    writer.start()
    writer.finalize({"status": "failed"})
    writer.save_completed_batch(_batch(), tmp_path / "saved.tif")
    assert writer.report()["saved_image_paths"] == [str(tmp_path / "saved.tif")]
    assert json.loads((tmp_path / "report/run.json").read_text(encoding="utf-8"))["result"]["status"] == "failed"


def test_preservation_never_overwrites_images(tmp_path):
    image = tmp_path / "saved.tif"
    image.write_bytes(b"original")
    writer = ZPositionAsyncWriter(tmp_path / "report", {})
    writer.start()
    writer.save_completed_batch(_batch(), image)
    report = writer.finalize({"status": "failed"})
    assert image.read_bytes() == b"original"
    assert report["save_status"] == "failed"
    assert report["unsaved_images"] == 1


def test_gui_summary_drops_nested_samples():
    value = {"nested": [{"samples": [1, 2], "post_check": {"samples": [3], "status": "passed"}}]}
    assert position_summary(value) == {"nested": [{"post_check": {"status": "passed"}}]}


def test_unaccepted_records_are_counted_once_retained_and_never_reported_saved(tmp_path):
    writer = ZPositionAsyncWriter(tmp_path / "report", {"task_id": "task-1"})
    writer.start()
    writer.submit_record(_record())
    rejected = {**_record(), "record_id": "capture-rejected"}
    writer.note_unaccepted_records([rejected, rejected])
    writer.note_unaccepted_records([rejected])
    writer.update_run_metadata({"effective_position_check": {"position_tolerance_um": .01}, "sdk_session_metadata": {"um_per_count": .01}})
    report = writer.finalize({"status": "failed"})
    assert report["save_status"] == "failed"
    assert report["unsaved_records"] == report["unaccepted_records"] == 1
    assert report["unaccepted_records_retained"] == 1
    retained = (tmp_path / "report/unaccepted_records.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(retained) == 1
    assert json.loads(retained[0])["samples"] == rejected["samples"]
    assert '"samples":' not in json.dumps(report)
    run = json.loads((tmp_path / "report/run.json").read_text(encoding="utf-8"))
    assert run["sdk_session_metadata"]["um_per_count"] == .01
    assert run["save"]["unsaved_records"] == 1


def test_image_references_use_task_paths_and_keep_non_imaging_records_empty(tmp_path):
    writer = ZPositionAsyncWriter(tmp_path / "report", {
        "z_stack_output_path": "stack.tif", "focus_output_path": "focus.tif",
        "raw_output_path": "raw.tif", "focus_diagnostics_enabled": True,
    })
    writer.start()
    for kind in ("z_stack_sim9", "focus_prescan", "best_focus_sim9", "return", "best_focus_position"):
        writer.submit_record({**_record(), "record_id": kind, "capture_kind": kind, "image_path": None})
    writer.update_run_metadata({"focus_diagnostics_enabled": False})
    writer.submit_record({**_record(), "record_id": "focus-disabled", "capture_kind": "focus_prescan"})
    report = writer.finalize({"status": "complete", "actual_image_outputs": ["stack.partial-z1of3.tif"]})
    assert report["save_status"] == "saved"
    records = [json.loads(line) for line in (tmp_path / "report/records.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [row.get("image_path") for row in records] == ["stack.tif", "focus.tif", "raw.tif", None, None, None]
    assert all(row["image_path_status"] == "requested" for row in records[:3])


def test_save_only_after_finalize_timeout_waits_for_consumer_then_recovers(tmp_path):
    entered, release = threading.Event(), threading.Event()
    writer = ZPositionAsyncWriter(tmp_path / "report", {}, finish_timeout_s=.01)
    original = writer._write_record
    def blocked(*args):
        entered.set()
        assert release.wait(5)
        original(*args)
    writer._write_record = blocked
    writer.start()
    writer.submit_record(_record())
    assert entered.wait(2)
    report = writer.finalize({"status": "failed"})
    assert not report["writer_finished"]
    assert not writer.wait_for_terminal(timeout_s=.001)
    completed = threading.Event()
    def preserve():
        writer.save_completed_batch(_batch(), tmp_path / "recovered.tif")
        completed.set()
    recover = threading.Thread(target=preserve)
    recover.start()
    assert not completed.wait(.02)
    release.set()
    recover.join(3)
    assert completed.is_set()
    assert writer.wait_for_terminal(timeout_s=2)
    assert (tmp_path / "recovered.tif").exists()
    assert writer.report()["save_status"] == "failed"  # the earlier timeout remains visible
    assert writer.report()["unsaved_images"] == 0


@pytest.mark.parametrize("terminal", ["failed", "cancelled", "report_failed"])
def test_controller_post_failure_preserves_complete_batch_without_success_signal(tmp_path, terminal):
    from sim_control.controller import SimAcquisitionWorker
    from sim_control.acquisition_core import AcquisitionCancelled
    from sim_control.models import CameraConfig, DaqLineConfig, PatternPreparationResult, SimTaskConfig, ZScanConfig
    from sim_control.slm_repertoire import read_slm_repertoire
    worker = SimAcquisitionWorker()
    ready, failures, statuses, cancellations = [], [], [], []
    worker.signal_acquisition_ready.connect(ready.append)
    worker.signal_acquisition_failed.connect(lambda *args: failures.append(args))
    worker.signal_acquisition_cancelled.connect(lambda *args: cancellations.append(args))
    worker.signal_status_changed.connect(lambda *args: statuses.append(args))
    camera, slm, stage = mock.Mock(), mock.Mock(), mock.Mock()
    camera.apply_config.return_value = {}
    stage.is_connected = True
    slm.is_connected.return_value = True
    slm.read_repertoire_name.return_value = "2d_1.75.repz11"
    slm.list_running_orders.return_value = [
        (1, "488_1.75_2d_10ms"),
        (2, "488_1.75_2d_zscan3p_8ms"),
    ]
    slm.select_running_order.return_value = {}
    payload = {
        "task": SimTaskConfig(camera=CameraConfig(roi_width=5, roi_height=4)), "task_id": "task-1",
        "daq_config": DaqLineConfig(), "pattern_result": PatternPreparationResult(),
        "waveform_builder": mock.Mock(), "daq_adapter": mock.Mock(), "camera_adapter": camera,
        "slm_adapter": slm, "stage_adapter": stage,
        "slm_repertoire_profile": read_slm_repertoire(slm),
        "z_scan_config": ZScanConfig(enabled=True), "z_scan_enabled": True,
        "position_output_directory": tmp_path, "raw_output_path": tmp_path / "raw.tif",
    }
    error = AcquisitionCancelled("post-check cancelled") if terminal == "cancelled" else RuntimeError("post-check timeout")
    error.completed_batch = _batch()
    def capture(**kwargs):
        assert kwargs["on_focus_frame"] is None
        kwargs["position_record_sink"].submit_record(_record())
        if terminal == "report_failed":
            kwargs["position_record_sink"]._write_run = mock.Mock(side_effect=OSError("run.json failure"))
            return _batch()
        raise error
    with mock.patch("sim_control.controller.find_best_running_order", return_value=(1, "488_1.75_2d_10ms", [])), \
         mock.patch("sim_control.controller.find_z_scan_running_order", return_value=(2, "488_1.75_2d_zscan3p_8ms", [])), \
         mock.patch("sim_control.controller.preflight_z_scan_plan", return_value=mock.Mock()), \
         mock.patch("sim_control.controller.run_single_acquisition", side_effect=capture):
        worker.slot_start(payload)
    assert ready == []
    assert len(failures) == (0 if terminal == "cancelled" else 1)
    assert len(cancellations) == (1 if terminal == "cancelled" else 0)
    if terminal == "failed":
        assert "post-check timeout" in failures[0][1]
    assert (tmp_path / "raw.tif").exists()
    saved = next(data for name, data in statuses if name == (
        "z_position_report_failed" if terminal == "report_failed" else "z_position_report_saved"))
    assert saved["records_written"] == 1
    assert saved["writer_finished"]
