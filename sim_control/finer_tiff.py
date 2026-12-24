"""Write FINER 1.3.9a 2D-SIM TIFF stacks.

The legacy plain import still needs objective confirmation. A separately
qualified raw recipe can preserve all acquisition metadata in ImageJ Info.
The caller decides which profile has passed qualification; time groups must
never be passed as Z planes (Fiji T represents the nine pattern steps).
"""

from __future__ import annotations

import os
from fractions import Fraction
from math import isclose, isfinite
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import tifffile


FINER_IMPORT_FRAMES = 9

# Imaging-mode labels this project writes into TIFF tag 65000. FINER 1.3.9a
# ships one default stripe position per label (Defaults/*_PriorParameters.cfg).
# Judging by our trials it only looks for the stripes around that position, so
# the label has to suit the illumination NA. The defaults scale with
# magnification; on a 60x objective they equal NA 0.60 (2D-SIM-1),
# 0.67 (2D-SIM-3) and 0.87 (TIRF-SIM-2).
FINER_IMAGING_MODES = ("2D-SIM-1", "2D-SIM-3", "TIRF-SIM-2")
DEFAULT_FINER_IMAGING_MODE = "2D-SIM-3"


def finer_imaging_mode(
    illumination_na: float | None, *, excitation_nm: int, magnification: float, numerical_aperture: float,
) -> tuple[str, bool]:
    """Return the label for an illumination NA, and whether FINER was tested there.

    Ten FINER trials (561 nm, 60x/NA 1.2, December 2026) found the right stripes
    when the real NA was between 0.08 below and 0.12 above the label's default,
    and wrong ones from 0.15 above or 0.24 below. The limits lie between the
    mask radii 1.3/1.4 mm and 1.75/1.8 mm. Above about NA 1.0 (60x) no label is
    close enough, so FINER will probably still fail. An unknown NA keeps the
    label that used to be written for every file.
    """
    if illumination_na is None:
        return DEFAULT_FINER_IMAGING_MODE, False
    na_at_60x = illumination_na * 60 / magnification
    if na_at_60x < 0.61:
        mode = "2D-SIM-1"
    elif na_at_60x < 0.80:
        mode = "2D-SIM-3"
    else:
        mode = "TIRF-SIM-2"
    tested = (excitation_nm, magnification, numerical_aperture) == (561, 60, 1.2) and any(
        isclose(illumination_na, na, abs_tol=1e-6) for na in (0.63, 0.7875, 0.99)
    )
    return mode, tested


def _text_tag(code: int, value: str, length: int = 40):
    encoded = value.encode("ascii")
    if len(encoded) >= length:
        raise ValueError(f"Value too long for TIFF tag {code}")
    # TIFF type 7 (UNDEFINED), the type used by the validated import copy.
    return code, 7, length, encoded.ljust(length, b"\0"), True


def _imaging_mode_tag(imaging_mode: str):
    if imaging_mode not in FINER_IMAGING_MODES:
        raise ValueError(f"Unsupported FINER imaging mode: {imaging_mode!r}")
    return _text_tag(65000, imaging_mode)


def _positive_integer(value: int, field: str) -> int:
    if isinstance(value, (bool, np.bool_)) or not isfinite(value) or int(value) != value or value <= 0:
        raise ValueError(f"Expected a positive integer for {field}")
    return int(value)


def write_finer_import(
    path: str | Path,
    planes_zp: np.ndarray,
    *,
    excitation_nm: int,
    emission_nm: int,
    magnification: int,
    numerical_aperture: float,
    pixel_size_xy_um: float,
    z_step_um: float | None = None,
    qualified_compat: bool = False,
    acquisition_info: str | None = None,
    page_datetimes=None,
    imaging_mode: str = DEFAULT_FINER_IMAGING_MODE,
) -> None:
    """Write a fully staged, exclusive FINER import copy.

    Input is one complete pattern group (P,Y,X) or an acquired stack with
    (Z,P,Y,X). Pages are streamed phase-major, with Z changing fastest.
    No registration, correction or dtype conversion is performed. Keep actual
    timing and positions with the original acquisition. The caller must not
    supply repeated time groups in place of Z, or widefield in place of SIM.
    """
    stack = np.asarray(planes_zp)
    if stack.ndim == 3:
        stack = stack[np.newaxis]
    if (
        stack.ndim != 4
        or stack.shape[1] != FINER_IMPORT_FRAMES
        or any(length <= 0 for length in stack.shape)
        or stack.dtype.kind != "u"
        or stack.dtype.itemsize != 2
    ):
        raise ValueError("Expected complete uint16 SIM cycles (Z,9,Y,X) or (9,Y,X)")

    z_count, n_phase, height, width = stack.shape
    pages = (stack[z, phase] for phase in range(n_phase) for z in range(z_count))
    write_finer_import_pages(
        path, pages, z_count=z_count, frame_shape=(height, width),
        excitation_nm=excitation_nm, emission_nm=emission_nm, magnification=magnification,
        numerical_aperture=numerical_aperture, pixel_size_xy_um=pixel_size_xy_um, z_step_um=z_step_um,
        qualified_compat=qualified_compat, acquisition_info=acquisition_info,
        page_datetimes=page_datetimes, imaging_mode=imaging_mode,
    )


def write_finer_import_pages(
    path: str | Path,
    pages_phase_major,
    *,
    z_count: int,
    frame_shape: tuple[int, int],
    excitation_nm: int,
    emission_nm: int,
    magnification: int,
    numerical_aperture: float,
    pixel_size_xy_um: float,
    z_step_um: float | None = None,
    qualified_compat: bool = False,
    acquisition_info: str | None = None,
    page_datetimes=None,
    imaging_mode: str = DEFAULT_FINER_IMAGING_MODE,
) -> None:
    """Exclusively publish either a qualified or legacy FINER import copy.

    The caller must only set qualified_compat for the independently verified
    FINER-compatible optical/data profile. Without qualification, the legacy
    conservative importer still needs an objective confirmation dialog.
    """
    if qualified_compat:
        target = Path(path)
        with NamedTemporaryFile(
            mode="w+b", dir=target.parent, prefix=".sim-finer-", suffix=".tmp", delete=False,
        ) as stage:
            stage_path = Path(stage.name)
            try:
                write_finer_compatible_stage(
                    stage, pages_phase_major, z_count=z_count, frame_shape=frame_shape,
                    excitation_nm=excitation_nm, emission_nm=emission_nm,
                    magnification=magnification, numerical_aperture=numerical_aperture,
                    pixel_size_xy_um=pixel_size_xy_um, z_step_um=z_step_um,
                    acquisition_info=acquisition_info, page_datetimes=page_datetimes,
                    imaging_mode=imaging_mode,
                )
                stage.close()
                if os.name == "nt":
                    stage_path.rename(target)
                else:
                    os.link(stage_path, target)
            finally:
                stage.close()
                stage_path.unlink(missing_ok=True)
        return
    if acquisition_info is not None or page_datetimes is not None:
        raise ValueError("Embedded acquisition metadata requires the qualified compatible recipe")
    if z_count < 1 or len(frame_shape) != 2 or any(d < 1 for d in frame_shape):
        raise ValueError("Invalid SIM dimensions")
    ex = _positive_integer(excitation_nm, "excitation_nm")
    em = _positive_integer(emission_nm, "emission_nm")
    mag = _positive_integer(magnification, "magnification")
    if isinstance(numerical_aperture, (bool, np.bool_)) or not isfinite(numerical_aperture) or numerical_aperture <= 0:
        raise ValueError("Expected a positive numerical aperture")
    if isinstance(pixel_size_xy_um, (bool, np.bool_)) or not isfinite(pixel_size_xy_um) or pixel_size_xy_um <= 0:
        raise ValueError("Expected a calibrated, positive XY pixel size (µm)")
    if z_step_um is not None and (
        isinstance(z_step_um, (bool, np.bool_)) or not isfinite(z_step_um) or z_step_um <= 0
    ):
        raise ValueError("Expected a positive regular Z step (µm), or None")

    n_phase = FINER_IMPORT_FRAMES
    height, width = frame_shape
    lines = [
        "ImageJ=1.52n", f"images={z_count * n_phase}", "channels=1",
        f"slices={z_count}", f"frames={n_phase}", "hyperstack=true",
        "mode=grayscale", "unit=micron", "loop=false",
    ]
    if z_count > 1 and z_step_um is not None:
        lines.extend(("zUnit=micron", f"spacing={z_step_um:.12g}"))
    # Basic importer selector, not a vendor encoding or a native-save marker.
    lines.append("info=0")
    tags = [
        _imaging_mode_tag(imaging_mode),
        _text_tag(65005, str(ex)),
        _text_tag(65037, str(mag)),
        _text_tag(65052, f"{em}/-1"),
        _text_tag(65091, f"1-1-{n_phase}-{z_count}-1-1"),
        _text_tag(65104, str(ex)),
        _text_tag(65105, str(em)),
        _text_tag(65108, f"{numerical_aperture:.12g}"),
        _text_tag(65142, str(ex), 280),
        _text_tag(65145, f"{em}/-1", 280),
    ]
    # TIFF RATIONAL stores two unsigned 32-bit integers. Bounding only
    # the denominator can still overflow for typical microscope resolutions,
    # e.g. 108.333 nm/pixel evaluates to ~92,308 pixels/cm.
    max_uint32 = (1 << 32) - 1
    value_px_per_cm = 10000 / pixel_size_xy_um
    if not (1 / max_uint32 <= value_px_per_cm <= max_uint32):
        raise ValueError("XY pixel size is outside the TIFF resolution range")
    max_denominator = min(1_000_000, max_uint32, int(max_uint32 / value_px_per_cm))
    resolution = Fraction(value_px_per_cm).limit_denominator(max_denominator)
    if not resolution and value_px_per_cm >= 1 / max_uint32:
        # Very coarse, but still representable; allow the full uint32
        # denominator when the ordinary precision limit rounds to zero.
        resolution = Fraction(value_px_per_cm).limit_denominator(max_uint32)
    if not (1 <= resolution.numerator <= max_uint32 and 1 <= resolution.denominator <= max_uint32):
        raise ValueError("XY pixel size is outside the TIFF resolution range")
    px_per_cm = (resolution.numerator, resolution.denominator)

    def checked_pages():
        count = 0
        for page in pages_phase_major:
            if page.shape != frame_shape or page.dtype != np.dtype("uint16"):
                raise ValueError("SIM pages must match the uint16 XY shape")
            count += 1
            if count > z_count * n_phase:
                raise ValueError("Too many SIM pages")
            yield page
        if count != z_count * n_phase:
            raise ValueError("Incomplete SIM page sequence")

    checked = checked_pages()

    target = Path(path)
    with NamedTemporaryFile(
        mode="w+b", dir=target.parent, prefix=".sim-finer-", suffix=".tmp", delete=False,
    ) as stage:
        stage_path = Path(stage.name)
        try:
            tifffile.imwrite(
                stage,
                checked,
                shape=(z_count * n_phase, height, width),
                dtype=np.uint16,
                photometric="minisblack",
                description="\n".join(lines) + "\n",
                metadata=None,
                extratags=tags,
                bigtiff=True,
                resolution=(px_per_cm, px_per_cm),
                resolutionunit="CENTIMETER",
                software=False,
            )
            # Some tifffile versions may consume exactly the provided shape.
            # Force exhaustion/length validation before publishing.
            if next(checked, None) is not None:
                raise ValueError("Too many SIM pages")
            stage.close()
            if os.name == "nt":
                stage_path.rename(target)  # Windows rename refuses an occupied target.
            else:
                os.link(stage_path, target)  # Atomic no-overwrite publication on POSIX.
        finally:
            stage.close()
            stage_path.unlink(missing_ok=True)


# Only the textual header fields from the experimentally accepted 18-tag
# raw-import recipe. These are format compatibility values, not measured
# optical parameters. Do not propagate arbitrary private vendor metadata.
FINER_COMPAT_FORMAT_VERSION = "v1.3.9a"


def _compatible_resolution(pixel_size_xy_um: float) -> tuple[int, int]:
    """Bound the standard TIFF pixels-per-centimetre RATIONAL."""
    if (
        isinstance(pixel_size_xy_um, (bool, np.bool_))
        or not isfinite(pixel_size_xy_um)
        or pixel_size_xy_um <= 0
    ):
        raise ValueError("Expected a calibrated, positive XY pixel size (µm)")
    max_uint32 = (1 << 32) - 1
    value = 10000 / pixel_size_xy_um
    if not (1 / max_uint32 <= value <= max_uint32):
        raise ValueError("XY pixel size is outside the TIFF resolution range")
    bound = min(1_000_000, max_uint32, int(max_uint32 / value))
    res = Fraction(value).limit_denominator(bound)
    if not res:
        res = Fraction(value).limit_denominator(max_uint32)
    if not (1 <= res.numerator <= max_uint32 and 1 <= res.denominator <= max_uint32):
        raise ValueError("XY pixel size is outside the TIFF resolution range")
    return res.numerator, res.denominator


def write_finer_compatible_stage(
    stage,
    pages_phase_major,
    *,
    z_count: int,
    frame_shape: tuple[int, int],
    excitation_nm: int,
    emission_nm: int,
    magnification: int,
    numerical_aperture: float,
    pixel_size_xy_um: float,
    z_step_um: float | None = None,
    acquisition_info: str | None = None,
    page_datetimes=None,
    imaging_mode: str = DEFAULT_FINER_IMAGING_MODE,
) -> None:
    """Write one phase-major raw SIM stack into an EMPTY, caller-owned stage.

    The caller supplies an open binary seekable file or an existing empty
    private-stage path; this function never publishes or overwrites a visible
    final TIFF. Each page remains uint16. Z changes fastest, and the T axis
    represents nine pattern phases (not time groups). Exact acquisition
    timestamps/indices can be stored as a JSON string in ImageJ IJMetadata.Info.
    Optionally provide one standard TIFF DateTime value per physical page;
    subsecond precision stays in the acquisition JSON.
    """
    z_count = _positive_integer(z_count, "z_count")
    if len(frame_shape) != 2:
        raise ValueError("Invalid SIM dimensions")
    height, width = (_positive_integer(d, "frame dimension") for d in frame_shape)
    ex = _positive_integer(excitation_nm, "excitation_nm")
    em = _positive_integer(emission_nm, "emission_nm")
    mag = _positive_integer(magnification, "magnification")
    if (
        isinstance(numerical_aperture, (bool, np.bool_))
        or not isfinite(numerical_aperture)
        or numerical_aperture <= 0
    ):
        raise ValueError("Expected a positive numerical aperture")
    if z_step_um is not None and (
        isinstance(z_step_um, (bool, np.bool_))
        or not isfinite(z_step_um)
        or z_step_um <= 0
    ):
        raise ValueError("Expected a positive regular Z step (µm), or None")
    px_per_cm = _compatible_resolution(pixel_size_xy_um)
    if acquisition_info is not None and not isinstance(acquisition_info, str):
        raise TypeError("acquisition_info must be a str or None")

    # Only actual regular spacings should be declared; no invented z interval.
    regular_z = z_count > 1 and z_step_um is not None
    step = f"{z_step_um:.12g}" if regular_z else "-1"
    page_count = z_count * FINER_IMPORT_FRAMES
    lines = [
        "ImageJ=1.52n", f"images={page_count}", "channels=1",
        f"slices={z_count}", f"frames={FINER_IMPORT_FRAMES}", "hyperstack=true",
        "mode=composite",
        "unit=micron" if regular_z else "unit=cm",
    ]
    if regular_z:
        lines.extend(("zUnit=micron", f"spacing={step}"))
    lines.extend(("loop=false", "min=0", "max=255", "info=0"))
    # Raw class 0 (not class 4, which imports but rejects Wiener), no
    # arbitrary 65107, and no opaque info string from a different image.
    # Empty / sentinel fields below are the tested plain-format defaults.
    tags = [
        _imaging_mode_tag(imaging_mode),
        _text_tag(65005, str(ex)),
        _text_tag(65008, "0"),
        _text_tag(65009, FINER_COMPAT_FORMAT_VERSION),
        _text_tag(65036, "0"),
        _text_tag(65037, str(mag)),
        _text_tag(65038, f"{step}-{z_count}"),
        _text_tag(65052, f"{em}/-1"),
        _text_tag(65064, FINER_COMPAT_FORMAT_VERSION),
        _text_tag(65088, str(ex)),
        _text_tag(65091, f"1-1-{FINER_IMPORT_FRAMES}-{z_count}-1-1"),
        _text_tag(65097, ""),
        _text_tag(65098, "-1"),
        _text_tag(65106, "0"),
        _text_tag(65108, f"{numerical_aperture:.12g}"),
        _text_tag(65109, "0"),
        _text_tag(65142, str(ex), 280),
        _text_tag(65145, f"{em}/-1", 280),
    ]
    if acquisition_info is not None:
        tags.extend(tifffile.imagej_metadata_tag({"Info": acquisition_info}, "<"))

    if isinstance(stage, (str, os.PathLike)):
        stage_path = Path(stage)
        if not stage_path.is_file() or stage_path.stat().st_size != 0:
            raise ValueError("Expected an existing empty private TIFF stage")
    else:
        stage.seek(0, os.SEEK_END)
        if stage.tell() != 0:
            raise ValueError("Expected an empty private TIFF stage")
        stage.seek(0)

    pages = iter(pages_phase_major)
    times = None if page_datetimes is None else iter(page_datetimes)
    marker = object()
    with tifffile.TiffWriter(stage, bigtiff=True, byteorder="<") as writer:
        for index in range(page_count):
            data = next(pages, marker)
            if data is marker:
                raise ValueError("Incomplete SIM page sequence")
            if data.shape != (height, width) or data.dtype != np.dtype("uint16"):
                raise ValueError("SIM pages must match the uint16 XY shape")
            timestamp = None if times is None else next(times, marker)
            if timestamp is marker:
                raise ValueError("Incomplete SIM TIFF DateTime sequence")
            kwargs = (
                {
                    "description": "\n".join(lines) + "\n",
                    "extratags": tags + [(274, 3, 1, 1, False)],
                }
                if index == 0
                else {"extratags": [(274, 3, 1, 1, False)]}
            )
            writer.write(
                data, photometric="minisblack", metadata=None, compression=None,
                rowsperstrip=height, resolution=(px_per_cm, px_per_cm),
                resolutionunit="CENTIMETER", software=False, datetime=timestamp,
                **kwargs,
            )
        if next(pages, marker) is not marker:
            raise ValueError("Too many SIM pages")
        if times is not None and next(times, marker) is not marker:
            raise ValueError("Too many SIM TIFF DateTime values")
