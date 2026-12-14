"""Assemble radius-specific R11 repertoires from images exported by RepzPro.

This tool does not synthesize or resample patterns. RepzPro takes the opposing
hole diameter, while the final repertoire names encode the mask radius in mm.
The reference repertoire supplies all sequence bytes and Running Order logic.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import uuid
import zipfile
from pathlib import Path

import cv2
import numpy as np


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_RADII = (1.1, 1.2, 1.3, 1.4, 1.5, 1.6, 1.7, 1.8)
RADII = tuple(sorted((*DEFAULT_RADII, 1.75, 2.0, 2.2, 2.4, 2.6, 2.7)))
DEFAULT_FOCAL_LENGTH_MM = 180.0
WAVELENGTHS = (405, 488, 561, 647)
SOURCE_IMAGE_RE = re.compile(
    r"^D(?P<diameter>\d+(?:\.\d+)?)L(?P<wavelength>405|488|561|647)"
    r"Ang94DT50F(?P<focal>\d+(?:\.\d+)?)M0_(?P<frame>00[1-9])\.png$"
)
IMAGE_RE = re.compile(
    r"^R(?P<radius>\d+(?:\.\d+)?)L(?P<wavelength>405|488|561|647)"
    r"Ang94DT50F(?P<focal>\d+(?:\.\d+)?)M0_(?P<frame>00[1-9])\.png$"
)


def _token(radius: float) -> str:
    return str(float(radius))


def _entries(path: Path) -> dict[str, bytes]:
    if path.is_dir():
        result = {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob("*") if p.is_file()}
    else:
        with zipfile.ZipFile(path) as archive:
            names = archive.namelist()
            if len(names) != len(set(names)):
                raise ValueError(f"Duplicate archive members: {path}")
            result = {name: archive.read(name) for name in names if not name.endswith("/")}
    if any("/" in name or "\\" in name or ":" in name or name in (".", "..") for name in result):
        raise ValueError(f"Only flat repertoire members are accepted: {path}")
    if len({name.casefold() for name in result}) != len(result):
        raise ValueError(f"Case-colliding repertoire members: {path}")
    return result


def _focal_token(focal_length_mm: float) -> str:
    if not math.isfinite(focal_length_mm) or focal_length_mm <= 0:
        raise ValueError("Focal length must be finite and positive.")
    return f"{focal_length_mm:g}"


def _image_name(
    radius: float, wavelength: int, frame: int,
    focal_length_mm: float = DEFAULT_FOCAL_LENGTH_MM,
) -> str:
    return f"R{_token(radius)}L{wavelength}Ang94DT50F{_focal_token(focal_length_mm)}M0_{frame:03d}.png"


def _focal_length(entries: dict[str, bytes]) -> float:
    images = [name for name in entries if name.endswith(".png")]
    matches = [IMAGE_RE.fullmatch(name) for name in images]
    if not matches or any(match is None for match in matches):
        raise ValueError("Pattern image names must identify radius, wavelength and focal length.")
    focal_lengths = {float(match["focal"]) for match in matches}
    if len(focal_lengths) != 1:
        raise ValueError("Mixed focal lengths in repertoire images.")
    focal_length_mm = focal_lengths.pop()
    _focal_token(focal_length_mm)
    return focal_length_mm


def _decode(payload: bytes, label: str) -> np.ndarray:
    pixels = cv2.imdecode(np.frombuffer(payload, dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
    if pixels is None or pixels.shape != (1536, 2048):
        raise ValueError(f"Expected a 2048x1536 PNG: {label}")
    if not np.all((pixels == 0) | (pixels == 255)):
        raise ValueError(f"Non-binary pattern: {label}")
    occupancy = float(np.count_nonzero(pixels)) / pixels.size
    if not 0.45 <= occupancy <= 0.55:
        raise ValueError(f"Expected approximately 50% duty: {label}, got {occupancy:g}")
    return pixels


def _template(path: Path) -> dict[str, bytes]:
    entries = _entries(path)
    focal_length_mm = _focal_length(entries)
    expected_images = {_image_name(1.75, wavelength, frame, focal_length_mm) for wavelength in WAVELENGTHS for frame in range(1, 10)}
    if len(entries) != 69 or {name for name in entries if name.endswith(".png")} != expected_images:
        raise ValueError("Template must contain exactly 36 reference images and 69 members.")
    if len([name for name in entries if name.endswith(".seq11")]) != 32:
        raise ValueError("Template must retain all 32 sequence files.")
    _validate_structure(entries, 1.75)
    return entries


def _validate_structure(entries: dict[str, bytes], radius: float) -> None:
    focal_length_mm = _focal_length(entries)
    rep_name = f"2d_{_token(radius)}.rep"
    if rep_name not in entries:
        raise ValueError(f"Missing repertoire text: {rep_name}")
    rep = entries[rep_name].decode("utf-8")
    names = re.findall(r'"([^"\r\n]+)"\s*\[HWA', rep)
    prefix = re.compile(rf"^\d+_{re.escape(_token(radius))}_2d_")
    if len(names) != len(set(names)) or len(names) != 80 or not all(prefix.match(name) for name in names):
        raise ValueError("Expected 80 distinct Running Orders with the requested radius.")
    image_refs = re.findall(r'^1 "([^"\r\n]+\.png)"\r?$', rep, re.MULTILINE)
    expected_images = {_image_name(radius, wavelength, frame, focal_length_mm) for wavelength in WAVELENGTHS for frame in range(1, 10)}
    if len(image_refs) != 36 or set(image_refs) != expected_images or {name for name in entries if name.endswith(".png")} != expected_images:
        raise ValueError("Image references are missing, duplicated or out of order set.")
    sequence_refs = re.findall(r'"([^"\r\n]+\.seq11)"', rep)
    if len(sequence_refs) != 12 or not set(sequence_refs) <= entries.keys():
        raise ValueError("Sequence references do not resolve to the original 12 aliases.")


def _sources(
    paths: list[Path], focal_length_mm: float = DEFAULT_FOCAL_LENGTH_MM,
) -> dict[tuple[float, int, int], tuple[bytes, str]]:
    _focal_token(focal_length_mm)
    images: dict[tuple[float, int, int], tuple[bytes, str]] = {}
    for path in paths:
        for name, payload in _entries(path).items():
            match = SOURCE_IMAGE_RE.fullmatch(name)
            if not match:
                continue
            if float(match["focal"]) != focal_length_mm:
                raise ValueError(f"Source focal length must be {focal_length_mm:g} mm: {path}::{name}")
            radius = float(match["diameter"]) / 2.0
            key = (round(radius, 8), int(match["wavelength"]), int(match["frame"]))
            origin = f"{path.resolve()}::{name}"
            if key in images:
                previous, previous_origin = images[key]
                if payload != previous and not np.array_equal(_decode(payload, origin), _decode(previous, previous_origin)):
                    raise ValueError(f"Conflicting source images: {previous_origin} and {origin}")
            else:
                images[key] = payload, origin
    return images


def _source(images: dict, radius: float, wavelength: int, frame: int) -> tuple[bytes, str]:
    key = (round(radius, 8), wavelength, frame)
    if key not in images:
        raise ValueError(f"Missing RepzPro image at radius {radius:g}, wavelength {wavelength}, frame {frame}.")
    return images[key]


def _signature(group: list[np.ndarray]) -> tuple[np.ndarray, np.ndarray]:
    # A central crop keeps spectral verification bounded without resampling.
    crops = np.stack([image[256:1280, 512:1536].astype(np.float32) for image in group])
    spectra = np.fft.rfft2(crops, axes=(-2, -1))
    fy = np.fft.fftfreq(1024)[:, None]
    fx = np.fft.rfftfreq(1024)[None, :]
    radial = np.sqrt(fx * fx + fy * fy)
    magnitude = np.abs(spectra[0])
    magnitude[(radial < 0.03) | (radial > 0.4)] = 0
    iy, ix = np.unravel_index(np.argmax(magnitude), magnitude.shape)
    if magnitude[iy, ix] == 0:
        raise ValueError("No structured-light carrier found.")
    vector = np.array([float(fx[0, ix]), float(fy[iy, 0])])
    coefficients = spectra[:, iy, ix]
    phase = np.angle(coefficients * np.conj(coefficients[0]))
    return vector, phase


def verify_baseline(template: dict[str, bytes], baseline_source: Path) -> dict:
    focal_length_mm = _focal_length(template)
    images = _sources([baseline_source], focal_length_mm)
    hashes = {}
    for wavelength in WAVELENGTHS:
        for frame in range(1, 10):
            name = _image_name(1.75, wavelength, frame, focal_length_mm)
            reference = _decode(template[name], name)
            payload, origin = _source(images, 1.75, wavelength, frame)
            actual = _decode(payload, origin)
            if not np.array_equal(actual, reference):
                raise ValueError(f"RepzPro baseline pixels differ from the 1.75 mm template: {name}")
            hashes[name] = hashlib.sha256(actual.tobytes()).hexdigest()
    return {"source": str(baseline_source.resolve()), "focal_length_mm": focal_length_mm, "pixel_sha256": hashes}


def _balance_561_preview(rep: bytes, radius: float) -> bytes:
    order_name = f"561_{_token(radius)}_2d_imm_3dir"
    original_group = b"<(A+,18) (A-,18) (A+,21) (A-,21) (A+,24) (A-,24) >"
    first_direction_group = b"<(A+,18) (A+,19) (A+,20) (A-,18) (A-,19) (A-,20) >"
    # Keep both polarities in one frame group so every image is DC-balanced at group exit.
    frames = " ".join(f"(A{sign},{image})" for sign in ("+", "-") for image in range(18, 27))
    nine_phase_group = f"<{frames} >".encode()
    target = (
        rb'(?m)^[ \t]*"' + re.escape(order_name.encode())
        + rb'"\s*\[HWA\s*(<[^>\r\n]+>)(?=\s*\])'
    )
    matches = list(re.finditer(target, rep))
    if len(matches) != 1 or matches[0][1] not in (original_group, first_direction_group, nine_phase_group):
        raise ValueError(f"Unexpected frame group for {order_name}.")
    start, end = matches[0].span(1)
    return rep[:start] + nine_phase_group + rep[end:]


def _assemble(
    template: dict[str, bytes], images: dict, radius: float,
    focal_length_mm: float = DEFAULT_FOCAL_LENGTH_MM,
) -> dict[str, bytes]:
    entries = {}
    token = _token(radius)
    image_renames = {}
    for name, payload in template.items():
        if name.endswith(".png"):
            match = IMAGE_RE.fullmatch(name)
            assert match is not None
            payload, _origin = _source(images, radius, int(match["wavelength"]), int(match["frame"]))
            new_name = _image_name(radius, int(match["wavelength"]), int(match["frame"]), focal_length_mm)
            image_renames[name] = new_name
            name = new_name
        elif name.endswith(".rep"):
            payload = payload.replace(b"_1.75_", f"_{token}_".encode())
            name = f"2d_{token}.rep"
        entries[name] = payload
    rep_name = f"2d_{token}.rep"
    for old_name, new_name in image_renames.items():
        entries[rep_name] = entries[rep_name].replace(old_name.encode(), new_name.encode())
    _validate_structure(entries, radius)
    restored = entries[rep_name].replace(f"_{token}_".encode(), b"_1.75_")
    for old_name, new_name in image_renames.items():
        restored = restored.replace(new_name.encode(), old_name.encode())
    if restored != template["2d_1.75.rep"]:
        raise ValueError("Running Order logic changed while assigning radius names.")
    entries[rep_name] = _balance_561_preview(entries[rep_name], radius)
    return entries


def _verify_geometry(template: dict[str, bytes], entries: dict[str, bytes], radius: float) -> list[dict]:
    template_focal_length_mm = _focal_length(template)
    focal_length_mm = _focal_length(entries)
    scale = (radius / 1.75) * (template_focal_length_mm / focal_length_mm)
    metrics = []
    for wavelength in WAVELENGTHS:
        for direction in range(3):
            frames = range(3 * direction + 1, 3 * direction + 4)
            reference = [_decode(template[_image_name(1.75, wavelength, frame, template_focal_length_mm)], "template") for frame in frames]
            generated = [_decode(entries[_image_name(radius, wavelength, frame, focal_length_mm)], "generated") for frame in frames]
            ref_vector, ref_phases = _signature(reference)
            vector, phases = _signature(generated)
            expected = ref_vector * scale
            if np.linalg.norm(vector - expected) > 2.5 / 1024:
                raise ValueError(f"Carrier frequency does not match radius {radius:g}, {wavelength} nm, direction {direction}.")
            angle = math.degrees(math.acos(float(np.clip(np.dot(vector, ref_vector) / (np.linalg.norm(vector) * np.linalg.norm(ref_vector)), -1, 1))))
            if angle > 1.5:
                raise ValueError(f"Pattern direction changed at radius {radius:g}, {wavelength} nm, direction {direction}.")
            phase_error = np.angle(np.exp(1j * (phases - ref_phases)))
            if np.max(np.abs(phase_error)) > math.radians(4):
                raise ValueError(f"Pattern phase order changed at radius {radius:g}, {wavelength} nm, direction {direction}.")
            if not math.isclose(scale, 1.0) and all(np.array_equal(left, right) for left, right in zip(reference, generated)):
                raise ValueError("Changed-geometry images are copies of the reference pixels.")
            metrics.append({"wavelength_nm": wavelength, "direction": direction, "carrier_cycles_per_pixel": vector.tolist(), "phases_deg": np.degrees(phases).tolist()})
    return metrics


def build_repertoires(
    template: Path,
    sources: list[Path],
    baseline_source: Path,
    output_dir: Path,
    radii: tuple[float, ...] = DEFAULT_RADII,
    report_path: Path | None = None,
    generator_version: str = "1.22",
    focal_length_mm: float = DEFAULT_FOCAL_LENGTH_MM,
) -> dict:
    """Validate all requested resources before publishing any final files.

    Existing identical outputs are accepted; any different output is protected.
    RepzPro source images are copied verbatim, retaining their PNG encoding.
    """
    if not radii or len(set(radii)) != len(radii) or any(radius not in RADII for radius in radii):
        raise ValueError(f"Choose distinct supported radii from {RADII}.")
    _focal_token(focal_length_mm)
    reference = _template(template)
    baseline = verify_baseline(reference, baseline_source)
    source_images = _sources(sources, focal_length_mm)
    prepared = {}
    report = {"generator": "RepzPro", "generator_version": generator_version, "focal_length_mm": focal_length_mm, "template_focal_length_mm": _focal_length(reference), "image_processing": "Source PNG bytes copied verbatim; no synthesis or resampling", "template": str(template.resolve()), "template_sha256": hashlib.sha256(template.read_bytes()).hexdigest(), "baseline": baseline, "radii": {}}
    for radius in radii:
        entries = _assemble(reference, source_images, radius, focal_length_mm)
        geometry = _verify_geometry(reference, entries, radius)
        prepared[radius] = entries
        report["radii"][_token(radius)] = {"files": len(entries), "running_orders": 80, "geometry": geometry, "images": {name: {"sha256": hashlib.sha256(payload).hexdigest(), "source": _source(source_images, radius, int(re.search(r"L(\d+)Ang", name)[1]), int(re.search(r"_(\d+)\.png$", name)[1]))[1]} for name, payload in entries.items() if name.endswith(".png")}}
    # Check every destination before staging or publishing any radius.
    for radius, entries in prepared.items():
        stem = f"2d_{_token(radius)}"
        for destination in (output_dir / stem, output_dir / f"{stem}.repz11"):
            if destination.exists() and _entries(destination) != entries:
                raise FileExistsError(f"Refusing to overwrite different resources: {destination}")
    staging = output_dir.parent / ".local" / "radius_build_staging" / uuid.uuid4().hex
    staging.mkdir(parents=True)
    for radius, entries in prepared.items():
        stem = f"2d_{_token(radius)}"
        folder = staging / stem
        folder.mkdir()
        for name, payload in entries.items():
            (folder / name).write_bytes(payload)
        archive_path = staging / f"{stem}.repz11"
        with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, payload in entries.items():
                member = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                member.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(member, payload)
        if _entries(folder) != entries or _entries(archive_path) != entries:
            raise ValueError(f"Staged resource verification failed: {stem}")
    output_dir.mkdir(parents=True, exist_ok=True)
    for radius in radii:
        stem = f"2d_{_token(radius)}"
        for name in (stem, f"{stem}.repz11"):
            destination = output_dir / name
            if not destination.exists():
                # Windows rename fails if a concurrent writer creates the target.
                (staging / name).rename(destination)
    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", type=Path, default=ROOT / "patterns/patterns_mf_f180/2d_1.75.repz11")
    parser.add_argument("--source", type=Path, action="append", required=True, help="RepzPro source archive or folder; repeat for multiple sources")
    parser.add_argument("--baseline-source", type=Path, required=True, help="RepzPro D3.5 baseline matching the template focal length and pixels")
    parser.add_argument("--output-dir", type=Path, help="Default: system-specific patterns directory for 180 or 200 mm")
    parser.add_argument("--radii", type=float, nargs="+", default=list(DEFAULT_RADII))
    parser.add_argument("--report", type=Path)
    parser.add_argument("--generator-version", default="1.22", help="Version shown by the RepzPro application used for these sources")
    parser.add_argument("--focal-length-mm", type=float, default=DEFAULT_FOCAL_LENGTH_MM, help="Target focal length encoded in the source images (default: 180)")
    args = parser.parse_args()
    output_dir = args.output_dir
    if output_dir is None:
        directory = {180.0: "patterns_mf_f180", 200.0: "patterns_flm_f200"}.get(args.focal_length_mm)
        if directory is None:
            parser.error("--output-dir is required for focal lengths other than 180 or 200 mm")
        output_dir = ROOT / "patterns" / directory
    result = build_repertoires(args.template, args.source, args.baseline_source, output_dir, tuple(args.radii), args.report, args.generator_version, args.focal_length_mm)
    print(f"Validated and published {len(result['radii'])} radius repertoires.")


if __name__ == "__main__":
    main()
