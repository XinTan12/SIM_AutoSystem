"""Verify that resource assembly preserves R11 logic and rejects wrong pixels."""

from __future__ import annotations

import re
import zipfile
from tempfile import TemporaryDirectory
from pathlib import Path

import cv2
import numpy as np
import pytest

from tools import build_radius_repertoires as builder


TEMPLATE = Path(__file__).resolve().parents[1] / "patterns/patterns_mf_f180/2d_1.75.repz11"
PREVIEW_HEADER = b'\n "561_1.75_2d_imm_3dir"\n[HWA \n\n <'
PREVIEW_TRAILER = b" >\n]\n"
THREE_DIRECTIONS_ONE_PHASE = b"(A+,18) (A-,18) (A+,21) (A-,21) (A+,24) (A-,24)"
FIRST_DIRECTION_THREE_PHASES = b"(A+,18) (A+,19) (A+,20) (A-,18) (A-,19) (A-,20)"
NINE_PATTERNS = " ".join(
    f"(A{polarity},{index})" for polarity in "+-" for index in range(18, 27)
).encode()


@pytest.fixture
def tmp_path():
    # Follow the project's workspace-temp policy on restricted Windows hosts.
    with TemporaryDirectory() as directory:
        yield Path(directory)


@pytest.fixture
def reference():
    return builder._template(TEMPLATE)


def _reference_image_name(reference, wavelength, frame):
    return builder._image_name(1.75, wavelength, frame, builder._focal_length(reference))


def _with_preview_group(repertoire, frames):
    before, group, after = repertoire.partition(PREVIEW_HEADER)
    assert group and PREVIEW_HEADER not in after
    existing_frames, trailer, rest = after.partition(PREVIEW_TRAILER)
    assert trailer and existing_frames in (
        THREE_DIRECTIONS_ONE_PHASE, FIRST_DIRECTION_THREE_PHASES, NINE_PATTERNS,
    )
    return before + PREVIEW_HEADER + frames + PREVIEW_TRAILER + rest


def _baseline_archive(path, reference, *, corrupt=False):
    with zipfile.ZipFile(path, "w") as archive:
        for name, payload in reference.items():
            if not name.endswith(".png"):
                continue
            pixels = builder._decode(payload, name)
            if corrupt and name.endswith("_001.png"):
                pixels = pixels.copy()
                pixels[0, 0] = 255 - pixels[0, 0]
            # Different PNG encoding is intentional: geometry compares pixels.
            ok, encoded = cv2.imencode(".png", pixels)
            assert ok
            archive.writestr(name.replace("R1.75L", "D3.5L"), encoded.tobytes())


def test_baseline_accepts_equivalent_pixels_with_different_png_encoding(tmp_path, reference):
    source = tmp_path / "repzpro-baseline.repz11"
    _baseline_archive(source, reference)
    result = builder.verify_baseline(reference, source)
    assert len(result["pixel_sha256"]) == 36


def test_wrong_baseline_blocks_every_output_before_publication(tmp_path, reference):
    source = tmp_path / "wrong-baseline.repz11"
    _baseline_archive(source, reference, corrupt=True)
    output = tmp_path / "patterns"
    with pytest.raises(ValueError, match="baseline pixels differ"):
        builder.build_repertoires(TEMPLATE, [source], source, output, (1.1,))
    assert not output.exists()


def test_missing_new_radius_pixels_are_not_filled_from_reference(tmp_path, reference):
    source = tmp_path / "baseline-only.repz11"
    _baseline_archive(source, reference)
    output = tmp_path / "patterns"
    with pytest.raises(ValueError, match="Missing RepzPro image at radius 1.1"):
        builder.build_repertoires(
            TEMPLATE, [source], source, output, (1.1,),
            focal_length_mm=builder._focal_length(reference),
        )
    assert not output.exists()


@pytest.mark.parametrize("radius", (1.1, 2.2))
@pytest.mark.parametrize(
    "input_frames",
    (THREE_DIRECTIONS_ONE_PHASE, FIRST_DIRECTION_THREE_PHASES, NINE_PATTERNS),
    ids=("three-directions-one-phase", "first-direction-three-phases", "nine-patterns"),
)
def test_assembly_preserves_sequence_and_ro_bytes_and_uses_source_png_bytes(reference, radius, input_frames):
    # This unit test exercises copying, not image generation or geometry acceptance.
    token = str(radius)
    images = {}
    for wavelength in builder.WAVELENGTHS:
        for frame in range(1, 10):
            images[(radius, wavelength, frame)] = (f"source-png-{wavelength}-{frame}".encode(), "fixture")
    template = dict(reference)
    template["2d_1.75.rep"] = _with_preview_group(reference["2d_1.75.rep"], input_frames)
    output = builder._assemble(template, images, radius)
    assert len(output) == 69
    for name, payload in reference.items():
        if name.endswith(".seq11"):
            assert output[name] == payload
    restored = output[f"2d_{token}.rep"].replace(f"_{token}_".encode(), b"_1.75_")
    for wavelength in builder.WAVELENGTHS:
        for frame in range(1, 10):
            restored = restored.replace(
                builder._image_name(radius, wavelength, frame).encode(),
                _reference_image_name(reference, wavelength, frame).encode(),
            )
    assert restored == _with_preview_group(template["2d_1.75.rep"], NINE_PATTERNS)
    assert output[builder._image_name(radius, 488, 8)] == b"source-png-488-8"


def test_copying_reference_pixels_under_new_radius_names_is_rejected(reference):
    images = {
        (1.1, wavelength, frame): (reference[_reference_image_name(reference, wavelength, frame)], "copied-old-image")
        for wavelength in builder.WAVELENGTHS
        for frame in range(1, 10)
    }
    renamed = builder._assemble(reference, images, 1.1)
    with pytest.raises(ValueError, match="Carrier frequency does not match"):
        builder._verify_geometry(reference, renamed, 1.1)


def test_ambiguous_or_unsafe_sources_are_rejected(tmp_path):
    unsafe = tmp_path / "unsafe.repz11"
    with zipfile.ZipFile(unsafe, "w") as archive:
        archive.writestr("../escape.png", b"x")
    with pytest.raises(ValueError, match="Only flat"):
        builder._entries(unsafe)


@pytest.mark.parametrize("focal_length_mm", [0, -180, float("nan"), float("inf")])
def test_invalid_focal_length_is_rejected_before_reading_sources(tmp_path, focal_length_mm):
    with pytest.raises(ValueError, match="finite and positive"):
        builder.build_repertoires(
            TEMPLATE, [], tmp_path / "missing", tmp_path / "out",
            focal_length_mm=focal_length_mm,
        )
    assert not (tmp_path / "out").exists()


def test_mixed_source_focal_lengths_are_rejected_even_when_pixels_match(tmp_path, reference):
    source = tmp_path / "mixed.repz11"
    payload = reference[_reference_image_name(reference, 488, 1)]
    with zipfile.ZipFile(source, "w") as archive:
        for focal in (180, 200):
            archive.writestr(f"D3.5L488Ang94DT50F{focal}M0_001.png", payload)
    with pytest.raises(ValueError, match="Source focal length must be 180"):
        builder._sources([source])


def test_mixed_focal_lengths_across_source_archives_are_rejected(tmp_path, reference):
    sources = []
    for focal in (180, 200):
        source = tmp_path / f"source-{focal}.repz11"
        sources.append(source)
        with zipfile.ZipFile(source, "w") as archive:
            archive.writestr(
                f"D3.5L488Ang94DT50F{focal}M0_001.png",
                reference[_reference_image_name(reference, 488, 1)],
            )
    with pytest.raises(ValueError, match="Source focal length must be 180"):
        builder._sources(sources)


def test_template_rejects_mixed_image_focal_lengths(tmp_path, reference):
    template = tmp_path / "mixed-template.repz11"
    old_name = _reference_image_name(reference, 488, 1)
    different_focal = 200 if builder._focal_length(reference) == 180 else 180
    replacement = builder._image_name(1.75, 488, 1, different_focal)
    with zipfile.ZipFile(template, "w") as archive:
        for name, payload in reference.items():
            archive.writestr(replacement if name == old_name else name, payload)
    with pytest.raises(ValueError, match="Mixed focal lengths"):
        builder._template(template)


def _synthetic_geometry(reference, focal_length_mm):
    """Create binary test gratings with a known focal-length-dependent carrier."""
    entries = {}
    old_focal = builder._focal_length(reference)
    for name, payload in reference.items():
        renamed = name.replace(f"F{old_focal:g}M0", f"F{focal_length_mm:g}M0")
        if name.endswith(".rep"):
            payload = payload.replace(f"F{old_focal:g}M0".encode(), f"F{focal_length_mm:g}M0".encode())
        entries[renamed] = payload
    y, x = np.indices((1536, 2048), dtype=np.float32)
    for wavelength in builder.WAVELENGTHS:
        for direction, angle in enumerate(np.radians((4.0, 64.0, 124.0))):
            carrier = 0.09 * 200 / focal_length_mm
            argument = 2 * np.pi * carrier * (x * np.cos(angle) + y * np.sin(angle))
            for phase in range(3):
                pixels = ((np.cos(argument + phase * 2 * np.pi / 3) >= 0) * 255).astype(np.uint8)
                ok, encoded = cv2.imencode(".png", pixels)
                assert ok
                name = builder._image_name(1.75, wavelength, 3 * direction + phase + 1, focal_length_mm)
                entries[name] = encoded.tobytes()
    return entries


def test_geometry_uses_focal_length_ratio_and_accepts_rebuilt_reference_radius(reference):
    old = _synthetic_geometry(reference, 200)
    rebuilt = _synthetic_geometry(reference, 180)
    metrics = builder._verify_geometry(old, rebuilt, 1.75)
    assert len(metrics) == 12
    assert len(builder._verify_geometry(rebuilt, rebuilt, 1.75)) == 12
    copied = {
        name.replace("F200M0", "F180M0"): payload.replace(b"F200M0", b"F180M0")
        if name.endswith(".rep") else payload
        for name, payload in old.items()
    }
    with pytest.raises(ValueError, match="Carrier frequency does not match"):
        builder._verify_geometry(old, copied, 1.75)


def _publication_fixture_source(path, reference, radii):
    # Publication tests isolate filesystem behavior; these copied pixels are
    # never accepted by the production geometry gate.
    with zipfile.ZipFile(path, "w") as archive:
        for radius in radii:
            for name, payload in reference.items():
                if name.endswith(".png"):
                    focal = builder._focal_length(reference)
                    source_name = name.replace("R1.75L", f"D{2 * radius:g}L").replace(
                        f"F{focal:g}M0", "F180M0",
                    )
                    archive.writestr(source_name, payload)


@pytest.mark.parametrize("radius", [1.1, 1.75, 2.0])
def test_publication_is_idempotent_and_keeps_archive_and_folder_equal(tmp_path, reference, monkeypatch, radius):
    baseline = tmp_path / "baseline.repz11"
    _baseline_archive(baseline, reference)
    source = tmp_path / "copy-only-filesystem-fixture.repz11"
    _publication_fixture_source(source, reference, (radius,))
    monkeypatch.setattr(builder, "_verify_geometry", lambda *_args: [])
    output = tmp_path / "patterns"
    first = builder.build_repertoires(TEMPLATE, [source], baseline, output, (radius,))
    stem = f"2d_{radius}"
    archive = output / f"{stem}.repz11"
    original_archive_bytes = archive.read_bytes()
    second = builder.build_repertoires(TEMPLATE, [source], baseline, output, (radius,))
    assert archive.read_bytes() == original_archive_bytes
    assert builder._entries(archive) == builder._entries(output / stem)
    assert first == second
    assert (output / "2d_1.75.repz11").exists() == (radius == 1.75)
    assert first["focal_length_mm"] == 180
    assert all("F180" in name for name in builder._entries(archive) if name.endswith(".png"))
    independent_output = tmp_path / "repeat"
    builder.build_repertoires(TEMPLATE, [source], baseline, independent_output, (radius,))
    assert (independent_output / archive.name).read_bytes() == original_archive_bytes


def test_conflicting_later_destination_blocks_all_new_publication(tmp_path, reference, monkeypatch):
    baseline = tmp_path / "baseline.repz11"
    _baseline_archive(baseline, reference)
    source = tmp_path / "copy-only-filesystem-fixture.repz11"
    _publication_fixture_source(source, reference, (1.1, 1.2))
    monkeypatch.setattr(builder, "_verify_geometry", lambda *_args: [])
    output = tmp_path / "patterns"
    output.mkdir()
    protected = output / "2d_1.2.repz11"
    with zipfile.ZipFile(protected, "w") as archive:
        archive.writestr("sentinel.txt", b"keep")
    protected_bytes = protected.read_bytes()
    with pytest.raises(FileExistsError, match="Refusing to overwrite"):
        builder.build_repertoires(TEMPLATE, [source], baseline, output, (1.1, 1.2))
    assert protected.read_bytes() == protected_bytes
    assert not (output / "2d_1.1").exists()
    assert not (output / "2d_1.1.repz11").exists()


@pytest.mark.parametrize("radii", [(1.1, 1.1), (2.1,), ()])
def test_unsupported_or_duplicate_radii_are_rejected(tmp_path, radii):
    with pytest.raises(ValueError, match="distinct supported radii"):
        builder.build_repertoires(TEMPLATE, [], tmp_path / "absent", tmp_path / "out", radii)


def test_decode_rejects_nonbinary_or_wrong_size_patterns():
    ok, encoded = cv2.imencode(".png", np.zeros((16, 16), np.uint8))
    assert ok
    with pytest.raises(ValueError, match="2048x1536"):
        builder._decode(encoded.tobytes(), "wrong-size")


def test_561_preview_bounds_dose_difference_for_any_laser_interval(reference):
    repertoire = reference["2d_1.75.rep"]
    frame_group = repertoire.split(PREVIEW_HEADER, 1)[1].split(PREVIEW_TRAILER, 1)[0]
    frames = re.findall(rb"\((A[+-]),(\d+)\)", frame_group)
    timings = {}
    for alias, name in re.findall(rb'(?m)^(A[+-]) "([^"\r\n]+\.seq11)"$', repertoire):
        payload = reference[name.decode()]
        start, end, duration = (
            float(re.search(field + rb"\x00([\d.]+)\x00", payload)[1])
            for field in (b"illumStart", b"illumEnd", b"totalDuration")
        )
        assert 0 <= start < end <= duration
        assert end - start == pytest.approx(500, abs=0.1)
        timings[alias] = (duration, end - start)

    cumulative_us = 0.0
    positive_starts = {}
    pulses = np.zeros((len(frames), 9))
    for row, (alias, image) in enumerate(frames):
        duration, window = timings[alias]
        if alias == b"A+":
            positive_starts[image] = cumulative_us
        else:
            assert cumulative_us + duration - positive_starts[image] < 50_000
        pulses[row, int(image) - 18] = window
        cumulative_us += duration
    assert cumulative_us == pytest.approx(14_592.006)

    # Between pulse edges the nominal cumulative dose changes linearly or stays flat.
    prefix = np.vstack((np.zeros(9), np.cumsum(pulses, axis=0)))
    assert prefix[-1] == pytest.approx(np.full(9, sum(window for _, window in timings.values())))
    pairwise_prefix = prefix[:, :, None] - prefix[:, None, :]
    assert np.ptp(pairwise_prefix, axis=0).max() == pytest.approx(pulses.max())


@pytest.mark.parametrize("radius", builder.RADII)
def test_published_radius_package_preserves_logic_and_contains_new_geometry(radius, reference):
    token = str(float(radius))
    stem = f"2d_{token}"
    package = TEMPLATE.parent / f"{stem}.repz11"
    folder = TEMPLATE.parent / stem
    assert package.is_file(), f"Requested radius resource has not been generated: {package}"
    assert folder.is_dir(), f"Requested extracted resource folder is missing: {folder}"
    entries = builder._entries(package)
    if radius != 1.75:
        assert entries == builder._entries(folder)
    assert len(entries) == 69
    builder._validate_structure(entries, radius)
    restored = entries[f"{stem}.rep"].replace(f"_{token}_".encode(), b"_1.75_").replace(f"R{token}L".encode(), b"R1.75L")
    assert restored == _with_preview_group(reference["2d_1.75.rep"], NINE_PATTERNS)
    assert {name: payload for name, payload in entries.items() if name.endswith(".seq11")} == {
        name: payload for name, payload in reference.items() if name.endswith(".seq11")
    }
    assert len(builder._verify_geometry(reference, entries, radius)) == 12
