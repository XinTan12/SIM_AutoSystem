from dataclasses import replace
from decimal import Decimal
import hashlib
from pathlib import Path
import re
from zipfile import ZipFile

import pytest

from sim_control import slm_lit_pair_source as source
from sim_control.slm_repertoire import identify_slm_repertoire


_STEM = "2d_1.75"
_MF_ARCHIVE = (
    Path(__file__).resolve().parents[1] / "patterns" / "patterns_mf_f180" / f"{_STEM}.repz11"
)


def _profile(radius="1.75"):
    stem = f"2d_{radius}"
    path = _MF_ARCHIVE.with_name(f"{stem}.repz11")
    with ZipFile(path) as archive:
        rep = archive.read(f"{stem}.rep").decode("utf-8")
    order_text = rep.split("IMAGES_END", 1)[1]
    names = re.findall(r'^[ \t]*(?:DEFAULT[ \t]+)?"([^"\n]+)"[ \t]*\n\[HWA\b', order_text, re.MULTILINE)
    assert len(names) == 80
    assert names[0] == f"405_{radius}_2d_50ms"
    return identify_slm_repertoire(path.name, enumerate(names))


@pytest.mark.parametrize("ms, period", [(1, "1621.334"), (10, "10621.44"), (50, "50621.44")])
@pytest.mark.parametrize("suffix", ["", ".rep", ".repz11"])
def test_exact_shipped_program_has_unrounded_lit_pair_period(ms, period, suffix):
    profile = replace(_profile(), repertoire_name=_STEM + suffix)
    name = f"561_1.75_2d_{ms}ms"
    index = dict((name, index) for index, name in profile.running_orders)[name]
    timing = source.resolve_slm_lit_pair_timing(profile, index, name)
    assert timing is not None
    assert timing.repertoire_name == profile.repertoire_name
    assert timing.running_order_name == name
    assert timing.preloop_us == Decimal("20")
    assert timing.loop_period_us == Decimal(period)
    assert timing.source == "matched_local_repertoire_program"


def test_different_board_identity_or_nonformal_steps_do_not_infer_period():
    profile = _profile()
    index, name = next(pair for pair in profile.running_orders if pair[1] == "561_1.75_2d_50ms")
    for custom in ("2d_1.27-custom.repz11", "../2d_1.75.repz11", r"C:\\2d_1.75.rep"):
        assert source.resolve_slm_lit_pair_timing(replace(profile, repertoire_name=custom), index, name) is None
    assert source.resolve_slm_lit_pair_timing(profile, index + 1, name) is None
    for label in ("561_1.75_2d_50ms_ang0", "561_1.75_2d_zscan3p_5ms"):
        other_index = next(i for i, n in profile.running_orders if n == label)
        assert source.resolve_slm_lit_pair_timing(profile, other_index, label) is None

    orders = list(profile.running_orders)
    orders[0] = (0, orders[0][1] + "_custom")
    assert source.resolve_slm_lit_pair_timing(
        replace(profile, running_orders=tuple(orders)), index, name,
    ) is None


def _write_test_archive(root, directory, mutate):
    target = root / directory
    target.mkdir()
    with ZipFile(_MF_ARCHIVE) as original, ZipFile(target / _MF_ARCHIVE.name, "w") as rewritten:
        for member in original.namelist():
            if member.endswith((".rep", ".seq11")):
                rewritten.writestr(member, mutate(member, original.read(member)))


@pytest.mark.parametrize("defect", ["conflict", "malformed_duration", "heterogeneous"])
def test_rejects_conflicting_or_unrecognized_local_programs(tmp_path, monkeypatch, defect):
    monkeypatch.setattr(source, "_PATTERN_ROOT", tmp_path)
    _write_test_archive(tmp_path, "patterns_mf_f180", lambda _name, data: data)

    def mutate(name, data):
        if defect == "conflict" and "48093 25ms" in name:
            return data.replace(b"25310.72", b"26310.72")
        if defect == "malformed_duration" and "48093 25ms" in name:
            return data.replace(b"\x17totalDuration", b"\x18totalDuration")
        if defect == "heterogeneous" and name.endswith(".rep"):
            return data.replace(b"{f (C+,18) (C-,18) }", b"{f (B+,18) (B-,18) }")
        return data

    _write_test_archive(tmp_path, "patterns_flm_f200", mutate)
    profile = _profile()
    index, name = next(pair for pair in profile.running_orders if pair[1] == "561_1.75_2d_50ms")
    assert source.resolve_slm_lit_pair_timing(profile, index, name) is None



@pytest.mark.parametrize("radius", ["1.7", "1.75"])
def test_default_is_a_real_index_zero_running_order(radius):
    profile = _profile(radius)
    name = f"405_{radius}_2d_50ms"
    timing = source.resolve_slm_lit_pair_timing(profile, 0, name)
    assert timing is not None
    assert timing.loop_period_us == Decimal("50621.44")
    name = f"561_{radius}_2d_50ms"
    assert profile.running_orders[12] == (12, name)
    assert source.resolve_slm_lit_pair_timing(profile, 12, name) is not None
    assert source.resolve_slm_lit_pair_timing(profile, 11, name) is None

    missing_default = replace(profile, running_orders=tuple(
        (i, ro_name) for i, (_, ro_name) in enumerate(profile.running_orders[1:])
    ))
    assert source.resolve_slm_lit_pair_timing(missing_default, 11, name) is None


def test_qualified_wrap_uses_only_same_bytes_as_f180_certificate(tmp_path, monkeypatch):
    monkeypatch.setattr(source, "_PATTERN_ROOT", tmp_path)
    _write_test_archive(tmp_path, "patterns_mf_f180", lambda _name, data: data)
    def alternative_waveform(member, data):
        return data.replace(b"25310.72", b"26310.72") if "48093 25ms" in member else data
    _write_test_archive(tmp_path, "patterns_flm_f200", alternative_waveform)
    path = tmp_path / "patterns_mf_f180" / _MF_ARCHIVE.name
    archive_sha256 = hashlib.sha256(path.read_bytes()).hexdigest()
    profile = _profile()
    index, name = next(pair for pair in profile.running_orders if pair[1] == "561_1.75_2d_50ms")

    timing = source.resolve_slm_lit_pair_timing(
        profile, index, name, required_f180_sha256=archive_sha256,
    )
    assert timing is not None and timing.loop_period_us == Decimal("50621.44")

    # A same-name replacement, even with identical member names and indexed RO
    # list, cannot supply timing from bytes not covered by qualification.
    with path.open("ab") as changed:
        changed.write(b"replacement")
    assert source.resolve_slm_lit_pair_timing(
        profile, index, name, required_f180_sha256=archive_sha256,
    ) is None
