"""Resolve known formal R11 timing from matching shipped repertoire programs."""

from __future__ import annotations

import hashlib
from io import BytesIO
import re
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from .slm_repertoire import SlmRepertoireProfile


_PATTERN_ROOT = Path(__file__).resolve().parent.parent / "patterns"
_LOCAL_REPERTOIRE_DIRS = ("patterns_mf_f180", "patterns_flm_f200")
_MAX_SOURCE_BYTES = 1_048_576
_SAFE_STEM = re.compile(r"[A-Za-z0-9_.-]+")
_ORDER_HEADER = re.compile(r'^[ \t]*(?:(DEFAULT)[ \t]+)?"([^"\r\n]+)"[ \t]*\n(?=\[)', re.MULTILINE)
_ALIAS = re.compile(r'([A-Za-z0-9_]+[+-])\s+"([^"\r\n/\\]+\.seq11)"', re.IGNORECASE)
_FIRST = re.compile(r"\[HWA\s+h")
_STEP = re.compile(
    r"<\s*GPO=0\s+t\.wait\((20)\)\s+GPO=2\s+"
    r"\{f\s+\(([A-Za-z0-9_]+)\+,([0-9]+)\)\s+"
    r"\(\2-,\3\)\s*\}\s*>"
)
_DURATION = re.compile(rb"\x00(.)totalDuration\x00([0-9]+(?:\.[0-9]+)?)\x00", re.DOTALL)


@dataclass(frozen=True)
class SlmLitPairTiming:
    repertoire_name: str
    running_order_name: str
    preloop_us: Decimal
    loop_period_us: Decimal
    source: str


def _read_archive_member(archive: ZipFile, name: str) -> bytes:
    entries = [entry for entry in archive.infolist() if entry.filename == name]
    if len(entries) != 1 or entries[0].file_size > _MAX_SOURCE_BYTES:
        raise ValueError(f"Missing, duplicate, or oversized archive member: {name}")
    return archive.read(entries[0])


def _read_duration(archive: ZipFile, member: str) -> Decimal:
    raw = _read_archive_member(archive, member)
    matches = list(_DURATION.finditer(raw))
    if len(matches) != 1:
        raise ValueError("Unrecognized seq11 duration field")
    size, numeric = matches[0].groups()
    if size[0] != len(b"totalDuration\x00") + len(numeric) + 1:
        raise ValueError("Invalid seq11 duration field length")
    duration = Decimal(numeric.decode("ascii"))
    if not duration.is_finite() or duration <= 0:
        raise ValueError("Invalid seq11 duration")
    return duration


def _read_orders(program: str):
    before, separator, definitions = program.partition("IMAGES_END\n")
    if not separator:
        return None
    headers = list(_ORDER_HEADER.finditer(definitions))
    # MetroCon's DEFAULT declaration is the first named Running Order,
    # not a preface or a duplicate. Ordering matters for board identities.
    if [i for i, header in enumerate(headers) if header.group(1)] != [0]:
        return None
    names = tuple((i, m.group(2)) for i, m in enumerate(headers))
    if len({name for _, name in names}) != len(names):
        return None
    blocks = [
        definitions[match.end():headers[i + 1].start() if i + 1 < len(headers) else len(definitions)]
        for i, match in enumerate(headers)
    ]
    return before, names, blocks


def _read_step_model(before: str, block: str, archive: ZipFile) -> tuple[Decimal, Decimal]:
    lines = [line.strip() for line in block.splitlines() if line.strip()]
    if (
        len(lines) != 12 or not _FIRST.fullmatch(lines[0])
        or lines[1] != "GPO3 GPO2 GPO1" or lines[-1] != "]"
    ):
        raise ValueError("Unsupported Running Order program")
    steps = [_STEP.fullmatch(line) for line in lines[2:-1]]
    if any(step is None for step in steps):
        raise ValueError("Unsupported Running Order step")
    parsed = [step.groups() for step in steps]
    wait, stem, _ = parsed[0]
    if (
        any(step_wait != wait or step_base != stem for step_wait, step_base, _ in parsed)
        or len({int(image) for _, _, image in parsed}) != 9
    ):
        raise ValueError("Running Order does not use nine homogeneous lit-pair steps")

    _, start, aliases_text = before.partition("\nSEQUENCES\n")
    aliases_text, end, _ = aliases_text.partition("\nSEQUENCES_END\n")
    if not start or not end:
        raise ValueError("Missing repertoire SEQUENCES block")
    members = {}
    matches = [_ALIAS.fullmatch(line.strip()) for line in aliases_text.splitlines()]
    for sign in ("+", "-"):
        alias = stem + sign
        member_names = [m.group(2) for m in matches if m and m.group(1) == alias]
        if len(member_names) != 1:
            raise ValueError("Missing or ambiguous lit-pair sequence alias")
        members[alias] = member_names[0]
    positive, negative = members[stem + "+"], members[stem + "-"]
    if (
        not positive.endswith(" 1-bit Lit Pair +.seq11")
        or not negative.endswith(" 1-bit Lit Pair -.seq11")
        or positive[:-7] != negative[:-7]
    ):
        raise ValueError("Sequence aliases do not identify a matching lit pair")
    # This is the supported shipped program form only; values describe file
    # instructions, not on-device timing measurement or readiness feedback.
    return Decimal(wait), sum(_read_duration(archive, member) for member in members.values())


def resolve_slm_lit_pair_timing(
    profile: SlmRepertoireProfile, ro_index: int, ro_name: str,
    *, required_f180_sha256: str | None = None,
) -> SlmLitPairTiming | None:
    """Recognize only exact local archive matches to the verified board RO list."""
    if not isinstance(profile, SlmRepertoireProfile) or type(ro_index) is not int:
        return None
    if not 0 <= ro_index < len(profile.running_orders) or profile.running_orders[ro_index] != (ro_index, ro_name):
        return None
    reported = profile.repertoire_name
    if not reported or "/" in reported or "\\" in reported:
        return None
    stem = re.sub(r"\.(?:repz11|rep)$", "", reported, flags=re.IGNORECASE)
    if not _SAFE_STEM.fullmatch(stem) or stem in {".", ".."}:
        return None
    matched = set()
    sources = (_LOCAL_REPERTOIRE_DIRS[0],) if required_f180_sha256 else _LOCAL_REPERTOIRE_DIRS
    for directory_name in sources:
        directory = _PATTERN_ROOT / directory_name
        path = directory / f"{stem}.repz11"
        try:
            if directory.resolve() != _PATTERN_ROOT.resolve() / directory_name:
                continue
            if not path.is_file() or path.resolve().parent != directory.resolve():
                continue
            bundle = path
            if required_f180_sha256:
                if path.is_symlink():
                    return None
                # Parse the same bounded snapshot whose digest matched the measured
                # bench certificate. A replacement archive is not allowed to supply timing.
                with path.open('rb') as archive_file:
                    payload = archive_file.read(16 * _MAX_SOURCE_BYTES + 1)
                if (len(payload) > 16 * _MAX_SOURCE_BYTES
                        or hashlib.sha256(payload).hexdigest() != required_f180_sha256):
                    return None
                bundle = BytesIO(payload)
            with ZipFile(bundle) as archive:
                rep = _read_archive_member(archive, f"{stem}.rep")
                parsed = _read_orders(rep.decode("utf-8-sig").replace("\r\n", "\n"))
                if parsed is None:
                    return None
                before, orders, blocks = parsed
                if orders != profile.running_orders:
                    continue
                matched.add(_read_step_model(before, blocks[ro_index], archive))
        except (OSError, RuntimeError, ValueError, BadZipFile):
            # A package occupying the trusted name but unreadable/unsupported
            # cannot safely disambiguate an otherwise matching candidate.
            return None
    if len(matched) != 1:
        return None
    wait, period = matched.pop()
    return SlmLitPairTiming(reported, ro_name, wait, period, "matched_local_repertoire_program")
