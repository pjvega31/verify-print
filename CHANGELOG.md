# Changelog

## 0.8.0 — 2026-12-23

### Added
- Slicer brake (`verify_print.slicer_guard`, also installed as the `slicer-guard` command). Every slicer call made by `slice`, `slice --diff` and `project --slice` now runs under it: it refuses to start with less than 10 GB of free disk, and kills the slicer if it writes more than 1 GB, if free disk falls under 8 GB, or at the time limit. After a kill it deletes only what that run wrote. The limits can be moved with `SLICER_GUARD_MIN_FREE_START_GB`, `SLICER_GUARD_MIN_FREE_RUN_GB` and `SLICER_GUARD_MAX_OUTPUT_MB`; `SLICER_GUARD_LOG` sets the log file or turns it off.
- `project`: rule R13, for sliced files (`.gcode.3mf`). It reads the plate g-code and reports details the slicer could only build as a single wall loop, which print as loose threads. `--no-details` skips it. G-code over 64 MB, or g-code that cannot be parsed, is reported as not checked.
- `verify_print.detail_check`: the g-code reader behind R13, usable on its own (`check_details(gcode_text)`).

### Fixed
- `slice`: with a relative `--output-dir` (the default, `./verify_print_slicedata`) or a relative model path, the slicer was handed paths relative to the wrong folder and exited with code 243. All paths given to the slicer are now absolute.

### Notes
- A slice stopped by the brake is a failed slice (`slice`), a skipped leg (`slice --diff`, exit 3) or an R9 warning (`project --slice`). As before, an R9 warning does not change the verdict of `project`.
- R13 costs about one second per MB of g-code.

## 0.7.1 — 2026-12-23

### Fixed
- `project`: R6 no longer reports fuzzy skin when the project has it set to `disabled_fuzzy`, the slicers' own "Disabled" value and OrcaSlicer's default. Before this, any project carrying that value got an info line about fuzzy skin it did not use. The verdict and exit code were never affected.

## 0.7.0 — 2026-11-27

### Added
- `slice --diff`: slice each model with two legs (slicer + filament/process/machine) and report every difference as a fingerprint instead of a bare mismatch: totals (time, grams, metres, layers, max Z), per-feature time from the slicer's `result.json`, effective acceleration / speed / path length per feature measured from the g-code, and the post-inheritance settings that differ, grouped. Leg B defaults to the other slicer with the same profiles (`--b-slicer`, `--b-process`, `--b-filament`, `--b-machine`, `--b-bin` to change it).
- `slice --diff --attribute`: counterfactual re-slices of leg A with leg B's values, one settings group at a time and then all together, so each group's share of the gap is measured. What remains is the gap no setting explains.
- Exit code `3` for a diff that could not slice one leg (for example, the second slicer is not installed). A skipped comparison is never reported as a pass.
- `docs/slicer-diff.md`: the run-to-run noise and single-mistake measurements behind the thresholds (time warn ≥ 10 % / fail ≥ 25 %, grams warn ≥ 3 % / fail ≥ 8 %, any layer difference warns).

### Notes
- Auto-orient is off on both legs by default (`--orient` to enable). Two slicers choosing different faces would make every other comparison meaningless.
- The slicer-vs-slicer noise floor is not measured yet; see Known limitations in the README.

## 0.6.0 — 2026-11-21

- 3MF gate made trustworthy on real projects: nozzle-aware R1 floor, R0 for files without slicer settings, per-object overrides for R2/R3/R4/R6, malformed `model_settings.config` is a warning.

## 0.5.0 and earlier

See the git history.
