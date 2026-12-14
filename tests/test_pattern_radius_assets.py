"""Protect F180 R11 image references and the original sequence timing."""

from __future__ import annotations

import hashlib
import re
import zipfile
from pathlib import Path

import pytest


PATTERNS = Path(__file__).resolve().parents[1] / "patterns" / "patterns_mf_f180"
# Sequence bytes retain the original R11 timing when regenerating image pixels.
SEQUENCES_SHA256 = "deb3e5abc9517db7bc5da21cb60edc410e2bd8319c2c328d229cb3a08579ee9f"
F180_IMAGES_SHA256 = "9a48f092948e53796846d5e81a59fd449b3949063951f67e899bb4472e547dcd"


def _payload_digest(entries: dict[str, bytes], suffix: str) -> str:
    digest = hashlib.sha256()
    for name, payload in sorted(entries.items()):
        if name.endswith(suffix):
            digest.update(name.encode() + b"\0" + payload)
    return digest.hexdigest()


def _load_carrier(name: str) -> dict[str, bytes]:
    path = PATTERNS / name
    if not path.exists() and name != "2d_1.75.repz11":
        pytest.skip("Supplementary local repertoire is not present in this checkout.")
    if path.is_dir():
        return {
            item.relative_to(path).as_posix(): item.read_bytes()
            for item in path.rglob("*")
            if item.is_file()
        }
    with zipfile.ZipFile(path) as archive:
        assert len(archive.namelist()) == len(set(archive.namelist())), "Duplicate archive entries"
        return {name: archive.read(name) for name in archive.namelist()}


@pytest.mark.parametrize(
    ("carrier", "expected_ro_count"),
    [
        ("2d_1.75.repz11", 80),
        ("2d_1.75.zip", 38),
        ("2d_1.75", 38),
        ("2d_1.75_old.repz11", 28),
        ("2d_1.75_old", 28),
    ],
)
def test_radius_resources_preserve_payloads_and_resolve_references(carrier, expected_ro_count):
    entries = _load_carrier(carrier)
    assert len(entries) == 69
    assert all("3.5" not in name for name in entries)
    rep = entries["2d_1.75.rep"].decode("utf-8")
    assert "3.5" not in rep
    image_names = {name for name in entries if name.endswith(".png")}
    sequence_names = {name for name in entries if name.endswith(".seq11")}
    assert image_names == {
        f"R1.75L{wavelength}Ang94DT50F180M0_{frame:03d}.png"
        for wavelength in (405, 488, 561, 647)
        for frame in range(1, 10)
    }
    assert len(sequence_names) == 32
    image_refs = re.findall(r'^1 "([^"\r\n]+\.png)"$', rep, re.MULTILINE)
    sequence_refs = re.findall(r'"([^"\r\n]+\.seq11)"', rep)
    assert len(image_refs) == len(set(image_refs)) == 36
    assert set(image_refs) == image_names
    assert len(sequence_refs) == 12
    assert set(sequence_refs) <= sequence_names

    ro_names = re.findall(r'"([^"\r\n]+)"\s*\[HWA', rep)
    assert len(ro_names) == len(set(ro_names)) == expected_ro_count
    assert all(re.match(r"^\d+_1\.75_2d_", name) for name in ro_names)
    assert 'DEFAULT "405_1.75_2d_50ms"' in rep

    assert _payload_digest(entries, ".seq11") == SEQUENCES_SHA256
    assert _payload_digest(entries, ".png") == F180_IMAGES_SHA256


@pytest.mark.parametrize(
    ("archive", "directory"),
    [("2d_1.75.zip", "2d_1.75"), ("2d_1.75_old.repz11", "2d_1.75_old")],
)
def test_local_archive_and_extracted_directory_remain_identical(archive, directory):
    assert _load_carrier(archive) == _load_carrier(directory)


def test_patterns_has_no_legacy_diameter_named_carriers():
    assert not [item.name for item in PATTERNS.iterdir() if "3.5" in item.name]
