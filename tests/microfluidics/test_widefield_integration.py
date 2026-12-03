from __future__ import annotations

import csv
import importlib
import json
import sys
import time
import types
from pathlib import Path
from unittest import mock

import pytest
import tifffile
from PyQt5 import QtCore, QtTest, QtWidgets

from .test_ui_regressions import load_windows_gui_fonts

from sim_control.adapters import HardwareError
from sim_control.controller import SimAcquisitionController
from sim_control.models import AppConfig, BackendConfig, CameraConfig, SimTaskConfig, ZScanConfig
from sim_control.z_position_records import ZPositionAsyncWriter


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


@pytest.fixture
def controller(app):
    owner = SimAcquisitionController(BackendConfig(simulation_mode=True))
    owner.camera_adapter.connect()
    owner.slm_adapter.connect()
    try:
        yield owner
    finally:
        assert owner.shutdown()


def wait_for_result(app, results):
    deadline = time.monotonic() + 5
    while not results and time.monotonic() < deadline:
        app.processEvents()
        QtTest.QTest.qWait(5)
    assert results
    return results.pop(0)


def position_report_directory(folder, task_id):
    reports = list((folder / "z_position_records").glob(f"*_{task_id}"))
    assert len(reports) == 1, f"Expected one position report for {task_id}, found {reports}"
    return reports[0]


def read_position_records(report_dir):
    return [json.loads(line) for line in (report_dir / "records.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize(("direction", "expected_positions"), [
    (None, [None]),
    ("positive_z", [0.0, 0.5, 1.0]),
    ("negative_z", [0.0, -0.5, -1.0]),
    ("center", [-0.5, 0.0, 0.5]),
    ("center_down", [0.5, 0.0, -0.5]),
])
def test_controller_writes_widefield_without_repertoire_or_sim9_signal(
    app, controller, tmp_path, direction, expected_positions,
):
    results = []
    controller.signal_widefield_result_ready.connect(results.append)
    status_events = []
    controller.signal_status_changed.connect(lambda status, payload: status_events.append((status, payload)))
    sim9_signal = mock.Mock()
    controller.signal_acquisition_ready.connect(sim9_signal)
    output = tmp_path / "widefield.tif"
    task = SimTaskConfig(camera=CameraConfig(exposure_us=1375, roi_width=16, roi_height=16))
    enabled = direction is not None
    config = ZScanConfig(enabled=enabled, select_focus_plane=True, direction=direction or "center_down",
                         step_um=0.5, num_steps=2, exposure_preset_ms=20, return_to_initial_z=True)
    task_id = controller.start_widefield_acquisition(task, output_path=output, z_scan_config=config)
    assert controller.is_busy
    result = wait_for_result(app, results)["result"]
    assert result.task_id == task_id
    assert result.status == "complete", result.message
    assert not controller.is_busy
    assert controller.repertoire_profile is None
    assert not controller.widefield_cleanup_pending
    assert controller.stage_adapter.is_connected is enabled
    assert result.completed_layers == (3 if enabled else 1)
    assert result.return_outcome.succeeded is enabled
    sim9_signal.assert_not_called()
    with tifffile.TiffFile(output) as image:
        assert len(image.pages) == result.completed_layers
        assert all(page.shape == (16, 16) and page.dtype.name == "uint16" for page in image.pages)
        metadata = [json.loads(page.description) for page in image.pages]
    assert [page["exposure_us"] for page in metadata] == [1375] * result.completed_layers
    assert [page["requested_z_um"] for page in metadata] == expected_positions

    if not enabled:
        assert not (tmp_path / "z_position_records").exists()
        assert not any(status.startswith("z_position_report_") for status, _ in status_events)
        return

    report_dir = position_report_directory(tmp_path, task_id)
    assert {item.name for item in report_dir.iterdir()} == {"run.json", "records.jsonl", "captures.csv", "samples.csv"}
    run = json.loads((report_dir / "run.json").read_text(encoding="utf-8"))
    assert run["task_id"] == task_id and run["acquisition_mode"] == "widefield"
    assert run["z_scan_config"]["direction"] == direction
    assert run["z_stack_output_path"] == str(output)
    assert run["result"]["status"] == "complete"
    assert run["result"]["return_outcome"] == result.return_outcome.as_dict()
    assert run["result"]["actual_image_outputs"] == [str(output)]
    assert run["save"]["save_status"] == "saved"

    *planes, returned = read_position_records(report_dir)
    assert [record["capture_kind"] for record in planes] == ["widefield"] * result.completed_layers
    assert [record["target_z_um"] for record in planes] == expected_positions
    for plane, page in zip(planes, metadata, strict=True):
        assert plane["task_id"] == task_id and plane["plane_index"] == page["plane_index"]
        assert plane["record_id"] == page["z_diagnostics"]["record_id"]
        assert plane["pre_check"]["final_z_um"] == page["measured_z_um"]
        assert plane["images_complete"] and plane["frame_count"] == 1
        assert plane["image_path"] == str(output) and plane["image_path_status"] == "requested"
        assert {"pre_check", "post_check"} <= {sample["phase"] for sample in plane["samples"]}
    assert returned["capture_kind"] == "return" and returned["target_z_um"] == 0.0
    assert returned["image_path"] is None
    with (report_dir / "captures.csv").open(encoding="utf-8-sig", newline="") as stream:
        assert [row["record_id"] for row in csv.DictReader(stream)] == [record["record_id"] for record in (*planes, returned)]
    with (report_dir / "samples.csv").open(encoding="utf-8-sig", newline="") as stream:
        assert [(row["record_id"], row["phase"]) for row in csv.DictReader(stream)] == [
            (record["record_id"], sample["phase"]) for record in (*planes, returned) for sample in record["samples"]
        ]

    saved, = [payload for status, payload in status_events if status == "z_position_report_saved"]
    assert saved["task_id"] == task_id and Path(saved["output_directory"]) == report_dir


def test_controller_preserves_completed_planes_after_camera_read_failure(app, controller, tmp_path):
    results = []
    controller.signal_widefield_result_ready.connect(results.append)
    read_frame = controller.camera_adapter.read_frame_sequence
    exposures = 0

    def fail_second_read(*args, **kwargs):
        nonlocal exposures
        exposures += 1
        if exposures == 2:
            raise HardwareError("camera read failed")
        return read_frame(*args, **kwargs)

    task = SimTaskConfig(camera=CameraConfig(roi_width=16, roi_height=16))
    config = ZScanConfig(enabled=True, num_steps=2, return_to_initial_z=True)
    with mock.patch.object(controller.camera_adapter, "read_frame_sequence", side_effect=fail_second_read):
        controller.start_widefield_acquisition(task, output_path=tmp_path / "widefield.tif", z_scan_config=config)
        result = wait_for_result(app, results)["result"]
    assert result.status == "failed" and "camera read failed" in result.message
    assert result.completed_layers == 1 and result.return_outcome.succeeded
    assert not controller.is_busy and not controller.widefield_cleanup_pending
    with tifffile.TiffFile(result.output_paths[0]) as image:
        assert len(image.pages) == 1
    report_dir = position_report_directory(tmp_path, result.task_id)
    run = json.loads((report_dir / "run.json").read_text(encoding="utf-8"))
    assert run["result"]["status"] == "failed" and "camera read failed" in run["result"]["error"]
    assert run["result"]["actual_image_outputs"] == list(result.output_paths)
    first, second, returned = read_position_records(report_dir)
    assert first["plane_index"] == 0 and first["images_complete"]
    assert second["plane_index"] == 1 and second["status"] == "failed" and not second["images_complete"]
    assert returned["capture_kind"] == "return"


def test_controller_cancellation_saves_position_report_and_partial_tiff(app, controller, tmp_path):
    results = []
    controller.signal_widefield_result_ready.connect(results.append)
    writer = controller._get_series_writer()
    submit = writer.submit_z_layer

    def stop_after_first_layer(**kwargs):
        submit(**kwargs)
        controller.stop()

    task = SimTaskConfig(camera=CameraConfig(roi_width=16, roi_height=16))
    config = ZScanConfig(enabled=True, direction="center_down", num_steps=2, return_to_initial_z=True)
    with mock.patch.object(writer, "submit_z_layer", side_effect=stop_after_first_layer):
        controller.start_widefield_acquisition(task, output_path=tmp_path / "widefield.tif", z_scan_config=config)
        result = wait_for_result(app, results)["result"]

    assert result.status == "cancelled" and result.completed_layers == 1
    assert result.return_outcome.succeeded
    partial = tmp_path / "widefield.partial-z1of3.tif"
    assert result.output_paths == (str(partial),)
    with tifffile.TiffFile(partial) as image:
        assert len(image.pages) == 1
    report_dir = position_report_directory(tmp_path, result.task_id)
    run = json.loads((report_dir / "run.json").read_text(encoding="utf-8"))
    assert run["result"]["status"] == "cancelled"
    assert run["result"]["actual_image_outputs"] == [str(partial)]
    plane, returned = read_position_records(report_dir)
    assert plane["plane_index"] == 0 and plane["images_complete"]
    assert returned["capture_kind"] == "return"


def test_controller_report_save_failure_preserves_completed_widefield_tiff(app, controller, tmp_path):
    results = []
    controller.signal_widefield_result_ready.connect(results.append)
    report_failures = []

    def collect_report_failure(status, payload):
        if status == "z_position_report_failed":
            report_failures.append(payload)

    controller.signal_status_changed.connect(collect_report_failure)
    task = SimTaskConfig(camera=CameraConfig(roi_width=16, roi_height=16))
    config = ZScanConfig(enabled=True, num_steps=2, return_to_initial_z=False)
    output = tmp_path / "widefield.tif"
    with mock.patch.object(ZPositionAsyncWriter, "_write_run", side_effect=OSError("position report disk error")):
        task_id = controller.start_widefield_acquisition(task, output_path=output, z_scan_config=config)
        result = wait_for_result(app, results)["result"]

    assert result.status == "failed" and "position report disk error" in result.message
    assert result.completed_layers == 3 and result.output_paths == (str(output),)
    with tifffile.TiffFile(output) as image:
        assert len(image.pages) == 3
    failed, = report_failures
    report_dir = position_report_directory(tmp_path, task_id)
    assert failed["task_id"] == task_id and Path(failed["output_directory"]) == report_dir
    assert [record["plane_index"] for record in read_position_records(report_dir)] == [0, 1, 2]


def test_controller_reports_writer_failure_and_retains_completed_plane(app, controller, tmp_path):
    results = []
    controller.signal_widefield_result_ready.connect(results.append)
    writer = controller._get_series_writer()
    write_chunk = writer._write_z_chunk

    def fail_second_write(state, payload):
        if payload["plane_index"] == 1:
            raise OSError("test disk write failure")
        return write_chunk(state, payload)

    task = SimTaskConfig(camera=CameraConfig(roi_width=16, roi_height=16))
    config = ZScanConfig(enabled=True, num_steps=2, return_to_initial_z=True)
    with mock.patch.object(writer, "_write_z_chunk", side_effect=fail_second_write):
        controller.start_widefield_acquisition(task, output_path=tmp_path / "widefield.tif", z_scan_config=config)
        result = wait_for_result(app, results)["result"]
    assert result.status == "failed" and "test disk write failure" in result.message
    assert result.completed_layers == 1 and result.return_outcome.succeeded
    assert not controller.is_busy and not controller.widefield_cleanup_pending
    with tifffile.TiffFile(result.output_paths[0]) as image:
        assert len(image.pages) == 1


def test_controller_publishes_cleanup_fault_before_widefield_only_retry(app, controller, tmp_path):
    results = []
    controller.signal_widefield_result_ready.connect(results.append)
    slm = controller.slm_adapter
    set_pattern = slm.set_white_test_pattern

    def fail_disable(enabled):
        if not enabled:
            raise HardwareError("white-off readback failed")
        set_pattern(enabled)

    task = SimTaskConfig(camera=CameraConfig(roi_width=16, roi_height=16))
    output = tmp_path / "widefield.tif"
    config = ZScanConfig(enabled=False)
    with mock.patch.object(slm, "set_white_test_pattern", side_effect=fail_disable):
        controller.start_widefield_acquisition(task, output_path=output, z_scan_config=config)
        result = wait_for_result(app, results)["result"]
        assert result.status == "failed"
        assert result.completed_layers == 1
        assert result.output_paths
        assert controller.widefield_cleanup_pending
        with pytest.raises(HardwareError, match="重试"):
            controller.disconnect_slm()
        with pytest.raises(HardwareError, match="重试"):
            controller.start_widefield_acquisition(task, output_path=output, z_scan_config=config)

    with mock.patch.object(controller.daq_adapter, "play_waveform", wraps=controller.daq_adapter.play_waveform) as play:
        controller.retry_widefield_cleanup()
        result = wait_for_result(app, results)
        assert result["cleanup_only"] and not result["message"]
        play.assert_not_called()
    assert not controller.is_busy
    assert not controller.widefield_cleanup_pending


def test_widefield_button_layout_wiring_and_interlock(app, monkeypatch):
    load_windows_gui_fonts()
    control_root = Path(__file__).resolve().parents[2] / "systems" / "microfluidics" / "control_wangbo"
    monkeypatch.syspath_prepend(str(control_root))
    for name in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    main = importlib.import_module("control_wangbo.main")
    ui_type = importlib.import_module("control_wangbo.CellSorting_ui").Ui_Single_Cell_Sorting
    host = QtWidgets.QWidget()
    host.ui = ui_type()
    main.setup_scrollable_cellsorting_ui(host, host.ui)
    host.sim_app_config = AppConfig()
    host.sim_acquisition_controller = types.SimpleNamespace(is_busy=False, widefield_cleanup_pending=False)
    host.sim_camera_connected = host.sim_slm_connected = True
    host.on_sim_camera_setting_changed = mock.Mock()
    host._on_main_red_laser_changed = mock.Mock()
    host._reset_immediate_ro_dropdown = mock.Mock()
    host.on_immediate_ro_changed = mock.Mock()
    host._update_immediate_ro_dropdown_tooltip = mock.Mock()
    trigger = mock.Mock()
    monkeypatch.setattr(main.MainWindow, "trigger_widefield_acquisition", trigger)
    try:
        main.MainWindow._build_sim_immediate_and_acquire_controls(host)
        main.MainWindow._update_widefield_button(host)
        button = host.ui.btn_widefield_acquire
        assert host.ui.panel_sim.isAncestorOf(button)
        assert button.parentWidget() is host.ui.btn_sim9_acquire.parentWidget()
        assert button.isEnabled()
        button.click()
        trigger.assert_called_once_with(host)

        host.sim_acquisition_in_progress = True
        main.MainWindow._update_widefield_button(host)
        assert not button.isEnabled()
        host.sim_acquisition_in_progress = False
        host.sim_acquisition_controller.widefield_cleanup_pending = True
        main.MainWindow._update_widefield_button(host)
        assert button.isEnabled() and button.text() == "重试关光"
        assert main.MainWindow._sim_runtime_busy(host)

        host.resize(900, 600)
        host.show()
        app.processEvents()
        panel = host.ui.panel_sim
        configuration = host.ui.grp_simConfiguration
        assert QtCore.QRect(button.mapTo(panel, QtCore.QPoint()), button.size()).bottom() < (
            configuration.mapTo(panel, QtCore.QPoint()).y()
        )
        assert host.cellsorting_scroll_area.horizontalScrollBar().maximum() == 0
        host.cellsorting_scroll_area.ensureWidgetVisible(button)
        assert button.visibleRegion().boundingRect() == button.rect()
    finally:
        host.close()


@pytest.mark.parametrize("z_scan_enabled", [False, True])
def test_gui_waits_for_preview_and_uses_click_time_snapshot(app, monkeypatch, tmp_path, z_scan_enabled):
    control_root = Path(__file__).resolve().parents[2] / "systems" / "microfluidics" / "control_wangbo"
    monkeypatch.syspath_prepend(str(control_root))
    for name in ("MCUTriggerThread", "mvsdk", "FastCameraThread"):
        if name not in sys.modules:
            monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    main = importlib.import_module("control_wangbo.main")
    window = main.MainWindow
    config = AppConfig(
        camera=CameraConfig(exposure_us=1375, roi_width=512, roi_height=256),
        z_scan=ZScanConfig(enabled=z_scan_enabled, step_um=0.15),
    )
    controller = types.SimpleNamespace(start_widefield_acquisition=mock.Mock(return_value="widefield-test"))
    host = types.SimpleNamespace(
        ui=types.SimpleNamespace(), sim_app_config=config, sim_acquisition_controller=controller,
        sim_camera_connected=True, sim_slm_connected=True, sim_preview_requested=True,
        sim_preview_restart_timer=mock.Mock(), ensure_sim_runtime=mock.Mock(return_value=True),
        set_sim_camera_controls_enabled=mock.Mock(), _set_zscan_formal_controls_enabled=mock.Mock(),
        update_sim_camera_action_buttons=mock.Mock(), stop_immediate_live_mode=mock.Mock(),
        _immediate_live_active_or_pending=mock.Mock(return_value=False),
        _select_immediate_ro_none_without_clearing=mock.Mock(),
        stop_sim_preview=mock.Mock(return_value=False),
        _reserve_next_sim_save_spec=mock.Mock(return_value={
            "number": 3, "suffix": "trial", "z_scan_step_nm": 150, "folder": str(tmp_path),
        }),
        _sanitize_sim_save_suffix=str,
        _coerce_sim_save_next_number=int,
    )
    host._sim_save_filename_for_number = types.MethodType(window._sim_save_filename_for_number, host)

    def sync_settings(*, save_to_disk):
        assert window._widefield_owns_hardware(host)
        # Committing pending widget text can emit this slot during the snapshot.
        window.on_sim_camera_setting_changed(host)

    host.sync_sim_camera_config_from_ui = mock.Mock(side_effect=sync_settings)
    assert window.trigger_widefield_acquisition(host)
    host.stop_sim_preview.assert_called_once_with(wait=False, stop_immediate_live=False)
    host.sync_sim_camera_config_from_ui.assert_called_once_with(save_to_disk=False)
    controller.start_widefield_acquisition.assert_not_called()
    assert host._widefield_preparing == "preview"

    config.camera.exposure_us = 3333
    config.reconstruction.objective_id = "wi_60x"
    assert window._launch_widefield_worker(host)
    capture_call = controller.start_widefield_acquisition.call_args
    assert capture_call.args[0].camera.exposure_us == 1375
    assert capture_call.kwargs["z_scan_config"].enabled is z_scan_enabled
    z_stack_token = "_zstack(150nm)" if z_scan_enabled else ""
    assert capture_call.kwargs["output_path"] == (
        tmp_path / f"3_488_WF{z_stack_token}_1.375ms_512x256_100X-NA1.49-Oil_trial.tif"
    )
    assert host.sim_resume_preview_after_acquisition
