import hashlib
import json

import numpy as np
import pytest
import tifffile

from sim_control.finer_export_queue import export_finer_derivatives
from sim_control.pipeline import _publish_raw_stack_exclusively
from sim_control.sim9_group_tiff import GroupedSim9Tiff
from sim_control.z_stack_io import SeriesWriteJob, ZStackAsyncWriter


@pytest.fixture(autouse=True)
def preserve_legacy_derivative_behavior(monkeypatch):
    # These cases exercise optional legacy-copy failure/collision handling.
    from sim_control import finer_export_queue
    monkeypatch.setattr(finer_export_queue, "PRIMARY_FINER_VALIDATED", False)


def _optics(**overrides):
    return dict(
        finer_export_enabled=True,
        mode="2D-SIM-3",
        excitation_nm=561,
        emission_nm=609,
        magnification=60,
        numerical_aperture=1.2,
        lateral_pixel_size_um=0.10833,
        lateral_pixel_size_source="operator_confirmed_specimen_pitch",
    ) | overrides


@pytest.mark.parametrize("groups", (1, 3))
def test_derivative_never_changes_original_and_grouping_is_not_z(tmp_path, groups):
    pixels = np.arange(groups * 9 * 3 * 4, dtype=np.uint16).reshape(groups * 9, 3, 4)
    grouped = pixels if groups == 1 else GroupedSim9Tiff(
        "job", tuple(np.split(pixels, groups)), (), {}, 561, 20_000,
    )
    raw = _publish_raw_stack_exclusively(grouped, tmp_path / "raw.tif", optics=_optics())
    raw_hash = hashlib.sha256(raw.read_bytes()).digest()
    result = export_finer_derivatives(raw)
    assert len(result) == groups
    assert hashlib.sha256(raw.read_bytes()).digest() == raw_hash
    for group, path in enumerate(result):
        if groups > 1:
            assert f"_group-{group+1:03d}_" in path.name
        with tifffile.TiffFile(path) as check:
            assert len(check.pages) == 9
            assert check.pages[0].tags[65091].value.startswith(b"1-1-9-1-")
            np.testing.assert_equal(check.asarray().reshape(-1, 3, 4), pixels[group*9:(group+1)*9])
    before = [path.stat().st_mtime_ns for path in result]
    assert export_finer_derivatives(raw) == result
    assert [path.stat().st_mtime_ns for path in result] == before


@pytest.mark.parametrize("overrides", [
    {"emission_nm": None},
    {"lateral_pixel_size_um": float("nan")},
    {"lateral_pixel_size_source": None},
    {"mode": None},
    {"mode": "TIRF-SIM-3"},
])
def test_derivative_invalid_optics_does_not_alter_raw_or_create_output(tmp_path, overrides):
    raw = _publish_raw_stack_exclusively(
        np.zeros((9, 3, 4), dtype=np.uint16), tmp_path / "raw.tif", optics=_optics(**overrides),
    )
    with pytest.raises(ValueError):
        export_finer_derivatives(raw)
    assert raw.is_file() and not (tmp_path / "FINER_IMPORT").exists()


@pytest.mark.parametrize("mode", ["2D-SIM-1", "2D-SIM-3", "TIRF-SIM-2"])
def test_derivative_carries_the_recorded_imaging_mode(tmp_path, mode):
    raw = _publish_raw_stack_exclusively(
        np.zeros((9, 3, 4), dtype=np.uint16), tmp_path / "raw.tif", optics=_optics(mode=mode),
    )
    exported, = export_finer_derivatives(raw)
    with tifffile.TiffFile(exported) as saved:
        assert saved.pages[0].tags[65000].value.rstrip(b"\0") == mode.encode()


def test_opt_out_does_not_create_derivative(tmp_path):
    raw = _publish_raw_stack_exclusively(
        np.zeros((9, 3, 4), dtype=np.uint16), tmp_path / "raw.tif", optics=_optics(finer_export_enabled=False),
    )
    assert export_finer_derivatives(raw) == ()
    assert not (tmp_path / "FINER_IMPORT").exists()


def test_z_derivative_transposes_pages_without_touching_raw(tmp_path):
    raw = tmp_path / "raw-z.tif"
    pixels = np.arange(2 * 9 * 3 * 4, dtype=np.uint16).reshape(2, 9, 3, 4)
    writer = ZStackAsyncWriter()
    try:
        writer.begin_job(SeriesWriteJob(
            "job", "zstack", raw, 2, (3, 4), 561, 20_000, "formal",
            sim9_optics=_optics(mode="TIRF-SIM-2"), z_step_um=0.3,
        ))
        for z in range(2):
            writer.submit_z_layer(z, pixels[z], z * 0.3, z * 0.3, f"layer{z}")
        assert writer.finalize("complete").outcome == "complete"
    finally:
        writer.shutdown()
    before = raw.read_bytes()
    (exported,) = export_finer_derivatives(raw, z_stack=True)
    assert raw.read_bytes() == before
    with tifffile.TiffFile(exported) as saved:
        assert len(saved.pages) == 18
        assert saved.pages[0].tags[65091].value.startswith(b"1-1-9-2-")
        assert saved.pages[0].tags[65000].value.rstrip(b"\0") == b"TIRF-SIM-2"
        np.testing.assert_equal(saved.asarray().reshape(-1, 3, 4), pixels.transpose(1, 0, 2, 3).reshape(-1, 3, 4))



def test_unqualified_wrap_manifest_and_partial_success(tmp_path, monkeypatch):
    from sim_control import finer_tiff

    pixels = np.arange(3 * 9 * 3 * 4, dtype=np.uint16).reshape(27, 3, 4)
    timing = {"acquisition_started_utc": "2026-12-14T09:42:00+00:00",
              "frame_time_source": "unavailable",
              "slm_wrap_qualification": {"source": "unverified_wrap"}}
    grouped = GroupedSim9Tiff("job", tuple(np.split(pixels, 3)), (), {}, 561, 20_000)
    raw = _publish_raw_stack_exclusively(grouped, tmp_path / "grouped.tif", timing=timing, optics=_optics())
    writer = finer_tiff.write_finer_import_pages

    def fail_second(path, *args, **kwargs):
        if "group-002" in path.name:
            raise OSError("disk full")
        return writer(path, *args, **kwargs)

    monkeypatch.setattr(finer_tiff, "write_finer_import_pages", fail_second)
    with pytest.raises(RuntimeError, match=r"group-001.*disk full"):
        export_finer_derivatives(raw)
    folder = raw.parent / "FINER_IMPORT"
    assert len(list(folder.glob("*.tif"))) == 1
    manifest = json.loads(next(folder.glob("*.json")).read_text(encoding="utf8"))
    assert manifest["source_pages_1based_inclusive"] == [[1, 9]]
    assert manifest["slm_wrap_qualification"] == "unverified_wrap"


def test_existing_conflict_never_overwritten(tmp_path):
    raw = _publish_raw_stack_exclusively(
        np.zeros((9, 3, 4), dtype=np.uint16), tmp_path / "raw.tif", optics=_optics(),
    )
    folder = tmp_path / "FINER_IMPORT"
    folder.mkdir()
    target = folder / "raw_FINER.tif"
    target.write_bytes(b"unrelated file")
    with pytest.raises(FileExistsError):
        export_finer_derivatives(raw)
    assert target.read_bytes() == b"unrelated file"


def test_queue_bounded_and_drains_on_close(monkeypatch):
    from threading import Event
    from sim_control import finer_export_queue as mod

    active = Event()
    release = Event()
    calls = []

    def worker(raw, **kwargs):
        calls.append(raw)
        active.set()
        assert release.wait(2)
        return ()

    monkeypatch.setattr(mod, "export_finer_derivatives", worker)
    queue = mod.FinerExportQueue()
    try:
        assert queue.submit("1")
        assert active.wait(2)
        assert queue.submit("2")
        assert queue.submit("3")
        assert not queue.submit("4")
        queue.close()
        assert not queue.submit("5")
    finally:
        queue.close()
        release.set()
        queue._thread.join(3)
    assert not queue._thread.is_alive()
    assert calls == ["1", "2", "3"]


def test_stream_rejects_wrong_shape_or_pages_and_does_not_publish(tmp_path):
    from sim_control.finer_tiff import write_finer_import_pages
    good = np.zeros((3, 4), dtype=np.uint16)
    for index, bad in enumerate(([good] * 8, [good] * 10, [good] * 8 + [np.zeros((3, 4), dtype=np.uint8)])):
        dest = tmp_path / f"bad-{index}.tif"
        with pytest.raises((ValueError, StopIteration)):
            write_finer_import_pages(
                dest, iter(bad), z_count=1, frame_shape=good.shape,
                excitation_nm=561, emission_nm=609, magnification=60,
                numerical_aperture=1.2, pixel_size_xy_um=0.10833,
            )
        assert not dest.exists()
        assert not list(tmp_path.glob(".sim-finer-*.tmp"))



def test_sidecar_failure_rolls_back_own_copy_and_retry_is_safe(tmp_path, monkeypatch):
    from sim_control import finer_export_queue as mod
    raw = _publish_raw_stack_exclusively(
        np.zeros((9, 3, 4), dtype=np.uint16), tmp_path / "raw.tif", optics=_optics(),
    )
    before = raw.read_bytes()
    with monkeypatch.context() as patch:
        def fail_manifest(*_args):
            raise OSError("disk full")
        patch.setattr(mod, "_save_provenance", fail_manifest)
        with pytest.raises(RuntimeError, match="disk full"):
            export_finer_derivatives(raw)
    output = tmp_path / "FINER_IMPORT"
    assert not list(output.iterdir())
    (file,) = export_finer_derivatives(raw)
    assert file.is_file() and file.with_suffix(".source.json").is_file()
    assert raw.read_bytes() == before


def test_invalid_existing_derivative_is_not_reused_or_overwritten(tmp_path):
    raw = _publish_raw_stack_exclusively(
        np.zeros((9, 3, 4), dtype=np.uint16), tmp_path / "raw.tif", optics=_optics(),
    )
    (file,) = export_finer_derivatives(raw)
    manifest = file.with_suffix(".source.json")
    file.write_bytes(b"not a valid tiff")
    # Even a matching manifest fingerprint cannot make a malformed TIFF valid.
    record = json.loads(manifest.read_text(encoding="utf8"))
    record["derivative_size_bytes"] = file.stat().st_size
    record["derivative_mtime_ns"] = file.stat().st_mtime_ns
    manifest.write_text(json.dumps(record), encoding="utf8")
    with pytest.raises(ValueError):
        export_finer_derivatives(raw)
    assert file.read_bytes() == b"not a valid tiff"
