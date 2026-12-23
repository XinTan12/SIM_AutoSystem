"""Validate our versioned primary TIFF metadata without importing torch or Qt."""
from __future__ import annotations

import json

import tifffile


_PRIMARY_SIM9_SENTINEL = "\nSIM9_ACQUISITION_JSON_V1\n"


def read_primary_metadata(tif: tifffile.TiffFile):
    """For our primary TIFF only, return payload and physical IFD indices in acquisition order.

    FINER needs phase-major pages (all Z planes for each phase); Wiener
    reconstruction here consumes consecutive nine-frame cycles. A foreign
    ImageJ or FINER TIFF is not enough to infer this project-owned layout:
    require a versioned acquisition record, compatible dimension marker, and
    the complete, exact page mapping. Never silently reconstruct malformed
    project records in physical page order.
    """
    ij = tif.imagej_metadata or {}
    info = ij.get("Info")
    if not isinstance(info, str) or _PRIMARY_SIM9_SENTINEL not in info:
        return None
    try:
        payload = json.loads(info.split(_PRIMARY_SIM9_SENTINEL, 1)[1])
        if not isinstance(payload, dict) or payload.get("schema") != "sim9_finer_primary_v1":
            raise ValueError("unsupported acquisition metadata schema")
        if payload.get("physical_axis_order") != "phase_then_z":
            raise ValueError("unexpected physical axis order")
        source_order = payload.get("source_page_order")
        n_pages = len(tif.pages)
        if n_pages == 0 or n_pages % 9:
            raise ValueError("incomplete SIM9 cycle")
        depth = n_pages // 9
        if source_order != "z_then_acquisition_frame" and not (
            source_order == "group_then_acquisition_frame" and depth == 1
        ):
            raise ValueError("time groups cannot be decoded as Z planes")
        if (ij.get("images") != n_pages or ij.get("channels") != 1
                or ij.get("slices") != depth or ij.get("frames") != 9):
            raise ValueError("ImageJ dimensions do not match page count")
        marker = tif.pages[0].tags.get(65091)
        if marker is None or not isinstance(marker.value, bytes):
            raise ValueError("missing FINER dimension marker")
        if marker.value.split(b"\0", 1)[0] != f"1-1-9-{depth}-1-1".encode("ascii"):
            raise ValueError("FINER dimensions do not match page count")
        group_index = payload.get("selected_group_index_0based")
        if group_index is None:
            base = 0
        elif (source_order == "group_then_acquisition_frame" and depth == 1
              and type(group_index) is int and group_index >= 0):
            base = 9 * group_index
        else:
            raise ValueError("invalid selected time-group index")
        expected = [base + 9*z + phase for phase in range(9) for z in range(depth)]
        mapping = payload.get("output_page_to_acquisition_page_0based")
        if not isinstance(mapping, list) or any(type(i) is not int for i in mapping) or mapping != expected:
            raise ValueError("invalid acquisition page mapping")
    except (TypeError, ValueError, KeyError) as exc:
        raise ValueError(f"Invalid SIM9 primary TIFF metadata: {exc}") from exc

    # mapping[physical_page] = acquisition_frame. Invert once, without
    # decoding the image pixels or scanning unrelated TIFF pages.
    acquisition_to_physical = [0] * n_pages
    for physical, acquisition in enumerate(mapping):
        acquisition_to_physical[acquisition - base] = physical
    return payload, acquisition_to_physical


