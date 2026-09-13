# Nikon Ti2 ZDrive timing test

This folder contains a standalone Nikon Ti2 ZDrive timing tool. It uses the
Nikon Ti2 SDK DLL directly through Python `ctypes` and does not depend on the
SIM GUI.

## Safety

The script only moves hardware when `--execute` is present. Run the dry run
first and confirm the printed Z targets are safe for the current objective,
sample, and focus state.

Default motion settings:

- `iZPOSITIONSpeed = 1`, Nikon's 2.50 mm/s Z speed preset.
- `iZPOSITIONTolerance = 0`, Nikon's strictest Z position tolerance preset.
- Step size is `0.3 um` (300 nm).
- Ten measured moves are performed after moving to the start position.
- `MIC_DataSet` is synchronous. Its third argument is `bCallbackRequired`, not a wait switch. The GUI additionally checks readback stability after it returns; see `docs/z_scan_stability_validation.md`.
- No fixed post-move sleep is inserted and no post-move `MIC_DataGet` polling is
  performed.

By default the start position is `50 um` and the scan direction is
`increasing`. If your microscope's coordinate direction does not match "toward
the sample", use `--direction decreasing` or specify `--start-um`.

## Dry run

```powershell
.\.venv\Scripts\python.exe z-scan\z_scan_timing.py
```

The dry run opens the SDK, reads the Z range, prints the start position and ten
target positions, then exits without moving the ZDrive.

## Hardware run

```powershell
.\.venv\Scripts\python.exe z-scan\z_scan_timing.py --execute
```

Useful overrides:

```powershell
.\.venv\Scripts\python.exe z-scan\z_scan_timing.py --execute --direction increasing --step-um 0.3 --steps 10
.\.venv\Scripts\python.exe z-scan\z_scan_timing.py --execute --start-um 1000.0 --runs 3
.\.venv\Scripts\python.exe z-scan\z_scan_timing.py --execute --return-to-start
```

Results are written under `z-scan/results/` as both CSV and JSONL.
If `MIC_DataSet` returns a non-zero SDK code, the script writes the failed step
record and stops before sending the next measured move.

## Timing fields

Each measured movement writes one record.

- `sdk_call_ms`: time from just before calling `MIC_DataSet` until
  `MIC_DataSet` returns.
- `command_to_exposure_ready_ms`: same timing as `sdk_call_ms`; it marks the
  point where the layer-scan controller should trigger camera exposure.
- `step_cycle_ms`: measured interval from the current move command to the next
  move command when another measured step follows; for the last step in a run,
  it is the `MIC_DataSet` call-return duration.
- `exposure_triggered`: whether the measured move reached the exposure-ready
  point. It is `false` only when `MIC_DataSet` returns a non-zero SDK code.
- `sdk_retcode`: raw return code from the measured `MIC_DataSet` call.

This standalone timing utility measures synchronous `MIC_DataSet(...)`
completion. Its legacy `command_to_exposure_ready_ms` field only describes the
SDK return; it does not prove mechanical or optical stability. The GUI performs
an additional readback gate before imaging, documented in
`docs/z_scan_stability_validation.md`.

## GUI full-readback position test

The GUI Test Z-Scan uses a test-only exclusive session: the existing worker
executes synchronous DataSet while one sampler reads raw DataGet before, during
and after each command. Nikon explicitly permits DataGet during DataSet. SDK
unit conversions are prepared and checked before sampling; only raw DataGet and
raw DataSet run concurrently. The normal serial adapter API remains unchanged.

After successful SDK return, a new eligible position check starts immediately
without a fixed delay or waiting for the next in-motion polling slot
(`first_query_delay_ms = 0.0`). An in-flight DataGet must finish before starting
the new query. Thread scheduling and query cleanup can still make the measured
first-check delay greater than zero; reports retain that actual delay.
One valid readback within +/-10 nm advances to the next move;
unsuccessful checks repeat with a 1 ms target query-start period. A 2 s timeout
after SDK return stops further scanning. In-motion queries remain diagnostic;
queries begun before confirmed success or crossing the return boundary cannot
release the next move. There is no
continuous stability window or observation dwell. Return uses the same rule.
Short timings use perf_counter. Reports v3 distinguish SDK call duration, first
observed arrival, actual first-check delay and single-read position acceptance;
unmeasured stability and drift fields are null. Formal acquisition keeps its
configured stability gate. These are SDK readback observations, not independent
mechanical metrology. See
`docs/z_scan_stability_validation.md` for fields, failure behavior and hardware
validation. This does not change the standalone timing utility described above.
