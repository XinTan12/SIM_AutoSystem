"""Private one-shot AOTF waveform worker; no hardware I/O before parent start."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
from pathlib import Path
import sys
from threading import Event, Thread

MAX_SAMPLES = 100_000_000
MAX_RATE = 100_000_000
_GATE_BITS = sum(1 << bit for bit in (9, 10, 11, 12))
_FIELDS = {"device", "sample_count", "sample_rate_hz", "off_mask", "off_voltage", "voltage", "sha256"}


def load_request(directory):
    import numpy as np

    with (directory / "request.json").open("rb") as stream:
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("AOTF request exceeds its size limit.")
    req = json.loads(raw)
    if not isinstance(req, dict) or set(req) != _FIELDS:
        raise ValueError("Invalid AOTF request fields.")
    device = req["device"]
    if (not isinstance(device, str) or not 1 <= len(device) <= 128 or device != device.strip()
            or any(c in device for c in "/,\\") or any(ord(c) < 32 for c in device)):
        raise ValueError("Invalid AOTF device name.")
    count, rate, mask = req["sample_count"], req["sample_rate_hz"], req["off_mask"]
    if type(count) is not int or not 2 <= count <= MAX_SAMPLES:
        raise ValueError("Invalid AOTF sample count.")
    if type(rate) is not int or not 1 <= rate <= MAX_RATE:
        raise ValueError("Invalid AOTF sample rate.")
    if type(mask) is not int or mask < 0 or mask & ~_GATE_BITS:
        raise ValueError("Invalid AOTF off mask.")
    for key in ("off_voltage", "voltage"):
        voltage = req[key]
        if type(voltage) not in (int, float) or not 0 <= voltage <= 5 or not math.isfinite(voltage):
            raise ValueError(f"Invalid AOTF {key}.")
    digest = req["sha256"]
    if (not isinstance(digest, str) or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)):
        raise ValueError("Invalid AOTF samples digest.")
    file = directory / "samples.npy"
    if not count * 4 < file.stat().st_size <= count * 4 + 10_016:
        raise ValueError("AOTF samples file size does not match the requested count.")
    samples = np.load(file, allow_pickle=False, mmap_mode="r")
    if (not isinstance(samples, np.ndarray) or samples.dtype != np.dtype(np.uint32)
            or samples.shape != (count,) or not samples.flags.c_contiguous):
        raise ValueError("AOTF samples must be contiguous native uint32 with the requested shape.")
    # Own the validated sample bytes so the native writer sees exactly the data
    # checked below, even if the original mapped file later changes.
    samples = samples.copy()
    if not hmac.compare_digest(hashlib.sha256(memoryview(samples)).hexdigest(), digest):
        raise ValueError("AOTF samples digest mismatch.")
    if (int(samples[0]) & _GATE_BITS) != mask or (int(samples[-1]) & _GATE_BITS) != mask:
        raise ValueError("AOTF gate endpoints are not off.")
    active_gates = 0
    for offset in range(0, count, 1_000_000):
        block = samples[offset:offset + 1_000_000]
        if np.any(block > 0xFFFF):
            raise ValueError("AOTF samples address bits outside the 16-bit port.")
        active_gates |= int(np.bitwise_or.reduce((block ^ mask) & _GATE_BITS))
        if active_gates & (active_gates - 1):
            raise ValueError("AOTF samples enable multiple gates in the same capture.")
    return req, samples


def _send(**reply):
    sys.stdout.buffer.write(json.dumps(reply, ensure_ascii=False).encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def main(directory):
    try:
        req, samples = load_request(directory)
        _send(phase="ready")
        fd = sys.stdin.fileno()
        command = os.read(fd, 1)
        if command in (b"", b"C"):
            _send(phase="done", ok=True)
            return
        if command != b"S":
            raise ValueError("Invalid AOTF start command.")
        stop = Event()

        def cancel_on_command():
            try:
                # Single-byte commands; no Python read-ahead and EOF is a cancel.
                while os.read(fd, 1) not in (b"C", b""):
                    pass
            finally:
                stop.set()

        Thread(target=cancel_on_command, name="ni-formal-aotf-cancel", daemon=True).start()
        from .adapters import NIDaqAdapter
        from .waveform import WaveformPlan

        count = req["sample_count"]
        rate = req["sample_rate_hz"]
        plan = WaveformPlan(
            line_order=[], packed_port_values=samples, role_matrix={}, sample_rate_hz=rate,
            sample_count=count, duration_s=count / rate, metadata={}, warnings=[],
        )
        NIDaqAdapter()._play_aotf_waveform_in_driver(
            req["device"], plan, off_mask=req["off_mask"], off_voltage=req["off_voltage"],
            voltage=req["voltage"], stop_event=stop,
        )
        _send(phase="done", ok=True)
    except Exception as exc:
        _send(phase="done", ok=False, error=(str(exc) or type(exc).__name__)[:2500])


if __name__ == "__main__":
    if len(sys.argv) != 2:
        _send(phase="done", ok=False, error="Expected a private AOTF request directory.")
    else:
        main(Path(sys.argv[1]))
